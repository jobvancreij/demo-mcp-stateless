#!/usr/bin/env python3
"""A tiny but honest serverless platform, running locally.

This is the "proof" half of the demo. It does what Lambda, Cloud Run and
Cloudflare Workers do, minus everything irrelevant to the argument:

  - ZERO instances until traffic arrives; a request with no warm instance
    COLD-STARTS one (a real `uvicorn server.py` process) and the latency
    is measured and logged;
  - concurrent requests SCALE OUT the fleet (capped at MAX_FLEET);
  - an instance idle for IDLE_TTL seconds is KILLED — scale to zero;
  - requests are routed to whatever instance happens to be free, and nothing
    ties a client to a process. It is not adversarial about it — with a warm
    fleet and sequential traffic the first free instance is often the same
    one twice — it simply makes no promise, and the reaper keeps cashing
    that in: the process that answers one request routinely did not exist
    when the previous one was sent.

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
_closing = False                # set by shutdown(): stop spawning children
_events: list[dict] = []
# Instance NAMES climb forever (i1, i2, ... — the demo's whole narration
# depends on that), but ports are a pool of MAX_FLEET, returned when an
# instance dies. Allocating a fresh port per cold start instead would walk off
# into port space no preflight can cover, and this run alone spawns eight
# instances for three concurrent slots.
_free_ports: list[int] = [BASE_PORT + i for i in range(1, MAX_FLEET + 1)]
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
    """True if no process is currently LISTENING on `port`.

    SO_REUSEADDR matters here. Ports are recycled, and the instance that just
    died leaves its accepted connections in TIME_WAIT on the same local port
    for a minute or so. A plain bind() fails on those, so without this the
    reaper's own tidiness would look identical to "an orphan is squatting the
    port" and every cold start after the first reap would be refused.
    With the flag, the bind still fails against a live listener — which is the
    condition this check exists to catch — but tolerates the corpse's wake.
    """
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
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
        name = f"i{_counter}"
    # Wait for a port rather than popping an empty pool. The reaper drops an
    # instance from _fleet under the lock but only hands its port back after
    # terminate()+wait(), so for that window a caller can legitimately see
    # room in the fleet while every port is still spoken for. Popping
    # unguarded there raises IndexError, and the request 503s for no reason
    # the log would ever explain.
    port_deadline = time.monotonic() + 10
    while True:
        with _lock:
            if _free_ports:
                port = _free_ports.pop(0)
                break
        if time.monotonic() >= port_deadline:
            raise RuntimeError("no instance port came free")
        time.sleep(0.01)
    try:
        # "Someone is listening" is NOT proof that our own child came up. An
        # instance orphaned by an interrupted run still holds its port, and
        # without this check the next gateway would connect to it on the first
        # try, log a 1ms cold start, and then route real traffic to a process
        # it neither owns nor can reap — the measured latency this whole demo
        # rests on, faked.
        if not port_is_free(port):
            raise RuntimeError(
                f"port {port} is already held by another process (an instance "
                f"orphaned by an earlier run?) — refusing to adopt it as {name}")
        t0 = time.monotonic()
        # Spawn and record under one lock, and refuse to spawn at all once
        # shutdown() has started. Without the flag, a worker already waiting on
        # this lock when shutdown() clears _spawned would go on to fork a child
        # that nothing will ever terminate — an orphan holding an instance port
        # for the rest of the day, which is exactly what port_is_free refuses
        # to adopt on the next run.
        with _lock:
            if _closing:
                raise RuntimeError("gateway is shutting down")
            # Drop children we have already buried, so this list tracks the
            # live fleet instead of growing for the life of the process.
            _spawned[:] = [p for p in _spawned if p.poll() is None]
            proc = subprocess.Popen(
                [PYTHON, os.path.join(HERE, "server.py")],
                # REQUEST_STATE_MODE is set, not merely inherited: a stray
                # export would otherwise give every instance its own key and
                # break Act 3 while the narration insists it should work.
                env={**os.environ, "INSTANCE": name, "PORT": str(port),
                     "REQUEST_STATE_MODE": "shared"},
            )
            _spawned.append(proc)
        deadline = time.monotonic() + 20
        while True:
            # Checked before the connect, not only after a failed one: a child
            # that lost a port race dies WITHOUT this loop ever seeing an
            # OSError, because the winner answers on its behalf.
            if proc.poll() is not None:
                raise RuntimeError(f"instance {name} died during cold start")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    # Falling out of the loop on the deadline used to register
                    # the instance as healthy and log a 20s "ready" — every
                    # later request would then be proxied to a port nobody is
                    # listening on. A hung child is a cold-start failure, same
                    # as a dead one.
                    proc.kill()
                    proc.wait()
                    raise RuntimeError(
                        f"instance {name} never accepted connections")
                time.sleep(0.02)
    except BaseException:
        # The port was never handed to a live fleet entry, so it must go back
        # to the pool here or MAX_FLEET shrinks by one for the rest of the run.
        with _lock:
            _free_ports.append(port)
        raise
    ms = (time.monotonic() - t0) * 1000
    with _lock:
        _fleet[name] = {"port": port, "proc": proc, "busy": True,
                        "last_used": time.time(), "born": time.time()}
    log_event("COLD-START", f"{name} (pid {proc.pid}) ready in {ms:.0f}ms")
    return name


def acquire_instance(timeout: float = 30.0) -> str:
    """A free warm instance if one exists, else a cold start (the essence
    of serverless routing: the caller never knows or cares which).

    Bounded: if every instance is wedged, callers must get a 503 rather than
    queue forever. ThreadingHTTPServer gives each request its own thread, so
    an unbounded wait here piles up threads silently and the demo simply
    stops, with nothing in the log to say why.
    """
    global _starting
    deadline = time.monotonic() + timeout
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
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"fleet of {MAX_FLEET} saturated for {timeout:.0f}s")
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
            # Only after wait(): the dead child still holds the socket until
            # it is reaped, and handing the port back early would fail the
            # next cold start's port_is_free check.
            with _lock:
                _free_ports.append(inst["port"])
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

    def do_DELETE(self):
        # The legacy client ends a session with DELETE /mcp. There is no
        # session here to end and no instance worth waking to say so, and the
        # status log is not something a DELETE should hand back either.
        self.send_error(405)

    def do_POST(self):
        # Content-Length only. A chunked body would read as zero bytes here and
        # then be forwarded with its Transfer-Encoding header intact, so the
        # instance would wait for a body that never comes — a hang whose cause
        # is invisible. Refusing is honest; every client in this repo sends
        # Content-Length.
        # get_all, not get: only the FIRST header of that name comes back from
        # get(), so "Transfer-Encoding: gzip" followed by a second
        # "Transfer-Encoding: chunked" would slip past into the very hang this
        # check exists to prevent.
        encodings = " ".join(self.headers.get_all("Transfer-Encoding") or [])
        if "chunked" in encodings.lower():
            log_event("ERROR", "chunked request body — not supported")
            self.send_error(411, "chunked bodies not supported")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length < 0:
                # int("-5") parses fine, and rfile.read(-1) then reads to EOF —
                # which for a keep-alive client never comes, hanging the worker.
                raise ValueError("negative")
        except ValueError:
            # Letting this raise escapes do_POST and closes the socket with no
            # status line at all — a bare reset where the 411 and 503 branches
            # both take care to answer.
            log_event("ERROR", "malformed Content-Length")
            self.send_error(400, "malformed Content-Length")
            return
        body = self.rfile.read(length)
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
            except (OSError, KeyError) as exc:
                # Evict it: an instance that failed to answer is not coming
                # back, and leaving it in _fleet sends the next few requests
                # straight back to the same corpse until the reaper notices.
                # KeyError is caught with it so that a missing _fleet entry
                # cannot escape and close the socket with no status line.
                log_event("ERROR", f"upstream {name} failed: {exc!r}")
                with _lock:
                    dead = _fleet.pop(name, None)
                if dead is not None:
                    if dead["proc"].poll() is None:
                        dead["proc"].terminate()
                    # Bounded, exactly as in the reaper: an instance wedged
                    # enough to fail a request is the likeliest one to ignore
                    # SIGTERM too, and an unbounded wait here would block this
                    # request thread forever AND strand its port, shrinking
                    # the fleet cap for the rest of the run.
                    try:
                        dead["proc"].wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        dead["proc"].kill()
                        dead["proc"].wait()
                    with _lock:              # only once it is really gone
                        _free_ports.append(dead["port"])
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
    # Deaf to further signals first: run_demo.sh's Ctrl-C reaches the whole
    # process group and its EXIT trap then sends SIGTERM to the same pid, so a
    # second entry is routine. Re-entering the locked section below would
    # deadlock on a non-reentrant lock, and re-entering the wait loop would
    # sys.exit out from under the first pass.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # _spawned, not _fleet: a child still mid-cold-start is not in _fleet yet,
    # and killing the gateway during that window is exactly how an orphan that
    # holds an instance port for the rest of the day gets created. _closing
    # shuts the door behind us — a worker that takes the lock after this point
    # must not spawn a child into a list nobody will read again.
    global _closing
    with _lock:
        _closing = True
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
