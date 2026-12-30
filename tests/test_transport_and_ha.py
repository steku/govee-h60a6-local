"""Integration tests for UDP LAN hub, BLE fallback, coordinator, and HA entities."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import importlib.util
import json
from pathlib import Path
import socket
import sys
import types
from typing import Any
import unittest

ROOT = Path(__file__).resolve().parent.parent
COMP_DIR = ROOT / "custom_components" / "govee_h60a6_local"


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MockGoveeDeviceProtocol(asyncio.DatagramProtocol):
    """Emulates a real Govee H60A6 responding to UDP LAN commands on localhost."""

    def __init__(self, reply_port: int) -> None:
        self.reply_port = reply_port
        self.transport: asyncio.DatagramTransport | None = None
        self.on_off = 0
        self.brightness = 80
        self.color = {"r": 255, "g": 255, "b": 255}
        self.kelvin = 4000
        self.received_commands: list[dict[str, Any]] = []
        self.drop_packets = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.drop_packets or self.transport is None:
            return
        msg = json.loads(data.decode("utf-8"))["msg"]
        self.received_commands.append(msg)
        cmd = msg["cmd"]
        payload = msg.get("data", {})

        if cmd == "turn":
            self.on_off = int(payload["value"])
        elif cmd == "brightness":
            self.brightness = int(payload["value"])
        elif cmd == "colorwc":
            self.color = dict(payload["color"])
            self.kelvin = int(payload.get("colorTemInKelvin", 0))
        elif cmd == "devStatus":
            reply = json.dumps(
                {
                    "msg": {
                        "cmd": "devStatus",
                        "data": {
                            "onOff": self.on_off,
                            "brightness": self.brightness,
                            "color": self.color,
                            "colorTemInKelvin": self.kelvin,
                        },
                    }
                }
            ).encode("utf-8")
            self.transport.sendto(reply, (addr[0], self.reply_port))
        elif cmd == "scan":
            reply = json.dumps(
                {
                    "msg": {
                        "cmd": "scan",
                        "data": {
                            "ip": "127.0.0.1",
                            "device": "AA:BB:CC:DD:EE:FF:00:11",
                            "sku": "H60A6",
                            "bleVersionHard": "3.01.01",
                            "bleVersionSoft": "1.03.01",
                            "wifiVersionHard": "1.00.10",
                            "wifiVersionSoft": "1.00.45",
                        },
                    }
                }
            ).encode("utf-8")
            self.transport.sendto(reply, (addr[0], self.reply_port))


class FakeBleClient:
    """In-memory fake BleakClient recording 20-byte writes."""

    def __init__(self) -> None:
        self.is_connected = False
        self.written: list[tuple[str, bytes]] = []

    async def connect(self) -> None:
        self.is_connected = True

    async def disconnect(self) -> None:
        self.is_connected = False

    async def start_notify(self, _uuid: str, _cb: Any) -> None:
        return None

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = False) -> None:
        self.written.append((uuid, bytes(data)))


def _install_ha_stubs() -> None:
    """Install lightweight Home Assistant stubs so HA entity modules can be tested directly."""
    if "homeassistant" in sys.modules:
        return

    def _make_mod(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
        return mod

    ha = _make_mod("homeassistant")
    _make_mod("homeassistant.config_entries")
    _make_mod("homeassistant.const")
    _make_mod("homeassistant.core")
    _make_mod("homeassistant.exceptions")
    _make_mod("homeassistant.helpers")
    _make_mod("homeassistant.helpers.config_validation")
    _make_mod("homeassistant.helpers.device_registry")
    _make_mod("homeassistant.helpers.entity_platform")
    _make_mod("homeassistant.helpers.restore_state")
    _make_mod("homeassistant.helpers.update_coordinator")
    _make_mod("homeassistant.components")
    _make_mod("homeassistant.components.light")
    _make_mod("homeassistant.components.sensor")
    _make_mod("homeassistant.components.button")
    _make_mod("homeassistant.data_entry_flow")

    # Minimal voluptuous stub if not installed
    if "voluptuous" not in sys.modules:
        vol = _make_mod("voluptuous")
        vol.Schema = lambda x: x
        vol.Optional = lambda k, default=None: k
        vol.Required = lambda k, default=None: k
        vol.All = lambda *a: a
        vol.Coerce = lambda t: t
        vol.Range = lambda **kw: kw
        vol.Length = lambda **kw: kw
        vol.In = lambda x: x
        vol.ExactSequence = lambda x: x

    # homeassistant.const
    const_mod = sys.modules["homeassistant.const"]
    const_mod.CONF_NAME = "name"

    class Platform:
        LIGHT = "light"
        SENSOR = "sensor"
        BUTTON = "button"

    class EntityCategory:
        DIAGNOSTIC = "diagnostic"

    const_mod.Platform = Platform
    const_mod.EntityCategory = EntityCategory

    # homeassistant.config_entries
    ce_mod = sys.modules["homeassistant.config_entries"]

    @dataclass
    class ConfigEntry:
        entry_id: str
        data: dict[str, Any]
        options: dict[str, Any] = field(default_factory=dict)
        unique_id: str | None = None

    class ConfigFlow:
        def __init_subclass__(cls, domain: str | None = None, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)

    ce_mod.ConfigEntry = ConfigEntry
    ce_mod.ConfigFlow = ConfigFlow
    ce_mod.OptionsFlow = type("OptionsFlow", (), {})

    # homeassistant.core
    core_mod = sys.modules["homeassistant.core"]

    class HomeAssistant:
        def __init__(self) -> None:
            self.data: dict[str, Any] = {}

        def async_create_task(self, coro: Any) -> asyncio.Task[Any]:
            return asyncio.create_task(coro)

    core_mod.HomeAssistant = HomeAssistant
    core_mod.ServiceCall = type("ServiceCall", (), {})
    core_mod.callback = lambda fn: fn

    # homeassistant.exceptions
    exc_mod = sys.modules["homeassistant.exceptions"]
    exc_mod.HomeAssistantError = type("HomeAssistantError", (Exception,), {})

    # homeassistant.helpers
    cv_mod = sys.modules["homeassistant.helpers.config_validation"]
    cv_mod.string = str
    cv_mod.boolean = bool
    cv_mod.ensure_list = lambda x: x if isinstance(x, list) else [x]

    dr_mod = sys.modules["homeassistant.helpers.device_registry"]
    dr_mod.DeviceInfo = dict

    ep_mod = sys.modules["homeassistant.helpers.entity_platform"]
    ep_mod.AddEntitiesCallback = Any

    uc_mod = sys.modules["homeassistant.helpers.update_coordinator"]
    uc_mod.UpdateFailed = type("UpdateFailed", (Exception,), {})

    class DataUpdateCoordinator:
        def __class_getitem__(cls, _item: Any) -> Any:
            return cls

        def __init__(self, hass: Any, logger: Any, *, name: str, update_interval: Any) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data: Any = None

        async def async_request_refresh(self) -> None:
            self.data = await self._async_update_data()

        def async_set_updated_data(self, data: Any) -> None:
            self.data = data

    class CoordinatorEntity:
        def __class_getitem__(cls, _item: Any) -> Any:
            return cls

        def __init__(self, coordinator: Any) -> None:
            self.coordinator = coordinator

    uc_mod.DataUpdateCoordinator = DataUpdateCoordinator
    uc_mod.CoordinatorEntity = CoordinatorEntity

    rs_mod = sys.modules["homeassistant.helpers.restore_state"]

    class RestoreEntity:
        async def async_added_to_hass(self) -> None:
            return None

        async def async_get_last_state(self) -> Any:
            return None

    rs_mod.RestoreEntity = RestoreEntity

    # light, sensor, button
    light_mod = sys.modules["homeassistant.components.light"]
    light_mod.ATTR_BRIGHTNESS = "brightness"
    light_mod.ATTR_COLOR_TEMP_KELVIN = "color_temp_kelvin"
    light_mod.ATTR_EFFECT = "effect"
    light_mod.ATTR_RGB_COLOR = "rgb_color"
    light_mod.ATTR_TRANSITION = "transition"

    class ColorMode:
        RGB = "rgb"
        COLOR_TEMP = "color_temp"

    class LightEntityFeature:
        EFFECT = 4
        TRANSITION = 32

    light_mod.ColorMode = ColorMode
    light_mod.LightEntityFeature = LightEntityFeature
    light_mod.LightEntity = type("LightEntity", (), {})

    sys.modules["homeassistant.components.sensor"].SensorEntity = type("SensorEntity", (), {})
    sys.modules["homeassistant.components.button"].ButtonEntity = type("ButtonEntity", (), {})
    sys.modules["homeassistant.data_entry_flow"].FlowResult = dict
    ha.config_entries = ce_mod


class TestTransportAndEntities(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        _install_ha_stubs()
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))

        self.listen_port = _free_udp_port()
        self.cmd_port = _free_udp_port()
        self.disc_port = _free_udp_port()

        loop = asyncio.get_running_loop()
        self.mock_device = MockGoveeDeviceProtocol(reply_port=self.listen_port)
        self.dev_transport, _ = await loop.create_datagram_endpoint(
            lambda: self.mock_device,
            local_addr=("127.0.0.1", self.cmd_port),
        )
        self.disc_transport, _ = await loop.create_datagram_endpoint(
            lambda: self.mock_device,
            local_addr=("127.0.0.1", self.disc_port),
        )

        from custom_components.govee_h60a6_local.transport import GoveeLanHub

        self.hub = GoveeLanHub(
            listen_port=self.listen_port,
            command_port=self.cmd_port,
            discovery_port=self.disc_port,
            bind_host="127.0.0.1",
        )
        await self.hub.async_start()

    async def asyncTearDown(self) -> None:
        await self.hub.async_stop(force=True)
        self.dev_transport.close()
        self.disc_transport.close()

    async def test_wifi_preferred_full_lifecycle_and_ble_fallback(self) -> None:
        from custom_components.govee_h60a6_local.const import TRANSPORT_WIFI_PREFERRED
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
        )

        fake_ble = FakeBleClient()
        ble_transport = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: fake_ble,
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            ble_transport=ble_transport,
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
            lan_timeout=0.3,
        )

        # 1. Discovery over localhost unicast
        found = await self.hub.async_discover(timeout=0.2, unicast_host="127.0.0.1")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].sku, "H60A6")

        # 2. Commands go over Wi-Fi LAN while healthy
        self.assertEqual(await client.async_turn(True), "wifi")
        self.assertEqual(await client.async_set_rgb(10, 200, 255), "wifi")
        self.assertEqual(await client.async_set_brightness(65), "wifi")
        await asyncio.sleep(0.05)

        status = await client.async_get_status()
        assert status is not None
        self.assertTrue(status.is_on)
        self.assertEqual(status.brightness, 65)
        self.assertEqual(status.rgb, (10, 200, 255))
        self.assertEqual(status.color_temp_kelvin, 0)

        # 3. Color temperature update via colorwc (Wi-Fi)
        self.assertEqual(await client.async_set_color_temp(2700), "wifi")
        await asyncio.sleep(0.05)
        status = await client.async_get_status()
        assert status is not None
        self.assertEqual(status.color_temp_kelvin, 2700)

        # 3b. Segment/ring & scene packets prefer BLE automatically when BLE is configured
        # because H60A6 ignores ptReal over Wi-Fi UDP 4003.
        self.assertEqual(
            await client.async_set_segment_color(255, 0, 128, 0x0FFF), "ble"
        )
        self.assertGreaterEqual(len(fake_ble.written), 1)
        ble_writes_before_outage = len(fake_ble.written)

        # 4. Simulate Wi-Fi outage -> 2 failed devStatus polls trigger BLE fallback
        self.mock_device.drop_packets = True
        self.assertIsNone(await client.async_get_status())
        self.assertIsNone(await client.async_get_status())
        self.assertEqual(client.active_transport, "ble")

        used = await client.async_set_rgb(255, 50, 0)
        self.assertEqual(used, "ble")
        self.assertEqual(len(fake_ble.written), ble_writes_before_outage + 1)
        self.assertEqual(
            fake_ble.written[-1][1][:7], bytes([0x33, 0x05, 0x15, 0x01, 255, 50, 0])
        )
        self.assertEqual(fake_ble.written[-1][1][12:14], bytes([0xFF, 0x1F]))

        # 5. Wi-Fi recovers -> devStatus succeeds and switches back to Wi-Fi!
        self.mock_device.drop_packets = False
        status = await client.async_get_status()
        assert status is not None
        self.assertEqual(client.active_transport, "wifi")
        self.assertEqual(await client.async_turn(False), "wifi")

        await client.async_close()

    async def test_coordinator_and_entities_end_to_end(self) -> None:
        from homeassistant.components.light import (
            ATTR_BRIGHTNESS,
            ATTR_COLOR_TEMP_KELVIN,
            ATTR_EFFECT,
            ATTR_RGB_COLOR,
            ColorMode,
        )
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.button import (
            GoveeH60A6RefreshButton,
            GoveeH60A6StopEffectButton,
        )
        from custom_components.govee_h60a6_local.const import (
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
            GoveeH60A6SegmentLight,
        )
        from custom_components.govee_h60a6_local.sensor import GoveeH60A6TransportSensor
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_h60a6",
            data={CONF_HOST: "127.0.0.1", CONF_TRANSPORT_MODE: TRANSPORT_WIFI_ONLY},
            unique_id="h60a6_unique",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=0,
            lan_timeout=0.5,
        )
        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        await coord.async_request_refresh()

        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)
        seg3_light = GoveeH60A6SegmentLight(coord, 3)
        transport_sensor = GoveeH60A6TransportSensor(coord)
        refresh_btn = GoveeH60A6RefreshButton(coord)
        stop_btn = GoveeH60A6StopEffectButton(coord)

        self.assertEqual(transport_sensor.native_value, "wifi")
        self.assertFalse(main_light.is_on)

        # Turn on main light with RGB + brightness
        await main_light.async_turn_on(
            **{ATTR_RGB_COLOR: (255, 0, 128), ATTR_BRIGHTNESS: 204}
        )
        self.assertTrue(main_light.is_on)
        self.assertEqual(main_light.color_mode, ColorMode.RGB)
        self.assertEqual(main_light.rgb_color, (255, 0, 128))
        self.assertEqual(coord.state.brightness, 80)

        # Switch to Kelvin color temp
        await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 3200})
        self.assertEqual(main_light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(main_light.color_temp_kelvin, 3200)
        self.assertIsNone(main_light.rgb_color)

        # Control ambient ring & individual segment 3 via ptReal
        await ring_light.async_turn_on(**{ATTR_RGB_COLOR: (0, 255, 200), ATTR_BRIGHTNESS: 255})
        self.assertTrue(ring_light.is_on)
        self.assertEqual(ring_light.rgb_color, (0, 255, 200))

        await seg3_light.async_turn_on(**{ATTR_RGB_COLOR: (255, 180, 0), ATTR_BRIGHTNESS: 128})
        self.assertEqual(seg3_light.rgb_color, (255, 180, 0))

        # Control main center panel (segment 13, mask 0x1000 -> LE 00 10; 191/255 = 75% scales RGB)
        import base64

        await center_light.async_turn_on(**{ATTR_RGB_COLOR: (64, 128, 255), ATTR_BRIGHTNESS: 191})
        self.assertTrue(center_light.is_on)
        self.assertEqual(center_light.rgb_color, (64, 128, 255))
        self.assertEqual(coord.state.segments[12].rgb, (64, 128, 255))
        self.assertEqual(coord.state.segments[12].brightness, 75)
        await asyncio.sleep(0.05)
        ptreal_cmds = [m for m in self.mock_device.received_commands if m["cmd"] == "ptReal"]
        self.assertGreaterEqual(len(ptreal_cmds), 3)
        decoded_ptreal = [
            base64.b64decode(m["data"]["command"][0]) for m in ptreal_cmds
        ]
        self.assertTrue(
            any(
                pkt[0:7] == bytes([0x33, 0x05, 0x15, 0x01, 48, 96, 191])
                and pkt[12:14] == bytes([0x00, 0x10])
                for pkt in decoded_ptreal
            )
        )
        await center_light.async_turn_off()
        self.assertFalse(center_light.is_on)
        self.assertFalse(coord.state.segments[12].is_on)

        # Verify all 75 scene_param-backed scenes (0xA3 + single/multi-chunk 0xA4) are exposed while no-param scenes remain omitted
        self.assertIn("Scene: Sunrise", main_light.effect_list)
        self.assertIn("Scene: Aurora", main_light.effect_list)
        self.assertIn("Scene: Rainbow", main_light.effect_list)
        self.assertIn("Scene: Ocean", main_light.effect_list)
        self.assertNotIn("Scene: Illumination", main_light.effect_list)
        await main_light.async_turn_on(**{ATTR_EFFECT: "Scene: Rainbow"})
        self.assertEqual(main_light.effect, "Scene: Rainbow")
        await main_light.async_turn_on(**{ATTR_EFFECT: "Aurora Pulse"})
        self.assertEqual(main_light.effect, "Aurora Pulse")
        await stop_btn.async_press()
        self.assertIsNone(main_light.effect)

        # Trigger Razer streaming service helper
        await coord.async_set_razer_segments([(255, 0, 0), (0, 255, 0), (0, 0, 255)])
        await asyncio.sleep(0.05)
        razer_cmds = [m for m in self.mock_device.received_commands if m["cmd"] == "razer"]
        self.assertGreaterEqual(len(razer_cmds), 2)

        # Refresh button syncs cleanly from emulated device
        await refresh_btn.async_press()
        await coord.async_shutdown_tasks()

    async def test_segment_and_ring_remember_color_across_off_on(self) -> None:
        """Turning a segment or ambient ring off and on remembers its previous color & brightness."""
        import base64
        from homeassistant.components.light import ATTR_BRIGHTNESS, ATTR_RGB_COLOR
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.const import (
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
            GoveeH60A6SegmentLight,
        )
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_memory",
            data={CONF_HOST: "127.0.0.1", CONF_TRANSPORT_MODE: TRANSPORT_WIFI_ONLY},
            unique_id="h60a6_memory",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=0,
            lan_timeout=0.5,
        )
        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        await coord.async_request_refresh()

        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)
        seg1_light = GoveeH60A6SegmentLight(coord, 1)
        seg2_light = GoveeH60A6SegmentLight(coord, 2)
        seg3_light = GoveeH60A6SegmentLight(coord, 3)

        # 1. Setting whole-light RGB syncs segments so turning seg 3 off/on keeps RED, not white
        await main_light.async_turn_on(**{ATTR_RGB_COLOR: (255, 0, 0)})
        await seg3_light.async_turn_off()
        self.mock_device.received_commands.clear()
        await seg3_light.async_turn_on()
        await asyncio.sleep(0.05)
        ptreal_pkts = [
            base64.b64decode(m["data"]["command"][0])
            for m in self.mock_device.received_commands
            if m["cmd"] == "ptReal"
        ]
        self.assertTrue(
            any(
                pkt[0:7] == bytes([0x33, 0x05, 0x15, 0x01, 255, 0, 0])
                and pkt[12:14] == bytes([0x04, 0x00])
                for pkt in ptreal_pkts
            )
        )

        # 2. Setting seg 3 to custom RGB + 50% brightness, turning OFF, then ON restores it
        await seg3_light.async_turn_on(**{ATTR_RGB_COLOR: (0, 255, 128), ATTR_BRIGHTNESS: 128})
        await seg3_light.async_turn_off()
        self.mock_device.received_commands.clear()
        await seg3_light.async_turn_on()
        await asyncio.sleep(0.05)
        self.assertEqual(seg3_light.rgb_color, (0, 255, 128))
        self.assertEqual(coord.state.segments[2].brightness, 50)
        ptreal_pkts = [
            base64.b64decode(m["data"]["command"][0])
            for m in self.mock_device.received_commands
            if m["cmd"] == "ptReal"
        ]
        # 50% of (0, 255, 128) = (0, 128, 64) on segment 3 (bitmask 0x0004 -> 04 00)
        self.assertTrue(
            any(
                pkt[0:7] == bytes([0x33, 0x05, 0x15, 0x01, 0, 128, 64])
                and pkt[12:14] == bytes([0x04, 0x00])
                for pkt in ptreal_pkts
            )
        )

        # 3. Ring off/on restores per-segment colors (seg1=RED, seg2=BLUE) & leaves center untouched
        await center_light.async_turn_on(**{ATTR_RGB_COLOR: (10, 20, 30), ATTR_BRIGHTNESS: 255})
        await seg1_light.async_turn_on(**{ATTR_RGB_COLOR: (255, 0, 0), ATTR_BRIGHTNESS: 255})
        await seg2_light.async_turn_on(**{ATTR_RGB_COLOR: (0, 0, 255), ATTR_BRIGHTNESS: 255})
        await ring_light.async_turn_off()
        self.assertTrue(center_light.is_on)
        self.assertEqual(center_light.rgb_color, (10, 20, 30))

        self.mock_device.received_commands.clear()
        await ring_light.async_turn_on()
        await asyncio.sleep(0.05)
        self.assertEqual(seg1_light.rgb_color, (255, 0, 0))
        self.assertEqual(seg2_light.rgb_color, (0, 0, 255))
        self.assertEqual(center_light.rgb_color, (10, 20, 30))
        ptreal_pkts = [
            base64.b64decode(m["data"]["command"][0])
            for m in self.mock_device.received_commands
            if m["cmd"] == "ptReal"
        ]
        self.assertTrue(
            any(
                pkt[0:7] == bytes([0x33, 0x05, 0x15, 0x01, 0, 0, 255])
                and (int.from_bytes(pkt[12:14], "little") & 0x0002)
                for pkt in ptreal_pkts
            )
        )

        # 4. Center & Ring Kelvin white-channel control & off/on memory
        from homeassistant.components.light import ATTR_COLOR_TEMP_KELVIN, ColorMode

        self.mock_device.received_commands.clear()
        await center_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000, ATTR_BRIGHTNESS: 255})
        self.assertEqual(center_light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(center_light.color_temp_kelvin, 4000)
        self.assertIsNone(center_light.rgb_color)
        await center_light.async_turn_off()
        self.mock_device.received_commands.clear()
        await center_light.async_turn_on()
        await asyncio.sleep(0.05)
        self.assertEqual(center_light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(center_light.color_temp_kelvin, 4000)
        ptreal_pkts = [
            base64.b64decode(m["data"]["command"][0])
            for m in self.mock_device.received_commands
            if m["cmd"] == "ptReal"
        ]
        # 4000 == 0x0FA0 on segment 13 (0x1000 -> LE 00 10)
        self.assertTrue(
            any(
                pkt[0:9] == bytes([0x33, 0x05, 0x15, 0x01, 0xFF, 0xFF, 0xFF, 0x0F, 0xA0])
                and pkt[12:14] == bytes([0x00, 0x10])
                for pkt in ptreal_pkts
            )
        )

        await ring_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 2700})
        self.assertEqual(ring_light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(ring_light.color_temp_kelvin, 2700)

        # Regression: after setting whole-light & ring Kelvin, toggling individual seg 3
        # OFF/ON must emit only single-segment RGB (00 00 kelvin, bitmask 0x0004), never 33 05 15 02
        await main_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 4000})
        await ring_light.async_turn_on(**{ATTR_COLOR_TEMP_KELVIN: 2700})
        await seg3_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.mock_device.received_commands.clear()
        await seg3_light.async_turn_on()
        await asyncio.sleep(0.05)
        ptreal_pkts = [
            base64.b64decode(m["data"]["command"][0])
            for m in self.mock_device.received_commands
            if m["cmd"] == "ptReal"
        ]
        self.assertEqual(len(ptreal_pkts), 1)
        self.assertEqual(ptreal_pkts[0][0:4], bytes([0x33, 0x05, 0x15, 0x01]))
        self.assertEqual(ptreal_pkts[0][7:9], bytes([0x00, 0x00]))
        self.assertEqual(ptreal_pkts[0][12:14], bytes([0x04, 0x00]))
        self.assertFalse(any(pkt[0:4] == bytes([0x33, 0x05, 0x15, 0x02]) for pkt in ptreal_pkts))
        await coord.async_shutdown_tasks()

    async def test_port_in_use_falls_back_to_wifi_send_only(self) -> None:
        """Reproduce EADDRINUSE on UDP 4002 and verify send-only Wi-Fi still works."""
        from custom_components.govee_h60a6_local.const import TRANSPORT_WIFI_PREFERRED
        from custom_components.govee_h60a6_local.transport import (
            GoveeH60A6Client,
            GoveeLanHub,
        )

        # Occupy a port exclusively (without SO_REUSEPORT), matching another HA integration
        busy_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        busy_sock.bind(("127.0.0.1", 0))
        busy_port = busy_sock.getsockname()[1]

        hub = GoveeLanHub(
            listen_port=busy_port,
            command_port=self.cmd_port,
            discovery_port=self.disc_port,
            bind_host="127.0.0.1",
        )
        try:
            await hub.async_start()
            self.assertTrue(hub.is_running)
            self.assertFalse(hub.receive_enabled)
            self.assertNotEqual(hub.bound_port, busy_port)

            client = GoveeH60A6Client(
                host="127.0.0.1",
                hub=hub,
                transport_mode=TRANSPORT_WIFI_PREFERRED,
                command_delay_ms=0,
            )
            # Status poll stays healthy in send-only mode without failing
            self.assertIsNone(await client.async_get_status())
            self.assertEqual(client.active_transport, "wifi_send_only")

            # Outbound Wi-Fi control commands to port 4003 still reach the light!
            await client.async_turn(True)
            await client.async_set_rgb(0, 128, 255)
            await asyncio.sleep(0.05)

            self.assertEqual(self.mock_device.on_off, 1)
            self.assertEqual(self.mock_device.color, {"r": 0, "g": 128, "b": 255})
            self.assertEqual(client.active_transport, "wifi_send_only")
        finally:
            await hub.async_stop(force=True)
            busy_sock.close()

    async def test_ring_segment_sync_ble_failure_whole_light_and_restore(self) -> None:
        """Verify BLE errors do not fall back to Wi-Fi ptReal, whole-light/devStatus updates sync segments, and RestoreEntity handles restart while OFF."""
        from homeassistant.components.light import ATTR_BRIGHTNESS, ATTR_RGB_COLOR
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.const import (
            CONF_BLE_ADDRESS,
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_PREFERRED,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
            GoveeH60A6SegmentLight,
        )
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
            GoveeTransportError,
        )

        class FailingBleClient(FakeBleClient):
            def __init__(self) -> None:
                super().__init__()
                self.fail_writes = True

            async def write_gatt_char(
                self, uuid: str, data: bytes, response: bool = False
            ) -> None:
                if self.fail_writes:
                    raise RuntimeError("BLE write timed out")
                await super().write_gatt_char(uuid, data, response=response)

        fake_ble = FailingBleClient()
        ble_transport = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: fake_ble,
        )
        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_sync",
            data={
                CONF_HOST: "127.0.0.1",
                CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF",
                CONF_TRANSPORT_MODE: TRANSPORT_WIFI_PREFERRED,
            },
            unique_id="h60a6_sync",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            ble_transport=ble_transport,
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
            lan_timeout=0.5,
        )
        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        self.mock_device.on_off = 1
        await coord.async_request_refresh()

        main_light = GoveeH60A6MainLight(coord)
        ring_light = GoveeH60A6RingLight(coord)
        seg3_light = GoveeH60A6SegmentLight(coord, 3)

        # 1. Failing BLE write must raise GoveeTransportError, NOT emit Wi-Fi ptReal,
        # and leave seg3_light.is_on unchanged (True).
        self.mock_device.received_commands.clear()
        with self.assertRaises(GoveeTransportError):
            await seg3_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.assertFalse(
            any(m["cmd"] == "ptReal" for m in self.mock_device.received_commands)
        )
        self.assertTrue(seg3_light.is_on)

        # 2. Succeeding BLE turn-off updates seg3, then whole-light RGB turns seg3 & ring back ON at 100%
        fake_ble.fail_writes = False
        await seg3_light.async_turn_on(**{ATTR_RGB_COLOR: (10, 20, 30), ATTR_BRIGHTNESS: 64})
        await seg3_light.async_turn_off()
        await ring_light.async_turn_off()
        self.assertFalse(seg3_light.is_on)
        self.assertFalse(ring_light.is_on)

        await main_light.async_turn_on(**{ATTR_RGB_COLOR: (0, 200, 255)})
        await asyncio.sleep(0.05)
        self.assertTrue(ring_light.is_on)
        self.assertTrue(seg3_light.is_on)
        self.assertEqual(seg3_light.rgb_color, (0, 200, 255))
        self.assertEqual(coord.state.segments[2].brightness, 100)

        # Whole-light dimmer updates ring, ring segments, and center brightness in HA state
        await main_light.async_turn_on(**{ATTR_BRIGHTNESS: 102})
        await asyncio.sleep(0.05)
        self.assertEqual(coord.state.ring.brightness, 40)
        self.assertEqual(coord.state.segments[2].brightness, 40)
        self.assertEqual(coord.state.segments[12].brightness, 40)

        # 3. External devStatus color change re-syncs ring and segments
        await seg3_light.async_turn_off()
        self.assertFalse(seg3_light.is_on)
        self.mock_device.color = {"r": 255, "g": 100, "b": 0}
        self.mock_device.kelvin = 0
        await coord.async_request_refresh()
        self.assertTrue(seg3_light.is_on)
        self.assertEqual(seg3_light.rgb_color, (255, 100, 0))
        self.assertEqual(coord.state.segments[2].brightness, 100)

        # 4. RestoreEntity while main light is OFF:
        #    without segment_enabled, seg3 stays ON; with segment_enabled=False, it honors False.
        coord.state.is_on = False
        coord.state.segments[2].is_on = True
        mock_last_state = types.SimpleNamespace(
            state="off",
            attributes={"rgb_color": (12, 34, 56), "brightness": 128},
        )

        async def _get_last_no_flag() -> Any:
            return mock_last_state

        seg3_light.async_get_last_state = _get_last_no_flag  # type: ignore[method-assign]
        await seg3_light.async_added_to_hass()
        self.assertTrue(coord.state.segments[2].is_on)
        self.assertEqual(seg3_light.rgb_color, (12, 34, 56))
        self.assertEqual(seg3_light.extra_state_attributes, {"segment_enabled": True})

        mock_last_state_disabled = types.SimpleNamespace(
            state="off",
            attributes={
                "rgb_color": (12, 34, 56),
                "brightness": 128,
                "segment_enabled": False,
            },
        )

        async def _get_last_disabled() -> Any:
            return mock_last_state_disabled

        seg3_light.async_get_last_state = _get_last_disabled  # type: ignore[method-assign]
        await seg3_light.async_added_to_hass()
        self.assertFalse(coord.state.segments[2].is_on)
        self.assertEqual(seg3_light.extra_state_attributes, {"segment_enabled": False})

        await coord.async_shutdown_tasks()

    async def test_refresh_status_button_queries_ble_state(self) -> None:
        """Refresh Status pulls power, brightness, scene, center & ring segments via BLE 0xAC."""
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.button import GoveeH60A6RefreshButton
        from custom_components.govee_h60a6_local.const import (
            BLE_WRITE_CHAR_UUID,
            CONF_BLE_ADDRESS,
            CONF_TRANSPORT_MODE,
            TRANSPORT_BLE_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
            GoveeH60A6SegmentLight,
        )
        from custom_components.govee_h60a6_local.protocol import (
            build_ble_status_query_packet,
        )
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
        )

        # Real H60A6 BLE 0xAC status notification frames captured from Govee app (Scene: Christmas 19093 @ 95%)
        christmas_ac_frames = [
            bytes.fromhex("ac000a000b030001010104015f050304954a072f"),
            bytes.fromhex("ac010706b5e77e6813d4071110b4e77e6813d4ab"),
            bytes.fromhex("ac02ea3b0100310104030000070d11d413687e83"),
            bytes.fromhex("ac03e7b40100310104031104001e0f0f120700d4"),
            bytes.fromhex("ac04640000800f00231000000080000000800070"),
            bytes.fromhex("ac05000080000000804102020130020101a5116f"),
            bytes.fromhex("ac060164ff653b64ff653b64ff653b28ff653be7"),
            bytes.fromhex("ac07a5110228ff653b28ff653b28ff653b28ff43"),
            bytes.fromhex("ac08653ba5110364ff653b28ff653b28ff653b88"),
            bytes.fromhex("acff28ff653ba5050401ff653b000000000000de"),
        ]

        class StatusBleClient(FakeBleClient):
            def __init__(self) -> None:
                super().__init__()
                self.notify_cb: Any = None

            async def start_notify(self, _uuid: str, cb: Any) -> None:
                self.notify_cb = cb

            async def write_gatt_char(
                self, uuid: str, data: bytes, response: bool = False
            ) -> None:
                await super().write_gatt_char(uuid, data, response=response)
                if uuid == BLE_WRITE_CHAR_UUID and data == build_ble_status_query_packet():
                    assert self.notify_cb is not None
                    for frame in christmas_ac_frames:
                        self.notify_cb(None, bytearray(frame))

        fake_ble = StatusBleClient()
        ble_transport = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: fake_ble,
        )
        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_ble_refresh",
            data={
                CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF",
                CONF_TRANSPORT_MODE: TRANSPORT_BLE_ONLY,
            },
            unique_id="h60a6_ble_refresh",
        )
        client = GoveeH60A6Client(
            host=None,
            ble_transport=ble_transport,
            transport_mode=TRANSPORT_BLE_ONLY,
            command_delay_ms=0,
        )
        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)
        seg3_light = GoveeH60A6SegmentLight(coord, 3)
        seg4_light = GoveeH60A6SegmentLight(coord, 4)
        refresh_btn = GoveeH60A6RefreshButton(coord)

        self.assertFalse(main_light.is_on)
        await refresh_btn.async_press()

        self.assertTrue(main_light.is_on)
        self.assertEqual(coord.state.brightness, 95)
        self.assertEqual(main_light.effect, "Scene: Christmas")
        self.assertTrue(center_light.is_on)
        self.assertEqual(center_light.rgb_color, (255, 101, 59))
        self.assertTrue(ring_light.is_on)
        self.assertTrue(seg3_light.is_on)
        self.assertEqual(seg3_light.rgb_color, (255, 101, 59))
        self.assertEqual(coord.state.segments[2].brightness, 100)
        self.assertEqual(coord.state.segments[3].brightness, 40)
        self.assertTrue(seg4_light.is_on)

        await coord.async_shutdown_tasks()

    async def test_main_light_turn_on_reliability(self) -> None:
        """Main light turn_on sends redundant UDP power and restores illumination if all segments were off."""
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.const import (
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6CenterLight,
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
        )
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_reliability",
            data={CONF_HOST: "127.0.0.1", CONF_TRANSPORT_MODE: TRANSPORT_WIFI_ONLY},
            unique_id="h60a6_reliability",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=0,
            lan_timeout=0.5,
        )
        coord = GoveeH60A6Coordinator(hass, entry, client, poll_interval=60)
        await coord.async_request_refresh()

        main_light = GoveeH60A6MainLight(coord)
        center_light = GoveeH60A6CenterLight(coord)
        ring_light = GoveeH60A6RingLight(coord)

        # 1. Wi-Fi turn(True) sends 2 UDP turn packets for sleep-wake reliability
        self.mock_device.received_commands.clear()
        await client.async_turn(True)
        await asyncio.sleep(0.05)
        turn_cmds = [
            m for m in self.mock_device.received_commands if m["cmd"] == "turn"
        ]
        self.assertEqual(len(turn_cmds), 2)
        self.assertTrue(all(m["data"]["value"] == 1 for m in turn_cmds))

        # 2. Turning off both ring and center, turning main off, then turning main back ON
        #    sends `turn(1)` + `colorwc` to restore illumination instead of staying black
        await ring_light.async_turn_off()
        await center_light.async_turn_off()
        await main_light.async_turn_off()
        await asyncio.sleep(0.05)
        self.assertFalse(ring_light.is_on)
        self.assertFalse(center_light.is_on)

        self.mock_device.received_commands.clear()
        await main_light.async_turn_on()
        await asyncio.sleep(0.05)
        self.assertTrue(main_light.is_on)
        self.assertTrue(ring_light.is_on)
        self.assertTrue(center_light.is_on)
        self.assertTrue(
            any(m["cmd"] == "turn" and m["data"]["value"] == 1 for m in self.mock_device.received_commands)
        )
        self.assertTrue(
            any(m["cmd"] == "colorwc" for m in self.mock_device.received_commands)
        )

        await coord.async_shutdown_tasks()

    async def test_async_load_h60a6_scenes_uses_aiofiles(self) -> None:
        """async_load_h60a6_scenes uses aiofiles when present, caches results, and feeds coordinator."""
        from unittest import mock
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local import scenes as scenes_mod
        from custom_components.govee_h60a6_local.const import (
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_ONLY,
        )
        from custom_components.govee_h60a6_local.coordinator import GoveeH60A6Coordinator
        from custom_components.govee_h60a6_local.transport import GoveeH60A6Client

        opened_paths: list[str] = []

        class _FakeAsyncFile:
            def __init__(self, path: str, mode: str = "r", encoding: str = "utf-8") -> None:
                self._path = path
                self._mode = mode
                self._encoding = encoding

            async def __aenter__(self) -> "_FakeAsyncFile":
                opened_paths.append(self._path)
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

            async def read(self) -> str:
                with open(self._path, self._mode, encoding=self._encoding) as fp:
                    return fp.read()

        fake_aiofiles = types.ModuleType("aiofiles")
        fake_aiofiles.open = lambda path, mode="r", encoding="utf-8": _FakeAsyncFile(  # type: ignore[attr-defined]
            path, mode, encoding
        )

        # Reset module cache so aiofiles path is exercised cleanly
        scenes_mod._CACHED_SCENES = None
        with mock.patch.dict(sys.modules, {"aiofiles": fake_aiofiles}):
            loaded = await scenes_mod.async_load_h60a6_scenes()
            self.assertEqual(len(loaded), 86)
            self.assertIn("Scene: Sunrise", loaded)
            self.assertEqual(len(opened_paths), 1)
            self.assertEqual(opened_paths[0], scenes_mod.SCENES_FILE)

            # Second call uses in-memory cache without reopening file
            loaded_cached = await scenes_mod.async_load_h60a6_scenes()
            self.assertEqual(len(loaded_cached), 86)
            self.assertEqual(len(opened_paths), 1)

            # Missing file falls back cleanly to built-in NATIVE_SCENES without raising
            missing = await scenes_mod.async_load_h60a6_scenes(
                "/tmp/nonexistent_h60a6_scenes_file.json"
            )
            self.assertIn("Scene: Aurora", missing)

        # Preloaded scenes passed to coordinator avoid calling sync load_h60a6_scenes
        hass = HomeAssistant()
        entry = ConfigEntry(
            entry_id="test_preloaded_scenes",
            data={CONF_HOST: "127.0.0.1", CONF_TRANSPORT_MODE: TRANSPORT_WIFI_ONLY},
            unique_id="h60a6_preloaded_scenes",
        )
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=0,
        )
        with mock.patch(
            "custom_components.govee_h60a6_local.coordinator.load_h60a6_scenes",
            side_effect=AssertionError("sync load should not be called"),
        ):
            coord = GoveeH60A6Coordinator(hass, entry, client, scenes=loaded)
        self.assertEqual(len(coord.scenes), 86)
        await coord.async_shutdown_tasks()

    async def test_reliability_ble_retry_devstatus_retry_and_coalescing(self) -> None:
        """Verify stale BLE reconnect retry, devStatus retry, slider coalescing, and E701 enforcement."""
        from custom_components.govee_h60a6_local.const import TRANSPORT_WIFI_ONLY
        from custom_components.govee_h60a6_local.protocol import build_ble_power_packet
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
            GoveeTransportError,
        )

        # 1. BLE write reconnects and retries once on a stale connection
        attempts = 0
        written_ok: list[bytes] = []

        class FlakyOnceBleClient(FakeBleClient):
            async def write_gatt_char(
                self, uuid: str, data: bytes, response: bool = False
            ) -> None:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("stale GATT handle")
                written_ok.append(bytes(data))

        ble = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: FlakyOnceBleClient(),
        )
        pkt = build_ble_power_packet(True)
        await ble.async_send_packets([pkt])
        self.assertEqual(attempts, 2)
        self.assertEqual(written_ok, [pkt])

        # 2. devStatus query resends once when the first datagram is dropped
        orig_received = self.mock_device.datagram_received
        status_seen = 0

        def _drop_first_status(data: bytes, addr: tuple[str, int]) -> None:
            nonlocal status_seen
            msg = json.loads(data.decode("utf-8"))["msg"]
            if msg["cmd"] == "devStatus":
                status_seen += 1
                if status_seen == 1:
                    return
            orig_received(data, addr)

        self.mock_device.datagram_received = _drop_first_status  # type: ignore[method-assign]
        try:
            status = await self.hub.async_query_status("127.0.0.1", timeout=0.6)
            self.assertIsNotNone(status)
            self.assertEqual(status_seen, 2)
        finally:
            self.mock_device.datagram_received = orig_received  # type: ignore[method-assign]

        # 3. Rapid concurrent brightness slider updates coalesce obsolete intermediate values
        client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=40,
        )
        # Prime the pacing window (like an in-progress slider drag)
        await client.async_set_brightness(5)
        await asyncio.sleep(0.01)
        self.mock_device.received_commands.clear()
        await asyncio.gather(
            client.async_set_brightness(10),
            client.async_set_brightness(25),
            client.async_set_brightness(50),
            client.async_set_brightness(80),
        )
        await asyncio.sleep(0.05)
        b_cmds = [
            m["data"]["value"]
            for m in self.mock_device.received_commands
            if m["cmd"] == "brightness"
        ]
        self.assertEqual(b_cmds, [80])

        # 4. Encrypted device refusing E701 after prior encrypted session raises instead of plaintext downgrade
        class SilentBleClient(FakeBleClient):
            pass

        ble_enc = GoveeBleTransport("AA:BB:CC:DD:EE:FF", idle_timeout=0)
        ble_enc._encryption_required = True
        silent = SilentBleClient()
        await silent.connect()
        orig_wait_for = asyncio.wait_for

        async def _fast_timeout(coro: Any, timeout: float | None = None) -> Any:
            if hasattr(coro, "close"):
                coro.close()
            raise TimeoutError("simulated E701 timeout")

        asyncio.wait_for = _fast_timeout  # type: ignore[assignment]
        try:
            with self.assertRaises(GoveeTransportError):
                await ble_enc._async_handshake(silent)
        finally:
            asyncio.wait_for = orig_wait_for  # type: ignore[assignment]

    async def test_audit_security_retry_validation_and_pacing(self) -> None:
        from custom_components.govee_h60a6_local import config_flow
        from custom_components.govee_h60a6_local.const import (
            CONF_BLE_ADDRESS,
            CONF_HOST,
            TRANSPORT_BLE_ONLY,
            TRANSPORT_WIFI_ONLY,
            TRANSPORT_WIFI_PREFERRED,
        )
        from custom_components.govee_h60a6_local.coordinator import (
            GoveeH60A6Coordinator,
        )
        from custom_components.govee_h60a6_local.protocol import (
            build_ble_multipacket_scene_packets,
        )
        from custom_components.govee_h60a6_local.scenes import load_h60a6_scenes
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
            GoveeTransportError,
        )

        # 1. BLE async_query_status retries once on stale GATT handle and succeeds
        query_attempts = 0

        class FlakyStatusBleClient(FakeBleClient):
            def __init__(self) -> None:
                super().__init__()
                self._notify_cb: Any = None

            async def start_notify(self, _uuid: str, cb: Any) -> None:
                self._notify_cb = cb

            async def write_gatt_char(
                self, uuid: str, data: bytes, response: bool = False
            ) -> None:
                nonlocal query_attempts
                query_attempts += 1
                if query_attempts == 1:
                    raise RuntimeError("stale handle on query")
                # Emit minimal valid terminating 0xAC frame
                if self._notify_cb is not None:
                    self._notify_cb(uuid, bytearray([0xAC, 0xFF] + [0] * 18))

        ble_q = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: FlakyStatusBleClient(),
        )
        frames = await ble_q.async_query_status(timeout=0.5)
        self.assertEqual(query_attempts, 2)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][:2], bytes([0xAC, 0xFF]))

        # 2. _ensure_connected refuses plaintext downgrade when start_notify fails on encrypted device
        class FailingNotifyBleClient(FakeBleClient):
            async def start_notify(self, _uuid: str, _cb: Any) -> None:
                raise RuntimeError("GATT notify error")

        ble_no_downgrade = GoveeBleTransport("AA:BB:CC:DD:EE:FF", idle_timeout=0)
        ble_no_downgrade._encryption_required = True
        orig_bleak_mod = sys.modules.get("bleak")
        fake_bleak = types.ModuleType("bleak")

        def _make_failing_client(*_args: Any, **_kwargs: Any) -> FailingNotifyBleClient:
            return FailingNotifyBleClient()

        fake_bleak.BleakClient = _make_failing_client  # type: ignore[attr-defined]
        sys.modules["bleak"] = fake_bleak
        try:
            with self.assertRaises(GoveeTransportError):
                await ble_no_downgrade._ensure_connected()
        finally:
            if orig_bleak_mod is None:
                sys.modules.pop("bleak", None)
            else:
                sys.modules["bleak"] = orig_bleak_mod

        # 3. Config flow host/MAC/transport validation
        for valid_host in ("192.0.2.10", "10.0.0.5", "govee-light.local", "lamp1"):
            self.assertTrue(config_flow._validate_host(valid_host), valid_host)
        for bad_host in (
            "",
            "http://192.0.2.10",
            "user@192.0.2.10",
            "192.0.2.10/path",
            "192.0.2.10:4003",
            "0.0.0.0",
            "255.255.255.255",
            "239.255.255.250",
            "999.1.1.1",
            "bad host",
        ):
            self.assertFalse(config_flow._validate_host(bad_host), bad_host)

        self.assertEqual(
            config_flow._validate_connection_fields(
                "192.0.2.10", "AA:BB:CC:DD:EE:FF", TRANSPORT_WIFI_PREFERRED
            ),
            {},
        )
        self.assertEqual(
            config_flow._validate_connection_fields(
                "192.0.2.10", "NOT-A-MAC", TRANSPORT_WIFI_PREFERRED
            ),
            {CONF_BLE_ADDRESS: "invalid_mac"},
        )
        self.assertEqual(
            config_flow._validate_connection_fields(
                "bad/host", "", TRANSPORT_WIFI_ONLY
            ),
            {CONF_HOST: "invalid_host"},
        )
        self.assertEqual(
            config_flow._validate_connection_fields("", "", TRANSPORT_BLE_ONLY),
            {CONF_BLE_ADDRESS: "ble_required"},
        )
        self.assertEqual(
            config_flow._validate_connection_fields("", "", TRANSPORT_WIFI_ONLY),
            {CONF_HOST: "host_required"},
        )

        # 4. coordinator.async_send_scene_id uses bundled scene_param (Forest 19073 -> 0xA3 frames)
        recorded_ble: list[bytes] = []

        class RecordingBle(FakeBleClient):
            async def write_gatt_char(
                self, uuid: str, data: bytes, response: bool = False
            ) -> None:
                recorded_ble.append(bytes(data))

        ble_rec = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: RecordingBle(),
        )
        ble_client = GoveeH60A6Client(
            host=None,
            hub=None,
            ble_transport=ble_rec,
            transport_mode=TRANSPORT_BLE_ONLY,
        )
        scenes = load_h60a6_scenes()
        forest_key, forest_scene = next(
            (k, sc) for k, sc in scenes.items() if sc.scene_code == 19073
        )
        expected_forest = build_ble_multipacket_scene_packets(
            19073, forest_scene.scene_param
        )
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        entry = ConfigEntry(
            entry_id="audit_scene_test",
            data={
                CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF",
                "transport_mode": TRANSPORT_BLE_ONLY,
            },
        )
        coord = GoveeH60A6Coordinator(
            hass=HomeAssistant(),
            entry=entry,
            client=ble_client,
            scenes=scenes,
        )
        coord.state.is_on = True
        await coord.async_send_scene_id(19073)
        self.assertEqual(recorded_ble, expected_forest)
        self.assertEqual(recorded_ble[0][0], 0xA3)
        self.assertEqual(coord.state.effect, forest_key)

        # 5. Skipped stale Wi-Fi commands do not advance _last_wifi_cmd_ts
        pace_client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_ONLY,
            command_delay_ms=10,
        )
        sentinel_ts = 123.45
        pace_client._last_wifi_cmd_ts = sentinel_ts
        sent = await pace_client._send_wifi_payload(b"{}", is_stale=lambda: True)
        self.assertFalse(sent)
        self.assertEqual(pace_client._last_wifi_cmd_ts, sentinel_ts)

    async def test_docker_no_devstatus_ble_backoff_and_area_turn_off(self) -> None:
        import time

        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.const import (
            CONF_BLE_ADDRESS,
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            TRANSPORT_WIFI_PREFERRED,
        )
        from custom_components.govee_h60a6_local.coordinator import (
            GoveeH60A6Coordinator,
        )
        from custom_components.govee_h60a6_local.light import (
            GoveeH60A6MainLight,
            GoveeH60A6RingLight,
            GoveeH60A6SegmentLight,
        )
        from custom_components.govee_h60a6_local.protocol import (
            build_ble_power_packet,
        )
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
            GoveeTransportError,
        )

        # 1a. Cross-subnet/blocked UDP 4002/4003 with reachable BLE falls back Main Light to BLE
        self.mock_device.drop_packets = True
        ble_client_rec = FakeBleClient()
        ble_tx = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: ble_client_rec,
        )
        cross_subnet_client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            ble_transport=ble_tx,
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
            lan_timeout=0.15,
        )
        self.assertIsNone(await cross_subnet_client.async_get_status())
        self.assertIsNone(await cross_subnet_client.async_get_status())
        self.assertEqual(cross_subnet_client.active_transport, "ble")
        self.assertFalse(cross_subnet_client._wifi_healthy)
        self.assertEqual(await cross_subnet_client.async_turn(True), "ble")
        self.assertEqual(len(ble_client_rec.written), 1)
        self.assertEqual(ble_client_rec.written[0][1][:3], bytes([0x33, 0x01, 0x01]))

        # 1b. When BLE is NOT reachable, _dispatch skips BLE in 0ms and tries Wi-Fi directly
        ble_unreach_client = FakeBleClient()
        ble_unreach = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            hass=HomeAssistant(),
            idle_timeout=0,
            client_factory=lambda: ble_unreach_client,
        )
        unreach_client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            ble_transport=ble_unreach,
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
            lan_timeout=0.15,
        )
        unreach_client._wifi_healthy = False
        self.assertFalse(ble_unreach.is_reachable)
        self.assertEqual(await unreach_client.async_turn(True), "wifi")
        self.assertEqual(ble_unreach_client.written, [])

        # 1c. With no BLE configured, never-received devStatus stays wifi_send_only + 5-min backoff
        no_ble_client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            ble_transport=None,
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
            lan_timeout=0.15,
        )
        self.assertIsNone(await no_ble_client.async_get_status())
        self.assertIsNone(await no_ble_client.async_get_status())
        self.assertEqual(no_ble_client.active_transport, "wifi_send_only")
        self.assertTrue(no_ble_client._wifi_healthy)
        self.assertGreater(no_ble_client._next_status_probe_ts, time.monotonic())
        self.assertEqual(await no_ble_client.async_turn(True), "wifi")
        self.mock_device.drop_packets = False

        # 2. Fresh-connect failure fails in 1 attempt (no double-retry), post-connect write still retries once
        connect_calls = 0

        class FailConnectBleClient(FakeBleClient):
            async def connect(self) -> None:
                nonlocal connect_calls
                connect_calls += 1
                raise RuntimeError("device not reachable")

        ble_fail_conn = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: FailConnectBleClient(),
        )
        with self.assertRaises(GoveeTransportError):
            await ble_fail_conn.async_send_packets([build_ble_power_packet(True)])
        self.assertEqual(connect_calls, 1)

        write_attempts = 0
        written_retry: list[bytes] = []

        class FailWriteOnceBleClient(FakeBleClient):
            async def write_gatt_char(
                self, uuid: str, data: bytes, response: bool = False
            ) -> None:
                nonlocal write_attempts
                write_attempts += 1
                if write_attempts == 1:
                    raise RuntimeError("stale handle")
                written_retry.append(bytes(data))

        ble_retry_write = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: FailWriteOnceBleClient(),
        )
        pkt = build_ble_power_packet(True)
        await ble_retry_write.async_send_packets([pkt])
        self.assertEqual(write_attempts, 2)
        self.assertEqual(written_retry, [pkt])

        # 3. establish_connection passes max_attempts=3 and callable ble_device_callback
        captured_kwargs: dict[str, Any] = {}
        orig_bt = sys.modules.get("homeassistant.components.bluetooth")
        orig_brc = sys.modules.get("bleak_retry_connector")
        fake_bt = types.ModuleType("homeassistant.components.bluetooth")
        fake_brc = types.ModuleType("bleak_retry_connector")
        fake_dev = types.SimpleNamespace(name="GVH60A6TEST", address="AA:BB:CC:DD:EE:FF")
        fake_bt.async_ble_device_from_address = lambda _h, _a, connectable=True: fake_dev  # type: ignore[attr-defined]
        sys.modules["homeassistant.components"].bluetooth = fake_bt  # type: ignore[attr-defined]

        async def _fake_establish_connection(*args: Any, **kwargs: Any) -> FakeBleClient:
            captured_kwargs.update(kwargs)
            c = FakeBleClient()
            await c.connect()
            return c

        fake_brc.BleakClientWithServiceCache = object  # type: ignore[attr-defined]
        fake_brc.establish_connection = _fake_establish_connection  # type: ignore[attr-defined]
        sys.modules["homeassistant.components.bluetooth"] = fake_bt
        sys.modules["bleak_retry_connector"] = fake_brc
        try:
            ble_ha = GoveeBleTransport("AA:BB:CC:DD:EE:FF", hass=HomeAssistant(), idle_timeout=0)
            self.assertTrue(ble_ha.is_reachable)
            await ble_ha._ensure_connected()
            self.assertEqual(captured_kwargs.get("max_attempts"), 3)
            self.assertTrue(callable(captured_kwargs.get("ble_device_callback")))
            self.assertIs(captured_kwargs["ble_device_callback"](), fake_dev)
        finally:
            if orig_bt is None:
                sys.modules.pop("homeassistant.components.bluetooth", None)
                if hasattr(sys.modules["homeassistant.components"], "bluetooth"):
                    delattr(sys.modules["homeassistant.components"], "bluetooth")
            else:
                sys.modules["homeassistant.components.bluetooth"] = orig_bt
                sys.modules["homeassistant.components"].bluetooth = orig_bt  # type: ignore[attr-defined]
            if orig_brc is None:
                sys.modules.pop("bleak_retry_connector", None)
            else:
                sys.modules["bleak_retry_connector"] = orig_brc

        # 4. Area turn_off skips BLE segment/ring turn-offs and preserves remembered segment flags
        area_ble_client = FakeBleClient()
        area_ble = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: area_ble_client,
        )
        area_client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            ble_transport=area_ble,
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
        )
        entry = ConfigEntry(
            entry_id="area_turn_off_test",
            data={
                CONF_HOST: "127.0.0.1",
                CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF",
                CONF_TRANSPORT_MODE: TRANSPORT_WIFI_PREFERRED,
            },
        )
        coord = GoveeH60A6Coordinator(
            hass=HomeAssistant(), entry=entry, client=area_client
        )
        coord.state.is_on = True
        coord.state.ring.is_on = True
        coord.state.segments[0].is_on = True
        main_light = GoveeH60A6MainLight(coord)
        ring_light = GoveeH60A6RingLight(coord)
        seg_light = GoveeH60A6SegmentLight(coord, 1)

        await main_light.async_turn_off()
        await ring_light.async_turn_off()
        await seg_light.async_turn_off()
        self.assertEqual(area_ble_client.written, [])
        self.assertTrue(coord.state.ring.is_on)
        self.assertTrue(coord.state.segments[0].is_on)

        # Outside the 2s area turn-off window, turning off while main is OFF updates local state without BLE
        coord._last_main_turn_off_ts = time.monotonic() - 10.0
        await seg_light.async_turn_off()
        await ring_light.async_turn_off()
        self.assertEqual(area_ble_client.written, [])
        self.assertFalse(coord.state.segments[0].is_on)
        self.assertFalse(coord.state.ring.is_on)

    async def test_segment_bitmask_batching_and_send_only_backoff(self) -> None:
        import time

        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local.const import (
            CONF_BLE_ADDRESS,
            CONF_TRANSPORT_MODE,
            TRANSPORT_BLE_ONLY,
            TRANSPORT_WIFI_PREFERRED,
        )
        from custom_components.govee_h60a6_local.coordinator import (
            GoveeH60A6Coordinator,
        )
        from custom_components.govee_h60a6_local.light import GoveeH60A6SegmentLight
        from custom_components.govee_h60a6_local.transport import (
            GoveeBleTransport,
            GoveeH60A6Client,
            GoveeTransportError,
        )

        # 1. Simultaneous segment turn-offs coalesce into 1 BLE packet with mask 0x0007
        rec = FakeBleClient()
        ble_tx = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: rec,
        )
        ble_client = GoveeH60A6Client(
            host=None,
            hub=None,
            ble_transport=ble_tx,
            transport_mode=TRANSPORT_BLE_ONLY,
        )
        entry = ConfigEntry(
            entry_id="batch_test",
            data={
                CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF",
                CONF_TRANSPORT_MODE: TRANSPORT_BLE_ONLY,
            },
        )
        coord = GoveeH60A6Coordinator(
            hass=HomeAssistant(), entry=entry, client=ble_client
        )
        coord.state.is_on = True
        for seg in coord.state.segments:
            seg.is_on = True

        s1 = GoveeH60A6SegmentLight(coord, 1)
        s2 = GoveeH60A6SegmentLight(coord, 2)
        s3 = GoveeH60A6SegmentLight(coord, 3)
        s4 = GoveeH60A6SegmentLight(coord, 4)

        await asyncio.gather(s1.async_turn_off(), s2.async_turn_off(), s3.async_turn_off())
        self.assertEqual(len(rec.written), 1)
        off_pkt = rec.written[0][1]
        self.assertEqual(off_pkt[:7], bytes([0x33, 0x05, 0x15, 0x01, 0, 0, 0]))
        self.assertEqual(off_pkt[12:14], (0x0007).to_bytes(2, "little"))

        # 2. Simultaneous segment color updates coalesce into 1 BLE packet with mask 0x0009
        rec.written.clear()
        await asyncio.gather(
            s1.async_turn_on(rgb_color=(10, 20, 30)),
            s4.async_turn_on(rgb_color=(10, 20, 30)),
        )
        self.assertEqual(len(rec.written), 1)
        color_pkt = rec.written[0][1]
        self.assertEqual(color_pkt[:7], bytes([0x33, 0x05, 0x15, 0x01, 10, 20, 30]))
        self.assertEqual(color_pkt[12:14], (0x0009).to_bytes(2, "little"))

        # 3. Errors from a batched BLE write propagate to every caller in the batch
        class AlwaysFailBle(FakeBleClient):
            async def connect(self) -> None:
                raise RuntimeError("proxy unavailable")

        fail_ble = GoveeBleTransport(
            "AA:BB:CC:DD:EE:FF",
            idle_timeout=0,
            client_factory=lambda: AlwaysFailBle(),
        )
        coord_fail = GoveeH60A6Coordinator(
            hass=HomeAssistant(),
            entry=entry,
            client=GoveeH60A6Client(
                host=None,
                hub=None,
                ble_transport=fail_ble,
                transport_mode=TRANSPORT_BLE_ONLY,
            ),
        )
        coord_fail.state.is_on = True
        results = await asyncio.gather(
            coord_fail.async_set_segments([1], is_on=False),
            coord_fail.async_set_segments([2], is_on=False),
            return_exceptions=True,
        )
        self.assertTrue(all(isinstance(r, GoveeTransportError) for r in results))

        # 4. wifi_send_only backs off devStatus probes and recovers once window expires
        self.mock_device.drop_packets = True
        self.mock_device.received_commands.clear()
        backoff_client = GoveeH60A6Client(
            host="127.0.0.1",
            hub=self.hub,
            transport_mode=TRANSPORT_WIFI_PREFERRED,
            command_delay_ms=0,
            lan_timeout=0.15,
        )
        self.assertIsNone(await backoff_client.async_get_status())
        self.assertIsNone(await backoff_client.async_get_status())
        self.assertEqual(backoff_client.active_transport, "wifi_send_only")

        # 3rd immediate call must skip UDP send entirely
        orig_query = self.hub.async_query_status
        query_count = 0

        async def _counting_query(*args: Any, **kwargs: Any) -> Any:
            nonlocal query_count
            query_count += 1
            return await orig_query(*args, **kwargs)

        self.hub.async_query_status = _counting_query  # type: ignore[method-assign]
        try:
            self.assertIsNone(await backoff_client.async_get_status())
            self.assertEqual(query_count, 0)

            # Once backoff expires and replies resume, active_transport recovers to wifi
            backoff_client._next_status_probe_ts = time.monotonic() - 1.0
            self.mock_device.drop_packets = False
            status = await backoff_client.async_get_status()
            self.assertIsNotNone(status)
            self.assertEqual(query_count, 1)
            self.assertEqual(backoff_client.active_transport, "wifi")
        finally:
            self.hub.async_query_status = orig_query  # type: ignore[method-assign]

    async def test_enable_wifi_option_and_fast_e702_handshake(self) -> None:
        import time

        from homeassistant.config_entries import ConfigEntry
        from homeassistant.core import HomeAssistant

        from custom_components.govee_h60a6_local import (
            COORDINATORS_KEY,
            HUBS_KEY,
            async_setup_entry,
        )
        from custom_components.govee_h60a6_local.config_flow import (
            _resolve_options_transport,
        )
        from custom_components.govee_h60a6_local.const import (
            BLE_HANDSHAKE_PSK,
            CONF_BLE_ADDRESS,
            CONF_ENABLE_WIFI,
            CONF_HOST,
            CONF_TRANSPORT_MODE,
            DOMAIN,
            TRANSPORT_BLE_ONLY,
            TRANSPORT_WIFI_ONLY,
            TRANSPORT_WIFI_PREFERRED,
        )
        from custom_components.govee_h60a6_local.light import GoveeH60A6MainLight
        from custom_components.govee_h60a6_local.protocol import (
            build_ble_packet,
            govee_ble_encrypt,
        )
        from custom_components.govee_h60a6_local.transport import GoveeBleTransport

        # 1. Option reconciliation between enable_wifi toggle and transport dropdown
        self.assertEqual(
            _resolve_options_transport(False, TRANSPORT_WIFI_PREFERRED, TRANSPORT_WIFI_PREFERRED),
            (False, TRANSPORT_BLE_ONLY),
        )
        self.assertEqual(
            _resolve_options_transport(True, TRANSPORT_BLE_ONLY, TRANSPORT_BLE_ONLY),
            (True, TRANSPORT_WIFI_PREFERRED),
        )
        self.assertEqual(
            _resolve_options_transport(True, TRANSPORT_BLE_ONLY, TRANSPORT_WIFI_PREFERRED),
            (False, TRANSPORT_BLE_ONLY),
        )
        self.assertEqual(
            _resolve_options_transport(True, TRANSPORT_WIFI_ONLY, TRANSPORT_BLE_ONLY),
            (True, TRANSPORT_WIFI_ONLY),
        )

        # 2. async_setup_entry with CONF_ENABLE_WIFI=False skips UDP hub even with host saved
        hass = HomeAssistant()
        hass.config_entries = types.SimpleNamespace(
            async_forward_entry_setups=lambda *_a, **_kw: asyncio.sleep(0),
            async_reload=lambda *_a, **_kw: asyncio.sleep(0),
        )
        hass.services = types.SimpleNamespace(
            async_register=lambda *_a, **_kw: None,
            async_remove=lambda *_a, **_kw: None,
        )
        entry = ConfigEntry(
            entry_id="ble_only_opt_test",
            data={
                CONF_HOST: "192.0.2.10",
                CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF",
                CONF_TRANSPORT_MODE: TRANSPORT_WIFI_PREFERRED,
            },
            options={CONF_ENABLE_WIFI: False},
        )
        entry.async_on_unload = lambda _cb: None  # type: ignore[attr-defined]
        entry.add_update_listener = lambda _cb: (lambda: None)  # type: ignore[attr-defined]

        ok = await async_setup_entry(hass, entry)
        self.assertTrue(ok)
        self.assertEqual(hass.data[DOMAIN][HUBS_KEY], {})
        coord = hass.data[DOMAIN][COORDINATORS_KEY][entry.entry_id]
        self.assertFalse(coord.client.wifi_enabled)
        self.assertTrue(coord.client.ble_enabled)
        self.assertIsNone(coord.client.host)
        main_light = GoveeH60A6MainLight(coord)
        self.assertFalse(main_light.extra_state_attributes["wifi_enabled"])
        await coord.async_shutdown_tasks()

        # 3. E702 handshake finishes fast (< 0.4s without reply, < 0.1s when encrypted under session_key)
        session_key = bytes(range(1, 17))
        for reply_with_session_key in (True, False):
            ble = GoveeBleTransport("AA:BB:CC:DD:EE:FF", idle_timeout=0)

            class HandshakeBleClient(FakeBleClient):
                async def write_gatt_char(
                    self, uuid: str, data: bytes, response: bool = False
                ) -> None:
                    self.written.append((uuid, bytes(data)))
                    if len(self.written) == 1:
                        e701 = build_ble_packet([0xE7, 0x01, *session_key])
                        enc = govee_ble_encrypt(e701, BLE_HANDSHAKE_PSK)
                        asyncio.get_running_loop().call_soon(
                            ble._on_notify, uuid, bytearray(enc)
                        )
                    elif len(self.written) == 2 and reply_with_session_key:
                        e702 = build_ble_packet([0xE7, 0x02])
                        enc = govee_ble_encrypt(e702, session_key)
                        asyncio.get_running_loop().call_soon(
                            ble._on_notify, uuid, bytearray(enc)
                        )

            c = HandshakeBleClient()
            await c.connect()
            t0 = time.monotonic()
            await ble._async_handshake(c)
            elapsed = time.monotonic() - t0
            self.assertEqual(ble._session_key, session_key)
            self.assertIsNone(ble._handshake_session_key)
            if reply_with_session_key:
                self.assertLess(elapsed, 0.1)
            else:
                self.assertLess(elapsed, 0.4)


if __name__ == "__main__":
    unittest.main()
