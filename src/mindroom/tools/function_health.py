"""Function Health tool configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mindroom.tool_system.declarations import ConfigField, SetupType, ToolCategory, ToolFileAccess, ToolStatus
from mindroom.tool_system.registration import register_tool_with_metadata

if TYPE_CHECKING:
    from mindroom.custom_tools.function_health import FunctionHealthTools


@register_tool_with_metadata(
    name="function_health",
    file_access=ToolFileAccess.NONE,
    display_name="Function Health",
    description="Read lab results, biomarker ranges, recommendations, and clinician notes from a Function Health membership",
    category=ToolCategory.PRODUCTIVITY,
    status=ToolStatus.REQUIRES_CONFIG,
    setup_type=SetupType.API_KEY,
    icon="FaChartLine",
    icon_color="text-rose-600",
    config_fields=[
        ConfigField(
            name="email",
            env=("FUNCTION_HEALTH_EMAIL",),
            label="Email",
            type="text",
            required=False,
            default=None,
            description="Email address you sign in with at my.functionhealth.com",
        ),
        ConfigField(
            name="password",
            env=("FUNCTION_HEALTH_PASSWORD",),
            label="Password",
            type="password",
            required=False,
            default=None,
            description="Password of your Function Health account",
        ),
    ],
    dependencies=["httpx"],
    docs_url="https://docs.mindroom.chat/tools/data-and-databases/#function_health",
    helper_text=(
        "Signs in like the [Function Health member site](https://my.functionhealth.com), "
        "since Function has no public API for members. Read-only. "
        "If you sign in with Google or Apple, set a password on the member site first."
    ),
    function_names=(
        "get_biomarker",
        "get_categories",
        "get_clinician_notes",
        "get_health_scores",
        "get_lab_results",
        "get_profile",
        "get_recommendations",
        "get_test_status",
    ),
)
def function_health_tools() -> type[FunctionHealthTools]:
    """Return Function Health tools for lab results."""
    from mindroom.custom_tools.function_health import FunctionHealthTools

    return FunctionHealthTools
