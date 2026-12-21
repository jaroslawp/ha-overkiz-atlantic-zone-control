"""Support for Atlantic Pass APC Heating Control."""

from asyncio import sleep
from datetime import datetime, timedelta
from typing import Any, cast, override

from propcache.api import cached_property
from pyoverkiz.enums import OverkizCommand, OverkizCommandParam, OverkizState
from pyoverkiz.models import Command

from homeassistant.components.climate import (
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    PRESET_NONE,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_HALVES
from homeassistant.core import CALLBACK_TYPE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later

from ..const import LOGGER
from ..coordinator import OverkizDataUpdateCoordinator
from ..executor import OverkizExecutor
from .atlantic_pass_apc_heating_zone import AtlanticPassAPCHeatingZone

PRESET_SCHEDULE = "schedule"
PRESET_MANUAL = "manual"

OVERKIZ_MODE_TO_PRESET_MODES: dict[str, str] = {
    OverkizCommandParam.MANU: PRESET_MANUAL,
    OverkizCommandParam.INTERNAL_SCHEDULING: PRESET_SCHEDULE,
}

PRESET_MODES_TO_OVERKIZ = {v: k for k, v in OVERKIZ_MODE_TO_PRESET_MODES.items()}

# Local patch: after a change of its mode or override the zone reports its profile and
# current target late or not at all (seen 2026-12-21: still "manu" / the override's 21.0
# minutes after going back to the schedule). Ask for them once, after the last change.
# The zone's own refresh commands complete but change nothing (2026-12-21: an override
# shown in the Cozytouch app stayed "eco" in HA); the zone control's per-zone refresh works.
TARGET_REFRESH_DELAY = timedelta(seconds=60)
TARGET_REFRESH_COMMANDS = (
    "refreshZonesTargetTemperature",
    "refreshZonesPassAPCHeatingProfile",
    "refreshZonesPassAPCCoolingProfile",
)
TARGET_CHANGING_COMMANDS = {
    "setPassAPCHeatingMode",
    "setPassAPCCoolingMode",
    "setHeatingTargetTemperature",
    "setCoolingTargetTemperature",
    "setDerogationOnOffState",
    "setHeatingOnOffState",
    "setCoolingOnOffState",
    "setActiveHeatingTimeProgram",
    "setActiveCoolingTimeProgram",
}

# Maps the HVAC current ZoneControl system operating mode.
OVERKIZ_TO_HVAC_ACTION: dict[str, HVACAction] = {
    OverkizCommandParam.COOLING: HVACAction.COOLING,
    OverkizCommandParam.DRYING: HVACAction.DRYING,
    OverkizCommandParam.HEATING: HVACAction.HEATING,
    # There is no known way to differentiate OFF from Idle.
    OverkizCommandParam.STOP: HVACAction.OFF,
}

HVAC_ACTION_TO_OVERKIZ_PROFILE_STATE: dict[HVACAction, OverkizState] = {
    HVACAction.COOLING: OverkizState.IO_PASS_APC_COOLING_PROFILE,
    HVACAction.HEATING: OverkizState.IO_PASS_APC_HEATING_PROFILE,
}

HVAC_ACTION_TO_OVERKIZ_MODE_STATE: dict[HVACAction, OverkizState] = {
    HVACAction.COOLING: OverkizState.IO_PASS_APC_COOLING_MODE,
    HVACAction.HEATING: OverkizState.IO_PASS_APC_HEATING_MODE,
}

TEMPERATURE_ZONECONTROL_DEVICE_INDEX = 1

SUPPORTED_FEATURES: ClimateEntityFeature = (
    ClimateEntityFeature.PRESET_MODE
    | ClimateEntityFeature.TURN_OFF
    | ClimateEntityFeature.TURN_ON
)

OVERKIZ_THERMAL_CONFIGURATION_TO_HVAC_MODE: dict[
    OverkizCommandParam, tuple[HVACMode, ClimateEntityFeature]
] = {
    OverkizCommandParam.COOLING: (
        HVACMode.COOL,
        SUPPORTED_FEATURES | ClimateEntityFeature.TARGET_TEMPERATURE,
    ),
    OverkizCommandParam.HEATING: (
        HVACMode.HEAT,
        SUPPORTED_FEATURES | ClimateEntityFeature.TARGET_TEMPERATURE,
    ),
    OverkizCommandParam.HEATING_AND_COOLING: (
        HVACMode.HEAT_COOL,
        SUPPORTED_FEATURES | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE,
    ),
}


# Those device depends on a main probe that choose the
# operating mode (heating, cooling, ...).
class AtlanticPassAPCZoneControlZone(AtlanticPassAPCHeatingZone):
    """Representation of Atlantic Pass APC Heating And Cooling Zone Control."""

    _attr_target_temperature_step = PRECISION_HALVES

    def __init__(
        self, device_url: str, coordinator: OverkizDataUpdateCoordinator
    ) -> None:
        """Init method."""
        super().__init__(device_url, coordinator)

        # When using derogated temperature, we fallback to legacy behavior.
        if self.is_using_derogated_temperature_fallback:
            return

        self._attr_hvac_modes = []
        self._attr_supported_features = ClimateEntityFeature(0)

        # Modes depends on device capabilities.
        if (thermal_configuration := self.thermal_configuration) is not None:
            (
                device_hvac_mode,
                climate_entity_feature,
            ) = thermal_configuration
            self._attr_hvac_modes = [device_hvac_mode, HVACMode.OFF]
            self._attr_supported_features = climate_entity_feature

        # Those are available and tested presets on Shogun.
        self._attr_preset_modes = [*PRESET_MODES_TO_OVERKIZ]

        # Those APC Heating and Cooling probes depends on the
        # zone control device (main probe). Only the base device
        # (#1) can be used to get/set some states. Like to
        # retrieve and set the current operating mode
        # (heating, cooling, drying, off).

        self.zone_control_executor: OverkizExecutor | None = None

        if (
            zone_control_device := self.executor.linked_device(
                TEMPERATURE_ZONECONTROL_DEVICE_INDEX
            )
        ) is not None:
            self.zone_control_executor = OverkizExecutor(
                zone_control_device.device_url,
                coordinator,
            )

    @cached_property
    def thermal_configuration(self) -> tuple[HVACMode, ClimateEntityFeature] | None:
        """Retrieve thermal configuration for this devices."""

        if (
            (
                state_thermal_configuration := cast(
                    OverkizCommandParam | None,
                    self.device.states.get_value(
                        OverkizState.CORE_THERMAL_CONFIGURATION
                    ),
                )
            )
            is not None
            and state_thermal_configuration
            in OVERKIZ_THERMAL_CONFIGURATION_TO_HVAC_MODE
        ):
            return OVERKIZ_THERMAL_CONFIGURATION_TO_HVAC_MODE[
                state_thermal_configuration
            ]

        return None

    @cached_property
    def device_hvac_mode(self) -> HVACMode | None:
        """ZoneControlZone device has a single possible mode."""

        return (
            None
            if self.thermal_configuration is None
            else self.thermal_configuration[0]
        )

    @property
    def is_using_derogated_temperature_fallback(self) -> bool:
        """Check if the device behave like the Pass APC Heating Zone."""

        return self.device.supports_command(
            OverkizCommand.SET_DEROGATED_TARGET_TEMPERATURE
        )

    @property
    def zone_control_hvac_action(self) -> HVACAction:
        """Return hvac operation ie. heat, cool, dry, off mode."""

        if self.zone_control_executor is not None and (
            (
                state := self.zone_control_executor.device.states.get_value(
                    OverkizState.IO_PASS_APC_OPERATING_MODE
                )
            )
            is not None
        ):
            return OVERKIZ_TO_HVAC_ACTION[cast(str, state)]

        return HVACAction.OFF

    @property
    @override
    def hvac_action(self) -> HVACAction | None:
        """Return the current running hvac operation."""

        # When ZoneControl action is heating/cooling but Zone is
        # stopped, means the zone is idle.
        if (
            hvac_action := self.zone_control_hvac_action
        ) in HVAC_ACTION_TO_OVERKIZ_PROFILE_STATE and cast(
            str,
            self.device.states.get_value(
                HVAC_ACTION_TO_OVERKIZ_PROFILE_STATE[hvac_action]
            ),
        ) == OverkizCommandParam.STOP:
            return HVACAction.IDLE

        return hvac_action

    @property
    @override
    def hvac_mode(self) -> HVACMode:
        """Return hvac operation ie. heat, cool, dry, off mode."""

        if self.is_using_derogated_temperature_fallback:
            return super().hvac_mode

        if (device_hvac_mode := self.device_hvac_mode) is None:
            return HVACMode.OFF

        cooling_is_off = cast(
            str,
            self.device.states.get_value(OverkizState.CORE_COOLING_ON_OFF),
        ) in (OverkizCommandParam.OFF, None)

        heating_is_off = cast(
            str,
            self.device.states.get_value(OverkizState.CORE_HEATING_ON_OFF),
        ) in (OverkizCommandParam.OFF, None)

        # Device is Stopped, it means the air flux is flowing
        # but its venting door is closed.
        if (
            (device_hvac_mode == HVACMode.COOL and cooling_is_off)
            or (device_hvac_mode == HVACMode.HEAT and heating_is_off)
            or (
                device_hvac_mode == HVACMode.HEAT_COOL
                and cooling_is_off
                and heating_is_off
            )
        ):
            return HVACMode.OFF

        return device_hvac_mode

    @override
    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode."""

        if self.is_using_derogated_temperature_fallback:
            await super().async_set_hvac_mode(hvac_mode)
            return

        # They are mainly managed by the Zone Control device
        # However, it make sense to map the OFF Mode to the Overkiz STOP Preset

        on_off_target_command_param = (
            OverkizCommandParam.OFF
            if hvac_mode == HVACMode.OFF
            else OverkizCommandParam.ON
        )

        await self.executor.async_execute_command(
            OverkizCommand.SET_COOLING_ON_OFF,
            on_off_target_command_param,
        )
        await self.executor.async_execute_command(
            OverkizCommand.SET_HEATING_ON_OFF,
            on_off_target_command_param,
        )

        await self.async_refresh_modes()

    @property
    @override
    def preset_mode(self) -> str | None:
        """Return the current preset mode, e.g., schedule, manual."""

        if self.is_using_derogated_temperature_fallback:
            return super().preset_mode

        if (
            self.zone_control_hvac_action in HVAC_ACTION_TO_OVERKIZ_MODE_STATE
            and (
                mode_state := HVAC_ACTION_TO_OVERKIZ_MODE_STATE[
                    self.zone_control_hvac_action
                ]
            )
            and (
                (
                    mode := OVERKIZ_MODE_TO_PRESET_MODES[
                        cast(str, self.device.states.get_value(mode_state))
                    ]
                )
                is not None
            )
        ):
            return mode

        return PRESET_NONE

    @override
    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode."""

        if self.is_using_derogated_temperature_fallback:
            await super().async_set_preset_mode(preset_mode)
            return

        mode = PRESET_MODES_TO_OVERKIZ[preset_mode]

        # For consistency, it is better both are synced like on the Thermostat.
        await self.executor.async_execute_command(
            OverkizCommand.SET_PASS_APC_HEATING_MODE, mode
        )
        await self.executor.async_execute_command(
            OverkizCommand.SET_PASS_APC_COOLING_MODE, mode
        )

        await self.async_refresh_modes()

    @property
    @override
    def native_target_temperature(self) -> float | None:
        """Return hvac target temperature."""

        if self.is_using_derogated_temperature_fallback:
            return super().native_target_temperature

        device_hvac_mode = self.device_hvac_mode

        if device_hvac_mode == HVACMode.HEAT_COOL:
            return None

        if device_hvac_mode == HVACMode.COOL:
            return cast(
                float,
                self.device.states.get_value(
                    OverkizState.CORE_COOLING_TARGET_TEMPERATURE
                ),
            )

        if device_hvac_mode == HVACMode.HEAT:
            return cast(
                float,
                self.device.states.get_value(
                    OverkizState.CORE_HEATING_TARGET_TEMPERATURE
                ),
            )

        return cast(
            float, self.device.states.get_value(OverkizState.CORE_TARGET_TEMPERATURE)
        )

    @property
    @override
    def native_target_temperature_high(self) -> float | None:
        """Return the highbound target temperature we try to reach (cooling)."""

        if self.device_hvac_mode != HVACMode.HEAT_COOL:
            return None

        return cast(
            float,
            self.device.states.get_value(OverkizState.CORE_COOLING_TARGET_TEMPERATURE),
        )

    @property
    @override
    def native_target_temperature_low(self) -> float | None:
        """Return the lowbound target temperature we try to reach (heating)."""

        if self.device_hvac_mode != HVACMode.HEAT_COOL:
            return None

        return cast(
            float,
            self.device.states.get_value(OverkizState.CORE_HEATING_TARGET_TEMPERATURE),
        )

    @override
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new temperature."""

        if self.is_using_derogated_temperature_fallback:
            await super().async_set_temperature(**kwargs)
            return

        target_temperature = kwargs.get(ATTR_TEMPERATURE)
        target_temp_low = kwargs.get(ATTR_TARGET_TEMP_LOW)
        target_temp_high = kwargs.get(ATTR_TARGET_TEMP_HIGH)
        hvac_mode = self.hvac_mode

        if hvac_mode == HVACMode.HEAT_COOL:
            if target_temp_low is not None:
                await self.executor.async_execute_command(
                    OverkizCommand.SET_HEATING_TARGET_TEMPERATURE,
                    target_temp_low,
                )

            if target_temp_high is not None:
                await self.executor.async_execute_command(
                    OverkizCommand.SET_COOLING_TARGET_TEMPERATURE,
                    target_temp_high,
                )

        elif target_temperature is not None:
            if hvac_mode == HVACMode.HEAT:
                await self.executor.async_execute_command(
                    OverkizCommand.SET_HEATING_TARGET_TEMPERATURE,
                    target_temperature,
                )

            elif hvac_mode == HVACMode.COOL:
                await self.executor.async_execute_command(
                    OverkizCommand.SET_COOLING_TARGET_TEMPERATURE,
                    target_temperature,
                )

        await self.executor.async_execute_command(
            OverkizCommand.SET_DEROGATION_ON_OFF_STATE,
            OverkizCommandParam.ON,
        )

        await self.async_refresh_modes()

    async def async_refresh_modes(self) -> None:
        """Refresh the device modes to have new states."""

        # The device needs a bit of time to update everything before a refresh.
        await sleep(2)

        await self.executor.async_execute_command(
            OverkizCommand.REFRESH_PASS_APC_HEATING_MODE
        )

        await self.executor.async_execute_command(
            OverkizCommand.REFRESH_PASS_APC_HEATING_PROFILE
        )

        await self.executor.async_execute_command(
            OverkizCommand.REFRESH_PASS_APC_COOLING_MODE
        )

        await self.executor.async_execute_command(
            OverkizCommand.REFRESH_PASS_APC_COOLING_PROFILE
        )

        await self.executor.async_execute_command(
            OverkizCommand.REFRESH_TARGET_TEMPERATURE
        )

    @property
    @override
    def min_temp(self) -> float:
        """Return Minimum Temperature for AC of this group."""

        device_hvac_mode = self.device_hvac_mode

        if device_hvac_mode in (HVACMode.HEAT, HVACMode.HEAT_COOL):
            return cast(
                float,
                self.device.states.get_value(
                    OverkizState.CORE_MINIMUM_HEATING_TARGET_TEMPERATURE
                ),
            )

        if device_hvac_mode == HVACMode.COOL:
            return cast(
                float,
                self.device.states.get_value(
                    OverkizState.CORE_MINIMUM_COOLING_TARGET_TEMPERATURE
                ),
            )

        return super().min_temp

    @property
    @override
    def max_temp(self) -> float:
        """Return Max Temperature for AC of this group."""

        device_hvac_mode = self.device_hvac_mode

        if device_hvac_mode == HVACMode.HEAT:
            return cast(
                float,
                self.device.states.get_value(
                    OverkizState.CORE_MAXIMUM_HEATING_TARGET_TEMPERATURE
                ),
            )

        if device_hvac_mode in (HVACMode.COOL, HVACMode.HEAT_COOL):
            return cast(
                float,
                self.device.states.get_value(
                    OverkizState.CORE_MAXIMUM_COOLING_TARGET_TEMPERATURE
                ),
            )

        return super().max_temp

    # --- Local patch: time programme of the zone --------------------------------------

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the time programme (1-4) the zone follows."""
        attrs: dict[str, Any] = {}
        for key, state in (
            ("active_heating_time_program", "core:ActiveHeatingTimeProgramState"),
            ("active_cooling_time_program", "core:ActiveCoolingTimeProgramState"),
        ):
            value = self.device.states.get_value(state)
            if value is not None:
                attrs[key] = int(value)
        for key, state in (
            ("comfort_heating_temperature", "core:ComfortHeatingTargetTemperatureState"),
            ("eco_heating_temperature", "core:EcoHeatingTargetTemperatureState"),
            ("comfort_cooling_temperature", "core:ComfortCoolingTargetTemperatureState"),
            ("eco_cooling_temperature", "core:EcoCoolingTargetTemperatureState"),
            ("heating_profile", "io:PassAPCHeatingProfileState"),
            ("cooling_profile", "io:PassAPCCoolingProfileState"),
            ("heating_mode", "io:PassAPCHeatingModeState"),
            ("cooling_mode", "io:PassAPCCoolingModeState"),
            ("thermal_configuration", "core:ThermalConfigurationState"),
            ("current_target_temperature", "core:TargetTemperatureState"),
            ("heating_target_temperature", "core:HeatingTargetTemperatureState"),
            ("cooling_target_temperature", "core:CoolingTargetTemperatureState"),
            ("minimum_heating_temperature", "core:MinimumHeatingTargetTemperatureState"),
            ("maximum_heating_temperature", "core:MaximumHeatingTargetTemperatureState"),
            ("minimum_cooling_temperature", "core:MinimumCoolingTargetTemperatureState"),
            ("maximum_cooling_temperature", "core:MaximumCoolingTargetTemperatureState"),
        ):
            value = self.device.states.get_value(state)
            if value is not None:
                attrs[key] = value
        # Local patch: zone switched on/off for heating and cooling
        for key, state in (("heating_on", "core:HeatingOnOffState"), ("cooling_on", "core:CoolingOnOffState")):
            if (value := self.device.states.get_value(state)) is not None:
                attrs[key] = value == OverkizCommandParam.ON
        # Local patch: temporary override (derogation) of the zone's programme
        if (derogation := self.device.states.get_value("core:DerogationOnOffState")) is not None:
            attrs["derogation"] = derogation == OverkizCommandParam.ON
        return attrs or None

    async def async_set_zone_settings(
        self,
        program: int | None = None,
        comfort_heating: float | None = None,
        eco_heating: float | None = None,
        comfort_cooling: float | None = None,
        eco_cooling: float | None = None,
        derogation_temperature: float | None = None,
        derogation: bool | None = None,
        heating_on: bool | None = None,
        cooling_on: bool | None = None,
        mode: str | None = None,
        manual_temperature: float | None = None,
    ) -> None:
        """Set the zone's programme, comfort / eco temperatures, mode and override in ONE API call.

        mode: "schedule" (follow the time programme) or "manual" (hold manual_temperature until the
        mode is changed again); heating and cooling are switched together, as in the Cozytouch app.
        manual_temperature: the manual-mode target, in the controller's current operating mode
        (heating or cooling); needs the zone in manual mode or mode="manual".
        derogation_temperature starts (or changes) a temporary override at that temperature, in the
        controller's current operating mode (heating or cooling); derogation=False ends it.
        """
        commands = []
        if mode is not None:
            if mode not in PRESET_MODES_TO_OVERKIZ:
                raise ServiceValidationError(f"Unknown mode {mode} (schedule or manual)")
            # Local patch: real manual mode (manu) vs the time programme (internalScheduling)
            wanted_mode = PRESET_MODES_TO_OVERKIZ[mode]
            for state, name in (
                (OverkizState.IO_PASS_APC_HEATING_MODE, "setPassAPCHeatingMode"),
                (OverkizState.IO_PASS_APC_COOLING_MODE, "setPassAPCCoolingMode"),
            ):
                if self.device.states.get_value(state) != wanted_mode:
                    commands.append(Command(name=name, parameters=[wanted_mode]))
        if manual_temperature is not None:
            in_manual = (
                mode == PRESET_MANUAL
                if mode is not None
                else self.device.states.get_value(OverkizState.IO_PASS_APC_HEATING_MODE)
                == OverkizCommandParam.MANU
            )
            if not in_manual:
                raise ServiceValidationError(
                    "manual_temperature needs the zone in manual mode (or mode: manual)"
                )
            name, state, low, high = self._target_command("Manual temperature")
            if not low <= manual_temperature <= high:
                raise ServiceValidationError(
                    f"Manual temperature {manual_temperature} is outside {low}-{high}"
                )
            if self.device.states.get_value(state) != float(manual_temperature):
                commands.append(Command(name=name, parameters=[float(manual_temperature)]))
        if program is not None:
            if program not in (1, 2, 3, 4):
                raise ServiceValidationError(f"Unknown time programme {program}")
            commands.append(
                Command(name="setActiveHeatingTimeProgram", parameters=[str(program)])
            )
            commands.append(
                Command(name="setActiveCoolingTimeProgram", parameters=[str(program)])
            )
        for name, value, low, high in (
            ("setComfortHeatingTargetTemperature", comfort_heating, 16.0, 24.0),
            ("setEcoHeatingTargetTemperature", eco_heating, 16.0, 24.0),
            ("setComfortCoolingTargetTemperature", comfort_cooling, 18.0, 27.0),
            ("setEcoCoolingTargetTemperature", eco_cooling, 18.0, 27.0),
        ):
            if value is None:
                continue
            if not low <= value <= high:
                raise ServiceValidationError(f"{name}: {value} is outside {low}-{high}")
            commands.append(Command(name=name, parameters=[float(value)]))
        if derogation_temperature is not None:
            if manual_temperature is not None:
                raise ServiceValidationError(
                    "Give either manual_temperature or derogation_temperature, not both"
                )
            name, state, low, high = self._target_command("An override")
            if not low <= derogation_temperature <= high:
                raise ServiceValidationError(
                    f"Override {derogation_temperature} is outside {low}-{high}"
                )
            # The controller rejects a whole batch (DEVICE_DEFECT) when a command does not
            # change anything (seen 2026-12-18), so only send what differs.
            derogation_on = (
                self.device.states.get_value("core:DerogationOnOffState")
                == OverkizCommandParam.ON
            )
            if self.device.states.get_value(state) != float(derogation_temperature):
                commands.append(
                    Command(name=name, parameters=[float(derogation_temperature)])
                )
            if not derogation_on:
                commands.append(
                    Command(
                        name="setDerogationOnOffState", parameters=[OverkizCommandParam.ON]
                    )
                )
        elif derogation is False and (
            self.device.states.get_value("core:DerogationOnOffState")
            == OverkizCommandParam.ON
        ):
            commands.append(
                Command(name="setDerogationOnOffState", parameters=[OverkizCommandParam.OFF])
            )
        for wanted, state, name in (
            (heating_on, "core:HeatingOnOffState", "setHeatingOnOffState"),
            (cooling_on, "core:CoolingOnOffState", "setCoolingOnOffState"),
        ):
            if wanted is None:
                continue
            target = OverkizCommandParam.ON if wanted else OverkizCommandParam.OFF
            if self.device.states.get_value(state) != target:
                commands.append(Command(name=name, parameters=[target]))
        if not commands:
            return
        changes_target = any(c.name in TARGET_CHANGING_COMMANDS for c in commands)
        commands.append(Command(name="advancedRefresh", parameters=["normal"]))
        try:
            await self.executor.async_execute_commands_confirmed(commands)
        finally:
            # also after a rejection: part of the batch may have been applied
            if changes_target:
                self._plan_target_refresh()

    def _plan_target_refresh(self) -> None:
        """Plan one refresh of the zone's profile and target, after its last change."""
        if cancel := getattr(self, "_cancel_target_refresh", None):
            cancel()
        self._cancel_target_refresh: CALLBACK_TYPE | None = async_call_later(
            self.hass, TARGET_REFRESH_DELAY, self._async_refresh_target
        )

    async def _async_refresh_target(self, _: datetime) -> None:
        """Ask the zone control for the targets and profiles of its zones (one request)."""
        self._cancel_target_refresh = None
        if (executor := self.zone_control_executor) is None:
            return
        commands = [
            Command(name=name)
            for name in TARGET_REFRESH_COMMANDS
            if executor.device.supports_command(name)
        ]
        if not commands:
            return
        try:
            await executor.async_execute_commands(commands)
        except HomeAssistantError as err:
            LOGGER.debug("Refresh of the target of %s failed: %s", self.entity_id, err)

    @override
    async def async_will_remove_from_hass(self) -> None:
        """Cancel a planned refresh of the target."""
        if cancel := getattr(self, "_cancel_target_refresh", None):
            cancel()
            self._cancel_target_refresh = None
        await super().async_will_remove_from_hass()

    def _target_command(self, what: str) -> tuple[str, str, float, float]:
        """Command, state and limits of the zone's target in the current operating mode."""
        if self.zone_control_hvac_action == HVACAction.COOLING:
            return (
                "setCoolingTargetTemperature",
                "core:CoolingTargetTemperatureState",
                cast(float, self.device.states.get_value(
                    OverkizState.CORE_MINIMUM_COOLING_TARGET_TEMPERATURE) or 18.0),
                cast(float, self.device.states.get_value(
                    OverkizState.CORE_MAXIMUM_COOLING_TARGET_TEMPERATURE) or 27.0),
            )
        if self.zone_control_hvac_action == HVACAction.HEATING:
            return (
                "setHeatingTargetTemperature",
                "core:HeatingTargetTemperatureState",
                cast(float, self.device.states.get_value(
                    OverkizState.CORE_MINIMUM_HEATING_TARGET_TEMPERATURE) or 16.0),
                cast(float, self.device.states.get_value(
                    OverkizState.CORE_MAXIMUM_HEATING_TARGET_TEMPERATURE) or 24.0),
            )
        raise ServiceValidationError(
            f"{what} needs the zone control in heating or cooling mode"
        )

    async def async_set_zone_temperatures(
        self,
        comfort_heating: float | None = None,
        eco_heating: float | None = None,
        comfort_cooling: float | None = None,
        eco_cooling: float | None = None,
    ) -> None:
        """Set the comfort / eco target temperatures of the zone (one API call)."""
        commands = []
        for name, value, low, high in (
            ("setComfortHeatingTargetTemperature", comfort_heating, 16.0, 24.0),
            ("setEcoHeatingTargetTemperature", eco_heating, 16.0, 24.0),
            ("setComfortCoolingTargetTemperature", comfort_cooling, 18.0, 27.0),
            ("setEcoCoolingTargetTemperature", eco_cooling, 18.0, 27.0),
        ):
            if value is None:
                continue
            if not low <= value <= high:
                raise ServiceValidationError(
                    f"{name}: {value} is outside {low}-{high}"
                )
            commands.append(Command(name=name, parameters=[float(value)]))
        if not commands:
            return
        commands.append(Command(name="advancedRefresh", parameters=["normal"]))
        await self.executor.async_execute_commands(commands)

    async def async_set_active_time_program(
        self, program: int, mode: str = "both"
    ) -> None:
        """Choose the time programme (1-4) the zone follows."""
        # One API call (the Atlantic cloud is strictly rate limited): set + read back.
        commands = []
        if mode in ("heating", "both"):
            commands.append(
                Command(name="setActiveHeatingTimeProgram", parameters=[str(program)])
            )
        if mode in ("cooling", "both"):
            commands.append(
                Command(name="setActiveCoolingTimeProgram", parameters=[str(program)])
            )
        commands.append(Command(name="advancedRefresh", parameters=["normal"]))
        await self.executor.async_execute_commands(commands)
