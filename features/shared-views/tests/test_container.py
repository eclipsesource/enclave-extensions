# Copyright (C) 2026 EclipseSource GmbH and others.
#
# This program and the accompanying materials are made available under the
# terms of the MIT License, which is available in the project root.
#
# SPDX-License-Identifier: MIT

"""Tests for the container side: enclave-shared-views-server and enclave-views.

    python3 -B -m unittest discover -s features/shared-views/tests -p 'test_container*.py'

SHARED_VIEWS_FEATURE_DIR points at the feature (default: the parent of this
tests directory). The executables run from
its bin/ against its contract.json, each server on a free loopback port with a
temporary state dir and lib dir, so nothing touches /tmp/enclave-shared-views
or port 7861.
"""

import http.client
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

FEATURE = os.path.abspath(os.path.expanduser(os.environ.get(
    "SHARED_VIEWS_FEATURE_DIR", os.path.join(os.path.dirname(__file__), os.pardir))))
SERVER = os.path.join(FEATURE, "bin", "enclave-shared-views-server")
CLI = os.path.join(FEATURE, "bin", "enclave-views")
CONTRACT_FILE = os.path.join(FEATURE, "contract.json")

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(FEATURE, "lib"))
import shared_views_common as common  # noqa: E402

with open(CONTRACT_FILE) as _f:
    CONTRACT_JSON = json.load(_f)
KEY_RE = re.compile(CONTRACT_JSON["keyPattern"])
UNAUTHORIZED = b"unauthorized: open shared views with `enclave shared-views` on the host\n"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def base_env(state, **extra):
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        ENCLAVE_SHARED_VIEWS_CONTRACT=CONTRACT_FILE,
        ENCLAVE_SHARED_VIEWS_DIR=state,
    )
    env.update(extra)
    return env


class ServerProcess:
    """One server on a free loopback port, with its own state and lib dirs."""

    def __init__(self, tmp, state=None):
        self.state = state or os.path.join(tmp, "state")
        self.lib = os.path.join(tmp, "lib")
        os.makedirs(self.lib, exist_ok=True)
        with open(os.path.join(self.lib, "mermaid.min.js"), "w") as f:
            f.write("window.mermaid = {};\n")
        self.port = free_port()
        self.env = base_env(
            self.state,
            ENCLAVE_SHARED_VIEWS_PORT=str(self.port),
            ENCLAVE_SHARED_VIEWS_BIND="127.0.0.1",
            ENCLAVE_SHARED_VIEWS_LIB_DIR=self.lib,
        )

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-B", SERVER], env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return self
            except OSError:
                if self.proc.poll() is not None or time.monotonic() > deadline:
                    err = self.proc.stderr.read().decode() if self.proc.poll() is not None else ""
                    self.stop()
                    raise RuntimeError("server did not start: " + err)
                time.sleep(0.05)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
        self.proc.wait(timeout=5)
        self.proc.stderr.close()

    def key_file(self):
        return os.path.join(self.state, "key")

    def request(self, path, key, method="GET", auth=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if auth is not None:
            if auth:
                headers["Authorization"] = auth
        elif key is not None:
            headers["Authorization"] = "Bearer " + key
        # http.client sends the path verbatim, so traversal attempts reach the
        # server unnormalized.
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp, body


class ContainerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="shared-views-test-")
        # Something outside every served root, for the traversal tests.
        with open(os.path.join(cls.tmp, "secret.txt"), "w") as f:
            f.write("secret\n")
        cls.server = ServerProcess(cls.tmp)
        cls.state = cls.server.state
        cls.env = cls.server.env
        try:
            cls.server.start()
        except Exception:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        shutil.rmtree(os.path.join(self.state, "views"), ignore_errors=True)
        os.makedirs(os.path.join(self.state, "views"), exist_ok=True)

    def key(self):
        with open(self.server.key_file()) as f:
            return f.read().strip()

    def request(self, path, method="GET", auth=None):
        return self.server.request(path, self.key(), method=method, auth=auth)

    def cli(self, *args, stdin=b"", check=True, env=None):
        proc = subprocess.run(
            [sys.executable, "-B", CLI, *args],
            env=env or self.env, input=stdin, capture_output=True,
        )
        if check and proc.returncode != 0:
            self.fail("enclave-views %s failed: %s" % (" ".join(args), proc.stderr.decode()))
        return proc

    def write(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        return path

    def write_meta(self, view_id, **fields):
        meta = {"id": view_id, "title": view_id, "description": "",
                "created": "2020-01-01T00:00:00Z", "updated": "2020-01-01T00:00:00Z"}
        meta.update(fields)
        self.write(os.path.join(self.state, "views", view_id, "meta.json"), json.dumps(meta))

    def add_html(self, title, html="<p>hi</p>", *extra):
        path = self.write(os.path.join(self.tmp, "in", "view.html"), html)
        out = self.cli("add", "--title", title, "--file", path, *extra).stdout.decode()
        m = re.search(r"view ([a-z0-9-]+)", out)
        self.assertIsNotNone(m, out)
        return m.group(1)

    def api_views(self):
        resp, body = self.request("/api/views")
        self.assertEqual(resp.status, 200)
        return json.loads(body)["views"]

    def ls_views(self):
        return json.loads(self.cli("ls", "--json").stdout)["views"]


class AuthTest(ContainerTestCase):
    def test_key_file(self):
        self.assertRegex(self.key(), KEY_RE)
        self.assertEqual(stat.S_IMODE(os.stat(self.server.key_file()).st_mode), 0o600)

    def test_requires_bearer(self):
        for auth in ("", "Bearer " + "0" * 32, "Basic " + self.key(), "Bearer " + self.key() + "x"):
            resp, body = self.request("/api/views", auth=auth)
            self.assertEqual(resp.status, 401, auth)
            self.assertEqual(body, UNAUTHORIZED)
            self.assertIn("Bearer", resp.getheader("WWW-Authenticate"))
        resp, _ = self.request("/api/views")
        self.assertEqual(resp.status, 200)

    def test_unauthorized_requests_reveal_nothing(self):
        self.add_html("Private")
        for path in ("/views/private/index.html", "/lib/mermaid.min.js", "/nope"):
            resp, body = self.request(path, auth="")
            self.assertEqual((resp.status, body), (401, UNAUTHORIZED), path)

    def test_only_get_and_head(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            resp, _ = self.request("/api/views", method=method)
            self.assertEqual(resp.status, 405, method)
            self.assertEqual(resp.getheader("Allow"), "GET, HEAD")


class KeyLifecycleTest(unittest.TestCase):
    """The key is settled once at start; each test runs its own server."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="shared-views-key-")
        self.server = ServerProcess(self.tmp)
        os.makedirs(self.server.state, mode=0o700)

    def tearDown(self):
        if hasattr(self.server, "proc"):
            self.server.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def read_key(self):
        with open(self.server.key_file()) as f:
            return f.read().strip()

    def test_key_stable_across_requests(self):
        self.server.start()
        key = self.read_key()
        for _ in range(3):
            resp, _ = self.server.request("/api/views", key)
            self.assertEqual(resp.status, 200)
        # Clobbering or deleting the file does not change the key the running
        # server checks, and the server does not rewrite the file.
        with open(self.server.key_file(), "w") as f:
            f.write("not-a-key\n")
        resp, _ = self.server.request("/api/views", key)
        self.assertEqual(resp.status, 200)
        resp, _ = self.server.request("/api/views", "not-a-key")
        self.assertEqual(resp.status, 401)
        self.assertEqual(self.read_key(), "not-a-key")
        os.unlink(self.server.key_file())
        resp, _ = self.server.request("/api/views", key)
        self.assertEqual(resp.status, 200)
        self.assertFalse(os.path.exists(self.server.key_file()))

    def test_valid_key_kept_and_tightened(self):
        key = "0123456789abcdef" * 2
        with open(self.server.key_file(), "w") as f:
            f.write(key + "\n")
        os.chmod(self.server.key_file(), 0o644)
        self.server.start()
        self.assertEqual(self.read_key(), key)
        self.assertEqual(stat.S_IMODE(os.stat(self.server.key_file()).st_mode), 0o600)
        resp, _ = self.server.request("/api/views", key)
        self.assertEqual(resp.status, 200)

    def test_malformed_key_replaced_at_start(self):
        with open(self.server.key_file(), "w") as f:
            f.write("not-a-key\n")
        self.server.start()
        key = self.read_key()
        self.assertRegex(key, KEY_RE)
        self.assertEqual(stat.S_IMODE(os.stat(self.server.key_file()).st_mode), 0o600)
        # No temp file is left beside the key.
        self.assertEqual(sorted(os.listdir(self.server.state)), ["key", "log", "views"])
        resp, _ = self.server.request("/api/views", key)
        self.assertEqual(resp.status, 200)


class ServeTest(ContainerTestCase):
    def test_empty_list(self):
        resp, body = self.request("/api/views")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "application/json")
        self.assertEqual(json.loads(body), {"views": []})

    def test_view_file(self):
        view_id = self.add_html("Hello", "<h1>hello</h1>")
        resp, body = self.request("/views/%s/index.html" % view_id)
        self.assertEqual(resp.status, 200)
        self.assertEqual(body, b"<h1>hello</h1>")
        # The host proxy sets content types; the server does not guess.
        self.assertEqual(resp.getheader("Content-Type"), "application/octet-stream")
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")

    def test_no_default_file(self):
        # The host proxy always asks for an explicit file.
        view_id = self.add_html("Hello", "<h1>hello</h1>")
        for path in ("/views/%s" % view_id, "/views/%s/" % view_id):
            resp, body = self.request(path)
            self.assertEqual(resp.status, 404, path)
            self.assertNotIn(b"hello", body)

    def test_large_file_streamed_whole(self):
        view_id = self.add_html("Hello")
        data = os.urandom(3 * 1024 * 1024 + 17)
        with open(os.path.join(self.state, "views", view_id, "big.png"), "wb") as f:
            f.write(data)
        resp, body = self.request("/views/%s/big.png" % view_id)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Length"), str(len(data)))
        self.assertEqual(body, data)

    def test_head(self):
        view_id = self.add_html("Hello", "<h1>hello</h1>")
        resp, body = self.request("/views/%s/index.html" % view_id, method="HEAD")
        self.assertEqual(resp.status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(resp.getheader("Content-Length"), "14")

    def test_lib(self):
        resp, body = self.request("/lib/mermaid.min.js")
        self.assertEqual(resp.status, 200)
        self.assertEqual(body, b"window.mermaid = {};\n")
        self.assertEqual(resp.getheader("Content-Type"), "application/octet-stream")
        for path in ("/lib/", "/lib/missing.js"):
            resp, _ = self.request(path)
            self.assertEqual(resp.status, 404, path)

    def test_unknown_routes(self):
        for path in ("/", "/api", "/api/views/x", "/views", "/views/BAD", "/views/-x/",
                     "/viewsx/a/index.html"):
            resp, _ = self.request(path)
            self.assertEqual(resp.status, 404, path)

    def test_no_directory_listing(self):
        view_id = self.add_html("Hello")
        os.makedirs(os.path.join(self.state, "views", view_id, "sub"))
        for path in ("/views/%s/sub" % view_id, "/views/%s/sub/" % view_id):
            resp, _ = self.request(path)
            self.assertEqual(resp.status, 404, path)

    def test_dot_files_and_newlines_rejected(self):
        view_id = self.add_html("Hello")
        self.write(os.path.join(self.state, "views", view_id, ".hidden.txt"), "hidden")
        for path in ("/views/%s/.hidden.txt" % view_id,
                     "/views/%s%%0a/index.html" % view_id,
                     "/views/%s/index.html%%0a" % view_id):
            resp, body = self.request(path)
            self.assertEqual(resp.status, 404, path)
            self.assertNotIn(b"hidden", body)

    def test_traversal_rejected(self):
        view_id = self.add_html("Hello")
        # The state dir holds the key; tmp holds secret.txt.
        paths = [
            "/views/%s/../../key" % view_id,
            "/views/%s/%%2e%%2e/%%2e%%2e/key" % view_id,
            "/views/%s/..%%2f..%%2fkey" % view_id,
            "/views/%s/%%2fetc%%2fpasswd" % view_id,
            "/views/%s//etc/passwd" % view_id,
            "/views/%s/./index.html" % view_id,
            "/views/../key",
            "/lib/../secret.txt",
            "/lib/%2e%2e/secret.txt",
            "/lib//etc/passwd",
            "/lib/..%5csecret.txt",
            "/views/%s/a%%00b" % view_id,
            "/views/%s/%%ff" % view_id,
            "/views/%s/%s" % (view_id, "/".join(["a"] * (CONTRACT_JSON["maxDepth"] + 1))),
        ]
        for path in paths:
            resp, body = self.request(path)
            self.assertEqual(resp.status, 404, path)
            self.assertNotIn(b"secret", body)
            self.assertNotIn(self.key().encode(), body)

    def test_symlinks_not_followed(self):
        view_id = self.add_html("Hello")
        view_dir = os.path.join(self.state, "views", view_id)
        os.symlink(os.path.join(self.tmp, "secret.txt"), os.path.join(view_dir, "leak.txt"))
        resp, _ = self.request("/views/%s/leak.txt" % view_id)
        self.assertEqual(resp.status, 404)
        # A view directory that is itself a symlink is neither listed nor served.
        outside = os.path.join(self.tmp, "outside-view")
        self.write(os.path.join(outside, "index.html"), "outside")
        self.write(os.path.join(outside, "meta.json"), json.dumps({"id": "linked", "title": "t"}))
        os.symlink(outside, os.path.join(self.state, "views", "linked"))
        resp, _ = self.request("/views/linked/index.html")
        self.assertEqual(resp.status, 404)
        self.assertEqual([v["id"] for v in self.api_views()], [view_id])
        self.assertEqual([v["id"] for v in self.ls_views()], [view_id])

    def test_oversized_file_refused(self):
        view_id = self.add_html("Hello")
        path = os.path.join(self.state, "views", view_id, "big.txt")
        with open(path, "wb") as f:
            f.truncate(CONTRACT_JSON["maxFileBytes"] + 1)
        resp, _ = self.request("/views/%s/big.txt" % view_id)
        self.assertEqual(resp.status, 413)

    def test_log_written(self):
        self.request("/api/views")
        self.request("/api/views", auth="")
        self.request("/nope")
        with open(os.path.join(self.state, "log", "server.log")) as f:
            log = f.read()
        self.assertIn("listening on", log)
        self.assertIn('"GET /nope HTTP/1.1" 404', log)
        self.assertIn('"GET /api/views HTTP/1.1" 401', log)
        # Successful list polls are not logged.
        self.assertNotIn('"GET /api/views HTTP/1.1" 200', log)
        self.assertNotIn(self.key(), log)


class ListingTest(ContainerTestCase):
    """CLI `ls` and the server's /api/views come from the same function."""

    def test_unusable_entries_dropped_by_both(self):
        good = self.add_html("Good")
        views = os.path.join(self.state, "views")
        self.write(os.path.join(views, "nometa", "index.html"), "x")
        self.write(os.path.join(views, "badjson", "meta.json"), "{")
        self.write_meta("wrongid", id="other")
        self.write_meta("badtitle", title=5)
        self.write_meta("nulldesc", description=None)
        self.write_meta("listdate", created=["2020"])
        self.write_meta("longtitle", title="x" * (CONTRACT_JSON["maxTitle"] + 1))
        self.write_meta("longdesc", description="x" * (CONTRACT_JSON["maxDescription"] + 1))
        self.write_meta("Bad_ID")
        self.write(os.path.join(views, "nodesc", "meta.json"),
                   json.dumps({"id": "nodesc", "title": "Missing fields"}))
        api = self.api_views()
        self.assertEqual(sorted(v["id"] for v in api), sorted([good, "nodesc"]))
        self.assertEqual(self.ls_views(), api)
        nodesc = [v for v in api if v["id"] == "nodesc"][0]
        self.assertEqual(nodesc, {"id": "nodesc", "title": "Missing fields", "description": "",
                                  "created": "", "updated": ""})

    def test_sorted_by_updated_desc(self):
        for vid, updated in (("old", "2020-01-01T00:00:00Z"), ("new", "2024-01-01T00:00:00Z"),
                             ("mid", "2022-01-01T00:00:00Z")):
            self.write_meta(vid, created=updated, updated=updated)
        self.assertEqual([v["id"] for v in self.api_views()], ["new", "mid", "old"])
        self.assertEqual([v["id"] for v in self.ls_views()], ["new", "mid", "old"])

    def test_list_views_function(self):
        contract = common.Contract(CONTRACT_JSON)
        with tempfile.TemporaryDirectory() as views:
            os.makedirs(os.path.join(views, "a"))
            with open(os.path.join(views, "a", "meta.json"), "w") as f:
                json.dump({"id": "a", "title": "A", "updated": 3}, f)
            os.makedirs(os.path.join(views, "b"))
            with open(os.path.join(views, "b", "meta.json"), "w") as f:
                json.dump({"id": "b", "title": "B"}, f)
            self.assertEqual([v["id"] for v in common.list_views(contract, views)], ["b"])
        self.assertEqual(common.list_views(contract, "/nonexistent/views"), [])


class CliTest(ContainerTestCase):
    def test_add_ls_rm_round_trip(self):
        view_id = self.add_html("My Diagram: v1!", "<p>one</p>", "--description", "First")
        self.assertEqual(view_id, "my-diagram-v1")
        meta_path = os.path.join(self.state, "views", view_id, "meta.json")
        with open(meta_path) as f:
            meta = json.load(f)
        self.assertEqual(set(meta), {"id", "title", "description", "created", "updated"})
        self.assertEqual(meta["title"], "My Diagram: v1!")
        self.assertEqual(meta["description"], "First")
        self.assertRegex(meta["updated"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

        self.assertEqual(self.api_views(), [meta])
        self.assertEqual(self.ls_views(), [meta])
        self.assertIn(view_id, self.cli("ls").stdout.decode())

        self.cli("rm", view_id)
        self.assertEqual(self.api_views(), [])
        self.assertEqual(self.cli("rm", view_id, check=False).returncode, 1)

    def test_add_output(self):
        path = self.write(os.path.join(self.tmp, "in", "v.html"), "<p>x</p>")
        proc = self.cli("add", "--title", "X", "--file", path)
        lines = proc.stdout.decode().splitlines()
        self.assertEqual(lines[0], "Added view x")
        self.assertIn("enclave shared-views", lines[1])
        self.assertEqual(proc.stderr, b"")

    def test_replace_keeps_created(self):
        view_id = self.add_html("Thing", "<p>old</p>", "--id", "thing")
        meta_path = os.path.join(self.state, "views", view_id, "meta.json")
        with open(meta_path) as f:
            meta = json.load(f)
        meta["created"] = meta["updated"] = "2000-01-01T00:00:00Z"
        with open(meta_path, "w") as f:
            json.dump(meta, f)
        out = self.cli("add", "--id", "thing", "--title", "Thing 2", "--file",
                       self.write(os.path.join(self.tmp, "in", "v.html"), "<p>new</p>"))
        self.assertIn("Replaced view thing", out.stdout.decode())
        self.assertEqual(out.stderr, b"")
        with open(meta_path) as f:
            new = json.load(f)
        self.assertEqual(new["created"], "2000-01-01T00:00:00Z")
        self.assertNotEqual(new["updated"], "2000-01-01T00:00:00Z")
        self.assertEqual(new["title"], "Thing 2")
        _, body = self.request("/views/thing/index.html")
        self.assertEqual(body, b"<p>new</p>")
        # No staging or backup directories are left behind.
        self.assertEqual(os.listdir(os.path.join(self.state, "views")), ["thing"])

    def test_duplicate_title_warns_and_creates_new_view(self):
        path = self.write(os.path.join(self.tmp, "in", "v.html"), "<p>a</p>")
        first = self.cli("add", "--title", "Same title", "--file", path)
        self.assertEqual(first.stderr, b"")
        second = self.cli("add", "--title", "Same title", "--file",
                          self.write(os.path.join(self.tmp, "in", "v.html"), "<p>b</p>"))
        self.assertIn("Added view same-title-2", second.stdout.decode())
        self.assertIn('a view titled "Same title" already exists (id same-title); '
                      'pass --id same-title to replace it', second.stderr.decode())
        _, body = self.request("/views/same-title/index.html")
        self.assertEqual(body, b"<p>a</p>")
        _, body = self.request("/views/same-title-2/index.html")
        self.assertEqual(body, b"<p>b</p>")
        # A different title that slugs the same gets a suffix but no warning.
        third = self.cli("add", "--title", "Same  Title!", "--file", path)
        self.assertIn("Added view same-title-3", third.stdout.decode())
        self.assertEqual(third.stderr, b"")

    def test_slug_edge_cases(self):
        self.assertEqual(self.add_html("!!!"), "view")
        self.assertEqual(self.add_html("a" * 100), "a" * 64)
        self.assertEqual(self.add_html("a" * 100), "a" * 62 + "-2")

    def test_add_from_stdin(self):
        out = self.cli("add", "--title", "Piped", stdin=b"<p>piped</p>").stdout.decode()
        self.assertIn("Added view piped", out)
        _, body = self.request("/views/piped/index.html")
        self.assertEqual(body, b"<p>piped</p>")

    def test_empty_input_rejected(self):
        proc = self.cli("add", "--title", "Empty", stdin=b"  \n", check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(os.listdir(os.path.join(self.state, "views")), [])

    def test_invalid_ids_rejected(self):
        path = self.write(os.path.join(self.tmp, "in", "v.html"), "<p>x</p>")
        for bad in ("-x", "X", "a_b", "../x", "a/b", "", "a" * 65, ".tmp", "ab\n"):
            # --id=VALUE and `--` so argparse hands even "-x" to the validator.
            proc = self.cli("add", "--id=" + bad, "--title", "t", "--file", path, check=False)
            self.assertEqual(proc.returncode, 1, bad)
            self.assertIn("invalid", proc.stderr.decode(), bad)
            self.assertEqual(self.cli("rm", "--", bad, check=False).returncode, 1, bad)
        self.assertEqual(os.listdir(os.path.join(self.state, "views")), [])

    def test_title_and_description_limits(self):
        path = self.write(os.path.join(self.tmp, "in", "v.html"), "<p>x</p>")
        max_title, max_desc = CONTRACT_JSON["maxTitle"], CONTRACT_JSON["maxDescription"]
        self.assertEqual(self.cli("add", "--title", " ", "--file", path,
                                  check=False).returncode, 1)
        self.assertEqual(self.cli("add", "--title", "x" * (max_title + 1), "--file", path,
                                  check=False).returncode, 1)
        self.assertEqual(self.cli("add", "--title", "t", "--description", "x" * (max_desc + 1),
                                  "--file", path, check=False).returncode, 1)
        self.cli("add", "--title", "x" * max_title, "--description", "x" * max_desc,
                 "--file", path)

    def test_add_dir_copies_servable_files_only(self):
        src = os.path.join(self.tmp, "srcdir")
        shutil.rmtree(src, ignore_errors=True)
        self.write(os.path.join(src, "index.html"), "<img src='img/a.svg'>")
        self.write(os.path.join(src, "img", "a.svg"), "<svg/>")
        self.write(os.path.join(src, "data.bin"), "x")
        self.write(os.path.join(src, ".git", "config"), "x")
        self.write(os.path.join(src, ".env"), "x")
        self.write(os.path.join(src, "bad name.txt"), "x")
        deep = os.path.join(src, *["d"] * CONTRACT_JSON["maxDepth"])
        self.write(os.path.join(deep, "deep.txt"), "x")
        os.symlink(os.path.join(self.tmp, "secret.txt"), os.path.join(src, "leak.txt"))
        os.symlink(self.tmp, os.path.join(src, "linkdir"))
        proc = self.cli("add", "--title", "Dir view", "--dir", src)
        err = proc.stderr.decode()
        for expected in ("leak.txt (symlink)", "linkdir (symlink)", "bad name.txt",
                         ".git/ (name not servable)", ".env (name not servable)",
                         "(nested too deep)", "data.bin will not be served"):
            self.assertIn(expected, err)
        view_dir = os.path.join(self.state, "views", "dir-view")
        found = sorted(os.path.relpath(os.path.join(r, f), view_dir)
                       for r, _, files in os.walk(view_dir) for f in files)
        self.assertEqual(found, ["data.bin", "img/a.svg", "index.html", "meta.json"])
        resp, body = self.request("/views/dir-view/img/a.svg")
        self.assertEqual((resp.status, body), (200, b"<svg/>"))

    def test_add_dir_requires_index(self):
        src = os.path.join(self.tmp, "noindex")
        shutil.rmtree(src, ignore_errors=True)
        self.write(os.path.join(src, "page.html"), "x")
        proc = self.cli("add", "--title", "No index", "--dir", src, check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("index.html", proc.stderr.decode())
        # An index.html symlink does not count.
        os.symlink(os.path.join(src, "page.html"), os.path.join(src, "index.html"))
        self.assertEqual(self.cli("add", "--title", "No index", "--dir", src,
                                  check=False).returncode, 1)
        self.assertEqual(os.listdir(os.path.join(self.state, "views")), [])

    def test_add_dir_rejects_meta_json(self):
        src = os.path.join(self.tmp, "withmeta")
        shutil.rmtree(src, ignore_errors=True)
        self.write(os.path.join(src, "index.html"), "x")
        self.write(os.path.join(src, "meta.json"), "{}")
        proc = self.cli("add", "--title", "Meta", "--dir", src, check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("meta.json", proc.stderr.decode())

    def test_status(self):
        out = self.cli("status").stdout.decode()
        self.assertIn("server:    up", out)
        self.assertIn("key:       present", out)
        self.assertNotIn(self.key(), out)

    def test_status_ignores_proxy_environment(self):
        # The probe carries the key, so it must never go through a proxy.
        env = dict(self.env, HTTP_PROXY="http://127.0.0.1:9", http_proxy="http://127.0.0.1:9",
                   ALL_PROXY="http://127.0.0.1:9", all_proxy="http://127.0.0.1:9")
        env.pop("NO_PROXY", None)
        env.pop("no_proxy", None)
        self.assertIn("server:    up", self.cli("status", env=env).stdout.decode())


class StatusDownTest(unittest.TestCase):
    def test_status_reports_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = base_env(tmp, ENCLAVE_SHARED_VIEWS_PORT=str(free_port()))
            proc = subprocess.run([sys.executable, "-B", CLI, "status"], env=env,
                                  capture_output=True)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("DOWN", proc.stdout.decode())


class ContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="shared-views-contract-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_contract(self, **changes):
        data = dict(CONTRACT_JSON)
        data.update(changes)
        path = os.path.join(self.tmp, "contract.json")
        with open(path, "w") as f:
            json.dump(data, f)
        return path

    def run_exe(self, exe, *args, contract=None):
        env = base_env(os.path.join(self.tmp, "state"))
        if contract is not None:
            env["ENCLAVE_SHARED_VIEWS_CONTRACT"] = contract
        return subprocess.run([sys.executable, "-B", exe, *args], env=env,
                              input=b"<p>x</p>", capture_output=True)

    def test_loads_feature_contract(self):
        old = os.environ.get("ENCLAVE_SHARED_VIEWS_CONTRACT")
        os.environ["ENCLAVE_SHARED_VIEWS_CONTRACT"] = CONTRACT_FILE
        try:
            contract = common.load_contract()
        finally:
            if old is None:
                del os.environ["ENCLAVE_SHARED_VIEWS_CONTRACT"]
            else:
                os.environ["ENCLAVE_SHARED_VIEWS_CONTRACT"] = old
        self.assertEqual(contract.container_port, CONTRACT_JSON["containerPort"])
        self.assertEqual(contract.key_path, CONTRACT_JSON["keyPath"])
        self.assertEqual(contract.id_re.pattern, CONTRACT_JSON["idPattern"])
        self.assertEqual(contract.servable_extensions,
                         {"." + k for k in CONTRACT_JSON["contentTypes"]})
        self.assertEqual(contract.content_types, CONTRACT_JSON["contentTypes"])
        self.assertEqual(contract.max_views, CONTRACT_JSON["maxViews"])

    def test_load_reports_path(self):
        with self.assertRaisesRegex(common.ContractError, "cannot read contract .*missing"):
            common.Contract.load(os.path.join(self.tmp, "missing.json"))
        path = os.path.join(self.tmp, "broken.json")
        with open(path, "w") as f:
            f.write("{")
        with self.assertRaisesRegex(common.ContractError, "cannot read contract"):
            common.Contract.load(path)
        with self.assertRaisesRegex(common.ContractError, "invalid contract .*maxViews"):
            common.Contract.load(self.write_contract(maxViews=0))

    def test_id_max_matches_id_pattern(self):
        contract = common.Contract(CONTRACT_JSON)
        self.assertTrue(contract.id_ok("a" * common.ID_MAX))
        self.assertFalse(contract.id_ok("a" * (common.ID_MAX + 1)))

    def test_segment_rules(self):
        contract = common.Contract(CONTRACT_JSON)
        self.assertTrue(contract.segments_ok(["img", "a.svg"]))
        for bad in ([], [""], ["."], [".."], [".env"], ["a b"], ["a\n"], ["a/b"],
                    ["img", ""], ["a"] * (CONTRACT_JSON["maxDepth"] + 1)):
            self.assertFalse(contract.segments_ok(bad), bad)

    def test_invalid_contracts_rejected(self):
        html = "text/html; charset=utf-8"
        for changes in ({"maxDepth": "8"}, {"maxDepth": True}, {"maxDepth": 0},
                        {"maxViews": None}, {"containerPort": 0}, {"containerPort": 65536},
                        {"idPattern": "("}, {"keyPattern": ""}, {"segmentPattern": 5},
                        {"keyPath": "relative/key"}, {"contentTypes": {}},
                        {"contentTypes": []}, {"contentTypes": {"HTML": html}},
                        {"contentTypes": {".html": html}}, {"contentTypes": {"": html}},
                        {"contentTypes": {"html": ""}}, {"contentTypes": {"html": 1}},
                        {"contentTypes": {"html": "text/html\r\nX-Evil: 1"}},
                        {"contentTypes": {"html": "text/h\u00e9ml"}}):
            data = dict(CONTRACT_JSON)
            data.update(changes)
            with self.assertRaises(common.ContractError, msg=changes):
                common.Contract(data)
        with self.assertRaises(common.ContractError):
            common.Contract([CONTRACT_JSON])

    def test_read_key(self):
        contract = common.Contract(CONTRACT_JSON)
        paths = common.Paths(contract)
        paths.key_file = os.path.join(self.tmp, "key")
        self.assertIsNone(common.read_key(contract, paths))
        for content, expected in (("0123456789abcdef" * 2 + "\n", "0123456789abcdef" * 2),
                                  ("not-a-key", None), ("0123456789ABCDEF" * 2, None)):
            with open(paths.key_file, "w") as f:
                f.write(content)
            self.assertEqual(common.read_key(contract, paths), expected, content)
        with open(paths.key_file, "wb") as f:
            f.write(b"\xff" * 32)
        self.assertIsNone(common.read_key(contract, paths))

    def test_executables_fail_without_contract(self):
        missing = os.path.join(self.tmp, "missing.json")
        proc = self.run_exe(CLI, "ls", contract=missing)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("cannot read contract", proc.stderr.decode())
        proc = self.run_exe(SERVER, contract=missing)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("cannot read contract", proc.stderr.decode())

    def test_contract_drives_cli_limits(self):
        contract = self.write_contract(maxTitle=5)
        self.assertEqual(self.run_exe(CLI, "add", "--title", "abcdef", contract=contract).returncode, 1)
        self.assertEqual(self.run_exe(CLI, "add", "--title", "abcde", contract=contract).returncode, 0)

    def test_state_dir_from_key_path(self):
        contract = self.write_contract(keyPath=os.path.join(self.tmp, "elsewhere", "key"))
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1",
                   ENCLAVE_SHARED_VIEWS_CONTRACT=contract)
        env.pop("ENCLAVE_SHARED_VIEWS_DIR", None)
        proc = subprocess.run([sys.executable, "-B", SERVER, "--print-state-dir"], env=env,
                              capture_output=True)
        self.assertEqual(proc.stdout.decode().strip(), os.path.join(self.tmp, "elsewhere"))

    def test_spec_port_matches_contract(self):
        with open(os.path.join(FEATURE, "spec.yaml")) as f:
            spec = f.read()
        self.assertEqual(re.findall(r"^\s*- container: (\d+)\s*$", spec, re.M),
                         [str(CONTRACT_JSON["containerPort"])])
        open_url = re.search(r"^\s*openUrl: (.*)$", spec, re.M).group(1)
        # Enclave prints openUrl at session start; it must not be a link.
        self.assertNotIn("://", open_url)
        self.assertIn("{host_port}", open_url)


if __name__ == "__main__":
    unittest.main()
