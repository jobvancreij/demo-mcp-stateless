#!/usr/bin/env python3
"""A tiny but honest serverless platform, running locally.

This is the "proof" half of the demo. It does what Lambda, Cloud Run and
Cloudflare Workers do, minus everything irrelevant to the argument:

  - ZERO instances until traffic arrives; a request with no warm instance
    COLD-STARTS one (a real `uvicorn server.py` process) and the latency
    is measured and logged;
  - concurrent requests SCALE OUT the fleet (capped at MAX_FLEET);
  - an instance idle for IDLE_TTL seconds is KILLED — scale to zero;
  - requests are routed to whatever instance happens to be free. There is
    no stickiness: two consecutive requests from the same client routinely
    land on two different processes, and the process that answers one may
    not have existed when the previous one was sent.

It dispatches to whatever process is free, and logs each request from the
Mcp-Method / Mcp-Name headers the new spec mirrors out of the body — it
never parses a JSON body. (A real gateway applying per-tool policy reads
exactly those two headers and nothing else, for the same reason.)

Endpoints:  POST /mcp  (proxied to an instance)
            GET  /faas/status  (fleet + event log, for the demo narration)

Usage: .venv/bin/python faas.py   (listens on :9000)
"""

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON = os.path.join(HERE, ".venv", "bin", "python")
IDLE_TTL = 4.0     # seconds of idleness before an instance is killed
MAX_FLEET = 3
BASE_PORT = 9101

_lock = threading.Lock()
_fleet: dict[str, dict] = {}    # name -> {port, proc, busy, last_used, born}
_counter = 0
_starting = 0                   # slots reserved by in-flight cold starts
_events: list[dict] = []
# Every child we have ever spawned, recorded the instant Popen returns. _fleet
# only gains an entry once the instance answers, so a SIGTERM arriving during a
# cold start would otherwise leave that child running forever — and an orphan
# holding an instance port is exactly what breaks the next run (see cold_start).
_spawned: list[subprocess.Popen] = []


def log_event(kind: str, detail: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    with _lock:
        _events.append({"t": stamp, "kind": kind, "detail": detail})
    print(f"[faas {stamp}] {kind:<10} {detail}", flush=True)


def port_is_free(port: int) -> bool:
    """True if nothing currently holds `port`."""
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def cold_start() -> str:
    """Spawn a fresh instance process and wait until it accepts connections."""
    global _counter
    with _lock:
        _counter += 1
        name, port = f"i{_counter}", BASE_PORT + _counter
    # "Someone is listening" is NOT proof that our own child came up. An
    # instance orphaned by an interrupted run still holds its port, and without
    # this check the next gateway would connect to it on the first try, log a
    # 1ms cold start, and then route real traffic to a process it neither owns
    # nor can reap — the measured latency this whole demo rests on, faked.
    if not port_is_free(port):
        raise RuntimeError(
            f"port {port} is already held by another process (an instance "
            f"orphaned by an earlier run?) — refusing to adopt it as {name}")
    t0 = time.monotonic()
    proc = subprocess.Popen(
        [PYTHON, os.path.join(HERE, "server.py")],
        env={**os.environ, "INSTANCE": name, "PORT": str(port)},
    )
    with _lock:
        _spawned.append(proc)
    deadline = time.monotonic() + 20
    while True:
        # Checked before the connect, not only after a failed one: a child that
        # lost a port race dies WITHOUT this loop ever seeing an OSError,
        # because the winner answers on its behalf.
        if proc.poll() is not None:
            raise RuntimeError(f"instance {name} died during cold start")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            if time.monotonic() >= deadline:
                # Falling out of the loop on the deadline used to register the
                # instance as healthy and log a 20s "ready" — every later
                # request would then be proxied to a port nobody is listening
                # on. A hung child is a cold-start failure, same as a dead one.
                proc.kill()
                proc.wait()
                raise RuntimeError(f"instance {name} never accepted connections")
            time.sleep(0.02)
    ms = (time.monotonic() - t0) * 1000
    with _lock:
        _fleet[name] = {"port": port, "proc": proc, "busy": True,
                        "last_used": time.time(), "born": time.time()}
    log_event("COLD-START", f"{name} (pid {proc.pid}) ready in {ms:.0f}ms")
    return name


def acquire_instance() -> str:
    """A free warm instance if one exists, else a cold start (the essence
    of serverless routing: the caller never knows or cares which)."""
    global _starting
    while True:
        with _lock:
            for name, inst in _fleet.items():
                if not inst["busy"]:
                    inst["busy"] = True
                    return name
            # Reserve the slot BEFORE releasing the lock: cold_start() runs
            # unlocked, so counting only _fleet would let N racing callers
            # each see room and overshoot MAX_FLEET.
            room = len(_fleet) + _starting < MAX_FLEET
            if room:
                _starting += 1
        if room:
            try:
                return cold_start()
            finally:
                with _lock:
                    _starting -= 1
        time.sleep(0.02)  # fleet maxed out and busy: queue


def release_instance(name: str) -> None:
    with _lock:
        if name in _fleet:
            _fleet[name]["busy"] = False
            _fleet[name]["last_used"] = time.time()


def reaper() -> None:
    """Scale to zero: kill anything idle past IDLE_TTL."""
    while True:
        time.sleep(0.25)
        now = time.time()
        doomed = []
        with _lock:
            for name, inst in list(_fleet.items()):
                if not inst["busy"] and now - inst["last_used"] > IDLE_TTL:
                    del _fleet[name]
                    # Remaining count is taken here, not after the loop: two
                    # instances reaped in one pass must not both log "now 0".
                    doomed.append((name, inst, len(_fleet)))
        for name, inst, remaining in doomed:
            inst["proc"].terminate()   # exact child PID, nothing broader
            try:
                inst["proc"].wait(timeout=5)
            except subprocess.TimeoutExpired:
                # A child that ignores SIGTERM must not take the reaper thread
                # down with it: without this, one stuck instance ends reaping
                # for the rest of the run and every later act narrates a
                # scale-to-zero that never happened.
                inst["proc"].kill()
                inst["proc"].wait()
            log_event("REAP", f"{name} idle {IDLE_TTL:.0f}s -> killed "
                              f"(fleet now {remaining})")


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def do_GET(self):
        if self.path == "/faas/status":
            with _lock:
                body = json.dumps({
                    "fleet": sorted(_fleet), "events": _events,
                }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # Legacy clients probe GET /mcp for the old standalone SSE stream;
        # 405 is the spec-sanctioned "no such thing here".
        self.send_error(405)

    do_DELETE = do_GET

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            name = acquire_instance()
        except Exception as exc:
            # A cold start that fails must still answer. Letting this escape
            # closes the socket with no status line at all, so the client sees
            # a bare connection reset instead of the reason.
            log_event("ERROR", f"cold start failed: {exc}")
            self.send_error(503, "no instance available")
            return
        # The routing log below reads ONLY mirrored headers — never the body.
        log_event("ROUTE", f"{self.headers.get('Mcp-Method', '(legacy)'):<14}"
                           f" {self.headers.get('Mcp-Name') or '-':<20} -> {name}")
        conn = None
        try:
            # Talk to the instance first, and only then start writing our own
            # response — so an upstream failure can still be reported as a 502
            # rather than arriving after the headers are already on the wire.
            try:
                with _lock:
                    port = _fleet[name]["port"]
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                conn.request("POST", self.path, body=body,
                             headers={k: v for k, v in self.headers.items()
                                      if k.lower() != "host"})
                resp = conn.getresponse()
                payload, status = resp.read(), resp.status
                headers = [(k, v) for k, v in resp.getheaders()
                           if k.lower() not in ("date", "server",
                                                "transfer-encoding",
                                                "connection")]
            except OSError as exc:
                # Evict it: an instance that failed to answer is not coming
                # back, and leaving it in _fleet sends the next few requests
                # straight back to the same corpse until the reaper notices.
                log_event("ERROR", f"upstream {name} failed: {exc}")
                with _lock:
                    dead = _fleet.pop(name, None)
                if dead is not None and dead["proc"].poll() is None:
                    dead["proc"].terminate()
                self.send_error(502, "upstream instance failed")
                return
            self.send_response(status)
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)
        finally:
            if conn is not None:
                conn.close()   # in the finally: a broken client pipe on the
                               # write above must not leak the upstream socket
            release_instance(name)


def shutdown(*_):
    # _spawned, not _fleet: a child still mid-cold-start is not in _fleet yet,
    # and killing the gateway during that window is exactly how an orphan that
    # holds an instance port for the rest of the day gets created.
    with _lock:
        procs = list(_spawned)
        _spawned.clear()
        _fleet.clear()
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
    for proc in procs:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    dbfile = os.path.join(HERE, "jobs.db")
    if os.path.exists(dbfile):
        os.remove(dbfile)
    threading.Thread(target=reaper, daemon=True).start()
    print(f"[faas] serverless gateway on :9000 — 0 instances warm, "
          f"idle-TTL {IDLE_TTL:.0f}s, max fleet {MAX_FLEET}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 9000), Gateway).serve_forever()
