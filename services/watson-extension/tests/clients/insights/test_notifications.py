import asyncio
import json
import ssl
from unittest.mock import patch

import pytest
from aiokafka.errors import KafkaConnectionError, TopicAuthorizationFailedError
from app_common_python.types import KafkaConfig
from watson_extension.clients.insights import notifications
from watson_extension.clients.insights.notifications import NotificationsClientKafka


@pytest.fixture
def kafka():
    return KafkaConfig.dictToObject(
        {
            "brokers": [
                {
                    "hostname": host,
                    "port": 9094,
                    "securityProtocol": "SASL_SSL",
                    "sasl": {
                        "username": "test-client",
                        "password": "test-password",
                        "saslMechanism": "SCRAM-SHA-512",
                    },
                }
                for host in ("broker-a.example.test", "broker-b.example.test")
            ],
            "topics": [
                {"requestedName": "other", "name": "other-topic"},
                {
                    "requestedName": "platform.notifications.ingress",
                    "name": "resolved-ingress",
                },
            ],
        }
    )


@pytest.fixture
def producer_class():
    with patch.object(notifications, "AIOKafkaProducer", autospec=True) as factory:
        yield factory


async def test_publish_waits_for_ack_and_reuses_connection(kafka, producer_class):
    client = NotificationsClientKafka(kafka)
    event = {"id": "eeebce20-d7ff-4abc-af99-6652f7c40656", "org_id": "123"}
    producer = producer_class.return_value
    sent, ack = asyncio.Event(), asyncio.Event()

    async def wait_for_ack(*args, **kwargs):
        sent.set()
        await ack.wait()

    producer.send_and_wait.side_effect = wait_for_ack
    async with asyncio.timeout(2):
        pending = asyncio.create_task(client.send_notification(event))
        await sent.wait()
        assert not pending.done()
        ack.set()
        await pending

    producer.send_and_wait.assert_awaited_once()
    args, kwargs = producer.send_and_wait.await_args
    assert args == ("resolved-ingress",)
    assert json.loads(kwargs["value"].decode("utf-8")) == event
    assert kwargs["headers"] == [("rh-message-id", event["id"].encode("ascii"))]
    options = producer_class.call_args.kwargs
    assert options["bootstrap_servers"] == [
        "broker-a.example.test:9094",
        "broker-b.example.test:9094",
    ]
    assert options["security_protocol"] == "SASL_SSL"
    assert options["ssl_context"].check_hostname
    assert options["ssl_context"].verify_mode == ssl.CERT_REQUIRED
    assert options["sasl_mechanism"] == "SCRAM-SHA-512"
    assert options["sasl_plain_username"] == "test-client"
    assert options["sasl_plain_password"] == "test-password"
    assert options["acks"] == "all"

    await client.send_notification(event)
    producer.start.assert_awaited_once()
    await client.close()
    producer.stop.assert_awaited_once()


async def test_clowder_ca_and_legacy_security_protocol(kafka, producer_class):
    broker = kafka.brokers[0]
    broker.cacert = "test-ca"
    broker.securityProtocol = None
    broker.sasl.securityProtocol = "SASL_SSL"
    broker.sasl.saslMechanism = "scram-sha-512"
    client = NotificationsClientKafka(kafka)
    with patch.object(notifications.ssl, "create_default_context") as create_context:
        await client.send_notification({"id": "test"})
    create_context.assert_called_once_with(cadata="test-ca")
    assert producer_class.call_args.kwargs["ssl_context"] is create_context.return_value
    assert producer_class.call_args.kwargs["sasl_mechanism"] == "SCRAM-SHA-512"
    await client.close()


async def test_no_ack_times_out(kafka, producer_class, monkeypatch):
    producer = producer_class.return_value

    async def no_ack(*args, **kwargs):
        await asyncio.Event().wait()

    producer.send_and_wait.side_effect = no_ack
    monkeypatch.setattr(notifications, "PUBLISH_TIMEOUT_SECONDS", 0.05)
    client = NotificationsClientKafka(kafka)
    with pytest.raises(TimeoutError):
        await client.send_notification({"id": "test"})
    producer.send_and_wait.assert_awaited_once()
    await client.close()


async def test_send_error_is_not_swallowed_or_republished(kafka, producer_class):
    producer = producer_class.return_value
    producer.send_and_wait.side_effect = TopicAuthorizationFailedError()
    client = NotificationsClientKafka(kafka)
    with pytest.raises(TopicAuthorizationFailedError):
        await client.send_notification({"id": "test"})
    producer.send_and_wait.assert_awaited_once()
    await client.close()


async def test_failed_bootstrap_is_closed_and_next_request_can_retry(
    kafka, producer_class
):
    producer = producer_class.return_value
    producer.start.side_effect = [KafkaConnectionError(), None]
    client = NotificationsClientKafka(kafka)
    with pytest.raises(KafkaConnectionError):
        await client.send_notification({"id": "test"})
    producer.stop.assert_awaited_once()
    producer.send_and_wait.assert_not_awaited()
    await client.send_notification({"id": "next"})
    assert producer_class.call_count == 2
    producer.send_and_wait.assert_awaited_once()
    await client.close()


@pytest.mark.parametrize("missing", ["brokers", "topic", "credentials", "tls"])
async def test_incomplete_config_does_not_connect(kafka, producer_class, missing):
    if missing == "brokers":
        kafka.brokers.clear()
    elif missing == "topic":
        kafka.topics.pop()
    elif missing == "credentials":
        kafka.brokers[0].sasl.password = None
    else:
        kafka.brokers[0].securityProtocol = "SASL_PLAINTEXT"
    with pytest.raises(RuntimeError, match="Clowder"):
        await NotificationsClientKafka(kafka).send_notification({"id": "test"})
    producer_class.assert_not_called()
