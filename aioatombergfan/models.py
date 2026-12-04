"""Fan series: model names and what each accepts.

From the vendor's developer documentation ("What each series accepts").
Only the R1 is verified. Every fan has the LED; an unknown series gets the
basic controls only.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Model:
    name: str
    brightness: bool = False
    colour: bool = False
    # reverse, breeze mode, speed trim, motor lock, custom timer, sweep, mop
    motion_extras: bool = False
    buzzer: bool = False


_RENESA = "Renesa / Renesa+ / Studio+"
_CONTOUR = "Aris Contour"
_ELITE = "Renesa Elite / Studio Nexus"
_STARLIGHT = "Aris Starlight"

MODELS: dict[str, Model] = {
    "R1": Model(_RENESA),
    "I2": Model("Aris"),
    "K1": Model("Erica"),
    "R2": Model(_RENESA, motion_extras=True),
    "R3": Model(_RENESA, motion_extras=True),
    "R4": Model(_RENESA, motion_extras=True),
    "R5": Model("Renesa Fusion", motion_extras=True),
    "R6": Model(_RENESA, motion_extras=True),
    "I3": Model("Aris Gladius", motion_extras=True),
    "I4": Model("Aris Gladius", motion_extras=True),
    "M1": Model(_CONTOUR, brightness=True),
    "M2": Model(_CONTOUR, brightness=True),
    "M3": Model(_CONTOUR, brightness=True, motion_extras=True),
    "S1": Model(_ELITE, brightness=True),
    "S2": Model(_ELITE, brightness=True),
    "S3": Model(_ELITE, brightness=True, motion_extras=True),
    "I1": Model(_STARLIGHT, brightness=True, colour=True),
    "I5": Model(_STARLIGHT, brightness=True, colour=True),
    "O1": Model(
        "Emperion Magna", brightness=True, colour=True, motion_extras=True, buzzer=True
    ),
}


def model(series: str | None) -> Model:
    """The series' model; an unknown one is named by its code (or "Fan")."""
    code = (series or "").strip().upper()
    return MODELS.get(code) or Model(code or "Fan")
