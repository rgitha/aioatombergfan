"""Infrared remote codes (NEC) and what each button does.

The power, speed, boost, LED, sleep and timer codes are from a Renesa remote,
matching published community captures. The 1, 2, 3 and 6 hour timer codes
are from a published Efficio capture. Every code is NEC address ``ADDRESS``
with a one-byte command (sent least significant bit first).

No light brightness or colour codes are known yet: those buttons are
placeholders (None).
"""

from __future__ import annotations

from .state import FanState

ADDRESS = 0xF300
CARRIER_HZ = 38000

POWER = "power"  # toggles on and off
SPEED_1 = "speed_1"
SPEED_2 = "speed_2"
SPEED_3 = "speed_3"
SPEED_4 = "speed_4"
SPEED_5 = "speed_5"
BOOST = "boost"
LED = "led"  # toggles
SLEEP = "sleep"  # toggles
TIMER = "timer"  # steps through TIMER_CYCLE from its own place
TIMER_1H = "timer_1h"
TIMER_2H = "timer_2h"
TIMER_3H = "timer_3h"
TIMER_6H = "timer_6h"
BRIGHTNESS_UP = "brightness_up"
BRIGHTNESS_DOWN = "brightness_down"
LIGHT_COLOUR = "light_colour"

# Button -> NEC command byte; None: no code known yet.
CODES: dict[str, int | None] = {
    POWER: 0x91,
    SPEED_1: 0x8B,
    SPEED_2: 0x90,
    SPEED_3: 0x8A,
    SPEED_4: 0x93,
    SPEED_5: 0x88,
    BOOST: 0x8F,
    LED: 0x97,
    SLEEP: 0x8E,
    TIMER: 0x96,
    TIMER_1H: 0x85,
    TIMER_2H: 0x86,
    TIMER_3H: 0x92,
    TIMER_6H: 0x8C,
    BRIGHTNESS_UP: None,
    BRIGHTNESS_DOWN: None,
    LIGHT_COLOUR: None,
}

SPEEDS = {1: SPEED_1, 2: SPEED_2, 3: SPEED_3, 4: SPEED_4, 5: SPEED_5, 6: BOOST}
TIMERS = {1: TIMER_1H, 2: TIMER_2H, 3: TIMER_3H, 6: TIMER_6H}
TIMER_CYCLE = (0, 1, 2, 3, 6)  # hours; the timer button steps to the next

_BY_COMMAND = {code: button for button, code in CODES.items() if code is not None}


def button_for(address: int, command: int) -> str | None:
    """The button a decoded NEC frame stands for, or None if it isn't ours."""
    if address != ADDRESS:
        return None
    return _BY_COMMAND.get(command)


# --- the buttons that set a control, given what's known of the state ------
# A toggle is pressed when the known state differs from what's asked, or
# when the state isn't known.


def power(on: bool, state: FanState | None) -> list[str]:
    return [] if state is not None and state.power == on else [POWER]


def speed(value: int) -> list[str]:
    """A speed button turns the fan on at that speed; 6 is Boost."""
    return [SPEEDS[value]]


def led(on: bool, state: FanState | None) -> list[str]:
    return [] if state is not None and state.led == on else [LED]


def sleep(on: bool, state: FanState | None) -> list[str]:
    return [] if state is not None and state.sleep == on else [SLEEP]


def timer(hours: int) -> list[str]:
    """1, 2, 3 or 6 hours: their own button. Off: 6 hours, then the timer
    button once. The timer button keeps its own place in TIMER_CYCLE, which
    the hour buttons don't move, so it is only pressed straight after 6 hours."""
    if hours in TIMERS:
        return [TIMERS[hours]]
    if hours != 0:
        raise ValueError(f"timer hours must be one of {TIMER_CYCLE}")
    return [TIMER_6H, TIMER]


def changes(
    button: str, state: FanState | None, previous: str | None = None
) -> dict[str, object]:
    """What a press does to the state's fields. A toggle needs the known
    state; without it, nothing is known to have changed. The timer button's
    result is known only straight after 6 hours (``previous``): off."""
    if button in (SPEED_1, SPEED_2, SPEED_3, SPEED_4, SPEED_5):
        return {"power": True, "speed": int(button[-1]), "boost": False}
    if button == BOOST:
        return {"power": True, "speed": 6, "boost": True}
    for hours, timer_button in TIMERS.items():
        if button == timer_button:
            return {"timer_hours": hours}
    if button == TIMER:
        return {"timer_hours": 0} if previous == TIMER_6H else {}
    if state is None:
        return {}
    if button == POWER:
        return {"power": not state.power}
    if button == LED:
        return {"led": not state.led}
    if button == SLEEP:
        return {"sleep": not state.sleep}
    return {}
