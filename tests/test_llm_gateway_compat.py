from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
GATEWAY = ROOT / "gateway.py"
EXAMPLE = ROOT / "config.example.json"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakePrimaryUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received_models: list[str] = []
    received_paths: list[str] = []

    def log_message(self, *args: object) -> None:
        pass

    def _send_json(self, payload: object) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/v1/models":
            self._send_json(
                {
                    "object": "list",
                    "data": [{"id": "deepseek-v4.1-flash", "object": "model"}],
                }
            )
            return
        if self.path == "/v1/model_catalog.json":
            self._send_json(
                {
                    "models": [
                        {
                            "slug": "deepseek-v4.1-flash",
                            "display_name": "DeepSeek V4.1 Flash",
                            "description": "Primary hosted",
                            "visibility": "list",
                            "base_instructions": "base",
                        }
                    ]
                }
            )
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(length) or b"{}")
        self.received_paths.append(self.path)
        self.received_models.append(str(body.get("model") or ""))
        self._send_json(
            {
                "id": "resp_primary",
                "object": "response",
                "status": "completed",
                "model": body.get("model"),
                "output": [],
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "total_tokens": 15,
                },
            }
        )


class _FakeSecondaryUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received_models: list[str] = []
    received_auth: list[str] = []

    def log_message(self, *args: object) -> None:
        pass

    def _send_json(self, payload: object) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/v1/codex/models":
            self._send_json(
                {
                    "models": [
                        {
                            "slug": "legacy/deepseek-v4.1-flash",
                            "display_name": "DeepSeek V4.1 Flash (secondary)",
                            "description": "via secondary",
                            "visibility": "list",
                        },
                        {
                            "slug": "group/deepseek-v4-1-flash",
                            "display_name": "routing group",
                            "visibility": "list",
                        },
                    ]
                }
            )
            return
        if self.path == "/v1/models":
            self._send_json(
                {
                    "object": "list",
                    "data": [
                        {
                            "id": "legacy/deepseek-v4.1-flash",
                            "object": "model",
                        }
                    ],
                }
            )
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(length) or b"{}")
        self.received_models.append(str(body.get("model") or ""))
        self.received_auth.append(self.headers.get("Authorization", ""))
        self._send_json(
            {
                "id": "resp_secondary",
                "object": "response",
                "status": "completed",
                "model": body.get("model"),
                "upstream": "secondary",
                "output": [],
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "total_tokens": 15,
                },
            }
        )


class ProviderCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        _FakePrimaryUpstream.received_models.clear()
        _FakePrimaryUpstream.received_paths.clear()
        _FakeSecondaryUpstream.received_models.clear()
        _FakeSecondaryUpstream.received_auth.clear()

        self.primary = ThreadingHTTPServer(
            ("127.0.0.1", 0), _FakePrimaryUpstream
        )
        self.primary.daemon_threads = True
        threading.Thread(
            target=self.primary.serve_forever, daemon=True
        ).start()
        self.addCleanup(self.primary.server_close)
        self.addCleanup(self.primary.shutdown)

        self.secondary = ThreadingHTTPServer(
            ("127.0.0.1", 0), _FakeSecondaryUpstream
        )
        self.secondary.daemon_threads = True
        threading.Thread(
            target=self.secondary.serve_forever, daemon=True
        ).start()
        self.addCleanup(self.secondary.server_close)
        self.addCleanup(self.secondary.shutdown)

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.port = _free_port()
        primary_port = self.primary.server_address[1]
        secondary_port = self.secondary.server_address[1]
        config = {
            "listen": {"host": "127.0.0.1", "port": self.port},
            "codex_catalog_path": str(root / "models.llm.json"),
            "default_model": "primary/deepseek-v4.1-flash",
            "default_provider": "primary",
            "hide_legacy_model_names": True,
            "excluded_models": [],
            "providers": [
                {
                    "id": "primary",
                    "display_name": "Primary",
                    "type": "http",
                    "prefix": "primary/",
                    "strip_prefix": True,
                    "base_url": f"http://127.0.0.1:{primary_port}/v1",
                    "catalog_url": (
                        f"http://127.0.0.1:{primary_port}/v1/model_catalog.json"
                    ),
                    "models_url": f"http://127.0.0.1:{primary_port}/v1/models",
                }
            ],
            "extra_upstreams": [
                {
                    "name": "secondary",
                    "base_url": f"http://127.0.0.1:{secondary_port}/v1",
                    "bearer_token": "secret-secondary-token",
                    "model_prefixes": ["legacy/"],
                    "model_prefix_aliases": {"secondary/": "legacy/"},
                    "catalog_url": (
                        f"http://127.0.0.1:{secondary_port}/v1/codex/models"
                    ),
                }
            ],
            "stats": {
                "enabled": True,
                "db_path": str(root / "usage.db"),
                "retention_days": 90,
            },
        }
        config_path = root / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, str(GATEWAY), "--config", str(config_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._stop_gateway)
        self._wait_ready()

    def _stop_gateway(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def _wait_ready(self) -> None:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", self.port, timeout=1
                )
                conn.request("GET", "/health")
                conn.getresponse().read()
                conn.close()
                return
            except OSError:
                time.sleep(0.05)
        self.fail("gateway did not start")

    def _get_json(self, path: str) -> dict:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path)
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        return data

    def _post_responses(self, model: str) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(
            "POST",
            "/v1/responses",
            body=json.dumps({"model": model, "input": "hi"}),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        body = resp.read()
        status = resp.status
        conn.close()
        return status, json.loads(body)

    def test_catalog_and_models_namespaced_with_legacy_extra_upstream(self):
        catalog = self._get_json("/v1/model_catalog.json")
        by_slug = {item["slug"]: item for item in catalog["models"]}
        self.assertIn("primary/deepseek-v4.1-flash", by_slug)
        self.assertEqual(
            by_slug["primary/deepseek-v4.1-flash"]["visibility"], "list"
        )
        self.assertTrue(
            by_slug["primary/deepseek-v4.1-flash"]["display_name"].startswith(
                "Primary · "
            )
        )
        self.assertIn("secondary/deepseek-v4.1-flash", by_slug)
        self.assertEqual(
            by_slug["secondary/deepseek-v4.1-flash"]["visibility"], "list"
        )
        self.assertTrue(
            by_slug["secondary/deepseek-v4.1-flash"]["display_name"].startswith(
                "Secondary · "
            )
        )
        self.assertEqual(
            by_slug["legacy/deepseek-v4.1-flash"]["visibility"],
            "hide",
        )
        self.assertNotIn("group/deepseek-v4-1-flash", by_slug)
        self.assertNotIn("deepseek-v4.1-flash", by_slug)

        models = self._get_json("/v1/models")
        ids = {item["id"] for item in models["data"]}
        self.assertTrue(
            {
                "primary/deepseek-v4.1-flash",
                "secondary/deepseek-v4.1-flash",
            }.issubset(ids)
        )
        self.assertNotIn("legacy/deepseek-v4.1-flash", ids)

    def test_routes_namespaces_and_default_provider(self):
        status, body = self._post_responses("secondary/deepseek-v4.1-flash")
        self.assertEqual(status, 200)
        self.assertEqual(body["upstream"], "secondary")
        self.assertEqual(
            _FakeSecondaryUpstream.received_models[-1],
            "legacy/deepseek-v4.1-flash",
        )
        self.assertEqual(
            _FakeSecondaryUpstream.received_auth[-1],
            "Bearer secret-secondary-token",
        )

        status, body = self._post_responses("legacy/deepseek-v4.1-flash")
        self.assertEqual(status, 200)
        self.assertEqual(body["upstream"], "secondary")

        status, _ = self._post_responses("primary/deepseek-v4.1-flash")
        self.assertEqual(status, 200)
        self.assertEqual(_FakePrimaryUpstream.received_models[-1], "deepseek-v4.1-flash")

        status, _ = self._post_responses("deepseek-v4.1-flash")
        self.assertEqual(status, 200)
        self.assertEqual(_FakePrimaryUpstream.received_models[-1], "deepseek-v4.1-flash")

        status, body = self._post_responses("unknown/model")
        self.assertEqual(status, 404)
        self.assertIn("no provider matched", body["error"]["message"])


if __name__ == "__main__":
    unittest.main()
