# MCP Went Stateless. But Wait — How Does It Know the History?

*The 2026-07-28 revision of the Model Context Protocol deleted sessions,
the handshake, and server-initiated requests. Here's what actually
replaced them — explained with a demo you can run in one command, three
server processes, and a deliberately dumb load balancer.*

---

On July 28th, 2026, the Model Context Protocol shipped its largest
revision since launch. The headline: **MCP is now stateless.** No more
`initialize` handshake. No more `Mcp-Session-Id`. No more held-open SSE
stream waiting for the server to speak. Every request is self-contained,
and any server instance can answer any of them.

When I first read that, one question jumped out — the same one I've since
seen everywhere the change is discussed:

> *"How can it be stateless? How does it know the history?"*

It's a fair question, and the answer is the key to the whole redesign. So
instead of just reading the spec, I built a small demo: a complete MCP
server in ~300 lines of dependency-free Python, three copies of it behind
a round-robin load balancer, and a client that narrates its way through
the new protocol in five acts. This article walks through them.

*(Code: the demo is a single folder — `server.py`, `balancer.py`,
`client.py`, `run_demo.sh`. Everything shown below is real output.)*

## Two kinds of "state" — only one of them died

The confusion comes from the word "history" meaning two different things.

**Conversation history — what you and the model have said — was never
MCP's job.** The transcript lives in the client: Claude, your IDE, your
agent loop. When the model decides to call a tool, the client sends *that
one call* to the MCP server, gets a result, and moves on. The server
never held your conversation. Nothing about that changes.

What the old protocol *did* hold was **connection state**. Before doing
anything useful, a client had to perform a handshake: send `initialize`,
negotiate a protocol version and capabilities, receive a session ID, and
then present that session ID on every subsequent request. The server
process that answered your handshake was the only process that knew your
session existed. Worse, servers could initiate their own requests back at
the client (to ask the user a question mid-tool-call, for example), which
required an open SSE stream pinned to — again — that one process.

That's poison for modern infrastructure. Load balancers want to send each
request to whichever instance is free. Serverless platforms want to kill
your process the moment it goes idle and cold-start a fresh one somewhere
else. Every piece of the old design fought that; the new revision
surrenders to it, beautifully.

## Act 1: The first request ever sent is a real request

Under 2026-07-28 there is no handshake to perform. The first packet my
client ever sends is `tools/list`, and it carries everything a server
needs to answer it — protocol version, client identity, client
capabilities — in a `_meta` block inside the request itself:

```json
{
  "jsonrpc": "2.0", "id": 1, "method": "tools/list",
  "params": {
    "_meta": {
      "io.modelcontextprotocol/protocolVersion": "2026-07-28",
      "io.modelcontextprotocol/clientInfo": {"name": "narrated-demo-client", "version": "1.0.0"},
      "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}}
    }
  }
}
```

What used to be negotiated once and remembered by one process is now
simply *restated on every request* — a few hundred bytes of overhead in
exchange for never needing to remember anything.

The response carries something new, too:

```text
HTTP 200 -> 6 tools: whoami, book_flight, start_report, get_report, ...
The result is CACHEABLE: ttlMs=300000 scope=public.
```

List results now declare cache lifetimes. Since there's no session for a
tool catalog to be scoped to, a client can cache it across reconnects —
no more re-fetching every tool list on every startup.

## Act 2: Any instance can answer anything

My demo runs three identical instances — `blue`, `green`, `red` — behind
a round-robin balancer that distributes requests with zero awareness of
what they contain. Six identical `whoami` calls:

```text
instance=green (this process has served 1 requests)
instance=red   (this process has served 1 requests)
instance=blue  (this process has served 2 requests)
instance=green (this process has served 2 requests)
instance=red   (this process has served 2 requests)
instance=blue  (this process has served 3 requests)
```

Three different processes, taking turns, and nothing breaks — because
there is no session to break. Under the old spec this exact setup would
fail on the second request: your session ID would land on an instance
that had never heard of you.

Notice each instance counting only its own requests. Process memory still
*exists* — it's just no longer usable as coordination. Which is precisely
the property that lets a serverless platform scale you from zero to fifty
instances and back without asking.

## Act 3: The clever bit — multi round-trip requests

Here's where it gets interesting. Some tools genuinely need to pause
mid-call: "this booking needs user approval," "which of these three
accounts did you mean?" The old spec handled this with a *server-initiated
request* pushed down that open SSE stream — the mechanism most
responsible for pinning MCP to stateful deployments.

The new mechanism is called **Multi Round-Trip Requests (MRTR)**, and
it's an elegant inversion: instead of the server reaching out, it simply
*returns early*, saying "I can't finish without input — here's what I
need." My demo's `book_flight` tool does exactly that:

```json
{
  "resultType": "input_required",
  "inputRequests": {
    "seat_choice": {
      "method": "elicitation/create",
      "params": {"message": "Booking AMS->TYO: window or aisle?", ...}
    }
  },
  "requestState": "eyJvcmlnaW4iOiAiQU1TIiwgImRlc3RpbmF0aW9uIjog..."
}
```

The HTTP request is now *over*. No stream stays open; no process waits.
The client shows the question to the user, and then retries the same tool
call — as a brand-new, independent request — with the answer attached and
that `requestState` blob echoed back untouched.

And look what happened when my client did that:

```text
Round trip 2 -> Booked AMS->TYO (window seat, fare 437.00 EUR).
Quote taken by instance 'green', booking completed by instance 'red'.
```

The pause happened on `green`. The completion happened on `red`. The fare
quote survived the hop because the server never stored it — it sealed the
quote *inside* `requestState` and made the client carry it. The blob is
opaque to the client (mine is base64 JSON plus an HMAC signature; the
spec explicitly allows encrypted blobs) and the server rejects any
tampering:

```text
Tampered retry -> requestState failed integrity check — rejected
```

That rejection isn't optional politeness — the spec *requires* servers to
treat `requestState` as attacker-controlled input and protect its
integrity whenever it influences anything that matters, with a TTL and
principal binding to prevent replay. State didn't disappear; it moved
into the request itself, signed and sealed.

## Act 4: But some state really must persist

Long-running jobs, shopping carts, pagination cursors — some things
genuinely outlive a single request. The stateless answer: **mint a
handle, persist under it in a real datastore, and let the client carry
the handle** as an ordinary tool argument.

My demo first shows the anti-pattern — storing a job in a Python dict:

```text
(naive) stored job in the process memory of instance 'green'. handle=naive_0d5dcd8d
-> unknown handle naive_0d5dcd8d — instance 'red' has never heard of it
   (it lives in another process's memory)
```

This is the bug class the old protocol quietly encouraged: it *worked* in
every single-instance test and died the day you added a second replica.
The same flow, with the handle backed by a shared store (SQLite in my
demo, standing in for Postgres or Redis):

```text
Report on 'statelessness' started by instance 'blue'. handle=job_2abf2449
-> Report on 'statelessness' ready. (started on 'blue', fetched from 'green')
```

Nothing profound — this is how well-built REST APIs have worked for
twenty years. The news is that MCP now *matches* that shape instead of
fighting it. There's even a formal Tasks extension for the long-running
case, with `tasks/get` polling built on exactly this pattern.

## Act 5: Headers that infrastructure can act on

One more quietly consequential change. A `tools/call` request now mirrors
its method and tool name into HTTP headers:

```http
POST /mcp HTTP/1.1
MCP-Protocol-Version: 2026-07-28
Mcp-Method: tools/call
Mcp-Name: book_flight
```

My load balancer logs and routes every request by reading those headers
alone — it never parses a body. In production that means gateways, WAFs,
and rate limiters can apply per-tool policy ("only 10 `execute_sql` calls
per minute per tenant") as plain HTTP metadata, no deep packet inspection
required.

The obvious attack — lie in the header to slip past the gateway, put the
real payload in the body — is closed by making validation mandatory. The
body is the source of truth, and a mismatch is a hard error:

```text
HTTP 400, error -32020:
HeaderMismatch: Mcp-Name header 'book_flight' does not match body name 'whoami'
```

## So: how does it know the history?

It doesn't — and it never really did. After building this, here's the
summary I'd offer anyone asking that question:

- **Conversation history** was always the client's job. Unchanged.
- **Negotiated connection state** (versions, capabilities) is now
  restated inside every request instead of remembered by one process.
- **Mid-call interaction state** rides in a signed `requestState` blob
  that the *client* carries between round trips.
- **Genuinely durable state** lives behind explicit handles in a shared
  datastore, exactly like any other web service.

Every kind of memory either moved into the request or into a database.
What remains on the server between requests is: nothing.

And that nothing is the payoff. A protocol that requires nothing between
requests runs anywhere HTTP runs — behind a round-robin balancer, on
scale-to-zero containers, on Cloudflare Workers, as a Lambda behind an
API gateway. My entire "cluster" was three Python processes and a
60-line proxy, and it exercised every new mechanism in the spec: no
handshake, cacheable catalogs, cross-instance MRTR with tamper
rejection, handle-based jobs, and enforced header routing.

The 2026-07-28 revision is a breaking change, and migrating real servers
off sessions will take work — the official TypeScript, Python, Go, and
C# SDKs all support the new revision, and backward-compatibility
detection is specified for the transition. But the direction is hard to
argue with: MCP servers have stopped being a special kind of software.
They're just web services now.

---

*The full demo — server, balancer, narrated client — is dependency-free
Python; clone it and run `./run_demo.sh`. For the primary sources, see
the [official spec](https://modelcontextprotocol.io/specification/2026-07-28)
and the [release post](https://blog.modelcontextprotocol.io/posts/2026-07-28/).*
