#!/usr/bin/env python3
"""A narrated MCP client: five acts that walk through what "stateless"
actually means in the 2026-07-28 revision.

Talks to the load balancer on :9000, which round-robins over three
identical server instances (blue :9001, green :9002, red :9003).
"""

import json
import time
import urllib.error
import urllib.request

MCP = "http://127.0.0.1:9000/mcp"
PROTOCOL_VERSION = "2026-07-28"
_next_id = 0


def rpc(method, params=None, header_overrides=None):
    """One self-contained MCP request. Note everything it carries:
    protocol version + client identity in _meta (body = source of truth),
    mirrored into headers for routers. No session id. No prior handshake."""
    global _next_id
    _next_id += 1
    params = dict(params or {})
    params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientInfo": {"name": "narrated-demo-client",
                                               "version": "1.0.0"},
        "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}},
    }
    body = json.dumps({"jsonrpc": "2.0", "id": _next_id,
                       "method": method, "params": params}).encode()

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
        "Mcp-Method": method,
    }
    if method == "tools/call":
        headers["Mcp-Name"] = params.get("name", "")
    headers.update(header_overrides or {})

    req = urllib.request.Request(MCP, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def call_tool(name, arguments, extra_params=None, header_overrides=None):
    params = {"name": name, "arguments": arguments, **(extra_params or {})}
    return rpc("tools/call", params, header_overrides)


def text_of(result):
    return result.get("content", [{}])[0].get("text", "")


def act(n, title):
    print(f"\n{'=' * 74}\nACT {n} — {title}\n{'=' * 74}")


def say(msg):
    print(f"  {msg}")


# ---------------------------------------------------------------- act 1 --
act(1, "No handshake: the first request ever sent is a real request")
say("Old spec: connect -> initialize -> wait -> initialized -> then work,")
say("all pinned to one session on one instance.")
say("New spec: our very first packet is tools/list. Cold start, no ritual.\n")
status, resp = rpc("tools/list")
tools = resp["result"]["tools"]
cache = resp["result"]["_meta"]["io.modelcontextprotocol/cache"]
say(f"HTTP {status} -> {len(tools)} tools: {', '.join(t['name'] for t in tools)}")
say(f"The result is CACHEABLE: ttlMs={cache['ttlMs']} scope={cache['cacheScope']}.")
say("With no session to scope it to, this catalog stays valid across")
say("reconnects — clients stop re-fetching lists on every startup.")

# ---------------------------------------------------------------- act 2 --
act(2, "Any instance can answer: round-robin over 3 identical processes")
say("Six identical calls. Watch three different processes answer them —")
say("no stickiness, no coordination, no shared session table.\n")
for _ in range(6):
    _, resp = call_tool("whoami", {})
    say(text_of(resp["result"]))
say("\nEach instance counts only its own requests: process memory is now")
say("meaningless as coordination — which is exactly what lets a serverless")
say("platform scale instances up and down freely.")

# ---------------------------------------------------------------- act 3 --
act(3, "MRTR: a tool pauses for user input — across different instances")
say("book_flight needs to ask 'window or aisle?' mid-call. Old spec: the")
say("server pushed that question down an open stream (state pinned to one")
say("process). New spec: it RETURNS input_required and the call is over.\n")
_, resp = call_tool("book_flight", {"origin": "AMS", "destination": "TYO"})
result = resp["result"]
assert result["resultType"] == "input_required"
ask = result["inputRequests"]["seat_choice"]["params"]["message"]
state = result["requestState"]
say(f'Round trip 1 -> resultType=input_required')
say(f'  server asks: "{ask}"')
say(f"  requestState: {state[:48]}... ({len(state)} chars, opaque to us)")
say("")
say('User picks "window". We retry THE SAME tool call — new request id,')
say("inputResponses attached, requestState echoed back untouched:\n")
_, resp = call_tool(
    "book_flight", {"origin": "AMS", "destination": "TYO"},
    extra_params={
        "inputResponses": {"seat_choice": {"action": "accept",
                                           "content": {"seat": "window"}}},
        "requestState": state,
    })
say(f'Round trip 2 -> {text_of(resp["result"])}')
say("")
say("The fare quote survived the hop between instances because WE carried")
say("it, sealed inside requestState. The server trusts it only because the")
say("blob is HMAC-signed. Watch what happens if we tamper with it:\n")
_, resp = call_tool(
    "book_flight", {"origin": "AMS", "destination": "TYO"},
    extra_params={
        "inputResponses": {"seat_choice": {"action": "accept",
                                           "content": {"seat": "window"}}},
        "requestState": state[:-4] + "beef",
    })
say(f'Tampered retry -> {text_of(resp["result"])}')

# ---------------------------------------------------------------- act 4 --
act(4, "State that must persist: explicit handles + a shared store")
say("Some state genuinely outlives one request (long jobs, carts, cursors).")
say("The stateless answer: mint a HANDLE, persist under it in a real store,")
say("let the client carry the handle. First, the ANTI-PATTERN —\n")
_, resp = call_tool("start_report_naive", {"topic": "statelessness"})
naive_handle = resp["result"]["_meta"]["handle"]
say(text_of(resp["result"]))
_, resp = call_tool("get_report_naive", {"handle": naive_handle})
say(f'-> {text_of(resp["result"])}')
say("")
say("Same flow, done right (store = SQLite standing in for Postgres/Redis):\n")
_, resp = call_tool("start_report", {"topic": "statelessness"})
handle = resp["result"]["_meta"]["handle"]
say(text_of(resp["result"]))
time.sleep(2.2)
_, resp = call_tool("get_report", {"handle": handle})
say(f'-> {text_of(resp["result"])}')

# ---------------------------------------------------------------- act 5 --
act(5, "Routable headers are enforced, not decorative")
say("The balancer routed every request above by reading Mcp-Method/Mcp-Name")
say("headers only — zero JSON parsing. That only stays safe because servers")
say("MUST reject header/body mismatches. Let's lie in a header: body says")
say('whoami, header claims book_flight (imagine sneaking past a rate limit):\n')
status, resp = call_tool("whoami", {},
                         header_overrides={"Mcp-Name": "book_flight"})
say(f'HTTP {status}, error {resp["error"]["code"]}: {resp["error"]["message"]}')

print(f"\n{'=' * 74}")
print("Recap: no handshake, no sessions, any instance answers anything;")
print("pauses travel as input_required + signed requestState; durable state")
print("lives behind handles in a shared store; routing info rides in")
print("validated headers. An MCP server is now just a stateless HTTP")
print("function — which is precisely the shape serverless platforms run.")
print("=" * 74)
