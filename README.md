# Hibiki — iPhone Location Simulator

A local web application for simulating an iPhone's location over USB. Connect one or more iPhones, set a starting point on an interactive map, and control movement with direction and speed.

![iPhone Location Simulator](https://img.shields.io/badge/iOS-17%2B-blue) ![Python](https://img.shields.io/badge/Python-3.10%2B-green) ![License](https://img.shields.io/badge/License-proprietary-grey)

## Features

- **USB device connection**: Detect and connect to iPhones over USB using `pymobiledevice3`
- **Interactive map interface**: Click or right-click to set starting locations using Leaflet + OpenStreetMap
- **Real-time movement simulation**: Move at controlled speeds (up to 20 km/h) in any direction
- **Multi-device support**: Simulate location for multiple iPhones simultaneously with follower offsets
- **Street walk routes**: Generate realistic walking routes using OpenStreetMap routing
- **Live WebSocket updates**: Real-time device status and location tracking
- **Pause/Stop controls**: Full control over simulation state with clear recovery options

## Requirements

- **Python**: 3.10 or newer
- **iPhone**: iOS 17+ (iOS 16 and earlier supported with limitations)
- **Developer Mode**: Must be enabled on the iPhone
- **USB connection**: Trusted device connected over USB
- **Windows**: Apple device drivers installed (for Windows users)
- **Internet**: Required for street walk routing (routing.openstreetmap.de)

### iOS Version Support

| iOS Version | Connection Method | Notes |
|-------------|------------------|-------|
| iOS 17.4+ | USB userspace tunnel | Recommended |
| iOS 17.0-17.3 | USB userspace tunnel | May require Developer Disk Image |
| iOS 16 and earlier | Direct USB | Limited functionality |

## Installation

1. **Clone the repository**:
   ```bash
   git clone <repository-url>
   cd Hibiki
   ```

2. **Install dependencies** using `uv` (recommended):
   ```bash
   uv sync
   ```

   Or using pip:
   ```bash
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

3. **Verify iPhone connection**:
   ```bash
   uv run python -m pymobiledevice3 usbmux list --usb --simple
   ```

## Usage

### Starting the Web App

```bash
uv run poe dev
```

Or directly with uvicorn:
```bash
uv run uvicorn app:app --reload
```

Open `http://127.0.0.1:8000` in your browser.

### Connecting Devices

1. Connect your iPhone over USB
2. Ensure the device is **trusted** and **Developer Mode** is enabled
3. Click **Connect iPhone** (leave UDID blank for the first device)
4. For additional devices, enter their UDID and click Connect

Find device UDIDs with:
```bash
uv run python -m pymobiledevice3 usbmux list --usb --simple
```

### Simulating Location

#### Manual Location
1. Click or right-click the map to set a starting point
2. Optionally use **Use browser location** to set your current position
3. Set direction (0-359°) and speed (0-20 km/h)
4. Click **Start straight** to begin movement

#### Street Walk Route
1. Set direction and speed
2. Click **Start street walk**
3. The app will fetch a walking route from OpenStreetMap and simulate movement along it

*Note: Street walk routes are sent to routing.openstreetmap.de. Your computer's browser location is used as the starting point.*

### Controls

- **Start straight**: Begin movement in the specified direction
- **Start street walk**: Generate and follow a walking route
- **Pause**: Hold the current position
- **Stop and clear**: Stop movement and restore normal location behavior

### Multi-Device Setup

- The first connected device is the **main** iPhone
- Follower devices automatically maintain offsets within 10 meters of the main
- Change the main device using the selector (when movement is paused/stopped)
- Enter UDIDs to add or reconnect specific devices

## API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/state` | GET | Get current app state |
| `/api/location` | POST | Set starting location |
| `/api/connect` | POST | Connect iPhone device |
| `/api/main` | POST | Set main device |
| `/api/start` | POST | Start movement |
| `/api/pause` | POST | Pause movement |
| `/api/stop` | POST | Stop and clear |
| `/api/street-walk` | POST | Start street walk route |
| `/api/events` | WS | WebSocket for live updates |

## Testing

### Run All Tests
```bash
uv run pytest -q tests
```

### Test iPhone Connection
```bash
uv run python tests\test_check_iphone_connection.py
```

### Test Location Simulation
```bash
uv run python tests\test_iphone_location.py
```

### Test Street Walk Simulation
```bash
uv run python scripts\simulate_street_walk.py --seconds 60 --bearing 180
```

## Project Structure

```
Hibiki/
├── app.py                  # FastAPI backend and WebSocket handler
├── device_worker.py        # iPhone session worker process
├── pyproject.toml          # Project configuration and dependencies
├── requirements.txt        # pip dependencies
├── web/
│   └── index.html          # Frontend UI with Leaflet map
├── scripts/
│   ├── browser_location.py # Browser location utility
│   └── simulate_street_walk.py # Street walk script
└── tests/
    ├── test_app.py         # Backend unit tests
    ├── test_check_iphone_connection.py # Connection test
    ├── test_iphone_location.py # Location simulation test
    └── test_simulate_street_walk.py # Street walk tests
```

## Technical Details

### Geodesic Calculations

The app uses great-circle distance calculations to compute destination points from:
- Starting latitude/longitude
- Bearing (direction in degrees)
- Distance (based on speed and elapsed time)

Earth radius: 6,371,000 meters  
Update interval: 1 second  
Max speed: 20 km/h

### iOS Version Handling

- **iOS < 17**: Uses `DtSimulateLocation` service directly over USB
- **iOS ≥ 17**: Uses `UserspaceRsdTunnel` with Developer Visual Tools (DVT) for location simulation

### Process Architecture

Each iPhone device session runs in its own worker process to support the iOS 17+ userspace tunnel limitation (one tunnel per process).

## Troubleshooting

### Connection Issues

**"Device not trusted"**: On iPhone, go to Settings > General > VPN & Device Management and trust the computer.

**"Developer Mode not enabled"**: Enable Developer Mode in Settings > Privacy & Security > Developer Mode.

**"iPhone did not report a device identifier"**: Reconnect the USB cable and retry.

### Location Simulation Issues

**Clear fails after disconnect**: Reconnect the iPhone and use **Retry clear** button.

**iOS 17+ tunnel errors**: Ensure iOS 17.4+ for USB userspace tunnel support.

**Movement not updating**: Check that Developer Mode is still enabled and the device remains connected.

### Browser Issues

**Location permission denied**: Allow location access in browser settings.

**"Getting your location timed out"**: Check network connectivity and retry.

**HTTPS required**: Browser location requires HTTPS or localhost.

## Limitations

- Simulates location for compatible iOS services only
- Does not change physical GPS hardware
- Browser location provides computer's approximate position, not iPhone's GPS
- Street walk routing depends on OpenStreetMap data availability
- Device compatibility varies by iOS version and model

## Dependencies

- [FastAPI](https://fastapi.tiangolo.com/) - Web framework
- [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) - iPhone USB communication (GPL-3.0)
- [Uvicorn](https://www.uvicorn.org/) - ASGI server
- [Leaflet](https://leafletjs.com/) - Map library
- [OpenStreetMap](https://www.openstreetmap.org/) - Map tiles and routing

## License

This project uses `pymobiledevice3` which is licensed under GPL-3.0. Review its license before distributing this application.

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Run tests: `uv run pytest -q tests`
5. Submit a pull request

## Acknowledgments

- [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) team for iPhone USB communication
- [OpenStreetMap](https://www.openstreetmap.org/) contributors for map data and routing
- [Leaflet](https://leafletjs.com/) for the map library

---

**Note**: This tool is intended for development and testing purposes. Use responsibly and in compliance with applicable laws and regulations.
