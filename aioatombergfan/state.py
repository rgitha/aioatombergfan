"""Decode Atomberg fan state.

Verified on an R1 (Renesa); the light's bits follow the vendor's developer
documentation.
"""

from __future__ import annotations

from dataclasses import dataclass

from .const import (
    BIT_BOOST,
    BIT_COOL,
    BIT_LED,
    BIT_POWER,
    BIT_SLEEP,
    BIT_WARM,
    LIGHT_COOL,
    LIGHT_DAYLIGHT,
    LIGHT_WARM,
    MASK_BRIGHTNESS,
    MASK_SPEED,
    MASK_TIMER,
    SHIFT_BRIGHTNESS,
    SHIFT_TIMER,
)


@dataclass
class FanState:
    power: bool
    speed: int  # 1-6; 6 == boost
    boost: bool
    led: bool
    sleep: bool
    timer_hours: int  # 0/1/2/3/6
    series: str | None = None
    brightness: int = 0  # light brightness, percent; 0 on fans without it
    light_mode: str | None = None  # cool, warm or daylight; None on fans without it
    raw: int = 0  # the 4-byte state / state-string field 0, as one number

    @property
    def is_boost(self) -> bool:
        return self.boost or self.speed == 6


def _light_mode(value: int) -> str | None:
    cool = bool(value & BIT_COOL)
    warm = bool(value & BIT_WARM)
    if cool and warm:
        return LIGHT_DAYLIGHT
    if cool:
        return LIGHT_COOL
    if warm:
        return LIGHT_WARM
    return None


def _decode(value: int, series: str | None) -> FanState:
    return FanState(
        power=bool(value & BIT_POWER),
        speed=value & MASK_SPEED,
        boost=bool(value & BIT_BOOST),
        led=bool(value & BIT_LED),
        sleep=bool(value & BIT_SLEEP),
        timer_hours=(value & MASK_TIMER) >> SHIFT_TIMER,
        series=series,
        brightness=(value & MASK_BRIGHTNESS) >> SHIFT_BRIGHTNESS,
        light_mode=_light_mode(value),
        raw=value,
    )


def decode_notification(data: bytes) -> FanState | None:
    """Decode the 4-byte state notified or read from CMD_CHAR: one
    little-endian number (byte 0 flags, byte 1 brightness and warm, byte 2
    timer hours)."""
    if len(data) < 3:
        return None
    return _decode(int.from_bytes(data[:4], "little"), None)


def decode_state_string(text: str) -> FanState | None:
    """Decode the comma-separated string from STATE_CHAR.

    Field 0 = the same number as the 4-byte state; field 7 = series code.
    Returns None for non-state replies (e.g. an error string).
    """
    parts = text.split(",")
    field0 = parts[0].strip()
    if not field0.lstrip("-").isdigit():
        return None
    series = parts[7].strip().upper() if len(parts) > 7 else None
    return _decode(int(field0), series or None)


def _field(parts: list[str], index: int) -> str | None:
    if index >= len(parts):
        return None
    value = parts[index].strip()
    return value if value and value != "END" else None


def _num(parts: list[str], index: int) -> float | None:
    value = _field(parts, index)
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _int(parts: list[str], index: int) -> int | None:
    value = _num(parts, index)
    return int(value) if value is not None else None


@dataclass
class FanDetails:
    """Extra fields of the state string. Meanings are best guesses,
    not yet confirmed (see PROTOCOL.md)."""

    raw: str
    voltage: float | None = None  # field 4: changes with speed
    rpm: int | None = None  # field 6: changes with speed
    restarts: int | None = None  # field 9: +1 after a Wi-Fi reset
    runtime_s: int | None = None  # field 11
    current: float | None = None  # field 15
    board_temp: float | None = None  # field 16, degrees C
    wifi_configured: bool | None = None  # field 17: 0 -> 1 after a credential write


def decode_details(text: str) -> FanDetails | None:
    """Decode the extra fields of the state string; None if it isn't one."""
    parts = text.split(",")
    if not parts[0].strip().lstrip("-").isdigit():
        return None
    wifi = _int(parts, 17)
    return FanDetails(
        raw=text.strip(),
        voltage=_num(parts, 4),
        rpm=_int(parts, 6),
        restarts=_int(parts, 9),
        runtime_s=_int(parts, 11),
        current=_num(parts, 15),
        board_temp=_num(parts, 16),
        wifi_configured=None if wifi is None else bool(wifi),
    )
