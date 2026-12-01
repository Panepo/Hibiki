import asyncio
import math
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from pydantic import ValidationError

import app
from app import DeviceController, MovementRequest, StreetWalkRequest, destination_point
from scripts import simulate_street_walk as walk


def test_movement_request_rejects_non_finite_values():
    with pytest.raises(ValidationError):
        MovementRequest(latitude=0, longitude=0, bearing=0, speed_kmh=float("nan"))


def test_movement_request_enforces_20_kmh_cap():
    with pytest.raises(ValidationError):
        MovementRequest(latitude=0, longitude=0, bearing=0, speed_kmh=20.1)


@pytest.mark.parametrize("speed", [0, 21, float("nan")])
def test_street_walk_rejects_invalid_speed(speed):
    with pytest.raises(ValidationError):
        StreetWalkRequest(bearing=90, speed_kmh=speed)


def test_street_walk_continues_across_routes_and_pauses(monkeypatch):
    class Simulator:
        def __init__(self):
            self.positions = []

        async def set(self, latitude, longitude):
            self.positions.append((latitude, longitude))

        async def clear(self):
            pass

    async def scenario():
        controller = DeviceController()
        simulator = Simulator()
        start = (1.0, 2.0)
        end = destination_point(*start, 90, 100)
        corner = destination_point(*end, 0, 100)
        destination = destination_point(*corner, 90, 100)
        street = walk.StreetRoute.from_coordinates([
            [end[1], end[0]], [corner[1], corner[0]], [destination[1], destination[0]],
        ])
        calls = []

        @asynccontextmanager
        async def fake_session(udid):
            yield simulator, {"product_type": "iPhone", "ios_version": "17", "udid": "test"}

        def fetch(latitude, longitude, seconds, bearing):
            calls.append((latitude, longitude, seconds, bearing))
            assert (seconds, bearing) == (app.STREET_ROUTE_SECONDS, 90)
            if len(calls) == 1:
                assert (latitude, longitude) == pytest.approx(end)
                return street
            assert (latitude, longitude) == pytest.approx(destination)
            next_end = destination_point(latitude, longitude, 90, 1000)
            return walk.StreetRoute.from_coordinates([
                [longitude, latitude], [next_end[1], next_end[0]],
            ])

        monkeypatch.setattr(app, "open_device_session", fake_session)
        monkeypatch.setattr(app, "UPDATE_INTERVAL_SECONDS", 0.01)
        monkeypatch.setattr(walk, "fetch_street_route", fetch)
        await controller.connect(None)
        await controller.set_location(*start)
        await controller.start_street_walk(StreetWalkRequest(bearing=90, speed_kmh=18))
        route = controller.street_route
        assert route is not None
        assert route.points == [start, end, corner, destination]
        await asyncio.sleep(0.04)
        await controller.pause()
        distance = controller.street_distance
        paused_position = simulator.positions[-1]
        await asyncio.sleep(0.04)
        assert controller.street_distance == distance
        assert simulator.positions[-1] == pytest.approx(route.position_at(distance))
        with pytest.raises(RuntimeError, match="Stop and clear"):
            await controller.set_location(5, 6)
        controller.street_distance = 110
        await controller.start(MovementRequest(latitude=0, longitude=0, bearing=180, speed_kmh=18))
        await asyncio.sleep(0.04)
        assert controller.street_distance > 110
        assert simulator.positions[-1] == pytest.approx(route.position_at(controller.street_distance))
        assert simulator.positions[-1][0] > end[0]
        assert simulator.positions[-1][1] == pytest.approx(end[1])
        assert paused_position != simulator.positions[-1]
        await asyncio.sleep(0.3)
        assert controller.snapshot()["movement"] == "running"
        async with controller.operation_lock:
            controller.street_distance = route.cumulative_metres[-1] - 0.01

        async def wait_for_next_route():
            while controller.street_route is route:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait_for_next_route(), 1)
        assert len(calls) == 2
        assert controller.street_route.points[0] == pytest.approx(destination)
        await asyncio.sleep(0.04)
        assert controller.street_distance > 0
        assert controller.snapshot()["movement"] == "running"
        await controller.stop()
        assert not controller.snapshot()["location_active"]

    asyncio.run(scenario())


def test_street_walk_rejects_stale_route_and_routing_errors(monkeypatch):
    class Simulator:
        async def set(self, latitude, longitude):
            pass

        async def clear(self):
            pass

    async def scenario():
        controller = DeviceController()
        started = threading.Event()
        release = threading.Event()

        @asynccontextmanager
        async def fake_session(udid):
            yield Simulator(), {"product_type": "iPhone", "ios_version": "17", "udid": "test"}

        def fetch(latitude, longitude, seconds, bearing):
            started.set()
            assert release.wait(5)
            end = destination_point(latitude, longitude, bearing, 500)
            return walk.StreetRoute.from_coordinates([[longitude, latitude], [end[1], end[0]]])

        monkeypatch.setattr(app, "open_device_session", fake_session)
        monkeypatch.setattr(walk, "fetch_street_route", fetch)
        await controller.connect(None)
        await controller.set_location(1, 2)
        request = StreetWalkRequest(bearing=0, speed_kmh=5)
        task = asyncio.create_task(controller.start_street_walk(request))
        while not started.is_set():
            await asyncio.sleep(0.01)
        with pytest.raises(RuntimeError, match="already being requested"):
            await controller.start_street_walk(request)
        await controller.set_location(3, 4)
        release.set()
        with pytest.raises(RuntimeError, match="state changed"):
            await task
        assert controller.snapshot()["movement"] == "stopped"
        assert (controller.snapshot()["latitude"], controller.snapshot()["longitude"]) == (3, 4)

        def failure(*args):
            raise RuntimeError("No walking route")

        monkeypatch.setattr(walk, "fetch_street_route", failure)
        with pytest.raises(RuntimeError, match="No walking route"):
            await controller.start_street_walk(request)
        assert controller.snapshot()["movement"] == "stopped"
        await controller.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["stop", "resume", "failure"])
def test_street_walk_next_route_handles_pause_stop_and_failure(monkeypatch, action):
    class Simulator:
        async def set(self, latitude, longitude):
            pass

        async def clear(self):
            pass

    async def scenario():
        controller = DeviceController()
        started = threading.Event()
        release = threading.Event()
        calls = []

        @asynccontextmanager
        async def fake_session(udid):
            yield Simulator(), {"product_type": "iPhone", "ios_version": "17", "udid": "test"}

        def fetch(latitude, longitude, seconds, bearing):
            calls.append((latitude, longitude))
            if len(calls) > 1:
                started.set()
                assert release.wait(5)
                if action == "failure":
                    raise RuntimeError("No walking route")
            end = destination_point(latitude, longitude, bearing, 200)
            return walk.StreetRoute.from_coordinates([[longitude, latitude], [end[1], end[0]]])

        monkeypatch.setattr(app, "open_device_session", fake_session)
        monkeypatch.setattr(app, "UPDATE_INTERVAL_SECONDS", 0.01)
        monkeypatch.setattr(walk, "fetch_street_route", fetch)
        await controller.connect(None)
        await controller.set_location(1, 2)
        await controller.start_street_walk(StreetWalkRequest(bearing=0, speed_kmh=5))
        async with controller.operation_lock:
            controller.street_distance = controller.street_route.cumulative_metres[-1] - 0.001
        while not started.is_set():
            await asyncio.sleep(0.01)
        await asyncio.wait_for(controller.pause(), 1)
        assert controller.snapshot()["movement"] == "paused"
        if action == "failure":
            release.set()
            async def wait_for_stop():
                while controller.snapshot()["movement"] != "stopped":
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(wait_for_stop(), 1)
            assert "No walking route" in controller.snapshot()["message"]
            assert controller.snapshot()["location_active"]
            await controller.stop()
        elif action == "stop":
            try:
                await asyncio.wait_for(controller.stop(), 1)
                assert not controller.snapshot()["location_active"]
            finally:
                release.set()
        else:
            old_route = controller.street_route
            release.set()
            async def wait_for_route():
                while controller.street_route is old_route:
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(wait_for_route(), 1)
            assert controller.snapshot()["movement"] == "paused"
            assert controller.street_distance == 0
            await controller.start(MovementRequest(latitude=1, longitude=2, bearing=0, speed_kmh=5))
            await asyncio.sleep(0.04)
            assert controller.snapshot()["movement"] == "running"
            assert controller.street_distance > 0
            await controller.stop()

    asyncio.run(scenario())


def test_destination_point_moves_distance_and_wraps_longitude():
    latitude, longitude = destination_point(0, 179.9999, 90, 20)
    assert math.isclose(latitude, 0, abs_tol=0.000001)
    assert longitude < -179.999
    longitude_delta = (longitude - 179.9999 + 180) % 360 - 180
    assert math.isclose(
        math.radians(longitude_delta) * 6_371_000, 20, abs_tol=0.1
    )


def test_movement_updates_selected_point_and_pause_holds_position(monkeypatch):
    class Simulator:
        def __init__(self):
            self.positions = []

        async def set(self, latitude, longitude):
            self.positions.append((latitude, longitude))

        async def clear(self):
            pass

    async def scenario():
        controller = DeviceController()
        simulator = Simulator()

        @asynccontextmanager
        async def fake_session(udid):
            yield simulator, {"product_type": "iPhone", "ios_version": "17", "udid": "test"}

        monkeypatch.setattr(app, "open_device_session", fake_session)
        await controller.connect(None)
        await controller.set_location(1.0, 2.0)
        request = MovementRequest(
            latitude=1.0, longitude=2.0, bearing=0, speed_kmh=20
        )
        await controller.start(request)
        await asyncio.sleep(1.1)
        await controller.pause()
        position_when_paused = controller.snapshot()
        await asyncio.sleep(1.1)
        assert controller.snapshot()["latitude"] == position_when_paused["latitude"]
        await controller.stop()
        assert simulator.positions[0] == (1.0, 2.0)
        assert controller.snapshot()["location_active"] is False

    asyncio.run(scenario())


def test_location_can_be_selected_before_connecting():
    async def scenario():
        controller = DeviceController()
        state = await controller.set_location(1.25, -2.5)
        assert state["connection"] == "disconnected"
        assert state["latitude"] == 1.25
        assert state["longitude"] == -2.5
        assert state["location_active"] is False

    asyncio.run(scenario())


def test_movement_without_iphone_moves_map_only(monkeypatch):
    async def scenario():
        controller = DeviceController()
        monkeypatch.setattr(app, "UPDATE_INTERVAL_SECONDS", 0.01)
        await controller.set_location(1.25, -2.5)
        await controller.start(MovementRequest(
            latitude=1.25, longitude=-2.5, bearing=90, speed_kmh=20
        ))
        await asyncio.sleep(0.05)
        moving = controller.snapshot()
        assert moving["movement"] == "running"
        assert (moving["latitude"], moving["longitude"]) != (1.25, -2.5)
        assert moving["location_active"] is False

        await controller.pause()
        paused = controller.snapshot()
        await asyncio.sleep(0.03)
        assert (controller.snapshot()["latitude"], controller.snapshot()["longitude"]) == (
            paused["latitude"], paused["longitude"]
        )

        stopped = await controller.stop()
        assert stopped["movement"] == "stopped"
        assert (stopped["latitude"], stopped["longitude"]) == (
            paused["latitude"], paused["longitude"]
        )
        assert stopped["location_active"] is False

    asyncio.run(scenario())


def test_street_walk_without_iphone_moves_map_only(monkeypatch):
    async def scenario():
        controller = DeviceController()
        start = (1.25, -2.5)
        end = destination_point(*start, 90, 500)

        def fetch(latitude, longitude, seconds, bearing):
            route_end = destination_point(latitude, longitude, bearing, 500)
            return walk.StreetRoute.from_coordinates([
                [longitude, latitude], [route_end[1], route_end[0]]
            ])

        monkeypatch.setattr(walk, "fetch_street_route", fetch)
        await controller.set_location(*start)
        state = await controller.start_street_walk(
            StreetWalkRequest(bearing=90, speed_kmh=5)
        )
        assert state["movement"] == "running"
        assert state["location_active"] is False
        assert controller.street_route is not None
        assert controller.street_route.points[0] == pytest.approx(start)
        assert controller.street_route.points[-1][1] > end[1]

        stopped = await controller.stop()
        assert stopped["movement"] == "stopped"
        assert stopped["location_active"] is False

    asyncio.run(scenario())


def test_connect_applies_point_selected_before_connection(monkeypatch):
    class Simulator:
        def __init__(self):
            self.positions = []

        async def set(self, latitude, longitude):
            self.positions.append((latitude, longitude))

    async def scenario():
        controller = DeviceController()
        simulator = Simulator()
        details = {"product_type": "iPhone", "ios_version": "17.0", "udid": "test"}

        @asynccontextmanager
        async def fake_session(udid):
            assert udid is None
            yield simulator, details

        monkeypatch.setattr(app, "open_device_session", fake_session)
        await controller.set_location(1.25, -2.5)
        state = await controller.connect(None)
        assert state["connection"] == "connected"
        assert state["location_active"] is True
        assert simulator.positions == [(1.25, -2.5)]

    asyncio.run(scenario())


def test_clear_failure_never_reports_success_and_marks_location_unknown(monkeypatch):
    class Simulator:
        async def clear(self):
            raise OSError("device disconnected")

    async def scenario():
        controller = DeviceController()

        @asynccontextmanager
        async def fake_session(udid):
            yield Simulator(), {"product_type": "iPhone", "ios_version": "17", "udid": "test"}

        monkeypatch.setattr(app, "open_device_session", fake_session)
        await controller.connect(None)
        with pytest.raises(RuntimeError, match="location state is unknown"):
            await controller.stop()
        assert controller.snapshot()["connection"] == "unknown"
        assert controller.snapshot()["location_active"] is True
        assert controller.snapshot()["clear_required"] is True
        assert controller.devices["test"].simulator is None

    asyncio.run(scenario())


def test_multiple_iphones_follow_fixed_offset_and_switch_main(monkeypatch):
    class Simulator:
        def __init__(self):
            self.positions = []

        async def set(self, latitude, longitude):
            self.positions.append((latitude, longitude))

        async def clear(self):
            pass

    async def scenario():
        controller = DeviceController()
        simulators = {udid: Simulator() for udid in ("one", "two", "three")}

        @asynccontextmanager
        async def fake_session(udid):
            udid = udid or "one"
            yield simulators[udid], {"product_type": "iPhone", "ios_version": "17", "udid": udid}

        monkeypatch.setattr(app, "open_device_session", fake_session)
        await controller.connect(None)
        await controller.set_location(25, 121)
        await controller.connect("two")
        await controller.connect("three")
        offsets = {
            udid: (controller.devices[udid].offset_bearing, controller.devices[udid].offset_distance)
            for udid in ("two", "three")
        }
        assert all(0 <= distance <= 10 for _, distance in offsets.values())
        await controller.set_location(25.01, 121.01)
        assert simulators["one"].positions[-1] == (25.01, 121.01)
        for udid, (bearing, distance) in offsets.items():
            assert simulators[udid].positions[-1] == destination_point(25.01, 121.01, bearing, distance)
            assert (controller.devices[udid].offset_bearing, controller.devices[udid].offset_distance) == offsets[udid]
            latitude, longitude = simulators[udid].positions[-1]
            lat_delta = math.radians(latitude - 25.01)
            lon_delta = math.radians(longitude - 121.01)
            a = math.sin(lat_delta / 2) ** 2 + (
                math.cos(math.radians(25.01)) * math.cos(math.radians(latitude))
                * math.sin(lon_delta / 2) ** 2
            )
            assert 2 * app.EARTH_RADIUS_METRES * math.asin(math.sqrt(a)) <= 10.001

        monkeypatch.setattr(app, "UPDATE_INTERVAL_SECONDS", 0.02)
        await controller.start(MovementRequest(latitude=25.01, longitude=121.01, bearing=0, speed_kmh=5))
        with pytest.raises(RuntimeError, match="Pause movement"):
            await controller.set_main("two")
        with pytest.raises(RuntimeError, match="Pause movement"):
            await controller.connect("three")
        await asyncio.sleep(0.08)
        await controller.pause()
        assert len(simulators["one"].positions) >= 3
        main_position = simulators["one"].positions[-1]
        for udid, (bearing, distance) in offsets.items():
            assert simulators[udid].positions[-1] == destination_point(*main_position, bearing, distance)

        state = await controller.set_main("two")
        assert state["main_udid"] == "two"
        assert simulators["two"].positions[-1] == main_position
        assert 0 <= controller.devices["one"].offset_distance <= 10
        for udid in ("one", "three"):
            device = controller.devices[udid]
            assert simulators[udid].positions[-1] == destination_point(
                *main_position, device.offset_bearing, device.offset_distance
            )
        await controller.stop()

    asyncio.run(scenario())


def test_device_workers_run_separately_and_clear_on_exit(monkeypatch, tmp_path):
    log_path = tmp_path / "worker-events.txt"
    worker_path = Path(app.__file__).with_name("device_worker.py")
    create_process = asyncio.create_subprocess_exec

    async def create_fake_worker(*arguments, **kwargs):
        udid = arguments[-1]
        script = f"""
import sys, types, runpy
from contextlib import asynccontextmanager
log = {str(log_path)!r}
udid = {udid!r}
def record(event):
    with open(log, "a", encoding="utf-8") as file:
        file.write(udid + ":" + event + "\\n")
class Simulator:
    async def set(self, latitude, longitude):
        if latitude < 0:
            raise ValueError("invalid test location")
        record("set")
    async def clear(self):
        record("clear")
@asynccontextmanager
async def session(serial):
    try:
        yield Simulator(), {{"udid": serial, "product_type": "iPhone", "ios_version": "17"}}
    finally:
        record("close")
module = types.ModuleType("app")
module.open_direct_device_session = session
sys.modules["app"] = module
sys.argv = [{str(worker_path)!r}, udid]
runpy.run_path({str(worker_path)!r}, run_name="__main__")
"""
        return await create_process(sys.executable, "-u", "-c", script, **kwargs)

    async def scenario():
        monkeypatch.setattr(asyncio, "create_subprocess_exec", create_fake_worker)
        async with app.open_device_session("one") as (one, details_one):
            async with app.open_device_session("two") as (two, details_two):
                assert one.process.pid != two.process.pid
                assert details_one["udid"] == "one"
                assert details_two["udid"] == "two"
                await one.set(1, 2)
                await two.set(3, 4)
                with pytest.raises(RuntimeError, match="invalid test location"):
                    await two.set(-1, 2)
                await one.clear()
        events = log_path.read_text(encoding="utf-8").splitlines()
        assert events.count("one:clear") == 1
        assert events.count("two:clear") == 1
        assert "one:close" in events and "two:close" in events

    asyncio.run(scenario())


def test_follower_failure_stops_group_and_requires_reconnect_and_clear(monkeypatch):
    class Simulator:
        def __init__(self):
            self.fail = False
            self.clear_count = 0

        async def set(self, latitude, longitude):
            if self.fail:
                raise OSError("disconnected")

        async def clear(self):
            self.clear_count += 1

    async def scenario():
        controller = DeviceController()
        simulators = {"one": Simulator(), "two": Simulator(), "three": Simulator()}

        @asynccontextmanager
        async def fake_session(udid):
            udid = udid or "one"
            yield simulators[udid], {"product_type": "iPhone", "ios_version": "17", "udid": udid}

        monkeypatch.setattr(app, "open_device_session", fake_session)
        await controller.connect(None)
        await controller.connect("two")
        await controller.connect("three")
        await controller.set_location(1, 2)
        await controller.start(MovementRequest(latitude=1, longitude=2, bearing=0, speed_kmh=5))
        simulators["two"].fail = True
        with pytest.raises(RuntimeError, match="iPhone two.*unknown"):
            await controller.set_location(1.1, 2.1)
        state = controller.snapshot()
        assert state["movement"] == "stopped"
        assert state["clear_required"]
        assert controller.devices["one"].simulator is simulators["one"]
        assert controller.devices["two"].simulator is None
        with pytest.raises(RuntimeError, match="Retry clearing"):
            await controller.set_location(1, 2)
        with pytest.raises(RuntimeError, match="two.*reconnect"):
            await controller.stop()
        assert simulators["one"].clear_count == 1
        assert simulators["three"].clear_count == 1
        simulators["two"].fail = False
        await controller.connect("two")
        state = await controller.stop()
        assert not state["clear_required"]
        assert not state["location_active"]

    asyncio.run(scenario())


def test_automatic_movement_failure_stops_group(monkeypatch):
    class Simulator:
        def __init__(self):
            self.fail = False

        async def set(self, latitude, longitude):
            if self.fail:
                raise OSError("device lost")

        async def clear(self):
            pass

    async def scenario():
        controller = DeviceController()
        simulators = {"one": Simulator(), "two": Simulator()}

        @asynccontextmanager
        async def fake_session(udid):
            udid = udid or "one"
            yield simulators[udid], {"product_type": "iPhone", "ios_version": "17", "udid": udid}

        monkeypatch.setattr(app, "open_device_session", fake_session)
        monkeypatch.setattr(app, "UPDATE_INTERVAL_SECONDS", 0.01)
        await controller.connect(None)
        await controller.connect("two")
        await controller.set_location(1, 2)
        await controller.start(MovementRequest(latitude=1, longitude=2, bearing=0, speed_kmh=5))
        simulators["two"].fail = True
        async def wait_for_stop():
            while controller.snapshot()["movement"] != "stopped":
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait_for_stop(), timeout=1)
        assert controller.snapshot()["clear_required"]
        assert "two" in controller.snapshot()["message"]
        assert controller.movement_task is None

    asyncio.run(scenario())


def test_clear_attempts_all_phones_when_one_fails(monkeypatch):
    class Simulator:
        def __init__(self, fails=False):
            self.fails = fails
            self.cleared = False

        async def clear(self):
            self.cleared = True
            if self.fails:
                raise OSError("clear failed")

    async def scenario():
        controller = DeviceController()
        simulators = {"one": Simulator(True), "two": Simulator()}

        @asynccontextmanager
        async def fake_session(udid):
            udid = udid or "one"
            yield simulators[udid], {"product_type": "iPhone", "ios_version": "17", "udid": udid}

        monkeypatch.setattr(app, "open_device_session", fake_session)
        await controller.connect(None)
        await controller.connect("two")
        with pytest.raises(RuntimeError, match="iPhone one.*unknown"):
            await controller.stop()
        assert simulators["one"].cleared and simulators["two"].cleared
        assert controller.devices["one"].clear_required
        assert not controller.devices["two"].clear_required

    asyncio.run(scenario())


def test_udid_variants_do_not_open_duplicate_sessions(monkeypatch):
    async def scenario():
        controller = DeviceController()
        opens = []

        @asynccontextmanager
        async def fake_session(udid):
            opens.append(udid)
            yield object(), {"product_type": "iPhone", "ios_version": "17", "udid": "0001-ABCD"}

        monkeypatch.setattr(app, "open_device_session", fake_session)
        await controller.connect(None)
        with pytest.raises(RuntimeError, match="already connected"):
            await controller.connect("0001abcd")
        assert opens == [None]

    asyncio.run(scenario())
