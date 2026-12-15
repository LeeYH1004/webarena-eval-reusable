#!/usr/bin/env python3
"""Local ATE reverse proxies for WebArena site-origin redirects.

Playwright routes the first request to the ATE router. Chromium does not
re-enter Playwright routing for every redirect in a chain, so redirects to
localhost:8002 (and the other WebArena origins) would otherwise hit the SSH
server itself. These loopback-only listeners forward those follow-up requests
through the ATE router using the per-browser ate-target-actor header.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

ROUTER_URL = os.environ.get(
    "ATE_ROUTER_URL", "http://atenet-router.ate-system.svc.cluster.local"
).rstrip("/")
SITES = {
    8002: ("shopping_admin", "localhost:8002", {"localhost", "127.0.0.1", "luma.com", "www.luma.com"}),
    8006: ("shopping", "localhost:8006", {"localhost", "127.0.0.1", "onestopmarket.com", "www.onestopmarket.com"}),
    8080: ("reddit", "localhost:8080", {"localhost", "127.0.0.1", "reddit.com", "www.reddit.com"}),
    9001: ("gitlab", "metis.lti.cs.cmu.edu:9001", {"localhost", "127.0.0.1", "metis.lti.cs.cmu.edu", "gitlab.com", "www.gitlab.com"}),
}
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
    "host", "ate-target-actor",
}
MAX_BODY_BYTES = 100 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def rewrite_location(value: str, port: int) -> str:
    if not value:
        return value
    parsed = urllib.parse.urlsplit(value)
    if not parsed.scheme and not parsed.netloc:
        return urllib.parse.urlunsplit(("http", f"localhost:{port}", parsed.path or "/", parsed.query, parsed.fragment))
    host = (parsed.hostname or "").lower()
    if host in SITES[port][2]:
        return urllib.parse.urlunsplit(("http", f"localhost:{port}", parsed.path or "/", parsed.query, parsed.fragment))
    return value


class SiteProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "WebArenaATEProxy/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def do_GET(self):
        if urllib.parse.urlsplit(self.path).path == "/__ate_health":
            body = json.dumps({"ok": True, "port": self.server.server_port}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.forward()

    do_POST = do_GET
    do_PUT = do_GET
    do_PATCH = do_GET
    do_DELETE = do_GET
    do_OPTIONS = do_GET
    do_HEAD = do_GET

    def forward(self):
        actor = self.headers.get("ate-target-actor", "").strip()
        if not actor or "/" not in actor or ".." in actor:
            self.send_error(400, "missing or invalid ate-target-actor")
            return
        port = int(self.server.server_port)
        site, site_host, internal_hosts = SITES[port]
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > MAX_BODY_BYTES:
            self.send_error(413, "request body too large")
            return
        body = self.rfile.read(length) if length else None
        headers = {}
        for name, value in self.headers.items():
            lower = name.lower()
            if lower in HOP_HEADERS or lower.startswith("ate-"):
                continue
            if lower == "origin":
                parsed = urllib.parse.urlsplit(value)
                if (parsed.hostname or "").lower() in internal_hosts:
                    value = "http://" + site_host
            elif lower == "referer":
                parsed = urllib.parse.urlsplit(value)
                if (parsed.hostname or "").lower() in internal_hosts:
                    value = urllib.parse.urlunsplit(("http", site_host, parsed.path or "/", parsed.query, parsed.fragment))
            headers[name] = value
        headers["Host"] = site_host
        headers["ate-target-actor"] = actor
        url = ROUTER_URL + (self.path if self.path.startswith("/") else "/" + self.path)
        request = urllib.request.Request(url, data=body, headers=headers, method=self.command)
        try:
            response = OPENER.open(request, timeout=120)
            status, reason, response_headers, payload = response.status, response.reason, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            status, reason, response_headers, payload = exc.code, exc.reason, exc.headers, exc.read()
        except Exception as exc:
            self.send_error(502, f"ATE router request failed: {type(exc).__name__}: {exc}")
            return

        self.send_response(status, reason)
        has_length = False
        for name, value in response_headers.items():
            lower = name.lower()
            if lower in ("connection", "keep-alive", "proxy-connection", "transfer-encoding", "server", "date"):
                continue
            if lower == "content-length":
                has_length = True
                if self.command == "HEAD":
                    self.send_header(name, value)
                else:
                    self.send_header("Content-Length", str(len(payload)))
                continue
            if lower == "location":
                value = rewrite_location(value, port)
            if lower == "set-cookie":
                value = re.sub(r"(?i);\s*domain=[^;]+", "", value)
            self.send_header(name, value)
        if not has_length and status not in (204, 304) and self.command != "HEAD":
            self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD" and payload:
            self.wfile.write(payload)
        self.close_connection = True


def main():
    servers = []
    try:
        for port in SITES:
            server = ThreadingHTTPServer(("127.0.0.1", port), SiteProxyHandler)
            server.daemon_threads = True
            servers.append(server)
            Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True).start()
        print("WebArena ATE site proxies listening on " + ",".join(str(p) for p in SITES), flush=True)
        # Keep the main thread alive while daemon server threads serve requests.
        import threading
        threading.Event().wait()
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
