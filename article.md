# MCP Is Stateless Now — So I Ran It on a Platform That Kills Idle Servers After 4 Seconds

*Eight processes were born and seven were killed underneath a running client.
Under the old protocol it died in seven seconds. Under the new one it never
noticed — including a mid-call question answered by a process that did not
exist when the question was asked. Then I found the one-line default that
quietly puts session affinity back.*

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
It starts with **zero** instances. A request with nothing warm cold-starts a real
`uvicorn` process. Anything idle for four seconds is killed. Nothing ties a
client to a process, and the reaper keeps cashing that in. Then one client
program runs **both** protocol eras against that same platform, using nothing but
the official [`mcp` Python SDK](https://github.com/modelcontextprotocol/python-sdk)
(2.0.0), which conveniently still speaks both.

Everything below comes from
[github.com/jobvancreij/demo-mcp-stateless](https://github.com/jobvancreij/demo-mcp-stateless):
one run of the narrated walkthrough, plus one run of the adversarial checks that
need a client willing to lie. Clone it and you get the same shape — the counts
depend on timing, so a loaded laptop may cold-start one more.

![A chart of eight instance lifetimes across 36 seconds. Each of i1 through i8
is a short bar with a dashed cold-start segment at its left edge and, for seven
of them, a red X where the platform reaped it. The bars form a descending
staircase with five visible gaps where the fleet is at zero. Only in act 2 do
three bars overlap, which is the cap.](docs/fleet-lifetimes.png)

That staircase is the whole result. The five gaps are the fleet sitting at zero.
The red X's are processes being destroyed between one call and the next. Act 1
is the old protocol failing; from act 2 onward a single client object drives
everything to the right of it without ever being told which process it is
talking to. (Act 5 is a fifth act on MCP Apps that this article leaves alone.)

## Why this used to be impossible

The old protocol made a client handshake first: send `initialize`, negotiate
versions and capabilities, receive a session ID, and present it on every later
request — which therefore had to reach the *one process* that remembered the
session. And because servers could initiate requests back at the client
mid-tool-call, an SSE stream had to stay open to that same process.

A session pinned to one process, and a stream held open to it. Both are things a
scale-to-zero platform will destroy on purpose.

This one is a schematic of the two protocol shapes, not a transcript — the
session ID in it is real, the SSE row is what the old spec requires and is
marked as such:

![Two stacked sequence diagrams. Top, "Before, 2025-11-25": a client sends
initialize and two tools/call requests that all must reach one process, i1,
which holds the session, an SSE stream marked "(spec)" because the demo never
opens one, negotiated capabilities
and tool state; after the platform reaps i1, the next call hits a fresh process
and comes back "Session not found". Bottom, "After, 2026-07-28": three requests,
each carrying its own _meta with protocol version and capabilities, are answered
by three different processes, with the fleet reaped to zero in
between.](docs/old-vs-new.png)

Worth clearing up, because it is the first thing people ask: your *conversation*
with the model was never in there. The transcript lives in the client — Claude,
your IDE, your agent loop. When the model calls a tool, the client sends that one
call. The server never held the conversation, so none of this is about it.

## Act 1: the old protocol lasts seven seconds

`Client(url, mode="legacy")` is the official SDK speaking the pre-2026 protocol
byte-identically. The handshake triggers a cold start, a session is minted, and a
tool call works fine:

```text
  handshake done, negotiated protocol 2025-11-25,
  session established. Tool calls work:
    -> instance=i1 (alive 0.1s)
```

Then the client does the most natural thing in the world: nothing, for six
seconds. A serverless platform reads idleness as "scale to zero", and our session
lived in that process's memory. The next tool call cold-starts a fresh instance,
which says so in its own voice:

```text
[faas 23:23:51] COLD-START i1 (pid 3814734) ready in 731ms
Created new transport with session ID: d1e44baa5e5d45938c58c65e855bdc5d
[faas 23:23:55] REAP       i1 idle 4s -> killed (fleet now 0)
[faas 23:23:58] COLD-START i2 (pid 3814978) ready in 834ms
Rejected request with unknown or expired session ID: d1e44baa5e5d45938c58c65e855bdc5d

    -> MCPError: Session not found
```

Same session ID, minted by one process and presented to another that has never
heard of it.

Seven seconds, on an idle client. That is why remote MCP servers have needed
sticky load balancers and always-on processes. Session affinity was load-bearing.

## Act 2: the new protocol, same platform

Switch the same SDK client to `mode="2026-07-28"` and the handshake is gone. The
first packet is a real request (`tools/list`), because every request now carries
its own protocol version and capabilities in `_meta`, a metadata object on the
request body. The server reads it, answers, and forgets it.

Then three concurrent calls, each asking the tool to hold for 1.2 seconds so that
they genuinely overlap. The platform scales out to its cap of three and hands
each call to whatever process is free:

```text
[faas 23:23:58] ROUTE      tools/list     -                    -> i2
[faas 23:23:58] ROUTE      tools/call     whoami               -> i2
[faas 23:23:59] COLD-START i3 (pid 3814986) ready in 1306ms
[faas 23:23:59] ROUTE      tools/call     whoami               -> i3
[faas 23:23:59] COLD-START i4 (pid 3814987) ready in 1366ms
[faas 23:23:59] ROUTE      tools/call     whoami               -> i4
```

One warm process took the first call; the other two arrived while it was busy, so
the platform built two more to meet them. Then the fleet idles back to **zero**,
and the *same client object* keeps working. The next request just pays a
sub-second cold start. There was no session to lose:

```text
[faas 23:24:03] REAP       i2 idle 4s -> killed (fleet now 2)
[faas 23:24:05] REAP       i3 idle 4s -> killed (fleet now 1)
[faas 23:24:05] REAP       i4 idle 4s -> killed (fleet now 0)
[faas 23:24:07] COLD-START i5 (pid 3815239) ready in 568ms

    -> instance=i5 (alive 0.0s)
```

That is the easy half. A request that carries everything it needs survives a
scale-to-zero platform trivially: there is nothing on the server for the platform
to destroy. The real test is a request that *cannot* finish in one round trip.

## Act 3: a mid-call question that outlives the instance asking it

Some tools must pause mid-call: "window or aisle?", "approve this transfer?" The
old spec did that with a server-initiated request pushed down the open SSE
stream — the exact feature that pinned MCP to always-on deployments. If anything
was going to break on serverless, this was it.

The replacement is
[Multi Round-Trip Requests](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr).
In the SDK, the server code barely acknowledges it exists. The seat question is a
*dependency* of the tool:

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

On the wire, round 1 answers with `resultType: "input_required"`: the question in
a plaintext `inputRequests` map, plus a `requestState` blob the client is required
to carry back untouched. Then the HTTP request *ends*. No stream. No waiting
process.

So I made the user slow. The elicitation callback "thinks" for six seconds, long
past the idle TTL. The platform kills the instance that asked the question while
the question is still open:

```text
[faas 23:24:07] ROUTE      tools/call     book_flight          -> i5
[i5] choose_seat resolver running
[faas 23:24:11] REAP       i5 idle 4s -> killed (fleet now 0)
[faas 23:24:13] COLD-START i6 (pid 3815408) ready in 487ms
[faas 23:24:13] ROUTE      tools/call     book_flight          -> i6
[i6] choose_seat resolver running
[i6] book_flight body entered

    -> Booked AMS->TYO, window seat, fare 437.00 EUR.
       Finalized by instance 'i6'. Reference: FD-B09B9E
    (whole exchange: 6.5s, two independent HTTP requests)
```

The instance that asked is dead. A process that did not exist when the question
was asked unsealed the state and completed the booking. The SDK drove the retry
automatically; the tool author wrote none of it.

![A timeline over seven seconds with three lanes: client, i5 and i6. At t=0 the
client sends tools/call book_flight to i5; i5 replies input_required plus a
sealed requestState and the HTTP request ends. i5 is reaped at t=4 while the
question is still open. At t=6 the user answers and the retry arrow reaches
across to where i6 does not yet exist, cold-starting it in 487ms; i6 returns the
completed booking at 6.5s. A panel underneath shows the three lines the run
printed: the resolver running on i5, the resolver running again on i6, and the
tool body entered once.](docs/mrtr-across-death.png)

### What actually re-runs

`book_flight` *looks* like straight-line code that pauses. It isn't — but it also
is not what I first assumed. Watch which lines printed twice above:

```text
[i5] choose_seat resolver running     <- round 1, on the instance that died
[i6] choose_seat resolver running     <- round 2, a process born 6s later
[i6] book_flight body entered         <- exactly once
```

The **resolver** runs on every round trip. The **tool body** runs once, on the
final round. The SDK is explicit about it: *"Resolver bodies themselves may re-run
on each round; a recorded answer is consulted only when the body asks, never in
place of running it"* — and, of round 1, *"the tool body is not run."*

So the first rule to take away is narrower and easier to act on than "make your
tool idempotent": **anything you do inside a resolver happens once per round
trip, in a different process each time.** Put a charge, an insert, or an email in
a resolver and it fires again every time the user answers a question. Nothing in
the type signature distinguishes a resolver from the body it feeds.

The body is safe from *that* — it runs once per exchange. It is not safe from
being asked to do the exchange twice, which is the next section.

### What the client carries between rounds

The rest of this section, and the one after it, come from a second program in
the same repo: `probes.py`. It starts its own four servers — `shared-a` and
`shared-b` holding one key between them, `default-c` and `default-d` built with
no key configuration at all — and talks to them directly, with no gateway in the
way, because checking that a lie gets rejected needs a client willing to tell
one. Anywhere you see a line beginning `[PASS]`, that is where it came from; the
walkthrough resumes at Act 4.

Decrypted with the server's key, the blob is boring bookkeeping:

```text
    m     tools/call
    t     book_flight
    a     wWcUkXf-SFL6YKvWma4oUQ
    s     {"v":3,"outcomes":{},"asked":{"__main__:choose_seat":"..."}}
    aud   flight-desk

  ttl: exp - iat = 600.0s
```

The method and tool it came from. A digest of the arguments it was minted for.
Which questions have already been asked. An audience, so a blob from one server
cannot be redeemed at another. The flight's route and fare are not in there at
all; the client re-sends the arguments on the retry.

It is bookkeeping, not a session — and because it round-trips through the client,
[the spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr)
treats it as hostile: servers have to assume it is attacker-controlled, protect
its integrity wherever it touches authorization or business logic, and bound
replay with a short expiry, a binding to the originating request, and a binding
to the authenticated principal.

I tested the request binding: same blob, same answer, one argument changed from
TYO to LHR.

```text
  [PASS] refused when the destination is the only thing changed
         -32602  Invalid or expired requestState   (data: {'reason': 'invalid_request_state'})
```

That error is deliberately uninformative: the SDK returns one frozen code and
message for *every* rejection reason and logs the real one server-side, so a
client learns nothing by probing.

The binding holds. What the binding does *not* do is stop the same honest answer
being replayed, and this one is worth sitting with. I sent the identical retry
twice — once to the instance that never saw the question, once back to the one
that asked it — and it booked twice:

```text
  [PASS] shared-b completed a booking shared-a started
         Booked AMS->TYO, window seat, fare 437.00 EUR. Finalized by instance 'shared-b'. Reference: FD-9EDEA4
  [PASS] replayable inside the TTL — a second booking, same answer
         Booked AMS->TYO, window seat, fare 437.00 EUR. Finalized by instance 'shared-a'. Reference: FD-F066CB
```

Two flights, two references, one answer to one question. Nothing in the envelope
marks it as spent, so within those 600 seconds the expiry is the only replay
bound you get for free. If your tool does something you would hate to do twice,
the idempotency key has to come from you.

## The one-line default that puts session affinity back

This is the part I would tell you first if we were talking.

Act 3 works only because every instance can unseal what any other instance
sealed, and that is true only because they all hold the same key:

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

`ephemeral()` generates a key at startup and holds it only in that process. It is
correct for stdio and a single worker. It is also **what you get by writing
nothing at all.**

So `probes.py` builds two more servers with the argument genuinely omitted,
seals a `requestState` on one, and sends the answer to each in turn:

```text
  [PASS] retry on default-c (the minting instance) succeeds
         Booked AMS->TYO, window seat, fare 437.00 EUR. Finalized by instance 'default-c'. Reference: FD-6757CA
  [PASS] retry on default-d (any other instance) is refused
         -32602  Invalid or expired requestState
```

![Two stacked panels. The top panel, "what you have to write", shows
RequestStateSecurity(keys=[SECRET]) above two instances, shared-a and shared-b,
each holding an identical gold key, with a sealed requestState passing from one
to the other and a check mark: shared-b finishes the booking shared-a started.
The bottom panel, "what you get by writing nothing", shows MCPServer with no
request_state_security argument above default-c and default-d holding two
differently coloured keys; a red arrow carries the same sealed state to
default-d and it is refused with -32602.](docs/ephemeral-trap.png)

Same code, same request, same answer. The only difference is which process picked
it up — which is to say, session affinity, reintroduced by a line nobody wrote,
in a revision that just spent its whole budget abolishing it.

This is the failure mode that passes every single-replica test and appears the day
you scale past one instance, behind an error message that says nothing about keys.

Flip it around and you get the cleanest evidence in the whole project, which you
have already seen: `shared-b` finished a booking `shared-a` started. Two
processes that never spoke to each other, no gateway between them, nothing
crossing but the blob the client carried and one key both were handed at
startup. That is the property that makes an MCP server a fungible web service,
and it is one constructor argument away from not being true.

## Act 4: state that has to outlive the request anyway

Long-running jobs, carts, cursors. Here the spec just points at what good HTTP
services have always done: servers that need cross-call state use explicit,
server-minted handles passed as ordinary tool arguments. Mint a handle, persist
under it in a shared store, let the client carry it.

Back on the walkthrough and its gateway, then: a job in a Python dict does not
survive this platform. The same job behind a handle does:

```text
  ANTI-PATTERN: stored in the memory of instance 'i6', handle=naive_9ad77e1c
    -> unknown handle naive_9ad77e1c — instance 'i7' has never heard of it
       (it lived in a process that no longer exists)

  DONE RIGHT: started by instance 'i7', handle=job_b0bafb85
    -> report 'statelessness' ready (started on 'i7', fetched from 'i8')
```

Nobody needs convincing that a dict is not a database. What is worth noticing is
that the old protocol quietly made the dict *work* — in every single-instance
test — right up until the platform scaled.

One honest caveat, because it is the seam where my toy platform stops resembling
Lambda: the shared store here is a SQLite file, and it works across instances
only because every "instance" is a process on one machine sharing one filesystem.
On real Lambda or Workers that same line fails exactly the way the dict just did.
Swap in Postgres, Redis, DynamoDB — the *pattern* is what transfers, not the file.

## The verdict

MCP runs on serverless now. Not "in principle": eight processes were born and
seven were killed during that run, and from act 2 onward the client driving them
never once had to care — including across a mid-call question whose asking
process was dead before the answer arrived. The
protocol machinery — request framing, elicitation, the sealed state that crosses
instances — needs nothing from your deployment that Lambda, Cloud Run or Workers
will not give it. Your *storage* still needs to be real, as it always did.

Three things I would tell anyone about to try it:

1. **Audit for `RequestStateSecurity.ephemeral()` — including by omission.** Move
   the key to your secret store and share it across the fleet. This is the one
   that will bite you, and it will bite you in production rather than in test.
2. **Treat resolver bodies as re-entrant.** They run once per round trip, in a
   different process each time. While you are in there, grep your tools for
   module-level dicts and caches: every one is a handle waiting to be minted.
3. **Test against two replicas and a process killer.** With one always-on
   instance every failure in this article is invisible: the key trap needs a
   second replica, and the session and dict failures need something willing to
   kill a process between one call and the next. That is the whole reason I
   built the mean version.

It is a breaking change and the migration is real work. What you get back is the
ability to run an MCP server the way you run everything else. They are just web
services now.

---

*The platform, the server and the narrated client are a single folder:
[github.com/jobvancreij/demo-mcp-stateless](https://github.com/jobvancreij/demo-mcp-stateless).*

*On the evidence, precisely. Two programs produced everything quoted above, each
run once. `./run_demo.sh` produced the `[faas]` gateway lines, the `[i5]`/`[i6]`
lines the servers printed, the two `…session ID:…` lines the SDK's transport
logged inside those servers, and the indented client narration — `-> instance=…`,
`-> MCPError: Session not found`, `-> Booked …`, the handle blocks. `probes.py`
produced the lines beginning `[PASS]`, the results indented beneath them, and the
decrypted envelope dump.*

*Every quoted line is character-for-character from those runs, with three
exceptions, all mine: two long result lines are re-wrapped to fit this column,
the `<- round 1` notes beside the resolver output are annotations, and one
22-character digest is replaced by `...`.*

*The blocks are excerpts, and lines not under discussion are dropped — sometimes
from the middle, as in the envelope dump, which keeps five of its eight fields.
The `[faas]` lines run in the order the gateway logged them, which is true
chronological order because it timestamps and flushes each event as it happens.
The client's narration is placed beside the platform events it describes rather
than where Python's stdout buffering flushed it, and the probe results are
ordered to follow the argument rather than the run.*

*Three things this article does not cover. The old protocol's SSE back-channel is
described here but never exercised — the servers run with `json_response=True`, so
what Act 1 demonstrates is the session half of the pinning problem, not the stream
half. The repo has a fifth act on MCP Apps, where a tool result is rendered as an
HTML card, which this article leaves alone entirely. And "no standalone SSE
stream" is not the same as "no long-lived connections ever": `subscriptions/listen`
survives this revision, so server-to-client notifications were reshaped rather
than deleted. What MRTR replaced is the tool-scoped server-initiated request —
the thing that used to pin a tool call to one process. If your server pushes
notifications, price that stream into your deployment before you assume the
whole surface is request/response.*

*Primary sources: the
[2026-07-28 spec](https://modelcontextprotocol.io/specification/2026-07-28) and its
[changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog).*
