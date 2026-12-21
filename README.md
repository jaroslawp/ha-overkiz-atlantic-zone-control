# Overkiz with Atlantic Pass APC Zone Control support (patched copy)

> ## ⚠️ Unofficial, modified build by [@jaroslawp](https://github.com/jaroslawp)
>
> This is **not** the Home Assistant Overkiz integration. It is a modified copy of it that replaces the built-in one
> and adds Atlantic Pass APC Zone Control support. It is maintained by one person for their own installation, shared
> as is, and is **not supported by Home Assistant or the Overkiz maintainers**: report problems
> [here](https://github.com/jaroslawp/ha-overkiz-atlantic-zone-control/issues), never in the Home Assistant core
> tracker.
>
> **Credit to the original author.** The Overkiz integration was written by
> [@imicknl](https://github.com/imicknl) and the Home Assistant core contributors; everything here that is not
> Zone Control support is their work. The manifest lists `@jaroslawp` as code owner only because this copy is
> maintained here, so that HACS does not attribute my changes to them. Releases come from `main` (Zone Control only); pre-releases come from `local-patches` (`main` plus two private
> patches, version `+local1`).

> **Upstream.** The Zone Control support in this copy is proposed to Home Assistant core in five pull requests:
>
> - [#198991](https://github.com/home-assistant/core/pull/198991): program selects, comfort / eco temperature numbers
> - [#199004](https://github.com/home-assistant/core/pull/199004): HVAC mode as one execution
> - [#199031](https://github.com/home-assistant/core/pull/199031): heating, cooling and override switches
> - [#199104](https://github.com/home-assistant/core/pull/199104): time program actions
> - [#199112](https://github.com/home-assistant/core/pull/199112): absence actions
>
> This copy carries all of it at once, plus a few extras, and is meant for the time until they are merged and released.
> More pull requests will follow once these five are reviewed, for the extras that are not proposed yet: the
> `set_zone_settings` action (a zone's settings in one execution), the zone mode (schedule / manual) as one execution,
> and entities for what the zone attributes show today (zone mode, profile, error code). `set_system_mode` and the
> attributes themselves stay in this copy only: upstream, the HVAC mode change of #199004 and entities cover them.
> Dashboard cards that use it: [jaroslawp/overkiz-atlantic-zone-control-cards](https://github.com/jaroslawp/overkiz-atlantic-zone-control-cards).

A copy of Home Assistant's `overkiz` integration (base: core commit c5af86d, pyoverkiz 2.3.2) with local changes,
installed as a custom component so it replaces the built-in one.

## What is added

- `climate.zone_control`: attributes `time_programs`, `operating_mode`, `zones_number`, `absence_*`, `error_code`,
  `auto_switch`; HVAC mode set in one execution.
- Zone climates: active heating / cooling schedule, comfort / eco temperatures, profiles, targets, limits, `derogation`,
  `heating_on` / `cooling_on`.
- Per-zone entities: numbers (comfort / eco temperatures), selects (schedule), switches (Heating, Cooling, Temperature
  override).
- Actions: `overkiz.get_time_programs`, `overkiz.set_time_program`, `overkiz.set_zone_settings`, `overkiz.set_absence`,
  `overkiz.cancel_absence`, `overkiz.set_system_mode`, and the older `set_active_time_program` / `set_zone_temperatures`.
- Zone modes in `overkiz.set_zone_settings`: `mode: schedule | manual` (the controller's `internalScheduling` / `manu`,
  heating and cooling together) with `manual_temperature` (held until the mode changes), separate from the temporary
  override (`derogation_temperature`, `derogation: false` ends it) and from `heating_on` / `cooling_on` (off). The
  zone's `heating_mode` / `cooling_mode` attributes and the `schedule` / `manual` preset show the mode.

The controller rejects a whole batch when one command changes nothing, so the actions send only what differs. The Zone
Control actions wait (up to 30 s) for the device's answer to their execution and fail with "Rejected by the heating:
<command>: <reason>" when the device rejects it (the cloud accepts every request at once; the result only comes in
the event stream). A zone's profile and current target are refreshed through the zone control once, 60 s after the last change of any zone setting (one planned refresh per zone control, shared by the zone actions, the system mode and the zone switches, selects and numbers, as in the upstream pull requests). The
Atlantic cloud is strictly rate limited: one batched request per action.

## Branches

- `main`: the Zone Control additions only. Manifest version `2026.12.0+zonecontrol1`.
- `local-patches`: `main` plus two private changes, version `2026.12.0+local1`:
  `entity.py` ignores the `available` flag the Cozytouch cloud reports for a device, and `coordinator.py` logs in again
  with the stored credentials (up to 3 times) before asking for re-authentication.

Parts of the Zone Control work are proposed to Home Assistant core as separate pull requests; this copy carries all of
it at once and is ahead of them.

## Install

[![Open your Home Assistant instance and open this repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jaroslawp&repository=ha-overkiz-atlantic-zone-control&category=integration)

With HACS: add this repository as a custom repository of type "Integration", download it, restart Home Assistant.
(HACS only works with public repositories.) Compared with the copy this was imported from, `manifest.json` only gained
the `issue_tracker` key HACS asks for.

By hand: copy `custom_components/overkiz` to `/config/custom_components/overkiz` and restart Home Assistant. Re-apply after an
update of the upstream integration; `patches/` holds the Zone Control diff against the base commit. In HACS the
`local-patches` branch can be chosen as the version to download.

Dashboard cards for it: repository `overkiz-atlantic-zone-control-cards`.

## Licence

Apache License 2.0, see `LICENSE`. This is a modified copy of the `overkiz` integration of Home Assistant core
(https://github.com/home-assistant/core, Apache 2.0); the files under `custom_components/overkiz` were changed as
described above.
