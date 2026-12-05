"""Sign mindroom-beeper in to Beeper from the dashboard's Beeper tool settings.

mindroom-beeper (https://github.com/brycebjork/mindroom-beeper) serves the Beeper Desktop API from its own Matrix
device and signs in through a small setup API.
Saving the Beeper settings drives that sign-in in two saves:
first the email alone, which makes Beeper email a code, then the code with the recovery key, which signs the device in
and returns the access token stored here.
Neither the code nor the recovery key is stored.
Settings without an email (Beeper Desktop or Beeper Server with a pasted token) are saved as they are.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import httpx

DEFAULT_BASE_URL = "http://mindroom-beeper:23373"
_ONE_TIME_FIELDS = ("login_code", "recovery_key")
_SIGNED_IN_EMAIL = "_beeper_signed_in_email"
_SIGNED_IN_AS = "_beeper_signed_in_as"
# The sign-in verifies the device and fetches its keys, which can take a while on Beeper's side.
_TIMEOUT_SECONDS = 90.0


class BeeperSetupError(Exception):
    """The sign-in step failed; ``status`` is the HTTP status for the dashboard and the message says what to do."""

    def __init__(self, status: int, message: str) -> None:
        """Store the dashboard status and message."""
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class SaveOutcome:
    """What to store and what to tell the dashboard."""

    credentials: dict[str, Any]
    status: Literal["success", "pending"]
    message: str | None = None


def _text(values: dict[str, Any], key: str) -> str:
    value = values.get(key)
    return value.strip() if isinstance(value, str) else ""


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    message = payload.get("message") if isinstance(payload, dict) else None
    return str(message)[:500] if message else f"HTTP {response.status_code}"


async def _call(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the JSON of one setup request, raising ``BeeperSetupError`` with mindroom-beeper's message."""
    try:
        response = await client.request(method, path, json=body)
    except httpx.HTTPError as exc:
        msg = (
            f"Could not reach mindroom-beeper at {client.base_url} ({type(exc).__name__}). "
            "Check that it is running and that the API address is right."
        )
        raise BeeperSetupError(502, msg) from None
    if response.is_success:
        try:
            payload = response.json()
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}
    if response.status_code == httpx.codes.NOT_FOUND:
        msg = (
            f"{client.base_url} has no sign-in API. Signing in from here needs mindroom-beeper; "
            "for Beeper Desktop or Beeper Server, leave the email empty and paste an access token instead."
        )
        raise BeeperSetupError(400, msg)
    status = 502 if response.status_code >= httpx.codes.INTERNAL_SERVER_ERROR else 400
    raise BeeperSetupError(status, f"Beeper sign-in: {_error_message(response)}")


async def prepare_beeper_credentials(
    submitted: dict[str, Any],
    existing: dict[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> SaveOutcome:
    """Run the sign-in step the submitted settings ask for and return what to store."""
    email = _text(submitted, "email")
    code = _text(submitted, "login_code")
    recovery_key = _text(submitted, "recovery_key")
    stored = {key: value for key, value in submitted.items() if key not in _ONE_TIME_FIELDS}
    if not email and not code and not recovery_key:
        return SaveOutcome(stored, "success")
    if not email:
        raise BeeperSetupError(400, "Enter the email of your Beeper account along with the code.")
    if bool(code) != bool(recovery_key):
        raise BeeperSetupError(400, "Enter both the sign-in code from Beeper's email and your Beeper recovery key.")
    base_url = (_text(submitted, "base_url") or DEFAULT_BASE_URL).rstrip("/")
    stored["base_url"] = base_url
    token = _text(submitted, "access_token") or _text(existing, "access_token")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(
        base_url=base_url,
        headers=headers,
        timeout=_TIMEOUT_SECONDS,
        transport=transport,
    ) as client:
        if code:
            signed_in = await _call(
                client,
                "POST",
                "/setup/login/finish",
                {"email": email, "code": code, "recoveryKey": recovery_key},
            )
            user_id = str(signed_in.get("userID") or "")
            access_token = str(signed_in.get("accessToken") or "")
            if not access_token:
                raise BeeperSetupError(502, "mindroom-beeper signed in but returned no access token; try again.")
            stored.update({"access_token": access_token, _SIGNED_IN_EMAIL: email, _SIGNED_IN_AS: user_id})
            return SaveOutcome(
                stored,
                "success",
                f"Signed in to Beeper as {user_id}. Your chats are syncing; give it a few minutes for older ones.",
            )
        status = await _call(client, "GET", "/setup/status")
        previous_email = _text(existing, _SIGNED_IN_EMAIL)
        if status.get("loggedIn"):
            if not previous_email or previous_email.casefold() == email.casefold():
                for key in (_SIGNED_IN_EMAIL, _SIGNED_IN_AS):
                    if key in existing:
                        stored[key] = existing[key]
                return SaveOutcome(stored, "success", f"Signed in to Beeper as {status.get('userID')}.")
            # A different email means another account: sign the old one out first.
            await _call(client, "POST", "/setup/logout")
        await _call(client, "POST", "/setup/login/start", {"email": email})
    return SaveOutcome(
        stored,
        "pending",
        f"Beeper emailed a sign-in code to {email}. Enter it as the sign-in code together with your "
        "recovery key, then save again within 30 minutes.",
    )
