import abc
import asyncio
import json
import logging
import ssl

from aiokafka import AIOKafkaProducer
from app_common_python.types import KafkaConfig

logger = logging.getLogger(__name__)

NOTIFICATIONS_TOPIC = "platform.notifications.ingress"
PUBLISH_TIMEOUT_SECONDS = 10


class NotificationsClient(abc.ABC):
    @abc.abstractmethod
    async def send_notification(self, event: dict) -> None: ...


class NotificationsClientKafka(NotificationsClient):
    def __init__(self, kafka: KafkaConfig | None):
        self._kafka = kafka
        self._publisher: tuple[str, AIOKafkaProducer] | None = None
        self._lock = asyncio.Lock()

    def _create_publisher(self) -> tuple[str, AIOKafkaProducer]:
        if not self._kafka or not self._kafka.brokers:
            raise RuntimeError("Missing Clowder Kafka brokers for Notifications")
        topic = next(
            (
                t.name
                for t in self._kafka.topics
                if t.requestedName == NOTIFICATIONS_TOPIC
            ),
            None,
        )
        if not topic:
            raise RuntimeError(f"Missing Clowder Kafka topic: {NOTIFICATIONS_TOPIC}")

        # Clowder's managed brokers share the same TLS and SASL settings.
        broker = self._kafka.brokers[0]
        sasl = broker.sasl
        if (
            not sasl
            or (broker.securityProtocol or sasl.securityProtocol) != "SASL_SSL"
            or not (sasl.username and sasl.password and sasl.saslMechanism)
        ):
            raise RuntimeError("Notifications requires Clowder SASL_SSL credentials")
        producer = AIOKafkaProducer(
            bootstrap_servers=[f"{b.hostname}:{b.port}" for b in self._kafka.brokers],
            security_protocol="SASL_SSL",
            ssl_context=ssl.create_default_context(cadata=broker.cacert or None),
            sasl_mechanism=sasl.saslMechanism.upper(),
            sasl_plain_username=sasl.username,
            sasl_plain_password=sasl.password,
            client_id="virtual-assistant-watson-extension",
            acks="all",
            request_timeout_ms=PUBLISH_TIMEOUT_SECONDS * 1000,
        )
        return topic, producer

    async def _get_publisher(self) -> tuple[str, AIOKafkaProducer]:
        # Connect on first use: a broker outage must not disable unrelated flows.
        async with self._lock:
            if self._publisher is None:
                topic, producer = self._create_publisher()
                try:
                    await producer.start()
                except BaseException:
                    # Also clean up if the request timed out during startup.
                    await producer.stop()
                    raise
                self._publisher = topic, producer
            return self._publisher

    async def send_notification(self, event: dict) -> None:
        async with asyncio.timeout(PUBLISH_TIMEOUT_SECONDS):
            topic, producer = await self._get_publisher()
            await producer.send_and_wait(
                topic,
                value=json.dumps(event).encode("utf-8"),
                headers=[("rh-message-id", event["id"].encode("ascii"))],
            )
            logger.info("Kafka acknowledged notification %s", event["id"])

    async def close(self) -> None:
        async with self._lock:
            if self._publisher is not None:
                _, producer = self._publisher
                await producer.stop()
                self._publisher = None


class NotificationClientNoOp(NotificationsClient):
    async def send_notification(self, event: dict) -> None:
        logger.info("Skipping notification in local mode")
