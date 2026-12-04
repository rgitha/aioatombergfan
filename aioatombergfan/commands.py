"""Build Atomberg command payloads (plain JSON, one setting per command).

Verified on the R1: the fan ignores a command carrying two settings
(e.g. power+speed together), so each command sets exactly one thing.
`{"speed": N}` also powers the fan on if it is off.
"""

from __future__ import annotations

import json

from .const import (
    LIGHT_MODES,
    MAX_BREEZE_MODE,
    MAX_BRIGHTNESS,
    MAX_CUSTOM_TIMER,
    MAX_SPEED,
    MAX_SPEED_TRIM,
    MIN_BRIGHTNESS,
    MIN_SPEED,
    TIMER_HOURS_TO_VALUE,
)


def _enc(d: dict[str, object]) -> bytes:
    return json.dumps(d, separators=(",", ":")).encode()


def set_power(on: bool) -> bytes:
    return _enc({"power": bool(on)})


def set_speed(speed: int) -> bytes:
    if not MIN_SPEED <= speed <= MAX_SPEED:
        raise ValueError(f"speed must be {MIN_SPEED}-{MAX_SPEED}")
    return _enc({"speed": speed})  # also powers on if off


def set_led(on: bool) -> bytes:
    return _enc({"led": bool(on)})


def set_sleep(on: bool) -> bytes:
    return _enc({"sleep": bool(on)})


def set_timer_hours(hours: int) -> bytes:
    if hours not in TIMER_HOURS_TO_VALUE:
        raise ValueError(f"timer hours must be one of {sorted(TIMER_HOURS_TO_VALUE)}")
    return _enc({"timer": TIMER_HOURS_TO_VALUE[hours]})


def set_brightness(percent: int) -> bytes:
    if not MIN_BRIGHTNESS <= percent <= MAX_BRIGHTNESS:
        raise ValueError(f"brightness must be {MIN_BRIGHTNESS}-{MAX_BRIGHTNESS}")
    return _enc({"brightness": percent})


def set_light_mode(mode: str) -> bytes:
    if mode not in LIGHT_MODES:
        raise ValueError(f"light mode must be one of {LIGHT_MODES}")
    return _enc({"light_mode": mode})


# Extras: from the vendor's developer documentation, not verified on a fan.
def _ranged(key: str, value: int, top: int) -> bytes:
    if not 0 <= value <= top:
        raise ValueError(f"{key} must be 0-{top}")
    return _enc({key: value})


def set_reverse(on: bool) -> bytes:
    return _enc({"rev_mode": bool(on)})


def set_buzzer(on: bool) -> bytes:
    return _enc({"buzzer_status": bool(on)})


def set_breeze_mode(mode: int) -> bytes:
    return _ranged("breeze_mode", mode, MAX_BREEZE_MODE)


def set_speed_trim(percent: int) -> bytes:
    return _ranged("rpm_value", percent, MAX_SPEED_TRIM)


def set_motor_lock(on: bool) -> bytes:
    return _enc({"motor_lock": bool(on)})


def set_custom_timer(minutes: int) -> bytes:
    return _ranged("custom_timer", minutes, MAX_CUSTOM_TIMER)


def start_sweep() -> bytes:
    return _enc({"sweep": True})


def start_mop() -> bytes:
    return _enc({"mop": True})


def read_state() -> bytes:
    return _enc({"read": 1})
