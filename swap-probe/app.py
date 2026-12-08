"""HTTP app with controlled anonymous memory usage for disposable VDS tests."""

import json
import math
import mmap
import os
import signal
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

MIB = 1024 * 1024
PAGE_SIZE = mmap.PAGESIZE


def log(event, **fields):
    print(json.dumps({"time": datetime.now(timezone.utc).isoformat(),
                      "event": event, **fields}), flush=True)


@dataclass(frozen=True)
class Config:
    port: int
    memory_mib: int
    startup_extra_mib: int
    startup_hold_seconds: float
    hot_mib: int
    touch_interval_seconds: float

    @classmethod
    def from_env(cls):
        config = cls(
            port=int(os.getenv("PORT", "8080")),
            memory_mib=int(os.getenv("MEMORY_MIB", "128")),
            startup_extra_mib=int(os.getenv("STARTUP_EXTRA_MIB", "0")),
            startup_hold_seconds=float(os.getenv("STARTUP_HOLD_SECONDS", "15")),
            hot_mib=int(os.getenv("HOT_MIB", "0")),
            touch_interval_seconds=float(os.getenv("TOUCH_INTERVAL_SECONDS", "1")),
        )
        if not 1 <= config.port <= 65535:
            raise ValueError("PORT must be between 1 and 65535")
        if min(config.memory_mib, config.startup_extra_mib, config.hot_mib) < 0:
            raise ValueError("Memory sizes must be nonnegative integers in MiB")
        if config.hot_mib > config.memory_mib:
            raise ValueError("HOT_MIB must not exceed MEMORY_MIB")
        if not math.isfinite(config.startup_hold_seconds) or config.startup_hold_seconds < 0:
            raise ValueError("STARTUP_HOLD_SECONDS must be finite and nonnegative")
        if not math.isfinite(config.touch_interval_seconds) or config.touch_interval_seconds <= 0:
            raise ValueError("TOUCH_INTERVAL_SECONDS must be finite and positive")
        return config


def allocate_memory(size_mib, stopping):
    if not size_mib:
        return None
    size = size_mib * MIB
    memory = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    try:
        # Commit every page. Independent random chunks avoid an all-zero,
        # easily compressed workload; temporary allocation is at most 1 MiB.
        for offset in range(0, size, MIB):
            if stopping.is_set():
                memory.close()
                return None
            memory.write(os.urandom(min(MIB, size - offset)))
        return memory
    except BaseException:
        memory.close()
        raise


def process_memory():
    values = {}
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            name, _, value = line.partition(":")
            if name in {"VmRSS", "VmHWM", "VmSwap"}:
                values[name + "_kib"] = int(value.split()[0])
    except (OSError, ValueError):
        pass
    return values


class Workload:
    def __init__(self, config):
        self.config = config
        self.instance_id = str(uuid.uuid4())
        self.started = time.monotonic()
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.phase = "allocating"
        self.failed = False
        self.sweeps = 0
        self.last_sweep_ms = None

    def set_phase(self, phase):
        with self.lock:
            self.phase = phase
        log("phase", instance_id=self.instance_id, phase=phase, **process_memory())

    def snapshot(self):
        with self.lock:
            return {
                "instance_id": self.instance_id,
                "pid": os.getpid(),
                "phase": self.phase,
                "ready": self.phase == "ready",
                "uptime_seconds": round(time.monotonic() - self.started, 3),
                "config": asdict(self.config),
                "hot_sweeps": self.sweeps,
                "last_sweep_ms": self.last_sweep_ms,
                "process_memory": process_memory(),
            }

    def run(self, server):
        steady = extra = None
        try:
            steady = allocate_memory(self.config.memory_mib, self.stopping)
            if self.stopping.is_set():
                return
            self.set_phase("allocating_startup_extra")
            extra = allocate_memory(self.config.startup_extra_mib, self.stopping)
            if self.stopping.is_set():
                return
            if extra is not None:
                self.set_phase("holding_startup_extra")
                if self.stopping.wait(self.config.startup_hold_seconds):
                    return
                extra.close()
                extra = None
            self.set_phase("ready")
            while not self.stopping.wait(self.config.touch_interval_seconds):
                if not self.config.hot_mib:
                    continue
                started = time.monotonic()
                # Write one byte in each hot page, cycling rather than zeroing.
                # The remaining region can become cold and move to swap.
                for offset in range(0, self.config.hot_mib * MIB, PAGE_SIZE):
                    if self.stopping.is_set():
                        return
                    steady[offset] = (steady[offset] + 1) & 255
                with self.lock:
                    self.sweeps += 1
                    self.last_sweep_ms = round((time.monotonic() - started) * 1000, 3)
        except Exception as error:
            self.failed = True
            log("workload_failed", error=repr(error), instance_id=self.instance_id)
            self.set_phase("failed")
            self.stopping.set()
            server.shutdown()
        finally:
            for memory in (extra, steady):
                if memory is not None:
                    memory.close()


def make_handler(workload):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(3)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path not in {"/", "/health", "/stats"}:
                payload, status = {"error": "not found"}, 404
            else:
                payload = workload.snapshot()
                status = 503 if path == "/health" and not payload["ready"] else 200
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, format, *args):
            # External probe records requests; avoid generating disk/log load.
            pass

    return Handler


def main():
    config = Config.from_env()
    workload = Workload(config)
    server = HTTPServer(("0.0.0.0", config.port), make_handler(workload))

    def stop(signum, frame):
        log("stopping", signal=signum, instance_id=workload.instance_id)
        workload.stopping.set()
        # shutdown must run outside the serve_forever thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("starting", instance_id=workload.instance_id, config=asdict(config))
    worker = threading.Thread(target=workload.run, args=(server,), daemon=True)
    worker.start()
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        workload.stopping.set()
        worker.join(timeout=5)
        server.server_close()
    return int(workload.failed)


if __name__ == "__main__":
    raise SystemExit(main())
