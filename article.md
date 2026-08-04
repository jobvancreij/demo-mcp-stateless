# MCP Went Stateless. So I Killed My Server Mid-Conversation to See What Happens

*Eight cold starts, seven kills, one flight booked by a process that didn't
exist when the question was asked.*

---

On July 28th, 2026, the Model Context Protocol shipped its largest revision
since launch. **MCP is now stateless.** No `initialize` handshake. No
`Mcp-Session-Id`. No standalone SSE stream held open so the server can send
requests back down it.

To find out what actually replaced all that, I built deliberately hostile
infrastructure: a little local FaaS that starts with **zero** server
instances, cold-starts a real `uvicorn` process when a request arrives, and
kills any instance that sits idle for four seconds. Then one client runs both
protocol eras against it, using nothing but the official `mcp` SDK (2.0.0),
which conveniently still speaks both.

The run below cold-started eight server processes and killed seven of them.
The old protocol died in Act 1. The new one booked a flight using a process
that did not exist when the user was asked the question.

Every `[faas]` block below is real output from that one run, trimmed for line
length and interleaved into chronological order. Blocks marked `probes.py` come
from a second script, because checking that a lie is rejected needs a client
willing to tell one. Both are in [the repo](#the-demo).

## Two kinds of "state" — only one of them died

The question I saw everywhere the change was discussed: *how can it be
stateless — how does it know the history?* "History" means two different
things here.

**Conversation history — what you and the model have said — was never MCP's
job.** The transcript lives in the client: Claude, your IDE, your agent loop.
When the model decides to call a tool, the client sends *that one call* to the
MCP server. The server never held your conversation, so going stateless
changes nothing about it.

What the old protocol did hold was **connection state**. A client had to
handshake first: send `initialize`, negotiate versions and capabilities,
receive a session ID, and present it on every later request, which therefore
had to reach the *one process* that remembered the session. And because
servers could initiate requests back at the client mid-tool-call, an SSE
stream had to stay open to that same process. Sessions and streams are exactly
the things load balancers and serverless platforms refuse to respect.

![Two sequence diagrams side by side. Left, "Before · 2025-11-25": a
client sends initialize and two tools/call requests that all must reach
one process, i1, which holds the session, an open SSE stream, negotiated
capabilities and tool state; after the platform reaps i1, the next call
hits a fresh process and comes back "Session not found". Right, "After ·
2026-07-28": three requests, each carrying its own _meta with protocol
version and capabilities, are answered by three different processes —
i2, i3 and i5 — with the fleet reaped to zero in
between.](docs/old-vs-new.png)

## Act 1: The old pattern meets a serverless platform

`Client(url, mode="legacy")` is the official SDK speaking the pre-2026
protocol byte-identically. Against my platform, the handshake triggers a cold
start, a session is minted, and a tool call works fine:

```text
[faas 22:20:40] COLD-START i1 (pid 3703786) ready in 1284ms
Created new transport with session ID: 2082d4a566e8...
  -> instance=i1 (alive 0.1s)
```

Then the client does the most natural thing in the world: nothing, for six
seconds. A serverless platform reads idleness as "scale to zero."

```text
[faas 22:20:44] REAP  i1 idle 4s -> killed (fleet now 0)
```

Our session lived in that process's memory. The next tool call cold-starts a
fresh instance, which answers honestly:

```text
[faas 22:20:47] COLD-START i2 (pid 3703992) ready in 896ms
Rejected request with unknown or expired session ID: 2082d4a566e8...
  -> MCPError: Session not found
```

That's why remote MCP servers have needed sticky load balancers and always-on
processes. Session affinity was load-bearing.

## Act 2: The new pattern on the same platform

Switch the same SDK client to `mode="2026-07-28"` and the handshake is gone.
The first packet is a real request (`tools/list`), because every request now
carries its own protocol version and capabilities in `_meta`, a metadata
object on the request body. Restated every time, remembered never.

Three concurrent calls scale the fleet out; the platform hands each to
whatever process is free:

```text
[faas] ROUTE      tools/call  whoami  -> i2
[faas] COLD-START i4 (pid 3704024) ready in 918ms
[faas] COLD-START i3 (pid 3704023) ready in 919ms
[faas] ROUTE      tools/call  whoami  -> i4
[faas] ROUTE      tools/call  whoami  -> i3
  -> instance=i2 (alive 1.3s)
  -> instance=i3 (alive 1.3s)
  -> instance=i4 (alive 1.2s)
```

One warm process took the first call; the other two arrived while it was busy,
so the platform built two more to meet them. Then the fleet idles back to
**zero**, and the *same client object* keeps working. The next request just
pays a sub-second cold start. There was no session to lose:

```text
[faas] REAP  i2 idle 4s -> killed (fleet now 2)
[faas] REAP  i4 idle 4s -> killed (fleet now 1)
[faas] REAP  i3 idle 4s -> killed (fleet now 0)
[faas] COLD-START i5 (pid 3704276) ready in 875ms
  -> instance=i5 (alive 0.0s)
```

### Your gateway can route MCP without parsing JSON

Notice what my platform logged above. It never reads a request body. The
method and tool name in every `ROUTE` line come from the new `Mcp-Method` and
`Mcp-Name` HTTP headers, which the transport mirrors out of the body
precisely so that gateways, WAFs and rate limiters can apply per-tool policy
as plain HTTP metadata. (Mine picks the first free process rather than routing
*on* those values — it only logs them. A real gateway applying per-tool policy
reads the same headers and likewise never opens the body.)

The mirror is enforced in both directions. Send `Mcp-Name: whoami` over a body
that calls `book_flight` and the server refuses to let you lie to the gateway
(`probes.py`):

```text
HTTP 400  -32020
mcp-name header does not match the request body's 'name' parameter
```

Three headers are mirrored on every request — `MCP-Protocol-Version`,
`Mcp-Method`, `Mcp-Name` — and a server can opt individual tool *parameters*
in as well: annotate one with `x-mcp-header` in the tool's `inputSchema` and
conforming clients must send its value as `Mcp-Param-{Name}`, under the same
must-match-the-body rule. So a gateway can rate-limit `execute_sql` per
`Mcp-Param-Region` without ever opening the JSON. Client capabilities are the
thing that stays in the body.

## Act 3: A mid-call question that outlives the instance asking it

Some tools must pause mid-call: "window or aisle?", "approve this transfer?"
The old spec did that with a server-initiated request pushed down the open SSE
stream — the exact feature that pinned MCP to stateful deployments.

The replacement is **Multi Round-Trip Requests**. In the SDK, the server code
barely acknowledges it exists. The seat question is a *dependency* of the tool:

```python
class SeatChoice(BaseModel):
    seat: Literal["window", "aisle"]

def choose_seat(origin: str, destination: str) -> Elicit[SeatChoice]:
    return Elicit(
        f"Booking {origin}->{destination}: window or aisle?", SeatChoice)

@server.tool()
def book_flight(
    origin: str,
    destination: str,
    seat: Annotated[SeatChoice, Resolve(choose_seat)],
) -> str:
    return f"Booked {origin}->{destination}, {seat.seat} seat, ..."
```

On the wire, round 1 returns `resultType: "input_required"` carrying two
things: the question itself, in a plaintext `inputRequests` map the client must
answer, and a `requestState` — the server's resume context sealed into an
opaque AES-GCM blob that the **client** carries back untouched. Then the HTTP
request *ends*. No stream. No waiting process.

Decrypted with the server's key (`probes.py`), the blob is boring:

```json
{"v": 1,
 "iat": 1785874822.47, "exp": 1785875422.47,
 "m": "tools/call", "t": "book_flight",
 "a": "wWcUkXf-SFL6YKvWma4oUQ",
 "s": "{\"v\":3,\"outcomes\":{},\"asked\":{\"__main__:choose_seat\":\"...\"}}",
 "aud": "flight-desk"}
```

An expiry, the originating method and tool, a digest of the arguments it was
minted for, which resolver is still pending, and the audience. The flight's
route and fare aren't in there at all; the client re-sends the arguments on
the retry.

So I made the user slow. The elicitation callback "thinks" for six seconds,
long past the idle TTL. The platform kills the instance that asked the
question while the question is still open:

```text
[user is asked] "Booking AMS->TYO: window or aisle?"
[faas] ROUTE  tools/call  book_flight  -> i5
[faas] REAP   i5 idle 4s -> killed (fleet now 0)
[user answers] "window"
[faas] COLD-START i6 (pid 3704487) ready in 1203ms
[faas] ROUTE  tools/call  book_flight  -> i6
  -> Booked AMS->TYO, window seat, fare 437.00 EUR.
     Finalized by instance 'i6'. Reference: FD-867F09
  (whole exchange: 7.2s, two independent HTTP requests)
```

The instance that asked is dead. A process that did not exist when the question
was asked unseals the state and completes the booking. The SDK drove the retry
automatically; the tool author wrote none of it.

![A timeline over seven seconds with three lanes: client, i5 and i6. At
t=0 the client sends tools/call book_flight to i5; i5 replies
input_required plus a sealed requestState and the HTTP request ends. i5
is reaped at t=4s while the question is still open. The user answers at
t=6s; i6 cold-starts, receives the retry carrying the same
sealed requestState, and returns the completed
booking.](docs/mrtr-across-death.png)

Because the blob round-trips through the client, the spec is strict about it.
Servers **MUST** treat it as attacker-controlled, and **MUST** integrity-protect
it whenever it influences authorization, resource access or business logic —
which is to say, whenever it is doing anything. They **SHOULD** bound replay
with a short expiry, a binding to the originating request, and a binding to the
authenticated principal. `probes.py` tests the
middle one: same blob, same answer, one argument changed from TYO to LHR.

```text
-32602  Invalid or expired requestState
```

(There's no `"p"` claim in my envelope above because this demo has no
authenticated transport. Add OAuth and the SDK binds the principal too.)

### The one-line default that quietly reinstates session affinity

Act 3 only works because every instance holds the same key:

```python
server = MCPServer(
    "flight-desk",
    request_state_security=RequestStateSecurity(keys=[SHARED_KEY], ttl=600),
)
```

Leave that argument out and the SDK does this instead:

```python
if request_state_security is None:
    security = RequestStateSecurity.ephemeral()
```

`ephemeral()` generates a key at startup and holds it only in that process. It
is correct for stdio and a single worker. It is also **what you get by doing
nothing** — and it fails Act 3 exactly. I ran two instances with per-process
keys and sent round 2 to each (`probes.py` again):

```text
[PASS] retry on ephem-c (the minting instance) succeeds
       Booked AMS->TYO, window seat ... Finalized by instance 'ephem-c'.
[PASS] retry on ephem-d (any other instance) is refused
       -32602  Invalid or expired requestState
```

Same code, same request, same answer. The only difference is which process
picked it up. This is the failure mode that passes every single-replica test
and appears the day you add a second pod, behind an error message that says
nothing about keys.

### Your tool body runs twice

`book_flight` *looks* like straight-line code that pauses. It isn't. It runs
from the top on **both** round trips, in this case in two different
processes. Mine is pure up to the `Resolve`, so re-running is free. Put a
charge, an insert, or an email before that point and it happens twice.

Any tool that elicits must be idempotent up to its first `Resolve`. Nothing in
the type signature tells you that.

## Act 4: State that genuinely must persist

Long-running jobs, carts, cursors — some state outlives any request. The spec
is blunt about the answer: *"servers that need cross-call state use explicit,
server-minted handles passed as ordinary tool arguments."* Mint a handle,
persist under it in a shared datastore, let the client carry the handle. My
demo runs the anti-pattern first, a job in a Python dict:

```text
ANTI-PATTERN: stored in the memory of instance 'i6', handle=naive_3a7aab0e
[faas] REAP  i6 idle 4s -> killed (fleet now 0)
  -> unknown handle naive_3a7aab0e — instance 'i7' has never heard of it
DONE RIGHT: started by instance 'i7', handle=job_ec59b88a
[faas] REAP  i7 idle 4s -> killed (fleet now 0)
  -> report 'statelessness' ready (started on 'i7', fetched from 'i8')
```

This is the bug class the old protocol quietly encouraged: it works in every
single-instance test and dies the day a second replica, or a reaper,
appears. If you'd rather not hand-roll it, the revision's **Tasks** extension
standardizes the same shape, with polling and mid-flight input built in.

## So: how does it know the history?

It doesn't, and it never really did. After watching seven instances die
mid-run without breaking anything:

- **Conversation history** was always the client's job. Unchanged.
- **Negotiated connection state** is restated inside every request, in `_meta`,
  instead of remembered by one process. Three fields are mirrored into headers
  so intermediaries can route without parsing bodies.
- **Mid-call interaction state** rides in a sealed `requestState` blob the
  client carries between round trips — encrypted, expiring, bound to the
  request that minted it, and readable by any instance holding the shared key.
- **Genuinely durable state** lives behind explicit handles in a shared
  datastore, like any other web service.

Every kind of memory either moved into the request or into a database. What
remains in a server process between requests is nothing. A protocol that
needs nothing between requests runs anywhere HTTP runs.

### If you maintain an MCP server, five things to check

1. **Audit for `RequestStateSecurity.ephemeral()`** — including by omission.
   Move the key to your secret store and share it across replicas.
2. **Grep your tool bodies for module-level dicts and caches.** Every one is a
   handle waiting to be minted.
3. **Make any tool that elicits idempotent up to its first `Resolve`.** It will
   run twice.
4. **Stop parsing bodies to route.** `Mcp-Method` and `Mcp-Name` arrive as
   headers, `x-mcp-header` promotes the specific arguments you need alongside
   them, and servers must reject anything that disagrees with the body.
5. **Run your tests against two replicas and a process killer.** Every failure
   in this article is invisible with one instance and deterministic with two.
   `mode="legacy"` keeps old clients working while you fix them.

It's a breaking change and the migration is real work. What you get back is
the ability to run an MCP server the way you run everything else. They're just
web services now.

---

<a id="the-demo"></a>
*The demo — one server on the official `mcp` 2.0.0 SDK, a local FaaS
under 300 lines, the narrated client, and `probes.py` (the adversarial checks: header
mismatch, blob decryption, argument tampering, and the ephemeral-key failure,
each one actually executed) — is a single folder:
[github.com/jobvancreij/demo-mcp-stateless](https://github.com/jobvancreij/demo-mcp-stateless).
Clone it and run `./run_demo.sh`, then `probes.py`. It also demos MCP Apps
(a tool bound to a `ui://` HTML card), which deserves its own post. Primary
sources: the
[2026-07-28 spec](https://modelcontextprotocol.io/specification/2026-07-28),
the [changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog),
and the [MRTR pattern](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr).*
