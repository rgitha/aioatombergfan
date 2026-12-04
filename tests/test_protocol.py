"""Pure-logic tests (no hardware) against the captured R1 frames."""
import pytest

from aioatombergfan import commands, decode_notification, decode_state_string, parse_advert_name
from aioatombergfan.const import TIMER_HOURS_TO_VALUE


def test_advert_name():
    assert parse_advert_name("Atomberg_R1_34cdb0c8cd24") == ("34cdb0c8cd24", "R1")
    assert parse_advert_name("atomberg_S2_34cdb0c8cd24_3") == ("34cdb0c8cd24", "S2")
    assert parse_advert_name("atomberg_i1_34cdb0c8cd24") == ("34cdb0c8cd24", "I1")
    assert parse_advert_name("atomberg_W2_34cdb0c8cd24") is None  # a purifier
    assert parse_advert_name("Atomberg_R_34cdb0c8cd24") is None
    assert parse_advert_name("Atomberg_R1") is None
    assert parse_advert_name("Something") is None
    assert parse_advert_name(None) is None


# Real notifications captured from the fan (byte0 flags, byte2 timer).
@pytest.mark.parametrize("hexstr,power,speed,led,sleep,boost,timer", [
    ("12000000", True, 2, False, False, False, 0),   # on, speed 2
    ("04000000", False, 4, False, False, False, 0),  # off, speed 4 remembered
    ("14000000", True, 4, False, False, False, 0),   # on, speed 4
    ("56000000", True, 6, False, False, True, 0),    # boost (speed 6 + 0x40)
    ("46000000", False, 6, False, False, True, 0),   # off, boost remembered
    ("94000000", True, 4, False, True, False, 0),    # sleep
    ("34000000", True, 4, True, False, False, 0),    # led
    ("14000100", True, 4, False, False, False, 1),   # timer 1h
    ("14000600", True, 4, False, False, False, 6),   # timer 6h
])
def test_decode_notification(hexstr, power, speed, led, sleep, boost, timer):
    s = decode_notification(bytes.fromhex(hexstr))
    assert (s.power, s.speed, s.led, s.sleep, s.boost, s.timer_hours) == (
        power, speed, led, sleep, boost, timer)


def test_decode_state_string():
    # Real read: field0=20 -> on, speed4; field7=series.
    s = decode_state_string("20,1,Z,10,158.80,159,240,R1,565,4,725,END")
    assert s.power and s.speed == 4 and s.series == "R1"
    # field0=1 -> off, speed1
    s2 = decode_state_string("1,1,Z,1,82.82,158,114,R1,546,3,692,END")
    assert not s2.power and s2.speed == 1
    # non-numeric field0 -> not a state frame
    assert decode_state_string("No command detected") is None


def test_commands_one_setting_each():
    assert commands.set_speed(2) == b'{"speed":2}'
    assert commands.set_power(True) == b'{"power":true}'
    assert commands.set_led(False) == b'{"led":false}'
    assert commands.set_timer_hours(6) == b'{"timer":4}'  # 6h -> value 4
    assert commands.read_state() == b'{"read":1}'


def test_command_validation():
    with pytest.raises(ValueError):
        commands.set_speed(7)
    with pytest.raises(ValueError):
        commands.set_timer_hours(5)


def test_timer_map_matches_captures():
    # command value 4 == 6 hours (captured 14-00-06)
    assert TIMER_HOURS_TO_VALUE[6] == 4


def test_decode_details():
    from aioatombergfan import decode_details

    d = decode_details(
        "20,1,Z,10,158.80,159,240,R1,565,4,725,11541641,156802869,27979229,0,0.93,24.00,1,"
        "77142859,0,0,0,323,0,321,END"
    )
    assert d is not None
    assert (d.voltage, d.rpm, d.restarts, d.runtime_s, d.current, d.board_temp, d.wifi_configured) == (
        158.8, 240, 4, 11541641, 0.93, 24.0, True)


def test_decode_details_short_and_bad():
    from aioatombergfan import decode_details

    d = decode_details("20,1,Z,10,82.82,159,114,R1,END")
    assert d is not None and d.rpm == 114 and d.runtime_s is None and d.wifi_configured is None
    assert decode_details("error") is None


# Light bits, from the developer documentation: brightness 0x7F00, cool 0x08,
# warm 0x8000, both daylight.
@pytest.mark.parametrize("hexstr,brightness,mode", [
    ("14000000", 0, None),          # R1: no light bits
    ("3c500000", 80, "cool"),       # led, cool, 80 %
    ("34d00000", 80, "warm"),       # 0x8000 | 80 << 8
    ("3cb20100", 50, "daylight"),   # both, 50 %, timer 1 h
])
def test_decode_light(hexstr, brightness, mode):
    s = decode_notification(bytes.fromhex(hexstr))
    assert (s.brightness, s.light_mode) == (brightness, mode)
    assert s.raw == int.from_bytes(bytes.fromhex(hexstr), "little")


def test_decode_state_string_light_and_timer():
    value = 0x10000 | 0x8000 | (60 << 8) | 0x3C  # timer 1 h, daylight, 60 %, led on speed 4
    s = decode_state_string(f"{value},1,Z,10,158.80,159,240,i1,565,END")
    assert (s.brightness, s.light_mode, s.timer_hours, s.series) == (60, "daylight", 1, "I1")


def test_light_and_extra_commands():
    assert commands.set_brightness(10) == b'{"brightness":10}'
    assert commands.set_light_mode("daylight") == b'{"light_mode":"daylight"}'
    assert commands.set_reverse(True) == b'{"rev_mode":true}'
    assert commands.set_buzzer(False) == b'{"buzzer_status":false}'
    assert commands.set_breeze_mode(3) == b'{"breeze_mode":3}'
    assert commands.set_speed_trim(100) == b'{"rpm_value":100}'
    assert commands.set_motor_lock(True) == b'{"motor_lock":true}'
    assert commands.set_custom_timer(65535) == b'{"custom_timer":65535}'
    assert commands.start_sweep() == b'{"sweep":true}'
    assert commands.start_mop() == b'{"mop":true}'
    for bad in (lambda: commands.set_brightness(9), lambda: commands.set_brightness(101),
                lambda: commands.set_light_mode("red"), lambda: commands.set_breeze_mode(4),
                lambda: commands.set_speed_trim(-1), lambda: commands.set_custom_timer(65536)):
        with pytest.raises(ValueError):
            bad()


def test_models():
    from aioatombergfan import model

    assert model("R1").name == "Renesa / Renesa+ / Studio+" and not model("R1").brightness
    assert model("i1").colour and model("I1").brightness and not model("I1").motion_extras
    assert model("M1").brightness and not model("M1").colour
    assert model("I3").motion_extras and not model("I3").brightness
    assert model("O1").buzzer and model("O1").motion_extras and model("O1").colour
    unknown = model("X9")
    assert unknown.name == "X9" and not (unknown.brightness or unknown.colour or unknown.motion_extras)
    assert model(None).name == "Fan"
