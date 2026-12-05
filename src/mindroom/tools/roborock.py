"""Roborock tool configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mindroom.tool_system.declarations import (
    ConfigField,
    SetupType,
    ToolCategory,
    ToolFileAccess,
    ToolManagedInitArg,
    ToolStatus,
)
from mindroom.tool_system.registration import register_tool_with_metadata

if TYPE_CHECKING:
    from mindroom.custom_tools.roborock import RoborockTools


@register_tool_with_metadata(
    name="roborock",
    file_access=ToolFileAccess.NONE,
    display_name="Roborock",
    description="See whether Roborock vacuums are cleaning, check battery, history, and consumables, and start, pause, or dock them",
    category=ToolCategory.SMART_HOME,
    status=ToolStatus.REQUIRES_CONFIG,
    setup_type=SetupType.API_KEY,
    icon="FaRobot",
    icon_color="text-orange-500",
    config_fields=[
        ConfigField(
            name="email",
            env=("ROBOROCK_EMAIL",),
            label="Email",
            type="text",
            required=False,
            default=None,
            description="Email address of your Roborock app account",
        ),
        ConfigField(
            name="verification_code",
            label="Verification code",
            type="text",
            required=False,
            default=None,
            description="Code Roborock emails when the tool first signs in",
        ),
    ],
    dependencies=["python-roborock"],
    docs_url="https://docs.mindroom.chat/tools/smart-home/#roborock",
    helper_text=(
        "Signs in like the Roborock app, since Roborock has no public API. "
        "Save your email, ask the agent about the vacuum once so Roborock emails a code, "
        "then save the code here and ask again."
    ),
    function_names=(
        "get_cleaning_history",
        "get_consumables",
        "get_vacuum_status",
        "list_rooms",
        "locate_vacuum",
        "pause_cleaning",
        "return_to_dock",
        "start_cleaning",
    ),
    managed_init_args=(
        ToolManagedInitArg.CREDENTIALS_MANAGER,
        ToolManagedInitArg.WORKER_TARGET,
        ToolManagedInitArg.RUNTIME_CONFIG,
    ),
)
def roborock_tools() -> type[RoborockTools]:
    """Return Roborock vacuum tools."""
    from mindroom.custom_tools.roborock import RoborockTools

    return RoborockTools
