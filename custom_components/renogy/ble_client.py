"""
BLE communication module for Renogy devices.

Uses persistent connections via Bleak for reliability.
Adapted from https://github.com/Anto79-ops/renogy-ble
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

from .ble_parsers import DeviceType, get_registers_for_device, parse_response
from .ble_utils import (
    MODBUS_ERROR_CODES,
    _obfuscate_mac,
    check_modbus_error,
    create_modbus_read_request,
    extract_matching_modbus_frame,
    validate_modbus_response,
)

_LOGGER = logging.getLogger(__name__)

# Renogy BLE Service and Characteristic UUIDs
NOTIFY_CHAR_UUID = "0000fff1-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID = "0000ffd1-0000-1000-8000-00805f9b34fb"

# Timeouts
CONNECTION_TIMEOUT = 30.0
NOTIFICATION_TIMEOUT = 5.0
REQUEST_DELAY = 0.5
RECONNECT_DELAY = 10.0


@dataclass
class DeviceConfig:
    """Configuration for a Renogy BLE device."""

    name: str
    mac_address: str
    device_type: str  # 'controller', 'battery', 'inverter'
    device_id: int = 255

    def get_device_type_enum(self) -> DeviceType:
        """Convert string device_type to DeviceType enum."""
        type_map = {
            "controller": DeviceType.CONTROLLER,
            "battery": DeviceType.BATTERY,
            "inverter": DeviceType.INVERTER,
        }
        normalized_type = self.device_type.lower()
        if normalized_type not in type_map:
            raise ValueError(
                f"Invalid device type '{self.device_type}'. "
                f"Must be one of: {', '.join(type_map.keys())}"
            )
        return type_map[normalized_type]


@dataclass
class DeviceData:
    """Stores data collected from a device."""

    config: DeviceConfig
    data: dict[str, Any] = field(default_factory=dict)
    last_update: datetime | None = None
    is_available: bool = False
    consecutive_failures: int = 0

    def update(self, new_data: dict[str, Any]) -> None:
        """Update device data with new readings."""
        self.data.update(new_data)
        self.last_update = datetime.now()
        self.is_available = True
        self.consecutive_failures = 0

    def mark_failed(self) -> None:
        """Mark a failed poll attempt."""
        self.consecutive_failures += 1
        if self.consecutive_failures >= 3:
            self.is_available = False


class PersistentBLEConnection:
    """Manages a persistent BLE connection to a Renogy BT module.

    Handles automatic reconnection and supports Hub mode
    (multiple devices on one BT module).
    """

    def __init__(
        self, hass: HomeAssistant, mac_address: str, device_configs: list[DeviceConfig]
    ) -> None:
        """Initialize the connection."""
        self.hass = hass
        self.mac_address = mac_address
        self.device_configs = device_configs
        self.client: BleakClient | None = None
        self._connected = False
        self._notify_char: BleakGATTCharacteristic | str | None = None
        self._write_char: BleakGATTCharacteristic | str | None = None
        self._notification_data = bytearray()
        self._notification_event: asyncio.Event | None = None
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._static_cache: dict[tuple[str, int, int], dict[str, Any]] = {}

    @property
    def is_connected(self) -> bool:
        """Return True if connected."""
        return self._connected and self.client is not None and self.client.is_connected

    def _ensure_async_primitives(self) -> None:
        """Ensure asyncio primitives are created in the current event loop."""
        current_loop = asyncio.get_running_loop()
        if self._loop is not current_loop:
            self._loop = current_loop
            self._notification_event = asyncio.Event()
            self._lock = asyncio.Lock()

    def _notification_handler(
        self, _sender: BleakGATTCharacteristic, data: bytearray
    ) -> None:
        """Handle incoming notification data."""
        _LOGGER.debug(
            "[%s] Notification: %s", _obfuscate_mac(self.mac_address), data.hex()
        )
        self._notification_data.extend(data)
        if self._notification_event is not None:
            self._notification_event.set()

    async def connect(self) -> bool:
        """Establish connection to the BT module."""
        self._ensure_async_primitives()

        if self.is_connected:
            return True

        for attempt in range(3):
            try:
                if attempt > 0:
                    _LOGGER.info(
                        "[%s] Retry %s/3...",
                        _obfuscate_mac(self.mac_address),
                        attempt + 1,
                    )
                    await asyncio.sleep(5.0)

                _LOGGER.info("[%s] Connecting...", _obfuscate_mac(self.mac_address))

                device = bluetooth.async_ble_device_from_address(
                    self.hass, self.mac_address
                )

                if not device:
                    _LOGGER.warning(
                        "[%s] Device not found, triggering rediscovery",
                        _obfuscate_mac(self.mac_address),
                    )
                    bluetooth.async_rediscover_address(self.hass, self.mac_address)
                    continue

                self.client = await establish_connection(
                    client_class=BleakClient,
                    device=device,
                    name=self.mac_address,
                    disconnected_callback=self._on_disconnect,
                    max_attempts=1,
                    ble_device_callback=lambda d=device: (
                        bluetooth.async_ble_device_from_address(
                            self.hass, self.mac_address
                        )
                        or d
                    ),
                    use_services_cache=True,
                    timeout=CONNECTION_TIMEOUT,
                )

                if self.client is None or not self.client.is_connected:
                    if self.client:
                        try:
                            await self.client.disconnect()
                        except Exception as exc:  # pylint: disable=broad-except
                            _LOGGER.debug(
                                "[%s] Failed to disconnect BLE "
                                "client during cleanup: %s",
                                _obfuscate_mac(self.mac_address),
                                exc,
                            )
                        self.client = None
                    _LOGGER.warning(
                        "[%s] Connection failed", _obfuscate_mac(self.mac_address)
                    )
                    continue

                await self._setup_characteristics()

                await self.client.start_notify(
                    self._notify_char, self._notification_handler
                )

                self._connected = True
                _LOGGER.info(
                    "[%s] Connected successfully", _obfuscate_mac(self.mac_address)
                )
                return True

            except BleakError as err:
                _LOGGER.warning(
                    "[%s] BLE error (attempt %s): %s",
                    _obfuscate_mac(self.mac_address),
                    attempt + 1,
                    err,
                )
            except Exception:  # pylint: disable=broad-except
                _LOGGER.warning(
                    "[%s] Error (attempt %s)",
                    _obfuscate_mac(self.mac_address),
                    attempt + 1,
                    exc_info=True,
                )

            if self.client:
                try:
                    await self.client.disconnect()
                except Exception:  # pylint: disable=broad-except
                    pass
                self.client = None

        _LOGGER.error(
            "[%s] Failed to connect after 3 attempts", _obfuscate_mac(self.mac_address)
        )
        return False

    def _on_disconnect(self, _client: BleakClient) -> None:
        """Handle disconnection callback."""
        _LOGGER.warning("[%s] Disconnected!", _obfuscate_mac(self.mac_address))
        self._connected = False

    async def _setup_characteristics(self) -> None:
        """Find the write and notify characteristics."""
        self._notify_char = None
        self._write_char = None

        if self.client is None:
            return

        _LOGGER.debug(
            "[%s] Discovering characteristics...", _obfuscate_mac(self.mac_address)
        )
        for service in self.client.services:
            for char in service.characteristics:
                if char.uuid.lower() == WRITE_CHAR_UUID and self._write_char is None:
                    self._write_char = char
                    _LOGGER.debug(
                        "[%s] Found write char: %s (handle: %s)",
                        _obfuscate_mac(self.mac_address),
                        char.uuid,
                        char.handle,
                    )
                elif (
                    char.uuid.lower() == NOTIFY_CHAR_UUID and self._notify_char is None
                ):
                    self._notify_char = char
                    _LOGGER.debug(
                        "[%s] Found notify char: %s (handle: %s)",
                        _obfuscate_mac(self.mac_address),
                        char.uuid,
                        char.handle,
                    )

        if not self._notify_char:
            self._notify_char = NOTIFY_CHAR_UUID
            _LOGGER.warning(
                "[%s] Using default notify char: %s",
                _obfuscate_mac(self.mac_address),
                self._notify_char,
            )
        if not self._write_char:
            self._write_char = WRITE_CHAR_UUID
            _LOGGER.warning(
                "[%s] Using default write char: %s",
                _obfuscate_mac(self.mac_address),
                self._write_char,
            )

    async def disconnect(self) -> None:
        """Disconnect from the device."""
        self._connected = False
        if self.client:
            try:
                await self.client.stop_notify(self._notify_char)
            except Exception:  # pylint: disable=broad-except
                pass
            try:
                await self.client.disconnect()
            except Exception:  # pylint: disable=broad-except
                pass
            self.client = None
        _LOGGER.info("[%s] Disconnected", _obfuscate_mac(self.mac_address))

    async def read_registers(
        self, device_id: int, register: int, word_count: int
    ) -> bytes | None:
        """Read registers from a device on this BT module.

        Args:
            device_id: Modbus device ID.
            register: Starting register address.
            word_count: Number of words to read.

        Returns:
            Response bytes or None on failure.
        """
        self._ensure_async_primitives()

        if self._lock is None:
            raise RuntimeError(
                "BLE async lock not initialized; "
                "ensure _ensure_async_primitives() was called"
            )
        if self._notification_event is None:
            raise RuntimeError(
                "BLE notification event not initialized; "
                "ensure _ensure_async_primitives() was called"
            )

        async with self._lock:
            if not self.is_connected:
                _LOGGER.warning(
                    "[%s] Not connected, attempting reconnect...",
                    _obfuscate_mac(self.mac_address),
                )
                if not await self.connect():
                    return None

            self._notification_data.clear()
            self._notification_event.clear()

            request = create_modbus_read_request(device_id, 0x03, register, word_count)
            _LOGGER.debug(
                "[%s] Sending request (dev=%s, reg=%s, words=%s): %s",
                _obfuscate_mac(self.mac_address),
                device_id,
                register,
                word_count,
                request.hex(),
            )

            try:
                if self.client is None:
                    raise RuntimeError(
                        "BLE client is None; connection was lost before write"
                    )
                await self.client.write_gatt_char(self._write_char, request)
            except Exception as err:
                _LOGGER.error(
                    "[%s] Write failed: %s", _obfuscate_mac(self.mac_address), err
                )
                self._connected = False
                return None

            loop = asyncio.get_running_loop()
            deadline = loop.time() + NOTIFICATION_TIMEOUT
            matched_frame: bytes | None = None

            while (remaining := deadline - loop.time()) > 0:
                try:
                    await asyncio.wait_for(
                        self._notification_event.wait(), timeout=remaining
                    )
                except TimeoutError:
                    break

                self._notification_event.clear()
                matched_frame = extract_matching_modbus_frame(
                    bytes(self._notification_data), device_id, 0x03, word_count
                )
                if matched_frame is not None:
                    break

            response = (
                matched_frame
                if matched_frame is not None
                else bytes(self._notification_data)
            )
            if not response:
                _LOGGER.warning(
                    "Timeout waiting for response (reg=%s, dev_id=%s)",
                    register,
                    device_id,
                )
                return None

            _LOGGER.debug(
                "Response (%s bytes): %s",
                len(response),
                response.hex(),
            )

            return response if len(response) >= 5 else None

    async def poll_device(self, config: DeviceConfig) -> dict[str, Any]:
        """Poll a specific device on this BT module.

        Args:
            config: Device configuration.

        Returns:
            Dictionary of parsed data.
        """
        device_type_enum = config.get_device_type_enum()
        registers = get_registers_for_device(device_type_enum)
        _LOGGER.debug(
            "[%s] Device type: %s, Reading %s register groups",
            config.name,
            device_type_enum,
            len(registers),
        )

        if not registers:
            _LOGGER.error(
                "[%s] No registers defined for device type: %s",
                config.name,
                config.device_type,
            )
            return {}

        all_data: dict[str, Any] = {}
        modbus_error_count = 0

        for reg_info in registers:
            cache_key = (config.device_type, config.device_id, reg_info["register"])
            if reg_info.get("once") and cache_key in self._static_cache:
                all_data.update(self._static_cache[cache_key])
                continue

            _LOGGER.debug(
                "[%s] Reading %s (reg=%s, words=%s)",
                config.name,
                reg_info["name"],
                reg_info["register"],
                reg_info["words"],
            )

            response = await self.read_registers(
                config.device_id,
                reg_info["register"],
                reg_info["words"],
            )

            if response:
                error_code = check_modbus_error(response)
                if (
                    error_code is not None
                    and len(response) > 0
                    and response[0] == config.device_id
                ):
                    error_name = MODBUS_ERROR_CODES.get(
                        error_code, f"Unknown({error_code})"
                    )
                    _LOGGER.warning(
                        "[%s] Modbus error for %s (reg=%s): %s (code %s)",
                        config.name,
                        reg_info["name"],
                        reg_info["register"],
                        error_name,
                        error_code,
                    )
                    modbus_error_count += 1
                elif validate_modbus_response(
                    response,
                    config.device_id,
                    expected_function=0x03,
                    expected_byte_count=reg_info["words"] * 2,
                ):
                    parsed = parse_response(
                        device_type_enum, reg_info["register"], response
                    )
                    if reg_info.get("once") and parsed:
                        self._static_cache[cache_key] = parsed
                    all_data.update(parsed)
                    _LOGGER.debug(
                        "[%s] %s: parsed %s fields",
                        config.name,
                        reg_info["name"],
                        len(parsed),
                    )
                else:
                    _LOGGER.warning(
                        "[%s] Invalid response for %s: %s",
                        config.name,
                        reg_info["name"],
                        response.hex(),
                    )
            else:
                _LOGGER.debug("[%s] No response for %s", config.name, reg_info["name"])

            await asyncio.sleep(REQUEST_DELAY)

        if modbus_error_count == len(registers):
            _LOGGER.error(
                "[%s] All %s register groups returned Modbus errors. "
                "Please verify the device_type setting ('%s') is correct "
                "for this device.",
                config.name,
                len(registers),
                config.device_type,
            )

        if all_data:
            all_data["__device"] = config.name
            all_data["__mac_address"] = config.mac_address
            all_data["__device_type"] = config.device_type
            _LOGGER.info("[%s] Got %s data fields", config.name, len(all_data) - 3)
        else:
            _LOGGER.warning("[%s] No data received from any registers", config.name)

        return all_data


class BLEDeviceManager:
    """Manages persistent BLE connections to multiple Renogy BT modules."""

    def __init__(
        self,
        hass: HomeAssistant,
        device_configs: list[DeviceConfig],
        on_data_callback: Callable | None = None,
    ) -> None:
        """Initialize the device manager."""
        self.hass = hass
        self._connections: dict[str, PersistentBLEConnection] = {}
        self._device_data: dict[str, DeviceData] = {}

        devices_by_mac: dict[str, list[DeviceConfig]] = {}
        for config in device_configs:
            mac = config.mac_address.upper()
            if mac not in devices_by_mac:
                devices_by_mac[mac] = []
            devices_by_mac[mac].append(config)

            device_key = f"{mac}_{config.device_type}_{config.device_id}"
            self._device_data[device_key] = DeviceData(config=config)

        for mac, configs in devices_by_mac.items():
            self._connections[mac] = PersistentBLEConnection(self.hass, mac, configs)
            if len(configs) > 1:
                _LOGGER.info(
                    "Hub mode: %s devices on %s", len(configs), _obfuscate_mac(mac)
                )

        self.on_data_callback = on_data_callback
        self._running = False

        _LOGGER.info(
            "Device manager: %s devices on %s BT modules",
            len(self._device_data),
            len(self._connections),
        )

    async def connect_all(self) -> int:
        """Connect to all BT modules.

        Returns:
            Number of successful connections.
        """
        connected = 0
        for mac, connection in self._connections.items():
            _LOGGER.info("Connecting to BT module: %s", _obfuscate_mac(mac))
            if await connection.connect():
                connected += 1
            else:
                _LOGGER.error("Failed to connect to: %s", _obfuscate_mac(mac))
            await asyncio.sleep(3.0)

        return connected

    async def disconnect_all(self) -> None:
        """Disconnect from all BT modules."""
        for connection in self._connections.values():
            await connection.disconnect()

    async def poll_all(self) -> dict[str, dict[str, Any]]:
        """Poll all devices.

        Returns:
            Dictionary mapping device keys to data.
        """
        results: dict[str, dict[str, Any]] = {}

        for mac, connection in self._connections.items():
            if not connection.is_connected:
                _LOGGER.warning(
                    "[%s] Not connected, reconnecting...", _obfuscate_mac(mac)
                )
                if not await connection.connect():
                    _LOGGER.error("[%s] Reconnection failed", _obfuscate_mac(mac))
                    for config in connection.device_configs:
                        device_key = f"{mac}_{config.device_type}_{config.device_id}"
                        self._device_data[device_key].mark_failed()
                    continue

            for config in connection.device_configs:
                device_key = f"{mac}_{config.device_type}_{config.device_id}"
                _LOGGER.info(
                    "Polling: %s (type=%s, id=%s)",
                    config.name,
                    config.device_type,
                    config.device_id,
                )

                try:
                    data = await connection.poll_device(config)

                    if data:
                        self._device_data[device_key].update(data)
                        results[device_key] = data

                        if self.on_data_callback:
                            result = self.on_data_callback(device_key, data)
                            if inspect.isawaitable(result):
                                await result
                    else:
                        _LOGGER.warning("  %s: No data", config.name)
                        self._device_data[device_key].mark_failed()

                except Exception:  # pylint: disable=broad-except
                    _LOGGER.error("  %s: Error polling", config.name, exc_info=True)
                    self._device_data[device_key].mark_failed()

                await asyncio.sleep(1.0)

            await asyncio.sleep(2.0)

        return results

    def get_device_data(self, device_key: str) -> DeviceData | None:
        """Get data for a specific device."""
        return self._device_data.get(device_key)

    def get_all_device_data(self) -> dict[str, DeviceData]:
        """Get data for all devices."""
        return self._device_data

    async def stop(self) -> None:
        """Stop polling and disconnect."""
        self._running = False
        await self.disconnect_all()
        _LOGGER.info("Device manager stopped")


async def scan_for_devices(
    hass: HomeAssistant, timeout: float = 15.0, show_all: bool = False
) -> list[dict]:
    """Scan for nearby Renogy BLE devices.

    Args:
        hass: Home Assistant instance.
        timeout: Scan timeout in seconds.
        show_all: If True, show all BLE devices, not just Renogy ones.

    Returns:
        List of discovered device dictionaries.
    """
    _LOGGER.info("Scanning for BLE devices (timeout: %ss)...", timeout)

    try:
        scanner = bluetooth.async_get_scanner(hass)
        devices = await scanner.discover(timeout=timeout)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.error("Scan failed", exc_info=True)
        return []

    results = []
    for device in devices:
        name = device.name or ""

        if show_all or name.startswith("BT-TH") or "RENOGY" in name.upper():
            results.append(
                {
                    "name": name,
                    "address": device.address,
                    "rssi": device.rssi if hasattr(device, "rssi") else None,
                }
            )

    results.sort(key=lambda x: x.get("rssi") or -100, reverse=True)

    _LOGGER.info(
        "Found %s %s devices",
        len(results),
        "total" if show_all else "Renogy",
    )
    return results
