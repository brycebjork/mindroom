"""Function Health tool requests and responses against a fake member API."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest

from mindroom.custom_tools import function_health
from mindroom.custom_tools.function_health import FunctionHealthTools
from mindroom.tools.function_health import function_health_tools

if TYPE_CHECKING:
    from collections.abc import Callable

EMAIL = "member@example.com"
PASSWORD = "test-password"  # noqa: S105

REPORT = {
    "data": {
        "biomarkerResultsRecord": [
            {
                "biomarker": {"id": "b1", "name": "Vitamin D, 25-OH", "whyItMatters": "Bones and immunity."},
                "currentResult": {
                    "id": "r1",
                    "dateOfService": "2026-10-20T00:00:00",
                    "calculatedResult": "28",
                    "displayResult": "28",
                    "inRange": False,
                    "requisitionId": "q1",
                },
                "outOfRangeType": "LOW",
                "units": "ng/mL",
                "optimalRange": "40-80",
                "rangeString": "30-100",
            },
            {
                "biomarker": {"id": "b2", "name": "LDL Cholesterol"},
                "currentResult": {"id": "r2", "dateOfService": "2026-10-20", "displayResult": "92", "inRange": True},
                "outOfRangeType": "",
                "units": "mg/dL",
                "optimalRange": "<100",
                "rangeString": "<100",
            },
            {"biomarker": {"id": "b3", "name": "Lead"}, "currentResult": None},
        ],
    },
}
CATEGORIES = [
    {"categoryName": "Heart", "biomarkers": [{"name": "LDL Cholesterol"}]},
    {"categoryName": "Nutrients", "biomarkers": [{"name": "Vitamin D, 25-OH"}]},
]
BIOMARKERS = [
    {
        "name": "Vitamin D, 25-OH",
        "categories": [{"categoryName": "Nutrients"}],
        "sexDetails": [
            {
                "sex": "All",
                "oneLineDescription": "Measures vitamin D.",
                "optimalRangeLow": "40",
                "optimalRangeHigh": "80",
                "questRefRangeLow": "30",
                "questRefRangeHigh": "100",
            },
        ],
    },
    {"name": "LDL Cholesterol", "categories": [{"categoryName": "Heart"}], "sexDetails": []},
    {"name": "HDL Cholesterol", "categories": [{"categoryName": "Heart"}], "sexDetails": []},
]


def _ok(payload: object) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _default(request: httpx.Request) -> httpx.Response:
    path = request.url.path.removeprefix("/api/v1")
    if path == "/login":
        return _ok({"idToken": "token-1", "refreshToken": "r", "expiresIn": "3600"})
    routes = {
        "/results-report": REPORT,
        "/categories": CATEGORIES,
        "/biomarkers": BIOMARKERS,
        "/user": {"fname": "Ana", "lname": "Lee", "dob": "1990-01-01", "patientContactInfo": {"phoneNumber": "555"}},
    }
    if path in routes:
        return _ok(routes[path])
    return httpx.Response(404, json={"detail": "Not found"})


@pytest.fixture(autouse=True)
def _clear_tokens() -> None:
    function_health._tokens.clear()


def _api(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[httpx.Request], httpx.Response] = _default,
) -> list[httpx.Request]:
    """Route the tool's HTTP clients to a fake Function Health API and return the requests it receives."""
    requests: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return respond(request)

    def client(**kwargs: object) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(function_health.httpx, "AsyncClient", client)
    return requests


def _tools() -> FunctionHealthTools:
    return FunctionHealthTools(email=EMAIL, password=PASSWORD)


def test_registered_factory_returns_the_toolkit() -> None:
    """The registry builds the toolkit with every function."""
    assert function_health_tools() is FunctionHealthTools
    assert set(_tools().functions) == {
        "get_biomarker",
        "get_categories",
        "get_clinician_notes",
        "get_health_scores",
        "get_lab_results",
        "get_profile",
        "get_recommendations",
        "get_test_status",
    }


@pytest.mark.asyncio
async def test_missing_credentials_explain_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a sign-in the tool says what to save and sends nothing."""
    requests = _api(monkeypatch)
    result = await FunctionHealthTools().get_lab_results()
    assert "not configured" in result
    assert requests == []


@pytest.mark.asyncio
async def test_lab_results_sign_in_once_and_send_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first call signs in with the saved email and password; later calls reuse the token."""
    requests = _api(monkeypatch)
    tools = _tools()
    first = json.loads(await tools.get_lab_results())
    await tools.get_lab_results()
    logins = [request for request in requests if request.url.path.endswith("/login")]
    assert len(logins) == 1
    assert json.loads(logins[0].content) == {"email": EMAIL, "password": PASSWORD}
    report_request = next(request for request in requests if request.url.path.endswith("/results-report"))
    assert report_request.headers["Authorization"] == "Bearer token-1"
    assert report_request.headers["fe-app-version"]
    assert first["count"] == 2
    assert first["results"][1] == {
        "biomarker": "Vitamin D, 25-OH",
        "value": "28",
        "units": "ng/mL",
        "date": "2026-10-20",
        "in_optimal_range": False,
        "out_of_range": "LOW",
        "optimal_range": "40-80",
        "lab_reference_range": "30-100",
    }


@pytest.mark.asyncio
async def test_lab_results_filter_by_category_search_and_range(monkeypatch: pytest.MonkeyPatch) -> None:
    """Category, name words, and out-of-range filters narrow the results."""
    _api(monkeypatch)
    tools = _tools()
    heart = json.loads(await tools.get_lab_results(category="heart"))
    assert [row["biomarker"] for row in heart["results"]] == ["LDL Cholesterol"]
    vitamin = json.loads(await tools.get_lab_results(search="vitamin d"))
    assert [row["biomarker"] for row in vitamin["results"]] == ["Vitamin D, 25-OH"]
    out = json.loads(await tools.get_lab_results(out_of_range_only=True))
    assert [row["biomarker"] for row in out["results"]] == ["Vitamin D, 25-OH"]
    unknown = await tools.get_lab_results(category="Liver")
    assert "no category called 'Liver'" in unknown
    assert "Heart, Nutrients" in unknown


@pytest.mark.asyncio
async def test_expired_token_signs_in_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 401 drops the cached token, signs in again, and retries once."""
    tokens = iter(["old", "new"])

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/login"):
            return _ok({"idToken": next(tokens), "expiresIn": "3600"})
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401)
        return _ok(REPORT)

    requests = _api(monkeypatch, respond)
    result = json.loads(await _tools().get_lab_results())
    assert result["count"] == 2
    assert [request.url.path.rsplit("/", 1)[-1] for request in requests] == [
        "login",
        "results-report",
        "login",
        "results-report",
    ]


@pytest.mark.asyncio
async def test_rejected_sign_in_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wrong credentials return Function's message and a hint, without the password."""
    _api(monkeypatch, lambda _request: httpx.Response(400, json={"detail": "Incorrect username or password"}))
    result = await _tools().get_profile()
    assert "Incorrect username or password" in result
    assert PASSWORD not in result


@pytest.mark.asyncio
async def test_biomarker_details_and_ambiguity(monkeypatch: pytest.MonkeyPatch) -> None:
    """A unique name returns ranges and the latest result; a vague one lists the matches."""
    _api(monkeypatch)
    tools = _tools()
    detail = json.loads(await tools.get_biomarker("vitamin d"))
    assert detail["why_it_matters"] == "Bones and immunity."
    assert detail["ranges_by_sex"][0]["optimal_low"] == "40"
    assert detail["latest_result"]["value"] == "28"
    ambiguous = json.loads(await tools.get_biomarker("cholesterol"))
    assert ambiguous == {"ambiguous": True, "matches": ["HDL Cholesterol", "LDL Cholesterol"]}
    exact = json.loads(await tools.get_biomarker("LDL Cholesterol"))
    assert exact["latest_result"]["value"] == "92"
    assert "no biomarker" in await tools.get_biomarker("zinc")


@pytest.mark.asyncio
async def test_categories_count_out_of_range(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each category lists its tested count and out-of-range biomarkers."""
    _api(monkeypatch)
    result = json.loads(await _tools().get_categories())
    assert result["categories"] == [
        {"category": "Heart", "tested": 1, "out_of_range": []},
        {"category": "Nutrients", "tested": 1, "out_of_range": ["Vitamin D, 25-OH"]},
    ]


@pytest.mark.asyncio
async def test_missing_data_is_reported_plainly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Endpoints that 404 for a new account return a plain sentence or empty lists."""
    _api(monkeypatch)
    tools = _tools()
    assert "no recommendations" in await tools.get_recommendations()
    assert "no clinician notes" in await tools.get_clinician_notes()
    assert json.loads(await tools.get_health_scores()) == {"biological_age": None, "bmi": None}
    assert json.loads(await tools.get_test_status()) == {
        "waiting_for_results": [],
        "completed_rounds": [],
        "upcoming_visits": [],
    }


@pytest.mark.asyncio
async def test_profile_leaves_out_contact_details(monkeypatch: pytest.MonkeyPatch) -> None:
    """The profile keeps name and birth date but not phone or address."""
    _api(monkeypatch)
    result = json.loads(await _tools().get_profile())
    assert result == {"fname": "Ana", "lname": "Lee", "dob": "1990-01-01"}
