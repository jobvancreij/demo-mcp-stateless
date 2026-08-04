# MCP Went Stateless. So I Killed My Server Mid-Conversation to See What Happens

*The 2026-07-28 revision of the Model Context Protocol deleted sessions,
the handshake, and server-initiated requests. To find out what actually
replaced them, I built a tiny serverless platform on my laptop, ran the
old protocol and the new protocol against it with the official Python
SDK — and made a point of killing server instances at the worst possible
moments.*

---

On July 28th, 2026, the Model Context Protocol shipped its largest
revision since launch. The headline: **MCP is now stateless.** No more
`initialize` handshake. No more `Mcp-Session-Id`. No more standalone SSE
stream held open for the server to send requests down.

When I first read that, one question jumped out — the same one I've seen
everywhere the change is discussed:

> *"How can it be stateless? How does it know the history?"*

The answer turns out to be the key to the whole redesign, and it's best
seen by breaking things. So my demo is deliberately hostile
infrastructure: a little local FaaS that starts with **zero** server
instances, cold-starts a real `uvicorn` process when a request arrives,
and kills any instance that sits idle for four seconds. Then one narrated
client runs both protocol eras against it, using nothing but the official
`mcp` SDK (2.0.0) — which conveniently still speaks both.

Everything below is real output from one run, trimmed only for line
length. The run cold-started eight instances and killed seven of them.

## Two kinds of "state" — only one of them died

First, the question above. "History" means two different things here.

**Conversation history — what you and the model have said — was never
MCP's job.** The transcript lives in the client: Claude, your IDE, your
agent loop. When the model decides to call a tool, the client sends *that
one call* to the MCP server. The server never held your conversation, so
going stateless changes nothing about it.

What the old protocol *did* hold was **connection state**. A client had
to handshake first: send `initialize`, negotiate versions and
capabilities, receive a session ID, and present it on every later
request — which therefore had to reach the *one process* that remembered
the session. And because servers could initiate requests back at the
client mid-tool-call, an SSE stream had to stay open to that same
process. Sessions and streams are exactly the things load balancers and
serverless platforms refuse to respect.

![Two sequence diagrams side by side. Left, "Before · 2025-11-25": a
client sends initialize and two tools/call requests that all must reach
one process, i1, which holds the session, an open SSE stream, negotiated
capabilities and tool state; after the platform reaps i1, the next call
hits a fresh process and comes back "Session not found". Right, "After ·
2026-07-28": three requests, each carrying its own _meta with protocol
version and capabilities, are answered by three different processes —
i2, i7 and i9 — with the fleet reaped to zero in
between.](docs/old-vs-new.png)

## Act 1: The old pattern meets a serverless platform

The SDK's `Client(url, mode="legacy")` speaks the pre-2026 protocol
byte-identically. Against my platform, the handshake triggers a cold
start, a session is minted, and a tool call works fine:

```text
[faas 19:50:00] COLD-START i1 (pid 1836655) ready in 916ms
Created new transport with session ID: 6c577906d7f2...
  -> instance=i1 (alive 0.1s)
```

Then the client does the most natural thing in the world: nothing, for
six seconds. A serverless platform reads idleness as "scale to zero."

```text
[faas 19:50:05] REAP  i1 idle 4s -> killed (fleet now 0)
```

Our session lived in that process's memory. The next tool call
cold-starts a fresh instance, which answers honestly:

```text
  -> MCPError: Session not found
```

That error is not a contrived failure — it is precisely why remote MCP
servers have needed sticky load balancers and always-on processes until
now. Session affinity was load-bearing.

## Act 2: The new pattern on the same platform

Switch the same SDK client to `mode="2026-07-28"` and the handshake is
simply gone. The first packet is a real request (`tools/list`), because
every request now carries its own protocol version and client
capabilities in `_meta` (and, by convention, client identity) — restated
every time, remembered never. Three
concurrent calls scale the fleet out; the platform routes each to
whatever process is free:

```text
[faas] ROUTE      tools/call  whoami  -> i2
[faas] COLD-START i4 (pid 2231055) ready in 508ms
[faas] ROUTE      tools/call  whoami  -> i4
[faas] COLD-START i3 (pid 2231054) ready in 528ms
[faas] ROUTE      tools/call  whoami  -> i3
  -> instance=i2 (alive 1.2s)
  -> instance=i3 (alive 1.2s)
  -> instance=i4 (alive 1.2s)
```

One warm process took the first call; the other two arrived while it was
busy, so the platform built two more processes to meet them.

Then the fleet idles back to **zero**, and the *same client object*
keeps working — the next request just pays a sub-second cold start. There
was no session to lose:

```text
[faas] REAP  i2 idle 4s -> killed (fleet now 2)
[faas] REAP  i4 idle 4s -> killed (fleet now 1)
[faas] REAP  i3 idle 4s -> killed (fleet now 0)
[faas] COLD-START i5 (pid 2231204) ready in 487ms
  -> instance=i5 (alive 0.0s)
```

Worth noticing: my platform routes and logs every request by reading the
new `Mcp-Method` / `Mcp-Name` HTTP headers only — it never parses a JSON
body. The spec mirrors those fields out of the body exactly so that
gateways, WAFs, and rate limiters can apply per-tool policy as plain HTTP
metadata, and requires servers to reject header/body mismatches so nobody
can lie to the gateway. Send `Mcp-Name: whoami` over a body that calls
`book_flight` and the SDK's server answers:

```text
-32020  mcp-name header does not match the request body's 'name' parameter
```

## Act 3: A mid-call question that outlives the instance asking it

Here's the mechanism that impressed me most. Some tools genuinely must
pause mid-call — "window or aisle?", "approve this transfer?". The old
spec did this with a server-initiated request pushed down that open SSE
stream: the exact feature that pinned MCP to stateful deployments.

The replacement is **Multi Round-Trip Requests (MRTR)**. In the official
SDK, the server code barely acknowledges it exists. The seat question is
a *dependency* of the tool:

```python
class SeatChoice(BaseModel):
    seat: Literal["window", "aisle"]

def choose_seat(origin: str, destination: str) -> Elicit[SeatChoice]:
    return Elicit(f"Booking {origin}->{destination}: window or aisle?", SeatChoice)

@server.tool()
def book_flight(
    origin: str,
    destination: str,
    seat: Annotated[SeatChoice, Resolve(choose_seat)],
) -> str:
    return f"Booked {origin}->{destination}, {seat.seat} seat, ..."
```

The tool body reads like straight-line code. But on the wire, round 1
returns `resultType: "input_required"` carrying two things: the question
itself, in a plaintext `inputRequests` map the client must answer, and a
`requestState` — the server's resume context sealed into an opaque
AES-GCM blob that the **client** carries back untouched. Then the HTTP
request *ends*. No stream. No waiting process.

Decrypted with the server's key, that blob is unglamorous, and that is
the point — it is bookkeeping, not a session:

```json
{"v":1,"iat":1785353875.10,"exp":1785354475.10,
 "m":"tools/call","t":"book_flight","a":"wWcUkXf-SFL6YKvWma4oUQ",
 "s":"{\"v\":3,\"outcomes\":{},\"asked\":{\"__main__:choose_seat\":\"o2yHdzsUjxRe8EAnQF4CWQ\"}}",
 "aud":"flight-desk"}
```

An expiry, the originating method and tool, a digest of the arguments it
was minted for, which resolver is still pending, and the audience. The
flight's route and fare aren't in there at all: the client re-sends the
arguments on the retry, and the tool body computes the rest fresh.

So I made the user slow. The elicitation callback in my demo "thinks"
for six seconds — long past the idle TTL. The platform kills the
instance that asked the question while the question is still open:

```text
[user is asked] "Booking AMS->TYO: window or aisle?"
[faas] ROUTE  tools/call  book_flight  -> i5
[faas] REAP   i5 idle 4s -> killed (fleet now 0)
[user answers] "window"
[faas] COLD-START i6 (pid 1837685) ready in 548ms
[faas] ROUTE  tools/call  book_flight  -> i6
  -> Booked AMS->TYO, window seat, fare 437.00 EUR.
     Finalized by instance 'i6'. Reference: FD-B299B0
```

The instance that asked is dead. A process that did not exist when the
question was asked unseals the state and completes the booking. The
client's SDK drove the retry automatically; the tool author wrote none of
it.

![A timeline over seven seconds with three lanes: client, i5 and i6. At
t=0 the client sends tools/call book_flight to i5; i5 replies
input_required plus a sealed requestState and the HTTP request ends. i5
is reaped at t=4s while the question is still open. The user answers at
t=6s; i6 cold-starts in 466ms, receives the retry carrying the same
sealed requestState, and returns the completed
booking.](docs/mrtr-across-death.png)

One production detail matters enormously here: every instance must share
the request-state key —

```python
server = MCPServer(
    "flight-desk",
    request_state_security=RequestStateSecurity(keys=[SHARED_KEY], ttl=600),
)
```

The SDK also offers `RequestStateSecurity.ephemeral()`, a per-process
key — which would have failed this exact scenario. I checked rather than
assumed: with an ephemeral key the retry completes on the instance that
minted the state and comes back `-32602 Invalid or expired requestState`
on any other. Ephemeral keys are the last place session-affinity thinking
can hide.

The spec is strict about the blob for good reason: it round-trips through
the client, so servers **MUST** treat it as attacker-controlled and
integrity-protect it, and **SHOULD** bound replay with a short expiry, a
binding to the originating request, and a binding to the authenticated
principal. The SDK splits that work: its default codec encrypts (so
clients can't even read the state), and the framework's request-state
boundary stamps and re-verifies the expiry, request binding and principal
on every round trip. Tamper with the arguments and reuse the blob — I
tried — and the retry is rejected on the request binding.

## Act 4: State that genuinely must persist

Long-running jobs, carts, cursors — some state outlives any request. The
stateless answer is the one good REST APIs have used for decades: mint a
**handle**, persist under it in a shared datastore, let the client carry
the handle as an ordinary argument. My demo runs the anti-pattern first —
a job stored in a Python dict:

```text
ANTI-PATTERN: stored in the memory of instance 'i6', handle=naive_1b8cd80d
[faas] REAP  i6 idle 4s -> killed (fleet now 0)
  -> unknown handle naive_1b8cd80d — instance 'i7' has never heard of it
     (it lived in a process that no longer exists)
```

This is the bug class the old protocol quietly encouraged: it works in
every single-instance test and dies the day a second replica — or a
reaper — appears. Same flow with the handle in SQLite (standing in for
Postgres/Redis):

```text
DONE RIGHT: started by instance 'i7', handle=job_3c203039
[faas] REAP  i7 idle 4s -> killed (fleet now 0)
  -> report 'statelessness' ready (started on 'i7', fetched from 'i8')
```

## Act 5: MCP Apps — the tool result becomes UI

The revision also formalized an extensions framework, and **MCP Apps**
— tools that render as interactive UI — graduated into it. In the SDK
it's a few lines: register an HTML resource under a `ui://` URI and bind
a tool to it.

```python
apps = Apps()
apps.add_html_resource("ui://flight-desk/boarding-pass", BOARDING_PASS_HTML)

@apps.tool(resource_uri="ui://flight-desk/boarding-pass")
def boarding_pass(reference: str, passenger: str) -> BoardingPass: ...

server = MCPServer("flight-desk", extensions=[apps])
```

The tool's definition now carries `_meta.ui.resourceUri`, the resource is
served as `text/html;profile=mcp-app`, and a host that supports the
extension (Claude, for one) renders the tool's structured result inside
that template in a sandboxed iframe. My demo client plays host: it calls
the tool, reads the `ui://` resource, injects the result the way the
postMessage bridge would, and writes a `boarding-pass.html` you can open —
issued, of course, by whichever instance happened to be alive.

Note what the UI is *not*: it isn't a session. The template is a
cacheable resource; the data is a tool result; a different instance can
serve each. Even the interactive layer obeys the stateless rules.

## So: how does it know the history?

It doesn't — and it never really did. After watching seven instances die
mid-run without breaking anything, here's the summary I'd offer:

- **Conversation history** was always the client's job. Unchanged.
- **Negotiated connection state** is now restated inside every request
  (`_meta`, mirrored into routable headers) instead of remembered by one
  process.
- **Mid-call interaction state** rides in a sealed `requestState` blob
  that the client carries between round trips — encrypted, expiring,
  bound to the request that minted it (and to the authenticated
  principal, where there is one), and readable by any instance holding
  the shared key.
- **Genuinely durable state** lives behind explicit handles in a shared
  datastore, like any other web service.

Every kind of memory either moved into the request or into a database.
What remains in a server process between requests is: nothing. And a
protocol that needs nothing between requests runs anywhere HTTP runs —
my toy platform is a stand-in for Lambda, Cloud Run, or Cloudflare
Workers, but nothing in the server code would change on the real thing.

The migration is real work: this is a breaking change, `mode="legacy"`
exists in the SDK precisely because both eras will coexist for a while,
and backward-compatibility detection is specified. But the direction is
hard to argue with. MCP servers have stopped being a special kind of
software that needs coddling. They're just web services now — and after
this revision, they're rather good ones.

---

*The demo — one server on the official `mcp` 2.0.0 SDK, a ~180-line
local FaaS, and the narrated client — is a single folder:
[github.com/jobvancreij/demo-mcp-stateless](https://github.com/jobvancreij/demo-mcp-stateless).
Clone it and run `./run_demo.sh`. Primary sources: the
[official 2026-07-28 spec](https://modelcontextprotocol.io/specification/2026-07-28),
the [release post](https://blog.modelcontextprotocol.io/posts/2026-07-28/),
and the [MRTR pattern](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr).*
