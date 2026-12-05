"""Services whose dashboard save runs a step against the provider before the credentials are stored."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import HTTPException


async def apply_credential_save_hook(
    service: str,
    credentials: dict[str, Any],
    existing: dict[str, Any],
) -> tuple[dict[str, Any], Literal["success", "pending"], str | None]:
    """Return the credentials to store, the save status, and a message for the dashboard.

    ``pending`` means the save worked but the user has another step to take in the same dialog.
    """
    if service == "beeper":
        from mindroom.custom_tools.beeper_setup import BeeperSetupError, prepare_beeper_credentials  # noqa: PLC0415

        try:
            outcome = await prepare_beeper_credentials(credentials, existing)
        except BeeperSetupError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message) from None
        return outcome.credentials, outcome.status, outcome.message
    return credentials, "success", None
