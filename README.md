# aioatombergfan

Local **Bluetooth LE** control for Atomberg smart fans. No cloud, no account.

Verified on an **Atomberg R1 (Renesa)**. The protocol was reverse-engineered from a
real device; it should fit other fans in the same family but only the R1 is confirmed.

## Install
```bash
pip install aioatombergfan
```

## CLI
```bash
aioatombergfan scan                 # list fans in range (device_id, series, address)
aioatombergfan status               # current state
aioatombergfan speed 3              # speed 1-6 (6 = boost); also powers on
aioatombergfan power on|off
aioatombergfan led on|off
aioatombergfan sleep on|off
aioatombergfan timer 0|1|2|3|6      # hours
aioatombergfan identify             # blink the speed LEDs, then restore them
aioatombergfan monitor              # stream live state, including remote-control changes
```
Add `--id <device_id>` when more than one fan is in range.

## Library
```python
import asyncio
from aioatombergfan import AtombergFan, discover

async def main():
    fans = await discover()
    dev, series = next(iter(fans.values()))
    async with AtombergFan(dev, series) as fan:
        fan.add_callback(print)
        await fan.set_speed(3)
        await asyncio.sleep(2)

asyncio.run(main())
```

## How it works
- Commands are plain JSON written to the command characteristic. Each command sets **one**
  setting; the fan ignores a command that carries two. `set_speed` powers the fan on if it
  was off.
- Connect-on-demand by default: the link opens for an operation and closes as soon as it's
  done, unless another operation is already waiting for it. Nothing is ever subscribed on
  the fan.
- The fan never frees a subscription that is still on when a link closes. After a few of
  them it stops answering until it's power-cycled. Bluetooth stacks switch on Service
  Changed indications on every connection, which counts as one. Through an ESPHome proxy
  they are switched off right after connecting, within 2 seconds (not retried: a failure
  is logged as an error and the command goes ahead). BlueZ (a local adapter) doesn't allow
  that, so a fan used through one can stop answering after a few connections.
- Through an ESPHome proxy, every link asks the proxy to forward the fan's notifications.
  That writes nothing to the fan (it notifies after every change anyway). The request gets
  2 seconds, or less if the connect limit is nearer. If it fails, commands are confirmed by
  reading back, and the next exchange asks again.
- Setting a link up is part of connecting: a 0.5 second pause, the Service Changed
  switch-off and the forwarding request all count against the connect limit. A link that
  comes up after everyone stopped waiting is set up the same way, then closed.
- A background exchange (`async_refresh` with nobody waiting) waits for its turn, then
  gets 25 seconds for the link. If nothing else is waiting for that link by then, the
  attempt is cancelled, which also stops the connect library's retries.
- A command someone is waiting for gets 5 seconds for a turn and the link, set up, then 5
  seconds for its acknowledgement (the write response). If the link isn't up in time, the
  attempt goes on and a later command can use it. It updates the state on its
  acknowledgement, and the caller gets its answer then. The command is then confirmed
  before the link closes:
  - through a proxy, by the fan's notification showing the change, within 0.5 seconds of
    the acknowledgement (the fan notifies 70 to 190 ms after a command);
  - otherwise, or through a local adapter, by reading the 4-byte state back;
  - not at all if another command is already waiting: that one confirms instead.

  A command that wasn't acknowledged is read back anyway, in case the fan acted.
- Reads: a full read (`async_refresh`) reads the state string (extra details), then the
  4-byte state (every control). A read-back after a command reads the 4-byte state only.
  Each read gets 5 seconds to answer.
- A new connection never starts within 0.2 seconds of a link to the same fan going down, however
  it went down and whatever starts the next one.
- Pass `persistent=True` for an always-open link. Through an ESPHome proxy it asks the
  proxy to forward the fan's notifications, so every change, including those made with the
  physical remote, arrives at once. Through BlueZ there are no notifications.

## Limits
- **Untested:** whether the fan accepts a second BLE connection while one is open. If your
  phone cannot connect while this holds the link, use the default connect-on-demand mode.
- Wi-Fi control is intentionally left out: the R1 drops its Wi-Fi unless it reaches the
  vendor cloud, so BLE is the local path.

## Development
```bash
pip install -e .[dev]
mypy --strict aioatombergfan
pytest -q
```

## License
LGPL-3.0-or-later.
