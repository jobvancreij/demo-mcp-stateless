#!/usr/bin/env python3
"""The narrated walkthrough: old MCP vs new MCP on a serverless platform.

Uses the official `mcp` SDK's high-level Client for both eras:
  mode="legacy"      -> the pre-2026 initialize handshake + session
  mode="2026-07-28"  -> the stateless revision

The platform behind :9000 (faas.py) cold-starts instances on demand and
kills anything idle for 4 seconds. Same infrastructure for both acts —
only the protocol differs.
"""

import json
import os
import time
import urllib.request

import anyio
import mcp_types as types
from mcp.client import Client
from mcp.shared.exceptions import MCPError

HERE = os.path.dirname(os.path.abspath(__file__))
MCP_URL = "http://127.0.0.1:9000/mcp"
IDLE_TTL = 4.0
_seen_events = 0


def act(n, title):
    print(f"\n{'=' * 74}\nACT {n} — {title}\n{'=' * 74}")


def say(msg=""):
    print(f"  {msg}")


def platform_events(label="platform"):
    """Print what the serverless platform did since we last looked."""
    global _seen_events
    with urllib.request.urlopen("http://127.0.0.1:9000/faas/status") as r:
        status = json.load(r)
    for ev in status["events"][_seen_events:]:
        print(f"      [{label}] {ev['kind']:<10} {ev['detail']}")
    _seen_events = len(status["events"])
    return status


async def main():
    platform_events()  # swallow startup noise
    print("The platform starts with ZERO warm instances. Everything below —")
    print("cold starts, scale-out, reaps — is triggered by protocol traffic.")

    # ------------------------------------------------------------- act 1 --
    act(1, "The old pattern: a session, pinned to a process that will die")
    say("mode='legacy' is the official SDK speaking the pre-2026 protocol,")
    say("byte-identical: initialize -> session id -> initialized -> work.\n")
    async with Client(MCP_URL, mode="legacy") as legacy:
        say(f"handshake done, negotiated protocol {legacy.protocol_version},")
        say("session established. Tool calls work:")
        r = await legacy.call_tool("whoami", {})
        say(f"  -> {r.content[0].text}")
        platform_events()
        say("")
        say(f"Now the client simply... does nothing for {IDLE_TTL:.0f}+ seconds.")
        say("A serverless platform reads idleness as 'scale to zero':")
        await anyio.sleep(IDLE_TTL + 2)
        platform_events()
        say("")
        say("Our session lived in that process's memory. Next call:")
        try:
            await legacy.call_tool("whoami", {})
            say("  -> unexpectedly worked?!")
        except MCPError as e:
            say(f"  -> MCPError: {e}")
        platform_events()
    say("")
    say("That error is not a demo trick — it is why remote MCP servers have")
    say("needed sticky load balancers and always-on processes until now.")

    # ------------------------------------------------------------- act 2 --
    act(2, "The new pattern: self-contained requests on the same platform")
    say("mode='2026-07-28': no handshake — the first packet is a real")
    say("request, and every request carries its own protocol version and")
    say("client info in _meta (mirrored into headers for routers).\n")

    async def on_elicit(context, params):
        say(f'  [user is asked] "{params.message}"')
        say(f"  ...the user thinks about it for {IDLE_TTL + 2:.0f}s (long past")
        say("  the idle TTL — the instance that asked will not survive this)...")
        await anyio.sleep(IDLE_TTL + 2)
        platform_events()
        say('  [user answers] "window"')
        return types.ElicitResult(action="accept", content={"seat": "window"})

    async with Client(MCP_URL, mode="2026-07-28",
                      elicitation_callback=on_elicit) as modern:
        tools = await modern.list_tools()
        say(f"tools/list -> {len(tools.tools)} tools, no handshake needed.")
        platform_events()

        say("")
        say("Three concurrent calls (each pretending to take 1.2s of work).")
        say("Watch the platform scale OUT — then answer from three processes:")
        results = []

        async def one_call():
            r = await modern.call_tool("whoami", {"hold_ms": 1200})
            results.append(r.content[0].text)

        async with anyio.create_task_group() as tg:
            for _ in range(3):
                tg.start_soon(one_call)
        for line in sorted(results):
            say(f"  -> {line}")
        platform_events()

        say("")
        say(f"Idle {IDLE_TTL:.0f}+ seconds again. Fleet goes back to zero...")
        await anyio.sleep(IDLE_TTL + 2)
        platform_events()
        say("...and the SAME client object keeps working — the next request")
        say("just cold-starts a fresh instance. No session existed to lose:")
        r = await modern.call_tool("whoami", {})
        say(f"  -> {r.content[0].text}")
        platform_events()

        # --------------------------------------------------------- act 3 --
        act(3, "MRTR: a mid-call question that outlives the instance asking it")
        say("book_flight needs a seat preference. In SDK code this is just a")
        say("dependency: seat: Annotated[SeatChoice, Resolve(choose_seat)] —")
        say("the framework asks the client, the tool body never knows how.")
        say("")
        say("On the wire (2026-07-28) that means: round 1 returns")
        say("resultType='input_required' plus an AES-GCM-sealed requestState;")
        say("the HTTP request ENDS. The user answers so slowly that the")
        say("platform kills the instance that asked. Round 2 cold-starts a")
        say("brand-new process which unseals the state and finishes:\n")
        t0 = time.monotonic()
        r = await modern.call_tool("book_flight",
                                   {"origin": "AMS", "destination": "TYO"})
        say(f"  -> {r.content[0].text}")
        say(f"  (whole exchange: {time.monotonic() - t0:.1f}s, two independent"
            " HTTP requests)")
        platform_events()
        say("")
        say("This works across instance death ONLY because every instance")
        say("shares the same request-state key (RequestStateSecurity(keys=[...])).")
        say("The SDK's ephemeral() default-per-process key would fail here —")
        say("the last place session-affinity thinking can hide.")

        # --------------------------------------------------------- act 4 --
        act(4, "Durable state: process memory vs a handle in a shared store")
        say("Job state that must outlive a request cannot live in the server")
        say("process — the platform deletes server processes. The pattern:")
        say("mint a handle, persist under it, let the client carry it.\n")
        r = await modern.call_tool("start_report_naive", {"topic": "statelessness"})
        say(f"ANTI-PATTERN: {r.content[0].text}")
        naive_handle = r.content[0].text.split("handle=")[1]
        say(f"  ...idle {IDLE_TTL:.0f}+s, the platform scales to zero...")
        await anyio.sleep(IDLE_TTL + 2)
        platform_events()
        r = await modern.call_tool("get_report_naive", {"handle": naive_handle})
        say(f"  -> {r.content[0].text}")
        say("")
        r = await modern.call_tool("start_report", {"topic": "statelessness"})
        say(f"DONE RIGHT: {r.content[0].text}")
        handle = r.content[0].text.split("handle=")[1]
        say(f"  ...idle {IDLE_TTL:.0f}+s again — the starting instance dies...")
        await anyio.sleep(IDLE_TTL + 2)
        platform_events()
        r = await modern.call_tool("get_report", {"handle": handle})
        say(f"  -> {r.content[0].text}")

        # --------------------------------------------------------- act 5 --
        act(5, "MCP Apps: the tool result becomes UI")
        say("boarding_pass is bound to a ui:// HTML resource via the Apps")
        say("extension — its tool definition carries _meta.ui.resourceUri, and")
        say("hosts that support MCP Apps render the tool's result as a card.\n")
        tools = await modern.list_tools()
        bp = next((t for t in tools.tools if t.name == "boarding_pass"), None)
        if bp is None:
            raise RuntimeError("server did not advertise the boarding_pass tool")
        say(f"tool _meta: {bp.meta}")
        r = await modern.call_tool(
            "boarding_pass", {"reference": "FD-2607", "passenger": "J. van Creij"})
        say(f"structured result: {r.structured_content}")
        rr = await modern.read_resource("ui://flight-desk/boarding-pass")
        html, mime = rr.contents[0].text, rr.contents[0].mime_type
        say(f"resources/read ui://flight-desk/boarding-pass -> {mime}, "
            f"{len(html)} bytes")
        # `</` is escaped because the tool result carries caller-supplied text
        # (passenger) into a <script> block: a passenger named "</script>..."
        # would otherwise close the block and run as markup. A real MCP Apps
        # host passes this over postMessage and never interpolates it.
        payload = json.dumps(r.structured_content).replace("</", "<\\/")
        rendered = html + f"<script>render({payload})</script>"
        # Next to the script, not in whatever directory it was invoked from.
        out = os.path.join(HERE, "boarding-pass.html")
        with open(out, "w") as f:
            f.write(rendered)
        say(f"Wrote {os.path.basename(out)} — data injected the way an MCP Apps"
            " host would feed")
        say("it over the postMessage bridge. Open it in a browser.")
        platform_events()

    # ----------------------------------------------------------- epilogue --
    platform_events()
    with urllib.request.urlopen("http://127.0.0.1:9000/faas/status") as rq:
        events = json.load(rq)["events"]
    starts = sum(1 for e in events if e["kind"] == "COLD-START")
    reaps = sum(1 for e in events if e["kind"] == "REAP")
    print(f"\n{'=' * 74}")
    print(f"Epilogue: this run cold-started {starts} instances and killed "
          f"{reaps} of them.")
    print("The legacy session died with its process (Act 1). The modern")
    print("protocol never noticed: requests are self-contained, mid-call")
    print("questions travel as sealed requestState, durable work lives behind")
    print("handles in a shared store, and the UI is just another resource.")
    print("That is what 'MCP is now stateless' buys: MCP servers have become")
    print("ordinary serverless workloads.")
    print("=" * 74)


if __name__ == "__main__":
    anyio.run(main)
