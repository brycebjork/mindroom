"""Paper trading on Alpaca: a simulated brokerage account for practicing stock and crypto trades with fake money.

Wire contract: https://docs.alpaca.markets/reference (Trading API v2 and Market Data API).
The trading base URL is fixed to the paper endpoint, so live keys are rejected there and real money is never reached.
Market data uses the free IEX feed for stocks unless the tool's `stock_feed` setting says otherwise.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal
from urllib.parse import quote

import httpx

from mindroom.tool_system.authoring import Toolkit, tool

_TRADING_URL = "https://paper-api.alpaca.markets"
_DATA_URL = "https://data.alpaca.markets"
_TIMEOUT_SECONDS = 30.0
_MAX_SYMBOLS = 50
_MAX_ORDERS = 500
_MAX_BARS = 1000
_FULL_PERCENT = 100
_SYMBOL = re.compile(r"^[A-Z0-9.]{1,15}(/[A-Z0-9]{2,10})?$")
_UUID = re.compile(r"^[0-9a-fA-F-]{36}$")

_Side = Literal["buy", "sell"]
_OrderType = Literal["market", "limit", "stop", "stop_limit", "trailing_stop"]
_TimeInForce = Literal["day", "gtc", "opg", "cls", "ioc", "fok"]
_OrderStatus = Literal["open", "closed", "all"]
_Timeframe = Literal["1Min", "5Min", "15Min", "1Hour", "1Day", "1Week", "1Month"]


class _AlpacaError(Exception):
    """A request to Alpaca failed; the message tells the user what to do."""


def _dump(payload: object) -> str:
    return json.dumps(payload, separators=(",", ":"), default=str)


def _symbol(text: str) -> str:
    symbol = text.strip().upper()
    if not _SYMBOL.match(symbol):
        msg = f"'{text}' is not a stock symbol (AAPL, BRK.B) or crypto pair (BTC/USD)."
        raise _AlpacaError(msg)
    return symbol


def _symbols(text: str) -> list[str]:
    symbols = [_symbol(part) for part in text.split(",") if part.strip()]
    if not symbols:
        msg = "Give at least one symbol."
        raise _AlpacaError(msg)
    if len(symbols) > _MAX_SYMBOLS:
        msg = f"Give at most {_MAX_SYMBOLS} symbols at once."
        raise _AlpacaError(msg)
    return list(dict.fromkeys(symbols))


def _is_crypto(symbol: str) -> bool:
    return "/" in symbol


def _positive(value: float | None, name: str) -> str | None:
    """Return ``value`` as the decimal string Alpaca expects, or None when it is unset."""
    if value is None:
        return None
    if not value > 0:
        msg = f"{name} must be greater than 0."
        raise _AlpacaError(msg)
    return format(value, "f").rstrip("0").rstrip(".")


def _error_detail(response: httpx.Response) -> str:
    """Return ``": <Alpaca's error message>"``, or nothing when the response carries none."""
    try:
        payload = response.json()
    except ValueError:
        return ""
    message = payload.get("message") if isinstance(payload, dict) else None
    return f": {str(message)[:300]}" if message else ""


def _order_body(
    symbol: str,
    side: str,
    *,
    qty: float | None,
    notional: float | None,
    order_type: str,
    time_in_force: str | None,
    limit_price: float | None,
    stop_price: float | None,
    trail_percent: float | None,
    extended_hours: bool,
) -> dict[str, Any]:
    """Return the JSON body of one order, raising ``_AlpacaError`` when its fields do not fit together."""
    ticker = _symbol(symbol)
    if (qty is None) == (notional is None):
        msg = "Give exactly one of qty or notional."
        raise _AlpacaError(msg)
    if order_type in ("limit", "stop_limit") and limit_price is None:
        msg = f"A {order_type} order needs limit_price."
        raise _AlpacaError(msg)
    if order_type in ("stop", "stop_limit") and stop_price is None:
        msg = f"A {order_type} order needs stop_price."
        raise _AlpacaError(msg)
    if order_type == "trailing_stop" and trail_percent is None:
        msg = "A trailing_stop order needs trail_percent."
        raise _AlpacaError(msg)
    body: dict[str, Any] = {
        "symbol": ticker,
        "side": side,
        "type": order_type,
        "time_in_force": time_in_force or ("gtc" if _is_crypto(ticker) else "day"),
    }
    fields = {
        "qty": _positive(qty, "qty"),
        "notional": _positive(notional, "notional"),
        "limit_price": _positive(limit_price, "limit_price"),
        "stop_price": _positive(stop_price, "stop_price"),
        "trail_percent": _positive(trail_percent, "trail_percent"),
    }
    body.update({key: value for key, value in fields.items() if value is not None})
    if extended_hours:
        body["extended_hours"] = True
    return body


def _close_params(qty: float | None, percentage: float | None) -> dict[str, str]:
    """Return the query of a position close, raising ``_AlpacaError`` for conflicting or out-of-range amounts."""
    if qty is not None and percentage is not None:
        msg = "Give qty or percentage, not both."
        raise _AlpacaError(msg)
    if percentage is not None and percentage > _FULL_PERCENT:
        msg = "percentage must be at most 100."
        raise _AlpacaError(msg)
    values = {"qty": _positive(qty, "qty"), "percentage": _positive(percentage, "percentage")}
    return {key: value for key, value in values.items() if value is not None}


class AlpacaTools(Toolkit):
    """Trade stocks and crypto with simulated money in an Alpaca paper account, and read market data."""

    name = "alpaca"
    instructions = (
        "This is an Alpaca PAPER account: simulated money for practicing strategies, never real funds. "
        "Say so when reporting trades or balances. "
        "Prices, quantities, and balances are decimal strings in US dollars; times are UTC ISO 8601. "
        "Stocks trade in market hours (check `get_market_clock`); crypto pairs such as BTC/USD trade around the clock "
        "and take time_in_force gtc or ioc. "
        "Use `qty` for a number of shares or coins, or `notional` for a dollar amount (market or limit day orders only). "
        "Check `get_market_snapshot` and `get_paper_account` buying power before placing an order, "
        "and confirm with `get_paper_orders` that it filled."
    )

    def __init__(
        self,
        api_key: str | None = None,
        secret_key: str | None = None,
        stock_feed: str | None = None,
    ) -> None:
        """Store the paper API key pair and the stock data feed."""
        self._api_key = (api_key or "").strip()
        self._secret_key = (secret_key or "").strip()
        self._stock_feed = (stock_feed or "iex").strip().lower() or "iex"
        super().__init__()

    def _client(self) -> httpx.AsyncClient:
        if not self._api_key or not self._secret_key:
            msg = (
                "Alpaca is not configured: in the Alpaca dashboard, switch to your Paper account, generate API keys, "
                "and save the key ID and secret in this tool's settings."
            )
            raise _AlpacaError(msg)
        return httpx.AsyncClient(
            headers={
                "APCA-API-KEY-ID": self._api_key,
                "APCA-API-SECRET-KEY": self._secret_key,
                "accept": "application/json",
            },
            timeout=_TIMEOUT_SECONDS,
        )

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        params: dict[str, str | int] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:  # noqa: ANN401
        """Return the decoded JSON of one request, raising ``_AlpacaError`` with what went wrong."""
        try:
            response = await client.request(method, url, params=params, json=body)
        except httpx.HTTPError as exc:
            msg = f"Could not reach Alpaca: {type(exc).__name__}"
            raise _AlpacaError(msg) from None
        status = response.status_code
        if status in (httpx.codes.OK, httpx.codes.CREATED, httpx.codes.MULTI_STATUS):
            return response.json() if response.content else {}
        if status == httpx.codes.NO_CONTENT:
            return {}
        detail = _error_detail(response)
        if status == httpx.codes.UNAUTHORIZED:
            msg = (
                "Alpaca rejected the API keys. This tool only works with Paper account keys "
                "(generate them while the Alpaca dashboard shows your Paper account), saved in the tool's settings."
            )
        elif status == httpx.codes.FORBIDDEN:
            msg = f"Alpaca refused the request{detail}."
        elif status == httpx.codes.NOT_FOUND:
            msg = f"Alpaca has nothing matching that{detail}."
        elif status == httpx.codes.UNPROCESSABLE_ENTITY:
            msg = f"Alpaca rejected the order or parameters{detail}."
        elif status == httpx.codes.TOO_MANY_REQUESTS:
            msg = "Alpaca is rate-limiting requests; try again in a minute."
        else:
            msg = f"Alpaca returned HTTP {status}{detail}."
        raise _AlpacaError(msg)

    async def _trading(self, method: str, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        async with self._client() as client:
            return await self._request(client, method, f"{_TRADING_URL}{path}", **kwargs)

    @tool
    async def get_paper_account(self) -> str:
        """Get the paper account's cash, buying power, equity, today's change, and status."""
        try:
            account = await self._trading("GET", "/v2/account")
        except _AlpacaError as exc:
            return str(exc)
        keys = (
            "account_number",
            "status",
            "currency",
            "cash",
            "buying_power",
            "equity",
            "last_equity",
            "long_market_value",
            "short_market_value",
            "portfolio_value",
            "pattern_day_trader",
            "daytrade_count",
            "trading_blocked",
            "crypto_status",
        )
        summary = {key: account.get(key) for key in keys if account.get(key) is not None}
        try:
            change = float(account["equity"]) - float(account["last_equity"])
            summary["change_today"] = f"{change:.2f}"
        except (KeyError, TypeError, ValueError):
            pass
        return _dump({"paper": True, **summary})

    @tool
    async def get_paper_positions(self) -> str:
        """Get every open position with quantity, average cost, market value, and unrealized profit or loss."""
        try:
            positions = await self._trading("GET", "/v2/positions")
        except _AlpacaError as exc:
            return str(exc)
        return _dump({"paper": True, "positions": positions})

    @tool
    async def get_paper_orders(self, status: _OrderStatus = "open", limit: int = 50, symbols: str | None = None) -> str:
        """Get orders, newest first.

        Args:
            status: open (not yet filled or cancelled), closed (filled, cancelled, expired, rejected), or all.
            limit: How many orders to return, at most 500.
            symbols: Optional comma-separated symbols to filter by.

        """
        params: dict[str, str | int] = {"status": status, "limit": max(1, min(limit, _MAX_ORDERS)), "direction": "desc"}
        try:
            if symbols:
                params["symbols"] = ",".join(_symbols(symbols))
            orders = await self._trading("GET", "/v2/orders", params=params)
        except _AlpacaError as exc:
            return str(exc)
        return _dump({"paper": True, "orders": orders})

    @tool
    async def place_paper_order(
        self,
        symbol: str,
        side: _Side,
        qty: float | None = None,
        notional: float | None = None,
        order_type: _OrderType = "market",
        time_in_force: _TimeInForce | None = None,
        limit_price: float | None = None,
        stop_price: float | None = None,
        trail_percent: float | None = None,
        extended_hours: bool = False,
    ) -> str:
        """Place a buy or sell order in the paper account.

        Args:
            symbol: Stock symbol (AAPL) or crypto pair (BTC/USD).
            side: buy or sell.
            qty: Number of shares or coins; fractions are allowed. Give qty or notional, not both.
            notional: Dollar amount to buy or sell instead of qty (market or limit orders only).
            order_type: market, limit, stop, stop_limit, or trailing_stop.
            time_in_force: day, gtc, opg, cls, ioc, or fok. Defaults to day for stocks and gtc for crypto.
            limit_price: Required for limit and stop_limit orders.
            stop_price: Required for stop and stop_limit orders.
            trail_percent: Required for trailing_stop orders, as a percent such as 5.
            extended_hours: Allow a limit day order to fill in pre- and after-market hours.

        """
        try:
            body = _order_body(
                symbol,
                side,
                qty=qty,
                notional=notional,
                order_type=order_type,
                time_in_force=time_in_force,
                limit_price=limit_price,
                stop_price=stop_price,
                trail_percent=trail_percent,
                extended_hours=extended_hours,
            )
            order = await self._trading("POST", "/v2/orders", body=body)
        except _AlpacaError as exc:
            return str(exc)
        return _dump({"paper": True, "order": order})

    @tool
    async def cancel_paper_order(self, order_id: str) -> str:
        """Cancel one open order.

        Args:
            order_id: The order's id from `get_paper_orders` or `place_paper_order`.

        """
        if not _UUID.match(order_id.strip()):
            return "order_id must be an Alpaca order id (a UUID)."
        try:
            await self._trading("DELETE", f"/v2/orders/{order_id.strip()}")
        except _AlpacaError as exc:
            return str(exc)
        return _dump({"paper": True, "cancelled": order_id.strip()})

    @tool
    async def close_paper_position(self, symbol: str, qty: float | None = None, percentage: float | None = None) -> str:
        """Sell (or buy back) an open position at market, in full or in part.

        Args:
            symbol: Stock symbol or crypto pair of the position.
            qty: Number of shares or coins to close; omit both qty and percentage to close it all.
            percentage: Percent of the position to close, such as 50; give qty or percentage, not both.

        """
        try:
            ticker = _symbol(symbol)
            params = _close_params(qty, percentage)
            order = await self._trading("DELETE", f"/v2/positions/{quote(ticker.replace('/', ''))}", params=params)
        except _AlpacaError as exc:
            return str(exc)
        return _dump({"paper": True, "order": order})

    @tool
    async def get_paper_portfolio_history(self, period: str = "1M", timeframe: str = "1D") -> str:
        """Get the paper account's equity and profit or loss over time.

        Args:
            period: Length such as 1D, 1W, 1M, 3M, 1A (a year), or all.
            timeframe: Spacing of points: 1Min, 5Min, 15Min, 1H, or 1D.

        """
        try:
            history = await self._trading(
                "GET",
                "/v2/account/portfolio/history",
                params={"period": period, "timeframe": timeframe},
            )
        except _AlpacaError as exc:
            return str(exc)
        return _dump({"paper": True, **history})

    @tool
    async def get_market_clock(self) -> str:
        """Get whether the US stock market is open now and when it next opens and closes."""
        try:
            clock = await self._trading("GET", "/v2/clock")
        except _AlpacaError as exc:
            return str(exc)
        return _dump(clock)

    @tool
    async def get_asset_info(self, symbol: str) -> str:
        """Get whether a stock or crypto pair is tradable on Alpaca, fractionable, shortable, and its exchange.

        Args:
            symbol: Stock symbol (AAPL) or crypto pair (BTC/USD).

        """
        try:
            ticker = _symbol(symbol)
            asset = await self._trading("GET", f"/v2/assets/{quote(ticker, safe='')}")
        except _AlpacaError as exc:
            return str(exc)
        return _dump(asset)

    @tool
    async def get_market_snapshot(self, symbols: str) -> str:
        """Get the latest trade, quote, and today's and yesterday's daily bars for stocks or crypto pairs.

        Args:
            symbols: Comma-separated stock symbols and crypto pairs, such as "AAPL,MSFT,BTC/USD".

        """
        try:
            tickers = _symbols(symbols)
            stocks = [ticker for ticker in tickers if not _is_crypto(ticker)]
            crypto = [ticker for ticker in tickers if _is_crypto(ticker)]
            snapshots: dict[str, Any] = {}
            async with self._client() as client:
                if stocks:
                    payload = await self._request(
                        client,
                        "GET",
                        f"{_DATA_URL}/v2/stocks/snapshots",
                        params={"symbols": ",".join(stocks), "feed": self._stock_feed},
                    )
                    snapshots.update(payload)
                if crypto:
                    payload = await self._request(
                        client,
                        "GET",
                        f"{_DATA_URL}/v1beta3/crypto/us/snapshots",
                        params={"symbols": ",".join(crypto)},
                    )
                    snapshots.update(payload.get("snapshots") or {})
        except _AlpacaError as exc:
            return str(exc)
        return _dump({"snapshots": snapshots, "stock_feed": self._stock_feed})

    @tool
    async def get_price_bars(
        self,
        symbol: str,
        timeframe: _Timeframe = "1Day",
        start: str | None = None,
        end: str | None = None,
        limit: int = 100,
    ) -> str:
        """Get historical price bars (open, high, low, close, volume) for one stock or crypto pair, oldest first.

        Args:
            symbol: Stock symbol (AAPL) or crypto pair (BTC/USD).
            timeframe: 1Min, 5Min, 15Min, 1Hour, 1Day, 1Week, or 1Month.
            start: Optional start, YYYY-MM-DD or RFC 3339; Alpaca's default is the start of today.
            end: Optional end, YYYY-MM-DD or RFC 3339.
            limit: Most bars to return, at most 1000.

        """
        params: dict[str, str | int] = {"timeframe": timeframe, "limit": max(1, min(limit, _MAX_BARS))}
        if start:
            params["start"] = start
        if end:
            params["end"] = end
        try:
            ticker = _symbol(symbol)
            async with self._client() as client:
                if _is_crypto(ticker):
                    payload = await self._request(
                        client,
                        "GET",
                        f"{_DATA_URL}/v1beta3/crypto/us/bars",
                        params={**params, "symbols": ticker},
                    )
                    bars = (payload.get("bars") or {}).get(ticker) or []
                else:
                    payload = await self._request(
                        client,
                        "GET",
                        f"{_DATA_URL}/v2/stocks/{quote(ticker)}/bars",
                        params={**params, "feed": self._stock_feed, "adjustment": "all"},
                    )
                    bars = payload.get("bars") or []
        except _AlpacaError as exc:
            return str(exc)
        return _dump({"symbol": ticker, "timeframe": timeframe, "bars": bars})
