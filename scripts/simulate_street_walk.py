r"""Simulate a USB-connected iPhone moving along an OpenStreetMap walking route.

Run from the project root:
    .\.venv\Scripts\python.exe scripts\simulate_street_walk.py
    .\.venv\Scripts\python.exe scripts\simulate_street_walk.py --seconds 90 --bearing 180

Defaults can also be edited below. Speed cycles through 19, 20, and 18 km/h,
changing every five seconds. These requested speeds are faster than normal walking.
The browser supplies this COMPUTER's approximate location, not the iPhone's GPS.
Allow browser location access. Coordinates are sent to routing.openstreetmap.de
to obtain a walking route on mapped streets/footpaths. Internet access is required.
The walk starts at the browser location, travels 100 metres in a random direction,
then joins a street route near that point. A straight connector bridges any gap
to the snapped route. --bearing overrides the random direction (0 north, 90 east,
180 south, 270 west) and also chooses the approximate street route destination.
If no sufficiently long nearby route exists, retry with another bearing.
Routing errors include the service's response when available.

Developer Mode and pymobiledevice3 are required, as in test_iphone_location.py.
iOS 17+ uses the USB userspace tunnel (requires iOS 17.4+); older iOS may need
a mounted Developer Disk Image. Close other iPhone location simulators first.
Updates occur about once per second, with a final fractional-second update.
The duration covers both the initial leg and street walk, excluding setup,
waiting for Enter, and cleanup. Short durations may end before reaching the street
route. Device latency can delay updates. After movement,
the final simulated position is held until you press Enter in the terminal.
Enter resets the location and exits; errors and Ctrl+C also request a reset.
Verify normal location on the iPhone. If clearing fails, reconnect and retry:
    .\.venv\Scripts\python.exe -m pymobiledevice3 developer dvt simulate-location clear --udid DEVICE_UDID
"""

import argparse
import asyncio
import bisect
import json
import math
import queue
import random
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from pymobiledevice3.exceptions import PyMobileDevice3Exception

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import EARTH_RADIUS_METRES, destination_point, open_device_session
from scripts.browser_location import computer_location


DEFAULT_SECONDS = 1500.0
INITIAL_LEG_METRES = 100.0
SPEED_CHANGE_SECONDS = 5.0
SPEEDS_KMH = (19.0, 20.0, 18.0)
ROUTE_ENDPOINT = "https://routing.openstreetmap.de/routed-foot/route/v1/foot"
MAX_SNAP_METRES = 100.0

Position = tuple[float, float]


class Simulator(Protocol):
    async def set(self, latitude: float, longitude: float) -> None: ...

    async def clear(self) -> None: ...


def distance_metres(start: Position, end: Position) -> float:
    lat1, lat2 = math.radians(start[0]), math.radians(end[0])
    dlat = lat2 - lat1
    dlon = math.radians(end[1] - start[1])
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_METRES * math.asin(math.sqrt(min(1.0, max(0.0, value))))


@dataclass
class StreetRoute:
    points: list[Position]
    cumulative_metres: list[float]

    @classmethod
    def from_coordinates(cls, coordinates: object) -> "StreetRoute":
        if not isinstance(coordinates, list) or len(coordinates) < 2:
            raise ValueError("Routing service returned no usable path.")
        points: list[Position] = []
        cumulative = [0.0]
        for coordinate in coordinates:
            if not isinstance(coordinate, list) or len(coordinate) != 2:
                raise ValueError("Routing service returned invalid coordinates.")
            lon, lat = coordinate
            if (
                isinstance(lat, bool) or isinstance(lon, bool)
                or not isinstance(lat, (float, int)) or not isinstance(lon, (float, int))
                or not math.isfinite(lat) or not math.isfinite(lon)
                or not -90 <= lat <= 90 or not -180 <= lon <= 180
            ):
                raise ValueError("Routing service returned invalid coordinates.")
            point = (float(lat), float(lon))
            if points:
                length = distance_metres(points[-1], point)
                if length == 0:
                    continue
                cumulative.append(cumulative[-1] + length)
            points.append(point)
        if len(points) < 2:
            raise ValueError("Routing service returned a zero-length path.")
        return cls(points, cumulative)

    def position_at(self, metres: float) -> Position:
        if not math.isfinite(metres) or not 0 <= metres <= self.cumulative_metres[-1]:
            raise ValueError("Requested distance is outside the street route.")
        if metres == self.cumulative_metres[-1]:
            return self.points[-1]
        index = bisect.bisect_right(self.cumulative_metres, metres) - 1
        start, end = self.points[index:index + 2]
        lat1, lat2 = math.radians(start[0]), math.radians(end[0])
        dlon = math.radians(end[1] - start[1])
        bearing = math.degrees(math.atan2(
            math.sin(dlon) * math.cos(lat2),
            math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon),
        ))
        return destination_point(*start, bearing, metres - self.cumulative_metres[index])


def fetch_street_route(latitude: float, longitude: float, seconds: float, bearing: float) -> StreetRoute:
    required_metres = max(SPEEDS_KMH) / 3.6 * seconds
    destination = destination_point(latitude, longitude, bearing, max(300.0, required_metres * 1.5))
    coordinates = f"{longitude:.7f},{latitude:.7f};{destination[1]:.7f},{destination[0]:.7f}"
    query = urlencode({
        "overview": "full", "geometries": "geojson", "alternatives": "false",
        "steps": "false", "radiuses": f"{MAX_SNAP_METRES};{MAX_SNAP_METRES}",
    })
    request = Request(
        f"{ROUTE_ENDPOINT}/{coordinates}?{query}",
        headers={"User-Agent": "Hibiki-iPhone-location-simulator/0.1"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            data = json.load(response)
    except HTTPError as exc:
        try:
            with exc:
                error = json.load(exc)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise exc
        if isinstance(error, dict) and isinstance(error.get("code"), str) and error["code"] != "Ok":
            raise RuntimeError(
                f"Walking route failed (HTTP {exc.code}): {error['code']}: {error.get('message', 'No route.')}"
            ) from exc
        raise
    if not isinstance(data, dict):
        raise ValueError("Routing service returned an invalid response.")
    if data.get("code") != "Ok":
        raise RuntimeError(f"Walking route failed: {data.get('code')}: {data.get('message', 'No route.')}")
    try:
        geometry = data["routes"][0]["geometry"]
        if geometry["type"] != "LineString":
            raise ValueError("Routing service returned an invalid geometry.")
        route = StreetRoute.from_coordinates(geometry["coordinates"])
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("Routing service returned an invalid path.") from exc
    snap = distance_metres((latitude, longitude), route.points[0])
    if snap > MAX_SNAP_METRES:
        raise RuntimeError(f"Nearest route is {snap:.0f} m away, beyond the {MAX_SNAP_METRES:.0f} m limit.")
    if route.cumulative_metres[-1] < required_metres:
        raise RuntimeError("Walking route is too short for this duration; retry with another --bearing.")
    print(f"Walking route: {route.cumulative_metres[-1]:.0f} m; start snapped {snap:.0f} m.", flush=True)
    return route


def add_initial_leg(start: Position, end: Position, route: StreetRoute) -> StreetRoute:
    points = [start, end, *route.points]
    return StreetRoute.from_coordinates([[longitude, latitude] for latitude, longitude in points])


def travelled_metres(elapsed: float) -> float:
    cycle_seconds = SPEED_CHANGE_SECONDS * len(SPEEDS_KMH)
    cycles, remainder = divmod(elapsed, cycle_seconds)
    distance = cycles * sum(SPEEDS_KMH) * SPEED_CHANGE_SECONDS / 3.6
    for speed in SPEEDS_KMH:
        interval = min(remainder, SPEED_CHANGE_SECONDS)
        distance += interval * speed / 3.6
        remainder -= interval
    return distance


async def wait_for_enter() -> None:
    result: queue.Queue[str | EOFError | OSError] = queue.Queue()

    def read_enter() -> None:
        try:
            result.put(input("Movement finished. Holding final position. Press Enter to reset location and exit.\n"))
        except (EOFError, OSError) as exc:
            result.put(exc)

    # A daemon reader keeps the tunnel responsive and cannot delay Ctrl+C shutdown.
    threading.Thread(target=read_enter, daemon=True).start()
    while result.empty():
        await asyncio.sleep(0.1)
    response = result.get_nowait()
    if isinstance(response, EOFError):
        raise RuntimeError("Terminal input closed while waiting for Enter; resetting location.") from response
    if isinstance(response, OSError):
        raise response


async def simulate_walk(simulator: Simulator, route: StreetRoute, seconds: float) -> None:
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Duration must be finite and greater than zero.")
    if route.cumulative_metres[-1] < max(SPEEDS_KMH) / 3.6 * seconds:
        raise ValueError("Street route is too short for the requested duration.")
    try:
        await simulator.set(*route.points[0])
        start = time.monotonic()
        elapsed = 0.0
        while elapsed < seconds:
            next_update = min(seconds, math.floor(elapsed) + 1.0)
            await asyncio.sleep(max(0.0, start + next_update - time.monotonic()))
            elapsed = min(seconds, time.monotonic() - start)
            metres = travelled_metres(elapsed)
            position = route.position_at(metres)
            await simulator.set(*position)
            speed = SPEEDS_KMH[int(elapsed / SPEED_CHANGE_SECONDS) % len(SPEEDS_KMH)]
            print(
                f"{elapsed:6.1f}/{seconds:g}s | {speed:g} km/h | {metres:.1f} m | "
                f"{position[0]:.7f}, {position[1]:.7f}",
                flush=True,
            )
        await wait_for_enter()
    finally:
        cleared = False
        try:
            await simulator.clear()
            cleared = True
        finally:
            if not cleared:
                print("Clear failed. The iPhone's location state is unknown; retry clearing.", file=sys.stderr)
        print("Clear request sent. Verify normal location on the iPhone.", flush=True)


async def run_walk(udid: str | None, route: StreetRoute, seconds: float) -> None:
    async with open_device_session(udid) as (simulator, details):
        print(f"Connected iPhone: {details['product_type']} (iOS {details['ios_version']}).", flush=True)
        await simulate_walk(simulator, route, seconds)


def positive_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("Seconds must be finite and greater than zero.")
    return seconds


def compass_bearing(value: str) -> float:
    bearing = float(value)
    if not math.isfinite(bearing) or not 0 <= bearing < 360:
        raise argparse.ArgumentTypeError("Bearing must be finite and in [0, 360).")
    return bearing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--udid", help="USB identifier of the iPhone")
    parser.add_argument("--seconds", type=positive_seconds, default=DEFAULT_SECONDS, help="Movement duration (default: %(default)s seconds)")
    parser.add_argument("--bearing", type=compass_bearing, help="Initial direction and approximate street destination (default: random)")
    args = parser.parse_args()
    try:
        print("Browser coordinates will be sent to routing.openstreetmap.de for a walking route.", flush=True)
        latitude, longitude, accuracy = computer_location()
        print(f"Computer location accuracy: approximately {accuracy:.0f} metres.", flush=True)
        bearing = args.bearing if args.bearing is not None else random.random() * 360
        start = (latitude, longitude)
        end = destination_point(latitude, longitude, bearing, INITIAL_LEG_METRES)
        print(f"Initial direction: {bearing:.1f} degrees; straight leg: {INITIAL_LEG_METRES:.0f} m.", flush=True)
        route = fetch_street_route(*end, args.seconds, bearing)
        route = add_initial_leg(start, end, route)
        asyncio.run(run_walk(args.udid, route, args.seconds))
    except (OSError, URLError, ValueError, RuntimeError, PyMobileDevice3Exception) as exc:
        print(f"Street walk failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Street walk interrupted.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
