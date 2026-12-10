"""Operation-model tests using the fake device (no hardware, no HA)."""
import asyncio

import pytest

from aioatombergfan.device import AtombergFan, CONNECT_TIMEOUT
from aioatombergfan.exceptions import DeviceBusy


async def settle(fan):
    """Wait for commands' confirmations, read-backs and link closes to finish."""
    for _ in range(5):
        tasks = [*fan._command_tasks, fan._read_back, fan._disconnect_task]
        await asyncio.gather(*[t for t in tasks if t is not None], return_exceptions=True)
        await asyncio.sleep(0)


async def test_command_connects_and_writes_without_subscribing(fake_fan):
    fan, client = fake_fan
    await fan.set_speed(3)
    assert client.writes == [b'{"speed":3}']
    assert client.notify_handler is None  # connect-on-demand never subscribes


async def test_persistent_subscribes_once_through_a_proxy(make_fan):
    fan, client = make_fan(persistent=True, proxy=True)
    await fan.set_speed(3)
    await fan.set_led(True)
    assert client.proxy_api.notify_starts == [0x10]  # once, on the state characteristic
    # notification from the fake fan updated live state
    assert fan.state is not None and fan.state.speed == 3 and fan.state.power
    await fan.async_shutdown()


async def test_persistent_without_a_proxy_never_subscribes(make_fan):
    fan, client = make_fan(persistent=True)
    await fan.set_speed(3)
    assert fan.connected
    assert client.notify_handler is None  # nothing that needs a CCCD write
    await fan.async_shutdown()


async def test_proxy_switches_off_service_changed_on_connect(make_fan):
    fan, client = make_fan(proxy=True)
    await fan.set_speed(3)
    assert client.proxy_api.descriptor_writes == [(0x05, b"\x00\x00")]
    assert client.service_changed_cccd == b"\x00\x00"


async def test_service_changed_is_reported_before_and_after_the_switch_off(make_fan):
    fan, client = make_fan(proxy=True)
    seen: list[list[str] | None] = []
    fan.add_subscriptions_callback(lambda: seen.append(fan.subscriptions))
    await fan.set_speed(3)
    assert seen == [["Service Changed (ind)"], []]
    assert fan.subscriptions == []


async def test_failed_read_back_leaves_the_subscriptions_unknown(make_fan):
    fan, client = make_fan(proxy=True)
    seen: list[list[str] | None] = []
    fan.add_subscriptions_callback(lambda: seen.append(fan.subscriptions))
    real_read = client.read_gatt_descriptor

    async def fail_after_switch_off(desc):
        if client.proxy_api.descriptor_writes:
            raise TimeoutError
        return await real_read(desc)

    client.read_gatt_descriptor = fail_after_switch_off
    await fan.set_speed(3)
    assert client.service_changed_cccd == b"\x00\x00"  # the switch-off went through
    assert seen == [["Service Changed (ind)"], None]


async def test_slow_read_back_does_not_fail_the_switch_off(make_fan, monkeypatch, caplog):
    from aioatombergfan import device as devmod

    monkeypatch.setattr(devmod, "SERVICE_CHANGED_OFF_TIMEOUT", 0.2)
    monkeypatch.setattr(devmod, "CCCD_READ_BACK_TIMEOUT", 0.05)
    fan, client = make_fan(proxy=True)
    seen: list[list[str] | None] = []
    fan.add_subscriptions_callback(lambda: seen.append(fan.subscriptions))
    real_read = client.read_gatt_descriptor

    async def slow_after_switch_off(desc):
        if client.proxy_api.descriptor_writes:
            await asyncio.sleep(0.15)  # within the switch-off's limit, past the read-back's
        return await real_read(desc)

    client.read_gatt_descriptor = slow_after_switch_off
    await fan.set_speed(3)
    assert client.service_changed_cccd == b"\x00\x00"
    assert "could not switch off" not in caplog.text
    assert seen == [["Service Changed (ind)"], None]


async def test_subscriptions_found_on_during_a_link_are_switched_off(make_fan, caplog):
    fan, client = make_fan(persistent=True, proxy=True)
    await fan.async_refresh()
    assert fan.subscriptions == []
    client.service_changed_cccd = b"\x02\x00"  # switched on again during the link
    client.proxy_api.descriptor_writes.clear()
    seen: list[list[str] | None] = []
    fan.add_subscriptions_callback(lambda: seen.append(fan.subscriptions))
    await fan.async_refresh()
    assert seen == [["Service Changed (ind)"], []]  # found on, then read back off
    assert client.proxy_api.descriptor_writes == [(0x05, b"\x00\x00")]
    assert "subscriptions found on during the link: Service Changed (ind); switching off" in caplog.text
    await fan.async_shutdown()


async def test_failed_switch_off_during_a_link_does_not_fail_the_read(make_fan, caplog):
    fan, client = make_fan(persistent=True, proxy=True)
    await fan.async_refresh()
    client.service_changed_cccd = b"\x02\x00"

    async def _broken_write(*_args):
        raise TimeoutError

    client.proxy_api.bluetooth_gatt_write_descriptor = _broken_write
    st = await fan.async_refresh()
    assert st is not None and fan.exchange_ok is True
    assert fan.subscriptions is None
    assert "could not switch off the subscriptions" in caplog.text
    await fan.async_shutdown()


async def test_nothing_is_switched_off_during_a_link_when_all_are_off(make_fan, caplog):
    fan, client = make_fan(persistent=True, proxy=True)
    await fan.async_refresh()
    client.proxy_api.descriptor_writes.clear()
    await fan.async_refresh()
    assert client.proxy_api.descriptor_writes == []
    assert "found on during the link" not in caplog.text
    await fan.async_shutdown()


async def test_without_a_proxy_nothing_is_switched_off_during_a_link(fake_fan, caplog):
    fan, client = fake_fan
    await fan.async_refresh()
    assert fan.subscriptions == ["Service Changed (ind)"]
    assert client.service_changed_cccd == b"\x02\x00"
    assert "found on during the link" not in caplog.text


async def test_proxy_leaves_service_changed_alone_when_already_off(make_fan):
    fan, client = make_fan(proxy=True)
    client.service_changed_cccd = b"\x00\x00"
    seen: list[list[str] | None] = []
    fan.add_subscriptions_callback(lambda: seen.append(fan.subscriptions))
    await fan.set_speed(3)
    assert client.proxy_api.descriptor_writes == []
    assert seen == [[]]  # one reading, nothing to switch off


async def test_failed_service_changed_switch_off_only_warns(make_fan, caplog):
    fan, client = make_fan(proxy=True)

    async def _broken_write(*_args):
        raise TimeoutError

    client.proxy_api.bluetooth_gatt_write_descriptor = _broken_write
    await fan.set_speed(3)
    assert client.writes == [b'{"speed":3}']  # the command still went through
    assert "could not switch off Service Changed" in caplog.text


async def test_without_a_proxy_service_changed_is_not_touched(fake_fan):
    fan, client = fake_fan
    await fan.set_speed(3)
    assert client.service_changed_cccd == b"\x02\x00"


class UnknownBackend:
    """A remote backend without the ESPHome proxy internals."""


async def test_unusable_proxy_is_reported_once(make_fan, caplog):
    fan, client = make_fan(persistent=True)
    client._backend = UnknownBackend()
    await fan.set_speed(3)
    await fan.async_disconnect()
    await fan.set_speed(4)
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "UnknownBackend" in errors[0].getMessage()
    assert client.service_changed_cccd == b"\x02\x00"  # handled like an adapter
    assert client.notify_handler is None
    await fan.async_shutdown()


async def test_local_adapter_is_not_reported(make_fan, caplog):
    fan, client = make_fan(persistent=True)
    client._backend = type("BleakClientBlueZDBus", (), {"__module__": "bleak.backends.bluezdbus.client"})()
    await fan.set_speed(3)
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    await fan.async_shutdown()


async def test_link_closes_once_the_command_is_confirmed(fake_fan):
    fan, client = fake_fan
    await fan.set_power(True)
    await settle(fan)
    assert not fan.connected and not client.is_connected


async def test_link_closes_right_after_a_read(fake_fan):
    fan, client = fake_fan
    await fan.async_refresh()
    await settle(fan)
    assert not client.is_connected


async def test_a_waiting_command_keeps_the_link_open(fake_fan):
    fan, client = fake_fan
    connects = 0
    real_connect = client.connect

    async def _counting():
        nonlocal connects
        connects += 1
        await real_connect()

    client.connect = _counting
    async with fan._command_queue(None):  # hold the queue while presses arrive
        presses = [asyncio.ensure_future(fan.set_led(True)), asyncio.ensure_future(fan.set_speed(2))]
        await asyncio.sleep(0)
    await asyncio.gather(*presses)
    await settle(fan)
    assert connects == 1  # the second press used the first one's link
    assert not client.is_connected  # then it closed


async def test_one_operation_at_a_time_user_deadline(fake_fan, monkeypatch):
    """A user request that can't get its turn in time fails with DeviceBusy."""
    fan, client = fake_fan
    from aioatombergfan import device as devmod

    started = asyncio.Event()

    async def _slow_connect(dev, on_disconnect):
        started.set()
        await asyncio.sleep(1.0)
        client._cb = on_disconnect
        await client.connect()
        return client

    monkeypatch.setattr(devmod, "_raw_connect", _slow_connect)
    monkeypatch.setattr(devmod, "CONNECT_TIMEOUT", 0.1)

    first = asyncio.ensure_future(fan.async_refresh())  # background: waits the whole attempt
    await started.wait()
    with pytest.raises(DeviceBusy):
        await fan.set_speed(2)  # user request, can't get a turn in 0.1s
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first


async def test_user_deadline_covers_the_connect_and_a_late_link_is_closed(fake_fan, monkeypatch):
    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    fan, client = fake_fan
    connected = asyncio.Event()

    async def _slow_connect(dev, on_disconnect):
        await asyncio.sleep(0.2)
        client._cb = on_disconnect
        await client.connect()
        connected.set()
        return client

    monkeypatch.setattr(devmod, "_raw_connect", _slow_connect)
    monkeypatch.setattr(devmod, "CONNECT_TIMEOUT", 0.05)
    with pytest.raises(NotConnected, match="no connection within"):
        await fan.set_power(True)
    await connected.wait()  # the attempt carried on (not cut short)...
    await asyncio.sleep(0.01)
    assert not client.is_connected  # ...and its late link was closed
    assert client.writes == []


async def test_user_request_joins_a_background_attempt(fake_fan, monkeypatch):
    from aioatombergfan import device as devmod

    fan, client = fake_fan
    attempts = 0

    async def _slow_connect(dev, on_disconnect):
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0.05)
        client._cb = on_disconnect
        await client.connect()
        return client

    monkeypatch.setattr(devmod, "_raw_connect", _slow_connect)
    background = asyncio.ensure_future(fan.async_refresh())
    await asyncio.sleep(0.01)
    await fan.set_speed(3)
    await background
    assert attempts == 1


async def test_one_attempt_per_connection(monkeypatch):
    from aioatombergfan import device as devmod

    seen = {}

    async def _establish(*args, **kwargs):
        seen.update(kwargs)
        raise devmod.BleakError("nope")

    monkeypatch.setattr(devmod, "establish_connection", _establish)
    with pytest.raises(devmod.BleakError):
        await devmod._raw_connect(type("D", (), {"address": "x"})(), lambda c: None)
    assert seen["max_attempts"] == 1


async def test_failure_after_connecting_closes_the_link(make_fan):
    from aioatombergfan.device import BleakError, NotConnected

    fan, client = make_fan(persistent=True, proxy=True)

    async def _dropped(*_args):
        client.is_connected = False  # the link went down during setup
        raise BleakError("notify failed")

    client.proxy_api.bluetooth_gatt_start_notify = _dropped
    with pytest.raises(NotConnected):
        await fan.set_power(True)
    assert not client.is_connected and not fan.connected


async def test_idle_disconnect_never_overlaps_a_new_operation(fake_fan, monkeypatch):
    """An operation arriving while the idle disconnect runs waits for it,
    then connects afresh: connect and disconnect never overlap."""
    fan, client = fake_fan
    events: list[str] = []
    gate = asyncio.Event()
    real_disconnect = client.disconnect

    async def _slow_disconnect():
        events.append("disconnect start")
        await gate.wait()
        await real_disconnect()
        events.append("disconnect end")

    client.disconnect = _slow_disconnect
    real_connect = client.connect

    async def _connect():
        events.append("connect")
        await real_connect()

    client.connect = _connect
    await fan.set_power(True)
    await asyncio.sleep(0.03)  # confirmed (read back), then the close starts
    assert events[-1] == "disconnect start"
    op = asyncio.ensure_future(fan.set_led(True))
    await asyncio.sleep(0.02)
    assert events[-1] == "disconnect start"  # the new operation waits
    gate.set()
    await op
    assert events[-3:] == ["disconnect start", "disconnect end", "connect"]


async def test_stuck_warning_after_three_failures_while_heard(fake_fan, monkeypatch, caplog):
    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    fan, _client = fake_fan
    fan._heard_recently = lambda: "esp32-proxy"

    async def _fail(dev, on_disconnect):
        raise devmod.BleakError("timeout")

    monkeypatch.setattr(devmod, "_raw_connect", _fail)
    for _ in range(3):
        with pytest.raises(NotConnected):
            await fan.async_refresh()
    assert "can't be connected to (3 attempts in a row) through esp32-proxy" in caplog.text


async def test_no_stuck_warning_when_not_heard(fake_fan, monkeypatch, caplog):
    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    fan, _client = fake_fan
    fan._heard_recently = lambda: None

    async def _fail(dev, on_disconnect):
        raise devmod.BleakError("timeout")

    monkeypatch.setattr(devmod, "_raw_connect", _fail)
    for _ in range(4):
        with pytest.raises(NotConnected):
            await fan.async_refresh()
    assert "can't be connected" not in caplog.text


async def test_background_read_gives_way_to_a_waiting_user(fake_fan):
    from aioatombergfan.const import CMD_CHAR

    fan, client = fake_fan
    await fan.set_power(True)  # connect
    await settle(fan)  # its read-back
    client.reads.clear()
    async with fan._command_queue(None):  # hold the queue
        background = asyncio.ensure_future(fan.async_refresh())
        await asyncio.sleep(0)
        user = asyncio.ensure_future(fan.set_speed(2))
        await asyncio.sleep(0)
    await background
    await user
    await settle(fan)
    # The background read gave way; the only read is the command's read-back.
    assert client.reads.count(CMD_CHAR) == 1
    assert client.writes[-1] == b'{"speed":2}'


async def test_shutdown_disconnects(fake_fan):
    fan, client = fake_fan
    await fan.set_power(True)
    fan.persistent = True
    await fan.async_shutdown()
    assert not client.is_connected


async def test_persistent_keeps_link(make_fan):
    fan, _client = make_fan(persistent=True)
    await fan.set_power(True)
    await asyncio.sleep(0.12)
    assert fan.connected  # persistent: no idle disconnect
    await fan.async_disconnect()
    assert not fan.connected


async def test_refresh_keeps_timer(fake_fan):
    """A refresh reads the 4-byte state, which carries the timer."""
    from aioatombergfan.const import CMD_CHAR, STATE_CHAR

    fan, client = fake_fan
    st = await fan.async_refresh()
    assert st is not None and st.timer_hours == 3 and st.speed == 4 and st.power
    assert client.reads == [STATE_CHAR, CMD_CHAR]
    assert fan.details is not None and fan.details.rpm == 240


async def test_refresh_reads_the_subscriptions(make_fan):
    """A full read lists the CCCDs that are on; read only, nothing written."""
    fan, client = make_fan()  # no proxy: Service Changed stays as the stack set it
    await fan.async_refresh()
    assert fan.subscriptions == ["Service Changed (ind)"]

    fan, client = make_fan(proxy=True)  # switched off right after connecting
    await fan.async_refresh()
    assert fan.subscriptions == []
    assert client.proxy_api.descriptor_writes == [(0x05, b"\x00\x00")]  # only the switch-off


async def test_failed_subscription_read_leaves_them_unknown(fake_fan, monkeypatch):
    fan, client = fake_fan

    async def fail(_desc):
        raise TimeoutError

    monkeypatch.setattr(client, "read_gatt_descriptor", fail)
    st = await fan.async_refresh()
    assert st is not None  # the state read itself still succeeds
    assert fan.subscriptions is None


def test_subscription_labels():
    from aioatombergfan.const import CMD_CHAR
    from aioatombergfan.device import SERVICE_CHANGED_UUID, _subscription_label

    assert _subscription_label(SERVICE_CHANGED_UUID, 4, b"\x00\x00") is None
    assert _subscription_label(SERVICE_CHANGED_UUID, 4, b"\x02\x00") == "Service Changed (ind)"
    assert _subscription_label(CMD_CHAR, 0x10, b"\x01\x00") == "State"
    assert _subscription_label("0000abcd-0000-1000-8000-00805f9b34fb", 0x2A, b"\x03\x00") == (
        "0x002A (notify, ind)"
    )


async def test_refresh_learns_series(make_fan):
    from aioatombergfan.const import CMD_CHAR, STATE_CHAR

    fan, client = make_fan(series=None)
    st = await fan.async_refresh()
    assert fan.series == "R1" and st is not None and st.series == "R1"
    assert client.reads == [STATE_CHAR, CMD_CHAR]


async def test_identify_blinks_and_restores_the_led(fake_fan, monkeypatch):
    from aioatombergfan import device as devmod

    monkeypatch.setattr(devmod, "IDENTIFY_INTERVAL", 0.0)
    fan, client = fake_fan
    await fan.identify(blinks=2)
    # state read says LED off: on, off, on, off
    assert client.writes == [b'{"led":true}', b'{"led":false}'] * 2


async def test_link_callback_follows_the_link(fake_fan):
    fan, _client = fake_fan
    seen: list[bool] = []
    fan.add_link_callback(seen.append)
    await fan.set_power(True)
    await asyncio.sleep(0.12)  # idle disconnect
    assert seen == [True, False]


async def test_failed_exchange_closes_the_link_and_the_next_reconnects(fake_fan):
    from aioatombergfan.device import BleakError

    fan, client = fake_fan
    connects = 0
    real_connect = client.connect

    async def _counting_connect():
        nonlocal connects
        connects += 1
        await real_connect()

    client.connect = _counting_connect
    real_read = client.read_gatt_char

    async def _stuck_read(uuid):
        raise BleakError("read timed out")

    client.read_gatt_char = _stuck_read
    with pytest.raises(BleakError):
        await fan.async_refresh()
    assert not client.is_connected and not fan.connected  # closed at once, not left idle

    client.read_gatt_char = real_read
    await fan.async_refresh()
    assert connects == 2  # a fresh link


async def test_bad_value_never_touches_the_link(fake_fan):
    fan, client = fake_fan
    with pytest.raises(ValueError):
        await fan.set_speed(7)
    assert not client.is_connected and client.writes == []


async def test_last_read_follows_successful_reads(fake_fan, monkeypatch):
    from aioatombergfan import device as devmod

    monkeypatch.setattr(devmod, "monotonic", lambda: 123.0)
    fan, _client = fake_fan
    assert fan.last_read is None
    await fan.set_power(True)
    assert fan.last_read is None  # a command alone isn't a read
    await fan.async_refresh(user=True)
    assert fan.last_read == 123.0


# ---- reconnect gap ---------------------------------------------------------

def _record_link_times(client):
    """Wrap the fake client so each connect start and disconnect end is timed."""
    import time

    times = {"up": [], "down": []}
    real_connect, real_disconnect = client.connect, client.disconnect

    async def _connect():
        times["up"].append(time.monotonic())
        await real_connect()

    async def _disconnect():
        await real_disconnect()
        times["down"].append(time.monotonic())

    client.connect, client.disconnect = _connect, _disconnect
    return times


GAP = 0.2


async def test_gap_after_idle_disconnect_and_user_command_still_completes(fake_fan, monkeypatch):
    from aioatombergfan import device as devmod

    monkeypatch.setattr(devmod, "RECONNECT_GAP", GAP)
    fan, client = fake_fan
    times = _record_link_times(client)
    await fan.set_power(True)
    await asyncio.sleep(0.08)  # idle disconnect (0.05)
    assert not fan.connected
    await fan.set_led(True)  # a user command inside the gap waits it out, then succeeds
    assert times["up"][1] - times["down"][0] >= GAP - 0.01
    assert client.writes[-1] == b'{"led":true}'


async def test_gap_after_an_unexpected_drop(make_fan, monkeypatch):
    from aioatombergfan import device as devmod

    fan, client = make_fan(persistent=True)
    monkeypatch.setattr(devmod, "RECONNECT_GAP", GAP)
    times = _record_link_times(client)
    await fan.set_power(True)
    await client.disconnect()  # the fan or proxy drops the link
    await fan.set_led(True)
    assert times["up"][1] - times["down"][0] >= GAP - 0.01
    await fan.async_shutdown()


async def test_gap_after_a_failed_attempt(fake_fan, monkeypatch):
    import time

    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    monkeypatch.setattr(devmod, "RECONNECT_GAP", GAP)
    fan, client = fake_fan
    real = devmod._raw_connect
    starts = []

    async def _failing(dev, cb):
        starts.append(time.monotonic())
        if len(starts) == 1:
            raise devmod.BleakError("timeout")
        return await real(dev, cb)

    monkeypatch.setattr(devmod, "_raw_connect", _failing)
    with pytest.raises(NotConnected):
        await fan.async_refresh()
    await fan.async_refresh()
    assert starts[1] - starts[0] >= GAP - 0.01


async def test_gap_after_closing_a_late_link(fake_fan, monkeypatch):
    import time

    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    monkeypatch.setattr(devmod, "RECONNECT_GAP", GAP)
    monkeypatch.setattr(devmod, "CONNECT_TIMEOUT", 0.05)
    fan, client = fake_fan
    times = _record_link_times(client)
    real = devmod._raw_connect
    slow = [True]

    async def _maybe_slow(dev, cb):
        if slow[0]:
            slow[0] = False
            await asyncio.sleep(0.1)
        return await real(dev, cb)

    monkeypatch.setattr(devmod, "_raw_connect", _maybe_slow)
    with pytest.raises(NotConnected):
        await fan.set_power(True)  # gives up before the link comes up
    await asyncio.sleep(0.1)  # the late link comes up and is closed
    assert len(times["down"]) == 1
    monkeypatch.setattr(devmod, "CONNECT_TIMEOUT", 5.0)
    await fan.set_power(True)
    assert times["up"][1] - times["down"][0] >= GAP - 0.01


async def test_gap_is_shared_by_every_object_for_the_same_fan(make_fan, monkeypatch):
    from aioatombergfan import device as devmod

    fan, client = make_fan()
    monkeypatch.setattr(devmod, "RECONNECT_GAP", GAP)
    times = _record_link_times(client)
    await fan.set_power(True)
    await fan.async_disconnect()  # e.g. the setup flow's own connection closes
    other = devmod.AtombergFan(type(fan._device)(), "R1")  # e.g. the integration's
    await other.set_led(True)
    assert times["up"][1] - times["down"][0] >= GAP - 0.01
    await other.async_shutdown()


async def test_other_fans_do_not_wait(make_fan, monkeypatch):
    import time

    from aioatombergfan import device as devmod

    fan, _client = make_fan()
    monkeypatch.setattr(devmod, "RECONNECT_GAP", 5.0)
    await fan.set_power(True)
    await fan.async_disconnect()
    other = devmod.AtombergFan(type(fan._device)(address="34:CD:B0:00:00:02"), "R1")
    started = time.monotonic()
    await other.set_led(True)
    assert time.monotonic() - started < 1.0
    await other.async_shutdown()


# ---- aer-style limits, read-back and exchange status -------------------------

async def test_unacknowledged_command_fails_closes_the_link_and_reads_back(fake_fan, monkeypatch):
    from aioatombergfan import device as devmod
    from aioatombergfan.const import CMD_CHAR
    from aioatombergfan.exceptions import CommandNotConfirmed

    monkeypatch.setattr(devmod, "ACK_TIMEOUT", 0.05)
    fan, client = fake_fan

    async def _no_response(_uuid, data, response=True):
        await asyncio.sleep(1)

    client.write_gatt_char = _no_response
    with pytest.raises(CommandNotConfirmed):
        await fan.set_led(True)
    assert not fan.connected and fan.exchange_ok is False
    assert fan.state is None or fan.state.led is False  # not applied without an ack
    await settle(fan)  # read back anyway: it may have acted
    assert CMD_CHAR in client.reads and fan.exchange_ok is True


async def test_acknowledged_command_shows_at_once_then_read_back_corrects(fake_fan):
    from aioatombergfan.const import CMD_CHAR, STATE_CHAR

    fan, client = fake_fan
    await fan.async_refresh()  # LED off (fake state 14000300)
    await settle(fan)
    client.reads.clear()
    await fan.set_led(True)
    assert fan.state.led is True  # shown on the acknowledgement
    assert client.reads == []  # the press didn't wait for the read-back
    await settle(fan)
    assert fan.state.led is False  # the fake fan didn't really change: corrected
    assert client.reads == [CMD_CHAR]  # the 4-byte state only
    assert STATE_CHAR not in client.reads


async def test_proxy_notification_confirms_the_command(make_fan):
    fan, client = make_fan(proxy=True)
    await fan.set_speed(3)  # the fake fan notifies 13000000 (on, speed 3) before the ack
    await settle(fan)
    assert client.reads == []  # confirmed by the notification: no read-back
    assert fan.state.speed == 3


async def test_proxy_without_a_matching_notification_reads_back(make_fan):
    from aioatombergfan.const import CMD_CHAR

    fan, client = make_fan(proxy=True)
    await fan.set_led(True)  # the fake fan's notification shows the LED off
    await settle(fan)
    assert client.reads == [CMD_CHAR]  # read back after NOTIFY_WAIT
    assert fan.state.led is False


async def test_adapter_always_reads_back_the_4_byte_state(fake_fan):
    from aioatombergfan.const import CMD_CHAR

    fan, client = fake_fan
    await fan.set_speed(3)
    await settle(fan)
    assert client.reads == [CMD_CHAR]


async def test_a_waiting_command_confirms_instead(fake_fan):
    from aioatombergfan.const import CMD_CHAR

    fan, client = fake_fan
    async with fan._command_queue(None):  # hold the queue while presses arrive
        presses = [
            asyncio.ensure_future(fan.set_led(True)),
            asyncio.ensure_future(fan.set_sleep(True)),
            asyncio.ensure_future(fan.set_speed(3)),
        ]
        await asyncio.sleep(0)
    await asyncio.gather(*presses)
    await settle(fan)
    assert client.reads.count(CMD_CHAR) == 1  # only the last press read back


async def test_read_without_reply_fails_within_the_limit(fake_fan, monkeypatch):
    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    monkeypatch.setattr(devmod, "READ_TIMEOUT", 0.05)
    fan, client = fake_fan

    async def _stuck(_uuid):
        await asyncio.sleep(1)

    client.read_gatt_char = _stuck
    with pytest.raises(NotConnected, match="no reply"):
        await fan.async_refresh(user=True)
    assert not fan.connected and fan.exchange_ok is False


async def test_presses_queued_before_a_failed_connect_fail_at_once(fake_fan, monkeypatch):
    import time

    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    fan, _client = fake_fan

    async def _slow_fail(dev, cb):
        await asyncio.sleep(0.2)
        raise devmod.BleakError("timeout")

    monkeypatch.setattr(devmod, "_raw_connect", _slow_fail)
    first = asyncio.ensure_future(fan.set_led(True))
    await asyncio.sleep(0.01)
    second = asyncio.ensure_future(fan.set_sleep(True))  # queued behind the first
    with pytest.raises(NotConnected):
        await first
    started = time.monotonic()
    with pytest.raises(NotConnected, match="earlier request"):
        await second
    assert time.monotonic() - started < 0.1  # not its own 5 s


async def test_update_status_shares_a_read_in_progress(fake_fan):
    from aioatombergfan.const import CMD_CHAR

    fan, client = fake_fan
    first = asyncio.ensure_future(fan.async_refresh())
    await asyncio.sleep(0)
    second = await fan.async_refresh(user=True)
    assert second is await first
    assert client.reads.count(CMD_CHAR) == 1


async def test_identify_puts_the_led_back_when_cancelled(fake_fan, monkeypatch):
    from aioatombergfan import device as devmod

    monkeypatch.setattr(devmod, "IDENTIFY_INTERVAL", 0.2)
    fan, client = fake_fan
    task = asyncio.ensure_future(fan.identify())
    await asyncio.sleep(0.05)  # mid-blink: LED on
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.01)
    assert client.writes[-1] == b'{"led":false}'  # put back


async def test_identify_restore_failure_is_only_logged(fake_fan, monkeypatch, caplog):
    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import CommandNotConfirmed

    monkeypatch.setattr(devmod, "ACK_TIMEOUT", 0.05)
    fan, client = fake_fan
    real = client.write_gatt_char
    writes = 0

    async def _second_write_hangs(uuid, data, response=True):
        nonlocal writes
        writes += 1
        if writes >= 2:
            await asyncio.sleep(1)
        await real(uuid, data, response)

    client.write_gatt_char = _second_write_hangs
    with pytest.raises(CommandNotConfirmed):  # the reason identify ended
        await fan.identify()
    assert "could not put the LEDs back" in caplog.text


async def test_exchange_ok_follows_the_last_exchange(fake_fan, monkeypatch):
    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    fan, _client = fake_fan
    seen = []
    fan.add_exchange_callback(seen.append)
    await fan.async_refresh()

    async def _fail(dev, cb):
        raise devmod.BleakError("timeout")

    await asyncio.sleep(0.08)  # idle disconnect
    real = devmod._raw_connect
    monkeypatch.setattr(devmod, "_raw_connect", _fail)
    with pytest.raises(NotConnected):
        await fan.async_refresh()
    monkeypatch.setattr(devmod, "_raw_connect", real)
    await fan.async_refresh()
    assert seen == [True, False, True]


async def test_acknowledged_command_is_not_a_report_from_the_fan(fake_fan):
    fan, _client = fake_fan
    await fan.async_refresh()
    reports, commands = [], []
    fan.add_callback(reports.append)
    fan.add_command_callback(commands.append)
    last_read = fan.last_read
    await fan.set_speed(3)
    assert commands == [{"speed": 3, "power": True, "boost": False}]
    assert reports == []  # not a report: no state callback
    assert (fan.state.speed, fan.state.power, fan.state.led) == (3, True, False)
    assert fan.last_read == last_read
    await settle(fan)
    assert len(reports) == 1  # the read-back is a report
    assert fan.last_read == last_read  # a 4-byte read-back isn't a full read


# ------------------------------------------------- connect limits and setup
async def test_background_read_gives_up_and_cancels_the_attempt(make_fan, monkeypatch):
    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    fan, client = make_fan()
    monkeypatch.setattr(devmod, "BACKGROUND_CONNECT_TIMEOUT", 0.1)
    client.connect_delay = 5.0  # the fan never answers in time
    with pytest.raises(NotConnected, match="attempt cancelled"):
        await fan.async_refresh()
    await asyncio.sleep(0)
    assert fan._link_task.cancelled()  # the connect library's retries stop too
    assert not client.is_connected


async def test_background_limit_leaves_an_attempt_a_user_joined(make_fan, monkeypatch):
    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    fan, client = make_fan()
    monkeypatch.setattr(devmod, "BACKGROUND_CONNECT_TIMEOUT", 0.1)
    client.connect_delay = 0.3
    read = asyncio.ensure_future(fan.async_refresh())
    await asyncio.sleep(0.05)
    press = asyncio.ensure_future(fan.set_speed(3))  # joins the attempt in progress
    with pytest.raises(NotConnected):
        await read
    assert not fan._link_task.cancelled()
    await press  # the press got the link the read started
    assert client.writes == [b'{"speed":3}']


async def test_a_user_limit_never_cancels_the_attempt(make_fan, monkeypatch):
    from aioatombergfan import device as devmod
    from aioatombergfan.exceptions import NotConnected

    fan, client = make_fan(proxy=True)
    monkeypatch.setattr(devmod, "CONNECT_TIMEOUT", 0.1)
    client.connect_delay = 0.2
    with pytest.raises(NotConnected):
        await fan.set_speed(3)
    assert not fan._link_task.cancelled()
    await asyncio.sleep(0.3)  # the late link comes up, is set up, then closed
    assert client.proxy_api.descriptor_writes == [(0x05, b"\x00\x00")]
    assert not client.is_connected and client.writes == []


async def test_forwarding_counts_against_the_connect_limit(make_fan, monkeypatch):
    from aioatombergfan import device as devmod
    from aioatombergfan.const import CMD_CHAR

    fan, client = make_fan(proxy=True)
    monkeypatch.setattr(devmod, "CONNECT_TIMEOUT", 0.3)
    client.proxy_api.notify_delay = 5.0  # the proxy never answers
    await fan.set_speed(3)  # still sent, on time
    assert client.proxy_api.notify_timeouts[0] <= 0.3  # what was left, not FORWARD_TIMEOUT
    await settle(fan)
    assert client.reads == [CMD_CHAR]  # confirmed by reading back instead


async def test_forwarding_gets_its_own_limit(make_fan):
    from aioatombergfan import device as devmod

    fan, client = make_fan(proxy=True, persistent=True)
    await fan.async_refresh()  # background: plenty of time left
    assert client.proxy_api.notify_timeouts == [devmod.FORWARD_TIMEOUT]
    await fan.async_shutdown()


async def test_failed_forwarding_is_asked_again_next_time(make_fan, monkeypatch, caplog):
    from aioatombergfan import device as devmod

    fan, client = make_fan(proxy=True, persistent=True)
    monkeypatch.setattr(devmod, "FORWARD_TIMEOUT", 0.05)
    client.proxy_api.notify_delay = 5.0  # the proxy never answers
    await fan.set_speed(3)  # still sent
    await settle(fan)
    assert "didn't start forwarding notifications" in caplog.text
    assert fan.connected and not fan._forwarding
    client.proxy_api.notify_delay = 0.0
    await fan.set_led(True)  # the same link: asks again
    assert fan._forwarding
    await fan.async_shutdown()


async def test_light_with_brightness_and_colour_sends_led_first(fake_fan):
    fan, client = fake_fan
    await fan.async_refresh()  # LED off
    client.writes.clear()
    await fan.set_light(brightness=40, light_mode="warm")
    assert client.writes == [b'{"led":true}', b'{"brightness":40}', b'{"light_mode":"warm"}']
    assert fan.state.led and fan.state.brightness == 40 and fan.state.light_mode == "warm"
    await settle(fan)


async def test_light_already_on_sends_only_the_setting(fake_fan):
    fan, client = fake_fan
    await fan.async_refresh()
    fan.state.led = True
    client.writes.clear()
    await fan.set_light(brightness=70)
    assert client.writes == [b'{"brightness":70}']
    client.writes.clear()
    await fan.set_light()
    assert client.writes == [b'{"led":true}']
    await settle(fan)


async def test_extras_are_kept_as_sent(fake_fan):
    fan, client = fake_fan
    await fan.async_refresh()
    seen = []
    fan.add_command_callback(seen.append)
    await fan.set_reverse(True)
    await fan.set_breeze_mode(2)
    await fan.start_sweep()
    assert client.writes[-3:] == [b'{"rev_mode":true}', b'{"breeze_mode":2}', b'{"sweep":true}']
    assert fan.extras == {"reverse": True, "breeze_mode": 2}
    assert seen[:2] == [{"reverse": True}, {"breeze_mode": 2}]
    await settle(fan)


async def relaxed(fan):
    """Wait for the command's confirmation, then the interval request."""
    await settle(fan)
    if fan._relax_task is not None:
        await fan._relax_task


def _record_params(client, fail=False):
    calls = []

    async def set_connection_params(*params):
        calls.append(params)
        if fail:
            raise RuntimeError("not supported")

    client.set_connection_params = set_connection_params
    return calls


async def test_persistent_link_asks_once_for_a_slower_interval(make_fan):
    fan, client = make_fan(persistent=True, proxy=True)
    calls = _record_params(client)
    await fan.set_speed(3)
    await relaxed(fan)
    assert calls == [(53, 53, 0, 800)]  # 66.25 ms, latency 0, 8 s
    await fan.set_led(True)
    await relaxed(fan)
    assert len(calls) == 1  # once per link
    await fan.async_shutdown()


async def test_a_new_persistent_link_asks_again(make_fan):
    fan, client = make_fan(persistent=True)
    calls = _record_params(client)
    await fan.set_speed(3)
    await relaxed(fan)
    await fan.async_disconnect()
    await fan.set_speed(4)
    await relaxed(fan)
    assert len(calls) == 2
    await fan.async_shutdown()


async def test_on_demand_links_keep_their_interval(fake_fan):
    fan, client = fake_fan
    calls = _record_params(client)
    await fan.set_speed(3)
    await settle(fan)
    assert calls == [] and fan._relax_task is None


async def test_failed_interval_request_leaves_the_link_up(make_fan, caplog):
    fan, client = make_fan(persistent=True)
    _record_params(client, fail=True)
    with caplog.at_level("DEBUG", logger="aioatombergfan.device"):
        await fan.set_speed(3)
        await relaxed(fan)
    assert fan.connected
    assert "setting connection parameters failed" in caplog.text
    await fan.async_shutdown()
