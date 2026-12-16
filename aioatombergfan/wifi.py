"""Local Wi-Fi control: UDP commands and the fan's state broadcasts.

A fan on Wi-Fi:

* takes the same JSON commands as over Bluetooth, sent to its IP address on
  UDP port ``COMMAND_PORT`` (5600), with no acknowledgement;
* broadcasts on UDP port ``BROADCAST_PORT`` (5625): a presence beacon
  ``<device_id>_<series>``, and hex-encoded JSON with ``device_id`` and
  ``state_string`` (the same string a Bluetooth read returns). A relay may
  put a ``PROXY TCP4 <source> ...`` line in front of a message.

``device_id`` is the fan's Wi-Fi MAC address; it is also part of the fan's
Bluetooth name, so both routes identify the same fan.

One ``WifiListener`` serves every fan: it binds port 5625 (with port reuse,
as other integrations bind it too), hands each message to the fan with that
device_id, and sends commands. ``AtombergWifiFan`` has the same command and
read methods as the Bluetooth ``AtombergFan``:

* a command is confirmed by a broadcast showing the change within
  ``CONFIRM_TIMEOUT``; if none arrives, one ``{"read":1}`` is sent and the
  state broadcast waited for ``READ_BACK_TIMEOUT`` more. A command is never
  resent, so a lost confirmation can't apply it twice.
* a read sends ``{"read":1}`` and waits up to ``READ_TIMEOUT`` for the state.
* the fan is heard while a broadcast arrived within ``HEARD_FOR``.

Wi-Fi messages are decoded by ``decode_wifi_state`` and commands built by
``encode_wifi_command``: today they hand on to the Bluetooth decoder and
command builder; a future fan whose Wi-Fi messages differ changes only those.
"""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Callable
from dataclasses import dataclass, replace
from logging import getLogger
from time import monotonic

from . import commands
from .exceptions import CommandNotConfirmed, NotConnected
from .state import FanDetails, FanState, decode_details, decode_state_string

_LOGGER = getLogger(__name__)

COMMAND_PORT = 5600
BROADCAST_PORT = 5625
HEARD_FOR = 12.0  # seconds: heard while a broadcast arrived within this
CONFIRM_TIMEOUT = 2.0  # a broadcast showing a command's change, after sending it
READ_BACK_TIMEOUT = 2.0  # after the one read asked for when no confirmation came
READ_TIMEOUT = 5.0  # a read: the state broadcast after {"read":1}
# A state broadcast counts as a full read (for last_read) at most this often.
BROADCAST_READ_EVERY = 60.0
SCAN_SECONDS = 3.0
IDENTIFY_BLINKS = 3
IDENTIFY_INTERVAL = 0.6
READ_COMMAND = b'{"read":1}'


def normalize_device_id(value: str) -> str:
    """``A1:B2:C3:D4:E5:F6`` or ``a1b2c3d4e5f6`` -> ``a1b2c3d4e5f6``."""
    return "".join(ch for ch in value.lower() if ch in "0123456789abcdef")


def format_device_id(device_id: str) -> str:
    """``a1b2c3d4e5f6`` -> ``A1:B2:C3:D4:E5:F6`` (the Wi-Fi MAC address)."""
    hexed = normalize_device_id(device_id).upper()
    if len(hexed) != 12:
        return device_id
    return ":".join(hexed[i : i + 2] for i in range(0, 12, 2))


@dataclass
class WifiMessage:
    """One message from a fan on the network."""

    device_id: str
    ip: str
    series: str | None = None
    state_string: str | None = None  # in state broadcasts only


def parse_datagram(data: bytes, source_ip: str) -> WifiMessage | None:
    """Parse a port 5625 datagram: a state broadcast or a presence beacon.
    None for anything else."""
    text = data.decode(errors="ignore").strip()
    ip = source_ip
    if text.startswith("PROXY "):
        parts = text.split()
        if len(parts) >= 6 and parts[1] in ("TCP4", "TCP6"):
            ip = parts[2]
            text = " ".join(parts[6:])
        else:
            return None
    if not text:
        return None
    try:
        payload = json.loads(bytes.fromhex(text))
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        device_id, series = _split_id(str(payload.get("device_id", "")))
        if not device_id:
            return None
        state_string = payload.get("state_string")
        if isinstance(state_string, str):
            parsed = decode_state_string(state_string)
            if parsed is not None and parsed.series:
                series = parsed.series
        else:
            state_string = None
        return WifiMessage(device_id, ip, series, state_string)
    device_id, series = _split_id(text)
    if not device_id or series is None:
        return None
    return WifiMessage(device_id, ip, series)


def _split_id(value: str) -> tuple[str, str | None]:
    """``a1b2c3d4e5f6_R1`` -> (``a1b2c3d4e5f6``, ``R1``); no suffix -> series None."""
    value = value.strip()
    head, sep, tail = value.partition("_")
    series = tail.split("_")[0].upper() if sep else None
    device_id = normalize_device_id(head)
    if len(device_id) != 12 or len(head.replace(":", "")) != 12:
        return "", None
    if series is not None and (len(series) != 2 or not series[1].isdigit()):
        series = None
    return device_id, series


def decode_wifi_state(state_string: str) -> tuple[FanState | None, FanDetails | None]:
    """The state and extra details in a state broadcast (same as Bluetooth's)."""
    return decode_state_string(state_string), decode_details(state_string)


def encode_wifi_command(payload: bytes) -> bytes:
    """A command for UDP port 5600 (the same JSON as over Bluetooth)."""
    return payload


MessageCallback = Callable[[WifiMessage], None]


class WifiListener(asyncio.DatagramProtocol):
    """The shared port 5625 listener, and the sender of commands."""

    def __init__(self, port: int = BROADCAST_PORT, command_port: int = COMMAND_PORT) -> None:
        self.port = port
        self.command_port = command_port
        self._transport: asyncio.DatagramTransport | None = None
        self._handlers: dict[str, list[MessageCallback]] = {}
        self._any: list[MessageCallback] = []

    async def async_start(self, host: str = "0.0.0.0") -> None:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: self,
            local_addr=(host, self.port),
            reuse_port=hasattr(socket, "SO_REUSEPORT"),
            allow_broadcast=True,
        )
        self._transport = transport  # type: ignore[assignment]
        _LOGGER.debug("Listening for fans on UDP port %d", self.port)

    def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    @property
    def running(self) -> bool:
        return self._transport is not None

    def add_handler(self, device_id: str, cb: MessageCallback) -> Callable[[], None]:
        """Call cb with each message from this fan."""
        key = normalize_device_id(device_id)
        self._handlers.setdefault(key, []).append(cb)

        def remove() -> None:
            handlers = self._handlers.get(key, [])
            if cb in handlers:
                handlers.remove(cb)

        return remove

    def add_any(self, cb: MessageCallback) -> Callable[[], None]:
        """Call cb with every message (discovery and scans)."""
        self._any.append(cb)
        return lambda: self._any.remove(cb) if cb in self._any else None

    def send(self, ip: str, data: bytes) -> None:
        """Send a datagram to a fan's command port."""
        if self._transport is None:
            raise NotConnected("the Wi-Fi listener isn't running")
        self._transport.sendto(data, (ip, self.command_port))

    # asyncio.DatagramProtocol
    def datagram_received(self, data: bytes, addr: tuple[str | object, int]) -> None:
        try:
            message = parse_datagram(data, str(addr[0]))
        except Exception:  # noqa: BLE001 - a malformed packet must not stop the listener
            _LOGGER.debug("Ignored a malformed datagram from %s", addr[0])
            return
        if message is None:
            return
        for cb in list(self._handlers.get(message.device_id, [])) + list(self._any):
            try:
                cb(message)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Wi-Fi message callback failed")

    def error_received(self, exc: Exception) -> None:  # pragma: no cover
        _LOGGER.debug("UDP error: %s", exc)


async def async_scan(listener: WifiListener, seconds: float = SCAN_SECONDS) -> dict[str, WifiMessage]:
    """Fans heard on the network within ``seconds``: device_id -> the latest
    message (a state broadcast's series wins over a beacon's)."""
    found: dict[str, WifiMessage] = {}

    def collect(message: WifiMessage) -> None:
        previous = found.get(message.device_id)
        if previous is not None and message.series is None:
            message = replace(message, series=previous.series)
        found[message.device_id] = message

    remove = listener.add_any(collect)
    try:
        await asyncio.sleep(seconds)
    finally:
        remove()
    return found


StateCallback = Callable[[FanState], None]
ExchangeCallback = Callable[[bool], None]
CommandCallback = Callable[[dict[str, object]], None]
VoidCallback = Callable[[], None]


class AtombergWifiFan:
    """One fan over Wi-Fi. ``listener`` None: a state holder only (nothing
    is heard or sent), e.g. for the infrared route."""

    def __init__(
        self,
        device_id: str,
        series: str | None = None,
        *,
        listener: WifiListener | None = None,
    ) -> None:
        self.device_id = normalize_device_id(device_id)
        self.series = series.upper() if series else None
        self._listener = listener
        self.persistent = False
        self.state: FanState | None = None
        self.details: FanDetails | None = None
        self.extras: dict[str, object] = {}
        self.last_read: float | None = None
        self.exchange_ok: bool | None = None
        self.subscriptions: list[str] | None = None  # Bluetooth only
        self.ip: str | None = None
        self.last_heard: float | None = None  # monotonic time of the last message
        self._remove_handler: Callable[[], None] | None = None
        self._callbacks: list[StateCallback] = []
        self._command_callbacks: list[CommandCallback] = []
        self._exchange_callbacks: list[ExchangeCallback] = []
        self._heard_callbacks: list[VoidCallback] = []
        self._lock = asyncio.Lock()  # one command or read at a time
        self._state_seq = 0  # state broadcasts so far
        self._state_event = asyncio.Event()

    # ------------------------------------------------------------- identity
    @property
    def address(self) -> str:
        """The fan's Wi-Fi MAC address."""
        return format_device_id(self.device_id)

    @property
    def connected(self) -> bool:
        return False  # no link to keep open over Wi-Fi

    @property
    def heard(self) -> bool:
        return self.last_heard is not None and monotonic() - self.last_heard < HEARD_FOR

    @property
    def reports_changes(self) -> bool:
        """The fan's broadcasts show every change (the remote's included)."""
        return self.heard

    # ----------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._listener is not None and self._remove_handler is None:
            self._remove_handler = self._listener.add_handler(self.device_id, self.handle_message)

    def stop(self) -> None:
        if self._remove_handler is not None:
            self._remove_handler()
            self._remove_handler = None

    async def async_disconnect(self) -> None:
        """Nothing to close over Wi-Fi."""

    async def async_shutdown(self) -> None:
        self.stop()

    # ----------------------------------------------------------- callbacks
    def add_callback(self, cb: StateCallback) -> Callable[[], None]:
        self._callbacks.append(cb)
        return lambda: self._callbacks.remove(cb)

    def add_command_callback(self, cb: CommandCallback) -> Callable[[], None]:
        self._command_callbacks.append(cb)
        return lambda: self._command_callbacks.remove(cb)

    def add_exchange_callback(self, cb: ExchangeCallback) -> Callable[[], None]:
        self._exchange_callbacks.append(cb)
        return lambda: self._exchange_callbacks.remove(cb)

    def add_heard_callback(self, cb: VoidCallback) -> Callable[[], None]:
        """Call cb when the fan is heard after not being heard."""
        self._heard_callbacks.append(cb)
        return lambda: self._heard_callbacks.remove(cb)

    def add_link_callback(self, cb: Callable[[bool], None]) -> Callable[[], None]:
        return lambda: None  # no link over Wi-Fi

    def add_subscriptions_callback(self, cb: VoidCallback) -> Callable[[], None]:
        return lambda: None  # Bluetooth only

    def _call(self, callbacks: list, *args: object) -> None:  # type: ignore[type-arg]
        for cb in list(callbacks):
            try:
                cb(*args)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("callback failed")

    def _set_exchange_ok(self, ok: bool) -> None:
        if ok != self.exchange_ok:
            self.exchange_ok = ok
            self._call(self._exchange_callbacks, ok)

    def _emit(self, state: FanState) -> None:
        if state.series is None:
            state.series = self.series
        self.state = state
        self._call(self._callbacks, state)

    def apply_fields(self, fields: dict[str, object]) -> None:
        """Changes made another way (infrared)."""
        if fields:
            self._apply_command(fields, {})

    def _apply_command(self, fields: dict[str, object], extras: dict[str, object]) -> None:
        self.extras.update(extras)
        if self.state is None:
            return
        self.state = replace(self.state, **fields)  # type: ignore[arg-type]
        self._call(self._command_callbacks, {**fields, **extras})

    # ------------------------------------------------------------ messages
    def handle_message(self, message: WifiMessage) -> None:
        """A message from this fan (the listener calls this; setup may too)."""
        was_heard = self.heard
        now = monotonic()
        self.last_heard = now
        self.ip = message.ip
        if message.series and not self.series:
            self.series = message.series
        if message.state_string is not None:
            state, details = decode_wifi_state(message.state_string)
            if state is not None:
                if details is not None:
                    self.details = details
                if self.last_read is None or now - self.last_read >= BROADCAST_READ_EVERY:
                    self.last_read = now  # counts as a full read, at most once a minute
                self._state_seq += 1
                self._state_event.set()
                self._emit(state)
        if not was_heard:
            self._call(self._heard_callbacks)

    async def _wait_state(self, since: int, timeout: float, applied: dict[str, object] | None) -> FanState | None:
        """A state broadcast after ``since`` (matching ``applied`` when given)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            st = self.state
            if self._state_seq > since and st is not None and (
                applied is None or all(getattr(st, k, None) == v for k, v in applied.items())
            ):
                return st
            remaining = end - loop.time()
            if remaining <= 0:
                return None
            self._state_event.clear()
            try:
                await asyncio.wait_for(self._state_event.wait(), remaining)
            except (TimeoutError, asyncio.TimeoutError):
                pass

    def _send(self, payload: bytes) -> None:
        if self._listener is None or self.ip is None or not self.heard:
            raise NotConnected(f"{self.address} isn't heard on the network")
        _LOGGER.debug("%s >> %s", self.address, payload.decode(errors="replace"))
        self._listener.send(self.ip, encode_wifi_command(payload))

    # ------------------------------------------------------------ commands
    async def _command(
        self,
        payloads: bytes | list[bytes],
        applied: dict[str, object],
        *,
        extras: dict[str, object] | None = None,
    ) -> None:
        """Send, then confirm by the fan's broadcast (see the module docstring).
        ``applied`` empty (extras): any state broadcast confirms."""
        if isinstance(payloads, bytes):
            payloads = [payloads]
        match: dict[str, object] | None = applied or None
        async with self._lock:
            since = self._state_seq
            for payload in payloads:
                self._send(payload)
            st = await self._wait_state(since, CONFIRM_TIMEOUT, match)
            if st is None:
                _LOGGER.debug("%s: no confirmation; asking for the state", self.address)
                since = self._state_seq
                self._send(READ_COMMAND)
                st = await self._wait_state(since, READ_BACK_TIMEOUT, match)
            if st is None:
                self._set_exchange_ok(False)
                raise CommandNotConfirmed(f"{self.address} didn't confirm the command")
            self._set_exchange_ok(True)
            self._apply_command(applied, extras or {})

    async def set_power(self, on: bool, *, user: bool = True) -> None:
        await self._command(commands.set_power(on), {"power": on})

    async def set_speed(self, speed: int, *, user: bool = True) -> None:
        payload = commands.set_speed(speed)
        await self._command(payload, {"speed": speed, "power": True})

    async def set_led(self, on: bool, *, user: bool = True) -> None:
        await self._command(commands.set_led(on), {"led": on})

    async def set_sleep(self, on: bool, *, user: bool = True) -> None:
        await self._command(commands.set_sleep(on), {"sleep": on})

    async def set_timer_hours(self, hours: int, *, user: bool = True) -> None:
        await self._command(commands.set_timer_hours(hours), {"timer_hours": hours})

    async def set_light(
        self,
        *,
        brightness: int | None = None,
        light_mode: str | None = None,
        user: bool = True,
    ) -> None:
        payloads: list[bytes] = []
        applied: dict[str, object] = {"led": True}
        if self.state is None or not self.state.led or (brightness is None and light_mode is None):
            payloads.append(commands.set_led(True))
        if brightness is not None:
            payloads.append(commands.set_brightness(brightness))
            applied["brightness"] = brightness
        if light_mode is not None:
            payloads.append(commands.set_light_mode(light_mode))
            applied["light_mode"] = light_mode
        await self._command(payloads, applied)

    async def _extra(self, key: str, payload: bytes, value: object) -> None:
        await self._command(payload, {}, extras={key: value})

    async def set_reverse(self, on: bool, *, user: bool = True) -> None:
        await self._extra("reverse", commands.set_reverse(on), on)

    async def set_buzzer(self, on: bool, *, user: bool = True) -> None:
        await self._extra("buzzer", commands.set_buzzer(on), on)

    async def set_breeze_mode(self, mode: int, *, user: bool = True) -> None:
        await self._extra("breeze_mode", commands.set_breeze_mode(mode), mode)

    async def set_speed_trim(self, percent: int, *, user: bool = True) -> None:
        await self._extra("speed_trim", commands.set_speed_trim(percent), percent)

    async def set_motor_lock(self, on: bool, *, user: bool = True) -> None:
        await self._extra("motor_lock", commands.set_motor_lock(on), on)

    async def set_custom_timer(self, minutes: int, *, user: bool = True) -> None:
        await self._extra("custom_timer", commands.set_custom_timer(minutes), minutes)

    async def start_sweep(self, *, user: bool = True) -> None:
        await self._command(commands.start_sweep(), {})

    async def start_mop(self, *, user: bool = True) -> None:
        await self._command(commands.start_mop(), {})

    async def identify(self, blinks: int = IDENTIFY_BLINKS, *, user: bool = True) -> None:
        """Blink the speed LEDs, then put the LED back as it was."""
        state = await self.async_refresh(user=user)
        original = state.led if state is not None else False
        async with self._lock:
            try:
                for _ in range(blinks):
                    self._send(commands.set_led(not original))
                    await asyncio.sleep(IDENTIFY_INTERVAL)
                    self._send(commands.set_led(original))
                    await asyncio.sleep(IDENTIFY_INTERVAL)
            finally:
                try:
                    self._send(commands.set_led(original))
                except NotConnected:
                    _LOGGER.warning("%s: could not put the LEDs back", self.address)

    # ---------------------------------------------------------------- reads
    async def async_refresh(self, *, user: bool = False) -> FanState | None:
        """Ask for the state and wait for its broadcast; a full read."""
        async with self._lock:
            since = self._state_seq
            try:
                self._send(READ_COMMAND)
            except NotConnected:
                self._set_exchange_ok(False)
                raise
            st = await self._wait_state(since, READ_TIMEOUT, None)
            if st is None:
                self._set_exchange_ok(False)
                raise NotConnected(f"{self.address}: no reply within {READ_TIMEOUT:g} s")
            self.last_read = monotonic()
            self._set_exchange_ok(True)
            self._emit(st)  # a full read: tell the callbacks again with last_read set
            return st
