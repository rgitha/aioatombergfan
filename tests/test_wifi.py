"""Wi-Fi route: parsing, the shared listener, commands, reads and presence,
against a simulated fan on the loopback network."""
import asyncio
import json

import pytest

from aioatombergfan import wifi
from aioatombergfan.exceptions import CommandNotConfirmed, NotConnected
from aioatombergfan.wifi import AtombergWifiFan, WifiListener, parse_datagram

DEVICE_ID = "a1b2c3d4e5f6"
STATE_TAIL = ",1,Z,10,158.80,159,240,R1,565,4,725,11541641,156802869,27979229,0,0.93,24.00,1,0,END"


def state_broadcast(flags: int, device_id: str = DEVICE_ID) -> bytes:
    payload = {"device_id": device_id, "state_string": f"{flags}{STATE_TAIL}"}
    return json.dumps(payload).encode().hex().encode()


# ---------------------------------------------------------------- parsing


def test_parse_state_broadcast():
    msg = parse_datagram(state_broadcast(0x14), "192.0.2.10")
    assert msg.device_id == DEVICE_ID and msg.ip == "192.0.2.10"
    assert msg.series == "R1" and msg.state_string.startswith("20,")


def test_parse_beacon():
    msg = parse_datagram(b"A1B2C3D4E5F6_R1", "192.0.2.10")
    assert msg.device_id == DEVICE_ID and msg.series == "R1" and msg.state_string is None


def test_parse_proxy_prefix():
    data = b"PROXY TCP4 192.0.2.20 192.0.2.1 5625 5625 " + state_broadcast(0x14)
    msg = parse_datagram(data, "192.0.2.1")
    assert msg.ip == "192.0.2.20" and msg.device_id == DEVICE_ID


@pytest.mark.parametrize("data", [b"", b"hello", b"zz", b"123_R1", b"PROXY junk", b"\xff\xfe"])
def test_parse_ignores_other_messages(data):
    assert parse_datagram(data, "192.0.2.10") is None


def test_wifi_decoding_hands_on_to_the_bluetooth_decoder():
    state, details = wifi.decode_wifi_state(f"20{STATE_TAIL}")
    assert state.power and state.speed == 4 and details.rpm == 240
    assert wifi.encode_wifi_command(b'{"power":true}') == b'{"power":true}'


def test_device_id_forms():
    assert wifi.normalize_device_id("A1:B2:C3:D4:E5:F6") == DEVICE_ID
    assert wifi.format_device_id(DEVICE_ID) == "A1:B2:C3:D4:E5:F6"


# ------------------------------------------------------- simulated network


class SimFan(asyncio.DatagramProtocol):
    """A fan on the loopback network: applies commands and broadcasts its
    state to the listener's port."""

    def __init__(self) -> None:
        self.flags = 0x04  # off, speed 4
        self.received: list[dict] = []
        self.confirm = True  # broadcast after a command
        self.answer_reads = True
        self.apply = True
        self.transport = None
        self.listener_port = 0

    def connection_made(self, transport):
        self.transport = transport

    def broadcast(self, data: bytes | None = None) -> None:
        self.transport.sendto(data or state_broadcast(self.flags), ("127.0.0.1", self.listener_port))

    def datagram_received(self, data, addr):
        cmd = json.loads(data)
        self.received.append(cmd)
        ((key, value),) = cmd.items()
        if key == "read":
            if self.answer_reads:
                self.broadcast()
            return
        if self.apply:
            if key == "speed":
                self.flags = (self.flags & ~0x07) | value | 0x10
            elif key in ("power", "led", "sleep"):
                bit = {"power": 0x10, "led": 0x20, "sleep": 0x80}[key]
                self.flags = (self.flags | bit) if value else (self.flags & ~bit)
        if self.confirm:
            self.broadcast()


@pytest.fixture
async def net(monkeypatch):
    monkeypatch.setattr(wifi, "CONFIRM_TIMEOUT", 0.2)
    monkeypatch.setattr(wifi, "READ_BACK_TIMEOUT", 0.2)
    monkeypatch.setattr(wifi, "READ_TIMEOUT", 0.3)
    monkeypatch.setattr(wifi, "IDENTIFY_INTERVAL", 0.0)
    loop = asyncio.get_running_loop()
    sim = SimFan()
    sim_transport, _ = await loop.create_datagram_endpoint(lambda: sim, local_addr=("127.0.0.1", 0))
    command_port = sim_transport.get_extra_info("sockname")[1]
    listener = WifiListener(port=0, command_port=command_port)
    await listener.async_start("127.0.0.1")
    sim.listener_port = listener._transport.get_extra_info("sockname")[1]
    fan = AtombergWifiFan(DEVICE_ID, listener=listener)
    fan.start()
    yield sim, listener, fan
    fan.stop()
    listener.close()
    sim_transport.close()


async def heard(sim, fan):
    sim.broadcast()
    for _ in range(50):
        await asyncio.sleep(0.005)
        if fan.heard:
            return


async def test_broadcast_updates_the_state_and_presence(net):
    sim, _listener, fan = net
    states = []
    fan.add_callback(states.append)
    assert not fan.heard
    await heard(sim, fan)
    assert fan.heard and fan.ip == "127.0.0.1" and fan.series == "R1"
    assert states and states[-1].speed == 4 and not states[-1].power
    assert fan.details.rpm == 240


async def test_heard_expires_after_12_seconds(net, monkeypatch):
    sim, _listener, fan = net
    await heard(sim, fan)
    now = fan.last_heard
    monkeypatch.setattr(wifi, "monotonic", lambda: now + 11.9)
    assert fan.heard
    monkeypatch.setattr(wifi, "monotonic", lambda: now + 12.1)
    assert not fan.heard


async def test_command_confirmed_by_broadcast(net):
    sim, _listener, fan = net
    await heard(sim, fan)
    await fan.set_power(True)
    assert sim.received == [{"power": True}]
    assert fan.state.power and fan.exchange_ok is True


async def test_command_confirmed_by_the_read(net):
    sim, _listener, fan = net
    await heard(sim, fan)
    sim.confirm = False  # the confirmation is lost; the fan acted
    await fan.set_speed(2)
    assert sim.received == [{"speed": 2}, {"read": 1}]  # never resent
    assert fan.state.speed == 2


async def test_read_showing_no_change_is_not_confirmed(net):
    sim, _listener, fan = net
    await heard(sim, fan)
    sim.confirm = False
    sim.apply = False  # the command was lost
    with pytest.raises(CommandNotConfirmed):
        await fan.set_power(True)
    assert sim.received == [{"power": True}, {"read": 1}]
    assert fan.exchange_ok is False


async def test_no_reply_at_all_is_not_confirmed(net):
    sim, _listener, fan = net
    await heard(sim, fan)
    sim.confirm = False
    sim.answer_reads = False
    with pytest.raises(CommandNotConfirmed):
        await fan.set_led(True)
    assert sim.received == [{"led": True}, {"read": 1}]


async def test_extras_are_confirmed_by_any_state_broadcast(net):
    sim, _listener, fan = net
    await heard(sim, fan)
    await fan.set_buzzer(True)
    assert fan.extras["buzzer"] is True


async def test_not_heard_sends_nothing(net):
    sim, _listener, fan = net
    with pytest.raises(NotConnected):
        await fan.set_power(True)
    assert sim.received == []


async def test_read(net):
    sim, _listener, fan = net
    await heard(sim, fan)
    fan.last_read = None
    st = await fan.async_refresh()
    assert st.speed == 4 and fan.last_read is not None
    assert sim.received[-1] == {"read": 1}


async def test_read_without_reply_fails(net):
    sim, _listener, fan = net
    await heard(sim, fan)
    sim.answer_reads = False
    with pytest.raises(NotConnected):
        await fan.async_refresh()
    assert fan.exchange_ok is False


async def test_broadcast_counts_as_a_read_at_most_once_a_minute(net, monkeypatch):
    sim, _listener, fan = net
    clock = [1000.0]
    monkeypatch.setattr(wifi, "monotonic", lambda: clock[0])
    await heard(sim, fan)
    assert fan.last_read == 1000.0
    clock[0] = 1030.0
    await heard(sim, fan)
    await asyncio.sleep(0.02)
    assert fan.last_read == 1000.0
    clock[0] = 1061.0
    sim.broadcast()
    await asyncio.sleep(0.02)
    assert fan.last_read == 1061.0


async def test_identify_puts_the_led_back(net):
    sim, _listener, fan = net
    await heard(sim, fan)
    await fan.identify(blinks=2)
    await asyncio.sleep(0.05)  # the last datagrams arrive
    leds = [c["led"] for c in sim.received if "led" in c]
    assert leds == [True, False, True, False, False]


async def test_other_fans_messages_are_not_ours(net):
    sim, _listener, fan = net
    sim.broadcast(state_broadcast(0x14, device_id="0a0b0c0d0e0f"))
    await asyncio.sleep(0.02)
    assert not fan.heard


async def test_scan_lists_fans_heard(net):
    sim, listener, _fan = net
    task = asyncio.ensure_future(wifi.async_scan(listener, 0.1))
    await asyncio.sleep(0.02)
    sim.broadcast(b"0A0B0C0D0E0F_K1")
    sim.broadcast()
    found = await task
    assert set(found) == {DEVICE_ID, "0a0b0c0d0e0f"}
    assert found["0a0b0c0d0e0f"].series == "K1"


async def test_malformed_packets_keep_the_listener_running(net):
    sim, _listener, fan = net
    sim.broadcast(b"\x00\x01garbage")
    await heard(sim, fan)
    assert fan.heard


def test_state_holder_without_listener():
    fan = AtombergWifiFan(DEVICE_ID)
    fan.start()
    assert not fan.heard and not fan.reports_changes
    assert fan.address == "A1:B2:C3:D4:E5:F6"
