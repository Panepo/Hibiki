r"""Test simulated iPhone movement using this computer's browser location.

Run manually from the project root:
    .\.venv\Scripts\python.exe tests\test_iphone_location.py [--udid DEVICE_UDID]

Allow location access in the browser, then watch the iPhone's map. The computer's
location may be approximate and is not the iPhone's GPS. The test moves the
simulated position 20 metres north over 10 seconds, then requests a clear.
Developer Mode and the pymobiledevice3 dependency are required. Older iOS
versions may also need a mounted Developer Disk Image. The USB userspace tunnel
requires iOS 17.4 or newer for iOS 17+ devices.

If clearing fails on iOS 17+, reconnect and retry:
    .\.venv\Scripts\python.exe -m pymobiledevice3 developer dvt simulate-location clear --udid DEVICE_UDID
"""

import argparse
import asyncio
import json
import math
import sys
import time
import webbrowser
from pathlib import Path

from packaging.version import Version
from pymobiledevice3.exceptions import PyMobileDevice3Exception
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.simulate_location import DtSimulateLocation

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.browser_location import computer_location

def move_north(latitude: float, longitude: float, metres: float) -> tuple[float, float]:
    angular_distance = metres / 6_371_000
    lat = math.radians(latitude)
    destination_lat = math.asin(
        math.sin(lat) * math.cos(angular_distance)
        + math.cos(lat) * math.sin(angular_distance)
    )
    destination_lon = math.radians(longitude) + math.atan2(
        0.0, math.cos(angular_distance) - math.sin(lat) * math.sin(destination_lat)
    )
    return math.degrees(destination_lat), (math.degrees(destination_lon) + 180) % 360 - 180


async def simulate_movement(simulator, latitude: float, longitude: float) -> None:
    try:
        start = time.monotonic()
        for step in range(11):
            if step:
                await asyncio.sleep(max(0, start + step - time.monotonic()))
            position = move_north(latitude, longitude, 2 * step)
            await simulator.set(*position)
            print(f"Simulated position: {position[0]:.7f}, {position[1]:.7f}", flush=True)
    finally:
        cleared = False
        try:
            await simulator.clear()
            cleared = True
        finally:
            if not cleared:
                print("Clear failed. The iPhone's location state is unknown; retry clearing.", file=sys.stderr)
        print("Clear request sent. Verify normal location on the iPhone.", flush=True)


async def run_device_test(udid: str | None, latitude: float, longitude: float) -> None:
    async with await create_using_usbmux(serial=udid, connection_type="USB", pair_timeout=60) as device:
        if device.all_values.get("DeviceClass") != "iPhone":
            raise RuntimeError("The connected device is not an iPhone.")
        if device.has_developer_mode and not await device.get_developer_mode_status():
            raise RuntimeError("Enable Developer Mode on the iPhone and retry.")
        if Version(device.product_version) < Version("17"):
            await simulate_movement(DtSimulateLocation(device), latitude, longitude)
        else:
            if not device.udid:
                raise RuntimeError("The connected iPhone did not report a device identifier.")
            async with UserspaceRsdTunnel(serial=device.udid, remotepairing_fallback=False) as rsd:
                async with DvtProvider(rsd) as dvt, LocationSimulation(dvt) as simulator:
                    await simulate_movement(simulator, latitude, longitude)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udid", help="USB identifier of the iPhone to test")
    args = parser.parse_args()
    try:
        latitude, longitude, accuracy = computer_location()
        print(f"Computer location accuracy: approximately {accuracy:.0f} metres.")
        asyncio.run(run_device_test(args.udid, latitude, longitude))
    except (OSError, ValueError, RuntimeError, PyMobileDevice3Exception) as exc:
        print(f"Location test failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Location test interrupted.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())


def test_move_north_distance_and_pole_crossing():
    latitude, longitude = move_north(0, 10, 20)
    assert math.isclose(math.radians(latitude) * 6_371_000, 20, abs_tol=0.001)
    assert math.isclose(longitude, 10)
    latitude, longitude = move_north(89.99999, 10, 20)
    assert latitude < 90
    assert math.isclose(longitude, -170)


def test_movement_updates_and_clears(monkeypatch):
    class Simulator:
        def __init__(self):
            self.positions = []
            self.cleared = False

        async def set(self, latitude, longitude):
            self.positions.append((latitude, longitude))

        async def clear(self):
            self.cleared = True

    clock = [0.0]

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)
    simulator = Simulator()
    asyncio.run(simulate_movement(simulator, 0, 10))
    assert clock[0] == 10
    assert len(simulator.positions) == 11
    assert simulator.positions[-1] == move_north(0, 10, 20)
    assert simulator.cleared


def test_movement_clears_after_set_failure():
    class Simulator:
        cleared = False

        async def set(self, latitude, longitude):
            raise OSError("disconnected")

        async def clear(self):
            self.cleared = True

    import pytest

    simulator = Simulator()
    with pytest.raises(OSError, match="disconnected"):
        asyncio.run(simulate_movement(simulator, 0, 0))
    assert simulator.cleared


def test_clear_failure_is_reported(capsys):
    class Simulator:
        async def set(self, latitude, longitude):
            raise OSError("disconnected")

        async def clear(self):
            raise OSError("clear disconnected")

    import pytest

    with pytest.raises(OSError, match="clear disconnected"):
        asyncio.run(simulate_movement(Simulator(), 0, 0))
    assert "location state is unknown" in capsys.readouterr().err


def test_computer_location_receives_browser_result(monkeypatch):
    import threading
    import urllib.request
    from urllib.parse import urlsplit

    def open_browser(url):
        def send_location():
            origin = urlsplit(url)._replace(path="").geturl()
            request = urllib.request.Request(
                url,
                data=json.dumps({"latitude": 1.25, "longitude": -2.5, "accuracy": 30}).encode(),
                headers={"Content-Type": "application/json", "Origin": origin},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                assert response.status == 204

        threading.Thread(target=send_location, daemon=True).start()
        return True

    monkeypatch.setattr(webbrowser, "open", open_browser)
    assert computer_location() == (1.25, -2.5, 30)
