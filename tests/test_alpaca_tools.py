"""Alpaca paper trading tool requests and responses against a fake Alpaca API."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest

from mindroom.custom_tools import alpaca
from mindroom.custom_tools.alpaca import AlpacaTools
from mindroom.tools.alpaca import alpaca_tools

if TYPE_CHECKING:
    from collections.abc import Callable

KEY = "PKTEST0000000000"
SECRET = "test-secret"  # noqa: S105
ORDER_ID = "61e69015-8549-4bfd-b9c3-01e75843f47d"


def _api(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[httpx.Request], httpx.Response],
) -> list[httpx.Request]:
    """Route the tool's HTTP clients to a fake Alpaca API and return the requests it receives."""
    requests: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return respond(request)

    def client(**kwargs: object) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(alpaca.httpx, "AsyncClient", client)
    return requests


def _tools() -> AlpacaTools:
    return AlpacaTools(api_key=KEY, secret_key=SECRET)


def test_registered_factory_returns_the_toolkit() -> None:
    """The registry builds the toolkit with every function."""
    assert alpaca_tools() is AlpacaTools
    assert set(_tools().functions) == {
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
    }


@pytest.mark.asyncio
async def test_missing_keys_explain_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without both keys the tool says how to get paper keys and sends nothing."""
    requests = _api(monkeypatch, lambda _: httpx.Response(200, json={}))
    result = await AlpacaTools(api_key=KEY, secret_key=" ").get_paper_account()  # noqa: S106
    assert "Paper account" in result
    assert requests == []


@pytest.mark.asyncio
async def test_account_uses_the_paper_endpoint_and_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """The account call goes to the paper host with both key headers and reports today's change."""
    requests = _api(
        monkeypatch,
        lambda _: httpx.Response(
            200,
            json={"status": "ACTIVE", "cash": "1000", "equity": "1050.5", "last_equity": "1000"},
        ),
    )
    result = json.loads(await _tools().get_paper_account())
    assert result == {
        "paper": True,
        "status": "ACTIVE",
        "cash": "1000",
        "equity": "1050.5",
        "last_equity": "1000",
        "change_today": "50.50",
    }
    request = requests[0]
    assert str(request.url) == "https://paper-api.alpaca.markets/v2/account"
    assert request.headers["APCA-API-KEY-ID"] == KEY
    assert request.headers["APCA-API-SECRET-KEY"] == SECRET


@pytest.mark.asyncio
async def test_rejected_keys_point_to_paper_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 401 (for example, live keys on the paper endpoint) says to use Paper account keys."""
    _api(monkeypatch, lambda _: httpx.Response(401, json={"message": "unauthorized."}))
    assert "Paper account keys" in await _tools().get_paper_positions()


@pytest.mark.asyncio
async def test_notional_market_buy_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dollar-amount stock buy sends notional as a string and defaults time_in_force to day."""
    requests = _api(monkeypatch, lambda _: httpx.Response(200, json={"id": ORDER_ID, "status": "accepted"}))
    result = json.loads(await _tools().place_paper_order(symbol="aapl", side="buy", notional=25.5))
    assert result == {"paper": True, "order": {"id": ORDER_ID, "status": "accepted"}}
    assert requests[0].method == "POST"
    assert str(requests[0].url) == "https://paper-api.alpaca.markets/v2/orders"
    assert json.loads(requests[0].content) == {
        "symbol": "AAPL",
        "side": "buy",
        "type": "market",
        "time_in_force": "day",
        "notional": "25.5",
    }


@pytest.mark.asyncio
async def test_crypto_limit_order_defaults_to_gtc(monkeypatch: pytest.MonkeyPatch) -> None:
    """A crypto limit order keeps the pair symbol and defaults time_in_force to gtc."""
    requests = _api(monkeypatch, lambda _: httpx.Response(200, json={"id": ORDER_ID}))
    await _tools().place_paper_order(symbol="BTC/USD", side="buy", qty=0.001, order_type="limit", limit_price=50000)
    assert json.loads(requests[0].content) == {
        "symbol": "BTC/USD",
        "side": "buy",
        "type": "limit",
        "time_in_force": "gtc",
        "qty": "0.001",
        "limit_price": "50000",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"qty": 1, "notional": 10}, "exactly one of qty or notional"),
        ({}, "exactly one of qty or notional"),
        ({"qty": 1, "order_type": "limit"}, "needs limit_price"),
        ({"qty": 1, "order_type": "stop"}, "needs stop_price"),
        ({"qty": 1, "order_type": "trailing_stop"}, "needs trail_percent"),
        ({"qty": -1}, "qty must be greater than 0"),
        ({"qty": 1, "symbol": "AAPL; DROP"}, "is not a stock symbol"),
    ],
)
async def test_invalid_orders_are_refused_before_sending(
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, object],
    message: str,
) -> None:
    """Malformed orders are explained and never sent."""
    requests = _api(monkeypatch, lambda _: httpx.Response(200, json={}))
    arguments: dict[str, object] = {"symbol": "AAPL", "side": "buy", **kwargs}
    assert message in await _tools().place_paper_order(**arguments)  # type: ignore[arg-type]
    assert requests == []


@pytest.mark.asyncio
async def test_order_rejection_carries_alpacas_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alpaca's own reason for refusing an order reaches the agent."""
    _api(monkeypatch, lambda _: httpx.Response(403, json={"code": 40310000, "message": "insufficient buying power"}))
    result = await _tools().place_paper_order(symbol="AAPL", side="buy", qty=1000)
    assert result == "Alpaca refused the request: insufficient buying power."


@pytest.mark.asyncio
async def test_cancel_checks_the_order_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancel sends DELETE for a UUID and refuses anything else."""
    requests = _api(monkeypatch, lambda _: httpx.Response(204))
    assert "UUID" in await _tools().cancel_paper_order("../account")
    assert json.loads(await _tools().cancel_paper_order(ORDER_ID)) == {"paper": True, "cancelled": ORDER_ID}
    assert [(r.method, r.url.path) for r in requests] == [("DELETE", f"/v2/orders/{ORDER_ID}")]


@pytest.mark.asyncio
async def test_close_position_partially(monkeypatch: pytest.MonkeyPatch) -> None:
    """Closing part of a crypto position uses the pair without its slash and passes the percentage."""
    requests = _api(monkeypatch, lambda _: httpx.Response(200, json={"id": ORDER_ID}))
    await _tools().close_paper_position("BTC/USD", percentage=50)
    assert requests[0].method == "DELETE"
    assert requests[0].url.path == "/v2/positions/BTCUSD"
    assert dict(requests[0].url.params) == {"percentage": "50"}


@pytest.mark.asyncio
async def test_snapshot_splits_stocks_and_crypto(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stocks and crypto pairs go to their own data endpoints, stocks on the IEX feed."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/stocks/snapshots":
            return httpx.Response(200, json={"AAPL": {"latestTrade": {"p": 190.1}}})
        return httpx.Response(200, json={"snapshots": {"BTC/USD": {"latestTrade": {"p": 90000}}}})

    requests = _api(monkeypatch, respond)
    result = json.loads(await _tools().get_market_snapshot("AAPL, btc/usd"))
    assert set(result["snapshots"]) == {"AAPL", "BTC/USD"}
    assert requests[0].url.host == "data.alpaca.markets"
    assert dict(requests[0].url.params) == {"symbols": "AAPL", "feed": "iex"}
    assert requests[1].url.path == "/v1beta3/crypto/us/snapshots"
    assert dict(requests[1].url.params) == {"symbols": "BTC/USD"}


@pytest.mark.asyncio
async def test_stock_bars_use_the_configured_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stock bars use the configured feed, split-adjusted, with the limit capped."""
    requests = _api(monkeypatch, lambda _: httpx.Response(200, json={"bars": [{"c": 1}]}))
    result = json.loads(
        await AlpacaTools(api_key=KEY, secret_key=SECRET, stock_feed="SIP").get_price_bars("MSFT", limit=5000),
    )
    assert result == {"symbol": "MSFT", "timeframe": "1Day", "bars": [{"c": 1}]}
    assert requests[0].url.path == "/v2/stocks/MSFT/bars"
    assert dict(requests[0].url.params) == {"timeframe": "1Day", "limit": "1000", "feed": "sip", "adjustment": "all"}
