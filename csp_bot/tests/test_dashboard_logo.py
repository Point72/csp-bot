"""The dashboard shows the csp-bot logo rather than the csp-gateway default."""

import socket

import pytest
from csp_gateway import MountRestRoutes
from fastapi.testclient import TestClient

from csp_bot import BotDashboard, CspBotGateway, GatewayChannels, GatewaySettings

pytest.importorskip("spaday")


def _port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


@pytest.fixture
def client():
    gateway = CspBotGateway(
        modules=[MountRestRoutes(force_mount_all=True), BotDashboard()],
        channels=GatewayChannels(),
        settings=GatewaySettings(PORT=_port(), UI=True),
    )
    gateway.start(rest=True, ui=True, _in_test=True)
    try:
        yield TestClient(gateway.web_app.get_fastapi())
    finally:
        gateway.stop()


def _is_logo(client, url):
    served = client.get(url)
    return served.status_code == 200 and served.headers["content-type"] == "image/png"


def test_header_logo_is_the_csp_bot_logo(client):
    logo = client.get("/ui-config").json()["headerLogo"]
    assert logo and logo.endswith("csp-bot.png")
    assert _is_logo(client, logo)
    assert logo in client.get("/tree.json").text


def test_favicon_is_the_csp_bot_logo(client):
    favicon = GatewaySettings().FAVICON
    assert favicon and favicon.endswith("csp-bot.png")
    assert f'<link rel="icon" href="{favicon}">' in client.get("/").text
    assert _is_logo(client, favicon)
