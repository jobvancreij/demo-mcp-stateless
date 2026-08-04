#!/usr/bin/env python3
"""The four claims run_demo.sh doesn't make — each one actually executed.

run_demo.sh proves the happy path: instances die, the protocol doesn't care.
These are the adversarial checks behind the article's sharper claims, which
need either a lying client or a deliberately misconfigured server, so they
don't belong in the narrated walkthrough:

  1. mirrored headers are enforced — lie in Mcp-Name and you get -32020;
  2. the requestState blob, decrypted, is bookkeeping and not a session;
  3. tamper with the arguments and the retry is refused on the request binding;
  4. RequestStateSecurity.ephemeral() — the SDK's DEFAULT — breaks the moment
     round 2 lands on a different instance.

No gateway involved: this starts its own server processes on its own ports so
each check names exactly which instance did what.

Usage: .venv/bin/python probes.py
"""

import contextlib
import fcntl
import http.client
import json
import os
import socket
import subprocess
import sys
import time

from mcp.server.request_state import AESGCMRequestStateCodec

from server import REQUEST_STATE_KEY

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON = sys.executable
PROTOCOL = "2026-07-28"

_META = {
    "io.modelcontextprotocol/protocolVersion": PROTOCOL,
    "io.modelcontextprotocol/clientInfo": {"name": "probes", "version": "1.0.0"},
    "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}},
}


@contextlib.contextmanager
def sole_instance():
    """Refuse to run while another probes.py is running.

    The per-port check in start() catches a leftover server, but two copies
    launched at the same instant can both see a port free before either child
    binds it. One exclusive lock removes the race outright rather than
    narrowing it.
    """
    path = os.path.join(HERE, ".probes.lock")
    with open(path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError(
                "another probes.py is already running — refusing to start, "
                "because its servers would answer this run's checks")
        yield


def start(name: str, port: int, ephemeral: bool = False) -> subprocess.Popen:
    """Start one instance, refusing to mistake anyone else's for ours.

    Connecting to the port is not proof of ownership: a second copy of this
    script (or a leftover server) already listening there would make every
    check below silently PASS against someone else's process. For a script
    whose only job is verification, a false PASS is the worst outcome there
    is, so the port must be provably free first and the child provably alive
    after.
    """
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            raise RuntimeError(
                f"port {port} is already in use — another probes.py or a "
                f"leftover server is running; refusing to test against it")
    env = {**os.environ, "INSTANCE": name, "PORT": str(port)}
    if ephemeral:
        env["REQUEST_STATE_MODE"] = "ephemeral"
    proc = subprocess.Popen([PYTHON, os.path.join(HERE, "server.py")], env=env)
    deadline = time.monotonic() + 20
    while True:
        if proc.poll() is not None:
            raise RuntimeError(f"{name} died during startup")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return proc
        except OSError:
            if time.monotonic() >= deadline:
                proc.kill()
                proc.wait()
                raise RuntimeError(f"{name} never came up")
            time.sleep(0.02)


def post(port: int, params: dict, *, mcp_name: str | None = None,
         method: str = "tools/call", request_id: int = 1) -> dict:
    """One JSON-RPC request. `mcp_name` overrides the mirrored header so we can
    deliberately disagree with the body."""
    body = json.dumps({"jsonrpc": "2.0", "id": request_id,
                       "method": method,
                       "params": {**params, "_meta": _META}}).encode()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL,
        "Mcp-Method": method,
        "Mcp-Name": mcp_name if mcp_name is not None else params.get("name", ""),
        "Content-Length": str(len(body)),
    }
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("POST", "/mcp", body=body, headers=headers)
        resp = conn.getresponse()
        return {"status": resp.status, "body": json.loads(resp.read() or b"{}")}
    finally:
        conn.close()


def head(title: str) -> None:
    print(f"\n{'=' * 74}\n{title}\n{'=' * 74}")


BOOK = {"name": "book_flight",
        "arguments": {"origin": "AMS", "destination": "TYO"}}


def main() -> int:
    failures = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
        if detail:
            print(f"         {detail}")
        if not ok:
            failures.append(label)

    # Inside the try from the first spawn onward, so a failure to start the
    # fourth server still tears down the three already running.
    started: list[subprocess.Popen] = []
    try:
        for args in (("shared-a", 9201, False), ("shared-b", 9202, False),
                     ("ephem-c", 9203, True), ("ephem-d", 9204, True)):
            started.append(start(args[0], args[1], args[2]))
        print("started shared-a:9201 shared-b:9202 (shared key), "
              "ephem-c:9203 ephem-d:9204 (per-process keys)")

        # -- 1 ------------------------------------------------------------
        head("PROBE 1 — the mirrored headers are enforced, not decorative")
        print("  POST tools/call with body name='book_flight' but a header")
        print("  claiming Mcp-Name: whoami — the gateway would route on the")
        print("  header, so the server must refuse the disagreement.")
        r = post(9201, BOOK, mcp_name="whoami")
        err = r["body"].get("error", {})
        check("HTTP 400 + JSON-RPC -32020",
              r["status"] == 400 and err.get("code") == -32020,
              f"HTTP {r['status']}  {err.get('code')}  {err.get('message')}")

        # -- 2 ------------------------------------------------------------
        head("PROBE 2 — what is actually inside the sealed requestState")
        r = post(9201, BOOK)
        result = r["body"].get("result", {})
        state = result.get("requestState")
        check("round 1 returned resultType=input_required + requestState",
              result.get("resultType") == "input_required" and bool(state))
        if not state:
            return 1
        asked = list((result.get("inputRequests") or {}).keys())
        print(f"  inputRequests (plaintext, the client must answer): {asked}")
        print(f"  requestState (opaque to the client): {state[:56]}...")
        print(f"  ...{len(state)} chars total\n")
        envelope = json.loads(
            AESGCMRequestStateCodec([REQUEST_STATE_KEY]).unseal(state))
        print("  Decrypted with the server's key:")
        for k, v in envelope.items():
            print(f"    {k:5} {v}")
        print(f"\n  ttl: exp - iat = {envelope['exp'] - envelope['iat']:.1f}s")
        check("no route, no fare, no passenger — bookkeeping, not a session",
              "AMS" not in json.dumps(envelope) and "TYO" not in json.dumps(envelope))
        check("bound to the method and tool it was minted for",
              envelope.get("m") == "tools/call"
              and envelope.get("t") == "book_flight")
        check("no principal claim (this transport is unauthenticated)",
              "p" not in envelope)

        # -- 3 ------------------------------------------------------------
        head("PROBE 3 — the same blob, replayed onto different arguments")
        answer = {"inputResponses": {asked[0]: {"action": "accept",
                                                "content": {"seat": "window"}}},
                  "requestState": state}
        print("  First the honest retry, deliberately sent to the OTHER")
        print("  instance — shared-b never saw round 1:")
        r = post(9202, {**BOOK, **answer}, request_id=2)
        text = ((r["body"].get("result", {}).get("content") or [{}])[0]
                .get("text", ""))
        check("shared-b completed a booking shared-a started", "Booked" in text,
              text)

        print("\n  Now the same blob against tampered arguments (TYO -> LHR),")
        print("  which is what a client rewriting the request would send:")
        tampered = {"name": "book_flight",
                    "arguments": {"origin": "AMS", "destination": "LHR"}}
        r = post(9202, {**tampered, **answer}, request_id=3)
        err = r["body"].get("error", {})
        check("rejected on the request binding",
              err.get("code") == -32602,
              f"{err.get('code')}  {err.get('message')}")

        # -- 4 ------------------------------------------------------------
        head("PROBE 4 — ephemeral() is the SDK default, and it is a trap")
        print("  ephem-c and ephem-d each hold a key generated at startup and")
        print("  held only by that process — the policy MCPServer installs when")
        print("  request_state_security= is omitted.\n")
        r = post(9203, BOOK, request_id=4)
        eph_state = r["body"].get("result", {}).get("requestState")
        eph_asked = list(
            (r["body"].get("result", {}).get("inputRequests") or {}).keys())
        check("ephem-c minted round-1 state", bool(eph_state))
        if not eph_state:
            return 1
        eph_answer = {
            "inputResponses": {eph_asked[0]: {"action": "accept",
                                              "content": {"seat": "window"}}},
            "requestState": eph_state}

        r = post(9203, {**BOOK, **eph_answer}, request_id=5)
        text = ((r["body"].get("result", {}).get("content") or [{}])[0]
                .get("text", ""))
        check("retry on ephem-c (the minting instance) succeeds",
              "Booked" in text, text)

        r = post(9204, {**BOOK, **eph_answer}, request_id=6)
        err = r["body"].get("error", {})
        check("retry on ephem-d (any other instance) is refused",
              err.get("code") == -32602,
              f"{err.get('code')}  {err.get('message')}")
        print("\n  Same code, same request, same answer — the only difference")
        print("  is which process picked it up. That is session affinity,")
        print("  reintroduced by a default.")

    finally:
        for proc in started:
            if proc.poll() is None:
                proc.terminate()
        for proc in started:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    head("SUMMARY")
    if failures:
        print(f"  {len(failures)} check(s) FAILED: " + ", ".join(failures))
        return 1
    print("  All checks passed.")
    return 0


if __name__ == "__main__":
    try:
        with sole_instance():
            sys.exit(main())
    except RuntimeError as exc:
        # A setup failure must read as a refusal, not as a stack trace that
        # could be mistaken for one of the checks failing.
        print(f"probes.py: {exc}", file=sys.stderr)
        sys.exit(2)
