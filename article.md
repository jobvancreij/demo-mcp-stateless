# I Tested MCP on a Serverless Architecture

*Zero warm instances, four-second idle kills, no session affinity. The old
protocol lasted forty seconds. The new one booked a flight using a process that
didn't exist when the question was asked.*

---

Remote MCP servers have always been slightly awkward infrastructure. Not hard to
write — awkward to *run*. They wanted a sticky load balancer and a process that
stayed alive, which is exactly what serverless platforms refuse to give you. So
MCP servers ended up on always-on boxes while everything else in the stack moved
to Lambda, Cloud Run and Workers.

On July 28th, 2026, the protocol shipped its largest revision since launch, and
the headline is that this constraint is gone: **MCP is now stateless.** No
`initialize` handshake, no `Mcp-Session-Id`, no standalone SSE stream.

I wanted to know whether that claim survives contact with a real serverless
execution model, so I built the least forgiving host I could and ran MCP on it.
It starts with **zero** instances. A request with nothing warm cold-starts a
real `uvicorn` process. Anything idle for four seconds is killed. Requests go to
whatever process is free, with no affinity whatsoever. Then one client runs
**both** protocol eras against that same platform, using nothing but the
official `mcp` SDK (2.0.0), which conveniently still speaks both.

The run cold-started eight server processes and killed seven of them. The old
protocol died in the first forty seconds. The new one didn't notice.

## Why this used to be impossible

The old protocol made a client handshake first: send `initialize`, negotiate
versions and capabilities, receive a session ID, and present it on every later
request — which therefore had to reach the *one process* that remembered the
session. And because servers could initiate requests back at the client
mid-tool-call, an SSE stream had to stay open to that same process.

A session pinned to one process, and a stream held open to it. Both are things a
scale-to-zero platform will destroy on purpose.

(Worth clearing up, because it's the first thing people ask: your *conversation*
with the model was never in there. The transcript lives in the client — Claude,
your IDE, your agent loop. When the model calls a tool, the client sends that one
call. The server never held the conversation, so none of this is about it.)

![Two stacked sequence diagrams. Top, "Before · 2025-11-25": a client sends
initialize and two tools/call requests that all must reach one process, i1,
which holds the session, an open SSE stream, negotiated capabilities and tool
state; after the platform reaps i1, the next call hits a fresh process and
comes back "Session not found". Bottom, "After · 2026-07-28": three requests,
each carrying its own _meta with protocol version and capabilities, are
answered by three different processes — i2, i3 and i5 — with the fleet reaped
to zero in between.](docs/old-vs-new.png)

## Act 1: The old protocol, on serverless

`Client(url, mode="legacy")` is the official SDK speaking the pre-2026 protocol
byte-identically. The handshake triggers a cold start, a session is minted, and
a tool call works fine:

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

Forty seconds in, on an idle client. That's why remote MCP servers have needed
sticky load balancers and always-on processes. Session affinity was
load-bearing.

## Act 2: The new protocol, same platform

Switch the same SDK client to `mode="2026-07-28"` and the handshake is gone. The
first packet is a real request (`tools/list`), because every request now carries
its own protocol version and capabilities in `_meta`, a metadata object on the
request body. The server reads it, answers, and forgets it.

Three concurrent calls scale the fleet out; the platform hands each to whatever
process is free:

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
**zero**, and the *same client object* keeps working. The next request just pays
a sub-second cold start. There was no session to lose:

```text
[faas] REAP  i2 idle 4s -> killed (fleet now 2)
[faas] REAP  i4 idle 4s -> killed (fleet now 1)
[faas] REAP  i3 idle 4s -> killed (fleet now 0)
[faas] COLD-START i5 (pid 3704276) ready in 875ms
  -> instance=i5 (alive 0.0s)
```

That's the easy half. Self-contained requests survive a scale-to-zero platform
trivially — they'd survive on a CDN. The real test is a request that *cannot*
finish in one round trip.

## Act 3: A mid-call question that outlives the instance asking it

Some tools must pause mid-call: "window or aisle?", "approve this transfer?" The
old spec did that with a server-initiated request pushed down the open SSE
stream — the exact feature that pinned MCP to always-on deployments. If anything
was going to break on serverless, this was it.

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

On the wire, round 1 answers with `resultType: "input_required"`: the question
in a plaintext `inputRequests` map, plus a `requestState` blob the client is
required to carry back untouched. Then the HTTP request *ends*. No stream. No
waiting process.

So I made the user slow. The elicitation callback "thinks" for six seconds, long
past the idle TTL. The platform kills the instance that asked the question while
the question is still open:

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
was asked unsealed the state and completed the booking. The SDK drove the retry
automatically; the tool author wrote none of it.

![A timeline over seven seconds with three lanes: client, i5 and i6. At
t=0 the client sends tools/call book_flight to i5; i5 replies
input_required plus a sealed requestState and the HTTP request ends. i5
is reaped at t=4s while the question is still open. The user answers at
t=6s; i6 cold-starts, receives the retry carrying the same
sealed requestState, and returns the completed
booking.](docs/mrtr-across-death.png)

That worked because of what the client was carrying. Decrypted with the server's
key, the blob is boring:

```json
{"v": 1,
 "iat": 1785874822.47, "exp": 1785875422.47,
 "m": "tools/call", "t": "book_flight",
 "a": "wWcUkXf-SFL6YKvWma4oUQ",
 "s": "{\"v\":3,\"outcomes\":{},\"asked\":{\"__main__:choose_seat\":\"...\"}}",
 "aud": "flight-desk"}
```

An expiry. The method and tool it came from. A digest of the arguments it was
minted for. Which resolver is still pending. And an audience, so a blob from one
server can't be redeemed at another. The flight's route and fare aren't in there
at all; the client re-sends the arguments on the retry.

It's bookkeeping, not a session — and because it round-trips through the client,
the spec treats it as hostile. Servers **MUST** treat it as attacker-controlled
and **MUST** integrity-protect it wherever it influences authorization, resource
access or business logic. They **SHOULD** bound replay with a short expiry, a
binding to the originating request, and a binding to the authenticated
principal. I tested the middle one — same blob, same answer, one argument
changed from TYO to LHR:

```text
-32602  Invalid or expired requestState
```

### Your tool body runs twice

`book_flight` *looks* like straight-line code that pauses. It isn't. It runs
from the top on **both** round trips, in this case in two different processes.
Mine is pure up to the `Resolve`, so re-running is free. Put a charge, an
insert, or an email before that point and it happens twice.

Any tool that elicits must be idempotent up to its first `Resolve`. Nothing in
the type signature tells you that.

## Act 4: The one-line default that puts session affinity back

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

`ephemeral()` generates a key at startup and holds it only in that process. It's
correct for stdio and a single worker. It is also **what you get by writing
nothing at all** — and it fails Act 3 exactly. I ran two instances with
per-process keys and sent round 2 to each:

```text
retry on ephem-c (the minting instance) succeeds
    Booked AMS->TYO, window seat ... Finalized by instance 'ephem-c'.
retry on ephem-d (any other instance) is refused
    -32602  Invalid or expired requestState
```

Same code, same request, same answer. The only difference is which process
picked it up — which is to say, session affinity, reintroduced by a default, in
a protocol that just spent a whole revision abolishing it.

This is the failure mode that passes every single-replica test and appears the
day you scale past one instance, behind an error message that says nothing about
keys.

## Act 5: State that has to outlive the request anyway

Long-running jobs, carts, cursors. Here the spec just points at what good HTTP
services have always done: *"servers that need cross-call state use explicit,
server-minted handles passed as ordinary tool arguments."* Mint a handle,
persist under it in a shared store, let the client carry it. On this platform a
job in a Python dict does not survive; the same job behind a handle does:

```text
ANTI-PATTERN: stored in the memory of instance 'i6', handle=naive_3a7aab0e
[faas] REAP  i6 idle 4s -> killed (fleet now 0)
  -> unknown handle naive_3a7aab0e — instance 'i7' has never heard of it
DONE RIGHT: started by instance 'i7', handle=job_ec59b88a
[faas] REAP  i7 idle 4s -> killed (fleet now 0)
  -> report 'statelessness' ready (started on 'i7', fetched from 'i8')
```

Nobody needs convincing that a dict isn't a database. What's worth noticing is
that the old protocol quietly made the dict *work* — in every single-instance
test — right up until the platform scaled.

## The verdict

MCP runs on serverless now. Not "in principle": eight processes were born and
seven were killed underneath a client that kept working, including across a
mid-call question whose asking process was dead before the answer arrived.
Nothing in the server code would change on Lambda, Cloud Run or Workers — my toy
platform is doing the same three things they do, just faster and meaner.

Three things I'd tell anyone about to try it:

1. **Audit for `RequestStateSecurity.ephemeral()`** — including by omission.
   Move the key to your secret store and share it across instances. This is the
   one that will bite you, and it will bite you in production rather than in
   test.
2. **Make any tool that elicits idempotent up to its first `Resolve`,** and
   grep your tool bodies for module-level dicts and caches while you're in
   there. Every one is a handle waiting to be minted.
3. **Run your tests against two replicas and a process killer.** Every failure
   in this article is invisible with one instance and deterministic with two.
   That's the whole reason I built the mean version.

It's a breaking change and the migration is real work. What you get back is the
ability to run an MCP server the way you run everything else. They're just web
services now.

---

<a id="the-demo"></a>
*The platform, the server and the narrated client are a single folder:
[github.com/jobvancreij/demo-mcp-stateless](https://github.com/jobvancreij/demo-mcp-stateless).
Every `[faas]` block above is real output from one `./run_demo.sh`, trimmed for
line length and interleaved into chronological order. The decrypted envelope,
the tampered replay and the ephemeral-key failure come from `probes.py` in the
same repo, because checking that a lie gets rejected needs a client willing to
tell one. Primary sources: the
[2026-07-28 spec](https://modelcontextprotocol.io/specification/2026-07-28),
its [changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog),
and the [MRTR pattern](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr).*
