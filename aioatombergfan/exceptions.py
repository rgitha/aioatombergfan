"""Exceptions raised by aioatombergfan."""

from __future__ import annotations


class AtombergError(Exception):
    """Base class for all aioatombergfan errors."""


class DeviceBusy(AtombergError):
    """A user request could not get its turn and a link in time.

    Another exchange held the device; the caller should try again.
    """


class NotConnected(AtombergError):
    """An operation ran but the BLE link could not be established."""


class CommandNotConfirmed(AtombergError):
    """A command was sent but the fan didn't acknowledge it in time (no
    write response): it may or may not have acted. The link is closed and
    the state read back."""
