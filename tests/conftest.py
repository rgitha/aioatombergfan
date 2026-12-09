"""A fake BLE device + patched connector, so device.py is testable without hardware."""
import asyncio
from unittest.mock import patch

import pytest


class FakeBLEDevice:
    def __init__(self, address="34:CD:B0:C8:CD:26", name="Atomberg_R1_34cdb0c8cd24"):
        self.address = address
        self.name = name


class FakeDescriptor:
    def __init__(self, handle):
        self.handle = handle


class FakeCharacteristic:
    def __init__(self, handle, uuid, descriptors=None):
        self.handle = handle
        self.uuid = uuid
        self._descriptors = descriptors or {}

    def get_descriptor(self, uuid):
        return self._descriptors.get(uuid)


class FakeServices:
    def __init__(self):
        from aioatombergfan.const import CMD_CHAR
        from aioatombergfan.device import CCCD_UUID, SERVICE_CHANGED_UUID

        self.cccd = FakeDescriptor(0x05)
        self._chars = {
            CMD_CHAR: FakeCharacteristic(0x10, CMD_CHAR),
            SERVICE_CHANGED_UUID: FakeCharacteristic(
                0x04, SERVICE_CHANGED_UUID, {CCCD_UUID: self.cccd}
            ),
        }

    def get_characteristic(self, uuid):
        return self._chars.get(uuid)

    def __iter__(self):
        """One service holding every characteristic (enough for the CCCD scan)."""
        return iter([FakeService(list(self._chars.values()))])


class FakeService:
    def __init__(self, characteristics):
        self.characteristics = characteristics


class FakeProxyApi:
    """The aioesphomeapi calls device.py makes through a proxy."""

    def __init__(self, client):
        self._client = client
        self.notify_starts: list[int] = []
        self.notify_timeouts: list[float] = []
        self.notify_delay = 0.0  # a slow proxy: the request takes this long
        self.descriptor_writes: list[tuple[int, bytes]] = []

    async def bluetooth_gatt_start_notify(self, _address, handle, on_data, timeout=10.0):
        self.notify_timeouts.append(timeout)
        if self.notify_delay:
            if self.notify_delay >= timeout:
                await asyncio.sleep(timeout)
                raise TimeoutError("no reply from the proxy")
            await asyncio.sleep(self.notify_delay)
        self.notify_starts.append(handle)
        self._client.notify_handler = lambda _sender, data: on_data(handle, bytes(data))
        return lambda: None

    async def bluetooth_gatt_write_descriptor(self, _address, handle, data, _timeout):
        self.descriptor_writes.append((handle, bytes(data)))
        self._client.service_changed_cccd = bytes(data)


class FakeProxyBackend:
    """The bleak-esphome backend internals device.py looks for."""

    def __init__(self, client):
        self._client = FakeProxyApi(client)
        self._address_as_int = 0x34CDB0C8CD26
        self._notify_cancels: dict = {}


class FakeClient:
    """Minimal stand-in for BleakClient covering what device.py uses."""

    # class-level knobs the tests can tweak
    connect_delay = 0.0
    state_string = (
        "20,1,Z,10,158.80,159,240,R1,565,4,725,11541641,156802869,27979229,0,0.93,24.00,1,"
        "77142859,0,0,0,323,0,321,END"
    )
    state_bytes = "14000300"  # on, speed 4, timer 3 h

    def __init__(self, *_, disconnected_callback=None, **__):
        self._cb = disconnected_callback
        self.is_connected = False
        self.writes: list[bytes] = []
        self.reads: list[str] = []
        self.notify_handler = None
        self.services = FakeServices()
        self.service_changed_cccd = b"\x02\x00"  # the stack switched it on
        self._backend = None  # a FakeProxyBackend when through a proxy

    @property
    def proxy_api(self):
        return self._backend._client

    async def read_gatt_descriptor(self, desc):
        assert desc is self.services.cccd
        return bytearray(self.service_changed_cccd)

    async def connect(self):
        if self.connect_delay:
            await asyncio.sleep(self.connect_delay)
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False
        if self._cb:
            self._cb(self)

    async def write_gatt_char(self, _uuid, data, response=True):
        self.writes.append(bytes(data))
        # emulate the fan: notify fresh state after a command (speed 3, on)
        if self.notify_handler:
            self.notify_handler(None, bytearray.fromhex("13000000"))

    async def read_gatt_char(self, uuid):
        from aioatombergfan.const import CMD_CHAR

        await asyncio.sleep(0.01)  # a read takes a moment, as over the air
        self.reads.append(uuid)
        if uuid == CMD_CHAR:
            return bytearray.fromhex(self.state_bytes)
        return self.state_string.encode()


@pytest.fixture
def make_fan(monkeypatch):
    """Factory: build an AtombergFan wired to a FakeClient, with fast timings.

    Returns a callable
    ``make(persistent=False, series="R1", proxy=False) -> (fan, client)``;
    with proxy, the link looks like one through an ESPHome proxy.
    """
    from aioatombergfan import device as devmod

    def _make(persistent: bool = False, series: str | None = "R1", proxy: bool = False):
        client = FakeClient()
        if proxy:
            client._backend = FakeProxyBackend(client)

        async def _fake_raw_connect(dev, on_disconnect):
            client._cb = on_disconnect
            await client.connect()
            return client

        monkeypatch.setattr(devmod, "_raw_connect", _fake_raw_connect)
        monkeypatch.setattr(devmod, "CONNECT_SETTLE", 0.0)
        monkeypatch.setattr(devmod, "NOTIFY_WAIT", 0.05)
        monkeypatch.setattr(devmod, "RECONNECT_GAP", 0.0)  # tests that need it set their own
        monkeypatch.setattr(devmod, "_LINK_DOWN_AT", {})
        monkeypatch.setattr(devmod, "_UNUSABLE_PROXY_REPORTED", set())
        fan = devmod.AtombergFan(FakeBLEDevice(), series=series, persistent=persistent)
        return fan, client

    return _make


@pytest.fixture
def fake_fan(make_fan):
    """Convenience: a non-persistent fan + client."""
    return make_fan()
