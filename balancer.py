#!/usr/bin/env python3
"""A deliberately dumb round-robin load balancer.

It knows nothing about MCP and keeps no state per client — each request
goes to whichever backend is next in line. Under the old spec this would
break MCP (requests had to reach the instance holding their session);
under 2026-07-28 it just works.

One trick worth noticing: the balancer logs the MCP method and tool name
for every request WITHOUT parsing the JSON body — they are mirrored into
the Mcp-Method / Mcp-Name HTTP headers. This is what "routable headers"
buys: gateways, WAFs and rate limiters can act on MCP traffic as plain
HTTP metadata.

Usage: python3 balancer.py  (listens on :9000, backends :9001-:9003)
"""

import http.client
import itertools
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BACKENDS = [9001, 9002, 9003]
rotation = itertools.cycle(BACKENDS)


class Proxy(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass  # we print our own, richer line below

    def do_POST(self):
        port = next(rotation)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))

        # Routing decision made purely on headers — body never parsed.
        print(f"[balancer] {self.headers.get('Mcp-Method', '?'):<12} "
              f"{self.headers.get('Mcp-Name') or '-':<20} -> :{port}")

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", self.path, body=body,
                     headers={k: v for k, v in self.headers.items()
                              if k.lower() != "host"})
        resp = conn.getresponse()
        payload = resp.read()
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in ("date", "server", "transfer-encoding"):
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)
        conn.close()


if __name__ == "__main__":
    print(f"[balancer] round-robin on :9000 -> {BACKENDS}")
    ThreadingHTTPServer(("127.0.0.1", 9000), Proxy).serve_forever()
