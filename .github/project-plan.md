# iPhone Location Simulator Project Plan

## Goal

Build a local Python application that connects to an iPhone over USB, displays a
simulated location on a map, and moves it at a selected speed and direction.

## Key constraint

The application simulates location for compatible iOS services; it does not
change the physical GPS hardware. Reading the phone's actual GPS position may
require a separate iPhone app with location permission. For the first version,
select the starting location on the map rather than assuming it can be read
automatically.

## Recommended stack

- **iPhone connection:** [pymobiledevice3](https://github.com/doronz88/pymobiledevice3),
  with Developer Mode, device trust, and Windows Apple device drivers.
- **Backend:** Python with FastAPI, running locally.
- **Map:** Leaflet with OpenStreetMap-compatible tiles and attribution.
- **Updates:** WebSocket for live map and device status.

`pymobiledevice3` is GPL-3.0; review its license before distributing the
application. Device compatibility and tunnel setup depend on the iOS version;
verify these early using its
[support matrix](https://doronz88.github.io/pymobiledevice3/guides/ios17-tunnels/).

## Implementation phases

### 1. Prove device connectivity

- Detect the iPhone and check trust and Developer Mode.
- Test setting and clearing one simulated coordinate.
- Confirm the result on the actual device.

For an initial USB and Developer Mode check, run
`.\.venv\Scripts\python.exe tests\test_check_iphone_connection.py` from the project
root. The script's header contains dependency installation instructions. This
check does not verify developer services or location simulation.

For a manual movement check, run
`.\.venv\Scripts\python.exe tests\test_iphone_location.py` and allow the local
browser page to access the computer's location. It simulates a 20-metre movement
north over 10 seconds and requests a clear; verify the result on the iPhone.
The starting position is the computer's approximate browser location, not the
iPhone's GPS. The browser's location provider may use network services. If
clearing fails or the phone disconnects, its location state is unknown.
For iOS 17+, reconnect and retry with
`.\.venv\Scripts\python.exe -m pymobiledevice3 developer dvt simulate-location clear --udid DEVICE_UDID`.
The test's USB userspace tunnel requires iOS 17.4 or newer for iOS 17+ devices.
For automated checks without a device, run
`.\.venv\Scripts\python.exe -m pytest -q tests\test_iphone_location.py`.

### 2. Create the map interface — implemented

- Show connection status, a clickable starting location, and coordinates.
- Display a marker labeled **simulated location**.
- Report errors clearly.

The local MVP is in `app.py` and `web\index.html`. From the project root, run
`uv sync` to install dependencies and `uv run poe dev` to start the app. Open
`http://127.0.0.1:8000`, select a starting point on the map, then connect trusted
iPhones over USB. Leave the UDID blank for the first iPhone; enter the UDID for
each additional iPhone or when reconnecting one. The first is the main iPhone;
choose another in the device selector while movement is paused or stopped. Each
follower keeps a randomly chosen offset within 10 metres of the main position.
Find connected USB device identifiers with
`uv run python -m pymobiledevice3 usbmux list --usb --simple`.
Each device session runs in its own process because the iOS 17+ userspace tunnel
supports only one tunnel per process. The app binds to loopback only and attempts
to clear active simulations on normal shutdown.

### 3. Add movement simulation — implemented

- Provide direction in degrees and speed in km/h (capped at 20 km/h).
- Calculate successive coordinates using elapsed time and a geodesic
  calculation, then send updates to the phone.
- Start with a configurable update interval of one second.

### 4. Add controls and recovery — implemented

- **Start:** begin moving from the selected point.
- **Pause:** hold the last simulated position.
- **Stop and clear:** request restoration of normal location behavior.
- On a device update failure, stop group movement and report which iPhone's
  location state is unknown. Reconnect that iPhone by UDID and use **Retry clear**
  before setting a new location. Stop and clear attempts every connected iPhone;
  verify normal location behavior on each one.

### 5. Test and document — initial unit coverage implemented

- Unit-test coordinate calculations, timing, validation, and disconnect handling.
- Test the full workflow on the target iPhone, including clearing the simulation
  and verifying normal location behavior returns.

Run the app tests and existing device checks with
`.\.venv\Scripts\python.exe -m pytest -q tests`. Real-device validation still
requires the target iPhone; automated unit tests do not verify device behavior.

## MVP acceptance criteria

- The connected iPhone is detected and setup failures are understandable.
- Selecting a map point applies that location on the tested device.
- The map marker and tested device location advance consistently with the chosen
  direction and speed.
- Pause holds the position; stop requests a clear and reports whether it succeeded.
- A disconnect never appears as a successful clear.

## Possible later additions

- Joystick controls.
- Saved locations.
- Routes and GPX playback.
- An optional iPhone companion app for reading actual location.
