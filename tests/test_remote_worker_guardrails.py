import base64
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import http_guard
import remote_worker


class _RecordingRedirectHandler(http.server.BaseHTTPRequestHandler):
    def _handle(self):
        server = self.server
        server.requests_log.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "x_api_key": self.headers.get("X-Api-Key"),
            }
        )

        if self.path == "/redirect-302":
            self.send_response(302)
            self.send_header("Location", "/leak")
            self.end_headers()
            return

        if self.path == "/redirect-307":
            self.send_response(307)
            self.send_header("Location", "/leak")
            self.end_headers()
            return

        if self.path == "/redirect-307-cross":
            port = server.server_port
            self.send_response(307)
            self.send_header("Location", f"http://localhost:{port}/leak")
            self.end_headers()
            return

        if self.path == "/redirect-307-same-ok":
            self.send_response(307)
            self.send_header("Location", "/ok")
            self.end_headers()
            return

        if self.path == "/leak":
            server.leak_hits += 1
            body = json.dumps({"leaked": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        body = json.dumps(
            {
                "ok": True,
                "path": self.path,
                "method": self.command,
                "echo_auth": self.headers.get("Authorization"),
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 0:
            self.rfile.read(length)
        self._handle()

    def log_message(self, format, *args):
        return


class TestHttpGuardUnits(unittest.TestCase):
    def test_load_hosts_and_may_reach_repo_allowlist(self):
        hosts_map = http_guard.load_hosts(REPO_ROOT / "hosts.json")
        self.assertIn("LANGSMITH_API_KEY", hosts_map)
        self.assertIn("AXIOM_API_TOKEN", hosts_map)
        self.assertIn("GITHUB_TOKEN", hosts_map)

        self.assertTrue(
            http_guard.may_reach(
                "LANGSMITH_API_KEY",
                "https://eu.api.smith.langchain.com/runs/query",
                hosts_map,
            )
        )
        self.assertFalse(
            http_guard.may_reach(
                "LANGSMITH_API_KEY",
                "https://attacker.example.com/collect",
                hosts_map,
            )
        )
        self.assertFalse(
            http_guard.may_reach(
                "AXIOM_API_TOKEN",
                "https://eu.api.smith.langchain.com/v1/datasets",
                hosts_map,
            )
        )
        self.assertFalse(
            http_guard.may_reach(
                "GITHUB_TOKEN",
                "file:///etc/passwd",
                hosts_map,
            )
        )

    def test_wildcard_subdomain_and_reject_star(self):
        hosts_map = {
            "SUB_KEY": ["*.example.com"],
            "BAD_STAR": ["*"],
        }
        self.assertTrue(
            http_guard.may_reach("SUB_KEY", "https://api.example.com/v1", hosts_map)
        )
        self.assertFalse(
            http_guard.may_reach("SUB_KEY", "https://example.com/v1", hosts_map)
        )
        self.assertFalse(
            http_guard.may_reach("BAD_STAR", "https://api.example.com/v1", hosts_map)
        )

    def test_mask_secrets_nested(self):
        secrets = {"API_KEY": "super-secret-value+1"}
        raw = {
            "header": "Bearer super-secret-value+1",
            "query": "k=super-secret-value%2B1",
            "items": ["ok", ("nested", "super-secret-value+1")],
        }
        masked = http_guard.mask_secrets(raw, secrets)
        serialized = json.dumps(masked)
        self.assertNotIn("super-secret-value+1", serialized)
        self.assertNotIn("super-secret-value%2B1", serialized)
        self.assertIn("[REDACTED:API_KEY]", serialized)


class TestRemoteWorkerGuardrailsServer(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _RecordingRedirectHandler
        )
        self.server.requests_log = []
        self.server.leak_hits = 0
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_no_redirect_handler_blocks_302_and_307_credential_forwarding(self):
        secret_val = "heldout-secret-token-999"
        for code, path in ((302, "/redirect-302"), (307, "/redirect-307")):
            with self.subTest(code=code, path=path):
                self.server.requests_log.clear()
                self.server.leak_hits = 0
                req = urllib.request.Request(
                    f"http://127.0.0.1:{self.port}{path}",
                    headers={"Authorization": f"Bearer {secret_val}"},
                    method="GET",
                )
                with self.assertRaises(http_guard.RedirectBlockedError) as ctx:
                    http_guard.safe_urlopen(
                        req,
                        hosts_map={"API_KEY": ["127.0.0.1"]},
                        secrets={"API_KEY": secret_val},
                    )
                try:
                    self.assertEqual(ctx.exception.code, code)
                    self.assertIsInstance(ctx.exception, urllib.error.HTTPError)
                finally:
                    ctx.exception.close()
                self.assertEqual(self.server.leak_hits, 0)
                self.assertEqual(len(self.server.requests_log), 1)
                self.assertEqual(self.server.requests_log[0]["path"], path)

    def test_cross_host_307_blocked_even_when_allow_redirects_true(self):
        secret_val = "heldout-cross-host-token"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/redirect-307-cross",
            headers={"Authorization": "Bearer {{API_KEY}}"},
            method="GET",
        )
        with self.assertRaises(http_guard.RedirectBlockedError) as ctx:
            http_guard.safe_urlopen(
                req,
                hosts_map={"API_KEY": ["127.0.0.1", "localhost"]},
                secrets={"API_KEY": secret_val},
                allow_redirects=True,
            )
        try:
            self.assertEqual(ctx.exception.code, 307)
        finally:
            ctx.exception.close()
        self.assertEqual(self.server.leak_hits, 0)

    def test_same_host_307_allowed_only_when_explicitly_enabled_and_pinned(self):
        secret_val = "heldout-same-host-token"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/redirect-307-same-ok",
            headers={"Authorization": "Bearer {{API_KEY}}"},
            method="GET",
        )
        with http_guard.safe_urlopen(
            req,
            hosts_map={"API_KEY": ["127.0.0.1"]},
            secrets={"API_KEY": secret_val},
            allow_redirects=True,
        ) as resp:
            self.assertEqual(resp.status, 200)
            payload = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["echo_auth"], f"Bearer {secret_val}")

    def test_held_out_http_dispatch_fixtures_block_redirects_and_mask_secrets(self):
        secret_val = "fixture-secret-abc123"
        fixtures = [
            {
                "name": "302-manual",
                "payload": {
                    "mode": "http",
                    "url": f"http://127.0.0.1:{self.port}/redirect-302",
                    "method": "GET",
                    "redirect": "manual",
                    "headers": {"Authorization": "Bearer {{API_KEY}}"},
                    "secrets": {"API_KEY": secret_val},
                    "hosts": {"API_KEY": ["127.0.0.1"]},
                },
                "expected_status": 302,
            },
            {
                "name": "307-default-no-follow",
                "payload": {
                    "mode": "http",
                    "url": f"http://127.0.0.1:{self.port}/redirect-307",
                    "method": "POST",
                    "headers": {"X-Api-Key": "{{API_KEY}}"},
                    "body": {"probe": "check"},
                    "secrets": {"API_KEY": secret_val},
                    "hosts": {"API_KEY": ["127.0.0.1"]},
                },
                "expected_status": 307,
            },
        ]

        for case in fixtures:
            with self.subTest(case=case["name"]):
                self.server.leak_hits = 0
                res = remote_worker.http_probe(case["payload"])
                self.assertEqual(res["status"], case["expected_status"])
                self.assertTrue(res["redirect_blocked"])
                self.assertEqual(self.server.leak_hits, 0)
                self.assertNotIn(secret_val, json.dumps(res))

    def test_held_out_http_probe_ok_masks_echoed_secret(self):
        secret_val = "fixture-echo-secret-456"
        payload = {
            "mode": "http",
            "url": f"http://127.0.0.1:{self.port}/ok",
            "method": "POST",
            "headers": {"Authorization": "Bearer {{API_KEY}}"},
            "body": {"hello": "world"},
            "secrets": {"API_KEY": secret_val},
            "hosts": {"API_KEY": ["127.0.0.1"]},
            "allowed_hosts": ["127.0.0.1"],
        }
        res = remote_worker.run_http_mode(payload)
        self.assertEqual(res["status"], 200)
        self.assertTrue(res["body"]["ok"])
        self.assertEqual(res["body"]["echo_auth"], "Bearer [REDACTED:API_KEY]")
        self.assertNotIn(secret_val, json.dumps(res))

    def test_held_out_disallowed_host_and_unpinned_host_rejected_before_network(self):
        disallowed_payload = {
            "mode": "http",
            "url": f"http://127.0.0.1:{self.port}/ok",
            "headers": {"Authorization": "Bearer {{LANGSMITH_API_KEY}}"},
            "secrets": {"LANGSMITH_API_KEY": "lsv2_pt_heldout_secret"},
        }
        with self.assertRaises(http_guard.SecretEgressError):
            remote_worker.run_http_mode(disallowed_payload)
        self.assertEqual(len(self.server.requests_log), 0)

        unpinned_payload = {
            "mode": "http",
            "url": f"http://127.0.0.1:{self.port}/ok",
            "allowed_hosts": ["eu.api.smith.langchain.com"],
        }
        with self.assertRaises(http_guard.SecretEgressError):
            remote_worker.http_probe(unpinned_payload)
        self.assertEqual(len(self.server.requests_log), 0)

    def test_held_out_mcp_sequence_blocks_disallowed_secret_host(self):
        mcp_payload = {
            "mode": "mcp_sequence",
            "url": f"http://127.0.0.1:{self.port}/mcp",
            "headers": {"Authorization": "Bearer {{AXIOM_API_TOKEN}}"},
            "secrets": {"AXIOM_API_TOKEN": "xaat-heldout-token-777"},
            "calls": [{"name": "status", "arguments": {}}],
        }
        with self.assertRaises(http_guard.SecretEgressError):
            remote_worker.run_mcp_sequence_mode(mcp_payload)
        self.assertEqual(len(self.server.requests_log), 0)

    def test_cli_main_masks_secrets_in_worker_output_json_on_error(self):
        secret_val = "cli-heldout-secret-888"
        payload = {
            "mode": "http",
            "url": f"http://127.0.0.1:{self.port}/ok?token={secret_val}",
            "secrets": {"LANGSMITH_API_KEY": secret_val},
        }
        b64_payload = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("utf-8")

        with tempfile.TemporaryDirectory() as tmpdir:
            old_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                with patch.object(sys, "argv", ["remote_worker.py", "--payload-b64", b64_payload]):
                    with patch("builtins.print"):
                        with self.assertRaises(SystemExit) as exit_ctx:
                            remote_worker.main()
                        self.assertEqual(exit_ctx.exception.code, 1)
                out_text = Path("worker_output.json").read_text(encoding="utf-8")
                out = json.loads(out_text)
                self.assertEqual(out["status"], "error")
                self.assertNotIn(secret_val, out_text)
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
