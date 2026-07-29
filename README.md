# Stateless MCP demo (spec 2026-07-28)

A runnable, narrated explanation of what the 2026-07-28 MCP revision means
by "stateless" — three identical server instances behind a dumb round-robin
load balancer, and a client that walks through the new protocol shape in
five acts. Python stdlib only; no SDK, no framework, no dependencies.

```bash
./run_demo.sh
```

## What's in the box

| File          | Role |
| ------------- | ---- |
| `server.py`   | A complete stateless MCP server: single POST endpoint, header validation, cacheable `tools/list`, an MRTR tool, handle-based jobs — plus the in-memory anti-pattern for contrast. |
| `balancer.py` | Round-robin proxy that routes and logs using only the `Mcp-Method` / `Mcp-Name` headers — never parses a body. |
| `client.py`   | The narrated walkthrough (five acts, see below). |
| `run_demo.sh` | Starts 3 instances (blue/green/red) + balancer, runs the client, kills exactly the PIDs it started. |
| `article.md`  | Companion Medium article draft. |

## The five acts

1. **No handshake** — the client's first-ever request is `tools/list`; the
   result carries `ttlMs`/`cacheScope` so catalogs cache across reconnects.
2. **Any instance answers** — six identical calls land on three different
   processes; nothing breaks because nothing is session-pinned.
3. **MRTR** — `book_flight` pauses with `resultType: "input_required"` and
   an HMAC-signed `requestState`; the retry (different instance!) completes
   the booking. A tampered `requestState` is rejected.
4. **Handles + shared store** — the in-memory job store fails across
   instances (the anti-pattern), then the same flow succeeds with a handle
   backed by SQLite (stand-in for Postgres/Redis/DynamoDB).
5. **Validated headers** — a request whose `Mcp-Name` header contradicts
   the body is rejected with `-32020 HeaderMismatch`, which is what makes
   header-based routing by dumb intermediaries safe.

## Fidelity notes

The wire format follows the published 2026-07-28 spec (headers, `_meta`
fields, `InputRequiredResult`, error codes). It is a teaching
implementation, not a conformant one: `Origin` validation, OAuth, SSE
streaming responses, and `subscriptions/listen` are out of scope. For real
servers use an official SDK — TypeScript, Python, Go and C# all support
2026-07-28.
