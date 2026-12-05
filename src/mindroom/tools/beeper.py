"""Beeper tool configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mindroom.tool_system.declarations import ConfigField, SetupType, ToolCategory, ToolFileAccess, ToolStatus
from mindroom.tool_system.registration import register_tool_with_metadata

if TYPE_CHECKING:
    from mindroom.custom_tools.beeper import BeeperTools


@register_tool_with_metadata(
    name="beeper",
    file_access=ToolFileAccess.NONE,
    display_name="Beeper",
    description="Read, search, and send messages as you in every chat network connected to Beeper",
    category=ToolCategory.COMMUNICATION,
    status=ToolStatus.REQUIRES_CONFIG,
    setup_type=SetupType.API_KEY,
    icon="MessageCircleMore",
    icon_color="text-indigo-500",
    config_fields=[
        ConfigField(
            name="base_url",
            env=("BEEPER_BASE_URL",),
            label="API address",
            type="url",
            required=False,
            default="http://mindroom-beeper:23373",
            description="Address of mindroom-beeper, Beeper Desktop, or Beeper Server",
        ),
        ConfigField(
            name="email",
            label="Beeper email",
            type="text",
            required=False,
            default=None,
            description="Email of your Beeper account; saving it asks Beeper to email you a sign-in code (mindroom-beeper only)",
        ),
        ConfigField(
            name="login_code",
            label="Sign-in code",
            type="text",
            required=False,
            default=None,
            description="Code from Beeper's sign-in email; save it together with your recovery key. Not stored.",
        ),
        ConfigField(
            name="recovery_key",
            label="Recovery key",
            type="password",
            required=False,
            default=None,
            description="Your Beeper recovery key (Beeper > Settings > Security), used once to verify MindRoom's device. Not stored.",
        ),
        ConfigField(
            name="access_token",
            env=("BEEPER_ACCESS_TOKEN",),
            label="Access token",
            type="password",
            required=False,
            default=None,
            description=(
                "Filled in when you sign in through mindroom-beeper; for Beeper Desktop or Beeper Server, "
                "paste a token from Settings > Integrations > Approved connections"
            ),
        ),
    ],
    dependencies=["httpx"],
    docs_url="https://docs.mindroom.chat/tools/messaging-and-social/#beeper",
    helper_text=(
        "With mindroom-beeper: enter your Beeper email and save, then enter the code Beeper emails you and your "
        "recovery key and save again. With [Beeper Desktop](https://www.beeper.com/download) or Beeper Server: "
        "leave the email empty and paste its address and a token from Settings > Integrations > Approved connections."
    ),
    function_names=(
        "edit_message",
        "get_chat",
        "list_accounts",
        "list_chats",
        "list_messages",
        "react",
        "search_contacts",
        "search_messages",
        "send_message",
        "set_draft",
        "set_reminder",
        "start_chat",
        "update_chat",
    ),
)
def beeper_tools() -> type[BeeperTools]:
    """Return Beeper tools for the user's chats."""
    from mindroom.custom_tools.beeper import BeeperTools

    return BeeperTools
