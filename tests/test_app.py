import asyncio
import math
from contextlib import asynccontextmanager

import pytest
from pydantic import ValidationError

import app
from app import DeviceController, MovementRequest, destination_point


def test_movement_request_rejects_non_finite_values():
    with pytest.raises(ValidationError):
        MovementRequest(latitude=0, longitude=0, bearing=0, speed_kmh=float("nan"))


def test_movement_request_enforces_20_kmh_cap():
    with pytest.raises(ValidationError):
        MovementRequest(latitude=0, longitude=0, bearing=0, speed_kmh=20.1)


def test_destination_point_moves_distance_and_wraps_longitude():
    latitude, longitude = destination_point(0, 179.9999, 90, 20)
    assert math.isclose(latitude, 0, abs_tol=0.000001)
    assert longitude < -179.999
    longitude_delta = (longitude - 179.9999 + 180) % 360 - 180
    assert math.isclose(
        math.radians(longitude_delta) * 6_371_000, 20, abs_tol=0.1
    )


def test_movement_updates_selected_point_and_pause_holds_position():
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
        controller.simulator = simulator
        controller.state.update(connection="connected", latitude=1.0, longitude=2.0)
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
        assert controller.state["location_active"] is False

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


def test_clear_failure_never_reports_success_and_marks_location_unknown():
    class Session:
        async def __aexit__(self, *args):
            return None

    class Simulator:
        async def clear(self):
            raise OSError("device disconnected")

    async def scenario():
        controller = DeviceController()
        controller.simulator = Simulator()
        controller.session = Session()
        controller.state.update(connection="connected", location_active=True)
        with pytest.raises(RuntimeError, match="location state is unknown"):
            await controller.stop()
        assert controller.state["connection"] == "unknown"
        assert controller.state["location_active"] is True
        assert controller.state["clear_required"] is True
        assert controller.simulator is None

    asyncio.run(scenario())
