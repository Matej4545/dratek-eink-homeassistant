from __future__ import annotations

import logging
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, PANEL_VERSION
from .render import render_text_image
from .queue import get_transfer_queue
from .transfer import DratekTransfer

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
# The Meteoradar template needs a live, always-current radar snapshot. A plain
# fetch buried in the render path would be invisible to the rest of Home
# Assistant, so it is a real camera entity instead - inspectable in Developer
# Tools like any other camera, and read through the same camera.async_get_image
# API a user's own camera entities already go through.
PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.SELECT,
    Platform.SENSOR,
]
GATEWAY_MONITOR_INTERVAL = timedelta(seconds=30)
GATEWAY_DISPLAY_DISCOVERY_INTERVAL_SECONDS = 5 * 60
PANEL_URL_PATH = "dratek-eink"
# The version belongs in the path, not in a ?v= query on the entry file alone.
# dratek-eink-panel.js imports its mixins with plain relative specifiers, and those
# requests carry no query, so a browser could keep serving mixins from an earlier
# release while the entry file was fresh - the panel then reported an old version
# in its header and ran old code against a new backend. A versioned prefix makes
# every URL below it new on each release, at any import depth.
PANEL_STATIC_PATH = f"/{DOMAIN}_panel/{PANEL_VERSION}"
OVERVIEW_CARD_MODULE_URL = f"{PANEL_STATIC_PATH}/dratek-eink-overview-card.js"

SEND_TEXT_SCHEMA = vol.Schema(
    {
        vol.Required("address"): cv.string,
        vol.Required("sdk_type"): vol.Coerce(int),
        vol.Required("text"): cv.string,
        vol.Optional("font_size"): vol.Coerce(int),
        vol.Optional("color", default="black"): vol.In(["black", "red"]),
    }
)

SET_AUTOMATION_SCHEMA = vol.Schema(
    {
        vol.Required("address"): cv.string,
        vol.Optional("enabled"): cv.boolean,
        vol.Optional("refresh_interval_seconds"): vol.Coerce(int),
        vol.Optional("refresh_trigger_mode"): vol.In(
            ["both", "change_only", "interval_only"]
        ),
        vol.Optional("always_send"): cv.boolean,
        vol.Optional("request_refresh", default=False): cv.boolean,
    }
)

DISPLAY_LAYER_SCHEMA = vol.Schema(
    {
        vol.Required("address"): cv.string,
        vol.Required("action"): vol.In(["save_current", "activate", "delete"]),
        vol.Required("layer"): cv.string,
        vol.Optional("request_refresh", default=False): cv.boolean,
    }
)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    from .automation import get_entity_auto_update_manager
    from .websocket import async_setup as async_setup_websocket

    hass.data.setdefault(DOMAIN, {})
    if not hass.data[DOMAIN].get("websocket_setup"):
        async_setup_websocket(hass)
        hass.data[DOMAIN]["websocket_setup"] = True
    await get_entity_auto_update_manager(hass).async_initialize()

    async def handle_send_text(call: ServiceCall) -> None:
        address = call.data["address"]
        sdk_type = call.data["sdk_type"]
        text = call.data["text"]
        font_size = call.data.get("font_size")
        color = call.data["color"]

        image = await hass.async_add_executor_job(render_text_image, sdk_type, text, font_size, color)
        # The service writes the whole panel, so it counts as a manual upload:
        # drop the display's scheduled entity refresh, otherwise the next tick
        # would repaint over the text that was just sent.
        await get_entity_auto_update_manager(hass).async_set_config(address, None)
        # show_image must not later skip a picture because it thinks it is still showing.
        try:
            from .image_service import forget_last_sent

            forget_last_sent(hass, address)
        except Exception:  # noqa: BLE001 - never fail a text send over this
            _LOGGER.debug("Could not clear show_image state for %s", address, exc_info=True)

        async def run_transfer(add_log):
            transfer = DratekTransfer(log=add_log, hass=hass)
            await transfer.send_image(address, sdk_type, image)
            return {"ok": True, "address": address, "log": []}

        result = await get_transfer_queue(hass).async_submit(
            resource="local",
            transport_type="local",
            transport_name="Home Assistant Bluetooth",
            address=address,
            operation="service_text",
            runner=run_transfer,
        )
        if not result.get("ok"):
            raise RuntimeError(result.get("error") or "DRATEK eInk transfer failed.")

    async def handle_set_automation(call: ServiceCall) -> None:
        address = call.data["address"]
        manager = get_entity_auto_update_manager(hass)
        await manager.async_initialize()
        normalized = str(address).strip().upper()
        if normalized not in manager._configs:
            raise ValueError(f"No automatic display configuration found for {normalized}.")

        if "enabled" in call.data:
            await manager.async_set_enabled(normalized, call.data["enabled"])
        if "refresh_interval_seconds" in call.data:
            await manager.async_set_refresh_interval(
                normalized, call.data["refresh_interval_seconds"]
            )
        if "refresh_trigger_mode" in call.data:
            await manager.async_set_refresh_trigger_mode(
                normalized, call.data["refresh_trigger_mode"]
            )
        if "always_send" in call.data:
            await manager.async_set_always_send(normalized, call.data["always_send"])
        if call.data.get("request_refresh"):
            await manager.async_request_refresh(normalized)

    async def handle_set_display_layer(call: ServiceCall) -> None:
        manager = get_entity_auto_update_manager(hass)
        address = call.data["address"]
        action = call.data["action"]
        layer = call.data["layer"]
        normalized = str(address).strip().upper()

        if action == "save_current":
            ok = await manager.async_save_layer(normalized, layer)
        elif action == "activate":
            ok = await manager.async_activate_layer(normalized, layer)
            if ok and call.data.get("request_refresh"):
                await manager.async_request_refresh(normalized)
        else:
            ok = await manager.async_delete_layer(normalized, layer)
        if not ok:
            raise ValueError(
                f"Layer operation '{action}' failed for {normalized}: {layer}."
            )

    hass.services.async_register(DOMAIN, "send_text", handle_send_text, schema=SEND_TEXT_SCHEMA)

    # Imported here and guarded: a problem in the new service must cost only the
    # service, never the whole integration (transfers, gateways, the panel).
    try:
        from .image_service import (
            SERVICE_SHOW_IMAGE,
            SHOW_IMAGE_SCHEMA,
            async_handle_show_image,
        )

        async def handle_show_image(call: ServiceCall):
            return await async_handle_show_image(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_SHOW_IMAGE,
            handle_show_image,
            schema=SHOW_IMAGE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    except Exception:  # noqa: BLE001 - log and keep the rest of the integration running
        _LOGGER.exception("dratek_eink.show_image could not be registered")

    try:
        _register_screen_services(hass)
    except Exception:  # noqa: BLE001 - same isolation as show_image above
        _LOGGER.exception("dratek_eink screen actions could not be registered")
    hass.services.async_register(
        DOMAIN,
        "set_display_automation",
        handle_set_automation,
        schema=SET_AUTOMATION_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "set_display_layer",
        handle_set_display_layer,
        schema=DISPLAY_LAYER_SCHEMA,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault("entries", {})
    hass.data[DOMAIN]["entries"][entry.entry_id] = entry.data
    await _async_register_panel(hass)
    from .service_groups import ensure_internal_service_subentries

    ensure_internal_service_subentries(hass, entry)
    _register_internal_service_devices(hass, entry)
    _migrate_internal_service_entities(hass, entry)

    from .gateway import async_load_gateways, async_register_gateway_device
    gateways = await async_load_gateways(hass)
    for gateway in gateways:
        async_register_gateway_device(hass, entry.entry_id, gateway)

    # Migrate displays already known by an older integration version into HA's
    # device registry immediately, without waiting for a new BLE advertisement.
    from .device_registry import (
        async_register_gateway_displays,
        register_display_device,
        restore_registered_display_states,
    )
    from .ws_shared import _load_project_data

    # Entity platforms used to be forwarded before this state existed. After a
    # restart they therefore saw zero displays and the already persisted device
    # page stayed empty until a later scan happened to add entities dynamically.
    # Restore registry-known displays first, then overlay fresher config/project
    # metadata, and only then let sensor/camera/binary_sensor enumerate them.
    restore_registered_display_states(hass, entry.entry_id)
    discovered_display = entry.data.get("discovered_display")
    if isinstance(discovered_display, dict):
        register_display_device(
            hass, entry.entry_id, discovered_display, gateways
        )
    project_data = await _load_project_data(hass)
    device_names = project_data.get("device_names", {})
    for address, draft in project_data.get("device_drafts", {}).items():
        if not isinstance(draft, dict):
            continue
        register_display_device(
            hass,
            entry.entry_id,
            {
                **draft,
                "address": address,
                "display_name": str(device_names.get(address, "")),
            },
            gateways,
        )

    # Screens rendered by HA itself. Set up before the platforms (the select and
    # button entities read it) and isolated: a failure here costs the screens,
    # not transfers, gateways or the panel.
    try:
        from homeassistant.helpers.start import async_at_started

        from .screen_runtime import MANAGER_KEY, ScreenManager

        screen_manager = ScreenManager(hass)
        await screen_manager.async_setup()
        hass.data[DOMAIN][MANAGER_KEY] = screen_manager
        entry.async_on_unload(async_at_started(hass, screen_manager.async_start))

        def _stop_screens() -> None:
            screen_manager.async_stop()
            hass.data.get(DOMAIN, {}).pop(MANAGER_KEY, None)

        entry.async_on_unload(_stop_screens)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("The dratek_eink screen runtime could not be started")

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    from .automation import get_entity_auto_update_manager
    auto_update = get_entity_auto_update_manager(hass)
    # async_unload_entry stops the manager. A config-entry reload does not run
    # async_setup again, so explicitly re-arm persisted automation timers here.
    await auto_update.async_initialize()

    if "gateway_monitor_unsubscribe" not in hass.data[DOMAIN]:
        from .gateway import async_refresh_all_gateways

        async def _async_refresh_known_gateways(_now: Any = None) -> None:
            try:
                gateways = await async_refresh_all_gateways(hass)
                for gateway in gateways:
                    async_register_gateway_device(hass, entry.entry_id, gateway)
                now = time.monotonic()
                last_scan = float(
                    hass.data[DOMAIN].get("gateway_display_registry_scan_at") or 0
                )
                if now - last_scan >= GATEWAY_DISPLAY_DISCOVERY_INTERVAL_SECONDS:
                    hass.data[DOMAIN]["gateway_display_registry_scan_at"] = now
                    await async_register_gateway_displays(
                        hass, entry.entry_id, gateways
                    )
            except Exception as exc:
                _LOGGER.debug("Automatic gateway refresh failed: %s", exc)

        unsubscribe = async_track_time_interval(
            hass,
            _async_refresh_known_gateways,
            GATEWAY_MONITOR_INTERVAL,
        )
        hass.data[DOMAIN]["gateway_monitor_unsubscribe"] = unsubscribe
        hass.async_create_task(_async_refresh_known_gateways())

        def _stop_gateway_monitor() -> None:
            cancel = hass.data.get(DOMAIN, {}).pop(
                "gateway_monitor_unsubscribe", None
            )
            if callable(cancel):
                cancel()

        entry.async_on_unload(_stop_gateway_monitor)

    async def _async_on_stop(_event: Any) -> None:
        await auto_update.async_stop()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_on_stop)
    )
    return True


SET_SCREEN_SCHEMA = vol.Schema(
    {
        vol.Required("address"): cv.string,
        vol.Required("screen"): cv.string,
        vol.Optional("options"): dict,
        vol.Optional("reset_options", default=False): cv.boolean,
        vol.Optional("min_refresh_seconds"): vol.All(vol.Coerce(int), vol.Range(min=30, max=86400)),
        vol.Optional("refresh_windows"): vol.All(cv.ensure_list, [dict]),
    }
)
REFRESH_SCREEN_SCHEMA = vol.Schema(
    {vol.Required("address"): cv.string, vol.Optional("force", default=True): cv.boolean}
)
FIND_STOP_SCHEMA = vol.Schema(
    {vol.Required("query"): cv.string, vol.Optional("limit", default=8): vol.All(vol.Coerce(int), vol.Range(1, 12))}
)


def _register_screen_services(hass: HomeAssistant) -> None:
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

    from .screen_runtime import get_screen_manager

    def manager():
        found = get_screen_manager(hass)
        if found is None:
            raise HomeAssistantError("The screen runtime is not running; see the log for why.")
        return found

    async def handle_set_screen(call: ServiceCall) -> None:
        try:
            await manager().async_set_screen(
                call.data["address"],
                call.data["screen"],
                options=call.data.get("options"),
                reset_options=call.data["reset_options"],
                min_refresh_seconds=call.data.get("min_refresh_seconds"),
                refresh_windows=call.data.get("refresh_windows"),
            )
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc

    async def handle_refresh_screen(call: ServiceCall) -> None:
        try:
            await manager().async_refresh(call.data["address"], force=call.data["force"])
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc

    async def handle_reload_screens(call: ServiceCall):
        screens = await manager().async_reload_screens()
        return {"screens": [info.summary() for info in screens.values()]}

    async def handle_find_transit_stop(call: ServiceCall):
        from .transit import TransitError, async_search_stops

        try:
            return {"stops": await async_search_stops(hass, call.data["query"], call.data["limit"])}
        except TransitError as exc:
            raise HomeAssistantError(str(exc)) from exc

    hass.services.async_register(DOMAIN, "set_screen", handle_set_screen, schema=SET_SCREEN_SCHEMA)
    hass.services.async_register(DOMAIN, "refresh_screen", handle_refresh_screen, schema=REFRESH_SCREEN_SCHEMA)
    hass.services.async_register(
        DOMAIN, "reload_screens", handle_reload_screens, schema=vol.Schema({}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "find_transit_stop", handle_find_transit_stop, schema=FIND_STOP_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


async def async_migrate_entry(
    hass: HomeAssistant, entry: ConfigEntry
) -> bool:
    """Add service subentries to installations created before version 2."""
    from .service_groups import ensure_internal_service_subentries

    ensure_internal_service_subentries(hass, entry)
    if entry.version < 2:
        hass.config_entries.async_update_entry(entry, version=2, minor_version=0)
    return True


def _register_internal_service_devices(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Create or migrate integration-only blocks into HA's Services section.

    Re-registering the stable identifiers updates installations that created
    these records as ordinary devices in an older release. Physical gateways
    and displays use different identifiers and deliberately keep entry_type
    unset, so they remain in the Devices section.
    """
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.device_registry import DeviceEntryType

    from .service_groups import (
        INTERNAL_SERVICE_GROUPS,
        internal_service_subentry_id,
    )

    registry = dr.async_get(hass)
    for group in INTERNAL_SERVICE_GROUPS:
        identifier = group.identifier(entry.entry_id)
        subentry_id = internal_service_subentry_id(entry, group.subentry_type)
        identifiers = {(DOMAIN, identifier)}
        device = registry.async_get_device_by_identifier(
            (DOMAIN, identifier), entry.entry_id
        )
        if (
            device is not None
            and device.config_subentry_id != subentry_id
        ):
            registry.async_update_device(
                device.id,
                new_config_subentry_id=subentry_id,
                name=group.title,
            )
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=subentry_id,
            identifiers=identifiers,
            name=group.title,
            manufacturer="DRATEK.CZ",
            model=group.model,
            sw_version=PANEL_VERSION,
            entry_type=DeviceEntryType.SERVICE,
        )


def _migrate_internal_service_entities(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Move existing internal entities under their matching service cards."""
    from homeassistant.helpers import entity_registry as er

    from .service_groups import internal_service_subentry_id

    registry = er.async_get(hass)
    targets = {
        "ui": internal_service_subentry_id(entry, "ui"),
        "scheduler": internal_service_subentry_id(entry, "scheduler"),
        "transfer": internal_service_subentry_id(entry, "transfer"),
        "meteoradar": internal_service_subentry_id(entry, "meteoradar"),
    }
    prefixes = {
        f"{entry.entry_id}_ui_": targets["ui"],
        f"{entry.entry_id}_scheduler_": targets["scheduler"],
        f"{entry.entry_id}_transfer_": targets["transfer"],
    }
    meteoradar_unique_id = f"{entry.entry_id}_meteoradar"
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        target = (
            targets["meteoradar"]
            if entity.unique_id == meteoradar_unique_id
            else next(
                (
                    subentry_id
                    for prefix, subentry_id in prefixes.items()
                    if str(entity.unique_id).startswith(prefix)
                ),
                None,
            )
        )
        if target is not None and entity.config_subentry_id != target:
            registry.async_update_entity(
                entity.entity_id,
                config_subentry_id=target,
            )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # Platforms first. Stopping the scheduler up front meant that whenever a
    # platform refused to unload - the entry then stays loaded and Home
    # Assistant carries on using it - automatic updates were already dead, with
    # nothing to restart them short of restarting Home Assistant.
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unloaded:
        return False

    from .automation import get_entity_auto_update_manager

    await get_entity_auto_update_manager(hass).async_stop()
    hass.data.get(DOMAIN, {}).get("entries", {}).pop(entry.entry_id, None)
    return True


async def _async_register_panel(hass: HomeAssistant) -> None:
    # The panel path contains the release version, so a single boolean cannot
    # describe its registration. During an integration reload that boolean can
    # survive while aiohttp has already dropped the old static resource; the
    # frontend then points at the new version and receives a 404. Track every
    # versioned path separately and always register the current one once.
    registered_panel_paths = hass.data[DOMAIN].setdefault(
        "registered_panel_static_paths", set()
    )
    if PANEL_STATIC_PATH not in registered_panel_paths:
        frontend_path = Path(__file__).parent / "frontend"
        static_configs = [
            StaticPathConfig(PANEL_STATIC_PATH, str(frontend_path), cache_headers=False)
        ]
        # Migrate the old all-in-one marker without registering the stable brand
        # route twice. A fresh Home Assistant process registers both resources.
        brand_registered = bool(
            hass.data[DOMAIN].get("brand_static_path_registered")
            or hass.data[DOMAIN].get("static_paths_registered")
        )
        brand_path = Path(__file__).parent / "brand"
        if brand_path.exists() and not brand_registered:
            static_configs.extend([
                StaticPathConfig(f"/{DOMAIN}_brand", str(brand_path), cache_headers=True),
                StaticPathConfig(f"/api/brands/{DOMAIN}", str(brand_path), cache_headers=True),
                StaticPathConfig(f"/api/brands/custom_integrations/{DOMAIN}", str(brand_path), cache_headers=True),
            ])
        await hass.http.async_register_static_paths(static_configs)
        registered_panel_paths.add(PANEL_STATIC_PATH)
        if brand_path.exists():
            hass.data[DOMAIN]["brand_static_path_registered"] = True
        hass.data[DOMAIN]["static_paths_registered"] = True

    # Remove any stale extra_js_url entries from previous versions or reloads so
    # the frontend never attempts to fetch an old versioned path that returns 404
    # and breaks Home Assistant until a host reboot.
    for key in ("frontend_extra_module_url", "frontend_extra_js_url"):
        extra_urls = hass.data.get(key)
        if isinstance(extra_urls, (set, list)):
            stale = [
                item for item in list(extra_urls)
                if "dratek-eink-overview-card.js" in str(getattr(item, "url", item))
                or f"{DOMAIN}_panel" in str(getattr(item, "url", item))
            ]
            for old_item in stale:
                if isinstance(extra_urls, set):
                    extra_urls.discard(old_item)
                elif isinstance(extra_urls, list):
                    try:
                        extra_urls.remove(old_item)
                    except ValueError:
                        pass

    frontend.add_extra_js_url(hass, OVERVIEW_CARD_MODULE_URL)


    registered_version = hass.data[DOMAIN].get("panel_registered_version")
    panel_exists = PANEL_URL_PATH in hass.data.get("frontend_panels", {})
    if panel_exists and registered_version == PANEL_VERSION:
        hass.data[DOMAIN]["panel_registered"] = True
        return
    if panel_exists:
        # The existing sidebar entry still contains the previous module URL.
        # Replacing it is the supported Home Assistant API for refreshing a
        # custom panel registration after an integration update.
        frontend.async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)

    await panel_custom.async_register_panel(
        hass,
        webcomponent_name="dratek-eink-panel",
        frontend_url_path=PANEL_URL_PATH,
        sidebar_title="DRATEK eInk",
        sidebar_icon="mdi:tag-multiple-outline",
        module_url=f"{PANEL_STATIC_PATH}/dratek-eink-panel.js",
        embed_iframe=False,
        # Every one of the panel's websocket commands is @require_admin: they
        # reach the host's serial ports, run esptool against them, push
        # firmware and edit the integration's own configuration. Leaving the
        # sidebar entry visible to non-admins would only offer a panel whose
        # every action comes back Unauthorized.
        require_admin=True,
    )
    hass.data[DOMAIN]["panel_registered"] = True
    hass.data[DOMAIN]["panel_registered_version"] = PANEL_VERSION
