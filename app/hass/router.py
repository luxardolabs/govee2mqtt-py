"""Route MQTT command topics to handlers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from typing import Any

from app.device.device import Device
from app.hass.button import (
    build_request_data_button_config,
    build_work_mode_preset_button_config,
)
from app.hass.discovery import (
    AVAILABILITY_TOPIC,
    device_availability_topic,
    mired_to_kelvin,
)
from app.hass.humidifier import (
    build_humidifier_discovery_config,
    build_humidifier_mode_payload,
    build_humidifier_state_payload,
    build_humidifier_target_payload,
    get_humidity_range,
)
from app.hass.light import (
    build_light_discovery_config,
    build_light_state_payload,
    build_segment_light_discovery_config,
    get_effect_list,
    get_segment_range,
)
from app.hass.mqtt_client import MqttClient
from app.hass.number import (
    build_number_discovery_config,
    build_number_state_payload,
)
from app.hass.select import (
    build_scene_select_config,
    build_work_mode_select_config,
    build_work_mode_select_state,
)
from app.hass.sensor import (
    build_property_sensor_config,
    build_property_sensor_state,
    build_status_sensor_config,
    build_status_sensor_state,
)
from app.hass.switch import (
    build_switch_discovery_config,
    build_switch_state_payload,
)
from app.hass.temperature import (
    build_temperature_number_config,
    build_temperature_state_payload,
    settable_unit,
    target_temperature_range,
)
from app.hass.topics import topic_safe_string
from app.hass.work_mode import ParsedWorkMode
from app.platform_api.models import (
    LIGHT_HANDLED_INSTANCES,
    TOGGLE_KINDS,
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceType,
)
from app.service.state_manager import MAX_MISSED_ACCOUNT_READS, StateManager

logger = logging.getLogger(__name__)

HASS_REGISTER_DELAY = 15  # seconds

# How many devices of an earlier run are remembered from what the broker holds.
MAX_RETAINED_DEVICES = 1000

# A capability instance becomes one MQTT topic level.
_TOPIC_SEGMENT_RE = re.compile(r"[A-Za-z0-9_-]+")

# Device types that get humidifier entities
_HUMIDIFIER_DEVICE_TYPES = {DeviceType.HUMIDIFIER, DeviceType.DEHUMIDIFIER}


class HassRouter:
    """Manages HA MQTT discovery, state publishing, and command routing."""

    def __init__(
        self,
        mqtt: MqttClient,
        state_manager: StateManager,
        hass_disco_prefix: str = "homeassistant",
    ) -> None:
        self.mqtt = mqtt
        self.state_manager = state_manager
        self.disco_prefix = hass_disco_prefix
        self._effect_lists: dict[str, list[str]] = {}
        # The account's devices as last registered with Home Assistant: id -> name
        self._registered_names: dict[str, str] = {}
        # Track registered entities per device: {device_id: {entity_type: [instances]}}
        self._registrations: dict[str, dict[str, list[str]]] = {}
        # Track work mode metadata per device for state publishing
        self._work_mode_info: dict[str, list[dict[str, Any]]] = {}
        # Track humidifier mode names per device
        self._humidifier_modes: dict[str, list[str]] = {}
        # Track humidifier humidity range per device
        self._humidity_ranges: dict[str, tuple[int | None, int | None]] = {}
        # Track temperature instances per device
        self._temperature_info: dict[str, list[dict[str, Any]]] = {}
        # The pending re-registration after HA comes online (one at a time)
        self._reregister_task: asyncio.Task[None] | None = None
        # Background state refreshes: one task per device, re-run once when a
        # request arrives while it runs (see _post_command_state_update)
        self._refresh_tasks: dict[str, asyncio.Task[None]] = {}
        self._refresh_again: set[str] = set()
        # topic ids an earlier run left online at the broker -> account re-reads without them
        self._retained_online: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def has_unregistered_devices(self) -> bool:
        """Whether the account lists a device that is new, or renamed, since registration."""
        return any(
            self._registered_names.get(d.id) != d.name()
            for d in self.state_manager.all_devices()
            if d.http_device_info
        )

    async def forget_removed_devices(self) -> None:
        """Forget devices no longer in use, so a returning one registers, and say that they
        cannot be reached: their entities stay in Home Assistant until the user deletes them."""
        for device_id in list(self._registered_names):
            if self.state_manager.get_device_by_id(device_id) is not None:
                continue
            del self._registered_names[device_id]
            topic_id = Device("", device_id).topic_safe_id()
            try:
                await self.mqtt.publish(
                    device_availability_topic(topic_id), "offline", retain=True
                )
            except Exception:
                logger.exception("Could not publish that %s is gone", device_id)
        await self._forget_devices_of_an_earlier_run()

    def note_retained_availability(self, topic_id: str, payload: str) -> None:
        """Take note of a device the broker still holds as online when the bridge starts."""
        if payload == "online" and len(self._retained_online) < MAX_RETAINED_DEVICES:
            self._retained_online.setdefault(topic_id, 0)

    async def _forget_devices_of_an_earlier_run(self) -> None:
        """Say that a device is gone if it left the account around a restart of the bridge."""
        listed = {d.topic_safe_id() for d in self.state_manager.all_devices()} | {
            Device("", device_id).topic_safe_id()
            for device_id in self.state_manager.api_client.listed_device_ids
        }
        for topic_id in list(self._retained_online):
            if topic_id in listed:
                del self._retained_online[topic_id]
                continue
            self._retained_online[topic_id] += 1
            if self._retained_online[topic_id] < MAX_MISSED_ACCOUNT_READS:
                continue
            del self._retained_online[topic_id]
            await self.mqtt.publish(
                device_availability_topic(topic_id), "offline", retain=True
            )

    async def register_with_hass(self) -> None:
        """Publish discovery configs, mark online, and publish initial state."""
        devices = self.state_manager.all_devices()
        # Only devices the account lists are registered; LAN-only devices are not.
        api_devices = [d for d in devices if d.http_device_info]
        light_devices = [d for d in api_devices if d.device_type() == DeviceType.LIGHT]
        self._registered_names = {d.id: d.name() for d in api_devices}

        logger.info(
            "Registering %d light entities with Home Assistant", len(light_devices)
        )

        # --- Light entities ---
        for device in light_devices:
            try:
                await self._register_light_device(device)
            except Exception:
                logger.exception("Could not register light entities for %s", device)

        # --- Additional entities for all API-known devices ---
        for device in api_devices:
            try:
                await self._register_device_entities(device)
            except Exception:
                logger.exception("Could not register entities for %s", device)

        # Let HA settle
        total_entities = len(light_devices) + len(api_devices)
        settle_ms = max(10 * total_entities, 100)
        logger.info(
            "Waiting %.1fs for HA to settle on entity configs",
            settle_ms / 1000.0,
        )
        await asyncio.sleep(settle_ms / 1000.0)

        # Retained so HA on restart sees current state, not the stale LWT.
        await self.mqtt.publish(AVAILABILITY_TOPIC, "online", retain=True)

        # Publish initial state for all entities
        for device in api_devices:
            # One not read yet keeps what was last said of it until the first poll: after a
            # restart, an offline device is not called online meanwhile.
            if not (
                device.reachability_is_known()
                or device.sku in self.state_manager.COMMAND_ONLY_SKUS
            ):
                continue
            try:
                await self._publish_availability(device)
            except Exception:
                logger.exception("Could not publish the availability of %s", device)

        for device in light_devices:
            try:
                await self._publish_light_state(device)
            except Exception:
                logger.exception("Could not publish the light state of %s", device)

        for device in api_devices:
            try:
                await self._publish_extra_entity_states(device)
            except Exception:
                logger.exception("Could not publish the entity states of %s", device)

        logger.info("Registration complete")

    async def _register_light_device(self, device: Device) -> None:
        """Publish one light's discovery configs (the light and its segments)."""
        effects = await get_effect_list(device, self.state_manager.api_client)
        self._effect_lists[device.id] = effects

        config = build_light_discovery_config(device, effects)
        topic_id = device.topic_safe_id()
        disco_topic = f"{self.disco_prefix}/light/gv2mqtt-{topic_id}/config"
        await self.mqtt.publish_json(disco_topic, config, retain=True)

        # --- Segment entities ---
        seg_range = get_segment_range(device)
        if seg_range is not None:
            for seg_num in seg_range:
                seg_config = build_segment_light_discovery_config(device, seg_num)
                seg_disco = (
                    f"{self.disco_prefix}/light/{seg_config['unique_id']}/config"
                )
                await self.mqtt.publish_json(seg_disco, seg_config, retain=True)
            logger.info(
                "Registered %d segment entities for %s",
                len(seg_range),
                device,
            )

        await asyncio.sleep(0.1)

    async def _register_device_entities(self, device: Device) -> None:
        """Publish one device's non-light entity configs and record them."""
        temperatures: list[dict[str, Any]] = []  # assigned when registration ends
        regs: dict[str, list[str]] = {
            "switch": [],
            "sensor": [],
            "button": [],
            "select": [],
            "number": [],
            "humidifier": [],
            "temperature": [],
            "segment": [],
        }

        # Status sensor (always)
        sensor_config = build_status_sensor_config(device)
        disco_topic = f"{self.disco_prefix}/sensor/{sensor_config['unique_id']}/config"
        await self.mqtt.publish_json(disco_topic, sensor_config, retain=True)
        regs["sensor"].append("status")

        # Request Platform Data button (always)
        button_config = build_request_data_button_config(device)
        disco_topic = f"{self.disco_prefix}/button/{button_config['unique_id']}/config"
        await self.mqtt.publish_json(disco_topic, button_config, retain=True)
        regs["button"].append("request-platform-data")

        # Switch entities for Toggle/OnOff capabilities (skip light-handled ones)
        if device.http_device_info:
            for cap in device.http_device_info.capabilities:
                if not _TOPIC_SEGMENT_RE.fullmatch(cap.instance):
                    # The instance names a topic level; one holding an MQTT
                    # wildcard or separator cannot be published or routed back.
                    logger.warning(
                        "Skipping capability %r of %s: not usable in an MQTT topic",
                        cap.instance,
                        device,
                    )
                    continue
                if (
                    cap.kind in TOGGLE_KINDS
                    and cap.instance not in LIGHT_HANDLED_INSTANCES
                ):
                    sw_config = build_switch_discovery_config(device, cap.instance)
                    disco_topic = (
                        f"{self.disco_prefix}/switch/{sw_config['unique_id']}/config"
                    )
                    await self.mqtt.publish_json(disco_topic, sw_config, retain=True)
                    regs["switch"].append(cap.instance)

                # Property sensors (temperature, humidity, etc)
                if cap.kind == DeviceCapabilityKind.PROPERTY:
                    temp_scale = self.state_manager.temperature_scale
                    prop_config = build_property_sensor_config(
                        device,
                        cap.instance,
                        temp_scale,
                    )
                    disco_topic = (
                        f"{self.disco_prefix}/sensor/{prop_config['unique_id']}/config"
                    )
                    await self.mqtt.publish_json(disco_topic, prop_config, retain=True)
                    regs["sensor"].append(cap.instance)

                # Work mode number entities
                if cap.kind == DeviceCapabilityKind.WORK_MODE:
                    await self._register_work_mode_entities(device, cap, regs)

                # Temperature setting entities
                if cap.kind == DeviceCapabilityKind.TEMPERATURE_SETTING:
                    await self._register_temperature_entities(
                        device, cap, regs, temperatures
                    )

            # Track segment registration
            seg_range = get_segment_range(device)
            if seg_range is not None:
                for seg_num in seg_range:
                    regs["segment"].append(str(seg_num))

        # Scene select for non-light devices with scenes
        if device.device_type() != DeviceType.LIGHT:
            scenes = await get_effect_list(device, self.state_manager.api_client)
            # Only create if there are actual scenes (not just the empty string)
            real_scenes = [s for s in scenes if s]
            if real_scenes:
                select_config = build_scene_select_config(device, scenes)
                disco_topic = (
                    f"{self.disco_prefix}/select/{select_config['unique_id']}/config"
                )
                await self.mqtt.publish_json(disco_topic, select_config, retain=True)
                regs["select"].append("scene")

        # Humidifier entity for humidifier/dehumidifier device types
        if device.device_type() in _HUMIDIFIER_DEVICE_TYPES:
            await self._register_humidifier_entity(device, regs)

        self._registrations[device.id] = regs
        self._temperature_info[device.id] = temperatures
        await asyncio.sleep(0.1)

    async def _register_work_mode_entities(
        self, device: Device, cap: DeviceCapability, regs: dict[str, list[str]]
    ) -> None:
        """Register number, preset button, and select entities for work modes."""
        parsed = ParsedWorkMode.from_capability(cap)
        parsed.adjust_for_device(device.sku)

        wm_infos: list[dict[str, Any]] = []
        for mode in parsed.modes.values():
            cr = mode.contiguous_value_range()

            if cr is not None:
                # Contiguous range → number slider
                label = mode.get_label()
                config = build_number_discovery_config(
                    device,
                    label,
                    mode.name,
                    mode.value,
                    cr,
                )
                disco_topic = f"{self.disco_prefix}/number/{config['unique_id']}/config"
                await self.mqtt.publish_json(disco_topic, config, retain=True)
                regs["number"].append(mode.name)
                wm_infos.append(
                    {
                        "mode_name": mode.name,
                        "work_mode_value": mode.value,
                    }
                )
            elif mode.should_show_as_preset():
                # Preset mode (no values, no range) → single activate button
                label = f"Activate Mode: {mode.get_label()}"
                btn_config = build_work_mode_preset_button_config(
                    device,
                    label,
                    mode.name,
                    mode.value,
                    mode.get_default_value(),
                )
                disco_topic = (
                    f"{self.disco_prefix}/button/{btn_config['unique_id']}/config"
                )
                await self.mqtt.publish_json(disco_topic, btn_config, retain=True)
                regs["button"].append(f"preset-{mode.name}")
            else:
                # Non-contiguous discrete values → one button per value
                for wm_val in mode.values:
                    label = f"Activate {mode.name} Preset {wm_val.name or wm_val.value}"
                    btn_config = build_work_mode_preset_button_config(
                        device,
                        label,
                        mode.name,
                        mode.value,
                        wm_val.value,
                    )
                    disco_topic = (
                        f"{self.disco_prefix}/button/{btn_config['unique_id']}/config"
                    )
                    await self.mqtt.publish_json(disco_topic, btn_config, retain=True)
                    regs["button"].append(f"preset-{mode.name}-{wm_val.value}")

        if wm_infos:
            self._work_mode_info[device.id] = wm_infos

        # Work mode select (always, if there are modes)
        mode_names = parsed.get_mode_names()
        if mode_names:
            select_config = build_work_mode_select_config(device, mode_names)
            disco_topic = (
                f"{self.disco_prefix}/select/{select_config['unique_id']}/config"
            )
            await self.mqtt.publish_json(disco_topic, select_config, retain=True)
            regs["select"].append("workMode")

    async def _register_temperature_entities(
        self,
        device: Device,
        cap: DeviceCapability,
        regs: dict[str, list[str]],
        temperatures: list[dict[str, Any]],
    ) -> None:
        """Register temperature number entities for TEMPERATURE_SETTING capabilities."""
        # The entity works in the user's temperature scale (or the device's own
        # unit when its range holds no whole degree of that scale).
        unit = settable_unit(cap, self.state_manager.temperature_scale)
        temp_range = target_temperature_range(cap, unit) if unit else None
        if unit is None or temp_range is None:
            return
        min_temp, max_temp = temp_range
        config = build_temperature_number_config(
            device,
            cap.instance,
            min_temp,
            max_temp,
            unit,
        )
        disco_topic = f"{self.disco_prefix}/number/{config['unique_id']}/config"
        await self.mqtt.publish_json(disco_topic, config, retain=True)
        regs["temperature"].append(cap.instance)

        temperatures.append(
            {
                "instance": cap.instance,
                "unit": unit,
            }
        )

    async def _register_humidifier_entity(
        self, device: Device, regs: dict[str, list[str]]
    ) -> None:
        """Register a humidifier entity for a humidifier/dehumidifier device."""
        # Get work modes for mode list
        modes: list[str] = []
        if device.http_device_info:
            wm_cap = device.http_device_info.capability_by_instance("workMode")
            if wm_cap:
                parsed = ParsedWorkMode.from_capability(wm_cap)
                modes = parsed.get_mode_names()

        # Get humidity range
        min_h, max_h = get_humidity_range(device)
        self._humidity_ranges[device.id] = (min_h, max_h)

        config = build_humidifier_discovery_config(device, modes, min_h, max_h)
        disco_topic = f"{self.disco_prefix}/humidifier/{config['unique_id']}/config"
        await self.mqtt.publish_json(disco_topic, config, retain=True)
        regs["humidifier"].append("humidifier")
        self._humidifier_modes[device.id] = modes

    async def _publish_extra_entity_states(self, device: Device) -> None:
        """Publish state for all non-light entities of a device."""
        topic_id = device.topic_safe_id()
        regs = self._registrations.get(device.id, {})

        # Status sensor
        if "status" in regs.get("sensor", []):
            status_config = build_status_sensor_config(device)
            state = build_status_sensor_state(device)
            await self.mqtt.publish(
                f"gv2mqtt/sensor/{status_config['unique_id']}/state", state
            )

        # Switch states
        for instance in regs.get("switch", []):
            switch_state = build_switch_state_payload(device, instance)
            if switch_state is not None:
                await self.mqtt.publish(
                    f"gv2mqtt/switch/{topic_id}/state/{instance}", switch_state
                )

        # Property sensor states
        for instance in regs.get("sensor", []):
            if instance == "status":
                continue  # already handled above
            state = build_property_sensor_state(device, instance)
            if state:
                temp_scale = self.state_manager.temperature_scale
                prop_config = build_property_sensor_config(
                    device,
                    instance,
                    temp_scale,
                )
                await self.mqtt.publish(
                    f"gv2mqtt/sensor/{prop_config['unique_id']}/state", state
                )

        # Scene select state
        if "scene" in regs.get("select", []):
            scene = device._active_scene.name if device._active_scene else ""
            await self.mqtt.publish(f"gv2mqtt/{topic_id}/notify-mode-scene", scene)

        # Work mode select state
        if "workMode" in regs.get("select", []):
            wm_state = build_work_mode_select_state(device)
            if wm_state:
                await self.mqtt.publish(
                    f"gv2mqtt/{topic_id}/notify-work-mode", wm_state
                )

        # Number entity states (work mode sliders)
        for wm_info in self._work_mode_info.get(device.id, []):
            safe_mode = topic_safe_string(wm_info["mode_name"])
            val = build_number_state_payload(
                device,
                wm_info["mode_name"],
                wm_info["work_mode_value"],
            )
            if val is not None:
                await self.mqtt.publish(
                    f"gv2mqtt/number/{topic_id}/state/{safe_mode}", val
                )

        # Temperature entity states
        for temp_info in self._temperature_info.get(device.id, []):
            val = build_temperature_state_payload(
                device, temp_info["instance"], temp_info["unit"]
            )
            if val is not None:
                await self.mqtt.publish(
                    f"gv2mqtt/{topic_id}/advise-set-temperature", val
                )

        # Humidifier entity states
        if regs.get("humidifier"):
            state = build_humidifier_state_payload(device)
            await self.mqtt.publish(f"gv2mqtt/humidifier/{topic_id}/state", state)

            min_h = (self._humidity_ranges.get(device.id, (None, None)))[0] or 0
            target = build_humidifier_target_payload(device, min_h)
            await self.mqtt.publish(
                f"gv2mqtt/humidifier/{topic_id}/notify-target", target
            )

            modes = self._humidifier_modes.get(device.id, [])
            mode = build_humidifier_mode_payload(device, modes)
            await self.mqtt.publish(f"gv2mqtt/humidifier/{topic_id}/notify-mode", mode)

    # ------------------------------------------------------------------
    # State notification
    # ------------------------------------------------------------------

    async def notify_device_state(self, device: Device) -> None:
        """Publish current state for a device."""
        await self._publish_availability(device)
        if device.device_type() == DeviceType.LIGHT:
            await self._publish_light_state(device)

        # Always publish extra entity states if registered
        if device.id in self._registrations:
            await self._publish_extra_entity_states(device)

    async def _publish_availability(self, device: Device) -> None:
        """Say whether the device can be reached, for Home Assistant to grey it out if not.

        Retained, as the bridge's own is: an entity stays unavailable until both are known.
        """
        if device.http_device_info is None:
            return  # only devices the account lists have entities
        if self.state_manager.get_device_by_id(device.id) is not device:
            return  # dropped while its state was being read
        await self.mqtt.publish(
            device_availability_topic(device.topic_safe_id()),
            "online" if device.is_online() else "offline",
            retain=True,
        )

    async def _publish_light_state(self, device: Device) -> None:
        """Publish a light's state; Home Assistant shows "unknown" until it has been read."""
        payload = build_light_state_payload(device)
        if payload is None and device.sku in self.state_manager.COMMAND_ONLY_SKUS:
            # It is never read, and Home Assistant would go on showing the last state it was
            # ever given: null is its word for "unknown".
            payload = {"state": None}
        if payload is not None:
            await self.mqtt.publish_json(
                f"gv2mqtt/light/{device.topic_safe_id()}/state", payload
            )

    async def notify_all_states(self) -> None:
        """Publish state for all devices."""
        for device in self.state_manager.all_devices():
            try:
                await self.notify_device_state(device)
            except Exception as exc:
                logger.exception("Failed to notify state for %s: %s", device, exc)

    # ------------------------------------------------------------------
    # Command handling
    # ------------------------------------------------------------------

    async def handle_light_command(self, topic_id: str, payload: str) -> None:
        """Handle a light command from HA."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        try:
            command = json.loads(payload)
        except json.JSONDecodeError:
            logger.exception("Invalid JSON command: %s", payload)
            return

        logger.info("Light command for %s: %s", device, command)
        if not isinstance(command, dict):
            logger.warning("Ignoring a light command that is not an object")
            return

        is_light = device.device_type() == DeviceType.LIGHT

        # A command without a state is an implicit ON.
        state = command.get("state")
        state_str = "ON" if state is None else str(state).strip().upper()
        if state_str not in {"ON", "OFF"}:
            logger.warning("Ignoring a light command with state %r", state_str)
            return
        brightness = command.get("brightness")
        effect = command.get("effect")
        color = command.get("color")
        color_temp = command.get("color_temp")

        try:
            if state_str == "OFF":
                if is_light:
                    await self.state_manager.device_power_on(device, False)
                else:
                    await self.state_manager.device_set_brightness(device, 0)
            else:
                # state == "ON" or implicit on
                power_on = True

                if brightness is not None:
                    await self.state_manager.device_set_brightness(
                        device, int(brightness)
                    )
                    power_on = False

                if effect is not None and effect != "":
                    await self.state_manager.device_set_scene(device, effect)
                    # Return early — don't set color/temp alongside scene
                    await self._post_command_state_update(device)
                    return

                if color is not None:
                    r = int(color.get("r", 0))
                    g = int(color.get("g", 0))
                    b = int(color.get("b", 0))
                    await self.state_manager.device_set_color_rgb(device, r, g, b)
                    power_on = False

                if color_temp is not None:
                    kelvin = mired_to_kelvin(int(color_temp))
                    await self.state_manager.device_set_color_temperature(
                        device, kelvin
                    )
                    power_on = False

                if power_on:
                    if is_light:
                        await self.state_manager.device_power_on(device, True)
                    elif brightness is None:
                        await self.state_manager.device_set_brightness(device, 100)

            await self._post_command_state_update(device)

        except Exception as exc:
            logger.exception("Error handling command for %s: %s", device, exc)
            # Part of it may have been carried out
            await self._post_command_state_update(device)

    async def handle_segment_command(
        self, topic_id: str, segment: int, payload: str
    ) -> None:
        """Handle a segment light command from HA (Platform API only)."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        try:
            command = json.loads(payload)
        except json.JSONDecodeError:
            logger.exception("Invalid JSON segment command: %s", payload)
            return

        logger.info("Segment %d command for %s: %s", segment, device, command)

        try:
            brightness = command.get("brightness")
            color = command.get("color")
            state = command.get("state")
            state_str = "ON" if state is None else str(state).strip().upper()

            # Don't send power off to segments (powers on rest of device)
            if state_str != "ON":
                return

            if brightness is not None:
                await self.state_manager.device_set_segment_brightness(
                    device, segment, int(brightness)
                )

            if color is not None:
                r = int(color.get("r", 0))
                g = int(color.get("g", 0))
                b = int(color.get("b", 0))
                await self.state_manager.device_set_segment_rgb(
                    device, segment, r, g, b
                )

        except Exception as exc:
            logger.exception(
                "Error handling segment %d command for %s: %s",
                segment,
                device,
                exc,
            )

    async def handle_switch_command(
        self, topic_id: str, instance: str, payload: str
    ) -> None:
        """Handle a switch ON/OFF command from HA."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        state = payload.strip().upper()
        if state not in {"ON", "OFF"}:
            logger.warning("Ignoring switch payload %r for %s", payload[:32], device)
            return
        on = state == "ON"
        logger.info("Switch command for %s instance=%s on=%s", device, instance, on)

        try:
            await self.state_manager.device_set_toggle(device, instance, on)
            await self._post_command_state_update(device)
        except Exception as exc:
            logger.exception(
                "Error handling switch command for %s/%s: %s",
                device,
                instance,
                exc,
            )

    async def handle_number_command(
        self, topic_id: str, mode_name: str, work_mode: int, payload: str
    ) -> None:
        """Handle a number slider command from HA."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        try:
            value = int(float(payload))
        except ValueError, TypeError, OverflowError:
            logger.warning("Invalid number payload: %s", payload)
            return

        # The work mode comes from the topic: send only one the device declares,
        # with the value kept inside that mode's range.
        cap = device.get_capability_by_instance("workMode")
        mode = (
            ParsedWorkMode.from_capability(cap).mode_for_value(work_mode)
            if cap
            else None
        )
        if mode is None:
            logger.warning("%s has no work mode %d", device, work_mode)
            return
        value_range = mode.contiguous_value_range()
        if value_range is not None:
            value = max(value_range[0], min(value_range[1], value))

        logger.info(
            "Number command for %s: mode=%s wm=%d value=%d",
            device,
            mode_name,
            work_mode,
            value,
        )

        try:
            await self.state_manager.device_set_work_mode(device, work_mode, value)
            await self._post_command_state_update(device)
        except Exception as exc:
            logger.exception(
                "Error handling number command for %s: %s",
                device,
                exc,
            )

    async def _show_actual_state(self, device: Device) -> None:
        """After a failed command: Home Assistant shows a humidifier's command as done until told."""
        try:
            await self._publish_extra_entity_states(device)
        except Exception as exc:
            logger.exception("Could not publish the state of %s: %s", device, exc)

    async def handle_humidifier_set_target(self, topic_id: str, payload: str) -> None:
        """Handle a humidifier target humidity command from HA."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        try:
            percent = int(float(payload))
        except ValueError, TypeError, OverflowError:
            logger.warning("Invalid humidity payload: %s", payload)
            return

        logger.info("Humidifier set target for %s: %d%%", device, percent)

        try:
            await self.state_manager.device_set_humidity(device, percent)
            await self.mqtt.publish(
                f"gv2mqtt/humidifier/{topic_id}/notify-target", str(percent)
            )
            await self._post_command_state_update(device)
        except Exception as exc:
            logger.exception(
                "Error setting humidity for %s: %s",
                device,
                exc,
            )
            await self._show_actual_state(device)

    async def handle_humidifier_set_mode(self, topic_id: str, payload: str) -> None:
        """Handle a humidifier mode command from HA."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        mode_name = payload.strip()
        logger.info("Humidifier set mode for %s: %s", device, mode_name)

        try:
            if not device.http_device_info:
                raise ValueError("No device info")

            wm_cap = device.http_device_info.capability_by_instance("workMode")
            if not wm_cap:
                raise ValueError("No workMode capability")

            parsed = ParsedWorkMode.from_capability(wm_cap)
            mode = parsed.mode_by_name(mode_name)
            if not mode:
                raise ValueError(f"Unknown mode: {mode_name}")

            default_val = mode.get_default_value()
            await self.state_manager.device_set_humidifier_mode(
                device,
                mode.value,
                default_val,
            )
            await self.mqtt.publish(
                f"gv2mqtt/humidifier/{topic_id}/notify-mode", mode_name
            )
            await self._post_command_state_update(device)
        except Exception as exc:
            logger.exception(
                "Error setting humidifier mode for %s: %s",
                device,
                exc,
            )
            await self._show_actual_state(device)

    async def handle_set_temperature(
        self, topic_id: str, instance: str, unit: str, payload: str
    ) -> None:
        """Handle a temperature set command from HA."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        try:
            value = int(float(payload))
        except ValueError, TypeError, OverflowError:
            logger.warning("Invalid temperature payload: %s", payload)
            return

        if unit not in ("C", "F"):
            unit = self.state_manager.temperature_scale
        cap = device.get_capability_by_instance(instance)
        temp_range = target_temperature_range(cap, unit) if cap else None
        if temp_range is None:
            logger.warning("%s has no settable temperature %r", device, instance)
            return
        value = max(temp_range[0], min(temp_range[1], value))

        logger.info(
            "Temperature command for %s: instance=%s value=%d%s",
            device,
            instance,
            value,
            unit,
        )

        try:
            await self.state_manager.device_set_target_temperature(
                device,
                instance,
                value,
                unit,
            )
            await self.mqtt.publish(
                f"gv2mqtt/{topic_id}/advise-set-temperature", str(value)
            )
            await self._post_command_state_update(device)
        except Exception as exc:
            logger.exception(
                "Error setting temperature for %s: %s",
                device,
                exc,
            )

    async def handle_request_platform_data(self, topic_id: str) -> None:
        """Handle the 'Request Platform API State' button press."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        logger.info("Request platform data for %s", device)
        device.lookup_requested = True
        await self._post_command_state_update(device)

    async def handle_set_scene(self, topic_id: str, scene: str) -> None:
        """Handle a scene select command from HA."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        logger.info("Scene select for %s: %s", device, scene)
        try:
            await self.state_manager.device_set_scene(device, scene)
            # Publish the selected scene back to the state topic
            await self.mqtt.publish(f"gv2mqtt/{topic_id}/notify-mode-scene", scene)
            await self._post_command_state_update(device)
        except Exception as exc:
            logger.exception("Error setting scene for %s: %s", device, exc)

    async def handle_set_work_mode(self, topic_id: str, mode_name: str) -> None:
        """Handle a work mode select command from HA."""
        device = self.state_manager.resolve_device(topic_id)
        if device is None:
            logger.warning("Unknown device for topic ID: %s", topic_id)
            return

        logger.info("Work mode select for %s: %s", device, mode_name)

        try:
            if not device.http_device_info:
                raise ValueError("No device info")

            wm_cap = device.http_device_info.capability_by_instance("workMode")
            if not wm_cap:
                raise ValueError("No workMode capability")

            parsed = ParsedWorkMode.from_capability(wm_cap)
            mode = parsed.mode_by_name(mode_name)
            if not mode:
                raise ValueError(f"Unknown work mode: {mode_name}")

            default_val = mode.get_default_value()
            await self.state_manager.device_set_work_mode(
                device,
                mode.value,
                default_val,
            )
            await self.mqtt.publish(f"gv2mqtt/{topic_id}/notify-work-mode", mode_name)
            await self._post_command_state_update(device)
        except Exception as exc:
            logger.exception(
                "Error setting work mode for %s: %s",
                device,
                exc,
            )

    async def refresh_state(self, device: Device) -> None:
        """Refresh *device*'s state and publish it, in the background (see below)."""
        await self._post_command_state_update(device)

    async def _post_command_state_update(self, device: Device) -> None:
        """Refresh *device*'s state and publish it, in the background.

        Commands are dispatched one at a time, and a Platform API read may wait
        for the device's queued read, so the refresh never holds dispatch. A
        request arriving while the device's refresh runs makes it run once more,
        so the published state is always read after the latest command.
        """
        task = self._refresh_tasks.get(device.id)
        if task is not None and not task.done():
            self._refresh_again.add(device.id)
            return
        self._refresh_tasks[device.id] = asyncio.create_task(self._refresh(device))

    async def _refresh(self, device: Device) -> None:
        while True:
            self._refresh_again.discard(device.id)
            try:
                await self.state_manager.poll_device(device)
                await self.notify_device_state(device)
            except Exception:
                logger.exception("Error refreshing state for %s", device)
            if device.id not in self._refresh_again:
                return

    # ------------------------------------------------------------------
    # HA status handler
    # ------------------------------------------------------------------

    async def handle_hass_status(self, status: str) -> None:
        """Handle HA birth/will messages — re-register on 'online'."""
        logger.info("Home Assistant status: %s", status)
        if status.strip().lower() == "online":
            logger.info(
                "HA came online, waiting %ds before re-registering",
                HASS_REGISTER_DELAY,
            )
            # Re-register in the background so command dispatch is not held for
            # the delay. A later "online" replaces a pending one, so a burst of
            # them registers once.
            if self._reregister_task is not None and not self._reregister_task.done():
                self._reregister_task.cancel()
            self._reregister_task = asyncio.create_task(self._reregister_after_delay())

    async def close(self) -> None:
        """Cancel a pending re-registration and state refreshes (shutdown)."""
        tasks = [*self._refresh_tasks.values(), self._reregister_task]
        self._refresh_tasks.clear()
        self._reregister_task = None
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
                # swallowed-exceptions: the cancellation requested on the line above, not a failure
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _reregister_after_delay(self) -> None:
        await asyncio.sleep(HASS_REGISTER_DELAY)
        try:
            await self.register_with_hass()
        except Exception:
            logger.exception("Re-registration with Home Assistant failed")

    # ------------------------------------------------------------------
    # Message dispatch
    # ------------------------------------------------------------------

    async def dispatch_message(self, topic: str, payload: str) -> None:
        """Route an incoming MQTT message to the right handler."""
        # gv2mqtt/light/{id}/command/{segment} — segment command (5 parts)
        if topic.startswith("gv2mqtt/light/") and "/command/" in topic:
            parts = topic.split("/")
            if len(parts) == 5:
                topic_id = parts[2]
                try:
                    segment = int(parts[4])
                    await self.handle_segment_command(topic_id, segment, payload)
                except ValueError:
                    logger.warning("Invalid segment number: %s", parts[4])
                return

        # gv2mqtt/light/{id}/command — main light command (4 parts)
        if topic.startswith("gv2mqtt/light/") and topic.endswith("/command"):
            parts = topic.split("/")
            if len(parts) == 4:
                topic_id = parts[2]
                await self.handle_light_command(topic_id, payload)
                return

        # gv2mqtt/switch/{id}/command/{instance}
        if topic.startswith("gv2mqtt/switch/") and "/command/" in topic:
            parts = topic.split("/")
            if len(parts) == 5:
                topic_id = parts[2]
                instance = parts[4]
                await self.handle_switch_command(topic_id, instance, payload)
                return

        # gv2mqtt/number/{id}/command/{mode}/{work_mode}
        if topic.startswith("gv2mqtt/number/") and "/command/" in topic:
            parts = topic.split("/")
            if len(parts) == 6:
                topic_id = parts[2]
                mode_name = parts[4]
                try:
                    work_mode = int(parts[5])
                    await self.handle_number_command(
                        topic_id,
                        mode_name,
                        work_mode,
                        payload,
                    )
                except ValueError:
                    logger.warning("Invalid work_mode: %s", parts[5])
                return

        # gv2mqtt/humidifier/{id}/set-target
        if topic.startswith("gv2mqtt/humidifier/") and topic.endswith("/set-target"):
            parts = topic.split("/")
            if len(parts) == 4:
                topic_id = parts[2]
                await self.handle_humidifier_set_target(topic_id, payload)
                return

        # gv2mqtt/humidifier/{id}/set-mode
        if topic.startswith("gv2mqtt/humidifier/") and topic.endswith("/set-mode"):
            parts = topic.split("/")
            if len(parts) == 4:
                topic_id = parts[2]
                await self.handle_humidifier_set_mode(topic_id, payload)
                return

        # gv2mqtt/{id}/set-temperature/{instance}/{unit}
        if "/set-temperature/" in topic:
            parts = topic.split("/")
            if len(parts) == 5 and parts[0] == "gv2mqtt":
                topic_id = parts[1]
                instance = parts[3]
                unit = parts[4]
                await self.handle_set_temperature(
                    topic_id,
                    instance,
                    unit,
                    payload,
                )
                return

        # gv2mqtt/{id}/request-platform-data
        if topic.startswith("gv2mqtt/") and topic.endswith("/request-platform-data"):
            parts = topic.split("/")
            if len(parts) == 3:
                topic_id = parts[1]
                await self.handle_request_platform_data(topic_id)
                return

        # gv2mqtt/{id}/set-mode-scene
        if topic.startswith("gv2mqtt/") and topic.endswith("/set-mode-scene"):
            parts = topic.split("/")
            if len(parts) == 3:
                topic_id = parts[1]
                await self.handle_set_scene(topic_id, payload)
                return

        # gv2mqtt/{id}/set-work-mode
        if topic.startswith("gv2mqtt/") and topic.endswith("/set-work-mode"):
            parts = topic.split("/")
            if len(parts) == 3:
                topic_id = parts[1]
                await self.handle_set_work_mode(topic_id, payload)
                return

        # {disco_prefix}/status
        if topic == f"{self.disco_prefix}/status":
            await self.handle_hass_status(payload)
            return

        logger.debug("Unhandled MQTT topic: %s", topic)
