"""Lab results, biomarker ranges, recommendations, and clinician notes from a Function Health membership.

Function Health has no public API for members.
Its official AI connector shares only summary counts, so this tool signs in like the member web app
(https://my.functionhealth.com) with the member's email and password and reads the same JSON the app shows.
The endpoints are undocumented and can change; they were first mapped by
https://github.com/bogini/function-health-exporter and https://github.com/daveremy/function-health-mcp.
The tool only reads: it never books, cancels, or changes anything in the account.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

import httpx

from mindroom.tool_system.authoring import Toolkit, tool

_BASE_URL = "https://member-app-mid.functionhealth.com/api/v1"
_TIMEOUT_SECONDS = 30.0
# The backend checks the web app's version header; raise it if Function starts rejecting requests.
_APP_VERSION = "0.84.0"
_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "fe-app-version": _APP_VERSION,
    "referer": "https://my.functionhealth.com/",
    "x-backend-skip-cache": "true",
}
# Sign in again this many seconds before Function's ID token (1 hour) expires.
_EXPIRY_MARGIN_SECONDS = 300
_DEFAULT_TOKEN_SECONDS = 3600
_PROFILE_FIELDS = ("fname", "lname", "preferredName", "biologicalSex", "dob", "dateJoined", "patientMembership")

# ID tokens by account, so each tool call does not sign in again: {account key: (token, expires at)}.
_tokens: dict[str, tuple[str, float]] = {}
_token_lock = asyncio.Lock()


class _FunctionHealthError(Exception):
    """A request to Function Health failed; the message tells the user what to do."""


def _dump(value: Any) -> str:  # noqa: ANN401
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _error_detail(response: httpx.Response) -> str:
    """Return ``": <Function's error message>"``, or nothing when the response carries none."""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    detail = payload.get("detail") or payload.get("message") or payload.get("error")
    return f": {str(detail)[:300]}" if detail else ""


def _words_match(words: list[str], text: str) -> bool:
    lowered = text.lower()
    return all(word in lowered for word in words)


def _result_row(record: dict[str, Any]) -> dict[str, Any] | None:
    """Return one biomarker's latest result in a compact form, or None when it has no result yet."""
    biomarker = record.get("biomarker") or {}
    current = record.get("currentResult") or {}
    if not current:
        return None
    row = {
        "biomarker": biomarker.get("name"),
        "value": current.get("displayResult") or current.get("calculatedResult"),
        "units": record.get("units"),
        "date": str(current.get("dateOfService") or "")[:10] or None,
        "in_optimal_range": current.get("inRange"),
        "out_of_range": record.get("outOfRangeType") or None,
        "optimal_range": record.get("optimalRange"),
        "lab_reference_range": record.get("rangeString"),
    }
    return {key: value for key, value in row.items() if value not in (None, "")}


class FunctionHealthTools(Toolkit):
    """Read a Function Health member's lab results, biomarker ranges, recommendations, and clinician notes."""

    name = "function_health"
    instructions = (
        "Function Health shows only each biomarker's latest result; earlier test rounds are not available here. "
        "`in_optimal_range` is Function's own optimal range, which is often narrower than the lab's reference range "
        "(`lab_reference_range`), so say which range a value is outside of. "
        "These are the user's private medical results: do not copy them into shared rooms or files others can read, "
        "and suggest discussing concerning values with a clinician rather than diagnosing."
    )

    def __init__(self, email: str | None = None, password: str | None = None) -> None:
        """Store the Function Health sign-in."""
        self._email = (email or "").strip()
        self._password = password or ""
        self._account_key = hashlib.sha256(f"{self._email.lower()}\0{self._password}".encode()).hexdigest()
        super().__init__()

    async def _sign_in(self, client: httpx.AsyncClient) -> str:
        """Return an ID token for the account, signing in only when no fresh one is cached."""
        if not self._email or not self._password:
            msg = (
                "Function Health is not configured: save the email and password you use at "
                "https://my.functionhealth.com in the tool's settings."
            )
            raise _FunctionHealthError(msg)
        async with _token_lock:
            cached = _tokens.get(self._account_key)
            if cached and cached[1] > time.monotonic():
                return cached[0]
            try:
                response = await client.post(
                    f"{_BASE_URL}/login",
                    json={"email": self._email, "password": self._password},
                )
            except httpx.HTTPError as exc:
                msg = f"Could not reach Function Health: {type(exc).__name__}"
                raise _FunctionHealthError(msg) from None
            if response.status_code in (httpx.codes.BAD_REQUEST, httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
                msg = (
                    f"Function Health refused the sign-in{_error_detail(response)}. "
                    "Check the email and password in the tool's settings; an account that signs in with Google "
                    "or Apple needs a password set at https://my.functionhealth.com first."
                )
                raise _FunctionHealthError(msg)
            if response.status_code != httpx.codes.OK:
                msg = f"Function Health sign-in returned HTTP {response.status_code}{_error_detail(response)}."
                raise _FunctionHealthError(msg)
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            token = payload.get("idToken") if isinstance(payload, dict) else None
            if not token:
                msg = "Function Health's sign-in answer had no token; its sign-in may have changed."
                raise _FunctionHealthError(msg)
            try:
                lifetime = int(payload.get("expiresIn") or _DEFAULT_TOKEN_SECONDS)
            except (TypeError, ValueError):
                lifetime = _DEFAULT_TOKEN_SECONDS
            _tokens[self._account_key] = (token, time.monotonic() + max(lifetime - _EXPIRY_MARGIN_SECONDS, 60))
            return token

    async def _get(self, client: httpx.AsyncClient, path: str, *, missing_ok: bool = False) -> Any:  # noqa: ANN401
        """Return the decoded JSON of one GET, signing in again once if the token was rejected.

        With ``missing_ok``, a 404 (Function's answer when an account has no data of that kind yet) returns None.
        """
        for attempt in range(2):
            token = await self._sign_in(client)
            try:
                response = await client.get(f"{_BASE_URL}{path}", headers={"Authorization": f"Bearer {token}"})
            except httpx.HTTPError as exc:
                msg = f"Could not reach Function Health: {type(exc).__name__}"
                raise _FunctionHealthError(msg) from None
            if response.status_code == httpx.codes.UNAUTHORIZED and attempt == 0:
                _tokens.pop(self._account_key, None)
                continue
            break
        status = response.status_code
        if status == httpx.codes.OK:
            try:
                return response.json()
            except ValueError:
                msg = f"Function Health answered {path} with something other than JSON."
                raise _FunctionHealthError(msg) from None
        if status == httpx.codes.NOT_FOUND and missing_ok:
            return None
        detail = _error_detail(response)
        if status in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
            msg = f"Function Health refused the request{detail}; sign in at https://my.functionhealth.com to check the account."
        elif status == httpx.codes.TOO_MANY_REQUESTS:
            msg = "Function Health is rate-limiting requests; try again in a minute."
        elif status == httpx.codes.UPGRADE_REQUIRED or (
            status == httpx.codes.BAD_REQUEST and "version" in detail.lower()
        ):
            msg = f"Function Health rejected the app version this tool sends{detail}; the tool needs an update."
        else:
            msg = f"Function Health returned HTTP {status} for {path}{detail}."
        raise _FunctionHealthError(msg)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(headers=_HEADERS, timeout=_TIMEOUT_SECONDS)

    async def _records(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        report = await self._get(client, "/results-report", missing_ok=True) or {}
        records = (report.get("data") or {}).get("biomarkerResultsRecord") if isinstance(report, dict) else None
        return [record for record in records or [] if isinstance(record, dict)]

    async def _category_members(self, client: httpx.AsyncClient) -> dict[str, set[str]]:
        """Return each category's name with the names of its biomarkers."""
        categories = await self._get(client, "/categories", missing_ok=True) or []
        return {
            str(category.get("categoryName")): {
                str(biomarker.get("name"))
                for biomarker in category.get("biomarkers") or []
                if isinstance(biomarker, dict)
            }
            for category in categories
            if isinstance(category, dict) and category.get("categoryName")
        }

    @tool
    async def get_lab_results(
        self,
        category: str | None = None,
        search: str | None = None,
        out_of_range_only: bool = False,
    ) -> str:
        """Get the latest result of every tested biomarker, with units, test date, and Function's optimal and the lab's reference range.

        Args:
            category: Only biomarkers of this category, such as "Heart", "Thyroid", or "Nutrients"; `get_categories` lists them.
            search: Only biomarkers whose name contains every word of this text, such as "vitamin d" or "ldl".
            out_of_range_only: Only results outside Function's optimal range.

        """
        try:
            async with self._client() as client:
                records = await self._records(client)
                members = await self._category_members(client) if category else {}
        except _FunctionHealthError as exc:
            return str(exc)
        rows = [row for row in map(_result_row, records) if row]
        if category:
            wanted = category.strip().lower()
            matching = [name for name in members if name.lower() == wanted] or [
                name for name in members if wanted in name.lower()
            ]
            if not matching:
                return f"Function Health has no category called {category!r}; it has: {', '.join(sorted(members))}."
            names = set().union(*(members[name] for name in matching))
            rows = [row for row in rows if row.get("biomarker") in names]
        if search:
            words = search.lower().split()
            rows = [row for row in rows if _words_match(words, str(row.get("biomarker", "")))]
        if out_of_range_only:
            rows = [row for row in rows if row.get("in_optimal_range") is False]
        rows.sort(key=lambda row: str(row.get("biomarker", "")).lower())
        if not rows:
            return "No lab results match." if records else "Function Health has no lab results for this account yet."
        return _dump({"count": len(rows), "results": rows})

    @tool
    async def get_biomarker(self, name: str) -> str:
        """Get what a biomarker measures and why it matters, its categories and ranges, and the latest result.

        Args:
            name: Words of the biomarker's name, such as "apob" or "vitamin d".

        """
        words = name.lower().split()
        if not words:
            return "name must name the biomarker."
        try:
            async with self._client() as client:
                definitions = await self._get(client, "/biomarkers", missing_ok=True) or []
                records = await self._records(client)
        except _FunctionHealthError as exc:
            return str(exc)
        matches = [
            item for item in definitions if isinstance(item, dict) and _words_match(words, str(item.get("name", "")))
        ]
        exact = [item for item in matches if str(item.get("name", "")).lower() == name.strip().lower()]
        matches = exact or matches
        if not matches:
            return f"Function Health has no biomarker matching {name!r}."
        if len(matches) > 1:
            return _dump({"ambiguous": True, "matches": sorted(str(item.get("name")) for item in matches)[:50]})
        definition = matches[0]
        record = next(
            (item for item in records if (item.get("biomarker") or {}).get("name") == definition.get("name")),
            {},
        )
        detail = {
            "name": definition.get("name"),
            "categories": [category.get("categoryName") for category in definition.get("categories") or []],
            "why_it_matters": (record.get("biomarker") or {}).get("whyItMatters"),
            "ranges_by_sex": [
                {
                    "sex": item.get("sex"),
                    "description": item.get("oneLineDescription"),
                    "optimal_low": item.get("optimalRangeLow"),
                    "optimal_high": item.get("optimalRangeHigh"),
                    "lab_reference_low": item.get("questRefRangeLow"),
                    "lab_reference_high": item.get("questRefRangeHigh"),
                }
                for item in definition.get("sexDetails") or []
            ],
            "latest_result": _result_row(record) if record else None,
        }
        return _dump(detail)

    @tool
    async def get_categories(self) -> str:
        """Get the biomarker categories, each with how many tested biomarkers are in and outside Function's optimal range."""
        try:
            async with self._client() as client:
                members = await self._category_members(client)
                records = await self._records(client)
        except _FunctionHealthError as exc:
            return str(exc)
        rows = [row for row in map(_result_row, records) if row]
        categories = []
        for category, names in sorted(members.items()):
            tested = [row for row in rows if row.get("biomarker") in names]
            out = sorted(str(row["biomarker"]) for row in tested if row.get("in_optimal_range") is False)
            categories.append({"category": category, "tested": len(tested), "out_of_range": out})
        return _dump({"categories": categories})

    @tool
    async def get_recommendations(self) -> str:
        """Get Function Health's personalized recommendations, such as foods, supplements, and follow-up tests."""
        try:
            async with self._client() as client:
                recommendations = await self._get(client, "/recommendations", missing_ok=True)
        except _FunctionHealthError as exc:
            return str(exc)
        if not recommendations:
            return "Function Health has no recommendations for this account yet."
        return _dump({"recommendations": recommendations})

    @tool
    async def get_clinician_notes(self) -> str:
        """Get the notes Function Health's clinicians wrote about the results, newest first."""
        try:
            async with self._client() as client:
                notes = await self._get(client, "/notes", missing_ok=True)
        except _FunctionHealthError as exc:
            return str(exc)
        if not notes:
            return "Function Health has no clinician notes for this account yet."
        if isinstance(notes, list):
            notes = sorted(
                notes,
                key=lambda note: str(note.get("createdAt", "")) if isinstance(note, dict) else "",
                reverse=True,
            )
        return _dump({"notes": notes})

    @tool
    async def get_health_scores(self) -> str:
        """Get Function Health's biological age estimate and BMI, when the account has enough results for them."""
        try:
            async with self._client() as client:
                age = await self._get(client, "/biological-calculations/biological-age", missing_ok=True)
                bmi = await self._get(client, "/biological-calculations/bmi", missing_ok=True)
        except _FunctionHealthError as exc:
            return str(exc)
        return _dump({"biological_age": age, "bmi": bmi})

    @tool
    async def get_test_status(self) -> str:
        """Get lab tests still waiting for results, completed test rounds, and upcoming scheduled lab visits."""
        try:
            async with self._client() as client:
                pending = await self._get(client, "/requisitions?pending=true", missing_ok=True)
                completed = await self._get(client, "/requisitions?pending=false", missing_ok=True)
                visits = await self._get(client, "/pending-schedules", missing_ok=True)
        except _FunctionHealthError as exc:
            return str(exc)
        return _dump(
            {
                "waiting_for_results": pending or [],
                "completed_rounds": completed or [],
                "upcoming_visits": visits or [],
            },
        )

    @tool
    async def get_profile(self) -> str:
        """Get the member's name, biological sex, date of birth, membership, and join date as Function Health has them."""
        try:
            async with self._client() as client:
                profile = await self._get(client, "/user", missing_ok=True) or {}
        except _FunctionHealthError as exc:
            return str(exc)
        return _dump({key: profile.get(key) for key in _PROFILE_FIELDS if profile.get(key) not in (None, "")})
