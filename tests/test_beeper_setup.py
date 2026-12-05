"""Signing mindroom-beeper in from the dashboard's Beeper settings, against a fake setup API."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mindroom.api.main import initialize_api_app
from mindroom.constants import resolve_runtime_paths
from mindroom.credentials.manager import CredentialsManager
from mindroom.custom_tools import beeper_setup
from mindroom.custom_tools.beeper_setup import BeeperSetupError, SaveOutcome, prepare_beeper_credentials

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

BASE = "http://mindroom-beeper:23373"
NEW_TOKEN = "mrb_newtoken"  # noqa: S105


class FakeBeeper:
    """A stand-in for mindroom-beeper's /setup API."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.logged_in = False
        self.user_id = "@me:beeper.com"
        self.pending_email: str | None = None
        self.token: str | None = None  # once paired, /setup needs it
        self.finish_error: tuple[int, str] | None = None

    def body(self, request: httpx.Request) -> dict[str, Any]:
        """Return the request's JSON body."""
        return json.loads(request.content) if request.content else {}

    def __call__(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911
        """Answer one setup request like mindroom-beeper does."""
        self.requests.append(request)
        if self.token and request.headers.get("Authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"message": "missing or unknown access token"})
        path = request.url.path
        if path == "/setup/status":
            return httpx.Response(
                200,
                json={"loggedIn": self.logged_in, "userID": self.user_id if self.logged_in else ""},
            )
        if path == "/setup/login/start":
            if self.logged_in:
                return httpx.Response(409, json={"message": "already signed in"})
            self.pending_email = self.body(request)["email"]
            return httpx.Response(200, json={"status": "code_sent"})
        if path == "/setup/login/finish":
            if self.finish_error:
                status, message = self.finish_error
                return httpx.Response(status, json={"message": message})
            body = self.body(request)
            assert body == {"email": self.pending_email, "code": "123456", "recoveryKey": "EsTx abcd efgh"}
            self.logged_in, self.token = True, NEW_TOKEN
            return httpx.Response(200, json={"status": "signed_in", "userID": self.user_id, "accessToken": self.token})
        if path == "/setup/logout":
            self.logged_in = False
            return httpx.Response(200, json={"status": "signed_out"})
        return httpx.Response(404, json={"message": "not found"})

    def paths(self) -> list[str]:
        """Return the method and path of every request so far."""
        return [f"{r.method} {r.url.path}" for r in self.requests]


async def _prepare(fake: FakeBeeper, submitted: dict[str, Any], existing: dict[str, Any] | None = None) -> SaveOutcome:
    return await prepare_beeper_credentials(submitted, existing or {}, transport=httpx.MockTransport(fake))


@pytest.mark.asyncio
async def test_two_saves_sign_in_and_keep_only_the_token() -> None:
    """Email alone asks for a code; code and recovery key sign in; the one-time fields are never stored."""
    fake = FakeBeeper()
    first = await _prepare(fake, {"base_url": BASE, "email": "me@example.com"})
    assert first.status == "pending"
    assert "me@example.com" in first.message
    assert first.credentials == {"base_url": BASE, "email": "me@example.com"}
    assert fake.paths() == ["GET /setup/status", "POST /setup/login/start"]

    second = await _prepare(
        fake,
        {"base_url": BASE, "email": "me@example.com", "login_code": " 123456 ", "recovery_key": "EsTx abcd efgh"},
        first.credentials,
    )
    assert second.status == "success"
    assert "@me:beeper.com" in second.message
    assert second.credentials == {
        "base_url": BASE,
        "email": "me@example.com",
        "access_token": NEW_TOKEN,
        "_beeper_signed_in_email": "me@example.com",
        "_beeper_signed_in_as": "@me:beeper.com",
    }

    # Saving again unchanged (the dashboard sends the stored token back) does not start another sign-in.
    third = await _prepare(
        fake,
        {"base_url": BASE, "email": "me@example.com", "access_token": NEW_TOKEN},
        second.credentials,
    )
    assert third.status == "success"
    assert third.credentials["_beeper_signed_in_as"] == "@me:beeper.com"
    assert fake.paths()[-1] == "GET /setup/status"


@pytest.mark.asyncio
async def test_default_address_and_pasted_token_setups() -> None:
    """An empty address means mindroom-beeper; settings without an email are saved untouched (Beeper Desktop)."""
    fake = FakeBeeper()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return fake(request)

    await prepare_beeper_credentials({"email": "me@example.com"}, {}, transport=httpx.MockTransport(handler))
    assert seen[0] == f"{BASE}/setup/status"
    desktop = {"base_url": "http://desktop:23373", "access_token": "desktop-token"}
    outcome = await _prepare(fake, dict(desktop))
    assert outcome.status == "success"
    assert outcome.credentials == desktop


@pytest.mark.asyncio
async def test_changing_the_email_switches_accounts() -> None:
    """A new email signs the old account out before asking for a code."""
    fake = FakeBeeper()
    fake.logged_in, fake.token = True, "mrb_old"
    existing = {
        "base_url": BASE,
        "email": "old@example.com",
        "access_token": "mrb_old",
        "_beeper_signed_in_email": "old@example.com",
    }
    outcome = await _prepare(fake, {"base_url": BASE, "email": "new@example.com", "access_token": "mrb_old"}, existing)
    assert outcome.status == "pending"
    assert fake.paths() == ["GET /setup/status", "POST /setup/logout", "POST /setup/login/start"]
    assert "_beeper_signed_in_email" not in outcome.credentials


@pytest.mark.parametrize(
    ("submitted", "fragment"),
    [
        ({"login_code": "1", "recovery_key": "k"}, "email"),
        ({"email": "me@example.com", "login_code": "123456"}, "both"),
        ({"email": "me@example.com", "recovery_key": "k"}, "both"),
    ],
)
@pytest.mark.asyncio
async def test_incomplete_sign_in_fields(submitted: dict[str, str], fragment: str) -> None:
    """Missing parts are reported before anything is sent."""
    fake = FakeBeeper()
    with pytest.raises(BeeperSetupError) as exc:
        await _prepare(fake, submitted)
    assert exc.value.status == 400
    assert fragment in exc.value.message
    assert fake.requests == []


@pytest.mark.asyncio
async def test_errors_carry_the_services_message() -> None:
    """A rejected code, a lost pairing, a missing service, and Beeper Desktop each say what to do."""
    fake = FakeBeeper()
    fake.pending_email = "me@example.com"
    fake.finish_error = (400, "Beeper did not accept that code (invalid login code (2 tries left))")
    with pytest.raises(BeeperSetupError) as exc:
        await _prepare(fake, {"email": "me@example.com", "login_code": "123456", "recovery_key": "EsTx abcd efgh"})
    assert exc.value.status == 400
    assert "2 tries left" in exc.value.message

    fake.token = "mrb_other"  # noqa: S105
    with pytest.raises(BeeperSetupError) as exc:
        await _prepare(fake, {"email": "me@example.com"})
    assert "unknown access token" in exc.value.message

    def down(request: httpx.Request) -> httpx.Response:
        msg = "refused"
        raise httpx.ConnectError(msg, request=request)

    with pytest.raises(BeeperSetupError) as exc:
        await prepare_beeper_credentials({"email": "me@example.com"}, {}, transport=httpx.MockTransport(down))
    assert exc.value.status == 502
    assert "Could not reach mindroom-beeper" in exc.value.message

    with pytest.raises(BeeperSetupError) as exc:
        await prepare_beeper_credentials(
            {"base_url": "http://desktop:23373", "email": "me@example.com"},
            {},
            transport=httpx.MockTransport(lambda _: httpx.Response(404, json={})),
        )
    assert "no sign-in API" in exc.value.message


@pytest.fixture
def client(tmp_path: Path) -> Generator[tuple[TestClient, CredentialsManager]]:
    """The credentials API over a temporary credential store."""
    from mindroom.api.credentials import router  # noqa: PLC0415

    manager = CredentialsManager(tmp_path / "credentials")
    app = FastAPI()
    app.include_router(router)
    initialize_api_app(app, resolve_runtime_paths(storage_path=manager.storage_root))
    with patch("mindroom.api.credentials_target.get_runtime_credentials_manager", return_value=manager):
        yield TestClient(app), manager


def test_dashboard_save_runs_the_sign_in(
    client: tuple[TestClient, CredentialsManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/credentials/beeper answers pending, then success, and stores the token without the one-time fields."""
    test_client, manager = client
    fake = FakeBeeper()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        beeper_setup.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(**{**kwargs, "transport": httpx.MockTransport(fake)}),
    )

    first = test_client.post(
        "/api/credentials/beeper",
        json={"credentials": {"base_url": BASE, "email": "me@example.com"}},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "pending"
    assert "emailed a sign-in code" in first.json()["message"]
    assert manager.load_credentials("beeper")["email"] == "me@example.com"

    second = test_client.post(
        "/api/credentials/beeper",
        json={
            "credentials": {
                "base_url": BASE,
                "email": "me@example.com",
                "login_code": "123456",
                "recovery_key": "EsTx abcd efgh",
            },
        },
    )
    assert second.status_code == 200
    assert second.json() == {
        "status": "success",
        "service": "beeper",
        "message": "Signed in to Beeper as @me:beeper.com. Your chats are syncing; give it a few minutes for older ones.",
    }
    stored = manager.load_credentials("beeper")
    assert stored["access_token"] == NEW_TOKEN
    assert "login_code" not in stored
    assert "recovery_key" not in stored
    # The dashboard never sees the internal bookkeeping fields.
    shown = test_client.get("/api/credentials/beeper").json()["credentials"]
    assert not any(key.startswith("_") for key in shown)

    fake.finish_error = (400, "Beeper did not accept that code")
    fake.logged_in, fake.token = False, None
    fake.pending_email = "me@example.com"
    failed = test_client.post(
        "/api/credentials/beeper",
        json={"credentials": {"base_url": BASE, "email": "me@example.com", "login_code": "1", "recovery_key": "k"}},
    )
    assert failed.status_code == 400
    assert "did not accept that code" in failed.json()["detail"]
    assert manager.load_credentials("beeper")["access_token"] == NEW_TOKEN


def test_other_services_save_as_before(client: tuple[TestClient, CredentialsManager]) -> None:
    """Services without a save hook keep the old response."""
    test_client, _ = client
    response = test_client.post("/api/credentials/weather", json={"credentials": {"api_key": "k"}})
    assert response.json() == {"status": "success", "service": "weather", "message": "Credentials saved for weather"}
