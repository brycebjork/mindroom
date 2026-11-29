"""Alpaca paper trading tool configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mindroom.tool_system.declarations import ConfigField, SetupType, ToolCategory, ToolFileAccess, ToolStatus
from mindroom.tool_system.registration import register_tool_with_metadata

if TYPE_CHECKING:
    from mindroom.custom_tools.alpaca import AlpacaTools


@register_tool_with_metadata(
    name="alpaca",
    file_access=ToolFileAccess.NONE,
    display_name="Alpaca (Paper Trading)",
    description="Practice trading stocks and crypto with simulated money in an Alpaca paper account, and read market data",
    category=ToolCategory.PRODUCTIVITY,
    status=ToolStatus.REQUIRES_CONFIG,
    setup_type=SetupType.API_KEY,
    icon="FaChartLine",
    icon_color="text-yellow-500",
    config_fields=[
        ConfigField(
            name="api_key",
            env=("ALPACA_API_KEY",),
            label="API Key ID",
            type="password",
            required=False,
            default=None,
            description="Paper account API key ID (starts with PK)",
        ),
        ConfigField(
            name="secret_key",
            env=("ALPACA_SECRET_KEY",),
            label="Secret Key",
            type="password",
            required=False,
            default=None,
            description="Paper account secret key",
        ),
        ConfigField(
            name="stock_feed",
            label="Stock data feed",
            type="text",
            required=False,
            default="iex",
            description="iex (free plan) or sip (paid Algo Trader Plus)",
        ),
    ],
    dependencies=["httpx"],
    docs_url="https://docs.mindroom.chat/tools/data-and-databases/#alpaca",
    helper_text=(
        "Sign in at [Alpaca](https://app.alpaca.markets), switch to your **Paper** account, "
        "generate API keys on its home page, and paste the key ID and secret here. "
        "The tool only talks to Alpaca's paper endpoint, so it never trades real money."
    ),
    function_names=(
        "cancel_paper_order",
        "close_paper_position",
        "get_asset_info",
        "get_market_clock",
        "get_market_snapshot",
        "get_paper_account",
        "get_paper_orders",
        "get_paper_portfolio_history",
        "get_paper_positions",
        "get_price_bars",
        "place_paper_order",
    ),
)
def alpaca_tools() -> type[AlpacaTools]:
    """Return Alpaca paper trading tools."""
    from mindroom.custom_tools.alpaca import AlpacaTools

    return AlpacaTools
