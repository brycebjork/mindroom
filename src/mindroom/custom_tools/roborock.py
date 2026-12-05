"""Status, cleaning history, consumables, rooms, and basic controls for Roborock vacuums.

This uses the community ``python-roborock`` client, the same one Home Assistant uses.
Roborock has no public API, so it signs in like the Roborock app: Roborock emails a code to the account,
the user saves it in the tool's settings once, and the session it returns is kept in the
``roborock_access`` credential service for later calls.
Each call connects to Roborock's cloud (MQTT), reads or sends what was asked, and disconnects again;
a vacuum on another network than MindRoom is fine, because the cloud relays everything.
Only V1 devices (the S, Q, Qrevo and Saros vacuums) get full status; other Roborock devices are listed with
what the cloud reports about them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
from roborock.data import UserData
from roborock.devices.cache import InMemoryCache
from roborock.devices.device_manager import UserParams, create_device_manager
from roborock.exceptions import (
    RoborockAccountDoesNotExist,
    RoborockException,
    RoborockInvalidCode,
    RoborockInvalidCredentials,
    RoborockInvalidUserAgreement,
    RoborockNoUserAgreement,
    RoborockRateLimit,
    RoborockTooFrequentCodeRequests,
)
from roborock.roborock_typing import RoborockCommand
from roborock.web_api import RoborockApiClient

from mindroom.credentials.manager import CredentialsManager, load_scoped_credentials, save_scoped_credentials
from mindroom.tool_system.authoring import Toolkit, tool

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from roborock.devices.device import RoborockDevice
    from roborock.devices.device_manager import DeviceManager
    from roborock.devices.traits.v1 import PropertiesApi

    from mindroom.config.main import Config
    from mindroom.tool_system.worker_routing import ResolvedWorkerTarget

_ACCESS_SERVICE = "roborock_access"
# Do not ask Roborock for another code within this many seconds of the last request.
_CODE_COOLDOWN_SECONDS = 600
# How long to wait for the vacuums to connect through Roborock's cloud.
_CONNECT_TIMEOUT_SECONDS = 25.0
_HISTORY_LIMIT_MAX = 20

# States in which the robot is out working rather than docked, idle, or stopped.
_CLEANING_STATES = frozenset(
    {
        "starting",
        "cleaning",
        "spot_cleaning",
        "zoned_cleaning",
        "segment_cleaning",
        "going_to_target",
        "mapping",
        "remote_control_active",
        "manual_mode",
        "robot_status_mopping",
        "clean_mop_cleaning",
        "clean_mop_mopping",
        "segment_mopping",
        "segment_clean_mop_cleaning",
        "segment_clean_mop_mopping",
        "zoned_mopping",
        "zoned_clean_mop_cleaning",
        "zoned_clean_mop_mopping",
    },
)
_RETURNING_STATES = frozenset({"returning_home", "docking", "back_to_dock_washing_duster"})
_DOCK_WORK_STATES = frozenset(
    {"emptying_the_bin", "washing_the_mop", "going_to_wash_the_mop", "air_drying_stopping"},
)
_CHARGING_STATES = frozenset({"charging", "charging_complete"})
_PROBLEM_STATES = frozenset({"error", "charging_problem", "locked"})
_ACTIVITIES = (
    (_CLEANING_STATES, "cleaning"),
    (frozenset({"paused"}), "paused"),
    (_RETURNING_STATES, "returning_to_dock"),
    (_CHARGING_STATES, "docked"),
    (_PROBLEM_STATES, "error"),
    (frozenset({"device_offline"}), "offline"),
    (frozenset({"idle"}), "idle"),
)

_NOT_CONFIGURED = "Roborock is not configured: save the email of your Roborock app account in the tool's settings."
_CODE_SENT = (
    "Roborock emailed a verification code to {email}. Save it as the Roborock tool's verification code in the "
    "dashboard, then ask again. This is needed only once."
)
_CODE_PENDING = (
    "Roborock already emailed a verification code to {email} in the last few minutes. Save it as the Roborock "
    "tool's verification code in the dashboard, then ask again."
)
_SESSION_ENDED = (
    "Roborock ended the saved sign-in. Ask again to have Roborock email a new verification code, then save it in "
    "the Roborock tool's settings."
)

# Sign-ins and session saves must not interleave, or two calls could request two codes or lose a fresh session.
_session_lock = asyncio.Lock()
# Device data (features, network info, room names) by account, so repeated calls skip rediscovery.
_caches: dict[str, InMemoryCache] = {}


class _RoborockError(Exception):
    """Roborock could not be reached or used; the message tells the user what to do."""


def _fingerprint(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _name(value: Any) -> str | None:  # noqa: ANN401  # Roborock enums, ints, or None
    if value is None:
        return None
    return getattr(value, "name", None) or str(value)


def _activity(state: str | None, in_cleaning: str | None) -> str:
    """Summarize the robot's state as one word Mind can act on."""
    if state in _DOCK_WORK_STATES:
        # The dock washes the mop or empties the bin both in the middle of a run and after it.
        return "cleaning" if in_cleaning not in (None, "complete", "unknown") else "dock_maintenance"
    for states, activity in _ACTIVITIES:
        if state in states:
            return activity
    return state or "unknown"


def _compact(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if value is not None}


class RoborockTools(Toolkit):
    """Check on and control the user's Roborock vacuums."""

    name = "roborock"
    instructions = (
        "Roborock tools read the user's robot vacuums through Roborock's cloud. Call `get_vacuum_status` to learn "
        "whether a vacuum is cleaning (`activity`), its battery, progress, errors, and dock state; times are in the "
        "user's time zone. Start, pause, and dock commands move a robot in the user's home: only send them when the "
        "user asked, or a schedule the user set up says to. When a result says Roborock needs a verification code, "
        "tell the user and do not call Roborock tools again until they save it."
    )

    def __init__(
        self,
        email: str | None = None,
        verification_code: str | None = None,
        *,
        credentials_manager: CredentialsManager | None = None,
        worker_target: ResolvedWorkerTarget | None = None,
        runtime_config: Config | None = None,
    ) -> None:
        """Store the account settings and the credential store that keeps Roborock's session."""
        if credentials_manager is None:
            msg = "RoborockTools requires an explicit credentials_manager"
            raise RuntimeError(msg)
        self._email = (email or "").strip()
        self._code = (verification_code or "").strip()
        self._credentials_manager = credentials_manager
        self._worker_target = worker_target
        self._zone = self._load_zone(runtime_config)
        super().__init__()

    @staticmethod
    def _load_zone(runtime_config: Config | None) -> ZoneInfo | None:
        zone_name = getattr(runtime_config, "timezone", None)
        if not zone_name:
            return None
        try:
            return ZoneInfo(zone_name)
        except (ZoneInfoNotFoundError, ValueError):
            return None

    def _time(self, timestamp: int | None) -> str | None:
        """Return a Unix timestamp as an ISO time in the user's time zone."""
        if not timestamp:
            return None
        moment = datetime.fromtimestamp(timestamp, UTC)
        return (moment.astimezone(self._zone) if self._zone else moment).isoformat(timespec="minutes")

    # Sign-in.

    def _load(self) -> dict[str, Any]:
        return (
            load_scoped_credentials(
                _ACCESS_SERVICE,
                credentials_manager=self._credentials_manager,
                worker_target=self._worker_target,
            )
            or {}
        )

    def _save(self, record: dict[str, Any]) -> None:
        save_scoped_credentials(
            _ACCESS_SERVICE,
            record,
            credentials_manager=self._credentials_manager,
            worker_target=self._worker_target,
        )

    def _forget_session(self) -> None:
        record = self._load()
        self._save({key: value for key, value in record.items() if key not in {"user_data", "base_url"}})

    async def _user_params(self, session: aiohttp.ClientSession) -> UserParams:
        """Return the saved Roborock session, signing in with the emailed code when there is none."""
        if not self._email:
            raise _RoborockError(_NOT_CONFIGURED)
        async with _session_lock:
            account = _fingerprint(self._email.lower())
            record = self._load()
            if record.get("account_sha256") != account:
                record = {"account_sha256": account, "used_code_sha256": record.get("used_code_sha256")}
            if record.get("user_data"):
                return UserParams(
                    username=self._email,
                    user_data=UserData.from_dict(record["user_data"]),
                    base_url=record.get("base_url"),
                )
            client = self._api_client(session, record)
            code_fingerprint = _fingerprint(self._code)
            if self._code and code_fingerprint != record.get("used_code_sha256"):
                return await self._sign_in_with_code(client, record, code_fingerprint)
            return await self._request_code(client, record)

    def _api_client(self, session: aiohttp.ClientSession, record: dict[str, Any]) -> RoborockApiClient:
        """Return a client that sends the device id and region the pending code was requested with.

        Roborock accepts an emailed code only from the device id that asked for it.
        python-roborock picks a random device id per client and has no parameter for it,
        so the id is kept in the record and set on each client.
        """
        identifier = record.get("device_identifier") or secrets.token_urlsafe(16)
        record["device_identifier"] = identifier
        client = RoborockApiClient(username=self._email, base_url=record.get("code_base_url"), session=session)
        client._device_identifier = identifier  # see the docstring
        return client

    async def _sign_in_with_code(
        self,
        client: RoborockApiClient,
        record: dict[str, Any],
        code_fingerprint: str,
    ) -> UserParams:
        """Trade the saved code for a session; each code is tried only once."""
        record = {**record, "used_code_sha256": code_fingerprint}
        try:
            user_data = await client.code_login_v4(self._code)
            base_url = await client.base_url
        except RoborockInvalidCode:
            self._save(
                {key: value for key, value in record.items() if key not in {"code_requested_at", "code_base_url"}},
            )
            msg = (
                "Roborock did not accept that verification code, or it expired. Ask again to have Roborock email a "
                "new code, then save the new code in the Roborock tool's settings."
            )
            raise _RoborockError(msg) from None
        except (RoborockNoUserAgreement, RoborockInvalidUserAgreement):
            self._save(record)
            msg = (
                "Roborock wants the user agreement accepted first: open the Roborock app, accept it, then ask again "
                "for a new code. A Mi Home account does not work here; it has to be a Roborock app account."
            )
            raise _RoborockError(msg) from None
        except RoborockAccountDoesNotExist:
            self._save(record)
            msg = "Roborock has no account for that email. Check the email in the Roborock tool's settings."
            raise _RoborockError(msg) from None
        record = {key: value for key, value in record.items() if key not in {"code_requested_at", "code_base_url"}}
        self._save({**record, "user_data": user_data.as_dict(), "base_url": base_url})
        return UserParams(username=self._email, user_data=user_data, base_url=base_url)

    async def _request_code(self, client: RoborockApiClient, record: dict[str, Any]) -> UserParams:
        """Ask Roborock to email a code, at most once per cooldown, and tell the user to save it."""
        requested_at = record.get("code_requested_at") or 0
        if time.time() - requested_at < _CODE_COOLDOWN_SECONDS:
            raise _RoborockError(_CODE_PENDING.format(email=self._email))
        try:
            await client.request_code_v4()
            code_base_url = await client.base_url
        except RoborockAccountDoesNotExist:
            msg = "Roborock has no account for that email. Check the email in the Roborock tool's settings."
            raise _RoborockError(msg) from None
        except (RoborockTooFrequentCodeRequests, RoborockRateLimit):
            msg = "Roborock is refusing more verification codes for now. Wait an hour, then ask again."
            raise _RoborockError(msg) from None
        self._save({**record, "code_requested_at": time.time(), "code_base_url": code_base_url})
        raise _RoborockError(_CODE_SENT.format(email=self._email))

    # Connection.

    async def _with_devices(self, use: Callable[[list[RoborockDevice]], Awaitable[Any]]) -> str:
        """Connect to the account's devices, run ``use``, disconnect, and return its JSON or what to do."""
        try:
            async with aiohttp.ClientSession() as session:
                params = await self._user_params(session)
                manager = await self._connect(params, session)
                try:
                    result = await use(await manager.get_devices())
                finally:
                    await manager.close()
        except _RoborockError as exc:
            return str(exc)
        except RoborockInvalidCredentials:
            async with _session_lock:
                self._forget_session()
            return _SESSION_ENDED
        except RoborockException as exc:
            return f"Roborock request failed: {exc}"
        except (aiohttp.ClientError, TimeoutError) as exc:
            return f"Could not reach Roborock: {type(exc).__name__}"
        return json.dumps(result, ensure_ascii=False, default=str)

    async def _connect(self, params: UserParams, session: aiohttp.ClientSession) -> DeviceManager:
        """Discover the account's devices and wait until each has connected through the cloud or timed out."""
        cache = _caches.setdefault(_fingerprint(self._email.lower()), InMemoryCache())
        ready: dict[str, asyncio.Event] = {}

        def on_ready(device: RoborockDevice) -> None:
            ready.setdefault(device.duid, asyncio.Event()).set()

        # Fresh home data each call, so the cloud's online flags are current; device data stays cached.
        manager = await create_device_manager(
            params,
            cache=cache,
            session=session,
            ready_callback=on_ready,
            prefer_cache=False,
        )
        devices = await manager.get_devices()
        waits = [ready.setdefault(device.duid, asyncio.Event()).wait() for device in devices]
        if waits:
            try:
                async with asyncio.timeout(_CONNECT_TIMEOUT_SECONDS):
                    await asyncio.gather(*waits)
            except TimeoutError:
                pass  # Devices that did not connect are reported as unreachable.
        return manager

    @staticmethod
    def _pick(devices: list[RoborockDevice], vacuum: str | None) -> list[RoborockDevice]:
        """Return the devices matching ``vacuum`` (name or device id), or all of them."""
        if not devices:
            msg = "No Roborock devices are linked to this account."
            raise _RoborockError(msg)
        if not vacuum:
            return devices
        wanted = vacuum.strip().lower()
        matches = [device for device in devices if wanted in (device.name.lower(), device.duid.lower())]
        matches = matches or [device for device in devices if wanted in device.name.lower()]
        if not matches:
            names = ", ".join(device.name for device in devices)
            msg = f"No Roborock device is named {vacuum!r}. Devices: {names}."
            raise _RoborockError(msg)
        return matches

    def _one(self, devices: list[RoborockDevice], vacuum: str | None) -> tuple[RoborockDevice, PropertiesApi]:
        """Return the single connected vacuum a command is for."""
        picked = [device for device in self._pick(devices, vacuum) if device.v1_properties is not None]
        if not picked:
            msg = "That Roborock device is not a vacuum these tools can control."
            raise _RoborockError(msg)
        if len(picked) > 1:
            names = ", ".join(device.name for device in picked)
            msg = f"Several Roborock vacuums match; name one of: {names}."
            raise _RoborockError(msg)
        device = picked[0]
        if not device.is_connected or device.v1_properties is None:
            msg = (
                f"{device.name} did not connect through Roborock's cloud. Check that it is online in the Roborock app."
            )
            raise _RoborockError(msg)
        return device, device.v1_properties

    # Reading.

    def _device_row(self, device: RoborockDevice) -> dict[str, Any]:
        info = device.device_info
        return _compact(
            {
                "name": device.name,
                "device_id": device.duid,
                "model": device.product.model,
                "online": info.online,
            },
        )

    async def _status_row(self, device: RoborockDevice) -> dict[str, Any]:
        row = self._device_row(device)
        properties = device.v1_properties
        if properties is None:
            row["note"] = "This device type reports no vacuum status here."
            return row
        if not device.is_connected:
            row["activity"] = "unreachable"
            row["note"] = "Did not connect through Roborock's cloud; check the Roborock app."
            return row
        status = properties.status
        await status.refresh()
        state = _name(status.state)
        in_cleaning = _name(status.in_cleaning)
        dock_error = _name(status.dock_error_status)
        activity = _activity(state, in_cleaning)
        # The robot keeps the finished run's time and area until the next run starts.
        run_label = "current_run" if activity in {"cleaning", "paused", "returning_to_dock"} else "last_run"
        row.update(
            _compact(
                {
                    "activity": activity,
                    "state": state,
                    "run_in_progress": in_cleaning not in (None, "complete", "unknown"),
                    "run_type": in_cleaning if in_cleaning not in (None, "complete", "unknown") else None,
                    "battery_percent": status.battery,
                    "charging": status.is_battery_charging,
                    "progress_percent": status.clean_percent,
                    f"{run_label}_minutes": round(status.clean_time / 60) if status.clean_time is not None else None,
                    f"{run_label}_area_m2": status.square_meter_clean_area,
                    "error": status.error_code_name if status.error_code_name not in (None, "none") else None,
                    "dock_error": dock_error if dock_error not in (None, "ok", "none") else None,
                    "dock_state": _name(getattr(status, "dock_state", None)),
                    "fan_speed": status.fan_speed_name,
                    "mop_mode": status.water_mode_name,
                    "cleaning_mode": status.current_cleaning_mode_name,
                    "dust_bag": _name(status.dust_bag_status),
                    "clean_water_tank": _name(status.clear_water_box_status),
                    "dirty_water_tank": _name(status.dirty_water_box_status),
                    "last_clean_ended": self._time(status.last_clean_t),
                },
            ),
        )
        return row

    @tool
    async def get_vacuum_status(self, vacuum: str | None = None) -> str:
        """Get whether each Roborock vacuum is cleaning, paused, returning, docked, or in error, with battery, progress, and dock state.

        `activity` is one of cleaning, paused, returning_to_dock, docked, idle, dock_maintenance, error, offline, unreachable.

        Args:
            vacuum: The vacuum's name as in the Roborock app; omit for all vacuums.

        """

        async def use(devices: list[RoborockDevice]) -> Any:  # noqa: ANN401
            return {"vacuums": [await self._status_row(device) for device in self._pick(devices, vacuum)]}

        return await self._with_devices(use)

    @tool
    async def get_cleaning_history(self, vacuum: str | None = None, limit: int = 5) -> str:
        """Get lifetime cleaning totals and the most recent cleaning runs: start, end, minutes, area, and whether each finished.

        Args:
            vacuum: The vacuum's name as in the Roborock app; omit when there is only one.
            limit: How many recent runs to list, newest first (1-20).

        """
        limit = max(1, min(limit, _HISTORY_LIMIT_MAX))

        async def use(devices: list[RoborockDevice]) -> Any:  # noqa: ANN401
            device, properties = self._one(devices, vacuum)
            summary = properties.clean_summary
            await summary.refresh()
            runs = []
            for record_id in sorted(summary.records or [], reverse=True)[:limit]:
                record = await summary.get_clean_record(record_id)
                runs.append(
                    _compact(
                        {
                            "started": self._time(record.begin),
                            "ended": self._time(record.end),
                            "minutes": round(record.duration / 60) if record.duration is not None else None,
                            "area_m2": record.square_meter_area,
                            "finished": bool(record.complete) if record.complete is not None else None,
                            "how_started": _name(record.start_type),
                            "finish_reason": _name(record.finish_reason),
                            "error": record.error or None,
                        },
                    ),
                )
            return {
                "vacuum": device.name,
                "total_runs": summary.clean_count,
                "total_hours": round(summary.clean_time / 3600, 1) if summary.clean_time is not None else None,
                "total_area_m2": summary.square_meter_clean_area,
                "recent_runs": runs,
            }

        return await self._with_devices(use)

    @tool
    async def get_consumables(self, vacuum: str | None = None) -> str:
        """Get the hours left before the main brush, side brush, filter, and sensors need replacing or cleaning.

        Args:
            vacuum: The vacuum's name as in the Roborock app; omit when there is only one.

        """

        async def use(devices: list[RoborockDevice]) -> Any:  # noqa: ANN401
            device, properties = self._one(devices, vacuum)
            consumables = properties.consumables
            await consumables.refresh()

            def hours(seconds: int | None) -> float | None:
                return round(seconds / 3600, 1) if seconds is not None else None

            return {
                "vacuum": device.name,
                "hours_left": _compact(
                    {
                        "main_brush": hours(consumables.main_brush_time_left),
                        "side_brush": hours(consumables.side_brush_time_left),
                        "filter": hours(consumables.filter_time_left),
                        "sensors": hours(consumables.sensor_time_left),
                    },
                ),
                "note": "A negative number means the part is overdue.",
            }

        return await self._with_devices(use)

    @tool
    async def list_rooms(self, vacuum: str | None = None) -> str:
        """List the rooms on the vacuum's current map, by name and room id, for cleaning specific rooms.

        Args:
            vacuum: The vacuum's name as in the Roborock app; omit when there is only one.

        """

        async def use(devices: list[RoborockDevice]) -> Any:  # noqa: ANN401
            device, properties = self._one(devices, vacuum)
            await properties.rooms.refresh()
            rooms = [{"room_id": room.segment_id, "name": room.name} for room in properties.rooms.rooms or []]
            if not rooms:
                return {
                    "vacuum": device.name,
                    "rooms": [],
                    "note": "The vacuum's current map has no rooms. Divide and name rooms on the map in the Roborock app.",
                }
            return {"vacuum": device.name, "rooms": rooms}

        return await self._with_devices(use)

    # Controls.

    async def _command(
        self,
        vacuum: str | None,
        send: Callable[[RoborockDevice, PropertiesApi], Awaitable[str]],
    ) -> str:
        async def use(devices: list[RoborockDevice]) -> Any:  # noqa: ANN401
            device, properties = self._one(devices, vacuum)
            done = await send(device, properties)
            return {"vacuum": device.name, "done": done}

        return await self._with_devices(use)

    @tool
    async def start_cleaning(self, vacuum: str | None = None, rooms: list[str] | None = None) -> str:
        """Start a cleaning run, or resume a paused one; with rooms, clean only those rooms.

        Args:
            vacuum: The vacuum's name as in the Roborock app; omit when there is only one.
            rooms: Room names or room ids from `list_rooms`; omit to clean everywhere (or resume a paused run).

        """

        async def send(_device: RoborockDevice, properties: PropertiesApi) -> str:
            if rooms:
                await properties.rooms.refresh()
                by_name = {room.name.lower(): room.segment_id for room in properties.rooms.rooms or []}
                by_id = {str(room.segment_id): room.segment_id for room in properties.rooms.rooms or []}
                segments, unknown = [], []
                for room in rooms:
                    key = str(room).strip().lower()
                    segment = by_name.get(key, by_id.get(key))
                    if segment is None:
                        unknown.append(str(room))
                    else:
                        segments.append(segment)
                if unknown:
                    known = ", ".join(sorted(by_name)) or "none"
                    msg = f"Unknown room(s): {', '.join(unknown)}. Rooms on the current map: {known}."
                    raise _RoborockError(msg)
                await properties.rooms.clean_segments(segments)
                return f"Started cleaning {len(segments)} room(s)."
            status = properties.status
            await status.refresh()
            in_cleaning = _name(status.in_cleaning)
            if _name(status.state) == "paused" and in_cleaning == "segment_clean_not_complete":
                await properties.command.send(RoborockCommand.RESUME_SEGMENT_CLEAN)
                return "Resumed the paused room cleaning."
            if _name(status.state) == "paused" and in_cleaning == "zone_clean_not_complete":
                await properties.command.send(RoborockCommand.RESUME_ZONED_CLEAN)
                return "Resumed the paused zone cleaning."
            await properties.command.send(RoborockCommand.APP_START)
            return "Started cleaning." if _name(status.state) != "paused" else "Resumed cleaning."

        return await self._command(vacuum, send)

    @tool
    async def pause_cleaning(self, vacuum: str | None = None) -> str:
        """Pause the current cleaning run where the robot is; `start_cleaning` resumes it.

        Args:
            vacuum: The vacuum's name as in the Roborock app; omit when there is only one.

        """

        async def send(_device: RoborockDevice, properties: PropertiesApi) -> str:
            await properties.command.send(RoborockCommand.APP_PAUSE)
            return "Paused."

        return await self._command(vacuum, send)

    @tool
    async def return_to_dock(self, vacuum: str | None = None) -> str:
        """Send the vacuum back to its dock, ending the current run.

        Args:
            vacuum: The vacuum's name as in the Roborock app; omit when there is only one.

        """

        async def send(_device: RoborockDevice, properties: PropertiesApi) -> str:
            await properties.command.send(RoborockCommand.APP_CHARGE)
            return "Returning to the dock."

        return await self._command(vacuum, send)

    @tool
    async def locate_vacuum(self, vacuum: str | None = None) -> str:
        """Make the vacuum say where it is, to find it when it is stuck.

        Args:
            vacuum: The vacuum's name as in the Roborock app; omit when there is only one.

        """

        async def send(_device: RoborockDevice, properties: PropertiesApi) -> str:
            await properties.command.send(RoborockCommand.FIND_ME)
            return "The vacuum is announcing itself."

        return await self._command(vacuum, send)
