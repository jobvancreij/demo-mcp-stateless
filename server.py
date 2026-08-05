#!/usr/bin/env python3
"""One MCP server, built on the official Python SDK (mcp 2.0.0).

The same binary speaks BOTH protocol eras:

  - a legacy client performs the old `initialize` handshake and gets a
    session pinned to this process's memory (the SDK's handshake path);
  - a modern (2026-07-28) client sends self-contained requests that any
    instance can answer (the SDK's stateless path).

That duality is what the demo exploits: run this under a serverless
platform that kills idle instances, and the legacy flow dies with its
process while the modern flow doesn't notice.

What lives where:

  book_flight ......... MRTR via the SDK's Resolve/Elicit dependency
                        injection: the tool body reads like straight-line
                        code, but round 1 returns `input_required` +
                        sealed requestState and round 2 may run in a
                        DIFFERENT process. The shared REQUEST_STATE_KEY
                        is what lets any instance unseal any state.
  boarding_pass ....... MCP Apps: a tool bound to the `ui://` HTML card
                        below; hosts render it in an iframe.
  start/get_report .... durable state done right: handle + shared SQLite
                        (stand-in for Postgres/Redis).
  *_naive ............. the anti-pattern: state in process memory.

Run:  INSTANCE=i1 PORT=9101 .venv/bin/python server.py
"""

import contextlib
import os
import sqlite3
import time
import uuid
from typing import Annotated, Literal

import anyio
import uvicorn
from pydantic import BaseModel

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity

INSTANCE = os.environ.get("INSTANCE", "solo")
PORT = int(os.environ.get("PORT", "9101"))
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jobs.db")
STARTED_AT = time.time()

# Every instance must hold the SAME key: round 1 of an MRTR exchange is
# sealed by whichever instance answers it, and round 2 may be unsealed by
# a different instance — possibly born after the first one was killed.
#
# DO NOT COPY THIS LINE. A literal key in a file in a public repo is the
# anti-pattern this demo's own article warns about; it is written out here
# only so that a reader can decrypt the blob in probes.py and see that it is
# bookkeeping rather than a session. In production this comes from a secret
# store, and the fleet reads it at startup.
REQUEST_STATE_KEY = "0d2f9c4b1a6e8d3c5b7a9f1e0c2d4b6a8e0f2a4c6e8b0d2f4a6c8e0b2d4f6a8c"

NAIVE_JOBS: dict[str, str] = {}  # the anti-pattern: per-process memory


@contextlib.contextmanager
def db():
    """A committed, closed connection to the shared job store.

    `with sqlite3.connect(...) as conn` only commits — it does NOT close — so
    this wraps both. Any instance can open it; that is the whole point of
    Act 4.
    """
    conn = sqlite3.connect(DB_PATH, timeout=5)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS jobs (handle TEXT PRIMARY KEY,"
            " topic TEXT, created_by TEXT, ready_at REAL)"
        )
        with conn:
            yield conn
    finally:
        conn.close()


# --- MCP Apps: an HTML card the host renders in an iframe ----------------

apps = Apps()

BOARDING_PASS_HTML = """<!doctype html>
<meta charset="utf-8">
<style>
  body { margin: 0; font: 14px/1.45 system-ui, sans-serif; background: #f4f1ea; }
  .pass { max-width: 22rem; margin: 1rem auto; background: #fff; border-radius: 10px;
          overflow: hidden; box-shadow: 0 1px 8px rgb(0 0 0 / .12); }
  .head { background: #14213d; color: #fff; padding: .7rem 1rem; display: flex;
          justify-content: space-between; align-items: baseline; }
  .head small { opacity: .7; }
  .route { display: flex; justify-content: space-between; align-items: center;
           padding: 1rem; font-size: 1.7rem; font-weight: 700; letter-spacing: .04em; }
  .route span { font-size: 1rem; color: #b8860b; }
  .grid { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: .5rem;
          padding: 0 1rem 1rem; }
  .grid b { display: block; font-size: .68rem; text-transform: uppercase;
            color: #888; letter-spacing: .06em; }
  .foot { border-top: 2px dashed #ddd; padding: .6rem 1rem; font-size: .75rem; color: #777; }
</style>
<div class="pass" id="pass"></div>
<script>
  // A real MCP Apps host feeds this frame the tool result over the
  // postMessage bridge; the demo client injects the same call inline.
  function render(d) {
    document.getElementById("pass").innerHTML = `
      <div class="head"><strong>FLIGHT DESK</strong><small>boarding pass</small></div>
      <div class="route">${d.origin} <span>&#9992;</span> ${d.destination}</div>
      <div class="grid">
        <div><b>Passenger</b>${d.passenger}</div>
        <div><b>Seat</b>${d.seat}</div>
        <div><b>Gate</b>${d.gate}</div>
      </div>
      <div class="foot">issued by instance ${d.issued_by} &middot; ${d.reference}</div>`;
  }
</script>
"""

apps.add_html_resource(
    "ui://flight-desk/boarding-pass",
    BOARDING_PASS_HTML,
    name="boarding-pass",
    description="Rendered boarding pass card",
)


class BoardingPass(BaseModel):
    origin: str
    destination: str
    passenger: str
    seat: str
    gate: str
    reference: str
    issued_by: str


@apps.tool(resource_uri="ui://flight-desk/boarding-pass")
def boarding_pass(reference: str, passenger: str) -> BoardingPass:
    """Issue the boarding pass for a booking reference (renders as a card)."""
    return BoardingPass(
        origin="AMS", destination="TYO", passenger=passenger,
        seat="23A", gate="D07", reference=reference, issued_by=INSTANCE,
    )


# --- The server ----------------------------------------------------------

# Three ways to configure request-state security, so probes.py can run the
# same tool against the two that matter (`shared` and `omitted`; `ephemeral`
# is kept because it is what the SDK installs for `omitted`, and having it
# named makes that equivalence testable by hand):
#
#   shared    (default here) an explicit key every instance holds — the only
#             one of the three that survives a fleet.
#   ephemeral an explicit per-process key.
#   omitted   request_state_security= not passed AT ALL. This is the case the
#             article tells readers to audit for, so the probe has to exercise
#             the real thing rather than a stand-in: the SDK then installs
#             ephemeral() itself (mcpserver/server.py: "if request_state_security
#             is None: security = RequestStateSecurity.ephemeral()").
REQUEST_STATE_MODE = os.environ.get("REQUEST_STATE_MODE", "shared")
if REQUEST_STATE_MODE not in ("shared", "ephemeral", "omitted"):
    # Refuse rather than fall through to the shared key: a typo would
    # otherwise hand a probe that believes it is testing a FAILURE the one
    # configuration that works, and it would report PASS.
    raise SystemExit(
        f"REQUEST_STATE_MODE={REQUEST_STATE_MODE!r} is not one of "
        f"shared/ephemeral/omitted")

if REQUEST_STATE_MODE == "omitted":
    server = MCPServer("flight-desk", extensions=[apps])
else:
    server = MCPServer(
        "flight-desk",
        request_state_security=(
            RequestStateSecurity.ephemeral(ttl=600)
            if REQUEST_STATE_MODE == "ephemeral"
            else RequestStateSecurity(keys=[REQUEST_STATE_KEY], ttl=600)
        ),
        extensions=[apps],
    )


@server.tool()
async def whoami(hold_ms: int = 0) -> str:
    """Report which server instance answered; hold_ms simulates work."""
    if hold_ms:
        await anyio.sleep(hold_ms / 1000)
    return f"instance={INSTANCE} (alive {time.time() - STARTED_AT:.1f}s)"


# MRTR, the SDK way: the `seat` parameter is filled by asking the user.
# On 2026-07-28 the framework turns the Elicit into an InputRequiredResult
# with sealed requestState and finishes the tool on the retry.
# (The same tool body also serves a legacy session, but only over an SSE
# back-channel: under the `json_response=True` below, a legacy client calling
# this tool gets "no back-channel for server-initiated requests". The demo
# calls it on 2026-07-28 only; the legacy act uses `whoami`.)
class SeatChoice(BaseModel):
    seat: Literal["window", "aisle"]


def choose_seat(origin: str, destination: str) -> Elicit[SeatChoice]:
    # THE RESOLVER is what re-runs: once per round trip, here in two different
    # processes. The SDK's own words (mcpserver/resolve.py): "Resolver bodies
    # themselves may re-run on each round; a recorded answer is consulted only
    # when the body asks, never in place of running it."
    print(f"[{INSTANCE}] choose_seat resolver running", flush=True)
    return Elicit(f"Booking {origin}->{destination}: window or aisle?", SeatChoice)


@server.tool()
def book_flight(
    origin: str,
    destination: str,
    seat: Annotated[SeatChoice, Resolve(choose_seat)],
) -> str:
    """Book a flight; asks the user for a seat preference mid-call."""
    # Prints exactly ONCE per exchange, on the final round, in whichever
    # process happens to finish the job. The body is never entered while a
    # question is outstanding: the framework resolves the arguments first and
    # returns input_required instead (mcpserver/resolve.py: "the tool body is
    # not run"). It is `choose_seat` above, not this, that runs twice.
    #
    # One caveat the demo makes visible in probes.py: "once per exchange" is
    # not "once per answer". A client that replays the same sealed
    # requestState inside its TTL starts a second exchange, and this body runs
    # again — a second booking, from one answer to one question.
    print(f"[{INSTANCE}] book_flight body entered", flush=True)
    return (
        f"Booked {origin}->{destination}, {seat.seat} seat, fare 437.00 EUR. "
        f"Finalized by instance '{INSTANCE}'. Reference: FD-{uuid.uuid4().hex[:6].upper()}"
    )


@server.tool()
def start_report(topic: str) -> str:
    """Start a slow report job; returns a handle to poll with get_report."""
    handle = f"job_{uuid.uuid4().hex[:8]}"
    with db() as conn:
        conn.execute("INSERT INTO jobs VALUES (?,?,?,?)",
                     (handle, topic, INSTANCE, time.time() + 2.0))
    return f"started by instance '{INSTANCE}', handle={handle}"


@server.tool()
def get_report(handle: str) -> str:
    """Fetch a report by handle."""
    with db() as conn:
        row = conn.execute("SELECT topic, created_by, ready_at FROM jobs"
                           " WHERE handle=?", (handle,)).fetchone()
    if row is None:
        return f"unknown handle {handle}"
    topic, created_by, ready_at = row
    if time.time() < ready_at:
        return f"report '{topic}' still running"
    return (f"report '{topic}' ready (started on '{created_by}', "
            f"fetched from '{INSTANCE}')")


@server.tool()
def start_report_naive(topic: str) -> str:
    """ANTI-PATTERN: stores the job in this process's memory."""
    handle = f"naive_{uuid.uuid4().hex[:8]}"
    NAIVE_JOBS[handle] = topic
    return f"stored in the memory of instance '{INSTANCE}', handle={handle}"


@server.tool()
def get_report_naive(handle: str) -> str:
    """ANTI-PATTERN: fetches a job from this process's memory."""
    if handle not in NAIVE_JOBS:
        return (f"unknown handle {handle} — instance '{INSTANCE}' has never "
                f"heard of it (it lived in a process that no longer exists)")
    return f"report '{NAIVE_JOBS[handle]}' ready — same instance, lucky you"


# json_response=True keeps every reply a plain JSON object (no SSE), which
# is all this demo needs and keeps the FaaS proxy trivially bufferable.
app = server.streamable_http_app(json_response=True)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
