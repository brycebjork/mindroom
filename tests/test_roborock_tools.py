"""Roborock sign-in with emailed codes, session reuse, status summaries, history, and commands against fakes."""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from roborock.data import RoborockInCleaning, RoborockStateCode
from roborock.exceptions import RoborockInvalidCode, RoborockInvalidCredentials
from roborock.roborock_typing import RoborockCommand

from mindroom.credentials.manager import CredentialsManager
from mindroom.custom_tools import roborock
from mindroom.custom_tools.roborock import RoborockTools
from mindroom.tools.roborock import roborock_tools

if TYPE_CHECKING:
    from pathlib import Path

EMAIL = "home@example.org"
CODE = "123456"
USER_DATA = {"rriot": {"u": "u", "s": "s", "h": "h", "k": "k", "r": {"a": "https://api.example"}}, "token": "t"}
BASE_URL = "https://usiot.roborock.example"
TIME_ZONE = "America/Denver"


@dataclass
class _Cloud:
    """What the fake Roborock cloud has seen and how it behaves."""

    calls: list[tuple[Any, ...]] = field(default_factory=list)
    devices: list[Any] = field(default_factory=list)
    reject_session: bool = False
    code_device: str | None = None
    login_base_urls: list[str | None] = field(default_factory=list)


class _FakeApiClient:
    cloud: _Cloud

    def __init__(self, username: str, base_url: str | None = None, session: Any = None) -> None:  # noqa: ANN401, ARG002  # the real client's signature
        self.username = username
        self.requested_base_url = base_url
        self._device_identifier = secrets.token_urlsafe(16)  # random per client, like python-roborock

    async def request_code_v4(self) -> None:
        self.cloud.calls.append(("request_code", self.username))
        self.cloud.code_device = self._device_identifier

    async def code_login_v4(self, code: str) -> Any:  # noqa: ANN401
        self.cloud.calls.append(("code_login", code))
        self.cloud.login_base_urls.append(self.requested_base_url)
        # Like Roborock, accept a code only from the device id that requested it.
        if code != CODE or self._device_identifier != self.cloud.code_device:
            msg = "Invalid code"
            raise RoborockInvalidCode(msg)
        return roborock.UserData.from_dict(USER_DATA)

    @property
    async def base_url(self) -> str:
        return BASE_URL


class _Status:
    def __init__(self, state: RoborockStateCode, in_cleaning: RoborockInCleaning) -> None:
        self.state = state
        self.in_cleaning = in_cleaning
        self.battery = 74
        self.is_battery_charging = False
        self.clean_percent = 40
        self.clean_time = 1260
        self.square_meter_clean_area = 18.5
        self.error_code_name = "none"
        self.dock_error_status = None
        self.dock_state = None
        self.fan_speed_name = "balanced"
        self.water_mode_name = "moderate"
        self.current_cleaning_mode_name = "vac_and_mop"
        self.dust_bag_status = None
        self.clear_water_box_status = None
        self.dirty_water_box_status = None
        self.last_clean_t = 1764950400  # 2025-12-05 16:00 UTC

    async def refresh(self) -> None:
        return None


class _Command:
    def __init__(self, cloud: _Cloud) -> None:
        self.cloud = cloud

    async def send(self, command: RoborockCommand, params: Any = None) -> None:  # noqa: ANN401
        self.cloud.calls.append(("command", command, params))


class _Rooms:
    def __init__(self, cloud: _Cloud) -> None:
        self.cloud = cloud
        self.rooms = [SimpleNamespace(segment_id=16, name="Kitchen"), SimpleNamespace(segment_id=17, name="Hallway")]

    async def refresh(self) -> None:
        return None

    async def clean_segments(self, segment_ids: list[int]) -> None:
        self.cloud.calls.append(("clean_segments", segment_ids))


class _CleanSummary:
    clean_count = 120
    clean_time = 360000
    square_meter_clean_area = 4100.0
    records = (1764950400, 1764864000)

    async def refresh(self) -> None:
        return None

    async def get_clean_record(self, record_id: int) -> Any:  # noqa: ANN401
        return SimpleNamespace(
            begin=record_id,
            end=record_id + 1800,
            duration=1740,
            square_meter_area=30.2,
            complete=1,
            start_type=None,
            finish_reason=None,
            error=0,
        )


def _device(cloud: _Cloud, name: str = "Qrevo", state: RoborockStateCode = RoborockStateCode.cleaning) -> Any:  # noqa: ANN401
    properties = SimpleNamespace(
        status=_Status(state, RoborockInCleaning.global_clean_not_complete),
        command=_Command(cloud),
        rooms=_Rooms(cloud),
        clean_summary=_CleanSummary(),
        consumables=SimpleNamespace(
            main_brush_time_left=36000,
            side_brush_time_left=-3600,
            filter_time_left=None,
            sensor_time_left=7200,
            refresh=_noop,
        ),
    )
    return SimpleNamespace(
        name=name,
        duid=f"duid-{name.lower()}",
        product=SimpleNamespace(model="roborock.vacuum.a110"),
        device_info=SimpleNamespace(online=True),
        is_connected=True,
        v1_properties=properties,
    )


async def _noop() -> None:
    return None


class _FakeManager:
    def __init__(self, cloud: _Cloud) -> None:
        self.cloud = cloud

    async def get_devices(self) -> list[Any]:
        return self.cloud.devices

    async def close(self) -> None:
        self.cloud.calls.append(("close",))


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> _Cloud:
    """Install a fake Roborock cloud and return it."""
    fake = _Cloud()
    monkeypatch.setattr(_FakeApiClient, "cloud", fake, raising=False)
    monkeypatch.setattr(roborock, "RoborockApiClient", _FakeApiClient)
    monkeypatch.setattr(roborock, "_caches", {})

    async def create_device_manager(params: Any, **kwargs: Any) -> _FakeManager:  # noqa: ANN401
        fake.calls.append(("connect", params.username, params.base_url))
        if fake.reject_session:
            msg = "token revoked"
            raise RoborockInvalidCredentials(msg)
        for device in fake.devices:
            kwargs["ready_callback"](device)
        return _FakeManager(fake)

    monkeypatch.setattr(roborock, "create_device_manager", create_device_manager)
    fake.devices = [_device(fake)]
    return fake


@pytest.fixture
def credentials(tmp_path: Path) -> CredentialsManager:
    """Return an empty credential store for one test."""
    return CredentialsManager(tmp_path / "credentials")


def _tools(credentials: CredentialsManager, *, email: str | None = EMAIL, code: str | None = None) -> RoborockTools:
    config = SimpleNamespace(timezone=TIME_ZONE)
    return RoborockTools(
        email=email,
        verification_code=code,
        credentials_manager=credentials,
        runtime_config=config,  # type: ignore[arg-type]
    )


def _stored(credentials: CredentialsManager) -> dict[str, Any]:
    return credentials.load_credentials("roborock_access") or {}


def _signed_in(credentials: CredentialsManager) -> None:
    credentials.save_credentials(
        "roborock_access",
        {"account_sha256": roborock._fingerprint(EMAIL), "user_data": USER_DATA, "base_url": BASE_URL},
    )


def test_registered_factory_returns_the_toolkit(credentials: CredentialsManager) -> None:
    """The registry builds the toolkit with every function, which needs a credential store."""
    assert roborock_tools() is RoborockTools
    assert set(_tools(credentials).functions) == {
        "get_cleaning_history",
        "get_consumables",
        "get_vacuum_status",
        "list_rooms",
        "locate_vacuum",
        "pause_cleaning",
        "return_to_dock",
        "start_cleaning",
    }
    with pytest.raises(RuntimeError, match="credentials_manager"):
        RoborockTools(email=EMAIL)


@pytest.mark.asyncio
async def test_missing_email_asks_for_configuration(cloud: _Cloud, credentials: CredentialsManager) -> None:
    """Without an email the tool says how to set it up and contacts nothing."""
    result = await _tools(credentials, email=" ").get_vacuum_status()

    assert result.startswith("Roborock is not configured")
    assert cloud.calls == []


@pytest.mark.asyncio
async def test_first_call_requests_one_code_and_waits_for_it(cloud: _Cloud, credentials: CredentialsManager) -> None:
    """The first call emails a code; repeated calls within the cooldown do not email another."""
    first = await _tools(credentials).get_vacuum_status()
    second = await _tools(credentials).get_vacuum_status()

    assert first.startswith(f"Roborock emailed a verification code to {EMAIL}.")
    assert second.startswith("Roborock already emailed a verification code")
    assert cloud.calls == [("request_code", EMAIL)]


@pytest.mark.asyncio
async def test_code_after_cooldown_requests_a_new_one(
    cloud: _Cloud,
    credentials: CredentialsManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the cooldown passes without a saved code, another code is requested."""
    await _tools(credentials).get_vacuum_status()
    now = time.time()
    monkeypatch.setattr(roborock.time, "time", lambda: now + roborock._CODE_COOLDOWN_SECONDS + 1)
    await _tools(credentials).get_vacuum_status()

    assert cloud.calls == [("request_code", EMAIL), ("request_code", EMAIL)]


@pytest.mark.asyncio
async def test_saved_code_signs_in_once_and_the_session_is_reused(
    cloud: _Cloud,
    credentials: CredentialsManager,
) -> None:
    """A good code yields a session that later toolkits reuse without signing in again."""
    await _tools(credentials).get_vacuum_status()
    first = json.loads(await _tools(credentials, code=CODE).get_vacuum_status())
    await _tools(credentials, code=CODE).get_vacuum_status()

    assert first["vacuums"][0]["activity"] == "cleaning"
    assert [call[0] for call in cloud.calls].count("code_login") == 1
    assert cloud.login_base_urls == [BASE_URL]
    assert ("connect", EMAIL, BASE_URL) in cloud.calls
    stored = _stored(credentials)
    assert stored["user_data"]["token"] == "t"  # noqa: S105  # fake token
    assert stored["base_url"] == BASE_URL
    assert CODE not in json.dumps(stored)


@pytest.mark.asyncio
async def test_rejected_code_is_not_tried_again(cloud: _Cloud, credentials: CredentialsManager) -> None:
    """A code Roborock rejects is remembered, so the next call asks for a new code instead of retrying it."""
    first = await _tools(credentials, code="999999").get_vacuum_status()
    second = await _tools(credentials, code="999999").get_vacuum_status()

    assert first.startswith("Roborock did not accept that verification code")
    assert second.startswith("Roborock emailed a verification code")
    assert cloud.calls == [("code_login", "999999"), ("request_code", EMAIL)]


@pytest.mark.usefixtures("cloud")
@pytest.mark.asyncio
async def test_changed_email_drops_the_old_session(credentials: CredentialsManager) -> None:
    """A session saved for another email is not used for a new one."""
    _signed_in(credentials)
    result = await _tools(credentials, email="other@example.org").get_vacuum_status()

    assert result.startswith("Roborock emailed a verification code to other@example.org.")


@pytest.mark.asyncio
async def test_ended_session_is_forgotten(cloud: _Cloud, credentials: CredentialsManager) -> None:
    """When Roborock refuses the saved session, it is dropped so the next call asks for a new code."""
    _signed_in(credentials)
    cloud.reject_session = True

    result = await _tools(credentials).get_vacuum_status()

    assert result.startswith("Roborock ended the saved sign-in.")
    assert "user_data" not in _stored(credentials)


@pytest.mark.asyncio
async def test_status_summarizes_activity_in_the_users_time_zone(
    cloud: _Cloud,
    credentials: CredentialsManager,
) -> None:
    """Status reports one activity word, battery, progress, the current run, and local times."""
    _signed_in(credentials)
    cloud.devices.append(_device(cloud, name="Upstairs", state=RoborockStateCode.charging))

    result = json.loads(await _tools(credentials).get_vacuum_status())

    downstairs, upstairs = result["vacuums"]
    assert downstairs["activity"] == "cleaning"
    assert downstairs["run_in_progress"] is True
    assert downstairs["battery_percent"] == 74
    assert downstairs["current_run_minutes"] == 21
    assert "last_run_minutes" not in downstairs
    assert downstairs["last_clean_ended"] == "2025-12-05T09:00-07:00"
    assert "error" not in downstairs
    assert upstairs["activity"] == "docked"
    assert upstairs["last_run_minutes"] == 21
    assert "current_run_minutes" not in upstairs
    assert cloud.calls[-1] == ("close",)


@pytest.mark.parametrize(
    ("state", "in_cleaning", "activity"),
    [
        ("segment_cleaning", "segment_clean_not_complete", "cleaning"),
        ("paused", "global_clean_not_complete", "paused"),
        ("returning_home", "complete", "returning_to_dock"),
        ("washing_the_mop", "global_clean_not_complete", "cleaning"),
        ("washing_the_mop", "complete", "dock_maintenance"),
        ("charging_complete", "complete", "docked"),
        ("error", "complete", "error"),
        ("idle", "complete", "idle"),
    ],
)
def test_activity_words(state: str, in_cleaning: str, activity: str) -> None:
    """Raw Roborock states collapse into the activity words the docstring promises."""
    assert roborock._activity(state, in_cleaning) == activity


@pytest.mark.usefixtures("cloud")
@pytest.mark.asyncio
async def test_unknown_vacuum_name_lists_the_devices(credentials: CredentialsManager) -> None:
    """A name that matches nothing lists the vacuums on the account."""
    _signed_in(credentials)

    result = await _tools(credentials).get_vacuum_status("Garage")

    assert result == "No Roborock device is named 'Garage'. Devices: Qrevo."


@pytest.mark.usefixtures("cloud")
@pytest.mark.asyncio
async def test_history_lists_newest_runs_first(credentials: CredentialsManager) -> None:
    """History has lifetime totals and recent runs in local time, newest first, capped by limit."""
    _signed_in(credentials)

    result = json.loads(await _tools(credentials).get_cleaning_history(limit=1))

    assert result["total_runs"] == 120
    assert result["total_hours"] == 100.0
    assert result["recent_runs"] == [
        {
            "started": "2025-12-05T09:00-07:00",
            "ended": "2025-12-05T09:30-07:00",
            "minutes": 29,
            "area_m2": 30.2,
            "finished": True,
        },
    ]


@pytest.mark.usefixtures("cloud")
@pytest.mark.asyncio
async def test_consumables_in_hours(credentials: CredentialsManager) -> None:
    """Consumable time left is reported in hours, negative when overdue, and unknown parts are left out."""
    _signed_in(credentials)

    result = json.loads(await _tools(credentials).get_consumables())

    assert result["hours_left"] == {"main_brush": 10.0, "side_brush": -1.0, "sensors": 2.0}


@pytest.mark.asyncio
async def test_start_cleaning_by_room_name_and_id(cloud: _Cloud, credentials: CredentialsManager) -> None:
    """Rooms are matched by name or id, case-insensitively, and unknown rooms are refused with the known ones."""
    _signed_in(credentials)

    done = json.loads(await _tools(credentials).start_cleaning(rooms=["kitchen", "17"]))
    refused = await _tools(credentials).start_cleaning(rooms=["Attic"])

    assert done["done"] == "Started cleaning 2 room(s)."
    assert ("clean_segments", [16, 17]) in cloud.calls
    assert refused == "Unknown room(s): Attic. Rooms on the current map: hallway, kitchen."


@pytest.mark.asyncio
async def test_start_cleaning_resumes_a_paused_room_run(cloud: _Cloud, credentials: CredentialsManager) -> None:
    """A paused room clean resumes as a room clean rather than starting a full clean."""
    _signed_in(credentials)
    status = cloud.devices[0].v1_properties.status
    status.state = RoborockStateCode.paused
    status.in_cleaning = RoborockInCleaning.segment_clean_not_complete

    result = json.loads(await _tools(credentials).start_cleaning())

    assert result["done"] == "Resumed the paused room cleaning."
    assert ("command", RoborockCommand.RESUME_SEGMENT_CLEAN, None) in cloud.calls


@pytest.mark.parametrize(
    ("function", "command"),
    [
        ("pause_cleaning", RoborockCommand.APP_PAUSE),
        ("return_to_dock", RoborockCommand.APP_CHARGE),
        ("locate_vacuum", RoborockCommand.FIND_ME),
    ],
)
@pytest.mark.asyncio
async def test_simple_commands(
    cloud: _Cloud,
    credentials: CredentialsManager,
    function: str,
    command: RoborockCommand,
) -> None:
    """Pause, dock, and locate send their Roborock command to the one vacuum."""
    _signed_in(credentials)

    result = json.loads(await getattr(_tools(credentials), function)())

    assert result["vacuum"] == "Qrevo"
    assert ("command", command, None) in cloud.calls


@pytest.mark.asyncio
async def test_commands_need_one_vacuum_when_there_are_several(
    cloud: _Cloud,
    credentials: CredentialsManager,
) -> None:
    """With several vacuums a command must name one."""
    _signed_in(credentials)
    cloud.devices.append(_device(cloud, name="Upstairs"))

    result = await _tools(credentials).return_to_dock()

    assert result == "Several Roborock vacuums match; name one of: Qrevo, Upstairs."
    assert not [call for call in cloud.calls if call[0] == "command"]


@pytest.mark.asyncio
async def test_disconnected_vacuum_is_reported(cloud: _Cloud, credentials: CredentialsManager) -> None:
    """A vacuum that did not connect shows as unreachable and refuses commands."""
    _signed_in(credentials)
    cloud.devices[0].is_connected = False

    status = json.loads(await _tools(credentials).get_vacuum_status())
    command = await _tools(credentials).pause_cleaning()

    assert status["vacuums"][0]["activity"] == "unreachable"
    assert command.startswith("Qrevo did not connect through Roborock's cloud.")


@pytest.mark.usefixtures("cloud")
@pytest.mark.asyncio
async def test_code_without_a_request_from_this_tool_is_refused_once(credentials: CredentialsManager) -> None:
    """A code the tool did not ask for (for example from an app sign-in) fails once, then a new one is requested."""
    first = await _tools(credentials, code=CODE).get_vacuum_status()
    second = await _tools(credentials, code=CODE).get_vacuum_status()

    assert first.startswith("Roborock did not accept that verification code")
    assert second.startswith("Roborock emailed a verification code")


@pytest.mark.asyncio
async def test_map_without_rooms_says_why(credentials: CredentialsManager, cloud: _Cloud) -> None:
    """An empty room list explains that rooms are set up in the Roborock app."""
    _signed_in(credentials)
    cloud.devices[0].v1_properties.rooms.rooms = []

    result = json.loads(await _tools(credentials).list_rooms())

    assert result["rooms"] == []
    assert "Roborock app" in result["note"]
