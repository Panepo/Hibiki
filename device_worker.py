"""Own one iPhone session in a separate process."""

import asyncio
import json
import sys

protocol_output = sys.stdout


def respond(**message: object) -> None:
    protocol_output.write(json.dumps(message) + "\n")
    protocol_output.flush()


async def main() -> int:
    from app import open_direct_device_session

    udid = sys.argv[1] if len(sys.argv) > 1 else None
    started = False
    active = False
    try:
        async with open_direct_device_session(udid) as (simulator, details):
            respond(ok=True, details=details)
            started = True
            try:
                while True:
                    line = await asyncio.to_thread(sys.stdin.readline)
                    if not line:
                        break
                    try:
                        command = json.loads(line)
                        action = command["action"]
                        if action == "set":
                            active = True
                            await simulator.set(command["latitude"], command["longitude"])
                        elif action == "clear":
                            await simulator.clear()
                            active = False
                        else:
                            raise ValueError(f"Unknown iPhone worker action: {action}")
                    except Exception as exc:
                        respond(ok=False, error=f"{type(exc).__name__}: {exc}")
                    else:
                        respond(ok=True)
            finally:
                if active:
                    await simulator.clear()
    except Exception as exc:
        if not started:
            respond(ok=False, error=f"{type(exc).__name__}: {exc}")
            return 0
        print(f"iPhone worker cleanup failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.stdout = sys.stderr
    sys.exit(asyncio.run(main()))
