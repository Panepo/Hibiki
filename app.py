"""Local web app for simulating an iPhone's location."""

import asyncio
import logging
import math
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from packaging.version import Version
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.simulate_location import DtSimulateLocation


logger = logging.getLogger(__name__)
EARTH_RADIUS_METRES = 6_371_000
UPDATE_INTERVAL_SECONDS = 1.0
MAX_SPEED_KMH = 20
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
async def open_device_session(udid: str | None) -> AsyncIterator[tuple[Any, dict[str, str]]]:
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


class ConnectRequest(BaseModel):
    udid: str | None = Field(default=None, max_length=128)


class LocationRequest(BaseModel):
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)


class MovementRequest(LocationRequest):
    bearing: float = Field(ge=0, lt=360, allow_inf_nan=False)
    speed_kmh: float = Field(ge=0, le=MAX_SPEED_KMH, allow_inf_nan=False)


class DeviceController:
    def __init__(self) -> None:
        self.simulator: Any | None = None
        self.session: Any | None = None
        self.device: dict[str, str] | None = None
        self.movement_task: asyncio.Task[None] | None = None
        self.wake_movement = asyncio.Event()
        self.operation_lock = asyncio.Lock()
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
            "device": None,
            "message": "Connect an iPhone over USB to begin.",
        }

    def snapshot(self) -> dict[str, Any]:
        return {**self.state, "device": self.device}

    def publish(self) -> None:
        snapshot = self.snapshot()
        for queue in tuple(self.subscribers):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(snapshot)

    async def connect(self, udid: str | None) -> dict[str, Any]:
        async with self.operation_lock:
            if self.simulator is not None:
                raise RuntimeError("An iPhone is already connected.")
            self.state.update(
                connection="connecting",
                movement="stopped",
                message="Connecting over USB. Unlock the iPhone and accept any trust prompt.",
            )
            self.publish()
            self.session = open_device_session(udid)
            try:
                self.simulator, self.device = await self.session.__aenter__()
            except Exception as exc:
                self.session = None
                self.device = None
                self.state.update(
                    connection="disconnected",
                    message=f"Connection failed: {type(exc).__name__}: {exc}",
                )
                self.publish()
                raise RuntimeError(self.state["message"]) from exc
            self.state.update(connection="connected", message="iPhone connected and ready.")
            if (
                self.state["latitude"] is not None
                and self.state["longitude"] is not None
                and not self.state["clear_required"]
            ):
                await self._set_location(self.state["latitude"], self.state["longitude"])
                self.state["message"] = "iPhone connected; selected location applied."
            self.publish()
            return self.snapshot()

    async def _release_session(self) -> str | None:
        session, self.session = self.session, None
        self.simulator = None
        self.device = None
        if session is None:
            return None
        try:
            await session.__aexit__(None, None, None)
        except Exception as exc:
            return f" Session cleanup failed: {type(exc).__name__}: {exc}"
        return None

    async def _mark_unknown(self, message: str) -> None:
        task = self.movement_task
        self.movement_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        cleanup_message = await self._release_session()
        self.state.update(
            connection="unknown",
            movement="stopped",
            location_active=True,
            clear_required=True,
            message=f"{message} The iPhone's location state is unknown; retry clear after reconnecting."
            f"{cleanup_message or ''}",
        )
        self.publish()

    async def _set_location(self, latitude: float, longitude: float) -> None:
        if self.simulator is None:
            raise RuntimeError("Connect an iPhone before setting its location.")
        try:
            await self.simulator.set(latitude, longitude)
        except Exception as exc:
            await self._mark_unknown(f"Location update failed: {type(exc).__name__}: {exc}")
            raise RuntimeError(self.state["message"]) from exc
        self.state.update(
            latitude=latitude,
            longitude=longitude,
            location_active=True,
        )
        self.publish()

    async def set_location(self, latitude: float, longitude: float) -> dict[str, Any]:
        async with self.operation_lock:
            if self.simulator is None:
                self.state.update(
                    latitude=latitude,
                    longitude=longitude,
                    location_active=False,
                    message="Starting point selected. Connect an iPhone to apply it.",
                )
                self.publish()
                return self.snapshot()
            if self.state["clear_required"]:
                raise RuntimeError("Retry clearing the previous simulation before setting a location.")
            await self._set_location(latitude, longitude)
            self.state["message"] = "Simulated location set."
            self.publish()
            return self.snapshot()

    async def start(self, request: MovementRequest) -> dict[str, Any]:
        async with self.operation_lock:
            if self.simulator is None:
                raise RuntimeError("Connect an iPhone before starting movement.")
            if self.state["latitude"] is None or self.state["longitude"] is None:
                raise RuntimeError("Choose a starting point on the map first.")
            if self.state["clear_required"]:
                raise RuntimeError("Retry clearing the previous simulation before starting movement.")
            if self.state["movement"] == "running":
                raise RuntimeError("Movement is already running.")
            if self.state["movement"] == "stopped":
                await self._set_location(request.latitude, request.longitude)
            self.state.update(
                movement="running",
                bearing=request.bearing,
                speed_kmh=request.speed_kmh,
                message="Movement running.",
            )
            self.wake_movement.set()
            if self.movement_task is None:
                self.movement_task = asyncio.create_task(self._move())
            self.publish()
            return self.snapshot()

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
            if self.simulator is None:
                raise RuntimeError(
                    "No connected iPhone is available to clear. Its location state may be unknown."
                )
            task, self.movement_task = self.movement_task, None
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            try:
                await self.simulator.clear()
            except Exception as exc:
                await self._mark_unknown(f"Clear failed: {type(exc).__name__}: {exc}")
                raise RuntimeError(self.state["message"]) from exc
            self.state.update(
                movement="stopped",
                location_active=False,
                clear_required=False,
                message="Clear request succeeded. Verify normal location behavior on the iPhone.",
            )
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
                now = time.monotonic()
                elapsed = now - last_update
                last_update = now
                distance = self.state["speed_kmh"] * (1000 / 3600) * elapsed
                latitude, longitude = destination_point(
                    self.state["latitude"],
                    self.state["longitude"],
                    self.state["bearing"],
                    distance,
                )
                async with self.operation_lock:
                    if self.state["movement"] == "running":
                        await self._set_location(latitude, longitude)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.state["connection"] == "connected":
                await self._mark_unknown(
                    f"Movement stopped after an error: {type(exc).__name__}: {exc}"
                )
        finally:
            if self.movement_task is asyncio.current_task():
                self.movement_task = None


controller = DeviceController()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    if controller.simulator is not None and controller.state["location_active"]:
        try:
            await controller.stop()
        except RuntimeError as exc:
            logger.error("Could not clear the iPhone location during shutdown: %s", exc)
    elif controller.session is not None:
        cleanup_message = await controller._release_session()
        if cleanup_message:
            logger.error("Could not close the iPhone session during shutdown:%s", cleanup_message)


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
