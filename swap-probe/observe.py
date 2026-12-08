"""Run outside the test VDS; write one JSON line per HTTP observation."""

import argparse
import json
import math
import time
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def positive_seconds(value):
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than zero")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Full health URL, e.g. https://app.example/health")
    parser.add_argument("--interval", type=positive_seconds, default=1)
    parser.add_argument("--timeout", type=positive_seconds, default=3)
    parser.add_argument("--count", type=int, default=0, help="0 = until Ctrl+C")
    args = parser.parse_args()
    if args.count < 0:
        parser.error("--count must be nonnegative")
    attempt = 0
    try:
        while args.count == 0 or attempt < args.count:
            started = time.monotonic()
            row = {"time": datetime.now(timezone.utc).isoformat(), "status": None}
            try:
                try:
                    response = urlopen(args.url, timeout=args.timeout)
                except HTTPError as error:
                    response = error
                with response:
                    row["status"] = response.status
                    body = response.read(64 * 1024)
                try:
                    payload = json.loads(body)
                    if isinstance(payload, dict):
                        for key in ("instance_id", "phase", "ready", "process_memory"):
                            if key in payload:
                                row[key] = payload[key]
                except (ValueError, UnicodeError):
                    pass
            except (OSError, URLError, HTTPException, ValueError) as error:
                row["error"] = str(error)
            row["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
            print(json.dumps(row), flush=True)
            attempt += 1
            if args.count == 0 or attempt < args.count:
                time.sleep(max(0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
