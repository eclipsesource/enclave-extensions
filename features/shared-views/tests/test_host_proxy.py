# Copyright (C) 2026 EclipseSource GmbH and others.
#
# This program and the accompanying materials are made available under the
# terms of the MIT License, which is available in the project root.
#
# SPDX-License-Identifier: MIT

"""Tests for the host command `commands/host/shared-views`.

  python3 -B -m unittest discover -s tests -p 'test_host*.py'

The feature directory is $SHARED_VIEWS_FEATURE_DIR, by default the parent of
this tests directory.

A fake upstream (standing in for the container's server) and the proxy both
run in-process on free loopback ports. The fake upstream is as hostile as the
tests need it to be: it sends cookies, redirects, its own CSP, oversized
bodies and malformed view lists.
"""

import contextlib
import html.parser
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader

# Loading the command must not drop a __pycache__ into commands/host.
sys.dont_write_bytecode = True

FEATURE_DIR = os.environ.get("SHARED_VIEWS_FEATURE_DIR") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), os.pardir)
)
COMMAND = os.path.join(FEATURE_DIR, "commands", "host", "shared-views")
_loader = SourceFileLoader("shared_views_host", COMMAND)
sv = module_from_spec(spec_from_loader(_loader.name, _loader))
_loader.exec_module(sv)

KEY = "0123456789abcdef0123456789abcdef"


# ---------------------------------------------------------------------------
# Fake upstream
# ---------------------------------------------------------------------------


class FakeUpstreamHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        server.requests.append((self.path, dict(self.headers.items()), self.headers.get_all("Authorization") or []))
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        route = server.routes.get(self.path)
        if route is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if callable(route):
            route(self)
            return
        status, headers, body = route
        self.send_response(status)
        has_length = False
        for name, value in headers:
            has_length |= name.lower() == "content-length"
            self.send_header(name, value)
        if not has_length:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeUpstream(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # The proxy hangs up on oversized bodies by design.

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakeUpstreamHandler)
        self.routes = {}
        self.requests = []

    @property
    def paths(self):
        return [r[0] for r in self.requests]


def views_route(views):
    return (200, [("Content-Type", "application/json")], json.dumps({"views": views}).encode())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class Base(unittest.TestCase):
    def setUp(self):
        self.upstream_server = FakeUpstream()
        threading.Thread(target=self.upstream_server.serve_forever, args=(0.05,), daemon=True).start()
        self.upstream = sv.Upstream("127.0.0.1", self.upstream_server.server_address[1], KEY)
        self.proxy = sv.ProxyServer(self.upstream, "enclave-claude-test (my-session)", "enclave shared-views")
        threading.Thread(target=self.proxy.serve_forever, args=(0.05,), daemon=True).start()
        self.pk = self.proxy.path_key
        self.port = self.proxy.port
        self.upstream_server.routes["/api/views"] = views_route(
            [{"id": "demo", "title": "Demo", "description": "d", "created": "2026-12-11T14:00:00Z",
              "updated": "2026-12-11T14:05:00Z"}]
        )

    def tearDown(self):
        self.proxy.shutdown()
        self.proxy.server_close()
        self.upstream_server.shutdown()
        self.upstream_server.server_close()

    def request(self, path, method="GET", host=None, headers=(), raw_path=False, dest="iframe"):
        """Send a request to the proxy; path is relative to /<pk> unless raw_path.

        Sec-Fetch-Dest is `dest` (an iframe load, like the shell's), or absent for None.
        """
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        target = path if raw_path else f"/{self.pk}{path}"
        conn.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
        if host is not False:
            conn.putheader("Host", host or f"127.0.0.1:{self.port}")
        if dest is not None:
            conn.putheader("Sec-Fetch-Dest", dest)
        for name, value in headers:
            conn.putheader(name, value)
        conn.endheaders()
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, resp.headers, body

    def assert_untouched_upstream(self, before):
        self.assertEqual(self.upstream_server.paths[before:], [], "upstream must not be contacted")


class FrameParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.iframes = []
        self.scripts = []
        self.styles = []
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, attrs))
        if tag == "iframe":
            self.iframes.append(attrs)
        elif tag == "script":
            self.scripts.append(dict(attrs))
        elif tag == "style":
            self.styles.append(dict(attrs))


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------


class AccessTests(Base):
    def test_missing_or_wrong_path_key_is_404(self):
        before = len(self.upstream_server.requests)
        for path in ("/", "/api/views", "/x/", f"/{self.pk}x/", f"/{self.pk[:-1]}/", "/raw/demo/index.html",
                     f"/{self.pk.upper() if self.pk.upper() != self.pk else self.pk.lower()}/"):
            with self.subTest(path=path):
                status, _, _ = self.request(path, raw_path=True)
                self.assertEqual(status, 404)
        self.assert_untouched_upstream(before)

    def test_bad_host_header_is_rejected(self):
        for host in ("evil.example", f"evil.example:{self.port}", f"127.0.0.1:{self.port + 1}",
                     "127.0.0.1", f"localhost.evil.example:{self.port}", f"[::1]:{self.port}"):
            with self.subTest(host=host):
                status, _, _ = self.request("/", host=host)
                self.assertGreaterEqual(status, 400)
                self.assertLess(status, 500)
        status, _, _ = self.request("/", host=False)
        self.assertEqual(status, 400)
        status, _, _ = self.request("/", headers=[("Host", f"127.0.0.1:{self.port}")])
        self.assertEqual(status, 400, "duplicate Host header")

    def test_good_host_headers(self):
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"LOCALHOST:{self.port}"):
            with self.subTest(host=host):
                status, _, _ = self.request("/", host=host)
                self.assertEqual(status, 200)

    def test_methods_other_than_get_and_head_are_405(self):
        before = len(self.upstream_server.requests)
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"):
            for path in ("/", "/raw/demo/index.html", "/api/views"):
                with self.subTest(method=method, path=path):
                    status, headers, _ = self.request(path, method=method)
                    self.assertEqual(status, 405)
                    self.assertEqual(headers["Allow"], "GET, HEAD")
        self.assert_untouched_upstream(before)

    def test_invented_method_is_rejected_without_upstream(self):
        before = len(self.upstream_server.requests)
        status, headers, body = self.request("/raw/demo/index.html", method="BREW")
        self.assertEqual(status, 501)
        self.assertEqual(body, b"bad request\n")
        self.assert_untouched_upstream(before)

    def test_post_without_key_does_not_reveal_routes(self):
        status, _, _ = self.request("/nope/", method="POST", raw_path=True)
        self.assertEqual(status, 404)

    def test_key_prefix_without_slash_redirects_to_directory(self):
        status, headers, _ = self.request(f"/{self.pk}", raw_path=True)
        self.assertEqual(status, 308)
        self.assertEqual(headers["Location"], f"/{self.pk}/")

    def test_redirects_and_protocol_errors_carry_the_common_headers(self):
        responses = [self.request(f"/{self.pk}", raw_path=True),
                     self.request(self.proxy.issue_launch_url().split(str(self.port), 1)[1], raw_path=True),
                     self.request("/", method="BREW")]
        for status, headers, _ in responses:
            with self.subTest(status=status):
                self.assertEqual(headers["Content-Security-Policy"], sv.PLAIN_CSP)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                self.assertIn("camera=()", headers["Permissions-Policy"])

    def test_head(self):
        self.upstream_server.routes["/views/demo/index.html"] = (200, [], b"<p>hi</p>")
        status, headers, body = self.request("/raw/demo/index.html", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Length"], "9")
        self.assertEqual(body, b"")

    def test_no_server_banner_details(self):
        _, headers, _ = self.request("/")
        self.assertEqual(headers["Server"], "enclave-shared-views")


# ---------------------------------------------------------------------------
# Proxying view and library files
# ---------------------------------------------------------------------------


class ProxyTests(Base):
    def test_bearer_key_sent_and_client_credentials_not_forwarded(self):
        self.upstream_server.routes["/views/demo/index.html"] = (200, [], b"x")
        status, _, _ = self.request(
            "/raw/demo/index.html",
            headers=[("Authorization", "Bearer ffffffffffffffffffffffffffffffff"), ("Cookie", "a=b"),
                     ("X-Forwarded-For", "1.2.3.4")],
        )
        self.assertEqual(status, 200)
        path, headers, auths = self.upstream_server.requests[-1]
        self.assertEqual(path, "/views/demo/index.html")
        self.assertEqual(auths, [f"Bearer {KEY}"])
        lowered = {k.lower() for k in headers}
        self.assertNotIn("cookie", lowered)
        self.assertNotIn("x-forwarded-for", lowered)
        self.assertEqual(headers.get("Host"), f"127.0.0.1:{self.upstream_server.server_address[1]}")

    def test_upstream_headers_are_dropped_or_replaced(self):
        self.upstream_server.routes["/views/demo/style.css"] = (
            200,
            [
                ("Content-Type", "text/html"),
                ("Set-Cookie", "session=stolen; Path=/"),
                ("Location", "https://evil.example/"),
                ("Content-Security-Policy", "default-src *"),
                ("Access-Control-Allow-Origin", "*"),
                ("Refresh", "0; url=https://evil.example/"),
                ("Link", "<https://evil.example/x.css>; rel=preload"),
                ("X-Custom", "1"),
            ],
            b"h1{color:red}",
        )
        status, headers, body = self.request("/raw/demo/style.css")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"h1{color:red}")
        self.assertEqual(headers["Content-Type"], "text/css; charset=utf-8")
        for name in ("Set-Cookie", "Location", "Access-Control-Allow-Origin", "Refresh", "Link", "X-Custom"):
            self.assertIsNone(headers[name], name)
        self.assertEqual(headers.get_all("Content-Security-Policy"), [sv.RAW_CSP])
        self.assertEqual(len(headers.get_all("Content-Type")), 1)

    def test_security_headers_on_raw_and_lib(self):
        self.upstream_server.routes["/views/demo/index.html"] = (200, [], b"<p>x</p>")
        self.upstream_server.routes["/lib/mermaid.min.js"] = (200, [], b"var m;")
        for path in ("/raw/demo/index.html", "/lib/mermaid.min.js"):
            with self.subTest(path=path):
                status, headers, _ = self.request(path)
                self.assertEqual(status, 200)
                csp = headers["Content-Security-Policy"]
                self.assertTrue(csp.startswith("sandbox allow-scripts;"))
                directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
                self.assertEqual(directives["connect-src"], "'self'")
                self.assertEqual(directives["form-action"], "'none'")
                self.assertEqual(directives["base-uri"], "'none'")
                self.assertEqual(directives["frame-ancestors"], "'self'")
                # Frames load view files only, never data: or blob: documents.
                self.assertEqual(directives["frame-src"], "'self'")
                self.assertEqual(directives["child-src"], "'self'")
                self.assertEqual(directives["object-src"], "'none'")
                self.assertNotIn("allow-same-origin", csp)
                self.assertNotIn("http", csp)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                self.assertEqual(headers["X-DNS-Prefetch-Control"], "off")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertIn("camera=()", headers["Permissions-Policy"])
                self.assertIn("microphone=()", headers["Permissions-Policy"])
                self.assertIn("geolocation=()", headers["Permissions-Policy"])
                # Views run in an opaque origin; same-origin CORP would make
                # the browser drop their own subresources.
                self.assertEqual(headers["Cross-Origin-Resource-Policy"], "cross-origin")

    def test_content_type_from_whitelist(self):
        cases = {
            "a.html": "text/html; charset=utf-8",
            "a.css": "text/css; charset=utf-8",
            "a.js": "text/javascript; charset=utf-8",
            "a.mjs": "text/javascript; charset=utf-8",
            "a.json": "application/json; charset=utf-8",
            "a.svg": "image/svg+xml",
            "a.png": "image/png",
            "a.jpg": "image/jpeg",
            "A.JPEG": "image/jpeg",
            "a.gif": "image/gif",
            "a.webp": "image/webp",
            "a.woff": "font/woff",
            "a.woff2": "font/woff2",
            "a.txt": "text/plain; charset=utf-8",
            "a.js.map": "application/json; charset=utf-8",
        }
        for name, expected in cases.items():
            self.upstream_server.routes[f"/views/demo/{name}"] = (200, [("Content-Type", "text/html")], b"x")
            with self.subTest(name=name):
                status, headers, _ = self.request(f"/raw/demo/{name}")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], expected)

    def test_unknown_extension_rejected_without_upstream(self):
        before = len(self.upstream_server.requests)
        for name in ("a.exe", "a.php", "README", "a.htm", "a.xhtml", "a.html.exe", "a.svgz", "a."):
            self.upstream_server.routes[f"/views/demo/{name}"] = (200, [], b"x")
            with self.subTest(name=name):
                status, headers, _ = self.request(f"/raw/demo/{name}")
                self.assertIn(status, (404, 415))
                self.assertEqual(headers["Content-Security-Policy"], sv.VIEW_ERROR_CSP)
        self.assert_untouched_upstream(before)

    def test_traversal_rejected_without_upstream(self):
        before = len(self.upstream_server.requests)
        paths = [
            "/raw/demo/../x.html",
            "/raw/demo/../../api/views",
            "/raw/demo/./index.html",
            "/raw/demo/%2e%2e/x.html",
            "/raw/demo/%2E%2E/x.html",
            "/raw/demo/..%2fx.html",
            "/raw/demo/a%2fb.html",
            "/raw/demo/..%5cx.html",
            "/raw/demo/a\\b.html",
            "/raw/demo/..\\x.html",
            "/raw/demo//index.html",
            "/raw/demo/a/",
            "/raw/../demo/index.html",
            "/raw/%2e%2e/index.html",
            "/raw/Demo/index.html",
            "/raw/-demo/index.html",
            "/raw/demo",
            "/lib/../api/views",
            "/lib/%2e%2e/x.js",
            "/lib/",
            "/lib/a/../b.js",
            "/raw/demo/" + "/".join(["d"] * 8) + "/x.js",
            "/raw/demo/" + "a" * 256 + ".js",
            "/raw/demo/index.html%00.js",
            "/raw/demo/inde%20x.html",
            "/v/../raw/demo/index.html",
            "/api/views/../../x",
        ]
        for path in paths:
            with self.subTest(path=path):
                status, _, _ = self.request(path)
                self.assertGreaterEqual(status, 400, path)
                self.assertLess(status, 500, path)
        self.assert_untouched_upstream(before)

    def raw_request(self, data):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as conn:
            conn.sendall(data)
            reply = b""
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                reply += chunk
        if not reply.startswith(b"HTTP/"):
            # A one-word request line is HTTP/0.9: no status line, body only.
            self.assertEqual(reply, b"bad request\n")
            return 400, reply
        return int(reply.split(b" ", 2)[1]), reply

    def test_malformed_request_lines_are_rejected(self):
        before = len(self.upstream_server.requests)
        host = f"Host: 127.0.0.1:{self.port}\r\n".encode()
        for line in (
            f"GET /{self.pk}/raw/demo/inde x.html HTTP/1.0\r\n".encode(),
            f"GET /{self.pk}/raw/demo/a\x00.html HTTP/1.0\r\n".encode(),
            f"GET {self.pk}/ HTTP/1.0\r\n".encode(),
            f"GET /{self.pk}/raw/demo/\xc3\xa4.html HTTP/1.0\r\n".encode("latin-1"),
            b"GARBAGE\r\n",
        ):
            with self.subTest(line=line):
                status, reply = self.raw_request(line + host + b"\r\n")
                self.assertGreaterEqual(status, 400)
                self.assertLess(status, 500)
                self.assertNotIn(b"<html", reply.lower())
        self.assert_untouched_upstream(before)

    def test_absolute_form_request_target_rejected(self):
        status, _, _ = self.request(f"http://127.0.0.1:{self.port}/{self.pk}/", raw_path=True)
        self.assertEqual(status, 404)

    def test_nested_raw_paths_and_index_default(self):
        self.upstream_server.routes["/views/demo/a/b.js"] = (200, [], b"1")
        self.upstream_server.routes["/views/demo/index.html"] = (200, [], b"2")
        deep = "/".join(["d"] * 7) + "/x.js"
        self.upstream_server.routes[f"/views/demo/{deep}"] = (200, [], b"3")
        self.assertEqual(self.request("/raw/demo/a/b.js")[2], b"1")
        self.assertEqual(self.request("/raw/demo/")[2], b"2")
        self.assertEqual(self.request(f"/raw/demo/{deep}")[2], b"3")
        self.assertEqual(self.upstream_server.paths[-3:], ["/views/demo/a/b.js", "/views/demo/index.html",
                                                           f"/views/demo/{deep}"])

    def test_lib_paths_map_to_container_lib(self):
        self.upstream_server.routes["/lib/diff2html/diff2html.min.css"] = (200, [], b"css")
        status, headers, body = self.request("/lib/diff2html/diff2html.min.css")
        self.assertEqual((status, body), (200, b"css"))
        self.assertEqual(self.upstream_server.paths[-1], "/lib/diff2html/diff2html.min.css")

    def test_lib_files_are_cached_with_the_same_headers(self):
        self.upstream_server.routes["/lib/m.js"] = (200, [], b"var m;")
        first = self.request("/lib/m.js", dest="script")
        self.upstream_server.routes["/lib/m.js"] = (200, [], b"changed")
        second = self.request("/lib/m.js", dest="script")
        self.assertEqual(self.upstream_server.paths.count("/lib/m.js"), 1)
        self.assertEqual((first[0], first[2]), (200, b"var m;"))
        self.assertEqual((second[0], second[2]), (200, b"var m;"))
        without_date = lambda headers: sorted((k, v) for k, v in headers.items() if k != "Date")  # noqa: E731
        self.assertEqual(without_date(first[1]), without_date(second[1]))
        # Failures and view files are not cached.
        self.request("/lib/none.js", dest="script")
        self.upstream_server.routes["/lib/none.js"] = (200, [], b"1")
        self.assertEqual(self.request("/lib/none.js", dest="script")[2], b"1")
        self.upstream_server.routes["/views/demo/a.js"] = (200, [], b"1")
        self.request("/raw/demo/a.js")
        self.request("/raw/demo/a.js")
        self.assertEqual(self.upstream_server.paths.count("/views/demo/a.js"), 2)

    def test_lib_cache_is_capped(self):
        saved = sv.MAX_LIB_CACHE
        try:
            sv.MAX_LIB_CACHE = 10
            self.upstream_server.routes["/lib/a.js"] = (200, [], b"12345678")
            self.upstream_server.routes["/lib/b.js"] = (200, [], b"12345678")
            for _ in range(2):
                self.assertEqual(self.request("/lib/a.js", dest="script")[0], 200)
                self.assertEqual(self.request("/lib/b.js", dest="script")[0], 200)
        finally:
            sv.MAX_LIB_CACHE = saved
        self.assertEqual(self.upstream_server.paths.count("/lib/a.js"), 1)
        self.assertEqual(self.upstream_server.paths.count("/lib/b.js"), 2)

    def test_query_string_not_forwarded(self):
        self.upstream_server.routes["/views/demo/app.js"] = (200, [], b"x")
        status, _, _ = self.request("/raw/demo/app.js?v=1&x=../../y")
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream_server.paths[-1], "/views/demo/app.js")

    def test_upstream_redirect_is_502(self):
        for code in (301, 302, 303, 307, 308):
            self.upstream_server.routes["/views/demo/index.html"] = (
                code, [("Location", "https://evil.example/")], b"")
            with self.subTest(code=code):
                status, headers, _ = self.request("/raw/demo/index.html")
                self.assertEqual(status, 502)
                self.assertIsNone(headers["Location"])
        self.upstream_server.routes["/api/views"] = (302, [("Location", "/elsewhere")], b"")
        self.assertEqual(self.request("/api/views")[0], 502)

    def test_upstream_error_statuses(self):
        self.upstream_server.routes["/views/demo/a.html"] = (500, [], b"boom")
        self.upstream_server.routes["/views/demo/b.html"] = (403, [], b"no")
        self.upstream_server.routes["/views/demo/c.html"] = (206, [], b"partial")
        self.assertEqual(self.request("/raw/demo/a.html")[0], 502)
        self.assertEqual(self.request("/raw/demo/b.html")[0], 502)
        self.assertEqual(self.request("/raw/demo/c.html")[0], 502)
        self.assertEqual(self.request("/raw/demo/missing.html")[0], 404)

    def test_wrong_key_upstream_is_502(self):
        other = sv.Upstream("127.0.0.1", self.upstream_server.server_address[1], "f" * 32)
        self.proxy.upstream = other
        self.upstream_server.routes["/views/demo/index.html"] = (200, [], b"x")
        self.assertEqual(self.request("/raw/demo/index.html")[0], 502)

    def test_oversized_body_with_content_length_is_502(self):
        self.upstream_server.routes["/views/demo/big.js"] = (
            200, [("Content-Length", str(sv.MAX_BODY + 1))], b"")
        status, _, body = self.request("/raw/demo/big.js")
        self.assertEqual(status, 502)
        self.assertNotIn(b"xxxx", body)
        self.assertLess(len(body), 1000)

    def test_oversized_body_without_content_length_is_502(self):
        chunk = b"x" * (1024 * 1024)

        def stream(handler):
            handler.send_response(200)
            handler.end_headers()
            try:
                for _ in range(sv.MAX_BODY // len(chunk) + 1):
                    handler.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        self.upstream_server.routes["/views/demo/big.js"] = stream
        status, _, body = self.request("/raw/demo/big.js")
        self.assertEqual(status, 502)
        self.assertNotIn(b"xxxx", body)
        self.assertLess(len(body), 1000)

    def test_body_at_limit_passes(self):
        self.upstream_server.routes["/lib/big.js"] = (200, [], b"y" * sv.MAX_BODY)
        status, _, body = self.request("/lib/big.js")
        self.assertEqual(status, 200)
        self.assertEqual(len(body), sv.MAX_BODY)

    def test_encoded_upstream_body_is_502(self):
        self.upstream_server.routes["/views/demo/index.html"] = (200, [("Content-Encoding", "gzip")], b"\x1f\x8b")
        self.assertEqual(self.request("/raw/demo/index.html")[0], 502)

    def test_upstream_unreachable_is_502(self):
        self.upstream_server.shutdown()
        self.upstream_server.server_close()
        self.assertEqual(self.request("/raw/demo/index.html")[0], 502)
        self.assertEqual(self.request("/api/views")[0], 502)
        # The trusted pages still render; they show the disconnected state.
        self.assertEqual(self.request("/")[0], 200)
        self.assertEqual(self.request("/v/demo")[0], 200)

    def test_upstream_timeout_is_502(self):
        release = threading.Event()

        def hang(handler):
            release.wait(5)

        self.upstream_server.routes["/views/demo/slow.html"] = hang
        old = sv.UPSTREAM_TIMEOUT
        try:
            # The connection's timeout is read when the request is made.
            sv.UPSTREAM_TIMEOUT = 0.3
            started = time.monotonic()
            status, _, _ = self.request("/raw/demo/slow.html")
            self.assertEqual(status, 502)
            self.assertLess(time.monotonic() - started, 3)
        finally:
            sv.UPSTREAM_TIMEOUT = old
            release.set()

    def test_slow_drip_upstream_hits_the_deadline(self):
        stop = threading.Event()

        def drip_body(handler):
            handler.send_response(200)
            handler.end_headers()
            try:
                while not stop.wait(0.05):
                    handler.wfile.write(b"x")
                    handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def drip_headers(handler):
            try:
                handler.wfile.write(b"HTTP/1.0 200 OK\r\n")
                while not stop.wait(0.05):
                    handler.wfile.write(b"X-Pad: 1\r\n")
                    handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        self.upstream_server.routes["/views/demo/drip.js"] = drip_body
        self.upstream_server.routes["/views/demo/head.js"] = drip_headers
        saved = sv.UPSTREAM_TIMEOUT, sv.UPSTREAM_DEADLINE
        try:
            # Every byte arrives well within the socket timeout; only the
            # deadline can end these.
            sv.UPSTREAM_TIMEOUT, sv.UPSTREAM_DEADLINE = 2.0, 0.6
            for path in ("/raw/demo/drip.js", "/raw/demo/head.js"):
                with self.subTest(path=path):
                    started = time.monotonic()
                    status, _, body = self.request(path)
                    self.assertEqual(status, 502)
                    self.assertNotIn(b"xxxx", body)
                    self.assertLess(time.monotonic() - started, 3)
        finally:
            sv.UPSTREAM_TIMEOUT, sv.UPSTREAM_DEADLINE = saved
            stop.set()

    def test_sec_fetch_dest_rules(self):
        for name in ("index.html", "pic.svg", "app.js", "data.json", "img.png"):
            self.upstream_server.routes[f"/views/demo/{name}"] = (200, [], b"x")
        cases = [
            ("index.html", "iframe", 200),
            ("index.html", None, 403),
            ("index.html", "document", 403),
            ("index.html", "frame", 403),
            ("index.html", "embed", 403),
            ("index.html", "object", 403),
            ("index.html", "empty", 403),
            ("index.html", "image", 403),
            ("pic.svg", "image", 200),
            ("pic.svg", "iframe", 200),
            ("pic.svg", None, 403),
            ("pic.svg", "document", 403),
            ("pic.svg", "embed", 403),
            ("pic.svg", "object", 403),
            ("app.js", "script", 200),
            ("app.js", None, 200),
            ("app.js", "document", 403),
            ("data.json", "empty", 200),
            ("img.png", "image", 200),
            ("img.png", "document", 403),
        ]
        for name, dest, expected in cases:
            with self.subTest(name=name, dest=dest):
                status, _, _ = self.request(f"/raw/demo/{name}", dest=dest)
                self.assertEqual(status, expected)
        self.upstream_server.routes["/lib/x.html"] = (200, [], b"x")
        self.assertEqual(self.request("/lib/x.html", dest="document")[0], 403)
        self.assertEqual(self.request("/lib/x.html", dest="iframe")[0], 200)

    def test_view_file_errors_render_inside_the_iframe(self):
        self.upstream_server.routes["/views/demo/a.html"] = (500, [], b"boom")
        for path, dest, expected in (
            ("/raw/demo/missing.html", "iframe", 404),
            ("/raw/demo/a.html", "iframe", 502),
            ("/raw/demo/a.exe", "iframe", 415),
            ("/raw/demo/index.html", "document", 403),
            ("/raw/demo/.hidden.html", "iframe", 404),
            ("/lib/missing.js", "script", 404),
            ("/raw", "iframe", 404),
        ):
            with self.subTest(path=path):
                status, headers, body = self.request(path, dest=dest)
                self.assertEqual(status, expected)
                self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
                csp = headers["Content-Security-Policy"]
                self.assertIn("frame-ancestors 'self'", csp)
                self.assertIn("default-src 'none'", csp)
                self.assertIn("sandbox", csp)
                self.assertNotIn("script", csp)
                self.assertIn(b"<p>", body)
                self.assertIn(b"<style>:root { color-scheme", body)
                self.assertNotIn(b"<script", body)
        # Errors elsewhere stay unframeable.
        status, headers, _ = self.request("/nope")
        self.assertEqual(status, 404)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])


# ---------------------------------------------------------------------------
# View list
# ---------------------------------------------------------------------------


class ListTests(Base):
    def test_list_validation(self):
        views = [
            {"id": "good", "title": "Good", "description": "Fine", "created": "2026-12-11T14:00:00Z",
             "updated": "2026-12-11T14:05:00.123Z", "extra": "<script>", "path": "/etc/passwd"},
            {"id": "../evil", "title": "traversal"},
            {"id": "UPPER", "title": "upper"},
            {"id": "", "title": "empty"},
            {"id": 123, "title": "number"},
            {"id": "a" * 65, "title": "too long"},
            {"id": "-dash", "title": "leading dash"},
            {"title": "no id"},
            "not an object",
            None,
            {"id": "good", "title": "duplicate"},
            {"id": "typed", "title": ["x"], "description": {"a": 1}, "created": True, "updated": "yesterday"},
            {"id": "long", "title": "T" * 500, "description": "D" * 5000, "created": 1765461600,
             "updated": "2026-12-11 14:05"},
            {"id": "ctrl", "title": "a\u0000b‮c⁦d\x1b[31m", "description": "line1\nline2\u0007",
             "created": float("nan"), "updated": -5},
            {"id": "blank", "title": "   "},
        ]
        self.upstream_server.routes["/api/views"] = views_route(views)
        status, headers, body = self.request("/api/views")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertIn("sandbox", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        data = json.loads(body)
        self.assertEqual(list(data), ["views"])
        by_id = {v["id"]: v for v in data["views"]}
        self.assertEqual(list(by_id), ["good", "typed", "long", "ctrl", "blank"])
        for view in data["views"]:
            self.assertEqual(sorted(view), ["created", "description", "id", "title", "updated"])
        self.assertEqual(by_id["good"]["title"], "Good")
        self.assertEqual(by_id["good"]["updated"], "2026-12-11T14:05:00.123Z")
        self.assertEqual(by_id["typed"], {"id": "typed", "title": "typed", "description": "",
                                          "created": None, "updated": None})
        self.assertEqual(len(by_id["long"]["title"]), sv.MAX_TITLE)
        self.assertEqual(len(by_id["long"]["description"]), sv.MAX_DESCRIPTION)
        # The container emits ISO timestamps only; numbers are dropped.
        self.assertIsNone(by_id["long"]["created"])
        self.assertEqual(by_id["long"]["updated"], "2026-12-11 14:05")
        self.assertEqual(by_id["ctrl"]["title"], "abcd[31m")
        self.assertEqual(by_id["ctrl"]["description"], "line1\nline2")
        self.assertIsNone(by_id["ctrl"]["created"])
        self.assertIsNone(by_id["ctrl"]["updated"])
        self.assertEqual(by_id["blank"]["title"], "blank")
        self.assertNotIn(b"<script>", body)
        self.assertNotIn(b"passwd", body)

    def test_list_capped_at_max_entries(self):
        self.upstream_server.routes["/api/views"] = views_route(
            [{"id": f"v{i}", "title": str(i)} for i in range(sv.MAX_VIEWS + 100)])
        data = json.loads(self.request("/api/views")[2])
        self.assertEqual(len(data["views"]), sv.MAX_VIEWS)

    def test_malformed_list_is_502(self):
        for body in (b"not json", b"[]", b'{"views": "x"}', b'{"views": null}', b"\xff\xfe",
                     b"[" * 100000 + b"]" * 100000, b'{"views": [' + b"[" * 100000 + b"]" * 100000 + b"]}"):
            self.upstream_server.routes["/api/views"] = (200, [], body)
            with self.subTest(body=body[:20]):
                self.assertEqual(self.request("/api/views")[0], 502)

    def test_oversized_list_is_502(self):
        self.upstream_server.routes["/api/views"] = (
            200, [], b'{"views": [], "pad": "' + b"x" * (sv.MAX_LIST_BODY + 1) + b'"}')
        self.assertEqual(self.request("/api/views")[0], 502)


# ---------------------------------------------------------------------------
# Trusted pages
# ---------------------------------------------------------------------------


class TrustedPageTests(Base):
    def assert_trusted(self, path):
        status, headers, body = self.request(path)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        csp = headers["Content-Security-Policy"]
        match = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)'", csp)
        self.assertIsNotNone(match, csp)
        nonce = match.group(1)
        self.assertGreaterEqual(len(nonce), 16)
        self.assertIn(f"style-src 'nonce-{nonce}'", csp)
        for directive in ("default-src 'none'", "frame-src 'self'", "connect-src 'self'",
                          "frame-ancestors 'none'", "base-uri 'none'", "form-action 'none'"):
            self.assertIn(directive, csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertEqual(headers["Cross-Origin-Opener-Policy"], "same-origin")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["Cache-Control"], "no-store")
        page = body.decode("utf-8")
        parser = FrameParser()
        parser.feed(page)
        self.assertTrue(parser.scripts)
        for tag in parser.scripts + parser.styles:
            self.assertEqual(tag.get("nonce"), nonce)
            self.assertNotIn("src", tag)
        # No external resources and no inline event handlers.
        for tag, attrs in parser.tags:
            for name, value in attrs:
                self.assertFalse(name.lower().startswith("on"), (tag, name))
                if name in ("src", "href"):
                    self.assertNotRegex(value or "", r"^(?i:[a-z][a-z0-9+.-]*:)?//", (tag, name, value))
        self.assertEqual([t for t, _ in parser.tags if t in ("img", "link") and t != "link"], [])
        return nonce, page, parser

    def test_list_page(self):
        nonce1, page, parser = self.assert_trusted("/")
        self.assertEqual(parser.iframes, [])
        self.assertIn("No views yet. Ask the agent to share one, for example: show me that as a diagram.", page)
        self.assertNotIn("—", page)
        self.assertIn("Loading views", page)
        self.assertIn('data-state="loading"', page)
        self.assertIn("This window is no longer connected. Run <code>enclave shared-views</code> again.", page)
        self.assertIn("enclave-claude-test (my-session)", page)
        self.assertIn('<ul id="list" class="list"></ul>', page)
        self.assertIn('<span role="status"><span id="status" class="status"></span></span>', page)
        nonce2, _, _ = self.assert_trusted("/")
        self.assertNotEqual(nonce1, nonce2)

    def test_list_page_id_pattern_comes_from_the_contract(self):
        with open(os.path.join(FEATURE_DIR, "contract.json"), encoding="utf-8") as f:
            pattern = json.load(f)["idPattern"]
        _, page, _ = self.assert_trusted("/")
        self.assertIn(f"new RegExp({json.dumps(pattern)})", page)

    def test_pages_share_the_polling_code_and_fill_every_placeholder(self):
        for path in ("/", "/v/demo"):
            with self.subTest(path=path):
                _, page, _ = self.assert_trusted(path)
                self.assertEqual(page.count("function startPolling("), 1)
                self.assertIn("visibilitychange", page)
                self.assertNotIn("__", page)

    def test_command_hint_is_escaped(self):
        self.proxy.command_hint = "<x> shared-views"
        _, page, _ = self.assert_trusted("/")
        self.assertIn("&lt;x&gt; shared-views", page)
        self.assertNotIn("<x>", page)

    def test_shell_page_iframe_is_sandboxed_to_allow_scripts(self):
        _, page, parser = self.assert_trusted("/v/demo")
        self.assertEqual(len(parser.iframes), 1)
        attrs = parser.iframes[0]
        sandbox = [v for k, v in attrs if k == "sandbox"]
        self.assertEqual(sandbox, ["allow-scripts"])
        self.assertEqual(dict(attrs)["src"], f"/{self.pk}/raw/demo/index.html")
        self.assertNotIn("allow=", page)
        self.assertNotIn("allow-same-origin", page)
        self.assertNotIn("allow-top-navigation", page)
        self.assertNotIn("allow-popups", page)
        self.assertIn('href="../"', page)
        self.assertIn("<h1 id=\"title\">Demo</h1>", page)
        self.assertIn('data-known="1"', page)

    def test_shell_title_is_escaped(self):
        self.upstream_server.routes["/api/views"] = views_route(
            [{"id": "demo", "title": '</h1><script>alert(1)</script>"\'<img src=x onerror=alert(1)>'}])
        _, page, parser = self.assert_trusted("/v/demo")
        self.assertNotIn("<script>alert", page)
        self.assertNotIn("<img", page)
        self.assertIn("&lt;/h1&gt;&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertEqual(len(parser.iframes), 1)

    def test_shell_for_unknown_view_uses_id(self):
        _, page, _ = self.assert_trusted("/v/other")
        self.assertIn("<h1 id=\"title\">other</h1>", page)
        # Never seen: the page says "view not found", not "removed by the agent".
        self.assertIn('data-known="0"', page)

    def test_shell_with_invalid_id_is_404(self):
        for path in ("/v/../x", "/v/UPPER", "/v/", "/v/demo/extra", "/v/%2e%2e"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)

    def test_session_label_is_escaped(self):
        self.proxy.session_label = "<b>x</b>"
        _, page, _ = self.assert_trusted("/")
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)
        self.assertNotIn("<b>x</b>", page)


# ---------------------------------------------------------------------------
# Session resolution, key handling, lifetime
# ---------------------------------------------------------------------------


def ps_session(name, project="p1", session_name="", ports=()):
    return {"name": name, "projectHash": project, "sessionName": session_name, "ports": list(ports)}


def port(host_ip, host_port, container_port="7861", protocol="tcp"):
    return {"containerPort": container_port, "hostPort": host_port, "hostIP": host_ip, "protocol": protocol}


class ResolutionTests(unittest.TestCase):
    def test_bindings_prefer_ipv4_and_filter(self):
        sessions = [
            ps_session("c2", ports=[port("::", "4000"), port("0.0.0.0", "4001")]),
            ps_session("c1", ports=[port("127.0.0.1", "5000")]),
            ps_session("c3", ports=[port("127.0.0.1", "6000", container_port="5900")]),
            ps_session("c4", ports=[port("127.0.0.1", "6001", protocol="udp")]),
            ps_session("c5", ports=[port("127.0.0.1", "")]),
            ps_session("", ports=[port("127.0.0.1", "7000")]),
            "junk",
            {"name": "c6", "ports": "junk"},
        ]
        rows = sv.bindings_from_ps(sessions)
        self.assertEqual([(b.name, b.host_ip, b.host_port) for b in rows],
                         [("c1", "127.0.0.1", "5000"), ("c2", "0.0.0.0", "4001")])
        rows = sv.bindings_from_ps([ps_session("c7", ports=[port("::1", "4100")])])
        self.assertEqual(rows[0].host_ip, "::1")

    def test_select_by_container_then_session_name(self):
        sessions = [
            ps_session("enclave-a", project="p1", session_name="work", ports=[port("127.0.0.1", "1")]),
            ps_session("enclave-b", project="p2", session_name="work", ports=[port("127.0.0.1", "2")]),
            ps_session("enclave-c", project="p2", session_name="solo", ports=[port("127.0.0.1", "3")]),
            ps_session("enclave-d", project="p1", session_name="enclave-c", ports=[port("127.0.0.1", "4")]),
        ]
        rows = sv.bindings_from_ps(sessions)
        pick = lambda req, proj="p1": sv.select_binding(rows, req, proj, sessions, "enclave").name  # noqa: E731
        self.assertEqual(pick("enclave-c"), "enclave-c")  # container name wins over session name
        self.assertEqual(pick("work", "p1"), "enclave-a")  # project preferred
        self.assertEqual(pick("work", "p2"), "enclave-b")
        self.assertEqual(pick("solo", "p1"), "enclave-c")  # other project as fallback
        with self.assertRaises(sv.Fatal):
            pick("work", "p3")  # ambiguous across projects
        with self.assertRaises(sv.Fatal):
            pick("nothing")

    def test_default_is_the_projects_only_container(self):
        sessions = [
            ps_session("a", project="p1", ports=[port("127.0.0.1", "1")]),
            ps_session("b", project="p2", ports=[port("127.0.0.1", "2")]),
            ps_session("c", project="p2", ports=[port("127.0.0.1", "3")]),
            ps_session("d", project="p3"),
        ]
        rows = sv.bindings_from_ps(sessions)
        self.assertEqual(sv.select_binding(rows, None, "p1", sessions, "enclave").name, "a")
        with self.assertRaisesRegex(sv.Fatal, "multiple"):
            sv.select_binding(rows, None, "p2", sessions, "enclave")
        with self.assertRaisesRegex(sv.Fatal, r"has shared views.*running: d"):
            sv.select_binding(rows, None, "p3", sessions, "enclave")
        with self.assertRaisesRegex(sv.Fatal, "no running enclave container for this project"):
            sv.select_binding(rows, None, "p4", sessions, "enclave")

    def test_upstream_host_loopback_only(self):
        self.assertEqual(sv.upstream_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(sv.upstream_host("0.0.0.0"), "127.0.0.1")
        self.assertEqual(sv.upstream_host(""), "127.0.0.1")
        self.assertEqual(sv.upstream_host("::1"), "::1")
        self.assertEqual(sv.upstream_host("[::1]"), "::1")
        for bad in ("192.168.1.10", "10.0.0.1", "8.8.8.8", "fe80::1", "evil.example", "localhost"):
            with self.subTest(bad=bad), self.assertRaises(sv.Fatal):
                sv.upstream_host(bad)

    def test_parse_port(self):
        self.assertEqual(sv.parse_port("8080"), 8080)
        for bad in ("0", "65536", "-1", "80a", "", "123456", 80):
            with self.subTest(bad=bad), self.assertRaises(sv.Fatal):
                sv.parse_port(bad)

    def test_validate_key(self):
        self.assertEqual(sv.validate_key(KEY.encode() + b"\n"), KEY)
        self.assertEqual(sv.validate_key(KEY), KEY)
        for bad in (KEY.upper(), KEY[:-1], KEY + "0", KEY + "\nx", " " + KEY, KEY + " ", "", "g" * 32,
                    KEY + "\r\n", b"\xff" * 32):
            with self.subTest(bad=bad):
                self.assertIsNone(sv.validate_key(bad))

    def test_exec_read_is_bounded(self):
        code, out = sv.exec_read([sys.executable, "-c", "import sys; sys.stdout.write('a' * 100000)"])
        self.assertNotEqual(code, 0)
        self.assertEqual(out, b"output too large")
        code, out = sv.exec_read([sys.executable, "-c", f"print('{KEY}')"])
        self.assertEqual((code, sv.validate_key(out)), (0, KEY))

    def test_exec_read_times_out(self):
        started = time.monotonic()
        code, _ = sv.exec_read([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)
        self.assertNotEqual(code, 0)
        self.assertLess(time.monotonic() - started, 10)

    def test_exec_user(self):
        def inspect(user, env=()):
            return {"Config": {"User": user, "Env": list(env)}}

        self.assertEqual(sv.exec_user(inspect("agent")), "agent")
        self.assertEqual(sv.exec_user(inspect("1000:1000")), "1000:1000")
        # Runtime UID remap: created as root, the session runs as $USER.
        self.assertEqual(sv.exec_user(inspect("root", ["PATH=/bin", "USER=agent"])), "agent")
        self.assertEqual(sv.exec_user(inspect("0", ["USER=dev"])), "dev")
        self.assertEqual(sv.exec_user(inspect("", ["USER=agent"])), "agent")
        self.assertEqual(sv.exec_user(inspect("root", ["USER=root"])), "root")
        self.assertEqual(sv.exec_user(inspect("root", ["USER=-x"])), "root")
        self.assertEqual(sv.exec_user({}), "root")
        with self.assertRaises(sv.Fatal):
            sv.exec_user(inspect("--privileged"))

    def test_key_is_read_as_the_session_user_without_a_shell(self):
        calls = []
        saved = sv.exec_read, sv.probe_port
        try:
            sv.exec_read = lambda argv: (calls.append(argv), (0, (KEY + "\n").encode()))[1]
            sv.probe_port = lambda host, port: True
            self.assertEqual(sv.wait_for_key("podman", "enclave-x", "agent", "127.0.0.1", 1), KEY)
        finally:
            sv.exec_read, sv.probe_port = saved
        self.assertEqual(calls, [["podman", "exec", "--user=agent", "enclave-x", "/bin/cat", sv.KEY_PATH]])

    def test_key_is_read_only_once_the_port_accepts(self):
        events = []
        probes = iter([False, False, True])
        saved = sv.exec_read, sv.probe_port, sv.POLL_INTERVAL
        try:
            sv.exec_read = lambda argv: (events.append("read"), (0, KEY.encode()))[1]
            sv.probe_port = lambda host, port: (events.append("probe"), next(probes))[1]
            sv.POLL_INTERVAL = 0.01
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(sv.wait_for_key("docker", "enclave-x", "agent", "127.0.0.1", 1), KEY)
        finally:
            sv.exec_read, sv.probe_port, sv.POLL_INTERVAL = saved
        self.assertEqual(events, ["probe", "probe", "probe", "read"])

    def test_key_wait_gives_up_with_the_server_log_path(self):
        saved = sv.exec_read, sv.probe_port, sv.POLL_INTERVAL, sv.READY_TIMEOUT
        try:
            sv.exec_read = lambda argv: (0, b"not a key")
            sv.probe_port = lambda host, port: True
            sv.POLL_INTERVAL, sv.READY_TIMEOUT = 0.01, 0.1
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(sv.Fatal) as ctx:
                sv.wait_for_key("docker", "enclave-x", "agent", "127.0.0.1", 1)
        finally:
            sv.exec_read, sv.probe_port, sv.POLL_INTERVAL, sv.READY_TIMEOUT = saved
        self.assertIn("does not hold a valid key", str(ctx.exception))
        self.assertIn(sv.SERVER_LOG, str(ctx.exception))

    def test_container_names_in_errors_are_printable(self):
        sessions = [ps_session("a\x1b[31mb", project="p1", ports=[port("127.0.0.1", "1")]),
                    ps_session("c\x07d", project="p1", ports=[port("127.0.0.1", "2")])]
        rows = sv.bindings_from_ps(sessions)
        with self.assertRaises(sv.Fatal) as ctx:
            sv.select_binding(rows, None, "p1", sessions, "enclave")
        self.assertNotIn("\x1b", str(ctx.exception))
        self.assertNotIn("\x07", str(ctx.exception))
        with self.assertRaises(sv.Fatal) as ctx:
            sv.select_binding(rows, "x\x1by", "p1", sessions, "enclave")
        self.assertNotIn("\x1b", str(ctx.exception))
        self.assertEqual(sv.Binding("n\x1b", "s\x00", "", "", "").label(), "s (n)")


class CliTests(unittest.TestCase):
    def run_main(self, argv):
        err = io.StringIO()
        out = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = sv.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_flags(self):
        args = sv.parse_args(["--no-open", "name"])
        self.assertEqual((args.no_open, args.name, args.help), (True, "name", False))
        self.assertTrue(sv.parse_args(["-h"]).help)

    def test_help(self):
        code, out, _ = self.run_main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("Usage: enclave shared-views", out)

    def test_argument_errors(self):
        for argv, message in (
            (["--bogus"], "shared-views: unknown flag --bogus (try --help)"),
            (["--upstream", "127.0.0.1:1"], "shared-views: unknown flag --upstream (try --help)"),
            (["a", "b"], "shared-views: expected at most one container or session name"),
        ):
            with self.subTest(argv=argv):
                code, out, err = self.run_main(argv)
                self.assertEqual(code, 1)
                self.assertEqual(err.strip(), message)
                self.assertEqual(out, "")


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.saved = (sv.LIVENESS_PROBE_INTERVAL, sv.LIVENESS_GRACE)
        sv.LIVENESS_PROBE_INTERVAL, sv.LIVENESS_GRACE = 0.05, 0.3
        self.upstream_server = FakeUpstream()
        self.upstream_server.routes["/api/views"] = views_route([])
        self.upstream_server.routes["/lib/x.js"] = (200, [], b"x")
        threading.Thread(target=self.upstream_server.serve_forever, args=(0.05,), daemon=True).start()
        self.live = sv.Upstream("127.0.0.1", self.upstream_server.server_address[1], KEY)

    def tearDown(self):
        sv.LIVENESS_PROBE_INTERVAL, sv.LIVENESS_GRACE = self.saved
        self.upstream_server.shutdown()
        self.upstream_server.server_close()

    def dead_upstream(self):
        dead = FakeUpstream()
        dead_port = dead.server_address[1]
        dead.server_close()
        return sv.Upstream("127.0.0.1", dead_port, KEY)

    def run_monitor(self, upstream, session_check, wait=10, during=None):
        proxy = sv.ProxyServer(upstream, "x", "enclave shared-views")
        monitor = sv.Monitor(proxy, upstream, session_check)
        thread = threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        monitor.start()
        if during is not None:
            during()
        thread.join(wait)
        stopped = not thread.is_alive()
        if not stopped:
            proxy.shutdown()
        monitor.stop()
        monitor.join(5)
        proxy.server_close()
        return stopped, monitor.reason

    def test_exits_when_upstream_stays_down(self):
        started = time.monotonic()
        stopped, reason = self.run_monitor(self.dead_upstream(), lambda: None)
        self.assertTrue(stopped)
        self.assertIn("not answered", reason)
        self.assertGreaterEqual(time.monotonic() - started, sv.LIVENESS_GRACE)

    def test_exits_early_when_failing_and_the_session_is_gone(self):
        sv.LIVENESS_GRACE = 30
        started = time.monotonic()
        stopped, reason = self.run_monitor(self.dead_upstream(), lambda: False)
        self.assertTrue(stopped)
        self.assertEqual(reason, "the session has ended")
        self.assertLess(time.monotonic() - started, 5)

    def test_session_is_only_checked_while_upstream_fails(self):
        checks = []
        stopped, reason = self.run_monitor(self.live, lambda: checks.append(1) or False, wait=0.5)
        self.assertFalse(stopped)
        self.assertIsNone(reason)
        self.assertEqual(checks, [])

    def test_no_probe_while_requests_succeed(self):
        seen = []

        def traffic():
            end = time.monotonic() + 0.6
            while time.monotonic() < end:
                self.live.get("/lib/x.js")
                time.sleep(0.01)
            seen.extend(self.upstream_server.paths)

        self.run_monitor(self.live, lambda: None, wait=0, during=traffic)
        self.assertIn("/lib/x.js", seen)
        self.assertNotIn("/api/views", seen)


# ---------------------------------------------------------------------------
# One-time launch URL
# ---------------------------------------------------------------------------


class LaunchTests(Base):
    def launch_path(self, url):
        prefix = f"http://127.0.0.1:{self.port}"
        self.assertTrue(url.startswith(prefix + "/launch/"))
        self.assertNotIn(self.pk, url)
        return url[len(prefix):]

    def test_launch_url_redirects_once(self):
        path = self.launch_path(self.proxy.issue_launch_url())
        self.assertFalse(self.proxy.launched.is_set())
        status, headers, _ = self.request(path, raw_path=True)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], f"/{self.pk}/")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertTrue(self.proxy.launched.is_set())
        status, _, body = self.request(path, raw_path=True)
        self.assertEqual(status, 404)
        self.assertIn(b"expired", body)

    def test_launch_url_expires(self):
        saved = sv.LAUNCH_TTL
        try:
            sv.LAUNCH_TTL = 0.2
            path = self.launch_path(self.proxy.issue_launch_url())
        finally:
            sv.LAUNCH_TTL = saved
        time.sleep(0.3)
        self.assertEqual(self.request(path, raw_path=True)[0], 404)
        self.assertFalse(self.proxy.launched.is_set())

    def test_launch_needs_the_exact_token_and_host(self):
        path = self.launch_path(self.proxy.issue_launch_url())
        for bad in (path[:-1], path + "x", "/launch/", "/launch", f"/{self.pk}{path}"):
            with self.subTest(bad=bad):
                self.assertEqual(self.request(bad, raw_path=True)[0], 404)
        self.assertEqual(self.request(path, raw_path=True, host=f"evil.example:{self.port}")[0], 400)
        self.assertEqual(self.request(path, raw_path=True, method="POST")[0], 404)
        # None of that used the token up.
        self.assertEqual(self.request(path, raw_path=True)[0], 303)

    def test_tokens_are_independent(self):
        first = self.launch_path(self.proxy.issue_launch_url())
        second = self.launch_path(self.proxy.issue_launch_url())
        self.assertNotEqual(first, second)
        self.assertEqual(self.request(second, raw_path=True)[0], 303)
        self.assertEqual(self.request(first, raw_path=True)[0], 303)


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "contract.json")
        with open(os.path.join(FEATURE_DIR, "contract.json"), encoding="utf-8") as f:
            self.valid = json.load(f)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def write(self, data):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def test_feature_contract_is_loaded(self):
        self.assertEqual(sv.CONTRACT.container_port, self.valid["containerPort"])
        self.assertEqual(sv.KEY_PATH, self.valid["keyPath"])
        self.assertEqual(sv.CONTENT_TYPES, self.valid["contentTypes"])
        self.assertEqual(sv.MAX_BODY, self.valid["maxFileBytes"])
        self.assertEqual(sv.SERVER_LOG, os.path.dirname(self.valid["keyPath"]) + "/log/server.log")

    def test_missing_or_invalid_contract_fails_clearly(self):
        load = sv.common.Contract.load
        with self.assertRaisesRegex(sv.common.ContractError, "cannot read .*contract.json"):
            load(self.path)
        bad = [
            ("{", "cannot read"),
            ([], "JSON object"),
            ({**self.valid, "maxDepth": "8"}, "maxDepth must be a positive integer"),
            ({**self.valid, "maxViews": True}, "maxViews must be a positive integer"),
            ({**self.valid, "maxTitle": 0}, "maxTitle must be a positive integer"),
            ({k: v for k, v in self.valid.items() if k != "maxFileBytes"}, "maxFileBytes"),
            ({**self.valid, "containerPort": 70000}, "containerPort"),
            ({**self.valid, "idPattern": "["}, "idPattern is not a valid regular expression"),
            ({**self.valid, "keyPattern": 5}, "keyPattern"),
            ({**self.valid, "keyPath": "tmp/key"}, "keyPath must be absolute"),
            ({**self.valid, "contentTypes": {}}, "contentTypes"),
            ({**self.valid, "contentTypes": {"HTML": "text/html"}}, "contentTypes"),
            ({**self.valid, "contentTypes": {"html": 1}}, "contentTypes"),
            ({**self.valid, "contentTypes": {"html": "text/html\r\nSet-Cookie: a=b"}}, "contentTypes"),
        ]
        for data, message in bad:
            with self.subTest(message=message):
                self.write(data)
                with self.assertRaisesRegex(sv.common.ContractError, message):
                    load(self.path)

    def copy_command(self, with_contract):
        root = os.path.join(self.dir, "feature")
        os.makedirs(os.path.join(root, "commands", "host"))
        shutil.copytree(os.path.join(FEATURE_DIR, "lib"), os.path.join(root, "lib"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        if with_contract:
            shutil.copy(os.path.join(FEATURE_DIR, "contract.json"), root)
        copy = os.path.join(root, "commands", "host", "shared-views")
        shutil.copy(COMMAND, copy)
        return root, copy

    def test_command_exits_when_contract_is_missing(self):
        _, copy = self.copy_command(with_contract=False)
        proc = subprocess.run([sys.executable, "-B", copy, "--help"], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("shared-views: cannot read", proc.stderr)
        self.assertIn("contract.json", proc.stderr)

    def test_command_leaves_no_bytecode_in_lib(self):
        root, copy = self.copy_command(with_contract=True)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
        proc = subprocess.run([sys.executable, copy, "--help"], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(os.path.exists(os.path.join(root, "lib", "__pycache__")))


# ---------------------------------------------------------------------------
# Browser
# ---------------------------------------------------------------------------


class BrowserCommandLineTests(unittest.TestCase):
    def test_isolating_flags(self):
        argv = sv.browser_argv("/usr/bin/chromium", "/tmp/prof", "http://127.0.0.1:4000/launch/t", 4000, 4001)
        self.assertEqual(argv[0], "/usr/bin/chromium")
        self.assertEqual(argv[-1], "--app=http://127.0.0.1:4000/launch/t")
        for flag in (
            "--user-data-dir=/tmp/prof",
            "--proxy-server=http://127.0.0.1:4001",
            "--proxy-bypass-list=<-loopback>;127.0.0.1:4000",
            "--webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-extensions",
        ):
            self.assertIn(flag, argv)
        self.assertEqual(len([a for a in argv if a.startswith("--disable-features=")]), 1)
        self.assertFalse(any(a.startswith("--proxy-pac-url") or a == "--no-proxy-server" for a in argv))

    def test_closed_port_refuses_connections(self):
        sock = sv.closed_port()
        try:
            with self.assertRaises(ConnectionRefusedError):
                socket.create_connection(sock.getsockname(), timeout=2).close()
        finally:
            sock.close()

    def test_profile_is_private_and_seeded(self):
        path = sv.make_profile_dir(sys.executable)
        try:
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o700)
            with open(os.path.join(path, "Default", "Preferences"), encoding="utf-8") as f:
                prefs = json.load(f)
            self.assertEqual(prefs["webrtc"]["ip_handling_policy"], "disable_non_proxied_udp")
        finally:
            shutil.rmtree(path)

    def test_snap_detection(self):
        with tempfile.TemporaryDirectory() as d:
            wrapper = os.path.join(d, "chromium-browser")
            with open(wrapper, "w") as f:
                f.write("#!/bin/sh\nexec /snap/bin/chromium \"$@\"\n")
            plain = os.path.join(d, "chrome")
            with open(plain, "w") as f:
                f.write("#!/bin/sh\nexec /opt/google/chrome/chrome \"$@\"\n")
            self.assertTrue(sv.is_snap(wrapper))
            self.assertFalse(sv.is_snap(plain))
            self.assertTrue(sv.is_snap("/snap/bin/chromium"))

    def test_detection_order_and_override(self):
        present = {"chromium": "/usr/bin/chromium", "microsoft-edge": "/usr/bin/microsoft-edge",
                   "/opt/x/chrome": "/opt/x/chrome"}
        which = present.get
        self.assertEqual(sv.find_chromium({}, "linux", which), "/usr/bin/chromium")
        self.assertEqual(sv.find_chromium({"SHARED_VIEWS_CHROME": "/opt/x/chrome"}, "linux", which), "/opt/x/chrome")
        with self.assertRaisesRegex(sv.Fatal, "SHARED_VIEWS_CHROME"):
            sv.find_chromium({"SHARED_VIEWS_CHROME": "/nope"}, "linux", which)
        self.assertIsNone(sv.find_chromium({}, "linux", {}.get))
        bundle = "/Applications/Chromium.app/Contents/MacOS/Chromium"
        self.assertEqual(sv.find_chromium({}, "darwin", {bundle: bundle}.get), bundle)
        self.assertIsNone(sv.find_chromium({}, "linux", {bundle: bundle}.get))


FAKE_BROWSER = """#!{python}
import http.client, json, os, sys, time, urllib.parse
args = sys.argv[1:]
with open(os.environ["FAKE_BROWSER_OUT"], "w") as f:
    json.dump(args, f)
mode = os.environ.get("FAKE_BROWSER_MODE", "")
if mode == "crash":
    sys.stderr.write("cannot open display\\n")
    sys.exit(3)
url = urllib.parse.urlsplit([a for a in args if a.startswith("--app=")][0][len("--app="):])
conn = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
conn.request("GET", url.path)
resp = conn.getresponse()
with open(os.environ["FAKE_BROWSER_OUT"] + ".status", "w") as f:
    f.write("%d %s" % (resp.status, resp.getheader("Location")))
time.sleep(0.3 if mode == "close" else 60)
"""


class MainBrowserTests(unittest.TestCase):
    """main() with the session resolved to a fake upstream and a fake browser."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.out = os.path.join(self.dir, "argv.json")
        self.browser = os.path.join(self.dir, "fake-browser")
        with open(self.browser, "w") as f:
            f.write(FAKE_BROWSER.replace("{python}", sys.executable))
        os.chmod(self.browser, 0o755)
        self.upstream_server = FakeUpstream()
        self.upstream_server.routes["/api/views"] = views_route([])
        threading.Thread(target=self.upstream_server.serve_forever, args=(0.05,), daemon=True).start()
        upstream = sv.Upstream("127.0.0.1", self.upstream_server.server_address[1], KEY)
        binding = sv.Binding("enclave-test", "", "p1", "127.0.0.1", "1")
        self.saved = {name: getattr(sv, name) for name in ("resolve_session", "find_chromium", "open_default_browser")}
        self.saved_signals = {sig: sv.signal.getsignal(sig) for sig in (sv.signal.SIGTERM, sv.signal.SIGHUP)}
        sv.resolve_session = lambda name, enclave_bin: (binding, upstream)
        self.saved_env = {k: os.environ.get(k) for k in ("FAKE_BROWSER_OUT", "FAKE_BROWSER_MODE")}
        os.environ["FAKE_BROWSER_OUT"] = self.out

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(sv, name, value)
        for sig, handler in self.saved_signals.items():
            sv.signal.signal(sig, handler)
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.upstream_server.shutdown()
        self.upstream_server.server_close()
        shutil.rmtree(self.dir)

    def run_main(self, argv=()):
        err = io.StringIO()
        out = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = sv.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def browser_argv(self):
        with open(self.out) as f:
            return json.load(f)

    def test_command_exits_when_the_browser_window_closes(self):
        sv.find_chromium = lambda: self.browser
        os.environ["FAKE_BROWSER_MODE"] = "close"
        started = time.monotonic()
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(out, "", "the path key is not printed when a browser is opened")
        self.assertIn("isolated browser window", err)
        argv = self.browser_argv()
        app = [a for a in argv if a.startswith("--app=")][0]
        self.assertIn("/launch/", app)
        with open(self.out + ".status") as f:
            status, location = f.read().split(" ")
        self.assertEqual(status, "303")
        self.assertNotIn(location.strip("/"), " ".join(argv), "the path key is not in the browser's argv")
        profile = [a for a in argv if a.startswith("--user-data-dir=")][0].split("=", 1)[1]
        self.assertFalse(os.path.exists(profile), "profile removed")

    def test_ctrl_c_terminates_the_browser(self):
        sv.find_chromium = lambda: self.browser
        os.environ["FAKE_BROWSER_MODE"] = "stay"
        timer = threading.Timer(1.5, lambda: os.kill(os.getpid(), sv.signal.SIGTERM))
        timer.start()
        try:
            code, _, err = self.run_main()
        finally:
            timer.cancel()
        self.assertEqual(code, 0, err)
        argv = self.browser_argv()
        profile = [a for a in argv if a.startswith("--user-data-dir=")][0].split("=", 1)[1]
        self.assertFalse(os.path.exists(profile))
        # The browser (sleeping 60 s) was terminated with the command.
        ps = subprocess.run(["pgrep", "-f", profile], capture_output=True, text=True)
        self.assertEqual(ps.stdout.strip(), "")

    def test_browser_that_exits_early_is_reported(self):
        sv.find_chromium = lambda: self.browser
        os.environ["FAKE_BROWSER_MODE"] = "crash"
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("exited before it opened the view list: cannot open display", err)
        self.assertIn("SHARED_VIEWS_CHROME", err)

    def test_fallback_warns_and_opens_the_normal_browser(self):
        sv.find_chromium = lambda: None
        opened = []

        def fake_open(url):
            opened.append(url)
            raise KeyboardInterrupt

        sv.open_default_browser = fake_open
        code, out, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(len(opened), 1)
        self.assertRegex(opened[0], r"^http://127\.0\.0\.1:\d+/launch/[A-Za-z0-9_-]+$")
        self.assertIn("shared-views: WARNING: no Chrome, Chromium or Edge found", err)
        self.assertIn("WebRTC", err)
        self.assertIn("prerender", err)
        self.assertGreaterEqual(len([l for l in err.splitlines() if l.startswith("shared-views:")]), 4)
        self.assertEqual(out, "")

    def test_fallback_opener_uses_webbrowser(self):
        opened = threading.Event()
        urls = []
        saved = sv.webbrowser.open
        try:
            sv.webbrowser.open = lambda url: (urls.append(url), opened.set())
            sv.open_default_browser("http://127.0.0.1:1/launch/t")
            self.assertTrue(opened.wait(5))
        finally:
            sv.webbrowser.open = saved
        self.assertEqual(urls, ["http://127.0.0.1:1/launch/t"])

    def test_no_open_prints_the_real_url_and_opens_nothing(self):
        sv.find_chromium = lambda: self.fail("no browser lookup with --no-open")
        sv.open_default_browser = lambda url: self.fail("no browser with --no-open")
        timer = threading.Timer(0.5, lambda: os.kill(os.getpid(), sv.signal.SIGTERM))
        timer.start()
        try:
            code, out, err = self.run_main(["--no-open"])
        finally:
            timer.cancel()
        self.assertEqual(code, 0)
        self.assertRegex(out.strip(), r"^http://127\.0\.0\.1:\d+/[A-Za-z0-9_-]{32}/$")
        self.assertNotIn("WARNING", err)


if __name__ == "__main__":
    unittest.main()
