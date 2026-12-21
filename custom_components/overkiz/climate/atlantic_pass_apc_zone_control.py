"""Support for Atlantic Pass APC Zone Control."""

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, NamedTuple, cast, override

from pyoverkiz.enums import OverkizCommand, OverkizCommandParam, OverkizState
from pyoverkiz.models import Command

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ..const import (
    DOMAIN,
    LOGGER,
    TIME_PROGRAM_DAYS,
    TIME_PROGRAM_PERIODS_PER_DAY,
    TIME_PROGRAM_STATES,
    OverkizServiceArgument,
)
from ..coordinator import OverkizDataUpdateCoordinator
from ..entity import OverkizEntity

OVERKIZ_TO_HVAC_MODE: dict[str, HVACMode] = {
    OverkizCommandParam.HEATING: HVACMode.HEAT,
    OverkizCommandParam.DRYING: HVACMode.DRY,
    OverkizCommandParam.COOLING: HVACMode.COOL,
    OverkizCommandParam.STOP: HVACMode.OFF,
}

HVAC_MODE_TO_OVERKIZ = {v: k for k, v in OVERKIZ_TO_HVAC_MODE.items()}

STATE_TO_COMMAND: dict[OverkizState, OverkizCommand] = {
    OverkizState.CORE_HEATING_COOLING_AUTO_SWITCH: (
        OverkizCommand.SET_HEATING_COOLING_AUTO_SWITCH
    ),
    OverkizState.IO_PASS_APC_OPERATING_MODE: OverkizCommand.SET_PASS_APC_OPERATING_MODE,
}

# Local patch: sent once after a system mode change, see _plan_zones_refresh
ZONES_REFRESH_DELAY = timedelta(seconds=60)
ZONES_REFRESH_COMMANDS = (
    "refreshZonesTargetTemperature",
    "refreshZonesPassAPCHeatingProfile",
    "refreshZonesPassAPCCoolingProfile",
)

# Local patch: the controller stores 4 weekly time programmes (core:TimeProgram{1-4}State),
# each with up to 3 windows per day. Expose them and allow rewriting them.
TIME_PROGRAM_IDS = (1, 2, 3, 4)
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WINDOWS_PER_DAY = 3
_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
# Local patch: holiday (absence) mode. The controller keeps a start and end date-time and the
# temperatures used meanwhile; an unset period reads back as 2016-01-01 00:00.
ABSENCE_HEATING_RANGE = (5.0, 16.0)

# The device always stores three periods per day, unused ones are 00:00-00:00
TIME_PROGRAM_UNUSED_PERIOD = {
    OverkizServiceArgument.START.value: "00:00",
    OverkizServiceArgument.END.value: "00:00",
}

# How long the device may take to report a time program after the execution that
# wrote it has ended
TIME_PROGRAM_REPORT_TIMEOUT = timedelta(seconds=90)

type TimeProgram = dict[str, list[dict[str, str]]]


# How long the device may take to report the absence dates after the execution
# that changed them has ended
ABSENCE_REPORT_TIMEOUT = timedelta(seconds=90)


@dataclass
class AbsenceChange:
    """A change of the absence that the device has not reported yet."""

    exec_id: str | None
    # The values of the changed states when the change was sent
    values: dict[OverkizState, Any]
    ended_at: datetime | None = None


@dataclass
class TimeProgramChange:
    """A change of a time program that the device has not reported yet."""

    exec_id: str | None
    periods: TimeProgram
    ended_at: datetime | None = None


class RequestedState(NamedTuple):
    """A value sent to the device and the execution that carries it."""

    value: str
    exec_id: str


class AtlanticPassAPCZoneControl(OverkizEntity, ClimateEntity):
    """Representation of Atlantic Pass APC Zone Control."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        ClimateEntityFeature.TURN_OFF | ClimateEntityFeature.TURN_ON
    )

    def __init__(
        self, device_url: str, coordinator: OverkizDataUpdateCoordinator
    ) -> None:
        """Init method."""
        super().__init__(device_url, coordinator)

        # Values sent to the device, oldest first, kept while their execution is running
        self._requested_states: dict[OverkizState, list[RequestedState]] = {}
        self._hvac_mode_lock = asyncio.Lock()

        # The execution that last wrote a time program, by program
        self._time_program_changes: dict[int, TimeProgramChange] = {}
        # The last change of the absence, until the device has reported it
        self._absence_change: AbsenceChange | None = None
        self._absence_lock = asyncio.Lock()
        self._time_program_lock = asyncio.Lock()

        # Local patch: the refresh of the zones planned after a system mode change
        self._cancel_zones_refresh: CALLBACK_TYPE | None = None

        self._attr_hvac_modes = [*HVAC_MODE_TO_OVERKIZ]

        # Cooling is supported by a separate command
        if self.is_auto_hvac_mode_available:
            self._attr_hvac_modes.append(HVACMode.AUTO)

    @property
    def is_auto_hvac_mode_available(self) -> bool:
        """Check if auto mode is available on the ZoneControl."""

        return self.device.supports_command(
            OverkizCommand.SET_HEATING_COOLING_AUTO_SWITCH
        ) and self.device.states.has_value(
            OverkizState.CORE_HEATING_COOLING_AUTO_SWITCH
        )

    @property
    @override
    def hvac_mode(self) -> HVACMode:
        """Return hvac operation ie. heat, cool mode."""

        if (
            self.is_auto_hvac_mode_available
            and cast(
                str,
                self.device.states.get_value(
                    OverkizState.CORE_HEATING_COOLING_AUTO_SWITCH
                ),
            )
            == OverkizCommandParam.ON
        ):
            return HVACMode.AUTO

        return OVERKIZ_TO_HVAC_MODE[
            cast(
                str,
                self.device.states.get_value(OverkizState.IO_PASS_APC_OPERATING_MODE),
            )
        ]

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Forget the requested values whose execution has ended."""
        self._requested_states = {
            state: running
            for state, requested in self._requested_states.items()
            if (
                running := [
                    request
                    for request in requested
                    if request.exec_id in self.coordinator.executions
                ]
            )
        }

        # Note when the execution of an absence or time program change has ended
        self._is_absence_change_pending()
        for program in list(self._time_program_changes):
            self._get_time_program_change(program)
        super()._handle_coordinator_update()

    @override
    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode."""
        requested: dict[OverkizState, str] = {}

        if self.is_auto_hvac_mode_available:
            requested[OverkizState.CORE_HEATING_COOLING_AUTO_SWITCH] = (
                OverkizCommandParam.ON
                if hvac_mode == HVACMode.AUTO
                else OverkizCommandParam.OFF
            )

        if hvac_mode != HVACMode.AUTO:
            requested[OverkizState.IO_PASS_APC_OPERATING_MODE] = HVAC_MODE_TO_OVERKIZ[
                hvac_mode
            ]

        # A later request has to see the values of the one before it
        async with self._hvac_mode_lock:
            # The device rejects an execution with a command that changes nothing.
            # Compare with a value that was just requested, the reported state lags.
            changed = {
                state: value
                for state, value in requested.items()
                if (
                    self._requested_states[state][-1].value
                    if state in self._requested_states
                    else self.device.states.get_value(state)
                )
                != value
            }

            exec_id = await self.executor.async_execute_commands(
                [
                    Command(name=STATE_TO_COMMAND[state], parameters=[value])
                    for state, value in changed.items()
                ]
            )
            if exec_id is not None:
                for state, value in changed.items():
                    self._requested_states.setdefault(state, []).append(
                        RequestedState(value, exec_id)
                    )
                self._plan_zones_refresh()

    # --- Local patch: after a system mode change the zones report their target late
    # or not at all (seen 2026-12-19: 100 s after "drying" the zones reported their
    # cooling targets, 30 s after the system was back in heating, and kept them).
    # Ask for them once, ZONES_REFRESH_DELAY after the last mode change.

    def _plan_zones_refresh(self) -> None:
        """Plan one refresh of what the zones report, after the last mode change."""
        if self._cancel_zones_refresh:
            self._cancel_zones_refresh()
        self._cancel_zones_refresh = async_call_later(
            self.hass, ZONES_REFRESH_DELAY, self._async_refresh_zones
        )

    async def _async_refresh_zones(self, _: datetime) -> None:
        """Ask the zone control for the targets and profiles of its zones."""
        self._cancel_zones_refresh = None
        commands = [
            Command(name=name)
            for name in ZONES_REFRESH_COMMANDS
            if self.device.supports_command(name)
        ]
        if not commands:
            return
        try:
            await self.executor.async_execute_commands(commands)
        except HomeAssistantError as err:
            LOGGER.debug("Refresh of the zones of %s failed: %s", self.entity_id, err)

    @override
    async def async_will_remove_from_hass(self) -> None:
        """Cancel a planned refresh of the zones."""
        if self._cancel_zones_refresh:
            self._cancel_zones_refresh()
            self._cancel_zones_refresh = None
        await super().async_will_remove_from_hass()

    # --- Local patch: time programmes -------------------------------------------------

    def _read_time_program(self, program: int) -> dict[str, list[dict[str, str]]]:
        """Return a programme as {day: [{start, end}, ...]} (empty windows dropped)."""
        raw = self.device.states.get_value(f"core:TimeProgram{program}State")
        result: dict[str, list[dict[str, str]]] = {}
        for entry in raw or []:
            for day, windows in entry.items():
                result[day] = [w for w in windows if w.get("start") != w.get("end")]
        return result

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the time programmes."""
        programs = {
            str(i): self._read_time_program(i)
            for i in TIME_PROGRAM_IDS
            if self.device.states.get_value(f"core:TimeProgram{i}State") is not None
        }
        attrs: dict[str, Any] = {"time_programs": programs} if programs else {}
        for key, state in (
            ("operating_mode", "io:PassAPCOperatingModeState"),
            ("zones_number", "core:ZonesNumberState"),
            ("error_code", "core:ErrorCodeState"),
            ("auto_switch", "core:HeatingCoolingAutoSwitchState"),
            ("absence_heating_temperature", "core:AbsenceHeatingTargetTemperatureState"),
            ("absence_cooling_temperature", "core:AbsenceCoolingTargetTemperatureState"),
        ):
            if (value := self.device.states.get_value(state)) is not None:
                attrs[key] = value
        start = self._read_absence_date("core:AbsenceStartDateTimeState")
        end = self._read_absence_date("core:AbsenceEndDateTimeState")
        attrs["absence_start"] = start.isoformat() if start else None
        attrs["absence_end"] = end.isoformat() if end else None
        now = dt_util.now()
        attrs["absence_active"] = bool(start and end and start <= now < end)
        attrs["absence_planned"] = bool(start and end and now < start)
        return attrs or None

    # --- Local patch: holiday (absence) mode -------------------------------------------

    def _read_absence_date(self, state: str) -> datetime | None:
        """Return an absence date-time as a local datetime (None when unset)."""
        raw = self.device.states.get_value(state)
        if not isinstance(raw, dict):
            return None
        try:
            value = datetime(
                int(raw["year"]), int(raw["month"]), int(raw["day"]),
                int(raw.get("hour", 0)), int(raw.get("minute", 0)),
                tzinfo=dt_util.get_default_time_zone(),
            )
        except (KeyError, TypeError, ValueError):
            return None
        return None if value.year <= 2016 else value

    @staticmethod
    def _absence_date_parameter(value: datetime) -> dict[str, int]:
        """Date-time parameter in the format the controller reports it."""
        value = dt_util.as_local(value)
        return {
            "year": value.year,
            "month": value.month,
            "day": value.day,
            "hour": value.hour,
            "minute": value.minute,
        }

    async def async_set_absence(
        self,
        end: datetime,
        start: datetime | None = None,
        heating_temperature: float | None = None,
    ) -> None:
        """Plan a holiday period (start defaults to now), in ONE API call."""
        # Dates, pending check and cancel: the code of the core branch
        # overkiz-zone-control-absence (2026-12-19); the temperature is local.
        # The device stores hours and minutes only
        start = (dt_util.as_local(start) if start else dt_util.now()).replace(
            second=0, microsecond=0
        )
        end = dt_util.as_local(end).replace(second=0, microsecond=0)
        if end <= start:
            raise ServiceValidationError("The holiday end must be after its start")
        if heating_temperature is not None:
            low, high = ABSENCE_HEATING_RANGE
            if not low <= heating_temperature <= high:
                raise ServiceValidationError(
                    f"Holiday temperature {heating_temperature} is outside {low}-{high}"
                )

        # A later request has to see the execution of the one before it
        async with self._absence_lock:
            self._raise_if_absence_change_pending()

            # The device rejects an execution with a command that changes nothing
            changes = {
                state: Command(name=command, parameters=[date_time])
                for command, state, value in (
                    (
                        OverkizCommand.SET_ABSENCE_START_DATE_TIME,
                        OverkizState.CORE_ABSENCE_START_DATE_TIME,
                        start,
                    ),
                    (
                        OverkizCommand.SET_ABSENCE_END_DATE_TIME,
                        OverkizState.CORE_ABSENCE_END_DATE_TIME,
                        end,
                    ),
                )
                if (
                    date_time := {
                        "year": value.year,
                        "month": value.month,
                        "day": value.day,
                        "hour": value.hour,
                        "minute": value.minute,
                    }
                )
                != self.device.states.get_value(state)
            }
            if heating_temperature is not None:
                current = self.device.states.get_value(
                    "core:AbsenceHeatingTargetTemperatureState"
                )
                if current is None or float(current) != float(heating_temperature):
                    changes["core:AbsenceHeatingTargetTemperatureState"] = Command(
                        name="setAbsenceHeatingTargetTemperature",
                        parameters=[float(heating_temperature)],
                    )
            await self._async_change_absence(changes)

    async def async_cancel_absence(self) -> None:
        """End or cancel the holiday period (one API call)."""
        async with self._absence_lock:
            self._raise_if_absence_change_pending()
            await self._async_change_absence(
                {
                    OverkizState.CORE_ABSENCE_START_DATE_TIME: Command(
                        name=OverkizCommand.CANCEL_ABSENCE, parameters=[]
                    )
                }
            )

    async def _async_change_absence(self, changes: dict[OverkizState, Command]) -> None:
        """Send the commands and remember the states that they change."""
        if not changes:
            return

        values = {state: self.device.states.get_value(state) for state in changes}
        exec_id = await self.executor.async_execute_commands([*changes.values()])
        self._absence_change = AbsenceChange(exec_id, values)
        await self.executor.async_wait_for_execution(exec_id)

    def _is_absence_change_pending(self) -> bool:
        """Return if the last change of the absence is not reported yet."""
        if (change := self._absence_change) is None:
            return False

        if change.exec_id in self.coordinator.executions:
            return True

        if change.ended_at is None:
            change.ended_at = dt_util.utcnow()

        # A failed execution is not waited for, as it may report nothing. Every
        # command that is sent changes its state, so the change is reported once
        # all of them have another value.
        if (
            change.exec_id in self.coordinator.failed_executions
            or all(
                self.device.states.get_value(state) != value
                for state, value in change.values.items()
            )
            or dt_util.utcnow() - change.ended_at >= ABSENCE_REPORT_TIMEOUT
        ):
            self._absence_change = None
            return False

        return True

    def _raise_if_absence_change_pending(self) -> None:
        """Refuse a change of the absence that would use outdated dates."""
        # Only the dates that differ from the reported ones are sent, and these do
        # not have the previous change before the device has reported it.
        if self._is_absence_change_pending():
            raise ServiceValidationError(
                "The holiday is still being changed, try again when that is done",
                translation_domain=DOMAIN,
                translation_key="absence_update_in_progress",
            )

    # --- Local patch: system mode in ONE batch with only the commands that change something
    # (the controller rejects a whole batch when one command is a no-op; the stock
    # async_set_hvac_mode sends two separate executions and can hit that)

    async def async_set_system_mode(self, mode: str) -> None:
        """Set the system to auto (heating/cooling switch), heating, cooling, drying or off."""
        auto = self.device.states.get_value(OverkizState.CORE_HEATING_COOLING_AUTO_SWITCH)
        op = self.device.states.get_value(OverkizState.IO_PASS_APC_OPERATING_MODE)
        want_auto = OverkizCommandParam.ON if mode == "auto" else OverkizCommandParam.OFF
        want_op = {
            "heating": OverkizCommandParam.HEATING,
            "cooling": OverkizCommandParam.COOLING,
            "drying": OverkizCommandParam.DRYING,
            "off": OverkizCommandParam.STOP,
            # auto from "stop" or "drying": start in heating, the auto switch takes over
            "auto": (
                OverkizCommandParam.HEATING
                if op in (OverkizCommandParam.STOP, OverkizCommandParam.DRYING)
                else op
            ),
        }[mode]
        commands = []
        if auto is not None and auto != want_auto:
            commands.append(Command(name="setHeatingCoolingAutoSwitch", parameters=[want_auto]))
        if op != want_op:
            commands.append(Command(name="setPassAPCOperatingMode", parameters=[want_op]))
        if commands:
            try:
                await self.executor.async_execute_commands_confirmed(commands)
            finally:
                self._plan_zones_refresh()

    # --- Time programmes as on the core branch overkiz-zone-control-time-programs

    def _get_time_program(self, program: int) -> TimeProgram:
        """Return the comfort periods of a time program per day."""
        days = cast(
            list[TimeProgram] | None,
            self.device.states.get_value(TIME_PROGRAM_STATES[program]),
        )
        return {
            day: [
                period
                for period in periods
                if period[OverkizServiceArgument.START]
                != period[OverkizServiceArgument.END]
            ]
            for entry in days or []
            for day, periods in entry.items()
        }

    def get_time_programs(self) -> dict[str, TimeProgram]:
        """Return the comfort periods of all time programs."""
        return {
            str(program): self._get_time_program(program)
            for program in TIME_PROGRAM_STATES
        }

    async def async_set_time_program(
        self, program: int, schedule: dict[str, list[dict[str, time]]]
    ) -> None:
        """Set the comfort periods of a time program, days not given are kept."""
        # A later request has to see the execution of the one before it
        async with self._time_program_lock:
            # The days that are kept come from the reported state, which does not
            # have the previous change before the device has reported it.
            change = self._get_time_program_change(program)
            if change is not None and (
                change.ended_at is None
                or dt_util.utcnow() - change.ended_at < TIME_PROGRAM_REPORT_TIMEOUT
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="time_program_update_in_progress",
                    translation_placeholders={"program": str(program)},
                )

            # A change that is still not reported leaves the program unknown
            current = {} if change is not None else self._get_time_program(program)
            sent: TimeProgram = {}
            for day in TIME_PROGRAM_DAYS:
                if day in schedule:
                    sent[day] = self._validate_periods(day, schedule[day])
                elif day in current:
                    sent[day] = current[day]
                else:
                    # Sending the day without periods would clear it on the device
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="time_program_not_reported",
                        translation_placeholders={"program": str(program)},
                    )
            days: list[TimeProgram] = [
                {
                    day: periods
                    + [TIME_PROGRAM_UNUSED_PERIOD]
                    * (TIME_PROGRAM_PERIODS_PER_DAY - len(periods))
                }
                for day, periods in sent.items()
            ]

            # Refresh in the same execution, the device does not report the change
            exec_id = await self.executor.async_execute_commands(
                [
                    Command(
                        name=OverkizCommand.SET_TIME_PROGRAM_BY_ID,
                        parameters=[str(program), days],
                    ),
                    Command(
                        name=OverkizCommand.REFRESH_TIME_PROGRAM_BY_ID,
                        parameters=[str(program)],
                    ),
                ]
            )
            self._time_program_changes[program] = TimeProgramChange(exec_id, sent)
        # Local patch: report a rejection by the device to the caller
        await self.executor.async_wait_for_execution(exec_id)

    def _get_time_program_change(self, program: int) -> TimeProgramChange | None:
        """Return the last change of a time program when it is not reported yet."""
        if (change := self._time_program_changes.get(program)) is None:
            return None

        if change.exec_id in self.coordinator.executions:
            return change

        # A failed execution has changed nothing, the reported program still holds
        if (
            change.exec_id in self.coordinator.failed_executions
            or self._get_time_program(program) == change.periods
        ):
            del self._time_program_changes[program]
            return None

        if change.ended_at is None:
            change.ended_at = dt_util.utcnow()
        return change

    @staticmethod
    def _validate_periods(
        day: str, periods: list[dict[str, time]]
    ) -> list[dict[str, str]]:
        """Return the periods of a day in device format, sorted by start time."""
        # The device stores hours and minutes only
        periods = sorted(
            (
                {
                    key: value.replace(second=0, microsecond=0)
                    for key, value in period.items()
                }
                for period in periods
            ),
            key=lambda period: period[OverkizServiceArgument.START],
        )
        previous_end: time | None = None
        for period in periods:
            start = period[OverkizServiceArgument.START]
            end = period[OverkizServiceArgument.END]
            if end <= start:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="time_program_period_end_before_start",
                    translation_placeholders={"day": day},
                )
            if previous_end is not None and start < previous_end:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="time_program_periods_overlap",
                    translation_placeholders={"day": day},
                )
            previous_end = end

        return [
            {key: value.strftime("%H:%M") for key, value in period.items()}
            for period in periods
        ]
