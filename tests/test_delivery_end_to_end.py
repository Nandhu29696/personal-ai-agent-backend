"""One alert, every channel, through the worker: the climate heads-up a user would get.

The worker's own job runner creates the alert and delivers it with the real channel code:
email over SMTP, phone push to the Expo push API and an encrypted Web Push message to a
browser. Small local servers stand in for the mail server, Expo and the browser's push
service, so this checks what each one actually receives, including where a tap opens.
"""

import base64
import json
import os
import socket
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import http_ece
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from httpx import AsyncClient
from sqlalchemy import select

from app import worker
from app.core.config import get_settings
from app.models import Device, Notification, User, WebPushSubscription
from app.news import service as news
from app.notifications import channels
from app.weather.climate import watch_due
from tests.test_weather import FakeMeteo, _add_leeds, _login, meteo  # noqa: F401

STORY = "https://example.com/leeds-flood"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class StandIns:
    """Local Expo push API, browser push service and mail server, recording what arrives."""

    def __init__(self) -> None:
        self.expo: list[dict] = []
        self.web: list[bytes] = []
        self.mail: list[bytes] = []
        seen = self

        class Http(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.path == "/expo":
                    msgs = json.loads(body)
                    seen.expo.extend(msgs)
                    out = json.dumps({"data": [{"status": "ok"} for _ in msgs]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(out)
                else:
                    seen.web.append(body)
                    self.send_response(201)
                    self.end_headers()

            def log_message(self, *_args: object) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Http)
        self.smtp = socket.socket()
        self.smtp.bind(("127.0.0.1", 0))
        self.smtp.listen()
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        threading.Thread(target=self._smtp_loop, daemon=True).start()
        self.http_url = f"http://127.0.0.1:{self.http.server_address[1]}"
        self.smtp_port = self.smtp.getsockname()[1]

    def _smtp_loop(self) -> None:
        """Just enough SMTP to accept messages: no TLS, no sign-in."""
        while True:
            try:
                conn, _ = self.smtp.accept()
            except OSError:
                return
            with conn, conn.makefile("rwb") as f:
                def say(line: bytes) -> None:
                    f.write(line + b"\r\n")
                    f.flush()

                say(b"220 stand-in")
                data, in_data = b"", False
                for raw in f:
                    if in_data:
                        if raw in (b".\r\n", b".\n"):
                            self.mail.append(data)
                            in_data = False
                            say(b"250 ok")
                        else:
                            data += raw[1:] if raw.startswith(b"..") else raw
                        continue
                    cmd = raw.strip().upper()
                    if cmd.startswith(b"EHLO"):
                        say(b"250-stand-in\r\n250 8BITMIME")
                    elif cmd.startswith(b"DATA"):
                        data, in_data = b"", True
                        say(b"354 go on")
                    elif cmd.startswith(b"QUIT"):
                        say(b"221 bye")
                        break
                    else:
                        say(b"250 ok")

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()
        self.smtp.close()


@pytest.fixture
def stand_ins(monkeypatch) -> Iterator[StandIns]:
    servers = StandIns()
    s = get_settings()
    vapid = ec.generate_private_key(ec.SECP256R1())
    raw = vapid.private_numbers().private_value.to_bytes(32, "big")
    public = vapid.public_key().public_bytes(serialization.Encoding.X962,
                                             serialization.PublicFormat.UncompressedPoint)
    for name, value in {"smtp_host": "127.0.0.1", "smtp_port": servers.smtp_port,
                        "smtp_username": "", "smtp_password": "", "smtp_starttls": False,
                        "smtp_ssl": False, "expo_push_url": f"{servers.http_url}/expo",
                        "vapid_private_key": _b64(raw), "vapid_public_key": _b64(public)}.items():
        monkeypatch.setattr(s, name, value)
    yield servers
    servers.close()


async def test_climate_alert_reaches_every_channel_with_its_link(
        client: AsyncClient, meteo: FakeMeteo, db_session_factory,  # noqa: F811
        stand_ins: StandIns, monkeypatch) -> None:
    h = await _login(client)
    await client.put("/api/v1/notifications/preferences", headers=h,
                     json={"quiet_hours_enabled": False, "routing": {"weather": ["push", "email"]}})
    await _add_leeds(client, h)
    noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    browser = ec.generate_private_key(ec.SECP256R1())
    secret = os.urandom(16)
    async with db_session_factory() as db:
        user = await db.scalar(select(User))
        user.email_verified = True  # email only goes to a confirmed address
        db.add(Device(owner_user_id=user.id, expo_push_token="ExponentPushToken[test]",
                      platform="android"))
        db.add(WebPushSubscription(
            owner_user_id=user.id, endpoint=f"{stand_ins.http_url}/push/browser",
            p256dh=_b64(browser.public_key().public_bytes(
                serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)),
            auth=_b64(secret)))
        news.seed([news.Story(id=news.story_id(STORY), topic="climate",
                              title="Flood warnings issued for Leeds as rivers rise",
                              summary="Rivers are expected to peak tonight.",
                              sources=[{"name": "Example", "url": STORY}],
                              published_at=noon - timedelta(hours=1))])
        await db.commit()

    # The worker's job runner, at a fixed noon so the "not before 8am" rule can't interfere.
    monkeypatch.setattr(worker, "SessionLocal", db_session_factory)
    # The local stand-in plays the browser's push service, which is normally refused.
    real_check = channels.is_push_service
    monkeypatch.setattr(channels, "is_push_service",
                        lambda url: url.startswith(stand_ins.http_url) or real_check(url))
    assert await worker._job("climate_watch", lambda db, _now: watch_due(db, noon)) == 1
    assert await worker._job(
        "deliver", lambda db, _now: worker.deliver_due_notifications(db, noon)) == 1

    async with db_session_factory() as db:
        n = await db.scalar(select(Notification))
    assert n.title == "Near you: Flood warnings issued for Leeds as rivers rise"
    assert n.link == STORY and n.status == "sent", n.results
    assert n.results["push"]["detail"] == "sent to 2 device(s)"

    (phone,) = stand_ins.expo
    assert phone["to"] == "ExponentPushToken[test]" and phone["data"]["url"] == STORY

    (sealed,) = stand_ins.web
    opened = json.loads(http_ece.decrypt(sealed, private_key=browser, auth_secret=secret,
                                         version="aes128gcm"))
    assert opened == {"title": n.title, "body": n.body, "tag": str(n.id), "url": STORY}

    (mail,) = [message_from_bytes(m) for m in stand_ins.mail]
    assert mail["Subject"] == n.title and mail["To"] == user.email
    assert f"Read more: {STORY}" in mail.get_payload(decode=True).decode()
