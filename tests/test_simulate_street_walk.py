import asyncio
import io
import json
import math
import threading
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts import simulate_street_walk as walk


def street_route():
    return walk.StreetRoute.from_coordinates([
        [0, 0], [0.001, 0], [0.001, 0.002], [0.003, 0.002],
    ])


def test_route_follows_corner_and_skips_duplicate_points():
    route = walk.StreetRoute.from_coordinates([
        [0, 0], [0, 0], [0.001, 0], [0.001, 0.002],
    ])
    corner = route.cumulative_metres[1]
    before = route.position_at(corner - 10)
    after = route.position_at(corner + 10)
    assert before[0] == pytest.approx(0, abs=1e-10)
    assert before[1] < 0.001
    assert after[0] > 0
    assert after[1] == pytest.approx(0.001)
    assert walk.distance_metres(route.points[1], after) == pytest.approx(10)
    assert route.position_at(route.cumulative_metres[-1]) == route.points[-1]
    with pytest.raises(ValueError, match="outside"):
        route.position_at(route.cumulative_metres[-1] + 1)


def test_route_interpolation_crosses_dateline():
    route = walk.StreetRoute.from_coordinates([[179.999, 0], [-179.999, 0]])
    halfway = route.position_at(route.cumulative_metres[-1] / 2)
    assert abs(halfway[1]) == pytest.approx(180)
    assert halfway[0] == pytest.approx(0)


@pytest.mark.parametrize("coordinates", [
    [], [[0, 0], [0, 0]], [[0, 0], [181, 0]],
    [[0, 0], [0, math.nan]], [[0, 0], [True, 1]],
])
def test_route_rejects_invalid_geometry(coordinates):
    with pytest.raises(ValueError):
        walk.StreetRoute.from_coordinates(coordinates)


def test_speed_changes_and_distance_is_integrated_at_boundaries():
    interval_distances = [
        walk.travelled_metres(end) - walk.travelled_metres(end - 5)
        for end in (5, 10, 15, 20, 25, 30)
    ]
    assert [distance * 3.6 / 5 for distance in interval_distances] == pytest.approx(
        [19, 20, 18, 19, 20, 18]
    )
    assert walk.travelled_metres(10.5) == pytest.approx((19 * 5 + 20 * 5 + 18 * 0.5) / 3.6)
    assert walk.travelled_metres(30) == pytest.approx(19 * 30 / 3.6)


@pytest.mark.parametrize("set_delay", [0, 1.4])
def test_walk_obeys_duration_and_holds_final_position_until_enter(monkeypatch, set_delay):
    clock = [0.0]
    samples = []

    async def sleep(seconds):
        clock[0] += seconds

    class Simulator:
        cleared = False

        async def set(self, latitude, longitude):
            samples.append((clock[0], (latitude, longitude)))
            clock[0] += set_delay

        async def clear(self):
            self.cleared = True

    monkeypatch.setattr(walk.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(walk.asyncio, "sleep", sleep)
    route = street_route()
    simulator = Simulator()

    async def press_enter():
        assert not simulator.cleared
        assert samples[-1][1] == pytest.approx(route.position_at(walk.travelled_metres(10.5)))

    monkeypatch.setattr(walk, "wait_for_enter", press_enter)
    asyncio.run(walk.simulate_walk(simulator, route, 10.5))
    assert simulator.cleared
    assert samples[0][1] == route.points[0]
    assert samples[-1][1] == pytest.approx(route.position_at(walk.travelled_metres(10.5)))
    for timestamp, position in samples[1:]:
        elapsed = min(10.5, timestamp - set_delay)
        assert position == pytest.approx(route.position_at(walk.travelled_metres(elapsed)))
    if set_delay == 0:
        assert clock[0] == 10.5
        assert len(samples) == 12


@pytest.mark.parametrize("clear_fails", [False, True])
def test_walk_clears_after_update_failure_and_reports_clear_failure(clear_fails, capsys):
    class Simulator:
        cleared = False

        async def set(self, latitude, longitude):
            raise OSError("update disconnected")

        async def clear(self):
            self.cleared = True
            if clear_fails:
                raise OSError("clear disconnected")

    simulator = Simulator()
    with pytest.raises(OSError, match="clear disconnected" if clear_fails else "update disconnected"):
        asyncio.run(walk.simulate_walk(simulator, street_route(), 30))
    assert simulator.cleared
    if clear_fails:
        assert "location state is unknown" in capsys.readouterr().err


def test_walk_clears_when_cancelled(monkeypatch):
    class Simulator:
        cleared = False

        async def set(self, latitude, longitude):
            pass

        async def clear(self):
            self.cleared = True

    async def cancelled_sleep(seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr(walk.asyncio, "sleep", cancelled_sleep)
    simulator = Simulator()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(walk.simulate_walk(simulator, street_route(), 30))
    assert simulator.cleared


@pytest.mark.parametrize("input_error", [None, EOFError(), OSError("input unavailable")])
def test_enter_wait_reads_terminal_and_reports_input_errors(monkeypatch, input_error):
    prompts = []

    def read_input(prompt):
        prompts.append(prompt)
        if input_error is not None:
            raise input_error
        return ""

    monkeypatch.setattr("builtins.input", read_input)
    if input_error is None:
        asyncio.run(walk.wait_for_enter())
    else:
        expected_error = RuntimeError if isinstance(input_error, EOFError) else OSError
        with pytest.raises(expected_error):
            asyncio.run(walk.wait_for_enter())
    assert "Holding final position" in prompts[0]
    assert "Press Enter" in prompts[0]


def test_enter_wait_keeps_event_loop_responsive_and_can_be_cancelled(monkeypatch):
    reading = threading.Event()
    release = threading.Event()

    def read_input(prompt):
        reading.set()
        assert release.wait(timeout=5)
        return ""

    async def scenario():
        task = asyncio.create_task(walk.wait_for_enter())

        async def wait_for_reader():
            while not reading.is_set():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_reader(), timeout=1)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr("builtins.input", read_input)
    try:
        asyncio.run(scenario())
    finally:
        release.set()


@pytest.mark.parametrize("wait_error", [asyncio.CancelledError(), RuntimeError("Terminal input closed")])
def test_walk_resets_if_cancelled_or_input_fails_while_holding(monkeypatch, wait_error):
    clock = [0.0]
    route = street_route()

    class Simulator:
        cleared = False
        positions = []

        async def set(self, latitude, longitude):
            self.positions.append((latitude, longitude))

        async def clear(self):
            self.cleared = True

    simulator = Simulator()

    async def sleep(seconds):
        clock[0] += seconds

    async def interrupted_wait():
        assert not simulator.cleared
        assert simulator.positions[-1] == pytest.approx(route.position_at(walk.travelled_metres(1)))
        raise wait_error

    monkeypatch.setattr(walk.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(walk.asyncio, "sleep", sleep)
    monkeypatch.setattr(walk, "wait_for_enter", interrupted_wait)
    with pytest.raises(type(wait_error)):
        asyncio.run(walk.simulate_walk(simulator, route, 1))
    assert simulator.cleared


def test_fetch_uses_walking_profile_full_geometry_and_lon_lat_order(monkeypatch):
    def urlopen(request, timeout):
        url = urlsplit(request.full_url)
        assert "/routed-foot/route/v1/foot/10.0000000,1.0000000;" in url.path
        assert parse_qs(url.query)["overview"] == ["full"]
        assert parse_qs(url.query)["geometries"] == ["geojson"]
        assert timeout == 30
        return io.BytesIO(json.dumps({
            "code": "Ok",
            "routes": [{"geometry": {
                "type": "LineString", "coordinates": [[10, 1], [10.003, 1]],
            }}],
        }).encode())

    monkeypatch.setattr(walk, "urlopen", urlopen)
    route = walk.fetch_street_route(1, 10, 30, 90)
    assert route.points[0] == (1, 10)
    assert route.cumulative_metres[-1] > 20 / 3.6 * 30


@pytest.mark.parametrize("response, message", [
    ({"code": "NoRoute", "message": "No walking route"}, "NoRoute"),
    ({"code": "Ok", "routes": []}, "invalid path"),
    ({"code": "Ok", "routes": [{"geometry": {
        "type": "LineString", "coordinates": [[0, 0], [0.0001, 0]],
    }}]}, "too short"),
    ({"code": "Ok", "routes": [{"geometry": {
        "type": "LineString", "coordinates": [[1, 1], [1.01, 1]],
    }}]}, "Nearest route"),
])
def test_fetch_reports_route_errors_without_falling_back(monkeypatch, response, message):
    monkeypatch.setattr(walk, "urlopen", lambda *args, **kwargs: io.BytesIO(json.dumps(response).encode()))
    with pytest.raises((RuntimeError, ValueError), match=message):
        walk.fetch_street_route(0, 0, 30, 90)


def test_fetch_reports_http_routing_error_details(monkeypatch):
    def urlopen(request, timeout):
        body = io.BytesIO(json.dumps({
            "code": "NoSegment", "message": "Could not find a matching segment for coordinate 1",
        }).encode())
        raise HTTPError(request.full_url, 400, "Bad Request", {}, body)

    monkeypatch.setattr(walk, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match="HTTP 400.*NoSegment.*matching segment"):
        walk.fetch_street_route(1, 10, 30, 90)


def test_fetch_preserves_http_error_for_non_json_response(monkeypatch):
    def urlopen(request, timeout):
        raise HTTPError(request.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"unavailable"))

    monkeypatch.setattr(walk, "urlopen", urlopen)
    with pytest.raises(HTTPError, match="503"):
        walk.fetch_street_route(1, 10, 30, 90)


@pytest.mark.parametrize("option, value", [
    ("--seconds", "0"), ("--seconds", "-1"), ("--seconds", "nan"),
    ("--seconds", "inf"), ("--bearing", "360"), ("--bearing", "-1"),
])
def test_cli_rejects_invalid_settings_before_browser_access(monkeypatch, option, value):
    monkeypatch.setattr(walk.sys, "argv", ["simulate_street_walk.py", option, value])
    monkeypatch.setattr(walk, "computer_location", lambda: pytest.fail("Browser should not open"))
    with pytest.raises(SystemExit) as exc:
        walk.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("arguments, seconds, bearing, udid", [
    ([], 30, 45, None),
    (["--seconds", "12.5", "--bearing", "180", "--udid", "test-device"], 12.5, 180, "test-device"),
])
def test_main_passes_browser_location_and_configuration_to_device(monkeypatch, arguments, seconds, bearing, udid):
    monkeypatch.setattr(walk.sys, "argv", ["simulate_street_walk.py", *arguments])
    monkeypatch.setattr(walk, "computer_location", lambda: (1.25, 2.5, 30))
    monkeypatch.setattr(walk.random, "random", lambda: 0.125)
    start = (1.25, 2.5)
    end = walk.destination_point(*start, bearing, 100)
    snapped = walk.destination_point(*end, 90, 20)
    destination = walk.destination_point(*snapped, bearing, 500)
    street = walk.StreetRoute.from_coordinates([
        [snapped[1], snapped[0]], [destination[1], destination[0]],
    ])

    def fetch(latitude, longitude, duration, direction):
        assert (latitude, longitude) == pytest.approx(end)
        assert (duration, direction) == (seconds, bearing)
        return street

    async def run(device_id, received_route, duration):
        assert (device_id, duration) == (udid, seconds)
        assert received_route.points == [start, end, *street.points]
        assert received_route.cumulative_metres[1] == pytest.approx(100)
        assert received_route.cumulative_metres[2] == pytest.approx(120)
        assert received_route.position_at(50) == pytest.approx(
            walk.destination_point(*start, bearing, 50)
        )
        assert received_route.position_at(110) == pytest.approx(
            walk.destination_point(*end, 90, 10)
        )
        assert received_route.position_at(130) == pytest.approx(street.position_at(10))

    monkeypatch.setattr(walk, "fetch_street_route", fetch)
    monkeypatch.setattr(walk, "run_walk", run)
    assert walk.main() == 0


def test_initial_leg_handles_street_start_at_its_endpoint():
    start = (0.0, 0.0)
    end = walk.destination_point(*start, 90, 100)
    destination = walk.destination_point(*end, 0, 200)
    street = walk.StreetRoute.from_coordinates([
        [end[1], end[0]], [destination[1], destination[0]],
    ])
    route = walk.add_initial_leg(start, end, street)
    assert route.points == [start, end, destination]
    assert route.position_at(110) == pytest.approx(street.position_at(10))
