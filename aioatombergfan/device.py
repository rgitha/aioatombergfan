"""Async BLE client for an Atomberg fan (verified on R1 / Renesa; other series
follow the vendor's developer documentation).

Connection model:

* Every exchange runs inside one `_operation`: operations run one at a time,
  each whole, so nothing slips in between a check and the command it decides.
  Re-entrant: the steps of an operation don't queue again.
* Connecting and disconnecting run under one `_connect_lock`, so a connect
  never overlaps a disconnect. The exchange itself also holds it, so the idle
  disconnect can't close the link mid-exchange.
* One connection attempt runs at a time (`CONNECT_ATTEMPTS`), as its own task:
  callers wait on it, shielded, for as long as they can, and the connect
  library's own timeout ends a failing one. The attempt includes setting the
  link up: `CONNECT_SETTLE`, then (through a proxy) switching Service Changed
  off. A link that comes up after everyone stopped waiting is closed, set up
  like any other first, so it leaves no subscription behind.
* Once the link is up, any failure (cancellation included) closes it again,
  so a failed attempt never leaves the fan connected. The same goes for an
  exchange that fails: its link is closed at once, never reused.
* A connect-on-demand link is closed as soon as an operation ends, unless
  another operation is already waiting for its turn: that one uses the link
  and closes it when it ends. The close takes the connect lock and rechecks
  that no operation started or queued meanwhile.
* A user request gets a deadline: it must get its turn and the link, set up
  (forwarding included), within `CONNECT_TIMEOUT` of the request, or fail
  (`DeviceBusy` / `NotConnected`) rather than go out late; the attempt goes
  on, and a later request can join it. A background exchange waits for its
  turn, then gets `BACKGROUND_CONNECT_TIMEOUT` for the link, set up; if it
  is the only one waiting (no user request queued either) and the link
  isn't up by then, the attempt is cancelled, which also stops the connect
  library's retries. Background
  reads give way to a waiting user request. A request queued before a
  connection attempt failed fails at once rather than waiting out its own
  deadline.
* Then each exchange has its own limit: a command must be acknowledged (its
  write response) within `ACK_TIMEOUT` of its write, or it fails as not
  confirmed; a state read must answer within `READ_TIMEOUT`.
* A command can be several writes (one setting each) in one operation, such
  as the light's on, brightness and colour; it counts as acknowledged when
  the last one is. Extras (some series) have no state the fan reports:
  `extras` keeps what was last acknowledged.
* A command updates its own fields of `state` as soon as it is acknowledged,
  and calls the command callbacks with just those fields (not the state
  callbacks, which mean the fan reported its state: a read or a
  notification). The caller gets its answer then; the command's operation
  goes on, holding the link, to confirm it:
  - through a proxy, it waits up to `NOTIFY_WAIT` after the ack for the fan's
    notification showing the command's fields (one that came before the ack
    counts: the fan notifies 70-190 ms after a write);
  - otherwise, or through BlueZ, it reads the 4-byte state back;
  - a newer request already waiting skips this: it confirms instead.
  A command that was sent but not acknowledged is read back (4-byte state)
  in the background afterwards, in case the fan acted.
* Reads: a full read (background, `async_refresh`, identify's) reads the
  state string (series and extra details), then the 4-byte state (every
  control); a read-back reads the 4-byte state only. Each must answer within
  `READ_TIMEOUT`. A read asked for while one is in progress shares it.
* `exchange_ok` follows the last exchange: True after a success, False after
  any failure (command, read, read-back, connection).
* After `STUCK_AFTER` failed attempts in a row while the fan is still heard,
  a warning says the adapter or proxy may need a restart.
* No connection starts within `RECONNECT_GAP` seconds of a link to the same fan
  going down, however it went down (idle or requested disconnect, a failure,
  an unexpected drop, a failed attempt) and whichever object connects next:
  the time is kept per address for the whole process.

Protocol note: the fan has no message number. A command's "ack" is the GATT
write-response; the state notification/read-back that follows is a separate
concern and never fails the command.

No subscription is left on the fan: it never frees a subscription still on
when a link ends (it locks up after 6-11 of them, until power-cycled), and it
sends notifications without one anyway. Through an ESPHome proxy, the Service
Changed indications the proxy's stack switches on are switched off again right
after each link comes up (within `SERVICE_CHANGED_OFF_TIMEOUT`, not retried: a
failure is logged and the exchange goes on), then read back (within
`CCCD_READ_BACK_TIMEOUT`). Each full read then reads every CCCD into
`subscriptions` (outside the read's own limit, never failing it); any found on
is warned about, switched off (within `SUBSCRIPTIONS_OFF_TIMEOUT`) and read
back. Each of these readings is reported through
`add_subscriptions_callback`. Every link gets the fan's
notifications by asking the proxy to forward them (nothing written to the
fan; within `FORWARD_TIMEOUT` and what is left of the connect deadline: if
that fails, commands are confirmed by reading back, and the next exchange
asks again). Through BlueZ, which
switches Service Changed on for every link and won't let applications write a
CCCD, neither is possible: no notifications there.

`persistent=True` keeps the link open (never closed when idle); through a
proxy, every change (the remote included) arrives at once. Once set up and
idle, such a link asks for a slower connection interval (PERSISTENT_*), where
the client supports it (Home Assistant's), to free radio time. Default is
connect-on-demand: a link for each operation, closed when it's done.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from logging import getLogger
from typing import Any, NamedTuple
from time import monotonic

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from . import commands
from .const import (
    CMD_CHAR,
    FAN_SERIES_LETTERS,
    NAME_PREFIX,
    STATE_CHAR,
    WIFI_STATUS,
    WIFI_STATUS_CHAR,
)
from .exceptions import CommandNotConfirmed, DeviceBusy, NotConnected
from .state import FanDetails, FanState, decode_details, decode_notification, decode_state_string

_LOGGER = getLogger(__name__)

CONNECT_TIMEOUT = 5.0  # user request: get a turn and the link, set up, within this
BACKGROUND_CONNECT_TIMEOUT = 25.0  # background exchange: the link, set up, within this of its turn
ACK_TIMEOUT = 5.0  # a command's write response, counted from its write
READ_TIMEOUT = 5.0  # a state read (both characteristics), counted from its start
SUBSCRIPTIONS_READ_TIMEOUT = 1.5  # reading every CCCD after a full state read
CONNECT_ATTEMPTS = 1  # attempts per connection; the connect library's timeout ends one
NOTIFY_WAIT = 0.5  # after a command's ack: wait this long for the fan's notification
CONNECT_SETTLE = 0.5  # pause after connecting before the first exchange
STUCK_AFTER = 3  # failed attempts in a row, while heard, before a warning
RECONNECT_GAP = 0.2  # seconds after a link to a fan goes down before connecting again
IDENTIFY_BLINKS = 3  # identify: LED blinks
IDENTIFY_INTERVAL = 0.6  # identify: seconds per half-blink

# A persistent link, once set up, asks for a slower connection interval: the
# fan needs no more, and the radio time is freed for the proxy's other links
# and its new connections. Units: interval 1.25 ms, timeout 10 ms.
# A fixed 53, not a range: the ESP32 Bluetooth controller refuses a new link
# whose interval divides an open link's evenly (one into the other), and given
# a range it tends to pick such a value. 53 is prime, so no opening interval
# from 6 to 12 divides it, and a proxy can link all its slots with fans held here.
PERSISTENT_MIN_INTERVAL = 53  # 66.25 ms
PERSISTENT_MAX_INTERVAL = 53
PERSISTENT_LATENCY = 0  # the fan listens at every event: commands aren't delayed
PERSISTENT_TIMEOUT = 800  # 8 s, as ESPHome's own
SET_PARAMS_TIMEOUT = 5.0  # asking for the connection parameters

SERVICE_CHANGED_OFF_TIMEOUT = 2.0  # switching Service Changed off: the read before and the write
SUBSCRIPTIONS_OFF_TIMEOUT = 2.0  # switching off subscriptions found on during a link
CCCD_READ_BACK_TIMEOUT = 1.0  # reading back what was switched off (shown in `subscriptions`)
FORWARD_TIMEOUT = 2.0  # asking the proxy to forward notifications
SERVICE_CHANGED_UUID = "00002a05-0000-1000-8000-00805f9b34fb"
CCCD_UUID = "00002902-0000-1000-8000-00805f9b34fb"

# When a link to each fan (by address) last went down, for RECONNECT_GAP.
_LINK_DOWN_AT: dict[str, float] = {}
# Fans already reported as connected through a backend that should be an
# ESPHome proxy but can't be used as one: reported once per run.
_UNUSABLE_PROXY_REPORTED: set[str] = set()


def _note_link_down(address: str) -> None:
    _LINK_DOWN_AT[address.upper()] = monotonic()


def _reconnect_wait(address: str) -> float:
    """Seconds left before a new connection to this fan may start."""
    down = _LINK_DOWN_AT.get(address.upper())
    return 0.0 if down is None else max(0.0, down + RECONNECT_GAP - monotonic())


class _LinkLimit(NamedTuple):
    """An operation's limit for getting the link, set up (see _operation)."""

    deadline: float  # loop time
    budget: float  # seconds, for messages
    cancel_late: bool  # cancel the attempt if this is its only waiter


_link_limit: contextvars.ContextVar[_LinkLimit | None] = contextvars.ContextVar(
    "atomberg_link_limit", default=None
)

try:
    from bleak_retry_connector import establish_connection

    async def _raw_connect(
        dev: BLEDevice, on_disconnect: Callable[[BleakClient], None]
    ) -> BleakClient:
        return await establish_connection(
            BleakClient,
            dev,
            dev.address,
            disconnected_callback=on_disconnect,
            max_attempts=CONNECT_ATTEMPTS,
        )
except ImportError:  # pragma: no cover - standalone fallback

    async def _raw_connect(
        dev: BLEDevice, on_disconnect: Callable[[BleakClient], None]
    ) -> BleakClient:
        client = BleakClient(dev, disconnected_callback=on_disconnect)
        await client.connect()
        return client


def parse_advert_name(name: str | None) -> tuple[str, str] | None:
    """`Atomberg_R1_34cdb0000001` or `atomberg_S2_34cdb0000001_3` ->
    (device_id, series). None for anything but a fan (purifiers and locks
    have other series letters)."""
    if not name or not name.lower().startswith(NAME_PREFIX):
        return None
    parts = name.split("_")
    if len(parts) < 3 or not parts[2]:
        return None
    series = parts[1].upper()
    if len(series) != 2 or series[0] not in FAN_SERIES_LETTERS or not series[1].isdigit():
        return None
    return parts[2], series  # device_id, series


StateCallback = Callable[[FanState], None]
LinkCallback = Callable[[bool], None]
ExchangeCallback = Callable[[bool], None]
SubscriptionsCallback = Callable[[], None]
CommandCallback = Callable[[dict[str, object]], None]
# Returns the adapter or proxy that heard the fan recently, or None if it
# hasn't been heard recently (a failed attempt then isn't the proxy's fault).
HeardRecently = Callable[[], str | None]


_SUBSCRIPTION_NAMES = {SERVICE_CHANGED_UUID: "Service Changed", CMD_CHAR: "State"}


def _subscription_label(uuid: str, handle: int, value: bytes) -> str | None:
    """How one CCCD shows in `subscriptions`; None when it's off."""
    bits = int.from_bytes(value[:2].ljust(2, b"\0"), "little") & 0x0003
    if not bits:
        return None
    name = _SUBSCRIPTION_NAMES.get(uuid.lower(), f"0x{handle:04X}")
    return {1: name, 2: f"{name} (ind)", 3: f"{name} (notify, ind)"}[bits]


class AtombergFan:
    """A BLE control session to one fan."""

    def __init__(
        self,
        device: BLEDevice,
        series: str | None = None,
        *,
        persistent: bool = False,
        heard_recently: HeardRecently | None = None,
    ) -> None:
        self._device = device
        self.series = series.upper() if series else None
        self.persistent = persistent
        self._heard_recently = heard_recently
        self.state: FanState | None = None
        self.details: FanDetails | None = None  # extra state-string fields
        # extras last acknowledged (the fan doesn't report them): reverse,
        # buzzer, breeze_mode, speed_trim, motor_lock, custom_timer
        self.extras: dict[str, object] = {}
        self.last_read: float | None = None  # monotonic time of the last successful read
        self.exchange_ok: bool | None = None  # did the last exchange succeed
        # Subscriptions (CCCDs) switched on for this link, read at each full
        # read: names, "(ind)" for indications; None if unknown (not read yet,
        # or the read failed). For debugging: the fan locks up on
        # subscriptions left on when a link ends.
        self.subscriptions: list[str] | None = None

        self._client: BleakClient | None = None
        self._callbacks: list[StateCallback] = []
        self._link_callbacks: list[LinkCallback] = []
        self._exchange_callbacks: list[ExchangeCallback] = []
        self._subscriptions_callbacks: list[SubscriptionsCallback] = []
        self._command_callbacks: list[CommandCallback] = []
        self._link_up = False
        self._subscribed = False  # notification forwarding set up (or not possible)
        self._forwarding = False  # the proxy forwards this link's notifications

        # the fan's notifications: how many so far, the last one, and a wake-up
        self._notify_seq = 0
        self._notified: FanState | None = None
        self._notify_event = asyncio.Event()

        # one operation at a time (re-entrant for the owning task)
        self._command_lock = asyncio.Lock()
        self._command_owner: asyncio.Task[object] | None = None
        self._user_waiting = 0  # user requests waiting: background reads give way
        self._ops_waiting = 0  # operations waiting for their turn: the link stays open
        self._command_tasks: set[asyncio.Task[None]] = set()  # commands and their confirmation

        # connecting and disconnecting
        self._connect_lock = asyncio.Lock()
        self._link_task: asyncio.Task[BleakClient] | None = None
        self._link_waiters = 0
        self._link_connecting = False  # the attempt is connecting (not yet setting up)
        self._link_failures = 0
        self._connect_failed_at: float | None = None  # loop time of the last failed connect

        # reads: one in flight is shared; one read-back after commands
        self._read_future: asyncio.Future[FanState | None] | None = None
        self._read_back: asyncio.Task[None] | None = None
        self._read_back_started = False

        # link lifetime
        self._link_holds = 0
        self._disconnect_task: asyncio.Task[None] | None = None  # closing an idle link
        self._relaxed: BleakClient | None = None  # the link asked for the slower interval
        self._relax_task: asyncio.Task[None] | None = None

    # ---------------------------------------------------------------- state
    @property
    def address(self) -> str:
        return self._device.address

    def set_ble_device(self, device: BLEDevice) -> None:
        """Use a newer BLEDevice for the next connect, e.g. when another
        adapter or proxy now hears the fan best."""
        self._device = device

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    def add_callback(self, cb: StateCallback) -> Callable[[], None]:
        self._callbacks.append(cb)
        return lambda: self._callbacks.remove(cb)

    def add_link_callback(self, cb: LinkCallback) -> Callable[[], None]:
        """Call cb(True) when the link opens and cb(False) when it closes."""
        self._link_callbacks.append(cb)
        return lambda: self._link_callbacks.remove(cb)

    def add_command_callback(self, cb: CommandCallback) -> Callable[[], None]:
        """Call cb(fields) when a command is acknowledged: the fields of
        `state` it set (e.g. {"power": True}). Not a report from the fan."""
        self._command_callbacks.append(cb)
        return lambda: self._command_callbacks.remove(cb)

    def add_exchange_callback(self, cb: ExchangeCallback) -> Callable[[], None]:
        """Call cb(ok) when the last exchange's outcome changes."""
        self._exchange_callbacks.append(cb)
        return lambda: self._exchange_callbacks.remove(cb)

    def add_subscriptions_callback(self, cb: SubscriptionsCallback) -> Callable[[], None]:
        """Call cb() when `subscriptions` is set by the Service Changed
        readings around the switch-off at the start of a link."""
        self._subscriptions_callbacks.append(cb)
        return lambda: self._subscriptions_callbacks.remove(cb)

    def _set_subscriptions(self, on: list[str] | None) -> None:
        self.subscriptions = on
        for cb in list(self._subscriptions_callbacks):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("subscriptions callback failed")

    def _set_exchange_ok(self, ok: bool) -> None:
        if ok == self.exchange_ok:
            return
        self.exchange_ok = ok
        for cb in list(self._exchange_callbacks):
            try:
                cb(ok)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("exchange callback failed")

    def _set_link(self, up: bool) -> None:
        if up == self._link_up:
            return
        self._link_up = up
        for cb in list(self._link_callbacks):
            try:
                cb(up)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("link callback failed")

    def _emit(self, state: FanState) -> None:
        if state.series is None:
            state.series = self.series
        self.state = state
        for cb in list(self._callbacks):
            try:
                cb(state)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("state callback failed")

    @property
    def reports_changes(self) -> bool:
        """The link is open and the fan's reports arrive: every change,
        the remote's included, shows at once."""
        return self.connected and self._forwarding

    def apply_fields(self, fields: dict[str, object]) -> None:
        """Changes made another way (infrared): set them in the known state
        and call the command callbacks, as for an acknowledged command."""
        if fields:
            self._apply_command(fields, {})

    def _apply_command(self, fields: dict[str, object], extras: dict[str, object]) -> None:
        """An acknowledged command: set its fields in the known state, and
        its extras in ``extras``."""
        self.extras.update(extras)
        if self.state is None:
            return
        self.state = replace(self.state, **fields)  # type: ignore[arg-type]
        for cb in list(self._command_callbacks):
            try:
                cb({**fields, **extras})
            except Exception:  # noqa: BLE001
                _LOGGER.exception("command callback failed")

    def _on_notify(self, _char: object, data: bytearray) -> None:
        _LOGGER.debug("%s << notify %s", self.address, bytes(data).hex())
        st = decode_notification(bytes(data))
        if st is not None:
            self._notify_seq += 1
            self._notified = st
            self._notify_event.set()
            self._emit(st)

    def _on_disconnect(self, client: BleakClient) -> None:
        _LOGGER.debug("%s disconnected", self.address)
        _note_link_down(self.address)
        if self._client is client:
            self._client = None
            self._relaxed = None
            self._subscribed = False
            self._forwarding = False
        self._set_link(False)

    # ------------------------------------------------------------ operation
    @contextlib.asynccontextmanager
    async def _operation(
        self, purpose: str, *, user: bool, queued_at: float | None = None
    ) -> AsyncIterator[None]:
        """Run one exchange as a single operation. See module docstring.

        ``queued_at``: when a command was asked for; if a connection attempt
        failed since, it fails at once.
        """
        if self._command_owner is not None and self._command_owner is asyncio.current_task():
            yield  # a step of the operation already in progress
            return
        loop = asyncio.get_running_loop()
        deadline: float | None = None
        if user:
            deadline = loop.time() + CONNECT_TIMEOUT
            self._user_waiting += 1  # background reads give way
        waiting = user
        self._ops_waiting += 1
        queued = True
        try:
            async with self._command_queue(deadline), self._holding_link():
                self._ops_waiting -= 1
                queued = False
                if waiting:
                    self._user_waiting -= 1
                    waiting = False
                if deadline is not None:
                    limit = _LinkLimit(deadline, CONNECT_TIMEOUT, cancel_late=False)
                else:
                    limit = _LinkLimit(
                        loop.time() + BACKGROUND_CONNECT_TIMEOUT,
                        BACKGROUND_CONNECT_TIMEOUT,
                        cancel_late=True,
                    )
                token = _link_limit.set(limit)
                try:
                    async with self._connect_lock:
                        failed_at = self._connect_failed_at
                        if queued_at is not None and failed_at is not None and failed_at >= queued_at:
                            raise NotConnected(
                                f"{self.address} could not be reached for an earlier request"
                            )
                        await self._open_connection(purpose)
                        try:
                            yield
                        except (Exception, asyncio.CancelledError):
                            # The link may be stuck: never reuse it.
                            _LOGGER.debug("%s: %s failed", self.address, purpose)
                            await self._cleanup_connection()
                            raise
                except Exception:
                    self._set_exchange_ok(False)
                    raise
                finally:
                    _link_limit.reset(token)
        finally:
            if waiting:
                self._user_waiting -= 1
            if queued:
                # Gave up without a turn: nobody else may close the link.
                self._ops_waiting -= 1
                if not self.persistent:
                    self._schedule_idle_disconnect()

    @contextlib.asynccontextmanager
    async def _command_queue(self, deadline: float | None) -> AsyncIterator[None]:
        """One operation at a time. With a deadline, give up waiting for a
        turn (raise DeviceBusy)."""
        if deadline is None:
            await self._command_lock.acquire()
        else:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            try:
                await asyncio.wait_for(self._command_lock.acquire(), remaining)
            except (TimeoutError, asyncio.TimeoutError) as err:
                raise DeviceBusy(
                    f"{self.address} is busy with another exchange "
                    f"(no turn within {CONNECT_TIMEOUT:g} s)"
                ) from err
        self._command_owner = asyncio.current_task()
        try:
            yield
        finally:
            self._command_owner = None
            self._command_lock.release()

    @contextlib.asynccontextmanager
    async def _holding_link(self) -> AsyncIterator[None]:
        """Keep the link open until the operation ends; then close it at once
        (unless persistent, or another operation is waiting for its turn)."""
        self._link_holds += 1
        self._cancel_idle_disconnect()
        try:
            yield
        finally:
            self._link_holds -= 1
            if self._link_holds == 0:
                if self.persistent:
                    self._schedule_relax()
                else:
                    self._schedule_idle_disconnect()

    def _schedule_relax(self) -> None:
        """A persistent link that's set up and idle: ask once for the slower
        interval (PERSISTENT_*), in the background."""
        client = self._client
        if client is None or not client.is_connected or client is self._relaxed:
            return
        if self._relax_task is not None and not self._relax_task.done():
            return
        self._relaxed = client
        self._relax_task = asyncio.get_running_loop().create_task(self._relax(client))

    async def _relax(self, client: BleakClient) -> None:
        set_params = getattr(client, "set_connection_params", None)
        if set_params is None:
            _LOGGER.debug("%s: can't set connection parameters through this client", self.address)
            return
        try:
            async with asyncio.timeout(SET_PARAMS_TIMEOUT):
                await set_params(
                    PERSISTENT_MIN_INTERVAL,
                    PERSISTENT_MAX_INTERVAL,
                    PERSISTENT_LATENCY,
                    PERSISTENT_TIMEOUT,
                )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the link carries on as it is
            _LOGGER.debug("%s: setting connection parameters failed: %s", self.address, err)
            return
        _LOGGER.debug(
            "%s: asked for a %g-%g ms connection interval",
            self.address, PERSISTENT_MIN_INTERVAL * 1.25, PERSISTENT_MAX_INTERVAL * 1.25,
        )

    # ------------------------------------------------------------ link mgmt
    async def _open_connection(self, purpose: str) -> None:
        """Make sure the link is up, set up and forwarding (through a proxy),
        all within the operation's limit (``_link_limit``). Caller holds
        _connect_lock.

        Once the link is up, any failure closes it before the error goes on,
        so a failed attempt never leaves the fan connected.
        """
        if self.connected:
            await self._ensure_subscribed()
            _link_limit.set(None)  # later steps aren't held to it
            return

        limit = _link_limit.get()
        loop = asyncio.get_running_loop()
        wait = None if limit is None else max(0.0, limit.deadline - loop.time())
        _LOGGER.debug("%s: connecting (%s)", self.address, purpose)
        task = self._link()
        # Wait without the lock: a user request can join a slow attempt that
        # a background read started.
        self._link_waiters += 1
        self._connect_lock.release()
        try:
            client = await asyncio.wait_for(asyncio.shield(task), wait)
        except Exception as err:
            failed = True  # requests queued before now fail at once
            if isinstance(err, (TimeoutError, asyncio.TimeoutError)) and not task.done():
                budget = limit.budget if limit is not None else 0.0
                reason = f"no connection within {budget:g} s"
                if (
                    limit is not None
                    and limit.cancel_late
                    and self._link_waiters == 1
                    and not self._user_waiting
                    and self._link_connecting
                ):
                    # Nobody else waits for it, nor for a turn to join it:
                    # stop it, and the connect library's retries with it.
                    # Once connected, the attempt finishes setting up and the
                    # unused link is closed.
                    reason += "; attempt cancelled"
                    task.cancel()
                    self._note_link_failure()
                elif limit is not None and limit.cancel_late and self._user_waiting:
                    # Left running for the user request queued: it joins it.
                    reason += "; left to a waiting request"
                    failed = False
                # otherwise still trying: a later request can join it
            elif isinstance(err, (TimeoutError, asyncio.TimeoutError)):
                reason = "the connection attempt timed out"
            else:
                reason = str(err) or type(err).__name__
            _LOGGER.debug("%s: failed to connect (%s): %s", self.address, purpose, reason)
            if failed:
                self._connect_failed_at = asyncio.get_running_loop().time()
            raise NotConnected(f"could not connect to {self.address}: {reason}") from err
        finally:
            self._link_waiters -= 1
            await self._connect_lock.acquire()

        if self._client is client and client.is_connected:
            await self._ensure_subscribed()  # another waiter took this link
            _link_limit.set(None)
            return
        self._client = client
        self._subscribed = False
        self._forwarding = False
        try:
            self._set_link(True)
            if not client.is_connected:
                raise NotConnected(f"{self.address} disconnected right after connecting")
            await self._ensure_subscribed()
        except BaseException:
            # Cancellation included: never leave the fan connected.
            await self._cleanup_connection()
            raise
        _link_limit.set(None)  # linked in time: later steps aren't held to it

    def _link(self) -> asyncio.Task[BleakClient]:
        """The connection attempt in flight, starting one if there is none.
        Callers wait on it (shielded); it is never cancelled here."""
        task = self._link_task
        if task is None or task.done():
            task = asyncio.get_running_loop().create_task(self._link_attempt())
            task.add_done_callback(self._on_link_done)
            self._link_task = task
        else:
            _LOGGER.debug("%s: joining the connection attempt in progress", self.address)
        return task

    async def _link_attempt(self) -> BleakClient:
        """One connection attempt, after the reconnect gap, and the link set
        up: CONNECT_SETTLE, then Service Changed switched off (see module
        docstring). A failure or cancellation once connected closes the link."""
        wait = _reconnect_wait(self.address)
        if wait > 0:
            _LOGGER.debug("%s: waiting %.1f s after the last disconnect", self.address, wait)
            await asyncio.sleep(wait)
        self._link_connecting = True
        try:
            client = await _raw_connect(self._device, self._on_disconnect)
        finally:
            self._link_connecting = False
        try:
            await asyncio.sleep(CONNECT_SETTLE)
            if not client.is_connected:
                raise NotConnected(f"{self.address} disconnected right after connecting")
            _LOGGER.debug("%s: connected", self.address)
            await self._switch_off_service_changed(client)
        except BaseException:
            await self._close_unused(client)
            raise
        return client

    def _on_link_done(self, task: asyncio.Task[BleakClient]) -> None:
        if task.cancelled():
            _note_link_down(self.address)  # the fan may have half set up a link
            return
        error = task.exception()
        if error is not None:
            _LOGGER.debug("%s: connection attempt ended without a link: %r", self.address, error)
            _note_link_down(self.address)  # the fan may have half set up a link
            self._note_link_failure()
            return
        if self._link_failures >= STUCK_AFTER:
            _LOGGER.info("%s can be connected to again", self.address)
        self._link_failures = 0
        # Runs before the waiters resume, so a waiter still counts. If everyone
        # stopped waiting, nobody will use the link: close it.
        if self._link_waiters == 0:
            _LOGGER.debug("%s: connected after everyone stopped waiting; closing", self.address)
            asyncio.get_running_loop().create_task(self._close_unused(task.result()))

    async def _close_unused(self, client: BleakClient) -> None:
        try:
            await client.disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: error closing an unused link: %s", self.address, err)
        finally:
            _note_link_down(self.address)

    def _note_link_failure(self) -> None:
        """Count failed attempts while the fan is heard; warn once."""
        route = self._heard_recently() if self._heard_recently is not None else "the adapter"
        if route is None:
            self._link_failures = 0
            return
        self._link_failures += 1
        if self._link_failures == STUCK_AFTER:
            _LOGGER.warning(
                "%s is heard but can't be connected to (%d attempts in a row) through %s; "
                "if this continues, restart that adapter or proxy, or power-cycle the fan",
                self.address, self._link_failures, route,
            )

    def _proxy_backend(self, client: BleakClient) -> tuple[Any, int, dict[int, Any]] | None:
        """The ESPHome proxy API behind this link, or None (e.g. BlueZ).
        Uses bleak-esphome internals, as aer_smartmatic does.

        A link through anything but bleak's own backends (a local adapter)
        is a remote one, i.e. a proxy. If its internals aren't found, the
        link is handled like an adapter's and an error is logged once,
        since the fan may then stop responding."""
        backend = getattr(client, "_backend", None)
        if backend is None or type(backend).__module__.startswith("bleak.backends."):
            return None
        api = getattr(backend, "_client", None)
        address = getattr(backend, "_address_as_int", None)
        cancels = getattr(backend, "_notify_cancels", None)
        if (
            api is None
            or not isinstance(address, int)
            or not isinstance(cancels, dict)
            or not hasattr(api, "bluetooth_gatt_start_notify")
        ):
            if self.address.upper() not in _UNUSABLE_PROXY_REPORTED:
                _UNUSABLE_PROXY_REPORTED.add(self.address.upper())
                _LOGGER.error(
                    "%s: connected through %s, which this version can't use as an "
                    "ESPHome proxy. The fan may stop responding after a few "
                    "connections and live updates are off. Please report this.",
                    self.address, type(backend).__name__,
                )
            return None
        return api, address, cancels

    async def _switch_off_service_changed(self, client: BleakClient) -> None:
        """Through a proxy: switch off the Service Changed indications its
        stack switched on, so no subscription is left if the link drops.
        Gets SERVICE_CHANGED_OFF_TIMEOUT in all, not retried; a failure is
        logged and the exchange goes on.

        Service Changed is read just before the switch-off and again just
        after it (within CCCD_READ_BACK_TIMEOUT, outside the limit above); each
        reading sets `subscriptions` (until the next full read) and is
        reported, so both show in the Subscriptions history."""
        proxy = self._proxy_backend(client)
        if proxy is None:
            _LOGGER.debug("%s: not through a proxy: Service Changed left as the stack set it", self.address)
            return
        api, address, _cancels = proxy
        char = client.services.get_characteristic(SERVICE_CHANGED_UUID)
        desc = char.get_descriptor(CCCD_UUID) if char is not None else None
        if desc is None:
            _LOGGER.debug("%s: no Service Changed CCCD", self.address)
            return

        assert char is not None  # desc came from it
        char_uuid, char_handle = char.uuid, char.handle

        async def _switch_off() -> bool:
            before = bytes(await client.read_gatt_descriptor(desc))
            label = _subscription_label(char_uuid, char_handle, before)
            self._set_subscriptions([label] if label else [])
            if not any(before):
                _LOGGER.debug("%s: Service Changed indications already off", self.address)
                return False
            # bleak refuses CCCD writes; write it through the proxy, as
            # bleak-esphome's own start_notify does.
            await api.bluetooth_gatt_write_descriptor(
                address, desc.handle, b"\x00\x00", SERVICE_CHANGED_OFF_TIMEOUT
            )
            _LOGGER.debug(
                "%s: Service Changed indications switched off (were %s)", self.address, before.hex()
            )
            return True

        try:
            written = await asyncio.wait_for(_switch_off(), SERVICE_CHANGED_OFF_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - never fails the exchange it precedes
            _LOGGER.error("%s: could not switch off Service Changed indications: %r", self.address, err)
            self._set_subscriptions(None)  # not known whether it's still on
            return
        if written:
            await self._read_cccds_back(client, [(char, desc)])

    async def _read_cccds_back(self, client: BleakClient, cccds: list[tuple[Any, Any]]) -> None:
        """Read back CCCDs just switched off into `subscriptions`, within
        CCCD_READ_BACK_TIMEOUT; a failure only leaves it unknown."""

        async def _read() -> list[str]:
            on: list[str] = []
            for char, desc in cccds:
                value = bytes(await client.read_gatt_descriptor(desc))
                if label := _subscription_label(char.uuid, char.handle, value):
                    on.append(label)
            return on

        try:
            on = await asyncio.wait_for(_read(), CCCD_READ_BACK_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - the switch-off itself went through
            _LOGGER.debug("%s: could not read the subscriptions back: %r", self.address, err)
            self._set_subscriptions(None)
            return
        self._set_subscriptions(on)

    async def _ensure_subscribed(self) -> None:
        """Every link through a proxy: ask the proxy to forward the state
        notifications (nothing is written to the fan), for commands to be
        confirmed by the fan's own report and, when persistent, for every
        change to show at once. Not through BlueZ, whose notifications need
        a CCCD write.

        Gets FORWARD_TIMEOUT, or what is left of the connect limit if less.
        If it fails, or no time is left, the exchange goes on without (a
        command is then read back) and the next exchange asks again."""
        client = self._client
        if self._subscribed or client is None:
            return
        proxy = self._proxy_backend(client)
        if proxy is None:
            _LOGGER.debug("%s: not through a proxy: no notifications", self.address)
            self._subscribed = True
            return
        api, address, cancels = proxy
        char = client.services.get_characteristic(CMD_CHAR)
        if char is None:
            raise NotConnected(f"{self.address}: state characteristic not found")
        if char.handle not in cancels:
            timeout = FORWARD_TIMEOUT
            limit = _link_limit.get()
            if limit is not None:
                timeout = min(timeout, limit.deadline - asyncio.get_running_loop().time())
            if timeout <= 0:
                _LOGGER.debug("%s: no time left to ask the proxy to forward notifications", self.address)
                return
            _LOGGER.debug("%s: asking the proxy to forward notifications", self.address)
            try:
                # The proxy library's own timeout: on failure it removes its
                # handler, so asking again later is safe.
                cancels[char.handle] = await api.bluetooth_gatt_start_notify(
                    address,
                    char.handle,
                    lambda _handle, data: self._on_notify(None, bytearray(data)),
                    timeout,
                )
            except Exception as err:  # noqa: BLE001 - the exchange goes on without
                if self._client is not client or not client.is_connected:
                    raise NotConnected(f"{self.address} disconnected during notification setup") from err
                _LOGGER.warning(
                    "%s: the proxy didn't start forwarding notifications (%r); "
                    "commands are confirmed by reading back",
                    self.address, err,
                )
                return
        if self._client is not client or not client.is_connected:
            raise NotConnected(f"{self.address} disconnected during notification setup")
        self._subscribed = True
        self._forwarding = True

    async def _cleanup_connection(self) -> None:
        """Tear down the link after a failure."""
        client, self._client = self._client, None
        self._subscribed = False
        self._forwarding = False
        self._cancel_idle_disconnect()
        self._set_link(False)
        if client is None:
            return
        _LOGGER.debug("%s: closing the link after a failure", self.address)
        try:
            await client.disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: error closing the link: %s", self.address, err)
        finally:
            _note_link_down(self.address)

    async def _disconnect(self, reason: str) -> None:
        """Close the link. Caller holds _connect_lock."""
        client = self._client
        if client is None or not client.is_connected:
            return
        _LOGGER.debug("%s: disconnecting (%s)", self.address, reason)
        try:
            await client.disconnect()
        except (BleakError, OSError) as err:
            _LOGGER.debug("%s: error disconnecting: %s", self.address, err)
        finally:
            _note_link_down(self.address)
            if self._client is client:
                self._client = None
                self._relaxed = None
                self._subscribed = False
                self._forwarding = False
            self._set_link(False)

    def _cancel_idle_disconnect(self) -> None:
        task, self._disconnect_task = self._disconnect_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _schedule_idle_disconnect(self) -> None:
        if self._link_holds:
            return  # the operation holding the link schedules it after
        self._cancel_idle_disconnect()
        self._disconnect_task = asyncio.get_running_loop().create_task(self._idle_disconnect())

    async def _idle_disconnect(self) -> None:
        """Close the link as soon as no operation holds it or waits for it."""
        if not self.connected:
            return
        try:
            async with self._connect_lock:
                if self._link_holds or self._ops_waiting:
                    return  # it closes the link when it ends
                if self._disconnect_task is asyncio.current_task():
                    self._disconnect_task = None
                await self._disconnect("idle")
        except asyncio.CancelledError:
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: idle disconnect failed: %s", self.address, err)

    async def async_connect(self) -> None:
        """Open the link eagerly and read the state (useful with persistent=True)."""
        await self.async_refresh()

    async def async_disconnect(self) -> None:
        """Close the link now."""
        self._cancel_idle_disconnect()
        async with self._connect_lock:
            await self._disconnect("requested")

    async def async_shutdown(self) -> None:
        """Unloading: stop a connection attempt in flight, then disconnect."""
        task = self._link_task
        if task is not None and not task.done():
            task.cancel()
        for command in list(self._command_tasks):
            command.cancel()
        if self._relax_task is not None:
            self._relax_task.cancel()
        await self.async_disconnect()

    async def __aenter__(self) -> "AtombergFan":
        await self.async_connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.async_shutdown()

    # ------------------------------------------------------------- commands
    async def _write(self, payload: bytes) -> None:
        """Send one command; it counts as acknowledged when its write
        response arrives within ACK_TIMEOUT. Never retried."""
        client = self._client
        if client is None:
            raise NotConnected(f"{self.address} not connected")
        _LOGGER.debug("%s >> %s", self.address, payload.decode(errors="replace"))
        try:
            await asyncio.wait_for(
                client.write_gatt_char(CMD_CHAR, payload, response=True), ACK_TIMEOUT
            )
        except (TimeoutError, asyncio.TimeoutError) as err:
            _LOGGER.warning(
                "%s: %s was not acknowledged within %g s",
                self.address, payload.decode(errors="replace"), ACK_TIMEOUT,
            )
            raise CommandNotConfirmed(f"{self.address} didn't acknowledge the command") from err
        except Exception as err:
            _LOGGER.warning(
                "%s: %s could not be sent: %s", self.address, payload.decode(errors="replace"), err
            )
            raise CommandNotConfirmed(f"{self.address}: the command could not be sent") from err
        self._set_exchange_ok(True)

    async def _read(self, char: str) -> bytes:
        client = self._client
        if client is None:
            raise NotConnected(f"{self.address} not connected")
        data = bytes(await client.read_gatt_char(char))
        _LOGGER.debug("%s << read %s: %s", self.address, char[:8], data.hex())
        return data

    async def _command(
        self,
        purpose: str,
        payload: bytes | list[bytes],
        applied: dict[str, object],
        *,
        user: bool,
        extras: dict[str, object] | None = None,
    ) -> None:
        """Send a command (one write, or several in one operation) and return
        on its acknowledgement, having set its fields in ``state``
        (``applied``) and ``extras``, and called the command callbacks.

        The command runs as its own task, which goes on (holding the link)
        to confirm it once the caller has its answer: see ``_confirm``. If
        the command was sent but not acknowledged, the state is read back
        afterwards anyway, in case the fan acted (a failed connect sends
        nothing)."""
        loop = asyncio.get_running_loop()
        queued_at = loop.time()
        self._cancel_read_back()  # out of date once this is sent
        acked: asyncio.Future[None] = loop.create_future()
        acked.add_done_callback(lambda f: f.cancelled() or f.exception())
        payloads = payload if isinstance(payload, list) else [payload]
        task = loop.create_task(
            self._run_command(purpose, payloads, applied, extras or {}, user, queued_at, acked)
        )
        self._command_tasks.add(task)
        task.add_done_callback(self._command_tasks.discard)
        try:
            await asyncio.shield(acked)
        except asyncio.CancelledError:
            if not acked.done():
                task.cancel()  # not sent or not acknowledged yet: abandon it
            raise

    async def _run_command(
        self,
        purpose: str,
        payloads: list[bytes],
        applied: dict[str, object],
        extras: dict[str, object],
        user: bool,
        queued_at: float,
        acked: asyncio.Future[None],
    ) -> None:
        sent = False
        try:
            async with self._operation(purpose, user=user, queued_at=queued_at):
                sent = True
                since = self._notify_seq  # its notification may come before the ack
                for payload in payloads:
                    await self._write(payload)
                self._apply_command(applied, extras)
                acked.set_result(None)
                await self._confirm(applied, since)
        except asyncio.CancelledError:
            if not acked.done():
                acked.cancel()
            raise
        except Exception as err:  # noqa: BLE001 - handed to the caller
            if not acked.done():
                acked.set_exception(err)
                if sent:
                    self._schedule_read_back()

    async def _confirm(self, applied: dict[str, object], since: int) -> None:
        """After the ack, still in the command's operation: wait up to
        NOTIFY_WAIT for the fan's notification showing the command's fields
        (through a proxy); otherwise read the 4-byte state back. A newer
        request already waiting confirms instead. Never fails the command:
        a failed read-back is logged, and closes the link."""
        if self._user_waiting:
            _LOGGER.debug("%s: a newer request is waiting; it confirms instead", self.address)
            return
        if self._forwarding:
            if await self._await_notification(applied, since, NOTIFY_WAIT):
                _LOGGER.debug("%s: confirmed by the fan's notification", self.address)
                return
            _LOGGER.debug("%s: no matching notification within %g s", self.address, NOTIFY_WAIT)
        try:
            await asyncio.wait_for(self._read_controls(), READ_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - shown as exchange_ok False
            _LOGGER.warning("%s: reading the state back after a command failed: %r", self.address, err)
            self._set_exchange_ok(False)
            await self._cleanup_connection()  # the link may be stuck: never reuse it

    async def _await_notification(
        self, applied: dict[str, object], since: int, timeout: float
    ) -> bool:
        """True once a notification after ``since`` shows ``applied``."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            st = self._notified
            if (
                self._notify_seq > since
                and st is not None
                and all(getattr(st, key, None) == value for key, value in applied.items())
            ):
                return True
            remaining = end - loop.time()
            if remaining <= 0:
                return False
            self._notify_event.clear()
            try:
                await asyncio.wait_for(self._notify_event.wait(), remaining)
            except (TimeoutError, asyncio.TimeoutError):
                pass

    # Each command is built before its operation starts, so a bad value is
    # refused without touching the link.
    async def set_power(self, on: bool, *, user: bool = True) -> None:
        await self._command("power", commands.set_power(on), {"power": on}, user=user)

    async def set_speed(self, speed: int, *, user: bool = True) -> None:
        payload = commands.set_speed(speed)  # also powers on if off
        await self._command(
            "speed", payload, {"speed": speed, "power": True, "boost": speed == 6}, user=user
        )

    async def set_led(self, on: bool, *, user: bool = True) -> None:
        await self._command("led", commands.set_led(on), {"led": on}, user=user)

    async def set_sleep(self, on: bool, *, user: bool = True) -> None:
        await self._command("sleep", commands.set_sleep(on), {"sleep": on}, user=user)

    async def set_timer_hours(self, hours: int, *, user: bool = True) -> None:
        payload = commands.set_timer_hours(hours)
        await self._command("timer", payload, {"timer_hours": hours}, user=user)

    async def set_light(
        self,
        *,
        brightness: int | None = None,
        light_mode: str | None = None,
        user: bool = True,
    ) -> None:
        """Turn the light on, with a brightness and/or colour if given: one
        setting per write (``led`` first if it is off), in one operation."""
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
        await self._command("light", payloads, applied, user=user)

    # Extras: from the vendor's developer documentation, not verified on a
    # fan. The fan doesn't report them; ``extras`` keeps what was sent.
    async def _extra(self, key: str, payload: bytes, value: object, user: bool) -> None:
        await self._command(key, payload, {}, user=user, extras={key: value})

    async def set_reverse(self, on: bool, *, user: bool = True) -> None:
        await self._extra("reverse", commands.set_reverse(on), on, user)

    async def set_buzzer(self, on: bool, *, user: bool = True) -> None:
        await self._extra("buzzer", commands.set_buzzer(on), on, user)

    async def set_breeze_mode(self, mode: int, *, user: bool = True) -> None:
        await self._extra("breeze_mode", commands.set_breeze_mode(mode), mode, user)

    async def set_speed_trim(self, percent: int, *, user: bool = True) -> None:
        await self._extra("speed_trim", commands.set_speed_trim(percent), percent, user)

    async def set_motor_lock(self, on: bool, *, user: bool = True) -> None:
        await self._extra("motor_lock", commands.set_motor_lock(on), on, user)

    async def set_custom_timer(self, minutes: int, *, user: bool = True) -> None:
        await self._extra("custom_timer", commands.set_custom_timer(minutes), minutes, user)

    async def start_sweep(self, *, user: bool = True) -> None:
        await self._command("sweep", commands.start_sweep(), {}, user=user)

    async def start_mop(self, *, user: bool = True) -> None:
        await self._command("mop", commands.start_mop(), {}, user=user)

    async def identify(
        self, blinks: int = IDENTIFY_BLINKS, *, user: bool = True
    ) -> None:
        """Blink the speed LEDs, then leave them as they were.

        Runs as one operation, from reading the LED's setting to putting it
        back, so no other command lands in between. The LED is put back from
        a ``finally``, shielded, so a cancelled or failed blink still leaves
        it as it was; a failure to put it back is only logged.
        """
        queued_at = asyncio.get_running_loop().time()
        self._cancel_read_back()
        async with self._operation("identify", user=user, queued_at=queued_at):
            state = await self._refresh("identify", user=user)
            original = state.led if state is not None else False
            led_now = original
            try:
                for _ in range(blinks):
                    led_now = not original  # before the write: it may act unacknowledged
                    await self._write(commands.set_led(not original))
                    await asyncio.sleep(IDENTIFY_INTERVAL)
                    await self._write(commands.set_led(original))
                    led_now = original
                    await asyncio.sleep(IDENTIFY_INTERVAL)
            finally:
                if led_now != original:
                    await self._put_led_back(original)

    async def _put_led_back(self, original: bool) -> None:
        try:
            await asyncio.shield(self._write(commands.set_led(original)))
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - keep the reason identify ended
            _LOGGER.warning("%s: could not put the LEDs back: %s", self.address, err)

    # ---------------------------------------------------------------- reads
    async def async_refresh(self, *, user: bool = False) -> FanState | None:
        """Read the state and update `state` and `details`.

        A read asked for while one is in progress shares it; someone waiting
        (``user``) gets an answer within CONNECT_TIMEOUT + READ_TIMEOUT. A
        background read gives way to a user request waiting for its turn.
        """
        return await self._refresh("read" if user else "background read", user=user)

    async def _refresh(
        self, purpose: str, *, user: bool, on_start: Callable[[], None] | None = None
    ) -> FanState | None:
        if self._command_owner is not None and self._command_owner is asyncio.current_task():
            return await self._read_now(purpose, user=user)  # a step of an operation
        current = self._read_future
        if current is not None and not current.done():
            try:
                if not user:
                    return await asyncio.shield(current)
                return await asyncio.wait_for(
                    asyncio.shield(current), CONNECT_TIMEOUT + READ_TIMEOUT
                )
            except (TimeoutError, asyncio.TimeoutError) as err:
                raise NotConnected(f"{self.address}: still reading") from err
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if not current.cancelled() or (task is not None and task.cancelling()):
                    raise
                # The shared read was dropped before it started (a read-back a
                # newer command replaced): read now instead.
        future: asyncio.Future[FanState | None] = asyncio.get_running_loop().create_future()
        # A failure counts as seen even if nobody shared the read.
        future.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._read_future = future
        try:
            result = await self._read_now(purpose, user=user, on_start=on_start)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except BaseException as err:
            future.set_exception(err)
            raise
        future.set_result(result)
        return result

    async def _read_now(
        self, purpose: str, *, user: bool, on_start: Callable[[], None] | None = None
    ) -> FanState | None:
        async with self._operation(purpose, user=user):
            if on_start is not None:
                on_start()
            if purpose == "background read" and self._user_waiting:
                _LOGGER.debug("%s: background read gives way to a user request", self.address)
                return self.state
            try:
                st = await asyncio.wait_for(self._read_state(), READ_TIMEOUT)
            except (TimeoutError, asyncio.TimeoutError) as err:
                _LOGGER.debug("%s: %s got no reply within %g s", self.address, purpose, READ_TIMEOUT)
                raise NotConnected(
                    f"{self.address}: no reply within {READ_TIMEOUT:g} s"
                ) from err
            # After the read, outside its limit: never fails it.
            await self._read_subscriptions()
            return st

    async def _read_state(self) -> FanState | None:
        """The state string (series and extra details), then the 4-byte
        state (flags and timer, which the string lacks)."""
        text = (await self._read(STATE_CHAR)).decode(errors="ignore")
        details = decode_details(text)
        if details is not None:
            self.details = details
        if self.series is None:
            text_state = decode_state_string(text)
            if text_state is not None:
                self.series = text_state.series
        st = decode_notification(await self._read(CMD_CHAR))
        self.last_read = monotonic()
        self._set_exchange_ok(True)
        if st is not None:
            self._emit(st)
        return st

    async def _read_subscriptions(self) -> None:
        """Read every CCCD of this link into `subscriptions`, after a full
        read. Through a proxy, any found on is reported, warned about,
        switched off (within SUBSCRIPTIONS_OFF_TIMEOUT) and read back. Never
        fails the read it follows: a failure leaves `subscriptions` unknown."""
        client = self._client
        if client is None:
            self._set_subscriptions(None)
            return

        async def _read_all() -> list[tuple[str, Any, Any]]:
            found: list[tuple[str, Any, Any]] = []
            for service in client.services:
                for char in service.characteristics:
                    desc = char.get_descriptor(CCCD_UUID)
                    if desc is None:
                        continue
                    value = bytes(await client.read_gatt_descriptor(desc))
                    if label := _subscription_label(char.uuid, char.handle, value):
                        found.append((label, char, desc))
            return found

        try:
            found = await asyncio.wait_for(_read_all(), SUBSCRIPTIONS_READ_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - debugging aid only
            _LOGGER.debug("%s: could not read the subscriptions: %r", self.address, err)
            self._set_subscriptions(None)
            return
        labels = [label for label, _char, _desc in found]
        self._set_subscriptions(labels)
        _LOGGER.debug("%s: subscriptions on: %s", self.address, ", ".join(labels) or "none")
        if not found:
            return
        proxy = self._proxy_backend(client)
        if proxy is None:
            return  # the host's stack manages them
        api, address, _cancels = proxy
        _LOGGER.warning(
            "%s: subscriptions found on during the link: %s; switching off",
            self.address, ", ".join(labels),
        )

        async def _switch_off() -> None:
            for _label, _char, desc in found:
                # bleak refuses CCCD writes; write through the proxy.
                await api.bluetooth_gatt_write_descriptor(
                    address, desc.handle, b"\x00\x00", SUBSCRIPTIONS_OFF_TIMEOUT
                )

        try:
            await asyncio.wait_for(_switch_off(), SUBSCRIPTIONS_OFF_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - never fails the read it follows
            _LOGGER.error("%s: could not switch off the subscriptions: %r", self.address, err)
            self._set_subscriptions(None)  # not known which are still on
            return
        await self._read_cccds_back(client, [(char, desc) for _label, char, desc in found])

    async def _read_controls(self) -> FanState | None:
        """The 4-byte state only: every control, without the extra details."""
        st = decode_notification(await self._read(CMD_CHAR))
        self._set_exchange_ok(True)
        if st is not None:
            self._emit(st)
        return st

    # ------------------------------------------------------------ read-back
    def _schedule_read_back(self) -> None:
        """After a command that was sent but not acknowledged: read the
        4-byte state in the background, in case the fan acted."""
        self._cancel_read_back()
        self._read_back_started = False
        self._read_back = asyncio.get_running_loop().create_task(self._run_read_back())

    def _cancel_read_back(self) -> None:
        """Drop a read-back that hasn't started: a newer command replaces it.
        One that has started finishes (cancelling it would close the link)."""
        task = self._read_back
        if task is not None and not task.done() and not self._read_back_started:
            task.cancel()

    async def _run_read_back(self) -> None:
        def _started() -> None:
            self._read_back_started = True

        try:
            async with self._operation("read-back", user=False):
                _started()
                await asyncio.wait_for(self._read_controls(), READ_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - shown as exchange_ok False
            _LOGGER.warning("%s: reading the state back after a command failed: %s", self.address, err)

    async def read_wifi_status(self, *, user: bool = False) -> str | None:
        async with self._operation("wifi status", user=user):
            try:
                raw = await asyncio.wait_for(self._read(WIFI_STATUS_CHAR), READ_TIMEOUT)
            except (TimeoutError, asyncio.TimeoutError) as err:
                raise NotConnected(f"{self.address}: no reply within {READ_TIMEOUT:g} s") from err
            try:
                return WIFI_STATUS.get(int(raw.decode(errors="ignore").strip()))
            except (ValueError, IndexError):
                return None
