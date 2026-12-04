"""Infrared codes and which buttons set each control."""
import pytest

from aioatombergfan import ir
from aioatombergfan.state import FanState


def state(**kw):
    base = dict(power=False, speed=4, boost=False, led=False, sleep=False, timer_hours=0)
    return FanState(**{**base, **kw})


def test_renesa_codes():
    # The Renesa remote's codes (decoded from its raw captures).
    assert ir.ADDRESS == 0xF300
    assert [ir.CODES[b] for b in (ir.POWER, ir.LED, ir.TIMER, ir.SLEEP)] == [0x91, 0x97, 0x96, 0x8E]
    assert [ir.CODES[ir.SPEEDS[n]] for n in range(1, 7)] == [0x8B, 0x90, 0x8A, 0x93, 0x88, 0x8F]
    assert ir.CODES[ir.BRIGHTNESS_UP] is None  # placeholder


def test_button_for():
    assert ir.button_for(0xF300, 0x91) == ir.POWER
    assert ir.button_for(0xF300, 0x8C) == ir.TIMER_6H
    assert ir.button_for(0x00F3, 0x91) is None
    assert ir.button_for(0xF300, 0x01) is None


def test_toggles_only_when_needed_or_unknown():
    assert ir.power(True, state(power=True)) == []
    assert ir.power(True, state(power=False)) == [ir.POWER]
    assert ir.power(False, None) == [ir.POWER]
    assert ir.led(True, state(led=True)) == [] and ir.led(False, state(led=True)) == [ir.LED]
    assert ir.sleep(True, None) == [ir.SLEEP]
    assert ir.speed(3) == [ir.SPEED_3] and ir.speed(6) == [ir.BOOST]


def test_timer_off_is_6h_then_one_press():
    assert ir.timer(0) == [ir.TIMER_6H, ir.TIMER]


def test_timer_hours_have_their_own_buttons():
    assert [ir.timer(h) for h in (1, 2, 3, 6)] == [
        [ir.TIMER_1H], [ir.TIMER_2H], [ir.TIMER_3H], [ir.TIMER_6H]]
    with pytest.raises(ValueError):
        ir.timer(4)


def test_changes():
    st = state(power=True, led=True, timer_hours=3)
    assert ir.changes(ir.SPEED_2, None) == {"power": True, "speed": 2, "boost": False}
    assert ir.changes(ir.BOOST, st) == {"power": True, "speed": 6, "boost": True}
    assert ir.changes(ir.POWER, st) == {"power": False}
    assert ir.changes(ir.LED, st) == {"led": False}
    assert ir.changes(ir.TIMER, st) == {}  # its own place: not known
    assert ir.changes(ir.TIMER, st, previous=ir.TIMER_6H) == {"timer_hours": 0}
    assert ir.changes(ir.TIMER_2H, None) == {"timer_hours": 2}
    assert ir.changes(ir.POWER, None) == {}
