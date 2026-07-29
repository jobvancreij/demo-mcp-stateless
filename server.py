#!/usr/bin/env python3
"""A stateless MCP server (spec revision 2026-07-28), stdlib only.

This file is the whole server. There is no framework, no SDK, no session
table — that absence is the point. Under the 2026-07-28 revision an MCP
server is a plain HTTP service: one POST endpoint, every request
self-contained. Run several copies of this file behind any load balancer
and the protocol just works.

Concepts demonstrated, and where:

  1. No handshake / no sessions ...... do_POST (there is no initialize case)
  2. Header mirroring + validation ... _validate_headers (Mcp-Method, Mcp-Name)
  3. Cacheable list results .......... tools/list (ttlMs / cacheScope)
  4. Multi Round-Trip Requests ....... book_flight (InputRequiredResult,
                                       HMAC-protected requestState)
  5. Explicit handles for state ...... start_report / get_report (SQLite as a
                                       stand-in for any shared datastore)
  6. The anti-pattern ................ start_report_naive / get_report_naive
                                       (in-process memory: breaks behind a LB)

Usage:  INSTANCE=blue PORT=9001 python3 server.py
"""

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROTOCOL_VERSION = "2026-07-28"
INSTANCE = os.environ.get("INSTANCE", "solo")
PORT = int(os.environ.get("PORT", "9001"))
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jobs.db")

# Demo-only signing key. requestState round-trips through the client, so the
# spec requires integrity protection when its content matters (SEP-2322 §4).
# In production this comes from a secret store and is shared by all instances.
STATE_KEY = b"demo-signing-key-do-not-ship"

# The anti-pattern: per-process memory. Each instance has its OWN copy of
# this dict, so a handle stored here is invisible to the other instances.
NAIVE_JOBS = {}

# Instance-local request counter — exists to show that per-instance memory
# is meaningless behind a load balancer (each instance counts only its own).
SERVED = 0


# --------------------------------------------------------------------------
# requestState: the server's context for a paused MRTR call, packed into an
# opaque blob the CLIENT carries. Any instance can verify and unpack it —
# that is how a multi-step interaction survives round-robin routing.
# --------------------------------------------------------------------------

def pack_state(payload: dict) -> str:
    payload = dict(payload, exp=time.time() + 300)  # short TTL, per spec
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    sig = hmac.new(STATE_KEY, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def unpack_state(blob: str) -> dict | None:
    try:
        body, sig = blob.rsplit(".", 1)
        want = hmac.new(STATE_KEY, body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, want):
            return None  # tampered — reject, per spec MUST
        payload = json.loads(base64.urlsafe_b64decode(body))
        if time.time() > payload.get("exp", 0):
            return None  # expired
        return payload
    except Exception:
        return None


# --------------------------------------------------------------------------
# Shared store: SQLite here, but read it as "Postgres / Redis / DynamoDB".
# State that must outlive one request lives in a real datastore, keyed by a
# handle the client carries — never in the memory of one server process.
# --------------------------------------------------------------------------

def db():
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS jobs ("
        " handle TEXT PRIMARY KEY, topic TEXT, created_by TEXT,"
        " ready_at REAL)"
    )
    return conn


# --------------------------------------------------------------------------
# Tool implementations. Each returns a JSON-RPC "result" object.
# --------------------------------------------------------------------------

def tool_whoami(args, params):
    return text_result(
        f"instance={INSTANCE} (this process has served {SERVED} requests)"
    )


def tool_book_flight(args, params):
    """MRTR: a tool that needs a mid-call answer from the user.

    Old spec: the server sent elicitation/create back down an open SSE
    stream — which pinned the whole exchange to one server process.
    New spec: we RETURN 'input_required' and the call ends. The client
    gathers the answer and retries with inputResponses + our requestState.
    The retry may land on any instance; requestState carries the context.
    """
    responses = params.get("inputResponses") or {}

    if "seat_choice" not in responses:
        # Round trip 1: we can't finish — hand the question back.
        return {
            "resultType": "input_required",
            "inputRequests": {
                "seat_choice": {
                    "method": "elicitation/create",
                    "params": {
                        "mode": "form",
                        "message": f"Booking {args['origin']}->{args['destination']}: window or aisle?",
                        "requestedSchema": {
                            "type": "object",
                            "properties": {"seat": {"type": "string", "enum": ["window", "aisle"]}},
                            "required": ["seat"],
                        },
                    },
                }
            },
            "requestState": pack_state(
                {"origin": args["origin"], "destination": args["destination"],
                 "fare": "437.00 EUR", "asked_by": INSTANCE}
            ),
        }

    # Round trip 2: possibly a different instance. Everything we knew when
    # we paused comes back to us inside the (verified) requestState blob.
    state = unpack_state(params.get("requestState") or "")
    if state is None:
        return rpc_error_result("requestState failed integrity check — rejected")
    seat = responses["seat_choice"].get("content", {}).get("seat", "?")
    return text_result(
        f"Booked {state['origin']}->{state['destination']} ({seat} seat, "
        f"fare {state['fare']}). Quote taken by instance '{state['asked_by']}', "
        f"booking completed by instance '{INSTANCE}'."
    )


def tool_start_report(args, params):
    """Long-running work, done right: mint a handle, persist to shared store."""
    handle = f"job_{uuid.uuid4().hex[:8]}"
    with db() as conn:
        conn.execute(
            "INSERT INTO jobs VALUES (?,?,?,?)",
            (handle, args["topic"], INSTANCE, time.time() + 2.0),
        )
    return text_result(
        f"Report on '{args['topic']}' started by instance '{INSTANCE}'. "
        f"Poll with get_report. handle={handle}", meta={"handle": handle},
    )


def tool_get_report(args, params):
    with db() as conn:
        row = conn.execute(
            "SELECT topic, created_by, ready_at FROM jobs WHERE handle=?",
            (args["handle"],),
        ).fetchone()
    if row is None:
        return rpc_error_result(f"unknown handle {args['handle']}")
    topic, created_by, ready_at = row
    if time.time() < ready_at:
        return text_result(f"Report '{topic}' still running — ask again shortly.")
    return text_result(
        f"Report on '{topic}' ready: \"All 3 instances agree: statelessness "
        f"is fine.\" (started on '{created_by}', fetched from '{INSTANCE}')"
    )


def tool_start_report_naive(args, params):
    """The anti-pattern: state in process memory. Works with exactly one
    server instance; silently breaks the moment a load balancer exists."""
    handle = f"naive_{uuid.uuid4().hex[:8]}"
    NAIVE_JOBS[handle] = args["topic"]
    return text_result(
        f"(naive) stored job in the process memory of instance "
        f"'{INSTANCE}'. handle={handle}", meta={"handle": handle},
    )


def tool_get_report_naive(args, params):
    topic = NAIVE_JOBS.get(args["handle"])
    if topic is None:
        return rpc_error_result(
            f"unknown handle {args['handle']} — instance '{INSTANCE}' has "
            f"never heard of it (it lives in another process's memory)"
        )
    return text_result(f"(naive) report on '{topic}' ready — you got lucky "
                       f"and hit instance '{INSTANCE}' again.")


TOOLS = {
    "whoami": (tool_whoami, "Report which server instance answered.", {
        "type": "object", "properties": {}}),
    "book_flight": (tool_book_flight, "Book a flight; asks a follow-up question mid-call (MRTR).", {
        "type": "object",
        "properties": {"origin": {"type": "string"}, "destination": {"type": "string"}},
        "required": ["origin", "destination"]}),
    "start_report": (tool_start_report, "Start a report job (handle + shared store).", {
        "type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]}),
    "get_report": (tool_get_report, "Fetch a report by handle.", {
        "type": "object", "properties": {"handle": {"type": "string"}}, "required": ["handle"]}),
    "start_report_naive": (tool_start_report_naive, "ANTI-PATTERN: job in process memory.", {
        "type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]}),
    "get_report_naive": (tool_get_report_naive, "ANTI-PATTERN: fetch from process memory.", {
        "type": "object", "properties": {"handle": {"type": "string"}}, "required": ["handle"]}),
}


# --------------------------------------------------------------------------
# JSON-RPC plumbing
# --------------------------------------------------------------------------

def text_result(text, meta=None):
    result = {"content": [{"type": "text", "text": text}], "isError": False}
    if meta:
        result["_meta"] = meta
    return result


def rpc_error_result(text):
    return {"content": [{"type": "text", "text": text}], "isError": True}


class Handler(BaseHTTPRequestHandler):
    server_version = f"stateless-mcp/{INSTANCE}"

    def log_message(self, fmt, *a):  # quieter logs: one line per request
        print(f"[{INSTANCE}] {fmt % a}")

    def _reply(self, status, obj):
        body = json.dumps(obj, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Served-By", INSTANCE)
        self.end_headers()
        self.wfile.write(body)

    def _rpc_error(self, status, rpc_id, code, message):
        self._reply(status, {"jsonrpc": "2.0", "id": rpc_id,
                             "error": {"code": code, "message": message}})

    # Old-spec clients open GET streams and DELETE sessions. This revision:
    # 405, there is nothing here but POST.
    def do_GET(self):
        self.send_error(405, "Method Not Allowed (2026-07-28: POST only)")

    do_DELETE = do_GET

    def _validate_headers(self, req):
        """Spec: headers MIRROR the body; the body is the source of truth.

        A gateway routes and rate-limits on Mcp-Method / Mcp-Name without
        parsing JSON — so the server MUST reject any mismatch (-32020
        HeaderMismatch), or the gateway and the server would act on
        different requests.
        """
        if self.headers.get("MCP-Protocol-Version") != PROTOCOL_VERSION:
            return (f"unsupported or missing MCP-Protocol-Version "
                    f"(supported: {PROTOCOL_VERSION})")
        if self.headers.get("Mcp-Method") != req.get("method"):
            return (f"Mcp-Method header {self.headers.get('Mcp-Method')!r} "
                    f"does not match body method {req.get('method')!r}")
        if req.get("method") == "tools/call":
            body_name = req.get("params", {}).get("name")
            if self.headers.get("Mcp-Name") != body_name:
                return (f"Mcp-Name header {self.headers.get('Mcp-Name')!r} "
                        f"does not match body name {body_name!r}")
        return None

    def do_POST(self):
        global SERVED
        SERVED += 1
        length = int(self.headers.get("Content-Length", 0))
        try:
            req = json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            return self._rpc_error(400, None, -32700, "Parse error")

        rpc_id = req.get("id")

        # NOTE what is missing here: no 'initialize' case, no session
        # lookup, no handshake ordering. The first request a client ever
        # sends can be tools/call, and any instance can answer it.
        problem = self._validate_headers(req)
        if problem:
            return self._rpc_error(400, rpc_id, -32020,
                                   f"HeaderMismatch: {problem}")

        method = req.get("method")
        params = req.get("params", {})

        if method == "tools/list":
            tools = [
                {"name": name, "description": desc, "inputSchema": schema}
                for name, (_, desc, schema) in TOOLS.items()
            ]
            # Cacheable lists: the client may reuse this catalog for ttlMs
            # without re-asking — across reconnects, because there is no
            # session for the cache to be scoped to.
            return self._reply(200, {"jsonrpc": "2.0", "id": rpc_id, "result": {
                "tools": tools,
                "_meta": {"io.modelcontextprotocol/cache":
                          {"ttlMs": 300_000, "cacheScope": "public"}},
            }})

        if method == "tools/call":
            name = params.get("name")
            if name not in TOOLS:
                return self._rpc_error(404, rpc_id, -32601,
                                       f"Unknown tool: {name}")
            fn = TOOLS[name][0]
            result = fn(params.get("arguments", {}), params)
            return self._reply(200, {"jsonrpc": "2.0", "id": rpc_id,
                                     "result": result})

        return self._rpc_error(404, rpc_id, -32601,
                               f"Method not found: {method}")


if __name__ == "__main__":
    print(f"[{INSTANCE}] stateless MCP server on :{PORT} "
          f"(protocol {PROTOCOL_VERSION})")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
