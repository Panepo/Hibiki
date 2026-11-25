r"""Check USB connectivity and Developer Mode without changing device location.

Run from the project root:
    uv pip install --python .\.venv\Scripts\python.exe "pymobiledevice3>=11.63.1,<12"
    .\.venv\Scripts\python.exe tests\test_check_iphone_connection.py

To see the connection result while running under pytest:
    .\.venv\Scripts\python.exe -m pytest -s tests\test_check_iphone_connection.py::test_check_connection

Use --udid to select a device if more than one is connected.
"""

import argparse
import asyncio
import sys

try:
    from pymobiledevice3.exceptions import NoDeviceConnectedError, PyMobileDevice3Exception
    from pymobiledevice3.lockdown import create_using_usbmux
except ModuleNotFoundError as exc:
    if exc.name != "pymobiledevice3":
        raise
    print(
        'Missing pymobiledevice3. Install it with: '
        'uv pip install --python .\\.venv\\Scripts\\python.exe "pymobiledevice3>=11.63.1,<12"',
        file=sys.stderr,
    )
    sys.exit(1)


async def check_connection(udid: str | None) -> int:
    print("Connecting over USB. Unlock the iPhone and tap Trust if prompted.", flush=True)
    try:
        async with await create_using_usbmux(
            serial=udid, connection_type="USB", pair_timeout=60
        ) as device:
            print("USB connection and pairing: OK")
            print(f"Device type: {device.all_values.get('ProductType', 'unknown')}")
            print(f"iOS version: {device.all_values.get('ProductVersion', 'unknown')}")
            if device.all_values.get("DeviceClass") != "iPhone":
                print("The connected device is not reported as an iPhone.", file=sys.stderr)
                return 1
            enabled = await device.get_developer_mode_status()
            print(f"Developer Mode: {'enabled' if enabled else 'disabled'}")
            if not enabled:
                print("Enable Developer Mode in iPhone Settings, then retry.", file=sys.stderr)
                return 1
    except NoDeviceConnectedError:
        print(
            "No USB device found. Check the cable, unlock the iPhone, and retry.",
            file=sys.stderr,
        )
        return 1
    except (OSError, PyMobileDevice3Exception) as exc:
        print(f"Connection or device check failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(
            "Check the USB cable and trust prompt, and ensure Apple Mobile Device "
            "Service is installed and running on Windows.",
            file=sys.stderr,
        )
        return 1

    print("Connection check passed. Developer services and location simulation were not tested.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udid", help="USB identifier of the iPhone to check")
    args = parser.parse_args()
    return asyncio.run(check_connection(args.udid))


if __name__ == "__main__":
    sys.exit(main())


def test_check_connection():
    """Pytest test wrapper for check_connection."""
    result = asyncio.run(check_connection(None))
    print(f"Connection check result: {result}", flush=True)
    assert result == 0, f"Expected success (0), got {result}"


def test_pytest_wrapper_ignores_pytest_arguments(monkeypatch, capsys):
    async def successful_check(udid):
        assert udid is None
        return 0

    monkeypatch.setattr(sys, "argv", ["pytest", "--rootdir=example"])
    monkeypatch.setattr(sys.modules[__name__], "check_connection", successful_check)

    test_check_connection()

    assert "Connection check result: 0" in capsys.readouterr().out
