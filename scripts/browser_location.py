"""Obtain this computer's location through a local browser permission prompt."""

import json
import math
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any


PAGE = b"""<!doctype html>
<html><head><meta charset="utf-8"><title>Computer location</title></head>
<body>
<p>Share this computer's approximate location for the iPhone movement simulation.</p>
<button id="share">Share location</button><p id="status"></p>
<script>
const status = document.getElementById("status");
async function send(data) {
    try {
        const response = await fetch(window.location.pathname, {
            method: "POST", headers: {"Content-Type": "application/json"},
            body: JSON.stringify(data)
        });
        status.textContent = response.ok ? "Result sent. You can close this tab." : "Could not send result.";
    } catch (error) {
        status.textContent = "Could not send result: " + error;
    }
}
document.getElementById("share").onclick = () => {
    if (!navigator.geolocation) {
        send({error: "Browser geolocation is unavailable."});
        return;
    }
    status.textContent = "Waiting for location permission...";
    navigator.geolocation.getCurrentPosition(
        p => send({latitude: p.coords.latitude, longitude: p.coords.longitude, accuracy: p.coords.accuracy}),
        e => send({error: e.message}),
        {enableHighAccuracy: true, timeout: 60000, maximumAge: 0}
    );
};
</script></body></html>"""


def computer_location() -> tuple[float, float, float]:
    token = "/" + secrets.token_urlsafe(24)
    result: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            if self.path != token:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(PAGE)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(PAGE)

        def do_POST(self) -> None:
            expected_origin = f"http://127.0.0.1:{server.server_port}"
            if self.path != token or self.headers.get("Origin") != expected_origin:
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2048:
                    raise ValueError("Invalid request length")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Invalid location response")
            except (ValueError, UnicodeDecodeError):
                self.send_error(400)
                return
            result.append(data)
            self.send_response(204)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 1
        url = f"http://127.0.0.1:{server.server_port}{token}"
        print("Open this local page and allow location access:", url, flush=True)
        if not webbrowser.open(url):
            print("Browser did not open automatically; open the URL above.", file=sys.stderr)
        deadline = time.monotonic() + 120
        while not result and time.monotonic() < deadline:
            server.handle_request()
    if not result:
        raise TimeoutError("Timed out waiting for the browser location.")
    data = result[0]
    if "error" in data:
        raise RuntimeError(f"Browser location failed: {data['error']}")
    try:
        latitude, longitude, accuracy = (
            float(data["latitude"]),
            float(data["longitude"]),
            float(data["accuracy"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Browser returned an invalid location.") from exc
    if not (
        all(math.isfinite(value) for value in (latitude, longitude, accuracy))
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
        and accuracy >= 0
    ):
        raise ValueError("Browser returned an invalid location.")
    return latitude, longitude, accuracy
