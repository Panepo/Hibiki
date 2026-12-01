"""Local web app for simulating an iPhone's location."""

import asyncio
import json
import logging
import math
import random
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncGenerator, AsyncIterator

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from packaging.version import Version
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.simulate_location import DtSimulateLocation

if TYPE_CHECKING:
    from scripts.simulate_street_walk import StreetRoute


logger = logging.getLogger(__name__)
EARTH_RADIUS_METRES = 6_371_000
UPDATE_INTERVAL_SECONDS = 1.0
MAX_SPEED_KMH = 20
STREET_ROUTE_SECONDS = 300.0
WEB_DIR = Path(__file__).parent / "web"


def destination_point(
    latitude: float, longitude: float, bearing_degrees: float, distance_metres: float
) -> tuple[float, float]:
    angular_distance = distance_metres / EARTH_RADIUS_METRES
    bearing = math.radians(bearing_degrees)
    lat = math.radians(latitude)
    lon = math.radians(longitude)
    destination_lat = math.asin(
        math.sin(lat) * math.cos(angular_distance)
        + math.cos(lat) * math.sin(angular_distance) * math.cos(bearing)
    )
    destination_lon = lon + math.atan2(
        math.sin(bearing) * math.sin(angular_distance) * math.cos(lat),
        math.cos(angular_distance) - math.sin(lat) * math.sin(destination_lat),
    )
    return (
        math.degrees(destination_lat),
        (math.degrees(destination_lon) + 180) % 360 - 180,
    )


@asynccontextmanager
async def open_direct_device_session(udid: str | None) -> AsyncIterator[tuple[Any, dict[str, str]]]:
    async with AsyncExitStack() as stack:
        device_context = await create_using_usbmux(
            serial=udid, connection_type="USB", pair_timeout=60
        )
        device = await stack.enter_async_context(device_context)
        if device.all_values.get("DeviceClass") != "iPhone":
            raise RuntimeError("The connected device is not reported as an iPhone.")
        if device.has_developer_mode and not await device.get_developer_mode_status():
            raise RuntimeError("Enable Developer Mode on the iPhone, then retry.")

        details = {
            "product_type": str(device.all_values.get("ProductType", "unknown")),
            "ios_version": str(device.product_version),
            "udid": str(device.udid or "unknown"),
        }
        if Version(device.product_version) < Version("17"):
            simulator = DtSimulateLocation(device)
        else:
            if not device.udid:
                raise RuntimeError("The connected iPhone did not report a device identifier.")
            tunnel = UserspaceRsdTunnel(serial=device.udid, remotepairing_fallback=False)
            rsd = await stack.enter_async_context(tunnel)
            dvt = await stack.enter_async_context(DvtProvider(rsd))
            simulator = await stack.enter_async_context(LocationSimulation(dvt))
        yield simulator, details


class WorkerSimulator:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    async def receive(self) -> dict[str, Any]:
        if self.process.stdout is None:
            raise RuntimeError("iPhone worker output is unavailable.")
        line = await self.process.stdout.readline()
        if not line:
            raise RuntimeError("iPhone worker exited unexpectedly; check the server log.")
        try:
            result = json.loads(line)
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("iPhone worker returned an invalid response.") from exc
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            raise RuntimeError("iPhone worker returned an invalid response.")
        if not result["ok"]:
            raise RuntimeError(str(result.get("error", "iPhone worker failed.")))
        return result

    async def command(self, action: str, **values: float) -> None:
        if self.process.stdin is None:
            raise RuntimeError("iPhone worker input is unavailable.")
        self.process.stdin.write((json.dumps({"action": action, **values}) + "\n").encode())
        await self.process.stdin.drain()
        try:
            await asyncio.wait_for(self.receive(), timeout=30)
        except asyncio.TimeoutError as exc:
            raise RuntimeError(f"iPhone worker {action} timed out.") from exc

    async def set(self, latitude: float, longitude: float) -> None:
        await self.command("set", latitude=latitude, longitude=longitude)

    async def clear(self) -> None:
        await self.command("clear")


@asynccontextmanager
async def open_device_session(udid: str | None) -> AsyncGenerator[tuple[WorkerSimulator, dict[str, str]], None]:
    arguments = [sys.executable, "-u", str(Path(__file__).with_name("device_worker.py"))]
    if udid is not None:
        arguments.append(udid)
    process = await asyncio.create_subprocess_exec(
        *arguments, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
    )
    worker = WorkerSimulator(process)
    try:
        try:
            result = await asyncio.wait_for(worker.receive(), timeout=120)
        except asyncio.TimeoutError as exc:
            raise RuntimeError("iPhone worker connection timed out.") from exc
        details = result.get("details")
        if not isinstance(details, dict) or not all(
            isinstance(details.get(key), str) for key in ("udid", "ios_version", "product_type")
        ):
            raise RuntimeError("iPhone worker returned invalid device details.")
        yield worker, details
    finally:
        try:
            if process.returncode is None and process.stdin is not None:
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except asyncio.TimeoutError:
                process.terminate()
                await process.wait()
                raise RuntimeError("iPhone worker did not exit; its location state may be unknown.")
            if process.returncode != 0:
                raise RuntimeError(f"iPhone worker exited with code {process.returncode}; check the server log.")
        finally:
            if process.stdin is not None:
                await process.stdin.wait_closed()


class ConnectRequest(BaseModel):
    udid: str | None = Field(default=None, max_length=128)


class MainDeviceRequest(BaseModel):
    udid: str = Field(min_length=1, max_length=128)


class LocationRequest(BaseModel):
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)


class MovementRequest(LocationRequest):
    bearing: float = Field(ge=0, lt=360, allow_inf_nan=False)
    speed_kmh: float = Field(ge=0, le=MAX_SPEED_KMH, allow_inf_nan=False)


class StreetWalkRequest(BaseModel):
    bearing: float = Field(ge=0, lt=360, allow_inf_nan=False)
    speed_kmh: float = Field(gt=0, le=MAX_SPEED_KMH, allow_inf_nan=False)


@dataclass
class DeviceSession:
    details: dict[str, str]
    session: Any | None
    simulator: Any | None
    offset_bearing: float = 0.0
    offset_distance: float = 0.0
    location_active: bool = False
    clear_required: bool = False


class DeviceController:
    def __init__(self) -> None:
        self.devices: dict[str, DeviceSession] = {}
        self.main_udid: str | None = None
        self.connecting = False
        self.movement_task: asyncio.Task[None] | None = None
        self.wake_movement = asyncio.Event()
        self.operation_lock = asyncio.Lock()
        self.street_route: "StreetRoute | None" = None
        self.street_distance = 0.0
        self.street_bearing = 0.0
        self.planning_street_walk = False
        self.movement_revision = 0
        self.subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.state: dict[str, Any] = {
            "connection": "disconnected",
            "movement": "stopped",
            "location_active": False,
            "clear_required": False,
            "latitude": None,
            "longitude": None,
            "bearing": 0.0,
            "speed_kmh": 0.0,
            "message": "Connect an iPhone over USB to begin.",
        }

    def snapshot(self) -> dict[str, Any]:
        devices = [
            {
                **device.details,
                "connection": "connected" if device.simulator is not None else "unknown",
                "location_active": device.location_active,
                "clear_required": device.clear_required,
                "offset_distance": device.offset_distance,
            }
            for device in self.devices.values()
        ]
        main = self.devices.get(self.main_udid) if self.main_udid else None
        return {
            **self.state,
            "connection": "connecting" if self.connecting else (
                "unknown" if any(device.clear_required for device in self.devices.values())
                else "connected" if any(device.simulator is not None for device in self.devices.values())
                else "disconnected"
            ),
            "location_active": any(device.location_active for device in self.devices.values()),
            "clear_required": any(device.clear_required for device in self.devices.values()),
            "device": main.details if main else None,
            "main_udid": self.main_udid,
            "devices": devices,
        }

    def publish(self) -> None:
        snapshot = self.snapshot()
        for queue in tuple(self.subscribers):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(snapshot)

    def _find_udid(self, udid: str) -> str | None:
        normalized = udid.replace("-", "").lower()
        return next(
            (key for key in self.devices if key.replace("-", "").lower() == normalized),
            None,
        )

    async def connect(self, udid: str | None) -> dict[str, Any]:
        async with self.operation_lock:
            self.movement_revision += 1
            if self.state["movement"] == "running":
                raise RuntimeError("Pause movement before connecting another iPhone.")
            if self.devices and not udid:
                raise RuntimeError("Enter the UDID of the iPhone to connect or reconnect.")
            existing_udid = self._find_udid(udid) if udid else None
            if existing_udid and self.devices[existing_udid].simulator is not None:
                raise RuntimeError("That iPhone is already connected.")
            self.connecting = True
            self.state.update(
                message="Connecting over USB. Unlock the iPhone and accept any trust prompt.",
            )
            self.publish()
            session = open_device_session(udid)
            try:
                simulator, details = await session.__aenter__()
            except Exception as exc:
                self.connecting = False
                self.state["message"] = f"Connection failed: {type(exc).__name__}: {exc}"
                self.publish()
                raise RuntimeError(self.state["message"]) from exc
            actual_udid = details["udid"]
            existing_udid = self._find_udid(actual_udid)
            if actual_udid == "unknown" or (
                udid is not None and actual_udid.replace("-", "").lower() != udid.replace("-", "").lower()
            ) or (
                existing_udid is not None and self.devices[existing_udid].simulator is not None
            ):
                try:
                    await session.__aexit__(None, None, None)
                finally:
                    self.connecting = False
                self.state["message"] = "The iPhone identifier is missing, mismatched, or already connected."
                self.publish()
                raise RuntimeError(self.state["message"])
            if existing_udid is not None:
                actual_udid = existing_udid
                details = {**details, "udid": actual_udid}
            device = self.devices.get(actual_udid)
            if device is None:
                device = DeviceSession(details, session, simulator)
                self.devices[actual_udid] = device
                if self.main_udid is None:
                    self.main_udid = actual_udid
                else:
                    self._assign_offset(device)
            else:
                device.details, device.session, device.simulator = details, session, simulator
            self.connecting = False
            self.state["message"] = "iPhone connected and ready."
            if device.clear_required:
                self.state["message"] = "iPhone reconnected. Retry clear before setting a location."
            elif not self.snapshot()["clear_required"] and self.state["latitude"] is not None and (
                len(self.devices) == 1 or self.snapshot()["location_active"]
            ):
                await self._set_one(actual_udid, self.state["latitude"], self.state["longitude"])
                self.state["message"] = "iPhone connected; selected location applied."
            self.publish()
            return self.snapshot()

    @staticmethod
    def _assign_offset(device: DeviceSession) -> None:
        device.offset_bearing = random.uniform(0, 360)
        device.offset_distance = 10 * math.sqrt(random.random())

    async def _release_session(self, device: DeviceSession) -> str | None:
        session, device.session = device.session, None
        device.simulator = None
        if session is None:
            return None
        try:
            await session.__aexit__(None, None, None)
        except Exception as exc:
            return f" Session cleanup failed: {type(exc).__name__}: {exc}"
        return None

    async def _cancel_movement(self) -> None:
        task = self.movement_task
        self.movement_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.state["movement"] = "stopped"
        self.street_route = None

    async def _mark_unknown(self, udid: str, message: str) -> None:
        await self._cancel_movement()
        device = self.devices[udid]
        device.location_active = True
        device.clear_required = True
        cleanup_message = await self._release_session(device)
        self.state.update(
            message=f"{message} iPhone {udid}'s location state is unknown; reconnect it and retry clear."
            f"{cleanup_message or ''}",
        )
        self.publish()

    async def _set_one(self, udid: str, latitude: float, longitude: float) -> None:
        device = self.devices[udid]
        if device.simulator is None:
            raise RuntimeError(f"iPhone {udid} is not connected; reconnect it and retry clear.")
        if udid != self.main_udid:
            latitude, longitude = destination_point(
                latitude, longitude, device.offset_bearing, device.offset_distance
            )
        try:
            await device.simulator.set(latitude, longitude)
        except Exception as exc:
            await self._mark_unknown(udid, f"Location update failed: {type(exc).__name__}: {exc}.")
            raise RuntimeError(self.state["message"]) from exc
        device.location_active = True

    async def _set_location(self, latitude: float, longitude: float) -> None:
        if not any(device.simulator is not None for device in self.devices.values()):
            self.state.update(latitude=latitude, longitude=longitude)
            self.publish()
            return
        if self.main_udid is None:
            raise RuntimeError("Connect an iPhone before setting its location.")
        for udid in [self.main_udid, *(key for key in self.devices if key != self.main_udid)]:
            await self._set_one(udid, latitude, longitude)
            if udid == self.main_udid:
                self.state.update(latitude=latitude, longitude=longitude)
        self.publish()

    async def set_main(self, udid: str) -> dict[str, Any]:
        async with self.operation_lock:
            self.movement_revision += 1
            if self.state["movement"] == "running":
                raise RuntimeError("Pause movement before changing the main iPhone.")
            if self.snapshot()["clear_required"]:
                raise RuntimeError("Retry clearing all iPhones before changing the main iPhone.")
            if udid not in self.devices or self.devices[udid].simulator is None:
                raise RuntimeError("Choose a connected iPhone as the main iPhone.")
            if udid == self.main_udid:
                return self.snapshot()
            if self.main_udid is not None:
                self._assign_offset(self.devices[self.main_udid])
            self.main_udid = udid
            if self.snapshot()["location_active"] and self.state["latitude"] is not None:
                await self._set_location(self.state["latitude"], self.state["longitude"])
            self.state["message"] = "Main iPhone changed."
            self.publish()
            return self.snapshot()

    async def set_location(self, latitude: float, longitude: float) -> dict[str, Any]:
        async with self.operation_lock:
            self.movement_revision += 1
            if self.street_route is not None:
                raise RuntimeError("Stop and clear the street walk before choosing another location.")
            if not self.devices:
                self.state.update(
                    latitude=latitude,
                    longitude=longitude,
                    location_active=False,
                    message="Starting point selected. Connect an iPhone to apply it.",
                )
                self.publish()
                return self.snapshot()
            if self.snapshot()["clear_required"]:
                raise RuntimeError("Retry clearing the previous simulation before setting a location.")
            await self._set_location(latitude, longitude)
            self.state["message"] = "Simulated location set."
            self.publish()
            return self.snapshot()

    async def start(self, request: MovementRequest) -> dict[str, Any]:
        async with self.operation_lock:
            self.movement_revision += 1
            has_connected_device = any(
                device.simulator is not None for device in self.devices.values()
            )
            if has_connected_device and (
                self.main_udid is None or self.devices[self.main_udid].simulator is None
            ):
                raise RuntimeError("Connect an iPhone before starting movement.")
            if self.state["latitude"] is None or self.state["longitude"] is None:
                raise RuntimeError("Choose a starting point on the map first.")
            if self.snapshot()["clear_required"]:
                raise RuntimeError("Retry clearing the previous simulation before starting movement.")
            if self.state["movement"] == "running":
                raise RuntimeError("Movement is already running.")
            if self.state["movement"] == "stopped":
                await self._set_location(request.latitude, request.longitude)
            self.state.update(
                movement="running",
                bearing=request.bearing,
                speed_kmh=request.speed_kmh,
                message=(
                    "Movement running."
                    if has_connected_device
                    else "Map movement running. Connect an iPhone to apply its location."
                ),
            )
            self.wake_movement.set()
            if self.movement_task is None:
                self.movement_task = asyncio.create_task(self._move())
            self.publish()
            return self.snapshot()

    async def start_street_walk(self, request: StreetWalkRequest) -> dict[str, Any]:
        from scripts.simulate_street_walk import INITIAL_LEG_METRES, add_initial_leg, fetch_street_route

        async with self.operation_lock:
            if self.planning_street_walk:
                raise RuntimeError("A street route is already being requested.")
            has_connected_device = any(
                device.simulator is not None for device in self.devices.values()
            )
            if has_connected_device and (
                self.main_udid is None or self.devices[self.main_udid].simulator is None
            ):
                raise RuntimeError("Connect an iPhone before starting movement.")
            if self.state["latitude"] is None or self.state["longitude"] is None:
                raise RuntimeError("Choose a starting point on the map first.")
            if self.snapshot()["clear_required"]:
                raise RuntimeError("Retry clearing the previous simulation before starting movement.")
            if self.state["movement"] != "stopped":
                raise RuntimeError("Stop the current movement before starting a street walk.")
            start = (self.state["latitude"], self.state["longitude"])
            main_udid = self.main_udid
            active = self.snapshot()["location_active"]
            revision = self.movement_revision
            self.planning_street_walk = True

        try:
            end = destination_point(*start, request.bearing, INITIAL_LEG_METRES)
            route = await asyncio.to_thread(
                fetch_street_route, *end, STREET_ROUTE_SECONDS, request.bearing
            )
            route = add_initial_leg(start, end, route)
            async with self.operation_lock:
                if (
                    self.state["movement"] != "stopped"
                    or self.movement_revision != revision
                    or (self.state["latitude"], self.state["longitude"]) != start
                    or self.main_udid != main_udid
                    or self.snapshot()["location_active"] != active
                    or self.snapshot()["clear_required"]
                    or (
                        has_connected_device
                        and (
                            main_udid is None
                            or self.devices[main_udid].simulator is None
                        )
                    )
                ):
                    raise RuntimeError("Location or device state changed while requesting the route; retry.")
                await self._set_location(*start)
                self.street_route = route
                self.street_distance = 0.0
                self.street_bearing = request.bearing
                self.state.update(
                    movement="running", bearing=request.bearing, speed_kmh=request.speed_kmh,
                    message=(
                        "Street walk running."
                        if has_connected_device
                        else "Map street walk running. Connect an iPhone to apply its location."
                    ),
                )
                self.wake_movement.set()
                self.movement_task = asyncio.create_task(self._move())
                self.publish()
                return self.snapshot()
        finally:
            self.planning_street_walk = False

    async def pause(self) -> dict[str, Any]:
        async with self.operation_lock:
            if self.state["movement"] != "running":
                raise RuntimeError("Movement is not running.")
            self.state.update(movement="paused", message="Movement paused.")
            self.wake_movement.set()
            self.publish()
            return self.snapshot()

    async def stop(self) -> dict[str, Any]:
        async with self.operation_lock:
            self.movement_revision += 1
            has_connected_device = any(
                device.simulator is not None for device in self.devices.values()
            )
            if not has_connected_device and self.state["movement"] in {"running", "paused"}:
                await self._cancel_movement()
                self.state["message"] = (
                    "Map movement stopped. Connect an iPhone to simulate its location."
                )
                self.publish()
                return self.snapshot()
            if not has_connected_device:
                raise RuntimeError(
                    "No connected iPhone is available to clear. Its location state may be unknown."
                )
            await self._cancel_movement()
            failures = []
            for udid, device in self.devices.items():
                if device.simulator is None:
                    failures.append(f"iPhone {udid} is disconnected; reconnect it and retry clear.")
                    continue
                try:
                    await device.simulator.clear()
                except Exception as exc:
                    await self._mark_unknown(udid, f"Clear failed: {type(exc).__name__}: {exc}.")
                    failures.append(self.state["message"])
                else:
                    device.location_active = False
                    device.clear_required = False
            if failures:
                self.state["message"] = " ".join(failures)
                self.publish()
                raise RuntimeError(self.state["message"])
            self.state["message"] = "Clear requests succeeded. Verify normal location behavior on each iPhone."
            self.publish()
            return self.snapshot()

    async def _move(self) -> None:
        last_update = time.monotonic()
        try:
            while self.state["movement"] in {"running", "paused"}:
                if self.state["movement"] == "paused":
                    await self.wake_movement.wait()
                    self.wake_movement.clear()
                    last_update = time.monotonic()
                    continue
                try:
                    await asyncio.wait_for(
                        self.wake_movement.wait(), timeout=UPDATE_INTERVAL_SECONDS
                    )
                except asyncio.TimeoutError:
                    pass
                self.wake_movement.clear()
                if self.state["movement"] != "running":
                    continue
                exhausted_route = None
                async with self.operation_lock:
                    if self.state["movement"] == "running":
                        now = time.monotonic()
                        elapsed = now - last_update
                        last_update = now
                        distance = self.state["speed_kmh"] * (1000 / 3600) * elapsed
                        if self.street_route is not None:
                            self.street_distance = min(
                                self.street_distance + distance, self.street_route.cumulative_metres[-1]
                            )
                            latitude, longitude = self.street_route.position_at(self.street_distance)
                            if self.street_distance >= self.street_route.cumulative_metres[-1]:
                                exhausted_route = self.street_route
                        else:
                            latitude, longitude = destination_point(
                                self.state["latitude"],
                                self.state["longitude"],
                                self.state["bearing"],
                                distance,
                            )
                        await self._set_location(latitude, longitude)
                if exhausted_route is not None:
                    from scripts.simulate_street_walk import add_initial_leg, fetch_street_route

                    start = exhausted_route.points[-1]
                    route = await asyncio.to_thread(
                        fetch_street_route, *start, STREET_ROUTE_SECONDS, self.street_bearing
                    )
                    route = add_initial_leg(start, start, route)
                    async with self.operation_lock:
                        if self.street_route is exhausted_route:
                            self.street_route = route
                            self.street_distance = 0.0
                    last_update = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.state["movement"] != "stopped":
                await self._cancel_movement()
                self.state["message"] = f"Movement stopped after an error: {type(exc).__name__}: {exc}"
                self.publish()
        finally:
            if self.movement_task is asyncio.current_task():
                self.movement_task = None


controller = DeviceController()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    if controller.snapshot()["location_active"] and any(
        device.simulator is not None for device in controller.devices.values()
    ):
        try:
            await controller.stop()
        except RuntimeError as exc:
            logger.error("Could not clear all iPhone locations during shutdown: %s", exc)
    await controller._cancel_movement()
    for udid, device in controller.devices.items():
        if device.clear_required:
            logger.error("iPhone %s needs to be reconnected and cleared.", udid)
        cleanup_message = await controller._release_session(device)
        if cleanup_message:
            logger.error("Could not close iPhone %s session during shutdown:%s", udid, cleanup_message)


app = FastAPI(title="Hibiki iPhone Location Simulator", lifespan=lifespan)


def dev() -> None:
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    return controller.snapshot()


@app.post("/api/connect")
async def connect_device(request: ConnectRequest) -> dict[str, Any]:
    try:
        return await controller.connect(request.udid)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/main")
async def set_main_device(request: MainDeviceRequest) -> dict[str, Any]:
    try:
        return await controller.set_main(request.udid)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/location")
async def set_location(request: LocationRequest) -> dict[str, Any]:
    try:
        return await controller.set_location(request.latitude, request.longitude)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/start")
async def start_movement(request: MovementRequest) -> dict[str, Any]:
    try:
        return await controller.start(request)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/street-walk")
async def start_street_walk(request: StreetWalkRequest) -> dict[str, Any]:
    try:
        return await controller.start_street_walk(request)
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/pause")
async def pause_movement() -> dict[str, Any]:
    try:
        return await controller.pause()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/stop")
async def stop_movement() -> dict[str, Any]:
    try:
        return await controller.stop()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.websocket("/api/events")
async def state_events(websocket: WebSocket) -> None:
    await websocket.accept()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
    controller.subscribers.add(queue)
    queue.put_nowait(controller.snapshot())
    try:
        while True:
            await websocket.send_json(await queue.get())
    except WebSocketDisconnect:
        pass
    finally:
        controller.subscribers.discard(queue)
