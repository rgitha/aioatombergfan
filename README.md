# aioatombergfan

Local control for Atomberg smart fans over **Bluetooth LE** or **Wi-Fi**. No cloud, no account.

Verified on an **Atomberg R1 (Renesa)**. The protocol was reverse-engineered from a
real device; other series follow the vendor's developer documentation and aren't
confirmed. `model(series)` gives each series' name and what it accepts:

| Series | Model | Brightness | Colour | Extras |
|---|---|---|---|---|
| R1 | Renesa / Renesa+ / Studio+ | | | |
| I2 | Aris | | | |
| K1 | Erica | | | |
| R2, R3, R4, R6 | Renesa / Renesa+ / Studio+ | | | motion |
| R5 | Renesa Fusion | | | motion |
| I3, I4 | Aris Gladius | | | motion |
| M1, M2 | Aris Contour | ✓ | | |
| M3 | Aris Contour | ✓ | | motion |
| S1, S2 | Renesa Elite / Studio Nexus | ✓ | | |
| S3 | Renesa Elite / Studio Nexus | ✓ | | motion |
| I1, I5 | Aris Starlight | ✓ | ✓ | |
| O1 | Emperion Magna | ✓ | ✓ | motion, buzzer |

Every fan has the LED. Motion extras are reverse, breeze mode, speed trim, motor lock,
custom timer, sweep and mop. An unknown series gets the basic controls.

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

## Wi-Fi
```python
import asyncio
from aioatombergfan import AtombergWifiFan, WifiListener, wifi

async def main():
    listener = WifiListener()
    await listener.async_start()
    fans = await wifi.async_scan(listener)          # device_id -> WifiMessage
    device_id, message = next(iter(fans.items()))
    fan = AtombergWifiFan(device_id, message.series, listener=listener)
    fan.start()
    fan.handle_message(message)                     # the IP address the scan heard
    await fan.set_speed(3)
    fan.stop()
    listener.close()

asyncio.run(main())
```
- A fan must already be set up on Wi-Fi, on the same network as the host.
- `AtombergWifiFan` has the same command and read methods as `AtombergFan`. `device_id` is
  the fan's Wi-Fi MAC address, which is also part of the fan's Bluetooth name, so both
  routes identify the same fan.
- Commands are the same JSON as over Bluetooth, sent to the fan's IP address on UDP port
  5600. The fan doesn't acknowledge them.
- The fan broadcasts on UDP port 5625: a presence beacon `<device_id>_<series>`, and
  hex-encoded JSON with `device_id` and `state_string` (the same string a Bluetooth read
  returns). A relay may put a `PROXY TCP4` line in front of a message. The fan's IP address
  is taken from each broadcast.
- One `WifiListener` serves every fan: it binds port 5625 (with port reuse, as other
  software binds it too), hands each message to the fan with that `device_id` and sends
  commands. `wifi.async_scan` lists the fans heard within 3 seconds.
- A command is confirmed by a broadcast showing the change within 2 seconds. If none
  arrives, one `{"read":1}` is sent and the state broadcast waited for 2 seconds more;
  otherwise `CommandNotConfirmed` is raised. A command is never resent, so a lost
  confirmation can't apply it twice.
- A read sends `{"read":1}` and waits up to 5 seconds for the state broadcast. A state
  broadcast counts as a full read (`last_read`) at most once a minute.
- The fan is heard while a broadcast arrived within the last 12 seconds.
- Untested on a real fan: the fans tested so far send nothing on the local network without
  the vendor's cloud.

## How it works (Bluetooth)
- Commands are plain JSON written to the command characteristic. Each command sets **one**
  setting; the fan ignores a command that carries two. `set_speed` powers the fan on if it
  was off. `set_light` turns the light on with a brightness and/or colour as several
  writes in one operation (`led` first if it's off).
- Brightness and colour are read from the 4-byte state. The extras aren't in the state the
  fan reports, so `extras` keeps what was last acknowledged.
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
- **Untested:** Wi-Fi control. The R1 sends nothing on the local network without the vendor
  cloud, so Bluetooth is the tested local path.
- The CLI is Bluetooth only.

## Development
```bash
pip install -e .[dev]
mypy --strict aioatombergfan
pytest -q
```

## License
LGPL-3.0-or-later.
