from datetime import datetime
from unittest.mock import create_autospec
from uuid import UUID

import injector
import pytest
from watson_extension.clients.insights.notifications import NotificationsClient
from watson_extension.routes.insights.notifications import blueprint

from ..common import app_with_blueprint


@pytest.fixture
def notifications_client():
    return create_autospec(NotificationsClient, instance=True)


@pytest.fixture
def test_client(notifications_client):
    def injector_binder(binder: injector.Binder):
        binder.bind(NotificationsClient, notifications_client)

    return app_with_blueprint(blueprint, injector_binder).test_client()


REQUEST_URL = "/notifications/send_rbac_request_admin_email?requested_url=/example&user_message=Please+approve"


async def test_send_rbac_request_admin_email(test_client, notifications_client) -> None:
    response = await test_client.post(REQUEST_URL)
    assert response.status_code == 200
    notifications_client.send_notification.assert_awaited_once()
    (event,) = notifications_client.send_notification.await_args.args
    assert UUID(event.pop("id")).version == 4
    assert datetime.fromisoformat(event.pop("timestamp")).tzinfo is None
    assert event == {
        "bundle": "console",
        "application": "rbac",
        "event_type": "request-access",
        "org_id": "org123",
        "context": {},
        "events": [
            {
                "metadata": {},
                "payload": {
                    "url_path": "/example",
                    "username": "astro",
                    "user": {"email": "email@email.com", "request": "Please approve"},
                },
            }
        ],
        "recipients": [{"only_admins": True}],
    }


async def test_publish_failure_does_not_confirm_request(
    test_client, notifications_client
):
    notifications_client.send_notification.side_effect = TimeoutError()
    response = await test_client.post(REQUEST_URL)
    assert response.status_code == 500
    notifications_client.send_notification.assert_awaited_once()
