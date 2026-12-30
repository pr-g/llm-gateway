from __future__ import annotations

import calendar
import copy
import datetime
import http.client
import io
import json
import logging
import os
import random
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
SERVICE_DIR = ROOT
GATEWAY = SERVICE_DIR / "gateway.py"
EXAMPLE = SERVICE_DIR / "config.example.json"
STREAM_DELAY = 0.4

sys.path.insert(0, str(SERVICE_DIR))
from llm_gateway import catalog as gw_catalog  # noqa: E402
from llm_gateway.api import admin as gw_admin  # noqa: E402
from llm_gateway import config as gw_config  # noqa: E402
from llm_gateway import model_sources as gw_model_sources  # noqa: E402
from llm_gateway import pricing as gw_pricing  # noqa: E402
from llm_gateway import pricing_sync as gw_pricing_sync  # noqa: E402
from llm_gateway import protocols as gw_protocols  # noqa: E402
from llm_gateway import proxy as gw_proxy  # noqa: E402
from llm_gateway import providers as gw_providers  # noqa: E402
from llm_gateway import routing as gw_routing  # noqa: E402
from llm_gateway import runtime as gw_runtime  # noqa: E402
from llm_gateway import server as gw_server  # noqa: E402
from llm_gateway import stats as gw_stats  # noqa: E402
from llm_gateway.stats import payloads as gw_payloads  # noqa: E402

# Keep the regular suite offline; remote pricing tests opt in explicitly.
os.environ["LLM_GATEWAY_PRICING_REMOTE"] = "0"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _ChunkResponse:
    def __init__(self, chunks: list[bytes]):
        self.chunks = list(chunks)

    def read1(self, _size: int = 65536) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""


def _sse_payloads(data: bytes) -> list[dict]:
    events: list[dict] = []
    for line in data.decode("utf-8").splitlines():
        if not line.startswith("data:"):
            continue
        text = line[5:].strip()
        if text:
            events.append(json.loads(text))
    return events


class _PrimaryUpstream(BaseHTTPRequestHandler):
    """Fake upstream: streams an immediate event then a delayed completion."""

    protocol_version = "HTTP/1.1"
    received_models: list[str] = []
    received_auth: list[str] = []
    received_paths: list[str] = []
    received_bodies: list[dict] = []
    received_model_requests: list[str] = []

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
            self.received_model_requests.append(self.path)
            self._send_json(
                {
                    "object": "list",
                    "data": [
                        {"id": "deepseek-v4.1-flash", "object": "model"},
                    ],
                }
            )
            return
        if self.path == "/v1/model_catalog.json":
            self.received_model_requests.append(self.path)
            self._send_json(
                {
                    "models": [
                        {
                            "slug": "deepseek-v4.1-flash",
                            "display_name": "DeepSeek V4.1 Flash",
                            "description": "DeepSeek",
                            "visibility": "list",
                            "base_instructions": "base",
                        }
                    ]
                }
            )
            return
        self.send_response(404)
        self.end_headers()

    def _write_chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {}
        self.received_paths.append(self.path)
        self.received_models.append(str(body.get("model") or ""))
        self.received_auth.append(self.headers.get("Authorization", ""))
        self.received_bodies.append(body)

        usage = {
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 20},
            "output_tokens": 30,
            "output_tokens_details": {"reasoning_tokens": 10},
            "total_tokens": 130,
        }
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self._write_chunk(
                b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_1"}}\n\n'
            )
            time.sleep(STREAM_DELAY)
            completed = {
                "type": "response.completed",
                "response": {"id": "resp_1", "usage": usage},
            }
            self._write_chunk(
                f"event: response.completed\ndata: {json.dumps(completed)}\n\n".encode()
            )
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            self.close_connection = True
            return

        self._send_json(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "model": body.get("model"),
                "output": [],
                "usage": usage,
            }
        )


class _DeepSeekUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received_headers: list[dict[str, str]] = []
    received_bodies: list[dict] = []
    received_paths: list[str] = []

    def log_message(self, *args: object) -> None:
        pass

    def _send_json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/models", "/v1/models"):
            self._send_json(
                {
                    "object": "list",
                    "data": [
                        {
                            "id": "deepseek-chat",
                            "object": "model",
                            "owned_by": "deepseek",
                            "name": "DeepSeek-Chat",
                            "context_window": 1048576,
                            "input_modalities": ["text", "image"],
                            "effort": {
                                "supported_levels": ["low", "high", "max"],
                                "default_level": "high",
                            },
                        },
                        {"id": "deepseek-reasoner", "object": "model"},
                    ],
                }
            )
            return
        self.send_response(404)
        self.end_headers()

    def _write_chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {}
        self.received_paths.append(self.path)
        self.received_bodies.append(body)
        self.received_headers.append(dict(self.headers.items()))

        if self.path == "/chat/completions":
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self._write_chunk(
                    b'data: {"id":"cmpl_1","created":1700000000,"choices":[{"index":0,"delta":{"reasoning_content":"think"}}]}\n\n'
                )
                time.sleep(STREAM_DELAY)
                self._write_chunk(
                    b'data: {"id":"cmpl_1","created":1700000000,"choices":[{"index":0,"delta":{"content":"hello"}}]}\n\n'
                )
                self._write_chunk(
                    b'data: {"id":"cmpl_1","created":1700000000,"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":20,"total_tokens":120,"prompt_tokens_details":{"cached_tokens":40}}}\n\n'
                )
                self._write_chunk(b"data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                self.close_connection = True
                return

            self._send_json(
                {
                    "id": "cmpl_1",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": body.get("model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hello"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 20,
                        "total_tokens": 120,
                        "prompt_tokens_details": {"cached_tokens": 40},
                    },
                }
            )
            return

        if self.path == "/anthropic/v1/messages":
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()

                def emit(event: dict) -> None:
                    data = (
                        f"event: {event['type']}\n"
                        f"data: {json.dumps(event)}\n\n"
                    ).encode("utf-8")
                    self._write_chunk(data)

                emit(
                    {
                        "type": "message_start",
                        "message": {
                            "id": "msg_stream_1",
                            "type": "message",
                            "role": "assistant",
                            "content": [],
                            "usage": {"input_tokens": 60, "output_tokens": 0},
                        },
                    }
                )
                emit(
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""},
                    }
                )
                emit(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "hi"},
                    }
                )
                emit({"type": "content_block_stop", "index": 0})
                emit(
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn"},
                        "usage": {"output_tokens": 5},
                    }
                )
                emit({"type": "message_stop"})
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                self.close_connection = True
                return
            self._send_json(
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "hi"}],
                    "usage": {
                        "input_tokens": 60,
                        "output_tokens": 15,
                        "cache_read_input_tokens": 20,
                        "cache_creation_input_tokens": 5,
                    },
                }
            )
            return

        self._send_json({"error": "not found"}, status=404)


class _SecondaryCatalogUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        payload = {
            "models": [
                {
                    "slug": "legacy/deepseek-v4.1-flash",
                    "display_name": "DeepSeek V4.1 Flash (secondary)",
                    "description": "via secondary",
                    "visibility": "list",
                    "base_instructions": "base",
                },
                {
                    "slug": "legacy/MiniMax-M2.7",
                    "display_name": "MiniMax M2.7 (secondary)",
                    "description": "via secondary",
                    "visibility": "list",
                }
            ]
        }
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True


class _RunningGateway:
    def __init__(
        self,
        config: dict,
        env_extra: dict[str, str] | None = None,
    ):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        config = json.loads(json.dumps(config))
        config.setdefault("stats", {})
        config["stats"].setdefault("db_path", str(self.root / "usage.db"))
        self.config_path = self.root / "config.json"
        self.config_path.write_text(
            json.dumps(config, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.port = int(config["listen"]["port"])
        env = os.environ.copy()
        env.update(env_extra or {})
        self.proc = subprocess.Popen(
            [sys.executable, str(GATEWAY), "--config", str(self.config_path)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._wait_ready()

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
        self.close()
        raise RuntimeError("gateway did not start")

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.temporary.cleanup()

    def get(
        self, path: str, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
        conn.close()
        return status, headers, body

    def get_json(
        self, path: str, retries: int = 20
    ) -> tuple[int, dict]:
        last_body: bytes = b"{}"
        for _ in range(retries):
            status, _, body = self.get(path)
            last_body = body
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                payload = {}
            if status == 200 and payload.get("total_requests", 0) > 0:
                return status, payload
            time.sleep(0.05)
        return status, json.loads(last_body.decode("utf-8") or "{}")

    def post(
        self,
        path: str,
        payload: dict,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        request_headers = {"Content-Type": "application/json"}
        request_headers.update(headers or {})
        conn.request(
            "POST",
            path,
            body=json.dumps(payload).encode("utf-8"),
            headers=request_headers,
        )
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
        conn.close()
        return status, resp_headers, body


class ConfigAndCatalogTests(unittest.TestCase):
    def test_example_config_valid(self):
        data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        provider_ids = {p["id"] for p in data["providers"]}
        self.assertEqual(provider_ids, {"deepseek"})
        self.assertEqual(data["language"], "en")
        self.assertEqual(data["stats"]["retention_days"], 180)
        pricing_models = data["stats"]["pricing"]["models"]
        self.assertIn("deepseek-v4.1-flash", pricing_models)
        self.assertIn("deepseek-flash", pricing_models)
        self.assertTrue(
            all("/" not in key for key in pricing_models)
        )
        self.assertEqual(
            data["stats"]["pricing"]["adapters"]["deepseek-*"]["type"],
            "deepseek_weekday_peak",
        )
        self.assertEqual(len(data["stats"]["quota"]["rules"]), 1)
        self.assertEqual(
            data["stats"]["quota"]["rules"][0]["id"],
            "global-token-cap",
        )
        self.assertNotIn("daily", data["stats"]["quota"]["rules"][0])
        self.assertEqual(
            data["stats"]["quota"]["rules"][0]["monthly"],
            {"tokens": 4000000000},
        )
        self.assertEqual(data["logging"]["backup_count"], 5)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = json.loads(EXAMPLE.read_text(encoding="utf-8"))
            cfg["stats"]["enabled"] = False
            cfg["stats"]["db_path"] = str(Path(tmp) / "usage.db")
            config_path = Path(tmp) / "config.json"
            config_path.write_text(json.dumps(cfg), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(GATEWAY),
                    "--config",
                    str(config_path),
                    "--check",
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            checked = json.loads(result.stdout)
            self.assertEqual(checked["listen"], "127.0.0.1:8787")
            self.assertEqual(checked["language"], "en")
            self.assertEqual(checked["quota_rules"], 1)
            self.assertEqual(checked["providers"], [])

    def test_ui_language_config_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = json.loads(EXAMPLE.read_text(encoding="utf-8"))
            base["stats"]["enabled"] = False
            base["stats"]["db_path"] = str(Path(tmp) / "usage.db")
            base["access"]["token_store_path"] = str(
                Path(tmp) / "access-tokens.json"
            )
            cases = (
                (None, "en"),
                ("zh", "zh"),
                ("zh-CN", "zh"),
                ("en-US", "en"),
            )
            for index, (raw, expected) in enumerate(cases):
                cfg = json.loads(json.dumps(base))
                if raw is None:
                    cfg.pop("language", None)
                else:
                    cfg["language"] = raw
                path = Path(tmp) / f"config-{index}.json"
                path.write_text(json.dumps(cfg), encoding="utf-8")
                self.assertEqual(
                    gw_config.Config(path).ui_language, expected
                )

    def test_stats_records_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = json.loads(EXAMPLE.read_text(encoding="utf-8"))
            base["stats"]["enabled"] = False
            base["stats"]["db_path"] = str(Path(tmp) / "usage.db")
            base["stats"]["records"] = {
                "enabled": False,
                "retention_days": 7,
                "max_bytes": 4096,
                "max_rows": 42,
                "max_total_bytes": 123456,
            }
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(base), encoding="utf-8")
            config = gw_config.Config(path)
            self.assertFalse(config.stats_record_content)
            self.assertEqual(config.stats_content_retention_days, 7)
            self.assertEqual(config.stats_content_max_bytes, 4096)
            self.assertEqual(config.stats_content_max_rows, 42)
            self.assertEqual(config.stats_content_max_total_bytes, 123456)

            base["stats"].pop("records")
            base["stats"]["record_content"] = False
            base["stats"]["content_retention_days"] = 3
            path.write_text(json.dumps(base), encoding="utf-8")
            legacy = gw_config.Config(path)
            self.assertFalse(legacy.stats_record_content)
            self.assertEqual(legacy.stats_content_retention_days, 3)
            self.assertEqual(legacy.stats_content_max_bytes, 2 * 1024 * 1024)
            self.assertEqual(legacy.stats_content_max_rows, 2000)
            self.assertEqual(
                legacy.stats_content_max_total_bytes,
                5 * 1024 * 1024 * 1024,
            )

    def test_legacy_models_endpoint_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = json.loads(EXAMPLE.read_text(encoding="utf-8"))
            base["stats"]["enabled"] = False
            base["stats"]["db_path"] = str(Path(tmp) / "usage.db")
            base["providers"] = [
                {
                    "id": "legacy",
                    "base_url": "https://example.test",
                    "endpoints": {
                        "models": "https://example.test/models",
                    },
                }
            ]
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(base), encoding="utf-8")

            with self.assertLogs("llm-gateway", level="WARNING") as logs:
                gw_config.Config(path)
            self.assertIn("legacy endpoints.models", "\n".join(logs.output))

            base["providers"][0]["models_url"] = (
                "https://example.test/v2/models"
            )
            path.write_text(json.dumps(base), encoding="utf-8")
            with self.assertLogs("llm-gateway", level="WARNING") as logs:
                gw_config.Config(path)
            self.assertIn("takes precedence", "\n".join(logs.output))

            base["providers"][0]["models_url"] = (
                "https://example.test/models"
            )
            path.write_text(json.dumps(base), encoding="utf-8")
            with self.assertLogs("llm-gateway", level="WARNING") as logs:
                gw_config.Config(path)
            self.assertIn("duplicates models_url", "\n".join(logs.output))

    def test_self_service_access_token_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = json.loads(EXAMPLE.read_text(encoding="utf-8"))
            cfg["stats"]["db_path"] = str(Path(tmp) / "usage.db")
            cfg["access"]["allowed_ips"] = ["127.0.0.0/8"]
            config_path = Path(tmp) / "config.json"
            config_path.write_text(json.dumps(cfg), encoding="utf-8")
            config = gw_config.Config(config_path)
            issued = config.apply_access_token("bob")
            self.assertEqual(issued["label"], "bob")
            self.assertRegex(issued["id"], r"^[0-9a-f]{16}$")
            self.assertEqual(
                config.match_access_token(issued["token"]), "bob"
            )
            history = config.list_access_tokens()
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["id"], issued["id"])
            self.assertEqual(history[0]["label"], "bob")
            self.assertEqual(history[0]["status"], "active")
            self.assertNotIn("token_sha256", json.dumps(history))
            store_path = Path(tmp) / "access-tokens.json"
            self.assertTrue(store_path.is_file())
            stored = store_path.read_text(encoding="utf-8")
            self.assertNotIn(issued["token"], stored)
            self.assertIn("token_sha256", stored)
            self.assertEqual(store_path.stat().st_mode & 0o777, 0o600)

            reloaded = gw_config.Config(config_path)
            self.assertEqual(
                reloaded.match_access_token(issued["token"]), "bob"
            )
            self.assertIsNone(reloaded.match_access_token("wrong-token"))
            revoked = reloaded.revoke_access_token(issued["id"])
            self.assertEqual(revoked["status"], "revoked")
            self.assertTrue(revoked["revoked_at"])
            self.assertIsNone(reloaded.match_access_token(issued["token"]))
            self.assertTrue(reloaded.has_access_tokens())
            self.assertEqual(
                reloaded.list_access_tokens()[0]["status"], "revoked"
            )
            again = reloaded.revoke_access_token(issued["id"])
            self.assertEqual(again["revoked_at"], revoked["revoked_at"])
            with self.assertRaises(ValueError):
                reloaded.revoke_access_token("bad")
            with self.assertRaises(LookupError):
                reloaded.revoke_access_token("0" * 16)

            after_revoke = gw_config.Config(config_path)
            self.assertIsNone(
                after_revoke.match_access_token(issued["token"])
            )
            self.assertTrue(after_revoke.has_access_tokens())
            self.assertEqual(
                after_revoke.list_access_tokens()[0]["status"], "revoked"
            )
            with self.assertRaises(ValueError):
                reloaded.apply_access_token("")
            with self.assertRaises(ValueError):
                reloaded.apply_access_token("local")

            replacement = after_revoke.apply_access_token("bob")
            self.assertNotEqual(replacement["id"], issued["id"])
            self.assertEqual(
                after_revoke.match_access_token(replacement["token"]), "bob"
            )
            statuses = {
                item["id"]: item["status"]
                for item in after_revoke.list_access_tokens()
            }
            self.assertEqual(statuses[issued["id"]], "revoked")
            self.assertEqual(statuses[replacement["id"]], "active")

            cfg["access"]["apply_enabled"] = False
            disabled_path = Path(tmp) / "config-disabled.json"
            disabled_path.write_text(json.dumps(cfg), encoding="utf-8")
            disabled = gw_config.Config(disabled_path)
            self.assertFalse(disabled.access_apply_enabled)

    def test_models_endpoint_hides_legacy_aliases(self):
        secondary = ThreadingHTTPServer(
            ("127.0.0.1", 0), _SecondaryCatalogUpstream
        )
        secondary.daemon_threads = True
        threading.Thread(target=secondary.serve_forever, daemon=True).start()
        self.addCleanup(secondary.server_close)
        self.addCleanup(secondary.shutdown)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            port = secondary.server_address[1]
            config = {
                "listen": {"host": "127.0.0.1", "port": _free_port()},
                "codex_catalog_path": str(root / "models.llm.json"),
                "hide_legacy_model_names": True,
                "excluded_models": ["MiniMax-M2.7"],
                "providers": [
                    {
                        "id": "secondary",
                        "display_name": "Secondary",
                        "type": "http",
                        "prefix": "secondary/",
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "model_prefixes": ["legacy/"],
                        "model_prefix_aliases": {
                            "secondary/": "legacy/"
                        },
                        "catalog_url": (
                            f"http://127.0.0.1:{port}/v1/codex/models"
                        ),
                    }
                ],
                "stats": {"enabled": False},
            }
            gateway = _RunningGateway(config)
            self.addCleanup(gateway.close)

            status, _, body = gateway.get("/v1/models")
            self.assertEqual(status, 200)
            ids = {
                item["id"] for item in json.loads(body)["data"]
            }
            self.assertIn("secondary/deepseek-v4.1-flash", ids)
            self.assertNotIn("legacy/deepseek-v4.1-flash", ids)
            self.assertNotIn("secondary/MiniMax-M2.7", ids)
            self.assertNotIn("legacy/MiniMax-M2.7", ids)

            status, _, body = gateway.get("/v1/model_catalog.json")
            self.assertEqual(status, 200)
            by_slug = {
                item["slug"]: item
                for item in json.loads(body)["models"]
            }
            self.assertEqual(
                by_slug["secondary/deepseek-v4.1-flash"]["visibility"],
                "list",
            )
            self.assertEqual(
                by_slug["legacy/deepseek-v4.1-flash"]["visibility"],
                "hide",
            )
            self.assertNotIn("secondary/MiniMax-M2.7", by_slug)
            self.assertNotIn("legacy/MiniMax-M2.7", by_slug)

    def test_sync_models_merges_providers(self):
        primary = ThreadingHTTPServer(("127.0.0.1", 0), _PrimaryUpstream)
        primary.daemon_threads = True
        threading.Thread(target=primary.serve_forever, daemon=True).start()
        self.addCleanup(primary.server_close)
        self.addCleanup(primary.shutdown)

        deepseek = ThreadingHTTPServer(("127.0.0.1", 0), _DeepSeekUpstream)
        deepseek.daemon_threads = True
        threading.Thread(target=deepseek.serve_forever, daemon=True).start()
        self.addCleanup(deepseek.server_close)
        self.addCleanup(deepseek.shutdown)

        secondary = ThreadingHTTPServer(
            ("127.0.0.1", 0), _SecondaryCatalogUpstream
        )
        secondary.daemon_threads = True
        threading.Thread(target=secondary.serve_forever, daemon=True).start()
        self.addCleanup(secondary.server_close)
        self.addCleanup(secondary.shutdown)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_catalog = root / "models.llm.json"
            config_path = root / "config.json"
            primary_port = primary.server_address[1]
            ds_port = deepseek.server_address[1]
            secondary_port = secondary.server_address[1]
            config = {
                "listen": {"host": "127.0.0.1", "port": _free_port()},
                "codex_catalog_path": str(codex_catalog),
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
                            f"http://127.0.0.1:{primary_port}"
                            "/v1/model_catalog.json"
                        ),
                        "models_url": (
                            f"http://127.0.0.1:{primary_port}/v1/models"
                        ),
                    },
                    {
                        "id": "secondary",
                        "display_name": "Secondary",
                        "type": "http",
                        "prefix": "secondary/",
                        "base_url": f"http://127.0.0.1:{secondary_port}/v1",
                        "model_prefixes": ["legacy/"],
                        "model_prefix_aliases": {"secondary/": "legacy/"},
                        "catalog_url": (
                            f"http://127.0.0.1:{secondary_port}/v1/codex/models"
                        ),
                    },
                    {
                        "id": "deepseek",
                        "display_name": "DeepSeek",
                        "type": "http",
                        "prefix": "deepseek/",
                        "strip_prefix": True,
                        "api_key_env": "TEST_DS_KEY",
                        "base_url": f"http://127.0.0.1:{ds_port}",
                        "models": [{"id": "deepseek-chat"}],
                    }
                ],
                "stats": {
                    "enabled": False,
                    "db_path": str(root / "usage.db"),
                },
            }
            config_path.write_text(json.dumps(config), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(GATEWAY),
                    "--config",
                    str(config_path),
                    "--sync-models",
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)
            models = set(output["models"])
            self.assertTrue(
                {
                    "primary/deepseek-v4.1-flash",
                    "secondary/deepseek-v4.1-flash",
                    "deepseek/deepseek-chat",
                    "deepseek/deepseek-reasoner",
                }.issubset(models),
                models,
            )
            self.assertNotIn(
                "legacy/deepseek-v4.1-flash", models
            )
            disk = json.loads(codex_catalog.read_text(encoding="utf-8"))
            disk_slugs = {m["slug"] for m in disk["models"]}
            self.assertTrue(
                {
                    "primary/deepseek-v4.1-flash",
                    "secondary/deepseek-v4.1-flash",
                    "deepseek/deepseek-chat",
                    "deepseek/deepseek-reasoner",
                }.issubset(disk_slugs)
            )

    def test_sync_models_cli_refreshes_running_gateway(self):
        primary = ThreadingHTTPServer(("127.0.0.1", 0), _PrimaryUpstream)
        primary.daemon_threads = True
        threading.Thread(target=primary.serve_forever, daemon=True).start()
        self.addCleanup(primary.server_close)
        self.addCleanup(primary.shutdown)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            port = _free_port()
            config = {
                "listen": {"host": "127.0.0.1", "port": port},
                "access": {
                    "user_tokens": [
                        {"label": "local", "token": "local-access-token"},
                    ],
                },
                "codex_catalog_path": str(root / "models.llm.json"),
                "providers": [
                    {
                        "id": "primary",
                        "prefix": "primary/",
                        "base_url": (
                            f"http://127.0.0.1:{primary.server_address[1]}/v1"
                        ),
                        "catalog_url": (
                            f"http://127.0.0.1:{primary.server_address[1]}"
                            "/v1/model_catalog.json"
                        ),
                    }
                ],
                "stats": {"enabled": False},
            }
            gateway = _RunningGateway(config)
            self.addCleanup(gateway.close)
            result = subprocess.run(
                [
                    sys.executable,
                    str(GATEWAY),
                    "--config",
                    str(gateway.config_path),
                    "--sync-models",
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual(output["count"], len(output["models"]))
            self.assertIn("primary/deepseek-v4.1-flash", output["models"])
            self.assertNotIn("codex_catalog_path", output)


class UsageStatsUnitTests(unittest.TestCase):
    def test_period_comparison_and_extended_timeseries(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(
                Path(tmp) / "usage.db",
                pricing=gw_stats.PricingTable({"models": {}}),
                enabled=True,
            )
            self.addCleanup(store.close)

            def record(
                ts: float,
                status: int,
                duration_ms: int,
                ttft_ms: int,
                input_tokens: int,
                uncached_tokens: int,
                cache_read_tokens: int,
                output_tokens: int,
            ) -> None:
                store.record(
                    provider="deepseek",
                    canonical_model="deepseek/deepseek-chat",
                    upstream_model="deepseek-chat",
                    route="/v1/responses",
                    client="codex",
                    status=status,
                    duration_ms=duration_ms,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=input_tokens,
                        uncached_input_tokens=uncached_tokens,
                        cache_read_tokens=cache_read_tokens,
                        output_tokens=output_tokens,
                        total_tokens=input_tokens + output_tokens,
                        ttft_ms=ttft_ms,
                    ),
                    ts=ts,
                )

            now = time.time()
            record(now, 200, 500, 100, 100, 80, 20, 40)
            record(now, 500, 300, 50, 20, 20, 0, 10)
            record(now - 86400, 200, 200, 40, 10, 10, 0, 5)
            store.flush()

            summary = store.query_summary("today")
            self.assertTrue(summary["previous"]["available"])
            self.assertEqual(summary["previous"]["total_requests"], 1)
            self.assertEqual(summary["previous"]["total_tokens"], 15)
            self.assertEqual(summary["previous"]["avg_duration_ms"], 200)
            self.assertEqual(summary["previous"]["avg_ttft_ms"], 40)
            self.assertTrue(
                store.query_summary("90d")["previous"]["available"]
            )
            self.assertFalse(
                store.query_summary("180d")["previous"]["available"]
            )

            duration = store.query_timeseries(
                "today", "day", "duration", "model"
            )
            self.assertEqual(duration["metric"], "duration")
            self.assertEqual(duration["totals"], [400])
            self.assertEqual(duration["overall"], 400)
            self.assertEqual(duration["series"][0]["total"], 400)

            ttft = store.query_timeseries(
                "today", "day", "ttft", "model"
            )
            self.assertEqual(ttft["totals"], [75])
            self.assertEqual(ttft["overall"], 75)

            success = store.query_timeseries(
                "today", "day", "success_rate", "model"
            )
            self.assertEqual(success["totals"], [50])
            self.assertEqual(success["overall"], 50)

            cache = store.query_timeseries(
                "today", "day", "cache_hit_rate", "model"
            )
            self.assertEqual(cache["totals"], [16.67])
            self.assertEqual(cache["overall"], 16.67)

            breakdown = store.query_timeseries(
                "today", "day", "token_breakdown", "model"
            )
            self.assertEqual(breakdown["group_by"], "component")
            self.assertEqual(
                {item["name"]: item["total"] for item in breakdown["series"]},
                {"未缓存输入": 100, "缓存命中": 20, "输出": 50},
            )
            self.assertEqual(breakdown["totals"], [170])

    def test_upstream_errors_split_by_provider_and_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(
                Path(tmp) / "usage.db",
                pricing=gw_stats.PricingTable({"models": {}}),
                enabled=True,
            )
            self.addCleanup(store.close)
            now = time.time()

            def record(
                provider: str,
                model: str,
                status: int,
                error_type: str = "",
                outcome: str = "",
                forwarded: bool = True,
            ) -> None:
                store.record(
                    provider=provider,
                    canonical_model=model,
                    upstream_model=model,
                    route="/v1/responses",
                    client="codex",
                    status=status,
                    duration_ms=100,
                    forwarded=forwarded,
                    outcome=outcome,
                    error_type=error_type,
                    metrics=gw_stats.UsageMetrics(),
                    ts=now,
                )

            record("p1", "m1", 200)
            record(
                "p1",
                "m1",
                200,
                error_type="upstream_stream_failed",
                outcome="failed",
            )
            record(
                "p1", "m1", 502, error_type="upstream_error", forwarded=False
            )
            record(
                "p1", "m1", 429, error_type="quota_exceeded", forwarded=False
            )
            record(
                "p1",
                "m1",
                400,
                error_type="invalid_request_error",
                forwarded=False,
            )
            record("p1", "m1", 499, error_type="client_disconnect")
            record("p2", "m2", 200)
            record("p2", "m2", 503, error_type="http_503")
            record("p3", "m3", 200)
            store.flush()

            data = store.query_upstream_errors("today", "day")
            self.assertEqual(data["total_attempted"], 7)
            self.assertEqual(data["total_errors"], 3)
            self.assertEqual(data["error_rate"], 42.86)
            rows = {
                (row["provider"], row["model"]): row
                for row in data["rows"]
            }
            self.assertEqual(len(rows), 3)
            m1 = rows[("p1", "m1")]
            self.assertEqual(m1["attempted"], 4)
            self.assertEqual(m1["errors"], 2)
            self.assertEqual(m1["error_rate"], 50.0)
            self.assertEqual(m1["categories"]["disconnect"], 1)
            self.assertEqual(m1["categories"]["stream_failed"], 1)
            self.assertEqual(m1["categories"]["http_5xx"], 0)
            self.assertEqual(len(m1["rates"]), len(data["buckets"]))
            self.assertEqual(rows[("p2", "m2")]["categories"]["http_5xx"], 1)
            self.assertEqual(rows[("p3", "m3")]["errors"], 0)

            filtered = store.query_upstream_errors(
                "today", "day", provider="p1"
            )
            self.assertEqual(len(filtered["rows"]), 1)
            self.assertEqual(filtered["total_errors"], 2)
            self.assertEqual(filtered["total_attempted"], 4)

            fine = store.query_upstream_errors("today", "10m")
            self.assertEqual(fine["granularity"], "10m")
            self.assertEqual(len(fine["buckets"]), 144)
            self.assertTrue(fine["buckets"][0].endswith(" 00:00"))
            self.assertTrue(fine["buckets"][-1].endswith(" 23:50"))
            self.assertEqual(fine["total_errors"], 3)
            self.assertEqual(fine["total_attempted"], 7)

            half_hour = store.query_upstream_errors("today", "30m")
            self.assertEqual(half_hour["granularity"], "30m")
            self.assertEqual(len(half_hour["buckets"]), 48)
            self.assertTrue(half_hour["buckets"][0].endswith(" 00:00"))
            self.assertTrue(half_hour["buckets"][-1].endswith(" 23:30"))
            self.assertEqual(half_hour["total_errors"], 3)

    def test_upstream_auto_timeline_keeps_preset_widths_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(Path(tmp) / "usage.db")
            self.addCleanup(store.close)
            morning = datetime.datetime(2026, 7, 1, 9, 23).timestamp()
            with mock.patch("time.time", return_value=morning):
                for key, gran, minutes, count, last in (
                    ("today", "10m", 10, 144, "2026-07-01 23:50"),
                    ("7d", "hour", 60, 168, "2026-07-01 23:00"),
                    ("30d", "4h", 240, 180, "2026-07-01 20:00"),
                    ("90d", "12h", 720, 180, "2026-07-01 12:00"),
                    ("180d", "day", 1440, 180, "2026-07-01"),
                ):
                    with self.subTest(range=key):
                        data = store.query_upstream_errors(key, "auto")
                        self.assertEqual(len(data["buckets"]), count)
                        self.assertEqual(data["granularity"], gran)
                        self.assertEqual(data.get("bucket_minutes"), minutes)
                        self.assertEqual(data["buckets"][-1], last)
                        self.assertEqual(data["as_of"], "2026-07-01 09:23")

                custom = store.query_upstream_errors(
                    granularity="auto",
                    start_date="2026-06-01",
                    end_date="2026-07-01",
                )
                self.assertEqual(custom["granularity"], "4h")
                self.assertEqual(len(custom["buckets"]), 186)
                self.assertEqual(custom["buckets"][0], "2026-06-01 00:00")

                limited = gw_stats.StatsStore(
                    Path(tmp) / "limited.db", retention_days=30, enabled=False
                )
                clipped = limited.query_upstream_errors("180d", "auto")
                self.assertEqual(clipped["granularity"], "4h")
                self.assertEqual(len(clipped["buckets"]), 180)

    def test_upstream_auto_buckets_group_requests_by_local_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(Path(tmp) / "usage.db")
            self.addCleanup(store.close)
            yesterday = datetime.date.today() - datetime.timedelta(days=1)
            for clock, status in (
                ("03:59", 200),
                ("04:00", 503),
                ("11:59", 503),
                ("12:00", 200),
            ):
                event = datetime.datetime.fromisoformat(f"{yesterday} {clock}")
                store.record(
                    provider="primary",
                    canonical_model="primary/model-a",
                    upstream_model="model-a",
                    route="/v1/responses",
                    client="codex",
                    status=status,
                    error_type="http_503" if status == 503 else "",
                    duration_ms=100,
                    metrics=gw_stats.UsageMetrics(),
                    ts=event.timestamp(),
                )
            store.flush()

            short = store.query_upstream_errors("30d", "auto")["rows"][0]
            self.assertEqual(short["attempts"][-12:-6], [1, 1, 1, 1, 0, 0])
            self.assertEqual(short["counts"][-12:-6], [0, 1, 1, 0, 0, 0])
            long = store.query_upstream_errors("90d", "auto")["rows"][0]
            self.assertEqual(long["attempts"][-4:-2], [3, 1])
            self.assertEqual(long["counts"][-4:-2], [2, 0])
            self.assertEqual(long["rates"][-4:-2], [66.67, 0.0])
            self.assertEqual(long["bucket_categories"][-4]["http_5xx"], 2)

    def test_quota_requests_only_count_forwarded_traffic(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            pricing = gw_stats.PricingTable({"models": {}})
            _, rules = gw_stats.parse_quota_rules(
                {
                    "rules": [
                        {
                            "id": "req-block",
                            "scope": "global",
                            "target": "*",
                            "action": "block",
                            "daily": {"requests": 2},
                        }
                    ]
                }
            )
            store = gw_stats.StatsStore(
                db_path,
                pricing=pricing,
                quota_rules=rules,
                enabled=True,
            )
            self.addCleanup(store.close)

            def record(
                status: int, forwarded: bool, tokens: int = 0
            ) -> None:
                store.record(
                    provider="deepseek",
                    canonical_model="deepseek/deepseek-chat",
                    upstream_model="deepseek-chat",
                    route="/v1/responses",
                    client="codex",
                    status=status,
                    forwarded=forwarded,
                    duration_ms=10,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=tokens,
                        total_tokens=tokens,
                        has_usage=bool(tokens),
                    ),
                )

            record(400, False)
            record(400, False)
            evaluation = store.evaluate_quota(
                "deepseek", "deepseek/deepseek-chat", "deepseek-chat"
            )
            self.assertFalse(evaluation.blocked)
            self.assertEqual(evaluation.status, "ok")

            record(502, True, tokens=40)
            record(200, True, tokens=60)
            evaluation = store.evaluate_quota(
                "deepseek", "deepseek/deepseek-chat", "deepseek-chat"
            )
            self.assertTrue(evaluation.blocked)
            quotas = store.query_quotas()
            self.assertEqual(quotas["month_usage"]["requests"], 2)
            self.assertEqual(quotas["month_usage"]["tokens"], 100)

            store.flush()
            reloaded = gw_stats.StatsStore(
                db_path,
                pricing=pricing,
                quota_rules=rules,
                enabled=True,
            )
            self.addCleanup(reloaded.close)
            evaluation = reloaded.evaluate_quota(
                "deepseek", "deepseek/deepseek-chat", "deepseek-chat"
            )
            self.assertTrue(evaluation.blocked)
            quotas = reloaded.query_quotas()
            self.assertEqual(quotas["month_usage"]["requests"], 2)
            self.assertEqual(quotas["month_usage"]["tokens"], 100)

    def test_hourly_timeseries_buckets_and_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(
                Path(tmp) / "usage.db",
                pricing=gw_stats.PricingTable({"models": {}}),
                enabled=True,
            )
            self.addCleanup(store.close)

            def record(
                ts: float,
                status: int,
                duration_ms: int,
                ttft_ms: int,
                input_tokens: int,
                cache_read_tokens: int,
                output_tokens: int,
            ) -> None:
                store.record(
                    provider="deepseek",
                    canonical_model="deepseek/deepseek-chat",
                    upstream_model="deepseek-chat",
                    route="/v1/responses",
                    client="codex",
                    status=status,
                    duration_ms=duration_ms,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=input_tokens,
                        uncached_input_tokens=input_tokens,
                        cache_read_tokens=cache_read_tokens,
                        output_tokens=output_tokens,
                        total_tokens=input_tokens + output_tokens,
                        ttft_ms=ttft_ms,
                    ),
                    ts=ts,
                )

            now_hour = datetime.datetime.now().replace(
                minute=0, second=0, microsecond=0
            )
            current_hour = now_hour.strftime("%Y-%m-%d %H:00")
            previous_hour = (
                now_hour - datetime.timedelta(hours=1)
            ).strftime("%Y-%m-%d %H:00")
            record(now_hour.timestamp() + 60, 200, 400, 100, 100, 20, 40)
            record(now_hour.timestamp() + 120, 500, 200, 50, 20, 0, 10)
            record(now_hour.timestamp() - 3540, 200, 600, 200, 10, 10, 5)
            store.flush()

            duration = store.query_timeseries(
                "7d", "hour", "duration", "provider"
            )
            self.assertEqual(duration["granularity"], "hour")
            self.assertIn(current_hour, duration["buckets"])
            self.assertIn(previous_hour, duration["buckets"])
            values = dict(zip(duration["buckets"], duration["totals"]))
            self.assertEqual(values[current_hour], 300)
            self.assertEqual(values[previous_hour], 600)

            success = store.query_timeseries(
                "7d", "hour", "success_rate", "provider"
            )
            success_values = dict(
                zip(success["buckets"], success["totals"])
            )
            self.assertEqual(success_values[current_hour], 50)
            self.assertEqual(success_values[previous_hour], 100)

            cache = store.query_timeseries(
                "7d", "hour", "cache_hit_rate", "provider"
            )
            cache_values = dict(zip(cache["buckets"], cache["totals"]))
            self.assertEqual(cache_values[current_hour], 16.67)
            self.assertEqual(cache_values[previous_hour], 100)

            tokens = store.query_timeseries(
                "7d", "hour", "tokens", "provider"
            )
            token_values = dict(zip(tokens["buckets"], tokens["totals"]))
            self.assertEqual(token_values[current_hour], 170)
            self.assertEqual(token_values[previous_hour], 15)

    def test_usage_tap_parses_responses_sse(self):
        tap = gw_stats.UsageTap(
            "/v1/responses", "text/event-stream", time.time()
        )
        tap.feed(
            b'event: response.created\ndata: {"type":"response.created","response":{"id":"r1"}}\n\n'
        )
        self.assertEqual(tap.metrics.ttft_ms, 0)
        time.sleep(0.01)
        tap.feed(
            b'event: response.completed\ndata: {"type":"response.completed","response":{"usage":{"input_tokens":100,"input_tokens_details":{"cached_tokens":20},"output_tokens":30,"output_tokens_details":{"reasoning_tokens":10},"total_tokens":130}}}\n\n'
        )
        metrics = tap.finish()
        self.assertTrue(metrics.has_usage)
        self.assertEqual(metrics.input_tokens, 100)
        self.assertEqual(metrics.uncached_input_tokens, 80)
        self.assertEqual(metrics.cache_read_tokens, 20)
        self.assertEqual(metrics.output_tokens, 30)
        self.assertEqual(metrics.reasoning_tokens, 10)
        self.assertEqual(metrics.total_tokens, 130)
        self.assertGreater(metrics.ttft_ms, 0)

    def test_usage_tap_parses_anthropic_sse(self):
        tap = gw_stats.UsageTap(
            "/v1/messages", "text/event-stream", time.time()
        )
        tap.feed(
            b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":50,"cache_read_input_tokens":30,"cache_creation_input_tokens":10,"output_tokens":1}}}\n\n'
        )
        tap.feed(
            b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":25}}\n\n'
        )
        metrics = tap.finish()
        self.assertEqual(metrics.input_tokens, 90)
        self.assertEqual(metrics.uncached_input_tokens, 50)
        self.assertEqual(metrics.cache_read_tokens, 30)
        self.assertEqual(metrics.cache_write_tokens, 10)
        self.assertEqual(metrics.output_tokens, 25)
        self.assertEqual(metrics.total_tokens, 115)

    def test_usage_tap_parses_chat_sse(self):
        tap = gw_stats.UsageTap(
            "/v1/chat/completions", "text/event-stream", time.time()
        )
        tap.feed(
            b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        )
        tap.feed(
            b'data: {"choices":[],"usage":{"prompt_tokens":200,"completion_tokens":50,"prompt_cache_hit_tokens":120}}\n\n'
        )
        tap.feed(b"data: [DONE]\n\n")
        metrics = tap.finish()
        self.assertEqual(metrics.input_tokens, 200)
        self.assertEqual(metrics.uncached_input_tokens, 80)
        self.assertEqual(metrics.cache_read_tokens, 120)
        self.assertEqual(metrics.output_tokens, 50)
        self.assertEqual(metrics.total_tokens, 250)

    def test_pricing_calculation_and_currency_conversion(self):
        table = gw_stats.PricingTable(
            {
                "currency": "CNY",
                "exchange_rates": {"USD": 7.2},
                "models": {
                    "deepseek/deepseek-chat": {
                        "input": 2.0,
                        "output": 8.0,
                        "cache_read": 0.5,
                    },
                    "usd/*": {
                        "input": 1.0,
                        "output": 2.0,
                        "currency": "USD",
                    },
                },
            }
        )
        metrics = gw_stats.UsageMetrics(
            input_tokens=1_500_000,
            uncached_input_tokens=1_000_000,
            cache_read_tokens=500_000,
            output_tokens=200_000,
            total_tokens=1_700_000,
        )
        cost, priced = table.calculate(
            "deepseek", "deepseek/deepseek-chat", "deepseek-chat", metrics
        )
        self.assertTrue(priced)
        self.assertAlmostEqual(cost, 3.85, places=6)

        usd_metrics = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=1_000_000,
            total_tokens=1_000_000,
        )
        cost2, priced2 = table.calculate(
            "usd", "usd/some-model", "some-model", usd_metrics
        )
        self.assertTrue(priced2)
        self.assertAlmostEqual(cost2, 7.2, places=6)

    def test_record_usage_uses_request_start_time_for_pricing(self):
        captured: dict = {}

        class _Pricing:
            @staticmethod
            def calculate(*args, **kwargs):
                return 0.0, True

        class _Stats:
            pricing = _Pricing()

            @staticmethod
            def record(**kwargs):
                captured.update(kwargs)
                return {"cost": 0.000079}

        handler = object.__new__(gw_server.GatewayHandler)
        handler.stats = _Stats()
        decision = SimpleNamespace(
            provider=SimpleNamespace(id="deepseek"),
            canonical_model="deepseek/deepseek-flash",
            upstream_model="deepseek-flash",
            upstream_protocol="chat_completions",
            adapter="responses_via_chat_v1",
        )
        started = 1_700_000_000.0
        with self.assertLogs("llm-gateway", level="INFO") as logs:
            with mock.patch.object(
                gw_proxy.time, "time", return_value=started + 8.0
            ):
                gw_server.GatewayHandler._record_usage(
                    handler,
                    decision,
                    "/v1/responses",
                    "codex",
                    200,
                    "",
                    gw_stats.UsageMetrics(total_tokens=10),
                    started,
                    token_label="local",
                    request_id="req-test-123",
                )

        self.assertEqual(captured["duration_ms"], 8000)
        self.assertEqual(captured["ts"], started)
        self.assertEqual(captured["request_id"], "req-test-123")
        self.assertIn("request_id=req-test-123", "\n".join(logs.output))
        self.assertIn("cost=0.00007900", "\n".join(logs.output))

    def test_pricing_tiers_and_weekday_peak_adapter(self):
        import datetime

        table = gw_stats.PricingTable(
            {
                "currency": "CNY",
                "adapters": {
                    "deepseek": {"type": "deepseek_weekday_peak"},
                },
                "models": {
                    "primary/glm-5.1": {
                        "tiers": [
                            {
                                "max_input_tokens": 32767,
                                "input": 6.0,
                                "output": 24.0,
                                "cache_read": 1.3,
                            },
                            {
                                "input": 8.0,
                                "output": 28.0,
                                "cache_read": 2.0,
                            },
                        ]
                    },
                    "deepseek/deepseek-flash": {
                        "input": 1.0,
                        "output": 4.0,
                        "cache_read": 0.02,
                    },
                    "primary/deepseek-flash": {
                        "input": 1.0,
                        "output": 4.0,
                        "cache_read": 0.02,
                    },
                },
            }
        )
        short_m = gw_stats.UsageMetrics(
            input_tokens=10_000,
            uncached_input_tokens=10_000,
            output_tokens=10_000,
            total_tokens=20_000,
        )
        long_m = gw_stats.UsageMetrics(
            input_tokens=40_000,
            uncached_input_tokens=40_000,
            output_tokens=10_000,
            total_tokens=50_000,
        )
        c_short, _ = table.calculate("primary", "primary/glm-5.1", "glm-5.1", short_m)
        c_long, _ = table.calculate("primary", "primary/glm-5.1", "glm-5.1", long_m)
        self.assertAlmostEqual(c_short, (10_000 * 6 + 10_000 * 24) / 1e6, places=6)
        self.assertAlmostEqual(c_long, (40_000 * 8 + 10_000 * 28) / 1e6, places=6)

        ds_m = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=1_000_000,
            output_tokens=0,
            total_tokens=1_000_000,
        )
        # 2026-12-16 is Wednesday; 15:00 CST -> peak (2x)
        peak_ts = datetime.datetime(
            2026, 12, 16, 7, 0, tzinfo=datetime.timezone.utc
        ).timestamp()
        # 2026-12-16 20:00 CST -> off-peak (1x)
        off_ts = datetime.datetime(
            2026, 12, 16, 12, 0, tzinfo=datetime.timezone.utc
        ).timestamp()
        # 2026-12-19 is Saturday; 15:00 CST -> weekend off-peak (1x)
        wknd_ts = datetime.datetime(
            2026, 12, 19, 7, 0, tzinfo=datetime.timezone.utc
        ).timestamp()
        c_peak, _ = table.calculate(
            "deepseek", "deepseek/deepseek-flash", "deepseek-flash", ds_m, ts=peak_ts
        )
        c_off, _ = table.calculate(
            "deepseek", "deepseek/deepseek-flash", "deepseek-flash", ds_m, ts=off_ts
        )
        c_wknd, _ = table.calculate(
            "deepseek", "deepseek/deepseek-flash", "deepseek-flash", ds_m, ts=wknd_ts
        )
        self.assertAlmostEqual(c_peak, 2.0, places=6)
        self.assertAlmostEqual(c_off, 1.0, places=6)
        self.assertAlmostEqual(c_wknd, 1.0, places=6)
        c_primary, _ = table.calculate(
            "primary",
            "primary/deepseek-flash",
            "deepseek-flash",
            ds_m,
            ts=peak_ts,
        )
        self.assertAlmostEqual(c_primary, 1.0, places=6)

    def test_deepseek_official_prices_and_weekday_adapter(self):
        config = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        pricing_config = config["stats"]["pricing"]
        table = gw_stats.PricingTable(pricing_config)
        self.assertNotIn("off_peak_dates", pricing_config)
        self.assertEqual(
            pricing_config["adapters"]["deepseek"]["type"],
            "deepseek_weekday_peak",
        )
        self.assertEqual(
            pricing_config["adapters"]["deepseek-*"]["type"],
            "deepseek_weekday_peak",
        )
        deepseek_price = table.lookup(
            "deepseek", "deepseek/deepseek-flash", "deepseek-flash"
        )
        self.assertIsInstance(
            deepseek_price.adapter,
            gw_pricing.DeepSeekWeekdayPeakAdapter,
        )
        self.assertEqual(
            deepseek_price.adapter.describe()["summary"],
            "工作日峰时 ×2，周末及法定节假日空闲",
        )
        primary_price = table.lookup(
            "primary",
            "primary/deepseek-v4.1-flash",
            "deepseek-v4.1-flash",
        )
        self.assertIsInstance(
            primary_price.adapter,
            gw_pricing.DeepSeekWeekdayPeakAdapter,
        )
        self.assertEqual(
            (
                primary_price.input_per_m,
                primary_price.output_per_m,
                primary_price.cache_read_per_m,
            ),
            (1.0, 4.0, 0.02),
        )
        glm_price = table.lookup(
            "primary", "primary/glm-5.4", "glm-5.4"
        )
        self.assertIs(type(glm_price.adapter), gw_pricing.PricingAdapter)
        for model_key, price in pricing_config["models"].items():
            if "deepseek" not in model_key:
                continue
            self.assertNotIn("time_windows", price, model_key)
            expected = (
                (4.5, 13.5, 0.15)
                if "pro" in model_key
                else (1.0, 4.0, 0.02)
            )
            self.assertEqual(
                (
                    price["input"],
                    price["output"],
                    price["cache_read"],
                ),
                expected,
                model_key,
            )
        metrics = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=400_000,
            cache_read_tokens=600_000,
            output_tokens=200_000,
            total_tokens=1_200_000,
        )
        shanghai = datetime.timezone(datetime.timedelta(hours=8))

        def ts(
            year: int,
            month: int,
            day: int,
            hour: int,
            minute: int = 0,
        ) -> float:
            return datetime.datetime(
                year,
                month,
                day,
                hour,
                minute,
                tzinfo=shanghai,
            ).timestamp()

        flash_idle = (
            400_000 * 1.0 + 600_000 * 0.02 + 200_000 * 4.0
        ) / 1_000_000
        pro_idle = (
            400_000 * 4.5 + 600_000 * 0.15 + 200_000 * 13.5
        ) / 1_000_000

        cases = (
            ("deepseek/deepseek-flash", "deepseek-flash", flash_idle),
            ("deepseek/deepseek-v4-pro", "deepseek-v4-pro", pro_idle),
        )
        for canonical, bare, idle in cases:
            c_peak, priced = table.calculate(
                "deepseek",
                canonical,
                bare,
                metrics,
                ts=ts(2026, 12, 18, 9, 0),
            )
            c_before, _ = table.calculate(
                "deepseek",
                canonical,
                bare,
                metrics,
                ts=ts(2026, 12, 18, 8, 59),
            )
            c_lunch, _ = table.calculate(
                "deepseek",
                canonical,
                bare,
                metrics,
                ts=ts(2026, 12, 18, 12, 0),
            )
            c_off, _ = table.calculate(
                "deepseek",
                canonical,
                bare,
                metrics,
                ts=ts(2026, 12, 18, 18, 0),
            )
            c_holiday, _ = table.calculate(
                "deepseek",
                canonical,
                bare,
                metrics,
                ts=ts(2026, 10, 1, 10, 0),
            )
            c_weekend, _ = table.calculate(
                "deepseek",
                canonical,
                bare,
                metrics,
                ts=ts(2026, 12, 19, 10, 0),
            )
            c_spring, _ = table.calculate(
                "deepseek",
                canonical,
                bare,
                metrics,
                ts=ts(2026, 2, 17, 10, 0),
            )
            c_makeup_weekend, _ = table.calculate(
                "deepseek",
                canonical,
                bare,
                metrics,
                ts=ts(2026, 2, 14, 10, 0),
            )
            c_new_year, _ = table.calculate(
                "deepseek",
                canonical,
                bare,
                metrics,
                ts=ts(2027, 1, 1, 10, 0),
            )
            self.assertTrue(priced)
            self.assertAlmostEqual(c_peak, idle * 2, places=8)
            self.assertAlmostEqual(c_before, idle, places=8)
            self.assertAlmostEqual(c_lunch, idle, places=8)
            self.assertAlmostEqual(c_off, idle, places=8)
            self.assertAlmostEqual(c_holiday, idle, places=8)
            self.assertAlmostEqual(c_weekend, idle, places=8)
            self.assertAlmostEqual(c_spring, idle, places=8)
            self.assertAlmostEqual(c_makeup_weekend, idle, places=8)
            self.assertAlmostEqual(c_new_year, idle, places=8)

        primary_peak, _ = table.calculate(
            "primary",
            "primary/deepseek-v4.1-flash",
            "deepseek-v4.1-flash",
            metrics,
            ts=ts(2026, 12, 18, 9, 0),
        )
        primary_off, _ = table.calculate(
            "primary",
            "primary/deepseek-v4.1-flash",
            "deepseek-v4.1-flash",
            metrics,
            ts=ts(2026, 12, 18, 18, 0),
        )
        primary_holiday, _ = table.calculate(
            "primary",
            "primary/deepseek-v4.1-flash",
            "deepseek-v4.1-flash",
            metrics,
            ts=ts(2026, 10, 1, 10, 0),
        )
        self.assertAlmostEqual(primary_peak, flash_idle * 2, places=8)
        self.assertAlmostEqual(primary_off, flash_idle, places=8)
        self.assertAlmostEqual(primary_holiday, flash_idle, places=8)

    def test_deepseek_holiday_overrides(self):
        shanghai = datetime.timezone(datetime.timedelta(hours=8))

        def ts(
            year: int,
            month: int,
            day: int,
            hour: int = 10,
        ) -> float:
            return datetime.datetime(
                year,
                month,
                day,
                hour,
                tzinfo=shanghai,
            ).timestamp()

        default = gw_pricing.DeepSeekWeekdayPeakAdapter()
        self.assertEqual(default.multiplier_at(ts(2026, 10, 1)), 1.0)
        self.assertEqual(default.multiplier_at(ts(2026, 12, 31)), 2.0)

        extra = gw_pricing.DeepSeekWeekdayPeakAdapter(
            {"extra_holidays": ["2026-12-31"]}
        )
        self.assertEqual(extra.multiplier_at(ts(2026, 12, 31)), 1.0)
        self.assertEqual(extra.multiplier_at(ts(2026, 10, 1)), 1.0)

        override = gw_pricing.DeepSeekWeekdayPeakAdapter(
            {"holidays": ["2026-12-31"]}
        )
        self.assertEqual(override.multiplier_at(ts(2026, 10, 1)), 2.0)
        self.assertEqual(override.multiplier_at(ts(2026, 12, 31)), 1.0)

        disabled = gw_pricing.DeepSeekWeekdayPeakAdapter({"holidays": []})
        self.assertEqual(disabled.multiplier_at(ts(2026, 10, 1)), 2.0)

    def test_missing_exchange_rate_and_price_warnings(self):
        metrics = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=1_000_000,
            total_tokens=1_000_000,
        )
        with self.assertLogs("llm-gateway.pricing", level="WARNING") as logs:
            table = gw_pricing.PricingTable(
                {
                    "currency": "CNY",
                    "models": {
                        "vendor/model": {
                            "input": 1.0,
                            "output": 2.0,
                            "currency": "EUR",
                        }
                    },
                }
            )
        self.assertIn("EUR", "\n".join(logs.output))

        with self.assertLogs("llm-gateway.pricing", level="WARNING") as logs:
            cost, priced = table.calculate(
                "missing", "missing/model", "model", metrics
            )
        self.assertFalse(priced)
        self.assertEqual(cost, 0.0)
        self.assertIn("no pricing configured", "\n".join(logs.output))

        cost, priced = table.calculate(
            "vendor", "vendor/model", "model", metrics
        )
        self.assertTrue(priced)
        self.assertAlmostEqual(cost, 1.0, places=8)

    def test_model_scoped_pricing_adapter_precedence(self):
        table = gw_pricing.PricingTable(
            {
                "currency": "CNY",
                "adapters": {
                    "primary": {
                        "type": "weekday_peak",
                        "windows": [
                            {
                                "start": "09:00",
                                "end": "10:00",
                                "multiplier": 2.0,
                            }
                        ],
                    },
                    "primary/deepseek-*": {
                        "type": "weekday_peak",
                        "windows": [
                            {
                                "start": "09:00",
                                "end": "10:00",
                                "multiplier": 3.0,
                            }
                        ],
                    },
                    "primary/deepseek-v4.1-flash": {
                        "type": "weekday_peak",
                        "windows": [
                            {
                                "start": "09:00",
                                "end": "10:00",
                                "multiplier": 4.0,
                            }
                        ],
                    },
                },
                "models": {
                    "primary/deepseek-v4.1-flash": {"input": 1.0},
                    "primary/deepseek-v4-flash": {"input": 1.0},
                    "primary/glm-5.4": {"input": 1.0},
                },
            }
        )
        metrics = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=1_000_000,
            total_tokens=1_000_000,
        )
        peak = datetime.datetime(
            2026,
            12,
            18,
            9,
            30,
            tzinfo=datetime.timezone(datetime.timedelta(hours=8)),
        ).timestamp()

        def cost(model: str, bare: str) -> float:
            return table.calculate(
                "primary", model, bare, metrics, ts=peak
            )[0]

        self.assertAlmostEqual(
            cost(
                "primary/deepseek-v4.1-flash",
                "deepseek-v4.1-flash",
            ),
            4.0,
            places=6,
        )
        self.assertAlmostEqual(
            cost("primary/deepseek-v4-flash", "deepseek-v4-flash"),
            3.0,
            places=6,
        )
        self.assertAlmostEqual(
            cost("primary/glm-5.4", "glm-5.4"),
            2.0,
            places=6,
        )

    def test_pricing_adapter_bare_model_fallback(self):
        table = gw_pricing.PricingTable(
            {
                "adapters": {
                    "primary": {
                        "type": "weekday_peak",
                        "windows": [
                            {
                                "start": "09:00",
                                "end": "10:00",
                                "multiplier": 2.0,
                            }
                        ],
                    },
                    "deepseek-*": {
                        "type": "weekday_peak",
                        "windows": [
                            {
                                "start": "09:00",
                                "end": "10:00",
                                "multiplier": 3.0,
                            }
                        ],
                    },
                    "glm-5.4": {
                        "type": "weekday_peak",
                        "windows": [
                            {
                                "start": "09:00",
                                "end": "10:00",
                                "multiplier": 4.0,
                            }
                        ],
                    },
                    "*": {
                        "type": "weekday_peak",
                        "windows": [
                            {
                                "start": "09:00",
                                "end": "10:00",
                                "multiplier": 5.0,
                            }
                        ],
                    },
                },
                "models": {
                    "primary/deepseek-v4.1-flash": {"input": 1.0},
                    "secondary/deepseek-v4.1-flash": {"input": 1.0},
                    "secondary/glm-5.4": {"input": 1.0},
                    "secondary/other": {"input": 1.0},
                },
            }
        )
        metrics = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=1_000_000,
            total_tokens=1_000_000,
        )
        peak = datetime.datetime(
            2026,
            12,
            18,
            9,
            30,
            tzinfo=datetime.timezone(datetime.timedelta(hours=8)),
        ).timestamp()

        def cost(provider: str, model: str) -> float:
            return table.calculate(
                provider,
                model,
                model.split("/", 1)[1],
                metrics,
                ts=peak,
            )[0]

        self.assertAlmostEqual(
            cost("primary", "primary/deepseek-v4.1-flash"),
            2.0,
            places=6,
        )
        self.assertAlmostEqual(
            cost("secondary", "secondary/deepseek-v4.1-flash"),
            3.0,
            places=6,
        )
        self.assertAlmostEqual(
            cost("secondary", "secondary/glm-5.4"),
            4.0,
            places=6,
        )
        self.assertAlmostEqual(
            cost("secondary", "secondary/other"),
            5.0,
            places=6,
        )

    def test_weekday_peak_adapter_configuration(self):
        table = gw_pricing.PricingTable(
            {
                "currency": "CNY",
                "adapters": {
                    "custom": {
                        "type": "weekday_peak",
                        "tz": "UTC",
                        "weekdays": [0],
                        "windows": [
                            {
                                "start": "10:00",
                                "end": "11:00",
                                "multiplier": 1.5,
                            }
                        ],
                    }
                },
                "models": {"custom/model": {"input": 2.0}},
            }
        )
        metrics = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=1_000_000,
            total_tokens=1_000_000,
        )
        monday_peak = datetime.datetime(
            2026, 12, 14, 10, 30, tzinfo=datetime.timezone.utc
        ).timestamp()
        monday_off = datetime.datetime(
            2026, 12, 14, 11, 0, tzinfo=datetime.timezone.utc
        ).timestamp()
        tuesday_peak = datetime.datetime(
            2026, 12, 15, 10, 30, tzinfo=datetime.timezone.utc
        ).timestamp()
        self.assertEqual(
            table.calculate(
                "custom", "custom/model", "model", metrics, ts=monday_peak
            )[0],
            3.0,
        )
        self.assertEqual(
            table.calculate(
                "custom", "custom/model", "model", metrics, ts=monday_off
            )[0],
            2.0,
        )
        self.assertEqual(
            table.calculate(
                "custom", "custom/model", "model", metrics, ts=tuesday_peak
            )[0],
            2.0,
        )

    def test_cost_precision_is_preserved_across_aggregates(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(
                Path(tmp) / "usage.db",
                pricing=gw_stats.PricingTable(
                    {
                        "currency": "CNY",
                        "models": {
                            "deepseek/precision": {
                                "input": 1.0,
                                "cache_read": 0.02,
                            }
                        },
                    }
                ),
                enabled=True,
            )
            self.addCleanup(store.close)
            store.record(
                provider="deepseek",
                canonical_model="deepseek/precision",
                upstream_model="precision",
                route="/v1/responses",
                client="codex",
                status=200,
                duration_ms=10,
                metrics=gw_stats.UsageMetrics(
                    input_tokens=1,
                    cache_read_tokens=1,
                    total_tokens=1,
                ),
            )
            store.flush()

            expected = 0.00000002
            self.assertEqual(store.query_summary("today")["total_cost"], expected)
            self.assertEqual(
                store.query_models("today")["models"][0]["cost"], expected
            )
            self.assertEqual(
                store.query_daily("today")["days"][0]["cost"], expected
            )
            self.assertEqual(
                store.query_timeseries(
                    "today", "day", "cost", "provider"
                )["totals"][0],
                expected,
            )
            self.assertEqual(
                store.query_quotas()["month_usage"]["cost"], expected
            )

    def test_reprice_updates_quotas_and_clears_unpriced_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            empty_pricing = gw_stats.PricingTable(
                {"currency": "CNY", "models": {}}
            )
            first = gw_stats.StatsStore(
                db_path,
                pricing=empty_pricing,
                enabled=True,
            )
            self.addCleanup(first.close)
            first.record(
                provider="deepseek",
                canonical_model="deepseek/deepseek-flash",
                upstream_model="deepseek-flash",
                route="/v1/responses",
                client="codex",
                status=200,
                duration_ms=10,
                metrics=gw_stats.UsageMetrics(
                    input_tokens=1_000_000,
                    uncached_input_tokens=1_000_000,
                    output_tokens=1_000_000,
                    total_tokens=2_000_000,
                ),
            )
            first.flush()
            self.assertEqual(first.query_summary("today")["total_cost"], 0.0)

            priced = gw_stats.StatsStore(
                db_path,
                pricing=gw_stats.PricingTable(
                    {
                        "currency": "CNY",
                        "models": {
                            "deepseek/deepseek-flash": {
                                "input": 2.0,
                                "output": 8.0,
                            }
                        },
                    }
                ),
                enabled=True,
            )
            self.addCleanup(priced.close)
            self.assertEqual(priced.reprice_all(), 1)
            self.assertEqual(first.query_summary("today")["total_cost"], 10.0)
            self.assertEqual(
                first.query_quotas()["month_usage"]["cost"], 10.0
            )

            cleared = gw_stats.StatsStore(
                db_path,
                pricing=empty_pricing,
                enabled=True,
            )
            self.addCleanup(cleared.close)
            self.assertEqual(cleared.reprice_all(), 1)
            self.assertEqual(first.query_summary("today")["total_cost"], 0.0)
            self.assertEqual(
                first.query_quotas()["month_usage"]["cost"], 0.0
            )

    def test_quota_overview_uses_global_usage_with_multiple_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, rules = gw_stats.parse_quota_rules(
                {
                    "rules": [
                        {
                            "id": "global",
                            "scope": "global",
                            "target": "*",
                            "monthly": {"tokens": 1000},
                        },
                        {
                            "id": "deepseek-only",
                            "scope": "provider",
                            "target": "deepseek",
                            "monthly": {"tokens": 500},
                        },
                    ]
                }
            )
            store = gw_stats.StatsStore(
                Path(tmp) / "usage.db",
                quota_rules=rules,
                enabled=True,
            )
            self.addCleanup(store.close)
            for provider, model, tokens in (
                ("deepseek", "deepseek/deepseek-flash", 400),
                ("primary", "primary/deepseek-v4.1-flash", 700),
            ):
                store.record(
                    provider=provider,
                    canonical_model=model,
                    upstream_model=model.split("/", 1)[1],
                    route="/v1/responses",
                    client="codex",
                    status=200,
                    duration_ms=10,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=tokens,
                        uncached_input_tokens=tokens,
                        total_tokens=tokens,
                    ),
                )
            store.flush()
            quotas = store.query_quotas()
            self.assertEqual(quotas["month_usage"]["tokens"], 1100)
            self.assertEqual(
                quotas["rules"][1]["monthly"][0]["used"], 400
            )

    def test_pricing_is_isolated_by_provider(self):
        table = gw_stats.PricingTable(
            {
                "currency": "CNY",
                "models": {
                    "deepseek/deepseek-flash": {
                        "input": 1.0,
                        "output": 4.0,
                        "cache_read": 0.02,
                    },
                    "primary/deepseek-v4.1-flash": {
                        "input": 3.0,
                        "output": 9.0,
                        "cache_read": 0.3,
                    },
                    "deepseek-flash": {
                        "input": 99.0,
                        "output": 99.0,
                    },
                },
            }
        )
        metrics = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=400_000,
            cache_read_tokens=600_000,
            output_tokens=500_000,
            total_tokens=1_500_000,
        )

        deepseek_cost, deepseek_priced = table.calculate(
            "deepseek", "deepseek/deepseek-flash", "deepseek-flash", metrics
        )
        primary_cost, primary_priced = table.calculate(
            "primary",
            "primary/deepseek-v4.1-flash",
            "deepseek-v4.1-flash",
            metrics,
        )
        secondary_cost, secondary_priced = table.calculate(
            "secondary",
            "secondary/deepseek-v4.1-flash",
            "deepseek-v4.1-flash",
            metrics,
        )

        self.assertTrue(deepseek_priced)
        self.assertTrue(primary_priced)
        self.assertFalse(secondary_priced)
        self.assertAlmostEqual(deepseek_cost, 2.412, places=6)
        self.assertAlmostEqual(primary_cost, 5.88, places=6)
        self.assertEqual(secondary_cost, 0.0)

    def test_pricing_prefers_provider_then_falls_back_to_model(self):
        table = gw_stats.PricingTable(
            {
                "currency": "CNY",
                "models": {
                    "primary/*": {"input": 2.0, "output": 4.0},
                    "primary/glm-*": {"input": 4.0, "output": 8.0},
                    "primary/deepseek-v4.1-flash": {
                        "input": 3.0,
                        "output": 9.0,
                    },
                    "deepseek-*": {"input": 5.0, "output": 10.0},
                    "glm-5.4": {"input": 8.0, "output": 28.0},
                    "*": {"input": 100.0, "output": 100.0},
                },
            }
        )
        metrics = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=1_000_000,
            total_tokens=1_000_000,
        )
        cases = (
            (
                "primary",
                "primary/deepseek-v4.1-flash",
                "deepseek-v4.1-flash",
                3.0,
            ),
            ("primary", "primary/glm-5.4", "glm-5.4", 4.0),
            ("primary", "primary/other-model", "other-model", 2.0),
            (
                "secondary",
                "secondary/deepseek-v4.1-flash",
                "deepseek-v4.1-flash",
                5.0,
            ),
            ("secondary", "secondary/glm-5.4", "glm-5.4", 8.0),
            ("unknown", "unknown/unknown-model", "unknown-model", 100.0),
        )
        for provider, canonical, bare, expected in cases:
            cost, priced = table.calculate(
                provider, canonical, bare, metrics
            )
            self.assertTrue(priced, canonical)
            self.assertAlmostEqual(cost, expected, places=6, msg=canonical)

        cost, priced = table.calculate(
            "primary", "primary/deepseek-v4.1-flash", "", metrics
        )
        self.assertTrue(priced)
        self.assertAlmostEqual(cost, 3.0, places=6)

        no_global = gw_stats.PricingTable(
            {
                "currency": "CNY",
                "models": {
                    "primary/deepseek-v4.1-flash": {"input": 3.0}
                },
            }
        )
        cost, priced = no_global.calculate(
            "secondary",
            "secondary/deepseek-v4.1-flash",
            "deepseek-v4.1-flash",
            metrics,
        )
        self.assertFalse(priced)
        self.assertEqual(cost, 0.0)

    def test_range_presets_respect_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(
                Path(tmp) / "usage.db",
                retention_days=180,
                enabled=False,
            )
            cases = {
                "90d": 90,
                "180d": 180,
                "365d": 180,
            }
            for key, expected_days in cases.items():
                with self.subTest(key=key):
                    _, start, end = store._resolve_range(key)
                    span = (
                        datetime.date.fromisoformat(end)
                        - datetime.date.fromisoformat(start)
                    ).days + 1
                    self.assertEqual(span, expected_days)

    def test_retention_prune_and_quotas(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            pricing = gw_stats.PricingTable(
                {
                    "currency": "CNY",
                    "models": {
                        "deepseek/deepseek-chat": {
                            "input": 2.0,
                            "output": 8.0,
                        }
                    },
                }
            )
            _, rules = gw_stats.parse_quota_rules(
                {
                    "rules": [
                        {
                            "id": "global-req",
                            "scope": "global",
                            "target": "*",
                            "action": "block",
                            "daily": {"requests": 3},
                        },
                        {
                            "id": "ds-tokens",
                            "scope": "provider",
                            "target": "deepseek",
                            "action": "warn",
                            "daily": {"tokens": 1000},
                        },
                    ]
                }
            )
            store = gw_stats.StatsStore(
                db_path,
                retention_days=90,
                pricing=pricing,
                quota_rules=rules,
                enabled=True,
            )
            self.addCleanup(store.close)

            def record(tokens: int, ts: float | None = None) -> None:
                store.record(
                    provider="deepseek",
                    canonical_model="deepseek/deepseek-chat",
                    upstream_model="deepseek-chat",
                    route="/v1/responses",
                    client="codex",
                    status=200,
                    duration_ms=100,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=tokens,
                        uncached_input_tokens=tokens,
                        output_tokens=0,
                        total_tokens=tokens,
                        ttft_ms=50,
                    ),
                    ts=ts,
                )

            record(1000, ts=time.time() - 91 * 86400)
            record(600)
            store.flush()
            self.assertEqual(store.prune_now(), 1)

            evaluation = store.evaluate_quota(
                "deepseek", "deepseek/deepseek-chat", "deepseek-chat"
            )
            self.assertFalse(evaluation.blocked)
            self.assertEqual(evaluation.status, "ok")

            record(600)
            evaluation = store.evaluate_quota(
                "deepseek", "deepseek/deepseek-chat", "deepseek-chat"
            )
            self.assertFalse(evaluation.blocked)
            self.assertEqual(evaluation.status, "exceeded")

            record(100)
            evaluation = store.evaluate_quota(
                "deepseek", "deepseek/deepseek-chat", "deepseek-chat"
            )
            self.assertTrue(evaluation.blocked)
            self.assertEqual(evaluation.status, "blocked")
            self.assertEqual(evaluation.primary_rule_id(), "global-req")

            store.flush()
            summary = store.query_summary("7d")
            self.assertEqual(summary["total_requests"], 3)
            self.assertEqual(summary["total_tokens"], 1300)
            self.assertEqual(
                summary["models"] if "models" in summary else "", ""
            )
            by_model = store.query_models("7d")
            self.assertEqual(len(by_model["models"]), 1)
            self.assertEqual(by_model["models"][0]["requests"], 3)
            self.assertEqual(by_model["models"][0]["total_tokens"], 1300)
            ts_data = store.query_timeseries("7d", "day", "tokens", "model")
            self.assertEqual(len(ts_data["buckets"]), 7)
            self.assertEqual(sum(ts_data["totals"]), 1300)
            quotas = store.query_quotas()
            self.assertEqual(len(quotas["rules"]), 2)
            self.assertGreaterEqual(len(quotas["alerts"]), 1)
            self.assertEqual(
                quotas["month_usage"],
                {"requests": 3, "tokens": 1300, "cost": 0.0026},
            )
            self.assertEqual(
                quotas["month_stats"],
                {
                    "requests": 3,
                    "ok_requests": 3,
                    "success_rate": 100.0,
                    "input_tokens": 1300,
                    "uncached_input_tokens": 1300,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                    "cache_hit_rate": 0.0,
                    "avg_duration_ms": 100,
                    "avg_ttft_ms": 50,
                    "active_days": 1,
                },
            )
            current_day = datetime.date.fromisoformat(quotas["day"])
            days_in_month = calendar.monthrange(
                current_day.year, current_day.month
            )[1]
            self.assertEqual(
                quotas["month_forecast"],
                {
                    "elapsed_days": current_day.day,
                    "days_in_month": days_in_month,
                    "days_remaining": days_in_month - current_day.day,
                    "projected_tokens": round(
                        1300 / current_day.day * days_in_month
                    ),
                    "projected_cost": round(
                        0.0026 / current_day.day * days_in_month, 8
                    ),
                },
            )
            recent = store.query_recent(10)
            self.assertEqual(len(recent["events"]), 3)

    def test_reprice_all_updates_historical_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            store = gw_stats.StatsStore(
                db_path,
                retention_days=90,
                pricing=gw_stats.PricingTable({"models": {}}),
                enabled=True,
            )
            store.record(
                provider="primary",
                canonical_model="primary/deepseek-v4.1-flash",
                upstream_model="deepseek-v4.1-flash",
                route="/v1/responses",
                client="codex",
                status=200,
                duration_ms=10,
                metrics=gw_stats.UsageMetrics(
                    input_tokens=1_000_000,
                    uncached_input_tokens=1_000_000,
                    output_tokens=500_000,
                    total_tokens=1_500_000,
                ),
            )
            store.flush()
            store.close()
            self.assertEqual(store.query_summary("today")["total_cost"], 0.0)

            pricing = gw_stats.PricingTable(
                {
                    "currency": "CNY",
                    "exchange_rates": {"USD": 7.2},
                    "models": {
                        "primary/deepseek-v4.1-flash": {
                            "input": 4.5,
                            "output": 13.5,
                        }
                    },
                }
            )
            repriced = gw_stats.StatsStore(
                db_path,
                retention_days=90,
                pricing=pricing,
                enabled=True,
            )
            self.addCleanup(repriced.close)
            self.assertEqual(repriced.reprice_all(), 1)
            summary = repriced.query_summary("today")
            expected = (1_000_000 * 4.5 + 500_000 * 13.5) / 1_000_000
            self.assertAlmostEqual(summary["total_cost"], expected, places=6)

    def test_daily_storage_and_filtered_today_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            pricing = gw_stats.PricingTable(
                {
                    "currency": "CNY",
                    "models": {
                        "primary/model-a": {"input": 1.0, "output": 2.0},
                        "secondary/model-b": {"input": 3.0, "output": 4.0},
                    },
                }
            )
            store = gw_stats.StatsStore(
                db_path,
                pricing=pricing,
                enabled=True,
            )
            self.addCleanup(store.close)
            for provider, model, tokens in (
                ("primary", "primary/model-a", 1000),
                ("secondary", "secondary/model-b", 2000),
            ):
                store.record(
                    provider=provider,
                    canonical_model=model,
                    upstream_model=model.split("/", 1)[1],
                    route="/v1/responses",
                    client="codex",
                    status=200,
                    duration_ms=100,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=tokens,
                        uncached_input_tokens=tokens,
                        total_tokens=tokens,
                        ttft_ms=50,
                    ),
                )
            store.flush()

            daily = store.query_daily("today", provider="primary")
            self.assertEqual(len(daily["days"]), 1)
            self.assertEqual(daily["days"][0]["requests"], 1)
            self.assertEqual(daily["days"][0]["total_tokens"], 1000)

            summary = store.query_summary("today", provider="primary")
            self.assertEqual(summary["total_tokens"], 1000)
            self.assertEqual(summary["today"]["total_tokens"], 1000)
            self.assertEqual(summary["this_month"]["total_tokens"], 1000)

            storage = store.query_storage()
            self.assertTrue(storage["enabled"])
            self.assertTrue(storage["incremental_auto_vacuum"])
            self.assertEqual(storage["rows"], 2)
            self.assertEqual(storage["retention_days"], 180)
            self.assertGreater(storage["total_bytes"], 0)
            self.assertEqual(
                db_path.stat().st_mode & 0o777,
                0o600,
            )

    def test_custom_date_range_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(
                Path(tmp) / "usage.db",
                enabled=True,
            )
            self.addCleanup(store.close)
            now = time.time()
            samples = (
                (now - 10 * 86400, 1000, "alice"),
                (now - 3 * 86400, 2000, "alice"),
                (now - 1 * 86400, 500, "bob"),
            )
            record_days: list[str] = []
            for ts, tokens, label in samples:
                store.record(
                    provider="primary",
                    canonical_model="primary/model-a",
                    upstream_model="model-a",
                    route="/v1/responses",
                    client="codex",
                    status=200,
                    duration_ms=100,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=tokens,
                        uncached_input_tokens=tokens,
                        total_tokens=tokens,
                    ),
                    ts=ts,
                    token_label=label,
                )
                record_days.append(gw_stats.local_day_month(ts)[0])
            store.flush()

            from_day = gw_stats.local_day_month(now - 5 * 86400)[0]
            to_day = gw_stats.local_day_month(now - 2 * 86400)[0]

            summary = store.query_summary(
                "30d", start_date=from_day, end_date=to_day
            )
            self.assertEqual(summary["range"], "custom")
            self.assertEqual(summary["from"], from_day)
            self.assertEqual(summary["to"], to_day)
            self.assertEqual(summary["total_requests"], 1)
            self.assertEqual(summary["total_tokens"], 2000)

            reversed_summary = store.query_summary(
                start_date=to_day, end_date=from_day
            )
            self.assertEqual(reversed_summary["from"], from_day)
            self.assertEqual(reversed_summary["to"], to_day)
            self.assertEqual(reversed_summary["total_tokens"], 2000)

            invalid_summary = store.query_summary(
                "today", start_date="bad", end_date="worse"
            )
            self.assertEqual(invalid_summary["range"], "today")

            daily = store.query_daily(
                start_date=from_day, end_date=to_day
            )
            self.assertEqual(daily["range"], "custom")
            self.assertEqual(
                [item["day"] for item in daily["days"]],
                [record_days[1]],
            )

            models = store.query_models(
                start_date=from_day, end_date=to_day
            )
            self.assertEqual(
                sum(item["total_tokens"] for item in models["models"]),
                2000,
            )
            self.assertEqual(
                [
                    item["token_label"]
                    for item in models["filters"]["tokens"]
                ],
                ["alice"],
            )

            ts_data = store.query_timeseries(
                "30d",
                "day",
                "tokens",
                "provider",
                start_date=from_day,
                end_date=to_day,
            )
            self.assertEqual(ts_data["range"], "custom")
            self.assertEqual(ts_data["buckets"][0], from_day)
            self.assertEqual(ts_data["buckets"][-1], to_day)
            self.assertEqual(len(ts_data["buckets"]), 4)
            self.assertEqual(sum(ts_data["totals"]), 2000)

            monthly = store.query_timeseries(
                "30d",
                "month",
                "tokens",
                "provider",
                start_date=from_day,
                end_date=to_day,
            )
            self.assertEqual(monthly["buckets"][0], from_day[:7])
            self.assertEqual(monthly["buckets"][-1], to_day[:7])
            self.assertEqual(sum(monthly["totals"]), 2000)

            recent = store.query_recent(
                10,
                range_key="30d",
                start_date=from_day,
                end_date=to_day,
            )
            self.assertEqual(len(recent["events"]), 1)
            self.assertEqual(recent["events"][0]["total_tokens"], 2000)

    def test_token_label_filters_and_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(
                Path(tmp) / "usage.db",
                enabled=True,
            )
            self.addCleanup(store.close)
            records = (
                ("alice", "primary", "primary/model-a", 1000),
                ("alice", "primary", "primary/model-a", 500),
                ("bob", "secondary", "secondary/model-b", 2000),
                (None, "primary", "primary/model-a", 300),
            )
            for token_label, provider, model, tokens in records:
                kwargs = {}
                if token_label is not None:
                    kwargs["token_label"] = token_label
                store.record(
                    provider=provider,
                    canonical_model=model,
                    upstream_model=model.split("/", 1)[1],
                    route="/v1/responses",
                    client="codex",
                    status=200,
                    duration_ms=100,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=tokens,
                        uncached_input_tokens=tokens,
                        total_tokens=tokens,
                    ),
                    **kwargs,
                )
            store.flush()

            summary = store.query_summary("today", token_label="alice")
            self.assertEqual(summary["total_requests"], 2)
            self.assertEqual(summary["total_tokens"], 1500)
            self.assertEqual(summary["today"]["total_tokens"], 1500)

            models = store.query_models("today", token_label="alice")
            self.assertEqual(len(models["models"]), 1)
            self.assertEqual(models["models"][0]["model"], "primary/model-a")
            self.assertEqual(
                {
                    item["token_label"]
                    for item in models["filters"]["tokens"]
                },
                {"alice", "bob", "legacy"},
            )

            daily = store.query_daily("today", token_label="bob")
            self.assertEqual(len(daily["days"]), 1)
            self.assertEqual(daily["days"][0]["total_tokens"], 2000)

            ts_data = store.query_timeseries(
                "today",
                "day",
                "tokens",
                "provider",
                token_label="alice",
            )
            self.assertEqual(sum(ts_data["totals"]), 1500)

            recent = store.query_recent(10, token_label="alice")
            self.assertEqual(len(recent["events"]), 2)
            self.assertTrue(
                all(
                    event["token_label"] == "alice"
                    for event in recent["events"]
                )
            )

    def test_recent_pagination(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = gw_stats.StatsStore(
                Path(tmp) / "usage.db",
                enabled=True,
            )
            self.addCleanup(store.close)
            base = 1_700_000_000.0
            records = (
                ("primary", "primary/model-a", 100, 200),
                ("deepseek", "deepseek/model-a", 200, 500),
                ("primary", "primary/model-a", 300, 200),
                ("deepseek", "deepseek/model-a", 400, 200),
                ("primary", "primary/model-a", 500, 200),
            )
            for index, (provider, model, tokens, status) in enumerate(records):
                store.record(
                    provider=provider,
                    canonical_model=model,
                    upstream_model=model.split("/", 1)[1],
                    route="/v1/responses",
                    client="codex",
                    status=status,
                    duration_ms=100,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=tokens,
                        uncached_input_tokens=tokens,
                        total_tokens=tokens,
                    ),
                    request_id=f"req-{index}",
                    ts=base + index,
                )
            store.flush()

            first = store.query_recent(limit=2, offset=0)
            self.assertEqual(first["total"], 5)
            self.assertEqual(first["limit"], 2)
            self.assertEqual(first["offset"], 0)
            self.assertTrue(first["has_more"])
            self.assertEqual(
                [event["total_tokens"] for event in first["events"]],
                [500, 400],
            )

            second = store.query_recent(limit=2, offset=2)
            self.assertEqual(second["total"], 5)
            self.assertEqual(second["offset"], 2)
            self.assertTrue(second["has_more"])
            self.assertEqual(
                [event["total_tokens"] for event in second["events"]],
                [300, 200],
            )

            last = store.query_recent(limit=2, offset=4)
            self.assertEqual(last["total"], 5)
            self.assertFalse(last["has_more"])
            self.assertEqual(
                [event["total_tokens"] for event in last["events"]],
                [100],
            )

            filtered = store.query_recent(
                limit=2, offset=0, provider="primary"
            )
            self.assertEqual(filtered["total"], 3)
            self.assertTrue(filtered["has_more"])
            self.assertEqual(
                [event["total_tokens"] for event in filtered["events"]],
                [500, 300],
            )

            failed = store.query_recent(limit=10, result="error")
            self.assertEqual(failed["total"], 1)
            self.assertEqual(
                [event["total_tokens"] for event in failed["events"]],
                [200],
            )
            succeeded = store.query_recent(limit=10, result="ok")
            self.assertEqual(succeeded["total"], 4)
            self.assertTrue(
                all(event["ok"] for event in succeeded["events"])
            )

            by_request = store.query_recent(
                limit=10, request_id="req-3"
            )
            self.assertEqual(by_request["total"], 1)
            self.assertEqual(
                by_request["events"][0]["request_id"], "req-3"
            )
            self.assertEqual(
                by_request["events"][0]["total_tokens"], 400
            )

    def test_request_content_compression_truncation_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            store = gw_stats.StatsStore(
                db_path,
                retention_days=90,
                enabled=True,
                record_content=True,
                content_retention_days=1,
                content_max_bytes=32,
                content_max_rows=2,
            )
            self.addCleanup(store.close)
            now = time.time()
            long_body = '{"input":"' + "x" * 100 + '"}'

            def record(
                request_id: str,
                ts: float,
                reasoning_effort: str = "",
            ) -> None:
                store.record(
                    provider="primary",
                    canonical_model="primary/model-a",
                    upstream_model="model-a",
                    route="/v1/responses",
                    client="codex",
                    status=200,
                    duration_ms=10,
                    metrics=gw_stats.UsageMetrics(
                        input_tokens=10,
                        uncached_input_tokens=10,
                        total_tokens=10,
                    ),
                    request_id=request_id,
                    reasoning_effort=reasoning_effort,
                    request_body=long_body,
                    upstream_request_body='{"model":"model-a"}',
                    upstream_response_body='{"raw":true}',
                    response_body='{"ok":true}',
                    ts=ts,
                )

            record("old", now - 2 * 86400)
            for index in range(3):
                record(f"new-{index}", now + index, "high")
            store.flush()
            store.prune_now()

            storage = store.query_storage()
            self.assertTrue(storage["records_enabled"])
            self.assertEqual(storage["records_rows"], 2)
            self.assertGreater(storage["records_bytes"], 0)
            self.assertEqual(storage["records_retention_days"], 1)
            self.assertEqual(storage["records_max_bytes"], 32)
            self.assertEqual(storage["records_max_rows"], 2)
            self.assertEqual(
                storage["records_max_total_bytes"],
                5 * 1024 * 1024 * 1024,
            )

            recent = store.query_recent(10)
            by_request = {
                event["request_id"]: event for event in recent["events"]
            }
            self.assertFalse(by_request["old"]["has_record"])
            self.assertTrue(by_request["new-2"]["has_record"])
            self.assertEqual(by_request["new-2"]["reasoning_effort"], "high")

            old_detail = store.query_request_detail(request_id="old")
            self.assertIsNotNone(old_detail)
            self.assertFalse(old_detail["record"]["available"])

            newest = store.query_request_detail(request_id="new-2")
            self.assertTrue(newest["records_enabled"])
            self.assertTrue(newest["record"]["available"])
            self.assertEqual(newest["event"]["reasoning_effort"], "high")
            self.assertTrue(newest["record"]["request_truncated"])
            self.assertEqual(newest["record"]["request_size"], len(long_body))
            self.assertEqual(
                len(newest["record"]["request_body"].encode("utf-8")), 32
            )
            self.assertEqual(
                newest["record"]["upstream_request_body"],
                '{"model":"model-a"}',
            )
            self.assertEqual(
                newest["record"]["upstream_response_body"],
                '{"raw":true}',
            )
            self.assertFalse(
                newest["record"]["upstream_response_truncated"]
            )
            self.assertEqual(
                newest["record"]["response_body"], '{"ok":true}'
            )

            conn = sqlite3.connect(str(db_path))
            try:
                blob = conn.execute(
                    """
                    SELECT request_body FROM request_records
                    WHERE event_id = ?
                    """,
                    (newest["event"]["id"],),
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertIsInstance(blob, bytes)
            self.assertNotIn(b'{"input"', blob)

    def test_request_content_total_bytes_cap_prunes_oldest(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            store = gw_stats.StatsStore(
                db_path,
                enabled=True,
                record_content=True,
                content_retention_days=90,
                content_max_bytes=0,
                content_max_rows=0,
                content_max_total_bytes=5 * 1024 * 1024,
            )
            self.addCleanup(store.close)
            now = time.time()
            for index in range(4):
                store.record(
                    provider="primary",
                    canonical_model="primary/model-a",
                    upstream_model="model-a",
                    route="/v1/responses",
                    client="codex",
                    status=200,
                    duration_ms=10,
                    request_id=f"cap-{index}",
                    request_body=(
                        f'{{"i":{index},"pad":"'
                        + ("abcdef" * (200 + index * 50))
                        + '"}}'
                    ),
                    ts=now + index,
                )
            store.flush()
            conn = sqlite3.connect(str(db_path))
            try:
                sizes = [
                    int(row[0] or 0)
                    for row in conn.execute(
                        """
                        SELECT COALESCE(LENGTH(request_body), 0) +
                               COALESCE(LENGTH(upstream_request_body), 0) +
                               COALESCE(LENGTH(upstream_response_body), 0) +
                               COALESCE(LENGTH(response_body), 0)
                        FROM request_records
                        ORDER BY event_id ASC
                        """
                    )
                ]
            finally:
                conn.close()
            self.assertEqual(len(sizes), 4)
            store.content_max_total_bytes = sizes[2] + sizes[3] + 1
            store.prune_now()

            storage = store.query_storage()
            self.assertEqual(storage["records_rows"], 2)
            self.assertLessEqual(
                storage["records_bytes"],
                store.content_max_total_bytes,
            )
            for index in (0, 1):
                detail = store.query_request_detail(
                    request_id=f"cap-{index}"
                )
                self.assertIsNotNone(detail)
                self.assertFalse(detail["record"]["available"])
            for index in (2, 3):
                detail = store.query_request_detail(
                    request_id=f"cap-{index}"
                )
                self.assertIsNotNone(detail)
                self.assertTrue(detail["record"]["available"])

    def test_request_content_total_bytes_cap_enforced_on_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            cap = 500
            store = gw_stats.StatsStore(
                db_path,
                enabled=True,
                record_content=True,
                content_retention_days=90,
                content_max_bytes=0,
                content_max_rows=0,
                content_max_total_bytes=cap,
            )
            self.addCleanup(store.close)
            seed = random.Random(7)
            now = time.time()
            for index in range(5):
                payload = "".join(
                    seed.choice(
                        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                        "0123456789"
                    )
                    for _ in range(200)
                )
                store.record(
                    provider="primary",
                    canonical_model="primary/model-a",
                    upstream_model="model-a",
                    route="/v1/responses",
                    client="codex",
                    status=200,
                    duration_ms=10,
                    request_id=f"write-cap-{index}",
                    request_body=payload,
                    ts=now + index,
                )
            store.flush()

            storage = store.query_storage()
            self.assertGreater(storage["records_rows"], 0)
            self.assertLess(storage["records_rows"], 5)
            self.assertLessEqual(storage["records_bytes"], cap)
            oldest = store.query_request_detail(request_id="write-cap-0")
            newest = store.query_request_detail(request_id="write-cap-4")
            self.assertFalse(oldest["record"]["available"])
            self.assertTrue(newest["record"]["available"])

    def test_request_content_recording_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            store = gw_stats.StatsStore(
                Path(tmp) / "disabled.db",
                enabled=False,
                record_content=True,
            )
            self.assertFalse(store.record_content)

            store = gw_stats.StatsStore(
                db_path,
                enabled=True,
                record_content=False,
            )
            self.addCleanup(store.close)
            store.record(
                provider="primary",
                canonical_model="primary/model-a",
                upstream_model="model-a",
                route="/v1/responses",
                client="codex",
                status=200,
                duration_ms=10,
                request_id="no-content",
                request_body='{"input":"secret"}',
                response_body='{"output":"secret"}',
            )
            store.flush()
            storage = store.query_storage()
            self.assertFalse(storage["records_enabled"])
            self.assertEqual(storage["records_rows"], 0)
            detail = store.query_request_detail(request_id="no-content")
            self.assertIsNotNone(detail)
            self.assertFalse(detail["records_enabled"])
            self.assertFalse(detail["record"]["available"])
            self.assertEqual(detail["record"]["request_body"], "")

    def test_payload_helpers_unlimited_and_utf8_safe_truncation(self):
        blob, size, truncated = gw_payloads.encode_payload("你好世界", 0)
        self.assertFalse(truncated)
        self.assertEqual(size, 12)
        self.assertEqual(gw_payloads.decode_payload(blob), "你好世界")

        blob, size, truncated = gw_payloads.encode_payload("你好世界", 4)
        self.assertTrue(truncated)
        self.assertEqual(size, 12)
        self.assertEqual(gw_payloads.decode_payload(blob), "你")

        buffer = gw_proxy._PayloadBuffer(0)
        buffer.feed(b"hello")
        self.assertEqual(buffer.text(), "hello")

    def test_request_id_schema_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            legacy_sql = gw_stats.StatsStore.SCHEMA_SQL.replace(
                "        request_id TEXT NOT NULL DEFAULT '',\n", ""
            )
            self.assertNotIn("request_id", legacy_sql)
            day, month = gw_stats.local_day_month()
            conn = sqlite3.connect(str(db_path))
            try:
                conn.executescript(legacy_sql)
                conn.execute(
                    """
                    INSERT INTO usage_events
                        (ts, day, month, provider, model, upstream_model, route,
                         client, status, ok, total_tokens)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        time.time(),
                        day,
                        month,
                        "primary",
                        "primary/model-a",
                        "model-a",
                        "/v1/responses",
                        "codex",
                        200,
                        1,
                        123,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            store = gw_stats.StatsStore(db_path, enabled=True)
            self.addCleanup(store.close)
            recent = store.query_recent(10)
            self.assertEqual(len(recent["events"]), 1)
            self.assertEqual(recent["events"][0]["request_id"], "")
            self.assertEqual(recent["events"][0]["total_tokens"], 123)

    def test_forwarded_schema_migration_preserves_legacy_quota_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            legacy_schema = gw_stats.StatsStore.SCHEMA_SQL.replace(
                "        forwarded INTEGER NOT NULL DEFAULT 0,\n", ""
            )
            self.assertNotIn("forwarded", legacy_schema)
            day, month = gw_stats.local_day_month()
            conn = sqlite3.connect(str(db_path))
            try:
                conn.executescript(legacy_schema)
                for status in (200, 429):
                    conn.execute(
                        """
                        INSERT INTO usage_events
                            (ts, day, month, provider, model, upstream_model,
                             route, client, status, ok, total_tokens)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            time.time(),
                            day,
                            month,
                            "primary",
                            "primary/model-a",
                            "model-a",
                            "/v1/responses",
                            "codex",
                            status,
                            1 if status == 200 else 0,
                            123 if status == 200 else 0,
                        ),
                    )
                conn.commit()
            finally:
                conn.close()

            store = gw_stats.StatsStore(db_path, enabled=True)
            self.addCleanup(store.close)
            quotas = store.query_quotas()
            self.assertEqual(quotas["month_usage"]["requests"], 1)
            self.assertEqual(quotas["month_usage"]["tokens"], 123)

    def test_request_record_schema_migration_adds_upstream_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "usage.db"
            legacy_schema = gw_stats.StatsStore.SCHEMA_SQL
            for line in (
                "        upstream_response_body BLOB,\n",
                "        upstream_response_size INTEGER NOT NULL DEFAULT 0,\n",
                "        upstream_response_truncated INTEGER NOT NULL DEFAULT 0,\n",
            ):
                legacy_schema = legacy_schema.replace(line, "")
            self.assertNotIn("upstream_response_body", legacy_schema)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.executescript(legacy_schema)
            finally:
                conn.close()

            store = gw_stats.StatsStore(db_path, enabled=True)
            self.addCleanup(store.close)
            conn = sqlite3.connect(str(db_path))
            try:
                columns = {
                    row[1]
                    for row in conn.execute(
                        "PRAGMA table_info(request_records)"
                    )
                }
            finally:
                conn.close()
            self.assertIn("upstream_response_body", columns)
            self.assertIn("upstream_response_size", columns)
            self.assertIn("upstream_response_truncated", columns)

    def test_catalog_fetch_failure_is_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "listen": {"host": "127.0.0.1", "port": _free_port()},
                        "codex_catalog_path": str(root / "models.json"),
                        "providers": [
                            {
                                "id": "primary",
                                "prefix": "primary/",
                                "base_url": "http://127.0.0.1:1/v1",
                                "catalog_url": "http://127.0.0.1:1/catalog.json",
                                "models_url": "http://127.0.0.1:1/models",
                            }
                        ],
                        "stats": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            syncer = gw_catalog.CatalogSyncer(gw_config.Config(config_path))
            with mock.patch.object(
                gw_catalog.urllib.request,
                "urlopen",
                side_effect=OSError("upstream down"),
            ) as urlopen, mock.patch.object(gw_catalog.LOG, "warning"):
                self.assertEqual(
                    syncer._fetch_provider_catalog_models(force=False), []
                )
                self.assertEqual(
                    syncer._fetch_provider_catalog_models(force=False), []
                )
                self.assertEqual(urlopen.call_count, 2)
                syncer.sync(force=False)
                syncer.sync(force=False)
                self.assertEqual(urlopen.call_count, 2)
                self.assertEqual(
                    syncer.sync_models(force=False), {"primary": []}
                )
                self.assertEqual(
                    syncer.sync_models(force=False), {"primary": []}
                )
                self.assertEqual(urlopen.call_count, 2)

    def test_catalog_prefers_discovered_model_metadata(self):
        provider = gw_providers.ProviderSpec(
            id="deepseek",
            display_name="DeepSeek",
            kind="http",
            prefix="deepseek/",
            static_models=[
                {
                    "id": "deepseek-flash",
                    "display_name": "Local Fallback",
                    "context_window": 1000,
                }
            ],
        )
        entries = gw_providers.build_static_provider_catalog_entries(
            provider,
            [
                {
                    "id": "deepseek-flash",
                    "display_name": "DeepSeek-V4.1-Flash",
                    "context_window": 1048576,
                    "max_context_window": 1048576,
                    "input_modalities": ["text", "image"],
                    "default_reasoning_level": "high",
                    "supported_reasoning_levels": [
                        {"effort": "low", "description": "low"},
                        {"effort": "high", "description": "high"},
                        {"effort": "max", "description": "max"},
                    ],
                }
            ],
        )
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["slug"], "deepseek/deepseek-flash")
        self.assertEqual(
            entry["display_name"], "deepseek/deepseek-flash"
        )
        self.assertEqual(entry["context_window"], 1048576)
        self.assertEqual(entry["max_context_window"], 1048576)
        self.assertEqual(entry["input_modalities"], ["text", "image"])
        self.assertEqual(entry["default_reasoning_level"], "high")
        self.assertEqual(
            [item["effort"] for item in entry["supported_reasoning_levels"]],
            ["low", "high", "max"],
        )

    def test_discovered_vendor_limits_override_static_metadata(self):
        provider = gw_providers.ProviderSpec(
            id="openrouter",
            display_name="OpenRouter",
            kind="http",
            prefix="openrouter/",
            static_models=[
                {
                    "id": "shared",
                    "context_window": 1000,
                    "max_output_tokens": 1000,
                }
            ],
        )
        entries = gw_providers.build_static_provider_catalog_entries(
            provider,
            [
                {
                    "id": "shared",
                    "context_length": 200000,
                    "top_provider": {"max_completion_tokens": 8192},
                }
            ],
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["context_window"], 200000)
        self.assertEqual(entries[0]["max_context_window"], 200000)
        self.assertEqual(entries[0]["max_output_tokens"], 8192)

    def test_catalog_reasoning_metadata_normalizes_aliases(self):
        provider = gw_providers.ProviderSpec(
            id="custom",
            display_name="Custom",
            kind="http",
            prefix="custom/",
        )
        entries = gw_catalog.CatalogSyncer._normalize_catalog_models(
            None,
            provider,
            [
                {
                    "slug": "custom/MiniMax-M4",
                    "effort": {
                        "supported_levels": ["low", "high", "max"],
                        "default_level": "max",
                    },
                }
            ],
        )
        self.assertEqual(
            [item["effort"] for item in entries[0]["supported_reasoning_levels"]],
            ["low", "high", "max"],
        )
        self.assertEqual(entries[0]["default_reasoning_level"], "max")

    def test_discovered_models_replace_stale_static_models(self):
        provider = gw_providers.ProviderSpec(
            id="deepseek",
            display_name="DeepSeek",
            kind="http",
            prefix="deepseek/",
            static_models=[
                {"id": "deepseek-chat"},
                {"id": "deepseek-flash", "context_window": 1000},
            ],
        )
        discovered = gw_providers.build_static_provider_catalog_entries(
            provider,
            [
                {
                    "id": "deepseek-flash",
                    "context_window": 1048576,
                }
            ],
        )
        self.assertEqual(
            [entry["slug"] for entry in discovered],
            ["deepseek/deepseek-flash"],
        )
        self.assertEqual(discovered[0]["context_window"], 1048576)

        fallback = gw_providers.build_static_provider_catalog_entries(
            provider,
            [],
        )
        self.assertEqual(
            {entry["slug"] for entry in fallback},
            {"deepseek/deepseek-chat", "deepseek/deepseek-flash"},
        )

    def test_normalize_provider_model_preserves_upstream_metadata(self):
        entry = gw_catalog.CatalogSyncer._normalize_provider_model(
            {
                "id": "deepseek-flash",
                "name": "DeepSeek-V4.1-Flash",
                "context_window": 1048576,
                "max_output_tokens": 393216,
                "input_modalities": ["text", "image"],
                "output_modalities": ["text"],
                "supported_reasoning_levels": ["low", "high", "max"],
                "default_reasoning_level": "high",
                "supports_parallel_tool_calls": True,
            }
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry["display_name"], "DeepSeek-V4.1-Flash")
        self.assertEqual(entry["context_window"], 1048576)
        self.assertEqual(entry["max_context_window"], 1048576)
        self.assertEqual(entry["max_output_tokens"], 393216)
        self.assertEqual(entry["output_modalities"], ["text"])
        self.assertEqual(
            [level["effort"] for level in entry["supported_reasoning_levels"]],
            ["low", "high", "max"],
        )
        self.assertEqual(entry["default_reasoning_level"], "high")
        self.assertTrue(entry["supports_parallel_tool_calls"])

    def test_normalize_provider_model_maps_context_aliases(self):
        cases = [
            (
                {
                    "id": "openrouter",
                    "context_length": 200000,
                    "top_provider": {"max_completion_tokens": 8192},
                },
                200000,
                8192,
            ),
            (
                {
                    "id": "openrouter-top",
                    "top_provider": {
                        "context_length": 500000,
                        "max_completion_tokens": 32000,
                    },
                },
                500000,
                32000,
            ),
            (
                {
                    "id": "anthropic",
                    "max_input_tokens": 200000,
                    "max_tokens": 8192,
                },
                200000,
                8192,
            ),
            (
                {
                    "id": "gemini",
                    "inputTokenLimit": 1000000,
                    "outputTokenLimit": 65536,
                },
                1000000,
                65536,
            ),
            (
                {
                    "id": "gemini-snake",
                    "input_token_limit": 1000000,
                    "output_token_limit": 65536,
                },
                1000000,
                65536,
            ),
            (
                {"id": "mistral", "max_context_length": 128000},
                128000,
                None,
            ),
            (
                {"id": "together", "context_length": 64000},
                64000,
                None,
            ),
            (
                {"id": "fireworks", "contextLength": 131072},
                131072,
                None,
            ),
            (
                {"id": "xai", "max_prompt_length": 262144},
                262144,
                None,
            ),
        ]
        for item, context_window, max_output_tokens in cases:
            with self.subTest(model=item["id"]):
                entry = gw_catalog.CatalogSyncer._normalize_provider_model(
                    item
                )
                self.assertEqual(entry["context_window"], context_window)
                self.assertEqual(
                    entry["max_context_window"], context_window
                )
                if max_output_tokens is None:
                    self.assertNotIn("max_output_tokens", entry)
                else:
                    self.assertEqual(
                        entry["max_output_tokens"], max_output_tokens
                    )

    def test_normalize_provider_model_prefers_canonical_token_limits(self):
        entry = gw_catalog.CatalogSyncer._normalize_provider_model(
            {
                "id": "canonical",
                "context_window": 1048576,
                "context_length": 1000,
                "max_output_tokens": 393216,
                "max_tokens": 2048,
            }
        )
        self.assertEqual(entry["context_window"], 1048576)
        self.assertEqual(entry["max_context_window"], 1048576)
        self.assertEqual(entry["max_output_tokens"], 393216)

        mirrored = gw_catalog.CatalogSyncer._normalize_provider_model(
            {"id": "mirrored", "max_context_window": 500000}
        )
        self.assertEqual(mirrored["context_window"], 500000)
        self.assertEqual(mirrored["max_context_window"], 500000)

    def test_model_metadata_adapters_are_isolated_per_provider(self):
        item = {
            "id": "mixed",
            "context_length": 200000,
            "top_provider": {"max_completion_tokens": 8192},
            "max_input_tokens": 100000,
            "max_tokens": 4096,
        }
        anthropic = gw_catalog.CatalogSyncer._normalize_provider_model(
            item, "anthropic"
        )
        self.assertEqual(anthropic["context_window"], 100000)
        self.assertEqual(anthropic["max_context_window"], 100000)
        self.assertEqual(anthropic["max_output_tokens"], 4096)

        openrouter = gw_catalog.CatalogSyncer._normalize_provider_model(
            item, "openrouter"
        )
        self.assertEqual(openrouter["context_window"], 200000)
        self.assertEqual(openrouter["max_output_tokens"], 8192)

        gemini = gw_catalog.CatalogSyncer._normalize_provider_model(
            item, "gemini"
        )
        self.assertNotIn("context_window", gemini)
        self.assertNotIn("max_output_tokens", gemini)

        auto = gw_catalog.CatalogSyncer._normalize_provider_model(item)
        self.assertEqual(auto["context_window"], 200000)
        self.assertEqual(auto["max_output_tokens"], 8192)

    def test_model_metadata_adapter_resolution(self):
        openrouter = gw_providers.parse_provider_dict(
            {
                "id": "openrouter",
                "base_url": "http://openrouter.invalid/v1",
            }
        )
        self.assertEqual(openrouter.model_metadata_adapter, "openrouter")

        custom = gw_providers.parse_provider_dict(
            {
                "id": "custom",
                "base_url": "http://custom.invalid/v1",
            }
        )
        self.assertEqual(custom.model_metadata_adapter, "auto")

        explicit = gw_providers.parse_provider_dict(
            {
                "id": "custom",
                "base_url": "http://custom.invalid/v1",
                "model_metadata_adapter": "openrouter",
            }
        )
        self.assertEqual(explicit.model_metadata_adapter, "openrouter")

    def test_model_metadata_field_map_is_configurable(self):
        provider = gw_providers.parse_provider_dict(
            {
                "id": "custom",
                "base_url": "http://custom.invalid/v1",
                "model_metadata": {
                    "adapter": "auto",
                    "fields": {
                        "context_window": ["contextWindow", "context_length"],
                        "max_output_tokens": ["maxOutputTokens"],
                        "supported_reasoning_levels": [
                            "effort.supported_levels"
                        ],
                        "default_reasoning_level": ["effort.default_level"],
                    },
                },
            }
        )
        assert provider is not None
        entry = gw_catalog.CatalogSyncer._normalize_provider_model(
            {
                "id": "custom-model",
                "contextWindow": 123456,
                "maxOutputTokens": 4096,
                "effort": {
                    "supported_levels": ["low", "high", "max"],
                    "default_level": "max",
                },
            },
            provider.model_metadata_adapter,
            provider.model_metadata_fields,
        )
        assert entry is not None
        self.assertEqual(entry["context_window"], 123456)
        self.assertEqual(entry["max_context_window"], 123456)
        self.assertEqual(entry["max_output_tokens"], 4096)
        self.assertEqual(
            [item["effort"] for item in entry["supported_reasoning_levels"]],
            ["low", "high", "max"],
        )
        self.assertEqual(entry["default_reasoning_level"], "max")

    def test_models_dev_provider_metadata_conversion(self):
        entry = {
            "id": "gpt-6-sol",
            "modalities": {
                "input": [
                    "text",
                    "image/jpeg",
                    "image/png",
                    "application/pdf",
                ],
                "output": ["text"],
            },
            "capabilities": {
                "reasoning": {
                    "supported": True,
                    "default": {"type": "effort", "value": "max"},
                    "effort": [
                        "none",
                        "low",
                        "medium",
                        "high",
                        "xhigh",
                        "max",
                    ],
                }
            },
            "limit": {
                "context": 1050000,
                "input": 922000,
                "output": 128000,
            },
            "cost": {
                "text": {
                    "input": {
                        "price": 2,
                        "cache": {
                            "read": 0.2,
                            "write": {"30m": 2.5, "12h": 5},
                        },
                        "overrides": [
                            {
                                "when": {"context": {"gt": 272000}},
                                "price": 4,
                                "cache": {
                                    "read": 0.4,
                                    "write": {"30m": 5},
                                },
                            }
                        ],
                    },
                    "output": {
                        "price": 10,
                        "overrides": [
                            {
                                "when": {"context": {"gt": 272000}},
                                "price": 15,
                            }
                        ],
                    },
                }
            },
        }
        metadata = gw_model_sources.normalize_models_dev_model(entry)
        self.assertEqual(metadata["context_window"], 1050000)
        self.assertEqual(metadata["max_output_tokens"], 128000)
        self.assertEqual(
            metadata["input_modalities"], ["text", "image", "pdf"]
        )
        self.assertEqual(metadata["output_modalities"], ["text"])
        self.assertEqual(
            metadata["supported_reasoning_levels"],
            ["none", "low", "medium", "high", "xhigh", "max"],
        )
        self.assertEqual(metadata["default_reasoning_level"], "max")
        pricing = metadata["pricing"]
        self.assertEqual(pricing["currency"], "USD")
        self.assertEqual(pricing["input"], 2)
        self.assertEqual(pricing["output"], 10)
        self.assertEqual(pricing["cache_read"], 0.2)
        self.assertEqual(pricing["cache_write"], 2.5)
        self.assertEqual(len(pricing["tiers"]), 2)
        self.assertEqual(pricing["tiers"][0]["max_input_tokens"], 272000)
        self.assertEqual(pricing["tiers"][0]["input"], 2)
        self.assertEqual(pricing["tiers"][1]["input"], 4)
        self.assertEqual(pricing["tiers"][1]["output"], 15)

    def test_models_dev_model_array_and_fallback(self):
        provider_models = [
            {
                "id": "gpt-5.2",
                "limit": {"context": 400000, "output": 128000},
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "capabilities": {
                    "reasoning": {
                        "supported": True,
                        "effort": ["none", "low", "medium", "high", "xhigh"],
                    }
                },
            }
        ]
        snapshot = gw_model_sources.find_models_dev_model(
            provider_models, "gpt-5.2-2025-12-11"
        )
        assert snapshot is not None
        self.assertEqual(snapshot["context_window"], 400000)
        self.assertEqual(
            snapshot["supported_reasoning_levels"],
            ["none", "low", "medium", "high", "xhigh"],
        )

        model_toml = """
        schema = 2
        name = "GPT-5.3 Codex Spark"

        [modalities]
        input = ["text", "image/png", "application/pdf"]
        output = ["text"]

        [capabilities]
        reasoning = { supported = true }

        [limit]
        context = 128_000
        output = 32_000
        """
        metadata = gw_model_sources.resolve_model_metadata(
            "gpt-5.3-codex-spark",
            provider_models=provider_models,
            model_toml=model_toml,
        )
        self.assertEqual(metadata["context_window"], 128000)
        self.assertEqual(metadata["max_output_tokens"], 32000)
        self.assertEqual(
            metadata["input_modalities"], ["text", "image", "pdf"]
        )

    def test_litellm_metadata_conversion(self):
        entry = {
            "max_input_tokens": 128000,
            "max_output_tokens": 128000,
            "supports_vision": True,
            "supports_pdf_input": True,
            "supports_reasoning": True,
            "supports_xhigh_reasoning_effort": True,
            "supports_max_reasoning_effort": True,
            "input_cost_per_token": 1.75e-6,
            "output_cost_per_token": 1.4e-5,
            "cache_read_input_token_cost": 1.75e-7,
            "cache_creation_input_token_cost": 2e-6,
            "input_cost_per_token_above_272k_tokens": 3.5e-6,
            "output_cost_per_token_above_272k_tokens": 2.1e-5,
        }
        metadata = gw_model_sources.normalize_litellm_entry(entry)
        self.assertEqual(metadata["context_window"], 128000)
        self.assertEqual(metadata["max_output_tokens"], 128000)
        self.assertEqual(
            metadata["input_modalities"], ["text", "image", "pdf"]
        )
        self.assertEqual(
            metadata["supported_reasoning_levels"],
            ["low", "medium", "high", "xhigh", "max"],
        )
        pricing = metadata["pricing"]
        self.assertEqual(pricing["input"], 1.75)
        self.assertEqual(pricing["output"], 14.0)
        self.assertEqual(pricing["cache_read"], 0.175)
        self.assertEqual(pricing["cache_write"], 2.0)
        self.assertEqual(pricing["tiers"][0]["max_input_tokens"], 272000)
        self.assertEqual(pricing["tiers"][1]["input"], 3.5)

    def test_metadata_resolution_uses_provider_then_model_then_litellm(self):
        provider_models = {
            "models": {
                "gpt-5.2": {
                    "limit": {"context": 400000, "output": 128000},
                    "modalities": {
                        "input": ["text", "image"],
                        "output": ["text"],
                    },
                }
            }
        }
        litellm_entry = {
            "max_input_tokens": 272000,
            "max_output_tokens": 64000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 1.75e-6,
            "output_cost_per_token": 1.4e-5,
        }
        metadata = gw_model_sources.resolve_model_metadata(
            "gpt-5.2",
            provider_models=provider_models,
            litellm_entry=litellm_entry,
        )
        self.assertEqual(metadata["context_window"], 400000)
        self.assertEqual(metadata["max_output_tokens"], 128000)
        self.assertEqual(
            metadata["supported_reasoning_levels"],
            ["low", "medium", "high"],
        )
        self.assertEqual(metadata["pricing"]["input"], 1.75)

        entry = gw_model_sources.to_provider_model_entry(
            "gpt-5.2", metadata
        )
        self.assertEqual(entry["id"], "gpt-5.2")
        self.assertEqual(entry["context_window"], 400000)
        self.assertEqual(entry["max_output_tokens"], 128000)
        pricing_entry = gw_model_sources.to_pricing_entry(metadata)
        assert pricing_entry is not None
        self.assertEqual(pricing_entry["input"], 1.75)
        self.assertEqual(pricing_entry["currency"], "USD")

    def test_litellm_markdown_conversion(self):
        markdown = """
# GPT-6 Sol API Pricing

GPT-6 Sol costs $2.00 per 1M input tokens and $10.00 per 1M output tokens on OpenAI, with cache reads at $0.20 and cache writes at $2.50 per 1M tokens.

- Context window: 922,000 tokens
- Max output: 128,000 tokens

## Features

Supported: Function calling, Structured output, Image input, PDF input, Reasoning.
"""
        metadata = gw_model_sources.normalize_litellm_markdown(markdown)
        self.assertEqual(metadata["context_window"], 922000)
        self.assertEqual(metadata["max_output_tokens"], 128000)
        self.assertEqual(
            metadata["input_modalities"], ["text", "image", "pdf"]
        )
        self.assertEqual(metadata["pricing"]["input"], 2.0)
        self.assertEqual(metadata["pricing"]["cache_write"], 2.5)

    def test_reasoning_profile_registry_and_provider_config(self):
        registry = {
            "internal": {
                "base": "deepseek",
                "effort_map": {"low": "medium"},
                "reasoning_content": False,
                "default_effort": "low",
            }
        }
        provider = gw_providers.parse_provider_dict(
            {
                "id": "custom",
                "base_url": "http://custom.invalid/v1",
                "reasoning_profile": "internal",
            },
            reasoning_profiles=registry,
        )
        assert provider is not None
        profile = provider.reasoning_profile
        self.assertEqual(profile.effort_map["low"], "medium")
        self.assertEqual(profile.effort_map["medium"], "high")
        self.assertFalse(profile.reasoning_content)
        self.assertEqual(profile.default_effort, "low")

        override = provider.reasoning_profile_for(
            {"effort_map": {"max": "high"}, "preserve_unknown_effort": True}
        )
        self.assertEqual(override.effort_map["max"], "high")
        self.assertTrue(override.preserve_unknown_effort)

        deepseek = gw_providers.parse_provider_dict(
            {
                "id": "deepseek",
                "base_url": "http://deepseek.invalid",
            }
        )
        assert deepseek is not None
        self.assertTrue(deepseek.reasoning_profile.reasoning_content)
        self.assertEqual(
            deepseek.reasoning_profile.effort_map["medium"], "high"
        )

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "listen": {
                            "host": "127.0.0.1",
                            "port": _free_port(),
                        },
                        "codex_catalog_path": str(Path(tmp) / "models.json"),
                        "reasoning_profiles": registry,
                        "providers": [
                            {
                                "id": "custom",
                                "base_url": "http://custom.invalid/v1",
                                "reasoning_profile": "internal",
                            }
                        ],
                        "stats": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            config = gw_config.Config(config_path)
            self.assertEqual(
                config.providers[0].reasoning_profile.effort_map["low"],
                "medium",
            )

    def test_catalog_and_static_models_map_token_limit_aliases(self):
        provider = gw_providers.ProviderSpec(
            id="openrouter",
            display_name="OpenRouter",
            kind="http",
            prefix="openrouter/",
            static_models=[
                {
                    "id": "local",
                    "contextLength": 65536,
                    "max_output_tokens": 4096,
                }
            ],
        )
        static_entries = (
            gw_providers.build_static_provider_catalog_entries(provider, [])
        )
        self.assertEqual(static_entries[0]["context_window"], 65536)
        self.assertEqual(static_entries[0]["max_context_window"], 65536)
        self.assertEqual(static_entries[0]["max_output_tokens"], 4096)

        catalog_entries = (
            gw_catalog.CatalogSyncer._normalize_catalog_models(
                None,
                provider,
                [
                    {
                        "slug": "openai/gpt",
                        "context_length": 200000,
                        "max_completion_tokens": 8192,
                    }
                ],
            )
        )
        self.assertEqual(
            catalog_entries[0]["slug"], "openrouter/openai/gpt"
        )
        self.assertEqual(catalog_entries[0]["context_window"], 200000)
        self.assertEqual(catalog_entries[0]["max_context_window"], 200000)
        self.assertEqual(catalog_entries[0]["max_output_tokens"], 8192)

    def test_provider_model_defaults_apply_per_provider_without_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "listen": {
                            "host": "127.0.0.1",
                            "port": _free_port(),
                        },
                        "codex_catalog_path": str(root / "models.json"),
                        "model_cache_path": str(root / "cache.json"),
                        "providers": [
                            {
                                "id": "custom",
                                "prefix": "custom/",
                                "base_url": "http://custom.invalid/v1",
                                "models_url": (
                                    "http://custom.invalid/v1/models"
                                ),
                                "model_defaults": {
                                    "context_window": 1000000,
                                    "max_output_tokens": 8192,
                                    "reasoning_levels": [
                                        "low",
                                        "high",
                                        "max",
                                    ],
                                    "default_reasoning_level": "high",
                                },
                            },
                            {
                                "id": "deepseek",
                                "prefix": "deepseek/",
                                "base_url": "http://deepseek.invalid",
                                "models_url": "http://deepseek.invalid/models",
                                "model_defaults": {
                                    "context_window": 1000000
                                },
                            },
                            {
                                "id": "other",
                                "prefix": "other/",
                                "base_url": "http://other.invalid/v1",
                                "models_url": (
                                    "http://other.invalid/v1/models"
                                ),
                            },
                        ],
                        "stats": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            (root / "models.json").write_text(
                json.dumps(
                    {"models": [{"slug": "seed", "base_instructions": "base"}]}
                ),
                encoding="utf-8",
            )
            syncer = gw_catalog.CatalogSyncer(gw_config.Config(config_path))
            payloads = {
                "http://custom.invalid/v1/models": {
                    "data": [
                        {"id": "MiniMax-M4", "base_instructions": "base"},
                        {"id": "DeepSeek-Flash"},
                    ]
                },
                "http://deepseek.invalid/models": {
                    "data": [
                        {
                            "id": "deepseek-flash",
                            "context_window": 1048576,
                            "max_output_tokens": 393216,
                            "supported_reasoning_levels": [
                                "low",
                                "high",
                                "max",
                            ],
                            "default_reasoning_level": "max",
                        }
                    ]
                },
                "http://other.invalid/v1/models": {
                    "data": [{"id": "model-a"}]
                },
            }

            def fake_fetch(url, provider, cache=None):
                return payloads.get(url), "", "", False

            with mock.patch.object(
                syncer, "_fetch_json", side_effect=fake_fetch
            ):
                catalog = syncer.sync(force=True)

            by_slug = {
                item["slug"]: item for item in catalog["models"]
            }
            sub = by_slug["custom/MiniMax-M4"]
            self.assertEqual(sub["context_window"], 1000000)
            self.assertEqual(sub["max_context_window"], 1000000)
            self.assertEqual(sub["max_output_tokens"], 8192)
            self.assertEqual(
                [
                    item["effort"]
                    for item in sub["supported_reasoning_levels"]
                ],
                ["low", "high", "max"],
            )
            self.assertEqual(sub["default_reasoning_level"], "high")

            deepseek = by_slug["deepseek/deepseek-flash"]
            self.assertEqual(deepseek["context_window"], 1048576)
            self.assertEqual(deepseek["max_context_window"], 1048576)
            self.assertEqual(deepseek["max_output_tokens"], 393216)
            self.assertEqual(
                [
                    item["effort"]
                    for item in deepseek["supported_reasoning_levels"]
                ],
                ["low", "high", "max"],
            )
            self.assertEqual(deepseek["default_reasoning_level"], "max")

            other = by_slug["other/model-a"]
            self.assertEqual(other["context_window"], 272000)
            self.assertEqual(other["max_context_window"], 272000)
            self.assertNotIn("max_output_tokens", other)
            self.assertEqual(
                [
                    item["effort"]
                    for item in other["supported_reasoning_levels"]
                ],
                ["low", "medium", "high", "xhigh"],
            )

    def test_provider_reasoning_defaults_keep_upstream_capabilities(self):
        provider = gw_providers.parse_provider_dict(
            {
                "id": "custom",
                "base_url": "http://custom.invalid/v1",
                "model_defaults": {
                    "reasoning_levels": ["low", "high", "max"],
                    "default_reasoning_level": "high",
                },
            }
        )
        assert provider is not None
        self.assertEqual(
            [
                item["effort"]
                for item in provider.model_defaults[
                    "supported_reasoning_levels"
                ]
            ],
            ["low", "high", "max"],
        )
        self.assertEqual(
            provider.model_defaults["default_reasoning_level"], "high"
        )

        entries = [
            {
                "slug": "custom/declared",
                "supported_reasoning_levels": [
                    {"effort": "low", "description": "low"},
                    {"effort": "max", "description": "max"},
                ],
                "default_reasoning_level": "max",
            },
            {"slug": "custom/missing"},
        ]
        gw_providers.apply_provider_model_defaults(provider, entries)
        self.assertEqual(
            [
                item["effort"]
                for item in entries[0]["supported_reasoning_levels"]
            ],
            ["low", "max"],
        )
        self.assertEqual(entries[0]["default_reasoning_level"], "max")
        self.assertEqual(
            [
                item["effort"]
                for item in entries[1]["supported_reasoning_levels"]
            ],
            ["low", "high", "max"],
        )
        self.assertEqual(entries[1]["default_reasoning_level"], "high")

        fallback = gw_providers.parse_provider_dict(
            {
                "id": "custom",
                "base_url": "http://custom.invalid/v1",
                "model_defaults": {
                    "reasoning_levels": ["low", "max"],
                },
            }
        )
        assert fallback is not None
        self.assertEqual(
            fallback.model_defaults["default_reasoning_level"], "low"
        )

    def test_provider_cache_uses_model_slug_as_display_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "models.cache.json"
            cache_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "custom": {
                                "models": [
                                    {
                                        "slug": "custom/DeepSeek-Flash",
                                        "display_name": (
                                            "Custom MiniMax · DeepSeek-Flash"
                                        ),
                                        "visibility": "list",
                                        "base_instructions": "base",
                                    }
                                ],
                                "source_url": (
                                    "http://127.0.0.1:1/v1/models"
                                ),
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "listen": {
                            "host": "127.0.0.1",
                            "port": _free_port(),
                        },
                        "codex_catalog_path": str(root / "models.llm.json"),
                        "model_cache_path": str(cache_path),
                        "providers": [
                            {
                                "id": "custom",
                                "display_name": "Custom",
                                "prefix": "custom/",
                                "base_url": "http://127.0.0.1:1/v1",
                                "models_url": (
                                    "http://127.0.0.1:1/v1/models"
                                ),
                            }
                        ],
                        "stats": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            syncer = gw_catalog.CatalogSyncer(gw_config.Config(config_path))
            with mock.patch.object(
                gw_catalog.urllib.request,
                "urlopen",
                side_effect=OSError("upstream down"),
            ), mock.patch.object(gw_catalog.LOG, "warning"):
                catalog = syncer.sync(force=True)
            self.assertEqual(
                catalog["models"][0]["display_name"],
                "custom/DeepSeek-Flash",
            )

    def test_provider_cache_persists_and_survives_fetch_failure(self):
        class _Response:
            def __init__(self, payload: dict) -> None:
                self._body = json.dumps(payload).encode("utf-8")
                self.headers = {"ETag": '"v1"'}

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "_Response":
                return self

            def __exit__(self, *args: object) -> bool:
                return False

        payload = {
            "data": [
                {
                    "id": "deepseek-flash",
                    "name": "DeepSeek-V4.1-Flash",
                    "context_window": 1048576,
                    "base_instructions": "base",
                    "effort": {
                        "supported_levels": ["low", "high", "max"],
                        "default_level": "high",
                    },
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "listen": {"host": "127.0.0.1", "port": _free_port()},
                        "codex_catalog_path": str(root / "models.llm.json"),
                        "providers": [
                            {
                                "id": "deepseek",
                                "prefix": "deepseek/",
                                "base_url": "https://api.deepseek.com",
                                "models_url": "https://api.deepseek.com/models",
                            }
                        ],
                        "stats": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            (root / "models.llm.json").write_text(
                json.dumps(
                    {"models": [{"slug": "seed", "base_instructions": "base"}]}
                ),
                encoding="utf-8",
            )
            with mock.patch.object(
                gw_catalog.urllib.request,
                "urlopen",
                return_value=_Response(payload),
            ):
                first = gw_catalog.CatalogSyncer(gw_config.Config(config_path))
                catalog = first.sync(force=True)
                self.assertEqual(
                    [item["slug"] for item in catalog["models"]],
                    ["deepseek/deepseek-flash"],
                )
            cache_path = root / "models.llm.cache.json"
            self.assertTrue(cache_path.is_file())

            with mock.patch.object(
                gw_catalog.urllib.request,
                "urlopen",
                side_effect=OSError("upstream down"),
            ), mock.patch.object(gw_catalog.LOG, "warning"):
                second = gw_catalog.CatalogSyncer(gw_config.Config(config_path))
                catalog = second.sync(force=True)
                self.assertEqual(
                    [item["slug"] for item in catalog["models"]],
                    ["deepseek/deepseek-flash"],
                )
                self.assertEqual(
                    catalog["models"][0]["context_window"], 1048576
                )

    def test_conditional_refresh_uses_etag_and_keeps_cached_models(self):
        class _Response:
            def __init__(self, payload: dict) -> None:
                self._body = json.dumps(payload).encode("utf-8")
                self.headers = {"ETag": '"v1"'}

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "_Response":
                return self

            def __exit__(self, *args: object) -> bool:
                return False

        payload = {
            "data": [
                {"id": "deepseek-flash", "context_window": 1048576}
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "listen": {"host": "127.0.0.1", "port": _free_port()},
                        "codex_catalog_path": str(root / "models.llm.json"),
                        "providers": [
                            {
                                "id": "deepseek",
                                "prefix": "deepseek/",
                                "base_url": "https://api.deepseek.com",
                                "models_url": "https://api.deepseek.com/models",
                            }
                        ],
                        "stats": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            syncer = gw_catalog.CatalogSyncer(gw_config.Config(config_path))
            provider = syncer.config.providers[0]
            with mock.patch.object(
                gw_catalog.urllib.request,
                "urlopen",
                return_value=_Response(payload),
            ):
                first = syncer._refresh_provider_cache(provider, force=True)
            self.assertEqual(
                [entry["slug"] for entry in first.models],
                ["deepseek/deepseek-flash"],
            )

            def _not_modified(req, timeout=0):  # type: ignore[no-untyped-def]
                headers = {
                    key.lower(): value for key, value in req.headers.items()
                }
                self.assertEqual(headers.get("if-none-match"), '"v1"')
                raise gw_catalog.urllib.error.HTTPError(
                    req.full_url,
                    304,
                    "Not Modified",
                    {},
                    io.BytesIO(b""),
                )

            with mock.patch.object(
                gw_catalog.urllib.request,
                "urlopen",
                side_effect=_not_modified,
            ):
                second = syncer._refresh_provider_cache(provider, force=True)
            self.assertEqual(
                [entry["slug"] for entry in second.models],
                ["deepseek/deepseek-flash"],
            )

    def test_excluded_models_match_bare_names_and_patterns(self):
        catalog = gw_catalog.build_codex_catalog(
            provider_models=[
                {"slug": "secondary/MiniMax-M2.7"},
                {"slug": "secondary/Example-Model"},
                {"slug": "deepseek/deepseek-flash"},
            ],
            existing_catalog=None,
            default_model="deepseek/deepseek-flash",
            excluded_models={"MiniMax-M2.7", "deepseek/*"},
        )
        slugs = {item["slug"] for item in catalog["models"]}
        self.assertEqual(slugs, {"secondary/Example-Model"})

    def test_catalog_does_not_reuse_stale_provider_metadata(self):
        canonical = gw_catalog.build_codex_catalog(
            provider_models=[
                {
                    "slug": "sub2api/new-model",
                    "input_modalities": ["text", "image", "pdf", "video"],
                    "supported_reasoning_levels": [],
                    "default_reasoning_level": "",
                }
            ],
            existing_catalog={
                "models": [
                    {
                        "slug": "sub2api/new-model",
                        "base_instructions": "keep",
                        "context_window": 999,
                        "supported_reasoning_levels": [
                            {"effort": "low", "description": ""}
                        ],
                        "default_reasoning_level": "low",
                    }
                ]
            },
            default_model="sub2api/new-model",
            excluded_models=set(),
        )
        self.assertEqual(
            canonical["models"][0]["input_modalities"],
            ["text", "image", "pdf", "video"],
        )
        catalog = gw_catalog.project_codex_catalog(canonical)
        entry = catalog["models"][0]
        self.assertEqual(entry["base_instructions"], "keep")
        self.assertEqual(entry["context_window"], 272000)
        self.assertEqual(entry["supported_reasoning_levels"], [])
        self.assertNotIn("default_reasoning_level", entry)
        self.assertEqual(entry["input_modalities"], ["text", "image"])

    def test_catalog_uses_fallback_instruction_template(self):
        catalog = gw_catalog.build_codex_catalog(
            provider_models=[{"slug": "sub2api/new-model"}],
            existing_catalog=None,
            default_model="sub2api/new-model",
            excluded_models=set(),
            fallback_template={
                "base_instructions": "fallback instructions",
            },
        )
        entry = catalog["models"][0]
        self.assertEqual(entry["base_instructions"], "fallback instructions")

    def test_catalog_allows_missing_instruction_template(self):
        catalog = gw_catalog.build_codex_catalog(
            provider_models=[{"slug": "sub2api/new-model"}],
            existing_catalog=None,
            default_model="sub2api/new-model",
            excluded_models=set(),
        )
        projected = gw_catalog.project_codex_catalog(catalog)
        gw_catalog.validate_codex_catalog(projected)
        self.assertNotIn("base_instructions", projected["models"][0])

    def test_codex_catalog_validation_rejects_invalid_entries(self):
        valid = {
            "models": [
                {
                    "slug": "sub2api/example",
                    "display_name": "sub2api/example",
                    "supported_reasoning_levels": [],
                    "shell_type": "shell_command",
                    "visibility": "list",
                    "supported_in_api": True,
                    "priority": 1,
                    "support_verbosity": False,
                    "truncation_policy": {"mode": "tokens", "limit": 10000},
                    "experimental_supported_tools": [],
                    "input_modalities": ["text", "image"],
                }
            ]
        }
        gw_catalog.validate_codex_catalog(valid)
        invalid_cases = (
            ("default_reasoning_level", ""),
            ("input_modalities", ["text", "pdf"]),
            ("visibility", "visible"),
        )
        for key, value in invalid_cases:
            broken = copy.deepcopy(valid)
            broken["models"][0][key] = value
            with self.assertRaises(ValueError):
                gw_catalog.validate_codex_catalog(broken)

    def test_chat_translation_maps_reasoning_effort(self):
        cases = {
            "none": "none",
            "minimal": "low",
            "low": "low",
            "medium": "high",
            "high": "high",
            "xhigh": "high",
            "max": "max",
            "ultra": "max",
        }
        for effort, expected in cases.items():
            chat = gw_protocols.responses_to_chat_completions(
                {"input": "hi", "reasoning": {"effort": effort}},
                "deepseek-flash",
            )
            self.assertEqual(chat.get("reasoning_effort"), expected)
        chat = gw_protocols.responses_to_chat_completions(
            {"input": "hi"}, "deepseek-flash"
        )
        self.assertNotIn("reasoning_effort", chat)
        generic_cases = {
            "none": "none",
            "minimal": "minimal",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "xhigh",
            "max": "max",
            "ultra": "max",
        }
        for effort, expected in generic_cases.items():
            chat = gw_protocols.responses_to_chat_completions(
                {"input": "hi", "reasoning": {"effort": effort}},
                "minimax-m4",
                profile="generic",
            )
            self.assertEqual(chat.get("reasoning_effort"), expected)
        chat = gw_protocols.responses_to_chat_completions(
            {"input": "hi", "reasoning": {"effort": "unknown"}},
            "minimax-m4",
            profile="generic",
        )
        self.assertNotIn("reasoning_effort", chat)

    def test_chat_translation_accepts_reasoning_effort_aliases(self):
        cases = [
            ({"reasoning": {"effort": "max"}}, "max"),
            ({"reasoning_effort": "max"}, "max"),
            ({"output_config": {"effort": "max"}}, "max"),
            (
                {
                    "reasoning": {"effort": "low"},
                    "reasoning_effort": "high",
                    "output_config": {"effort": "max"},
                },
                "low",
            ),
            (
                {
                    "reasoning_effort": "high",
                    "output_config": {"effort": "max"},
                },
                "high",
            ),
        ]
        for extra, expected in cases:
            with self.subTest(extra=extra):
                payload = {"input": "hi", **extra}
                chat = gw_protocols.responses_to_chat_completions(
                    payload, "minimax-m4", profile="generic"
                )
                self.assertEqual(chat.get("reasoning_effort"), expected)

    def test_chat_translation_supports_custom_reasoning_profile(self):
        profile = {
            "base": "generic",
            "effort_map": {"medium": "high"},
            "preserve_unknown_effort": True,
            "default_effort": "low",
            "reasoning_content": True,
        }
        chat = gw_protocols.responses_to_chat_completions(
            {"input": "hi", "reasoning": {"effort": "medium"}},
            "custom-model",
            profile=profile,
        )
        self.assertEqual(chat.get("reasoning_effort"), "high")

        preserved = gw_protocols.responses_to_chat_completions(
            {"input": "hi", "reasoning": {"effort": "turbo"}},
            "custom-model",
            profile=profile,
        )
        self.assertEqual(preserved.get("reasoning_effort"), "turbo")

        defaulted = gw_protocols.responses_to_chat_completions(
            {"input": "hi"},
            "custom-model",
            profile=profile,
        )
        self.assertEqual(defaulted.get("reasoning_effort"), "low")

        with_reasoning = gw_protocols.responses_to_chat_completions(
            {
                "input": [
                    {
                        "type": "reasoning",
                        "summary": [{"text": "thinking"}],
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    },
                ]
            },
            "custom-model",
            profile=profile,
        )
        assistant = [
            item
            for item in with_reasoning["messages"]
            if item["role"] == "assistant"
        ]
        self.assertEqual(assistant[0].get("reasoning_content"), "thinking")

    def test_chat_translation_restores_reasoning_content_for_tools(self):
        payload = {
            "input": [
                {"role": "user", "content": "查一下今天日期"},
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "summary": [
                        {
                            "type": "summary_text",
                            "text": "需要先调用 get_date 工具。",
                        }
                    ],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "我先查一下日期。",
                        }
                    ],
                },
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "get_date",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "2026-12-17",
                },
            ],
            "tools": [
                {
                    "type": "function",
                    "name": "get_date",
                    "description": "get date",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        }
        chat = gw_protocols.responses_to_chat_completions(
            payload, "deepseek-flash"
        )
        assistants = [
            item
            for item in chat["messages"]
            if item.get("role") == "assistant"
        ]
        self.assertEqual(len(assistants), 1)
        self.assertEqual(
            assistants[0].get("reasoning_content"),
            "需要先调用 get_date 工具。",
        )
        self.assertEqual(assistants[0].get("content"), "我先查一下日期。")
        self.assertEqual(len(assistants[0].get("tool_calls") or []), 1)
        self.assertEqual(
            assistants[0]["tool_calls"][0]["function"]["name"], "get_date"
        )
        self.assertEqual(chat["messages"][-1]["role"], "tool")

    def test_chat_translation_restores_reasoning_for_all_turns(self):
        payload = {
            "input": [
                {"role": "user", "content": "q1"},
                {
                    "type": "reasoning",
                    "summary": [],
                    "content": [
                        {"type": "reasoning_text", "text": "r1"}
                    ],
                },
                {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "f",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "c1",
                    "output": "out1",
                },
                {
                    "type": "reasoning",
                    "summary": [
                        {"type": "summary_text", "text": "r2"}
                    ],
                },
                {
                    "type": "function_call",
                    "call_id": "c2",
                    "name": "f",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "c2",
                    "output": "out2",
                },
            ],
        }
        chat = gw_protocols.responses_to_chat_completions(
            payload, "deepseek-flash"
        )
        assistants = [
            item
            for item in chat["messages"]
            if item.get("role") == "assistant"
        ]
        self.assertEqual(
            [item.get("reasoning_content") for item in assistants],
            ["r1", "r2"],
        )
        self.assertEqual(
            [item["tool_calls"][0]["id"] for item in assistants],
            ["c1", "c2"],
        )

    def test_provider_protocol_capabilities_and_model_override(self):
        provider = gw_providers.parse_provider_dict(
            {
                "id": "acme",
                "base_url": "https://example.test",
                "protocols": {
                    "responses": {"models": ["acme/standard-*"]},
                    "messages": {},
                    "chat_completions": {"models": ["acme/chat-*"]},
                },
                "model_protocols": {
                    "acme/legacy-*": ["chat_completions"],
                },
                "adapters": {
                    "responses_via_chat_v1": {
                        "profile": "deepseek",
                        "models": ["acme/legacy-*"],
                    }
                },
            }
        )
        self.assertIsNotNone(provider)
        assert provider is not None
        self.assertTrue(provider.protocols_configured)
        self.assertEqual(
            provider.native_protocols_for_model("acme/standard-1"),
            ["responses", "messages"],
        )
        self.assertEqual(
            provider.native_protocols_for_model("acme/legacy-1"),
            ["chat_completions"],
        )
        native = gw_routing.resolve_provider_protocol(
            provider, "acme/standard-1", "/v1/responses"
        )
        self.assertEqual(native, ("responses", "", None))
        adapted = gw_routing.resolve_provider_protocol(
            provider, "acme/legacy-1", "/v1/responses"
        )
        self.assertIsNotNone(adapted)
        assert adapted is not None
        self.assertEqual(adapted[:2], ("chat_completions", "responses_via_chat_v1"))
        self.assertEqual(adapted[2].get("profile"), "deepseek")
        self.assertIsNone(
            gw_routing.resolve_provider_protocol(
                provider, "acme/legacy-1", "/v1/messages"
            )
        )

    def test_provider_protocol_supports_responses_to_anthropic_messages_adapter(self):
        provider = gw_providers.parse_provider_dict(
            {
                "id": "acme",
                "base_url": "https://example.test",
                "protocols": {"messages": {}},
                "adapters": {
                    "responses_to_anthropic_messages_v1": {"profile": "deepseek"}
                },
            }
        )
        self.assertIsNotNone(provider)
        assert provider is not None
        adapted = gw_routing.resolve_provider_protocol(
            provider, "acme/chat", "/v1/responses"
        )
        self.assertIsNotNone(adapted)
        assert adapted is not None
        self.assertEqual(
            adapted[:2], ("messages", "responses_to_anthropic_messages_v1")
        )
        self.assertEqual(adapted[2].get("profile"), "deepseek")
        self.assertEqual(
            gw_routing.resolve_provider_protocol(
                provider, "acme/chat", "/v1/messages"
            ),
            ("messages", "", None),
        )

        native_provider = gw_providers.parse_provider_dict(
            {
                "id": "acme",
                "base_url": "https://example.test",
                "protocols": {"responses": {}, "messages": {}},
                "adapters": {"responses_to_anthropic_messages_v1": {}},
            }
        )
        assert native_provider is not None
        self.assertEqual(
            gw_routing.resolve_provider_protocol(
                native_provider, "acme/chat", "/v1/responses"
            ),
            ("responses", "", None),
        )

    def test_chat_translation_maps_custom_tools_round_trip(self):
        payload = {
            "input": [
                {
                    "type": "custom_tool_call",
                    "call_id": "call_1",
                    "name": "apply_patch",
                    "input": "*** Begin Patch\n*** End Patch",
                },
                {
                    "type": "custom_tool_call_output",
                    "call_id": "call_1",
                    "output": "patched",
                },
            ],
            "tools": [
                {
                    "type": "custom",
                    "name": "apply_patch",
                    "description": "patch files",
                    "format": {"type": "grammar", "syntax": "lark"},
                }
            ],
        }
        chat = gw_protocols.responses_to_chat_completions(
            payload, "deepseek-chat", profile="deepseek"
        )
        tool = chat["tools"][0]["function"]
        self.assertEqual(tool["name"], "apply_patch")
        assistant = chat["messages"][0]
        self.assertEqual(assistant["role"], "assistant")
        arguments = json.loads(assistant["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(arguments["input"], "*** Begin Patch\n*** End Patch")
        self.assertEqual(chat["messages"][1]["role"], "tool")
        self.assertEqual(chat["messages"][1]["tool_call_id"], "call_1")
        self.assertEqual(chat["messages"][1]["content"], "patched")

        response = gw_protocols.chat_completions_to_responses_json(
            {
                "id": "chatcmpl_1",
                "created": 1700000000,
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_2",
                                    "type": "function",
                                    "function": {
                                        "name": "apply_patch",
                                        "arguments": json.dumps(
                                            {"input": "*** Begin Patch"}
                                        ),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            },
            "deepseek/deepseek-chat",
            custom_tool_names={"apply_patch"},
        )
        self.assertEqual(response["output"][0]["type"], "custom_tool_call")
        self.assertEqual(response["output"][0]["input"], "*** Begin Patch")

    def test_chat_translation_rejects_stateful_responses(self):
        with self.assertRaises(gw_protocols.UnsupportedFeatureError):
            gw_protocols.responses_to_chat_completions(
                {"input": "hi", "previous_response_id": "resp_old"},
                "deepseek-chat",
            )
        with self.assertRaises(gw_protocols.UnsupportedFeatureError):
            gw_protocols.responses_to_chat_completions(
                {"input": "hi", "store": True},
                "deepseek-chat",
            )

    def test_chat_translation_expands_and_restores_namespace_tools(self):
        payload = {
            "input": [
                {"role": "user", "content": "run the tools"},
                {
                    "type": "function_call",
                    "namespace": "workspace",
                    "name": "read_file",
                    "call_id": "call_read",
                    "arguments": '{"path":"a.txt"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_read",
                    "output": "hello",
                },
                {
                    "type": "custom_tool_call",
                    "namespace": "workspace",
                    "name": "apply_patch",
                    "call_id": "call_patch",
                    "input": "*** Begin Patch",
                },
                {
                    "type": "custom_tool_call_output",
                    "call_id": "call_patch",
                    "output": "patched",
                },
            ],
            "tools": [
                {
                    "type": "namespace",
                    "name": "workspace",
                    "description": "Workspace tools",
                    "tools": [
                        {
                            "type": "function",
                            "name": "read_file",
                            "description": "Read a file",
                            "parameters": {
                                "type": "object",
                                "properties": {"path": {"type": "string"}},
                            },
                        },
                        {
                            "type": "custom",
                            "name": "apply_patch",
                            "description": "Patch files",
                        },
                    ],
                }
            ],
        }
        bindings = gw_protocols.build_chat_tool_bindings(payload)
        read_alias = gw_protocols.chat_tool_alias_for(
            bindings, "workspace", "read_file"
        )
        patch_alias = gw_protocols.chat_tool_alias_for(
            bindings, "workspace", "apply_patch"
        )
        self.assertNotEqual(read_alias, "read_file")
        self.assertNotEqual(patch_alias, "apply_patch")

        chat = gw_protocols.responses_to_chat_completions(
            payload,
            "deepseek-chat",
            profile="deepseek",
            tool_bindings=bindings,
        )
        tool_names = [tool["function"]["name"] for tool in chat["tools"]]
        self.assertEqual(tool_names, [read_alias, patch_alias])
        self.assertIn(
            "Tool namespace: workspace",
            chat["tools"][0]["function"]["description"],
        )
        history_tool_names = [
            call["function"]["name"]
            for message in chat["messages"]
            for call in (message.get("tool_calls") or [])
        ]
        self.assertEqual(history_tool_names, [read_alias, patch_alias])

        response = gw_protocols.chat_completions_to_responses_json(
            {
                "created": 1700000000,
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call_next",
                                    "type": "function",
                                    "function": {
                                        "name": patch_alias,
                                        "arguments": '{"input":"*** Begin Patch"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            },
            "deepseek/deepseek-chat",
            tool_bindings=bindings,
        )
        item = response["output"][0]
        self.assertEqual(item["type"], "custom_tool_call")
        self.assertEqual(item["namespace"], "workspace")
        self.assertEqual(item["name"], "apply_patch")
        self.assertEqual(item["input"], "*** Begin Patch")

    def test_namespace_tool_alias_avoids_global_name_collision(self):
        payload = {
            "tools": [
                {
                    "type": "function",
                    "name": "workspace__read",
                    "parameters": {"type": "object"},
                },
                {
                    "type": "namespace",
                    "name": "workspace",
                    "description": "Workspace tools",
                    "tools": [
                        {
                            "type": "function",
                            "name": "read",
                            "parameters": {"type": "object"},
                        }
                    ],
                },
            ]
        }
        bindings = gw_protocols.build_chat_tool_bindings(payload)
        global_alias = gw_protocols.chat_tool_alias_for(
            bindings, "", "workspace__read"
        )
        namespaced_alias = gw_protocols.chat_tool_alias_for(
            bindings, "workspace", "read"
        )
        self.assertNotEqual(global_alias, namespaced_alias)

    def test_stream_namespace_custom_tool_restores_identity(self):
        payload = {
            "tools": [
                {
                    "type": "namespace",
                    "name": "workspace",
                    "description": "Workspace tools",
                    "tools": [
                        {
                            "type": "custom",
                            "name": "apply_patch",
                            "description": "Patch files",
                        }
                    ],
                }
            ]
        }
        bindings = gw_protocols.build_chat_tool_bindings(payload)
        alias = gw_protocols.chat_tool_alias_for(
            bindings, "workspace", "apply_patch"
        )
        events = [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {
                                        "name": alias,
                                        "arguments": '{"input":"*** Begin ',
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": 'Patch"}'},
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        ]
        chunks = [
            b"data: " + json.dumps(event).encode("utf-8") + b"\n\n"
            for event in events
        ] + [b"data: [DONE]\n\n"]
        emitted: list[bytes] = []
        outcome = gw_protocols.stream_chat_completions_as_responses(
            _ChunkResponse(chunks),
            "deepseek/deepseek-chat",
            emitted.append,
            tool_bindings=bindings,
        )
        self.assertEqual(outcome, "completed")
        payloads = _sse_payloads(b"".join(emitted))
        added = next(
            item
            for item in payloads
            if item["type"] == "response.output_item.added"
        )
        self.assertEqual(added["item"]["namespace"], "workspace")
        self.assertEqual(added["item"]["name"], "apply_patch")
        self.assertEqual(added["item"]["type"], "custom_tool_call")
        done = next(
            item
            for item in payloads
            if item["type"] == "response.output_item.done"
        )
        self.assertEqual(done["item"]["namespace"], "workspace")
        self.assertEqual(done["item"]["input"], "*** Begin Patch")

    def test_stream_custom_tool_emits_custom_call_events(self):
        events = [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {
                                        "name": "apply_patch",
                                        "arguments": '{"input":"*** Begin ',
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": 'Patch"}'},
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        ]
        chunks = [
            b"data: " + json.dumps(event).encode("utf-8") + b"\n\n"
            for event in events
        ] + [b"data: [DONE]\n\n"]
        emitted: list[bytes] = []
        outcome = gw_protocols.stream_chat_completions_as_responses(
            _ChunkResponse(chunks),
            "deepseek/deepseek-chat",
            emitted.append,
            custom_tool_names={"apply_patch"},
        )
        self.assertEqual(outcome, "completed")
        payloads = _sse_payloads(b"".join(emitted))
        types = [item["type"] for item in payloads]
        self.assertIn("response.custom_tool_call_input.done", types)
        self.assertIn("response.completed", types)
        self.assertNotIn("response.function_call_arguments.delta", types)
        done = next(
            item for item in payloads
            if item["type"] == "response.custom_tool_call_input.done"
        )
        self.assertEqual(done["input"], "*** Begin Patch")

    def test_stream_length_and_upstream_error_use_protocol_terminal_events(self):
        length_events = [
            {
                "choices": [
                    {
                        "delta": {"content": "partial"},
                        "finish_reason": "length",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 2,
                    "total_tokens": 12,
                },
            }
        ]
        chunks = [
            b"data: " + json.dumps(event).encode("utf-8") + b"\n\n"
            for event in length_events
        ] + [b"data: [DONE]\n\n"]
        emitted: list[bytes] = []
        outcome = gw_protocols.stream_chat_completions_as_responses(
            _ChunkResponse(chunks),
            "deepseek/deepseek-chat",
            emitted.append,
        )
        self.assertEqual(outcome, "incomplete")
        payloads = _sse_payloads(b"".join(emitted))
        self.assertEqual(payloads[-1]["type"], "response.incomplete")
        self.assertEqual(
            payloads[-1]["response"]["incomplete_details"]["reason"],
            "max_output_tokens",
        )

        error_chunks = [
            b'data: {"error":{"message":"boom","code":"server_error"}}\n\n'
        ]
        emitted = []
        outcome = gw_protocols.stream_chat_completions_as_responses(
            _ChunkResponse(error_chunks),
            "deepseek/deepseek-chat",
            emitted.append,
        )
        self.assertEqual(outcome, "failed")
        payloads = _sse_payloads(b"".join(emitted))
        self.assertEqual(payloads[-1]["type"], "response.failed")
        self.assertEqual(payloads[-1]["response"]["error"]["message"], "boom")

    def test_usage_tap_records_failed_outcome_and_usage_reported(self):
        tap = gw_stats.UsageTap(
            "/v1/responses", "text/event-stream", time.time()
        )
        tap.feed(
            b'event: response.failed\ndata: {"type":"response.failed",'
            b'"response":{"status":"failed","usage":{"input_tokens":12,'
            b'"output_tokens":4,"total_tokens":16}}}\n\n'
        )
        metrics = tap.finish()
        self.assertEqual(metrics.outcome, "failed")
        self.assertTrue(metrics.has_usage)
        with tempfile.TemporaryDirectory() as temporary:
            store = gw_stats.StatsStore(Path(temporary) / "usage.db")
            event = store.record(
                provider="deepseek",
                canonical_model="deepseek/deepseek-chat",
                upstream_model="deepseek-chat",
                route="/v1/responses",
                upstream_protocol="chat_completions",
                adapter="responses_via_chat_v1",
                client="codex",
                status=200,
                duration_ms=10,
                metrics=metrics,
            )
            store.close()
        self.assertEqual(event["outcome"], "failed")
        self.assertEqual(event["ok"], 0)
        self.assertEqual(event["usage_reported"], 1)
        self.assertEqual(event["adapter"], "responses_via_chat_v1")

    def test_redact_sensitive_query(self):
        self.assertEqual(
            gw_runtime.redact_sensitive_text(
                'GET /dashboard?token=secret&range=30d HTTP/1.1'
            ),
            'GET /dashboard?token=***&range=30d HTTP/1.1',
        )
        self.assertEqual(
            gw_runtime.redact_sensitive_text(
                "GET /?foo=1&TOKEN=abc HTTP/1.1"
            ),
            "GET /?foo=1&TOKEN=*** HTTP/1.1",
        )

    def test_rotating_log_handler_keeps_bounded_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "gateway.log"
            handler = gw_runtime._PrivateRotatingFileHandler(
                log_path,
                maxBytes=1024,
                backupCount=2,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            logger = logging.getLogger("test-llm-gateway-rotation")
            logger.propagate = False
            logger.setLevel(logging.INFO)
            logger.addHandler(handler)
            try:
                for _ in range(12):
                    logger.info("x" * 400)
            finally:
                logger.removeHandler(handler)
                handler.close()
            files = sorted(Path(tmp).iterdir())
            self.assertEqual(len(files), 3)
            self.assertTrue((Path(tmp) / "gateway.log.1").is_file())
            self.assertTrue((Path(tmp) / "gateway.log.2").is_file())
            self.assertEqual(log_path.stat().st_mode & 0o777, 0o600)

    def test_messages_translation_builds_anthropic_request(self):
        payload = {
            "instructions": "Be brief",
            "max_output_tokens": 256,
            "reasoning": {"effort": "medium"},
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hi"}],
                },
                {
                    "type": "reasoning",
                    "summary": [],
                    "content": [{"type": "reasoning_text", "text": "think"}],
                    "encrypted_content": "sig",
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "hello"}],
                },
                {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "echo",
                    "arguments": '{"text":"hi"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "c1",
                    "output": "done",
                },
            ],
            "tools": [
                {
                    "type": "function",
                    "name": "echo",
                    "description": "Echo text",
                    "parameters": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                    },
                }
            ],
            "tool_choice": "auto",
        }
        converted = gw_protocols.responses_to_anthropic_messages(
            payload, "deepseek-chat", profile="deepseek"
        )
        self.assertEqual(converted["model"], "deepseek-chat")
        self.assertEqual(converted["system"], "Be brief")
        self.assertEqual(converted["max_tokens"], 256)
        self.assertEqual(converted["output_config"], {"effort": "high"})
        self.assertEqual(converted["tool_choice"], {"type": "auto"})
        self.assertEqual(
            [item["role"] for item in converted["messages"]],
            ["user", "assistant", "user"],
        )
        assistant = converted["messages"][1]["content"]
        self.assertEqual(
            [block["type"] for block in assistant],
            ["thinking", "text", "tool_use"],
        )
        self.assertEqual(assistant[0]["signature"], "sig")
        self.assertEqual(assistant[2]["name"], "echo")
        self.assertEqual(assistant[2]["input"], {"text": "hi"})
        self.assertEqual(
            converted["messages"][2]["content"][0],
            {
                "type": "tool_result",
                "tool_use_id": "c1",
                "content": "done",
            },
        )
        self.assertEqual(converted["tools"][0]["name"], "echo")

    def test_messages_translation_maps_namespaced_and_custom_tools(self):
        payload = {
            "input": "hi",
            "tools": [
                {
                    "type": "namespace",
                    "name": "workspace",
                    "tools": [
                        {
                            "type": "function",
                            "name": "read",
                            "description": "Read a file",
                            "parameters": {"type": "object", "properties": {}},
                        }
                    ],
                },
                {
                    "type": "custom",
                    "name": "apply_patch",
                    "description": "Patch files",
                },
            ],
            "tool_choice": {
                "type": "function",
                "namespace": "workspace",
                "name": "read",
            },
        }
        converted = gw_protocols.responses_to_anthropic_messages(
            payload, "deepseek-chat"
        )
        by_name = {tool["name"]: tool for tool in converted["tools"]}
        self.assertIn("workspace__read", by_name)
        self.assertIn("apply_patch", by_name)
        self.assertEqual(
            by_name["apply_patch"]["input_schema"]["required"], ["input"]
        )
        self.assertEqual(
            converted["tool_choice"],
            {"type": "tool", "name": "workspace__read"},
        )
        self.assertIn("workspace", by_name["workspace__read"]["description"])

    def test_messages_translation_rejects_stateful_responses(self):
        with self.assertRaises(gw_protocols.UnsupportedFeatureError):
            gw_protocols.responses_to_anthropic_messages(
                {"input": "hi", "store": True}, "deepseek-chat"
            )

    def test_messages_translation_converts_response_and_usage(self):
        converted = gw_protocols.anthropic_messages_to_responses_json(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": "deep",
                        "signature": "sig",
                    },
                    {"type": "text", "text": "hi"},
                    {
                        "type": "tool_use",
                        "id": "call_1",
                        "name": "echo",
                        "input": {"text": "x"},
                    },
                ],
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 50,
                    "output_tokens": 15,
                    "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 5,
                    "output_tokens_details": {"thinking_tokens": 4},
                },
            },
            "sub2api/DeepSeek-Flash",
        )
        self.assertEqual(converted["status"], "completed")
        self.assertEqual(
            [item["type"] for item in converted["output"]],
            ["reasoning", "message", "function_call"],
        )
        reasoning = converted["output"][0]
        self.assertEqual(reasoning["content"][0]["text"], "deep")
        self.assertEqual(reasoning["summary"][0]["text"], "deep")
        self.assertEqual(reasoning["encrypted_content"], "sig")
        self.assertEqual(converted["output_text"], "hi")
        self.assertEqual(
            json.loads(converted["output"][2]["arguments"]), {"text": "x"}
        )
        self.assertEqual(converted["usage"]["input_tokens"], 75)
        self.assertEqual(
            converted["usage"]["input_tokens_details"]["cached_tokens"], 20
        )
        self.assertEqual(
            converted["usage"]["input_tokens_details"]["cache_write_tokens"], 5
        )
        self.assertEqual(
            converted["usage"]["output_tokens_details"]["reasoning_tokens"], 4
        )
        self.assertEqual(converted["usage"]["total_tokens"], 90)

        incomplete = gw_protocols.anthropic_messages_to_responses_json(
            {
                "type": "message",
                "content": [{"type": "text", "text": "partial"}],
                "stop_reason": "max_tokens",
                "usage": {"input_tokens": 3, "output_tokens": 2},
            },
            "sub2api/DeepSeek-Flash",
        )
        self.assertEqual(incomplete["status"], "incomplete")
        self.assertEqual(
            incomplete["incomplete_details"], {"reason": "max_output_tokens"}
        )

    def test_messages_translation_restores_redacted_thinking(self):
        converted = gw_protocols.responses_to_anthropic_messages(
            {
                "input": [
                    {"role": "user", "content": "hi"},
                    {
                        "type": "reasoning",
                        "summary": [],
                        "content": [],
                        "encrypted_content": "sig",
                    },
                    {"role": "assistant", "content": "hello"},
                ]
            },
            "sub2api/DeepSeek-Flash",
        )
        assistant = converted["messages"][1]["content"]
        self.assertEqual(
            assistant[0],
            {"type": "redacted_thinking", "data": "sig"},
        )

    def test_stream_anthropic_messages_keeps_redacted_thinking(self):
        def sse(event: dict) -> bytes:
            return (
                f"event: {event['type']}\n"
                f"data: {json.dumps(event)}\n\n"
            ).encode("utf-8")

        events = [
            {"type": "message_start", "message": {"usage": {}}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "redacted_thinking",
                    "data": "opaque",
                },
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 3},
            },
            {"type": "message_stop"},
        ]
        emitted: list[bytes] = []
        outcome = gw_protocols.stream_anthropic_messages_as_responses(
            _ChunkResponse([sse(event) for event in events]),
            "sub2api/DeepSeek-Flash",
            emitted.append,
        )
        self.assertEqual(outcome, "completed")
        payloads = _sse_payloads(b"".join(emitted))
        response = payloads[-1]["response"]
        self.assertEqual(response["output"][0]["type"], "reasoning")
        self.assertEqual(response["output"][0]["encrypted_content"], "opaque")

    def test_chat_translation_preserves_list_content_and_reasoning(self):
        converted = gw_protocols.chat_completions_to_responses_json(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "reasoning": "why",
                            "content": [
                                {"type": "text", "text": "hel"},
                                {"type": "text", "text": "lo"},
                            ],
                            "refusal": "no",
                        },
                    }
                ],
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 4,
                    "cache_creation_input_tokens": 2,
                    "output_tokens": 3,
                },
            },
            "deepseek/deepseek-chat",
        )
        self.assertEqual(converted["output_text"], "hello")
        self.assertEqual(
            converted["output"][0]["summary"][0]["text"], "why"
        )
        self.assertEqual(
            [part["type"] for part in converted["output"][1]["content"]],
            ["output_text", "output_text", "refusal"],
        )
        self.assertEqual(converted["usage"]["input_tokens"], 16)
        self.assertEqual(
            converted["usage"]["input_tokens_details"],
            {"cached_tokens": 4, "cache_write_tokens": 2},
        )

    def test_stream_chat_handles_content_parts_and_reasoning_alias(self):
        events = [
            {"choices": [{"delta": {"reasoning": "why"}, "finish_reason": None}]},
            {
                "choices": [
                    {
                        "delta": {
                            "content": [{"type": "text", "text": "hi"}]
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]
        chunks = [
            b"data: " + json.dumps(event).encode("utf-8") + b"\n\n"
            for event in events
        ] + [b"data: [DONE]\n\n"]
        emitted: list[bytes] = []
        outcome = gw_protocols.stream_chat_completions_as_responses(
            _ChunkResponse(chunks),
            "deepseek/deepseek-chat",
            emitted.append,
        )
        self.assertEqual(outcome, "completed")
        payloads = _sse_payloads(b"".join(emitted))
        types = [item["type"] for item in payloads]
        self.assertIn("response.reasoning_summary_text.delta", types)
        self.assertIn("response.reasoning_text.delta", types)
        self.assertIn("response.output_text.delta", types)
        self.assertEqual(payloads[-1]["response"]["output_text"], "hi")

    def test_stream_anthropic_messages_as_responses(self):
        def sse(event: dict) -> bytes:
            return (
                f"event: {event['type']}\n"
                f"data: {json.dumps(event)}\n\n"
            ).encode("utf-8")

        events = [
            {
                "type": "message_start",
                "message": {
                    "usage": {
                        "input_tokens": 50,
                        "cache_read_input_tokens": 30,
                        "cache_creation_input_tokens": 10,
                        "output_tokens": 0,
                    }
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "think "},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "hi"},
            },
            {"type": "content_block_stop", "index": 1},
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {
                    "type": "tool_use",
                    "id": "call_1",
                    "name": "echo",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"text":',
                },
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '"x"}',
                },
            },
            {"type": "content_block_stop", "index": 2},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 20},
            },
            {"type": "message_stop"},
        ]
        emitted: list[bytes] = []
        outcome = gw_protocols.stream_anthropic_messages_as_responses(
            _ChunkResponse([sse(event) for event in events]),
            "sub2api/DeepSeek-Flash",
            emitted.append,
        )
        self.assertEqual(outcome, "completed")
        payloads = _sse_payloads(b"".join(emitted))
        types = [item["type"] for item in payloads]
        self.assertIn("response.reasoning_text.delta", types)
        self.assertIn("response.reasoning_summary_text.delta", types)
        self.assertIn("response.output_text.delta", types)
        self.assertIn("response.function_call_arguments.delta", types)
        self.assertEqual(payloads[-1]["type"], "response.completed")
        response = payloads[-1]["response"]
        self.assertEqual(
            [item["type"] for item in response["output"]],
            ["reasoning", "message", "function_call"],
        )
        self.assertEqual(response["output"][0]["encrypted_content"], "sig")
        self.assertEqual(response["output"][0]["content"][0]["text"], "think ")
        self.assertEqual(response["output"][0]["summary"][0]["text"], "think ")
        self.assertEqual(response["output_text"], "hi")
        self.assertEqual(response["usage"]["input_tokens"], 90)
        self.assertEqual(response["usage"]["total_tokens"], 110)

        error_emitted: list[bytes] = []
        error_outcome = gw_protocols.stream_anthropic_messages_as_responses(
            _ChunkResponse(
                [
                    sse(
                        {
                            "type": "error",
                            "error": {
                                "type": "overloaded_error",
                                "message": "overloaded",
                            },
                        }
                    )
                ]
            ),
            "sub2api/DeepSeek-Flash",
            error_emitted.append,
        )
        self.assertEqual(error_outcome, "failed")
        error_payloads = _sse_payloads(b"".join(error_emitted))
        self.assertEqual(error_payloads[-1]["type"], "response.failed")
        self.assertEqual(
            error_payloads[-1]["response"]["error"]["message"], "overloaded"
        )


class EndToEndGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        _PrimaryUpstream.received_models.clear()
        _PrimaryUpstream.received_auth.clear()
        _PrimaryUpstream.received_paths.clear()
        _PrimaryUpstream.received_bodies.clear()
        _PrimaryUpstream.received_model_requests.clear()
        _DeepSeekUpstream.received_headers.clear()
        _DeepSeekUpstream.received_bodies.clear()
        _DeepSeekUpstream.received_paths.clear()

        self.primary = ThreadingHTTPServer(
            ("127.0.0.1", 0), _PrimaryUpstream
        )
        self.primary.daemon_threads = True
        threading.Thread(target=self.primary.serve_forever, daemon=True).start()
        self.addCleanup(self.primary.server_close)
        self.addCleanup(self.primary.shutdown)

        self.deepseek = ThreadingHTTPServer(
            ("127.0.0.1", 0), _DeepSeekUpstream
        )
        self.deepseek.daemon_threads = True
        threading.Thread(target=self.deepseek.serve_forever, daemon=True).start()
        self.addCleanup(self.deepseek.server_close)
        self.addCleanup(self.deepseek.shutdown)

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        primary_port = self.primary.server_address[1]
        ds_port = self.deepseek.server_address[1]
        config = {
            "listen": {"host": "127.0.0.1", "port": _free_port()},
            "language": "zh-CN",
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
                    "bearer_token": "primary-token",
                    "base_url": f"http://127.0.0.1:{primary_port}/v1",
                    "catalog_url": (
                        f"http://127.0.0.1:{primary_port}"
                        "/v1/model_catalog.json"
                    ),
                    "models_url": (
                        f"http://127.0.0.1:{primary_port}/v1/models"
                    ),
                },
                {
                    "id": "deepseek",
                    "display_name": "DeepSeek",
                    "type": "http",
                    "prefix": "deepseek/",
                    "strip_prefix": True,
                    "api_key_env": "TEST_DEEPSEEK_KEY",
                    "base_url": f"http://127.0.0.1:{ds_port}",
                    "responses_mode": "via_chat_completions",
                    "endpoints": {
                        "messages": (
                            f"http://127.0.0.1:{ds_port}/anthropic/v1/messages"
                        ),
                        "chat_completions": (
                            f"http://127.0.0.1:{ds_port}/chat/completions"
                        ),
                        "models": f"http://127.0.0.1:{ds_port}/models",
                    },
                    "models": [{"id": "deepseek-chat"}],
                },
            ],
            "stats": {
                "enabled": True,
                "db_path": str(root / "usage.db"),
                "retention_days": 90,
                "pricing": {
                    "currency": "CNY",
                    "models": {
                        "primary/*": {"input": 0, "output": 0},
                        "deepseek/*": {
                            "input": 2.0,
                            "output": 8.0,
                            "cache_read": 0.5,
                        },
                    },
                },
            },
        }
        self.gateway = _RunningGateway(
            config, env_extra={"TEST_DEEPSEEK_KEY": "sk-test-deepseek"}
        )
        self.addCleanup(self.gateway.close)

    def _wait_request_detail(self, query: str) -> dict:
        detail: dict = {}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status, _, body = self.gateway.get(
                "/api/stats/request?" + query
            )
            if status == 200:
                detail = json.loads(body)
                if detail.get("event"):
                    return detail
            time.sleep(0.05)
        return detail

    def test_responses_to_anthropic_messages_adapter_end_to_end(self):
        ds_port = self.deepseek.server_address[1]
        config = {
            "listen": {"host": "127.0.0.1", "port": _free_port()},
            "codex_catalog_path": str(
                Path(self.temporary.name) / "messages-models.llm.json"
            ),
            "providers": [
                {
                    "id": "msgs",
                    "display_name": "Messages",
                    "type": "http",
                    "prefix": "msgs/",
                    "strip_prefix": True,
                    "api_key_env": "TEST_DEEPSEEK_KEY",
                    "base_url": f"http://127.0.0.1:{ds_port}",
                    "protocols": {
                        "messages": {
                            "endpoint": (
                                f"http://127.0.0.1:{ds_port}"
                                "/anthropic/v1/messages"
                            )
                        }
                    },
                    "adapters": {
                        "responses_to_anthropic_messages_v1": {"profile": "deepseek"}
                    },
                    "models": [{"id": "deepseek-chat"}],
                }
            ],
            "stats": {"enabled": False},
        }
        gateway = _RunningGateway(
            config, env_extra={"TEST_DEEPSEEK_KEY": "sk-test-deepseek"}
        )
        self.addCleanup(gateway.close)

        status, _, body = gateway.post(
            "/v1/responses",
            {
                "model": "msgs/deepseek-chat",
                "input": "hi",
                "max_output_tokens": 64,
                "reasoning": {"effort": "max"},
            },
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["output_text"], "hi")
        sent = _DeepSeekUpstream.received_bodies[-1]
        self.assertEqual(sent["model"], "deepseek-chat")
        self.assertEqual(sent["max_tokens"], 64)
        self.assertEqual(sent["output_config"], {"effort": "max"})
        self.assertEqual(
            _DeepSeekUpstream.received_paths[-1], "/anthropic/v1/messages"
        )
        self.assertEqual(
            _DeepSeekUpstream.received_headers[-1].get("x-api-key"),
            "sk-test-deepseek",
        )

        status, _, body = gateway.post(
            "/v1/responses",
            {
                "model": "msgs/deepseek-chat",
                "input": "hi",
                "max_output_tokens": 64,
                "stream": True,
            },
        )
        self.assertEqual(status, 200)
        events = _sse_payloads(body)
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["output_text"], "hi")

        _, _, overview_body = gateway.get("/api/admin/overview")
        overview = json.loads(overview_body)
        model = next(
            item
            for item in overview["models"]
            if item["slug"] == "msgs/deepseek-chat"
        )
        self.assertIn(
            "responses_to_anthropic_messages_v1",
            {item["adapter"] for item in model["compatibility"]},
        )

    def test_streaming_relay_and_stats(self):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.gateway.port, timeout=10
        )
        started = time.time()
        conn.request(
            "POST",
            "/v1/responses",
            body=json.dumps(
                {
                    "model": "primary/deepseek-v4.1-flash",
                    "input": "hi",
                    "stream": True,
                }
            ),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "codex_cli_rs/1.0",
            },
        )
        response = conn.getresponse()
        first_chunk_at = None
        chunks: list[bytes] = []
        while True:
            chunk = response.read1(65536)
            if not chunk:
                break
            if first_chunk_at is None:
                first_chunk_at = time.time() - started
            chunks.append(chunk)
        conn.close()
        payload = b"".join(chunks)
        self.assertLess(first_chunk_at or 99, STREAM_DELAY / 2)
        self.assertIn(b"response.created", payload)
        self.assertIn(b"response.completed", payload)
        self.assertEqual(
            _PrimaryUpstream.received_models[-1], "deepseek-v4.1-flash"
        )
        self.assertEqual(
            _PrimaryUpstream.received_auth[-1], "Bearer primary-token"
        )

        _, summary = self.gateway.get_json("/api/stats/summary?range=today")
        self.assertEqual(summary["total_requests"], 1)
        self.assertEqual(summary["total_tokens"], 130)
        self.assertEqual(summary["input_tokens"], 100)
        self.assertEqual(summary["cache_read_tokens"], 20)
        self.assertEqual(summary["output_tokens"], 30)

        today = gw_stats.local_day_month()[0]
        _, custom = self.gateway.get_json(
            f"/api/stats/summary?from={today}&to={today}"
        )
        self.assertEqual(custom["range"], "custom")
        self.assertEqual(custom["from"], today)
        self.assertEqual(custom["to"], today)
        self.assertEqual(custom["total_requests"], 1)
        self.assertEqual(custom["total_tokens"], 130)

        status, _, body = self.gateway.get(
            f"/api/stats/timeseries?from={today}&to={today}"
            "&granularity=day&metric=tokens"
        )
        self.assertEqual(status, 200)
        timeseries = json.loads(body)
        self.assertEqual(timeseries["range"], "custom")
        self.assertEqual(timeseries["buckets"], [today])
        self.assertEqual(sum(timeseries["totals"]), 130)

    def test_models_payload_exposes_custom_endpoint_capabilities(self):
        status, _, body = self.gateway.get("/v1/models")
        self.assertEqual(status, 200)
        by_id = {
            item["id"]: item for item in json.loads(body)["data"]
        }
        deepseek = by_id["deepseek/deepseek-chat"]
        self.assertEqual(
            [item["effort"] for item in deepseek["supported_reasoning_levels"]],
            ["low", "high", "max"],
        )
        self.assertEqual(deepseek["default_reasoning_level"], "high")
        self.assertEqual(deepseek["native_protocols"], ["chat_completions"])
        self.assertEqual(deepseek["context_window"], 1048576)
        self.assertIn("image", deepseek["input_modalities"])

        primary = by_id["primary/deepseek-v4.1-flash"]
        self.assertEqual(primary["native_protocols"], ["responses"])
        self.assertTrue(primary["supported_reasoning_levels"])
        self.assertTrue(primary["default_reasoning_level"])

    def test_api_payloads_have_standard_complete_schema(self):
        status, _, body = self.gateway.get("/health")
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertEqual(health["status"], "ok")
        self.assertIsInstance(health["listen"], str)
        self.assertIsInstance(health["stats"], dict)
        self.assertIsInstance(health["stats"].get("enabled"), bool)
        for provider in health["providers"]:
            self.assertEqual(
                set(provider), {"id", "display_name", "type", "prefix"}
            )

        status, _, body = self.gateway.get("/v1/models")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(set(payload), {"object", "data"})
        self.assertEqual(payload["object"], "list")
        data = payload["data"]
        self.assertTrue(data)
        expected_model_keys = {
            "id",
            "object",
            "created",
            "owned_by",
            "context_window",
            "max_output_tokens",
            "input_modalities",
            "output_modalities",
            "supported_reasoning_levels",
            "default_reasoning_level",
            "native_protocols",
        }
        allowed_protocols = {"responses", "chat_completions", "messages"}
        by_id: dict[str, dict] = {}
        for item in data:
            self.assertEqual(set(item), expected_model_keys)
            self.assertIsInstance(item["id"], str)
            self.assertTrue(item["id"].strip())
            self.assertNotIn(item["id"], by_id)
            by_id[item["id"]] = item
            self.assertEqual(item["object"], "model")
            self.assertIsInstance(item["created"], int)
            self.assertGreater(item["created"], 0)
            self.assertIsInstance(item["owned_by"], str)
            self.assertTrue(item["owned_by"])
            for key in ("context_window", "max_output_tokens"):
                self.assertIsInstance(item[key], int)
                self.assertGreaterEqual(item[key], 0)
            for key in ("input_modalities", "output_modalities"):
                self.assertIsInstance(item[key], list)
                self.assertTrue(
                    all(isinstance(value, str) for value in item[key])
                )
            levels = item["supported_reasoning_levels"]
            self.assertIsInstance(levels, list)
            efforts = []
            for level in levels:
                self.assertEqual(set(level), {"effort", "description"})
                self.assertIsInstance(level["effort"], str)
                self.assertTrue(level["effort"])
                self.assertEqual(
                    level["effort"], level["effort"].lower()
                )
                self.assertIsInstance(level["description"], str)
                efforts.append(level["effort"])
            self.assertEqual(len(efforts), len(set(efforts)))
            default = item["default_reasoning_level"]
            self.assertIsInstance(default, str)
            self.assertEqual(default, default.lower())
            if default:
                self.assertIn(default, efforts)
            native = item["native_protocols"]
            self.assertIsInstance(native, list)
            self.assertTrue(set(native) <= allowed_protocols)
            self.assertEqual(len(native), len(set(native)))
        self.assertEqual(
            data[0]["id"], "primary/deepseek-v4.1-flash"
        )

        status, _, body = self.gateway.get("/api/admin/overview")
        self.assertEqual(status, 200)
        overview = json.loads(body)
        self.assertTrue(
            {
                "gateway",
                "catalog",
                "providers",
                "models",
                "storage",
                "access",
            }
            <= set(overview)
        )
        admin_visible: dict[str, dict] = {}
        for model in overview["models"]:
            self.assertIn("supported_reasoning_levels", model)
            self.assertNotIn("reasoning_levels", model)
            self.assertNotIn("effort", model)
            self.assertIsInstance(
                model["supported_reasoning_levels"], list
            )
            self.assertIsInstance(model["default_reasoning_level"], str)
            self.assertEqual(
                model["default_reasoning_level"],
                model["default_reasoning_level"].lower(),
            )
            if model["visibility"] != "hide":
                admin_visible[model["slug"]] = model
        self.assertEqual(set(admin_visible), set(by_id))
        for model_id, item in by_id.items():
            model = admin_visible[model_id]
            for key in (
                "context_window",
                "max_output_tokens",
                "input_modalities",
                "output_modalities",
                "supported_reasoning_levels",
                "default_reasoning_level",
                "native_protocols",
            ):
                self.assertEqual(
                    model[key], item[key], f"{model_id}: {key}"
                )

        status, _, body = self.gateway.get("/v1/model_catalog.json")
        self.assertEqual(status, 200)
        catalog = json.loads(body)
        self.assertEqual(set(catalog), {"models"})
        catalog_visible: dict[str, dict] = {}
        for model in catalog["models"]:
            self.assertNotIn("effort", model)
            self.assertIsInstance(model.get("slug"), str)
            self.assertTrue(model["slug"])
            self.assertIsInstance(model.get("display_name"), str)
            self.assertIn(model.get("visibility"), {"list", "hide"})
            if model["visibility"] == "hide":
                continue
            self.assertIsInstance(model.get("context_window"), int)
            self.assertIsInstance(model.get("max_context_window"), int)
            self.assertIsInstance(
                model.get("max_output_tokens", 0), int
            )
            self.assertIsInstance(model.get("input_modalities"), list)
            self.assertIsInstance(
                model.get("supported_reasoning_levels"), list
            )
            catalog_visible[model["slug"]] = model
        self.assertEqual(set(catalog_visible), set(by_id))
        for model_id, item in by_id.items():
            catalog_model = catalog_visible[model_id]
            self.assertEqual(
                catalog_model["supported_reasoning_levels"],
                item["supported_reasoning_levels"],
            )
            self.assertEqual(
                str(
                    catalog_model.get("default_reasoning_level")
                    or ""
                ).lower(),
                item["default_reasoning_level"],
            )

    def test_responses_adapters_share_standard_envelope(self):
        ds_port = self.deepseek.server_address[1]
        config = {
            "listen": {"host": "127.0.0.1", "port": _free_port()},
            "codex_catalog_path": str(
                Path(self.temporary.name) / "envelope-models.llm.json"
            ),
            "providers": [
                {
                    "id": "msgs",
                    "display_name": "Messages",
                    "type": "http",
                    "prefix": "msgs/",
                    "strip_prefix": True,
                    "api_key_env": "TEST_DEEPSEEK_KEY",
                    "base_url": f"http://127.0.0.1:{ds_port}",
                    "protocols": {
                        "messages": {
                            "endpoint": (
                                f"http://127.0.0.1:{ds_port}"
                                "/anthropic/v1/messages"
                            )
                        }
                    },
                    "adapters": {
                        "responses_to_anthropic_messages_v1": {
                            "profile": "deepseek"
                        }
                    },
                    "models": [{"id": "deepseek-chat"}],
                }
            ],
            "stats": {"enabled": False},
        }
        messages_gateway = _RunningGateway(
            config, env_extra={"TEST_DEEPSEEK_KEY": "sk-test-deepseek"}
        )
        self.addCleanup(messages_gateway.close)

        cases = [
            ("native", self.gateway, "primary/deepseek-v4.1-flash"),
            ("chat_adapter", self.gateway, "deepseek/deepseek-chat"),
            ("messages_adapter", messages_gateway, "msgs/deepseek-chat"),
        ]
        envelope_keys = {
            "id",
            "object",
            "created_at",
            "status",
            "model",
            "output",
            "output_text",
            "usage",
            "error",
            "incomplete_details",
        }
        for name, gateway, model in cases:
            with self.subTest(path=name):
                status, _, body = gateway.post(
                    "/v1/responses",
                    {
                        "model": model,
                        "input": "hi",
                        "max_output_tokens": 64,
                    },
                )
                self.assertEqual(status, 200)
                response = json.loads(body)
                self.assertEqual(set(response), envelope_keys)
                self.assertEqual(response["object"], "response")
                self.assertEqual(response["status"], "completed")
                self.assertEqual(response["model"], model)
                self.assertIsInstance(response["id"], str)
                self.assertTrue(response["id"])
                self.assertIsInstance(response["created_at"], int)
                self.assertIsInstance(response["output"], list)
                self.assertIsInstance(response["output_text"], str)
                self.assertIsNone(response["error"])
                self.assertIsNone(response["incomplete_details"])
                usage = response["usage"]
                self.assertEqual(
                    set(usage),
                    {
                        "input_tokens",
                        "input_tokens_details",
                        "output_tokens",
                        "output_tokens_details",
                        "total_tokens",
                    },
                )
                self.assertEqual(
                    set(usage["input_tokens_details"]),
                    {"cached_tokens", "cache_write_tokens"},
                )
                self.assertEqual(
                    set(usage["output_tokens_details"]),
                    {"reasoning_tokens"},
                )
                self.assertEqual(
                    usage["total_tokens"],
                    usage["input_tokens"] + usage["output_tokens"],
                )

    def test_request_detail_returns_bodies_and_reasoning_effort(self):
        payload = {
            "model": "primary/deepseek-v4.1-flash",
            "input": "hello detail",
            "reasoning": {"effort": "high"},
        }
        status, headers, _ = self.gateway.post(
            "/v1/responses",
            payload,
            headers={"X-Request-ID": "detail-req-1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-request-id"), "detail-req-1")

        detail = self._wait_request_detail("request_id=detail-req-1")
        event = detail.get("event") or {}
        self.assertEqual(event.get("request_id"), "detail-req-1")
        self.assertEqual(event.get("model"), "primary/deepseek-v4.1-flash")
        self.assertEqual(event.get("reasoning_effort"), "high")
        record = detail.get("record") or {}
        self.assertTrue(detail.get("records_enabled"))
        self.assertTrue(record.get("available"))
        self.assertFalse(record.get("request_truncated"))
        self.assertFalse(record.get("upstream_request_truncated"))
        self.assertFalse(record.get("response_truncated"))

        client_request = json.loads(record["request_body"])
        self.assertEqual(client_request["input"], "hello detail")
        self.assertEqual(client_request["reasoning"], {"effort": "high"})
        upstream_request = json.loads(record["upstream_request_body"])
        self.assertEqual(upstream_request["model"], "deepseek-v4.1-flash")
        self.assertEqual(upstream_request["reasoning"], {"effort": "high"})
        upstream_response = json.loads(record["upstream_response_body"])
        self.assertEqual(upstream_response["id"], "resp_1")
        self.assertNotIn("output_text", upstream_response)
        response = json.loads(record["response_body"])
        self.assertEqual(response["id"], "resp_1")
        self.assertEqual(response["status"], "completed")
        self.assertIn("output_text", response)

        status, _, by_id_body = self.gateway.get(
            f"/api/stats/request?id={event['id']}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(by_id_body)["event"]["request_id"],
            "detail-req-1",
        )

        status, _, recent_body = self.gateway.get(
            "/api/stats/recent?limit=10&request_id=detail-req-1"
        )
        self.assertEqual(status, 200)
        recent = json.loads(recent_body)
        self.assertEqual(recent["total"], 1)
        self.assertTrue(recent["events"][0]["has_record"])
        self.assertEqual(recent["events"][0]["reasoning_effort"], "high")

    def test_request_detail_records_adapter_stream_sse(self):
        payload = {
            "model": "deepseek/deepseek-chat",
            "input": "stream detail",
            "stream": True,
            "reasoning": {"effort": "max"},
        }
        status, _, body = self.gateway.post(
            "/v1/responses",
            payload,
            headers={"X-Request-ID": "detail-stream-1"},
        )
        self.assertEqual(status, 200)
        events = _sse_payloads(body)
        self.assertEqual(events[-1]["type"], "response.completed")

        detail = self._wait_request_detail("request_id=detail-stream-1")
        event = detail.get("event") or {}
        record = detail.get("record") or {}
        self.assertEqual(event.get("reasoning_effort"), "max")
        self.assertEqual(event.get("adapter"), "responses_via_chat_v1")
        self.assertEqual(event.get("upstream_protocol"), "chat_completions")
        self.assertTrue(record.get("available"))

        client_request = json.loads(record["request_body"])
        self.assertEqual(client_request["stream"], True)
        self.assertEqual(client_request["reasoning"], {"effort": "max"})
        upstream_request = json.loads(record["upstream_request_body"])
        self.assertEqual(upstream_request["model"], "deepseek-chat")
        self.assertEqual(upstream_request["stream"], True)
        self.assertEqual(upstream_request["reasoning_effort"], "max")
        self.assertNotIn("reasoning", upstream_request)
        self.assertIn("cmpl_1", record["upstream_response_body"])
        self.assertNotIn(
            "response.completed", record["upstream_response_body"]
        )
        self.assertIn("response.completed", record["response_body"])
        self.assertIn("hello", record["response_body"])

    def test_request_id_header_and_usage(self):
        def wait_recent(request_id: str) -> dict:
            recent: dict = {}
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                _, _, body = self.gateway.get(
                    "/api/stats/recent?limit=10&request_id=" + request_id
                )
                recent = json.loads(body)
                if recent.get("total"):
                    return recent
                time.sleep(0.05)
            return recent

        status, headers, _ = self.gateway.post(
            "/v1/responses",
            {"model": "primary/deepseek-v4.1-flash", "input": "hi"},
            headers={"X-Request-ID": "client-req-42"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-request-id"), "client-req-42")
        recent = wait_recent("client-req-42")
        self.assertEqual(recent.get("total"), 1)
        self.assertEqual(
            recent["events"][0]["request_id"], "client-req-42"
        )

        status, headers, _ = self.gateway.post(
            "/v1/responses",
            {"model": "primary/deepseek-v4.1-flash", "input": "hi"},
            headers={"X-Request-ID": "bad id"},
        )
        self.assertEqual(status, 200)
        generated = headers.get("x-request-id", "")
        self.assertRegex(generated, r"^req_[0-9a-f]{32}$")
        recent = wait_recent(generated)
        self.assertEqual(recent.get("total"), 1)
        self.assertEqual(recent["events"][0]["request_id"], generated)

    def test_streaming_client_disconnect_still_records_usage(self):
        payload = json.dumps(
            {
                "model": "deepseek/deepseek-chat",
                "input": "hi",
                "stream": True,
            }
        ).encode("utf-8")
        sock = socket.create_connection(
            ("127.0.0.1", self.gateway.port), timeout=10
        )
        try:
            sock.sendall(
                b"POST /v1/responses HTTP/1.1\r\n"
                + f"Host: 127.0.0.1:{self.gateway.port}\r\n".encode("ascii")
                + b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + payload
            )
            data = b""
            deadline = time.time() + 5
            while b"response.created" not in data and time.time() < deadline:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.assertIn(b"response.created", data)
        finally:
            sock.close()

        _, summary = self.gateway.get_json(
            "/api/stats/summary?range=today", retries=80
        )
        self.assertEqual(summary["total_requests"], 1)
        self.assertEqual(summary["total_tokens"], 120)
        self.assertEqual(summary["input_tokens"], 100)
        self.assertEqual(summary["cache_read_tokens"], 40)
        self.assertEqual(summary["output_tokens"], 20)

    def test_deepseek_responses_rejects_unsupported_stateful_features(self):
        before = len(_DeepSeekUpstream.received_paths)
        status, _, body = self.gateway.post(
            "/v1/responses",
            {
                "model": "deepseek/deepseek-chat",
                "input": "hi",
                "store": True,
            },
        )
        self.assertEqual(status, 400)
        payload = json.loads(body)
        self.assertEqual(payload["error"]["code"], "unsupported_feature")
        self.assertEqual(len(_DeepSeekUpstream.received_paths), before)

    def test_messages_error_uses_anthropic_envelope(self):
        status, _, body = self.gateway.post(
            "/v1/messages",
            {"model": "missing/nope", "messages": []},
        )
        self.assertEqual(status, 404)
        payload = json.loads(body)
        self.assertEqual(payload["type"], "error")
        self.assertEqual(payload["error"]["type"], "not_found_error")

    def test_admin_overview_and_secondary_pages(self):
        status, _, body = self.gateway.get("/api/admin/overview")
        self.assertEqual(status, 200)
        overview = json.loads(body)
        self.assertIn("gateway", overview)
        self.assertIn("providers", overview)
        self.assertIn("models", overview)
        provider = next(
            item for item in overview["providers"] if item["id"] == "deepseek"
        )
        self.assertIn(
            "responses_via_chat_v1",
            {item["name"] for item in provider["adapters"]},
        )
        model = next(
            item
            for item in overview["models"]
            if item["slug"] == "deepseek/deepseek-chat"
        )
        self.assertIn("chat_completions", model["native_protocols"])
        self.assertEqual(
            model["compatibility"][0]["adapter"], "responses_via_chat_v1"
        )
        self.assertEqual(
            [item["effort"] for item in model["supported_reasoning_levels"]],
            ["low", "high", "max"],
        )
        self.assertNotIn("reasoning_levels", model)
        self.assertEqual(model["default_reasoning_level"], "high")
        self.assertEqual(
            model["pricing"],
            {
                "input": 2.0,
                "output": 8.0,
                "cache_read": 0.5,
                "cache_write": None,
                "currency": "CNY",
                "tiers": 0,
                "adapter": "standard",
                "adapter_label": "标准计价",
                "adapter_summary": "",
                "peak_multiplier": 1.0,
                "rules": 0,
                "rule_summary": "",
                "rule_summary_zh": "",
                "rule_summary_en": "",
                "source": {"type": "local", "label": "本地配置"},
                "source_type": "local",
                "source_label": "本地配置",
                "updated_at": 0.0,
            },
        )

        _, theme_headers, theme_body = self.gateway.get(
            "/static/shared/theme.css"
        )
        self.assertIn("text/css", theme_headers.get("content-type", ""))
        theme_css = theme_body.decode("utf-8")
        _, admin_css_headers, admin_css_body = self.gateway.get(
            "/static/admin/admin.css"
        )
        self.assertIn("text/css", admin_css_headers.get("content-type", ""))
        admin_css = admin_css_body.decode("utf-8")
        self.assertIn("color-scheme: dark", theme_css)
        self.assertIn("--scrollbar-thumb", theme_css)
        self.assertIn("*::-webkit-scrollbar", theme_css)
        self.assertIn("@supports not selector(::-webkit-scrollbar)", theme_css)
        self.assertIn("--on-accent", theme_css)
        self.assertIn(":focus-visible", theme_css)
        self.assertIn("position: sticky; top: 0; z-index: 20;", theme_css)
        _, toast_css_headers, toast_css_body = self.gateway.get(
            "/static/shared/toast.css"
        )
        self.assertIn("text/css", toast_css_headers.get("content-type", ""))
        self.assertIn(".toast-region", toast_css_body.decode("utf-8"))
        _, toast_js_headers, toast_js_body = self.gateway.get(
            "/static/shared/toast.js"
        )
        self.assertIn(
            "javascript", toast_js_headers.get("content-type", "")
        )
        self.assertIn(
            "LLMGatewayToast", toast_js_body.decode("utf-8")
        )
        self.assertIn("overscroll-behavior-x: contain", admin_css)
        self.assertNotIn("overscroll-behavior: contain", admin_css)
        self.assertIn("scrollbar-gutter: stable", admin_css)
        _, admin_js_headers, admin_js_body = self.gateway.get(
            "/static/admin/admin.js"
        )
        self.assertIn(
            "javascript", admin_js_headers.get("content-type", "")
        )
        admin_js = admin_js_body.decode("utf-8")
        self.assertIn("showToast", admin_js)
        self.assertNotIn("showBanner", admin_js)
        _, _, admin_i18n_body = self.gateway.get(
            "/static/admin/i18n.js"
        )
        admin_i18n = admin_i18n_body.decode("utf-8")

        for path in (
            "/admin/providers",
            "/admin/models",
            "/admin/system",
            "/admin/api-keys",
        ):
            status, headers, body = self.gateway.get(path)
            self.assertEqual(status, 200)
            self.assertIn("text/html", headers.get("content-type", ""))
            page = body.decode("utf-8")
            self.assertIn("LLM Gateway 管理中心", page)
            self.assertIn('<html lang="zh-CN">', page)
            self.assertIn(
                '<meta name="llm-gateway-language" content="zh" />', page
            )
            self.assertIn('id="langSeg"', page)
            self.assertIn('id="themeToggle"', page)
            self.assertIn('class="page-shell-header"', page)
            self.assertIn(':root[data-theme="dark"]', theme_css)
            self.assertIn('theme-icon-moon', page)
            self.assertIn('theme-icon-sun', page)
            if path == "/admin/models":
                self.assertIn("费用配置", admin_i18n)
                self.assertIn('id="refreshModelsBtn"', page)
                self.assertNotIn('id="reloadBtn"', page)
                self.assertIn("/api/models/refresh", admin_js)
                self.assertIn("adapter_summary", admin_js)
                self.assertIn("model-filter-bar", admin_css)
                self.assertIn("catalog-table", admin_css)
                self.assertIn("model-detail-panel", admin_css)
                self.assertIn("visibility-toggle", admin_js)
                self.assertIn("visibility-toggle", admin_css)
                self.assertIn("/api/admin/models/visibility", admin_js)
                self.assertIn("minimumFractionDigits: 2", admin_js)
                self.assertIn("Responses 转 Chat", admin_i18n)
                self.assertIn("会出现在客户端模型列表", admin_i18n)
                self.assertIn("不会出现在客户端模型列表", admin_i18n)
                self.assertRegex(
                    page,
                    r'href="/static/admin/admin\.css\?v=[0-9a-f]{12}"',
                )
                self.assertRegex(
                    page,
                    r'href="/static/shared/toast\.css\?v=[0-9a-f]{12}"',
                )
                self.assertRegex(
                    page,
                    r'src="/static/admin/admin\.js\?v=[0-9a-f]{12}"',
                )
                self.assertRegex(
                    page,
                    r'src="/static/shared/toast\.js\?v=[0-9a-f]{12}"',
                )
            if path == "/admin/api-keys":
                self.assertIn('data-page="api-keys"', page)
                self.assertIn('id="applyForm"', admin_js)
                self.assertIn("supportsReasoningEffort", admin_js)
                self.assertIn("reasoningEffortFormat", admin_js)
                self.assertIn("vscodeProtocolForModel", admin_js)
                self.assertIn("apikey.recommended", admin_i18n)
                self.assertIn("推荐", admin_i18n)
                self.assertIn('id="codexSnippet"', admin_js)

    def test_deepseek_responses_accepts_namespace_tools(self):
        status, _, body = self.gateway.post(
            "/v1/responses",
            {
                "model": "deepseek/deepseek-chat",
                "input": "use workspace tool",
                "tools": [
                    {
                        "type": "namespace",
                        "name": "workspace",
                        "description": "Workspace tools",
                        "tools": [
                            {
                                "type": "function",
                                "name": "read_file",
                                "description": "Read a file",
                                "parameters": {
                                    "type": "object",
                                    "properties": {
                                        "path": {"type": "string"}
                                    },
                                },
                            }
                        ],
                    }
                ],
            },
        )
        self.assertEqual(status, 200, body.decode("utf-8"))
        sent = _DeepSeekUpstream.received_bodies[-1]
        self.assertEqual(len(sent["tools"]), 1)
        alias = sent["tools"][0]["function"]["name"]
        self.assertEqual(alias, "workspace__read_file")
        self.assertIn(
            "Tool namespace: workspace",
            sent["tools"][0]["function"]["description"],
        )

    def test_deepseek_responses_streaming_translation(self):
        status, headers, body = self.gateway.post(
            "/v1/responses",
            {
                "model": "deepseek/deepseek-chat",
                "instructions": "sys",
                "input": "hi",
                "stream": True,
            },
            headers={"User-Agent": "codex_cli_rs/1.0"},
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("content-type", ""))
        text = body.decode("utf-8")
        self.assertIn("event: response.created", text)
        self.assertIn("event: response.reasoning_summary_text.delta", text)
        self.assertIn("event: response.output_text.delta", text)
        self.assertIn('"delta": "hello"', text)
        self.assertIn("event: response.completed", text)
        self.assertIn('"input_tokens": 100', text)
        self.assertIn('"cached_tokens": 40', text)
        self.assertIn('"output_tokens": 20', text)

        self.assertEqual(_DeepSeekUpstream.received_paths[-1], "/chat/completions")
        sent = _DeepSeekUpstream.received_bodies[-1]
        self.assertEqual(sent["model"], "deepseek-chat")
        self.assertTrue(sent["stream"])
        self.assertEqual(sent["stream_options"], {"include_usage": True})
        self.assertEqual(sent["messages"][0]["role"], "system")
        self.assertEqual(sent["messages"][1]["content"], "hi")
        auth = _DeepSeekUpstream.received_headers[-1].get("Authorization", "")
        self.assertEqual(auth, "Bearer sk-test-deepseek")

        _, summary = self.gateway.get_json("/api/stats/summary?range=today")
        self.assertEqual(summary["total_requests"], 1)
        self.assertEqual(summary["total_tokens"], 120)
        self.assertAlmostEqual(summary["total_cost"], 0.0003, places=8)
        _, models = self.gateway.get_json("/api/stats/models?range=today")
        self.assertEqual(models["models"][0]["provider"], "deepseek")
        self.assertEqual(models["models"][0]["model"], "deepseek/deepseek-chat")

    def test_deepseek_responses_non_streaming(self):
        status, _, body = self.gateway.post(
            "/v1/responses",
            {"model": "deepseek/deepseek-chat", "input": "hi"},
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["object"], "response")
        self.assertEqual(data["output_text"], "hello")
        self.assertEqual(data["usage"]["input_tokens"], 100)
        self.assertEqual(
            data["usage"]["input_tokens_details"]["cached_tokens"], 40
        )
        self.assertEqual(data["usage"]["output_tokens"], 20)

    def test_deepseek_anthropic_messages(self):
        status, _, body = self.gateway.post(
            "/v1/messages",
            {
                "model": "deepseek/deepseek-chat",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={"User-Agent": "claude-cli/2.0"},
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["content"][0]["text"], "hi")
        self.assertEqual(
            _DeepSeekUpstream.received_paths[-1], "/anthropic/v1/messages"
        )
        sent = _DeepSeekUpstream.received_bodies[-1]
        self.assertEqual(sent["model"], "deepseek-chat")
        headers_recv = _DeepSeekUpstream.received_headers[-1]
        self.assertEqual(
            headers_recv.get("x-api-key"), "sk-test-deepseek"
        )
        self.assertEqual(
            headers_recv.get("Authorization"), "Bearer sk-test-deepseek"
        )

        _, summary = self.gateway.get_json("/api/stats/summary?range=today")
        self.assertEqual(summary["total_requests"], 1)
        self.assertEqual(summary["input_tokens"], 85)
        self.assertEqual(summary["cache_read_tokens"], 20)
        self.assertEqual(summary["cache_write_tokens"], 5)
        self.assertEqual(summary["output_tokens"], 15)
        self.assertEqual(summary["total_tokens"], 100)

    def test_messages_passthrough_preserves_output_config_effort(self):
        status, _, _ = self.gateway.post(
            "/v1/messages",
            {
                "model": "deepseek/deepseek-chat",
                "max_tokens": 4096,
                "output_config": {"effort": "max"},
                "messages": [{"role": "user", "content": "你好"}],
            },
        )
        self.assertEqual(status, 200)
        sent = _DeepSeekUpstream.received_bodies[-1]
        self.assertEqual(sent["model"], "deepseek-chat")
        self.assertEqual(sent["output_config"], {"effort": "max"})

    def test_responses_native_passthrough_preserves_reasoning_effort(self):
        status, _, _ = self.gateway.post(
            "/v1/responses",
            {
                "model": "primary/deepseek-v4.1-flash",
                "input": "hi",
                "reasoning": {"effort": "max"},
            },
        )
        self.assertEqual(status, 200)
        sent = _PrimaryUpstream.received_bodies[-1]
        self.assertEqual(sent["model"], "deepseek-v4.1-flash")
        self.assertEqual(sent["reasoning"], {"effort": "max"})
        self.assertNotIn("output_config", sent)

    def test_deepseek_chat_adapter_preserves_max_reasoning_effort(self):
        for effort_payload in (
            {"reasoning": {"effort": "max"}},
            {"output_config": {"effort": "max"}},
        ):
            with self.subTest(payload=effort_payload):
                status, _, _ = self.gateway.post(
                    "/v1/responses",
                    {
                        "model": "deepseek/deepseek-chat",
                        "input": "hi",
                        **effort_payload,
                    },
                )
                self.assertEqual(status, 200)
                sent = _DeepSeekUpstream.received_bodies[-1]
                self.assertEqual(sent["reasoning_effort"], "max")
                self.assertNotIn("reasoning", sent)
                self.assertNotIn("output_config", sent)

    def test_models_catalog_dashboard_and_chat_passthrough(self):
        status, _, body = self.gateway.get("/v1/models")
        self.assertEqual(status, 200)
        model_ids = {item["id"] for item in json.loads(body)["data"]}
        self.assertIn("primary/deepseek-v4.1-flash", model_ids)
        self.assertIn("deepseek/deepseek-chat", model_ids)
        self.assertIn("deepseek/deepseek-reasoner", model_ids)
        self.assertNotIn("deepseek-chat", model_ids)

        status, _, body = self.gateway.get("/v1/model_catalog.json")
        self.assertEqual(status, 200)
        by_slug = {
            item["slug"]: item for item in json.loads(body)["models"]
        }
        self.assertEqual(
            by_slug["primary/deepseek-v4.1-flash"]["visibility"], "list"
        )
        self.assertEqual(
            by_slug["deepseek/deepseek-chat"]["visibility"], "list"
        )
        self.assertEqual(
            by_slug["deepseek/deepseek-reasoner"]["visibility"], "list"
        )
        deepseek_chat = by_slug["deepseek/deepseek-chat"]
        self.assertEqual(
            deepseek_chat["display_name"], "deepseek/deepseek-chat"
        )
        self.assertEqual(deepseek_chat["context_window"], 1048576)
        self.assertEqual(deepseek_chat["max_context_window"], 1048576)
        self.assertEqual(
            deepseek_chat["input_modalities"], ["text", "image"]
        )

        status, _, body = self.gateway.post("/api/models/refresh", {})
        self.assertEqual(status, 200)
        refreshed = json.loads(body)
        self.assertEqual(refreshed["count"], len(refreshed["models"]))
        self.assertIn("deepseek/deepseek-chat", refreshed["models"])
        self.assertEqual(deepseek_chat["default_reasoning_level"], "high")
        self.assertEqual(
            [
                item["effort"]
                for item in deepseek_chat["supported_reasoning_levels"]
            ],
            ["low", "high", "max"],
        )
        self.assertNotIn("deepseek-v4.1-flash", by_slug)

        status, headers, body = self.gateway.get("/dashboard")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        dashboard = body.decode("utf-8")
        status, theme_headers, theme_body = self.gateway.get(
            "/static/shared/theme.css"
        )
        self.assertEqual(status, 200)
        self.assertIn("text/css", theme_headers.get("content-type", ""))
        theme_css = theme_body.decode("utf-8")
        status, css_headers, css_body = self.gateway.get(
            "/static/dashboard/dashboard.css"
        )
        self.assertEqual(status, 200)
        self.assertIn("text/css", css_headers.get("content-type", ""))
        dashboard_css = css_body.decode("utf-8")
        status, js_headers, js_body = self.gateway.get(
            "/static/dashboard/dashboard.js"
        )
        self.assertEqual(status, 200)
        self.assertIn("javascript", js_headers.get("content-type", ""))
        dashboard_js = js_body.decode("utf-8")
        status, _, i18n_body = self.gateway.get(
            "/static/dashboard/i18n.js"
        )
        self.assertEqual(status, 200)
        dashboard_i18n = i18n_body.decode("utf-8")
        self.assertIn("LLM Gateway 用量看板", dashboard)
        self.assertIn('<html lang="zh-CN">', dashboard)
        self.assertIn(
            '<meta name="llm-gateway-language" content="zh" />', dashboard
        )
        self.assertIn('id="langSeg"', dashboard)
        self.assertIn("每日使用明细", dashboard)
        self.assertIn("模型使用占比", dashboard)
        self.assertIn('id="pieCanvas"', dashboard)
        self.assertIn('id="dateRangeInput"', dashboard)
        self.assertIn('id="detailModal"', dashboard)
        self.assertIn("/api/stats/request", dashboard_js)
        self.assertIn("openRequestDetail", dashboard_js)
        self.assertIn("toggleSelected: false", dashboard_js)
        self.assertIn("onHide: () =>", dashboard_js)
        self.assertIn("if (dateRangePicker !== picker) return;", dashboard_js)
        self.assertIn('"dateRange.placeholder": "选择日期（支持单日）"', dashboard_i18n)
        self.assertIn('id="themeToggle"', dashboard)
        self.assertIn("TOKEN_SEVERITY_LEVELS", dashboard_js)
        self.assertIn("tokenValueHtml", dashboard_js)
        self.assertIn('"tokens.severityTitle": "总 Token {total}（达到 {threshold} 阈值）"', dashboard_i18n)
        self.assertIn(".token-value.token-high", dashboard_css)
        self.assertIn('class="table-scroll table-scroll-daily"', dashboard)
        self.assertIn('class="table-scroll table-scroll-recent"', dashboard)
        self.assertIn('class="page-shell-header"', dashboard)
        self.assertIn("scrollbar-gutter: stable", dashboard_css)
        self.assertIn("overscroll-behavior-x: contain", dashboard_css)
        self.assertIn("overflow: auto; max-height: 420px; overscroll-behavior-x: contain;", dashboard_css)
        self.assertIn("max-height: 250px; overflow-y: auto;", dashboard_css)
        self.assertIn("--popover-shadow", dashboard_css)
        self.assertIn("var(--on-accent)", dashboard_css)
        self.assertIn(".table-scroll-daily { max-height: 240px; }", dashboard_css)
        self.assertIn(".table-scroll-recent { max-height: 440px;", dashboard_css)
        self.assertIn(
            ".table-scroll-recent th, .table-scroll-recent td { padding: 5px 8px; line-height: 1.1; }",
            dashboard_css,
        )
        self.assertIn(
            ".table-scroll-recent .btn.small { height: 24px; vertical-align: middle; }",
            dashboard_css,
        )
        self.assertIn("position: sticky; top: 0; z-index: 20;", theme_css)
        self.assertIn(
            "refreshRecent && recentOpen ? fetchRecent() : Promise.resolve(null)",
            dashboard_js,
        )
        self.assertIn(
            'loadAll({ refreshRecent: false })',
            dashboard_js,
        )
        self.assertIn(
            'recentCard.addEventListener("toggle"',
            dashboard_js,
        )
        self.assertNotIn('id="alertBanner"', dashboard)
        self.assertIn(':root[data-theme="dark"]', theme_css)
        self.assertIn('theme-icon-moon', dashboard)
        self.assertIn('theme-icon-sun', dashboard)
        self.assertIn('data-range="today" class="active"', dashboard)
        self.assertNotIn('data-range="30d" class="active"', dashboard)
        self.assertIn('data-range="180d"', dashboard)
        self.assertIn('retentionDays: 180', dashboard_js)
        self.assertIn('range: "today"', dashboard_js)
        self.assertIn('id="trendRangeSeg"', dashboard)
        self.assertIn('data-trend-range="7d" class="active"', dashboard)
        self.assertNotIn('data-trend-range="30d" class="active"', dashboard)
        self.assertIn('data-trend-range="180d"', dashboard)
        self.assertIn('trendRange: "7d"', dashboard_js)
        self.assertIn(".quota-track.exceeded .quota-fill", dashboard_css)
        self.assertIn("/vendor/chart.umd.min.js", dashboard)
        self.assertIn("/vendor/air-datepicker.js", dashboard)
        self.assertIn("/vendor/air-datepicker.css", dashboard)
        self.assertRegex(
            dashboard,
            r'href="/vendor/air-datepicker\.css\?v=[0-9a-f]{12}"',
        )
        self.assertRegex(
            dashboard,
            r'href="/static/dashboard/dashboard\.css\?v=[0-9a-f]{12}"',
        )
        self.assertIn("/api/stats/daily", dashboard_js)
        self.assertIn('value="token_breakdown"', dashboard)
        self.assertNotIn('value="success_rate"', dashboard)
        self.assertIn('id="perfCard"', dashboard)
        self.assertIn('id="perfRangeSeg"', dashboard)
        self.assertIn('data-perf-range="30d" class="active"', dashboard)
        self.assertIn('data-perf-range="180d"', dashboard)
        self.assertIn('id="perfLatencyCanvas"', dashboard)
        self.assertIn('id="perfQualityCanvas"', dashboard)
        self.assertIn('perfRange: "30d"', dashboard_js)
        self.assertIn('id="perfGranularitySel"', dashboard)
        self.assertIn('granularity: state.perfGranularity', dashboard_js)
        self.assertIn('"gran.hour"', dashboard_i18n)
        self.assertIn('id="monthProjectedTokens"', dashboard)
        self.assertIn('id="monthSuccessRate"', dashboard)
        self.assertIn('id="monthAvgDuration"', dashboard)
        self.assertIn('id="monthCacheHitRate"', dashboard)
        self.assertIn('id="monthTokenBar"', dashboard)
        self.assertIn('id="monthTokenLegend"', dashboard)
        self.assertIn('href="/admin/api-keys"', dashboard)
        self.assertIn("Responses 转 Chat", dashboard_i18n)
        self.assertIn("fmtCostExact", dashboard_js)
        self.assertNotIn("<${symbol}", dashboard_js)
        self.assertIn("roundPrice(n).toFixed(2)", dashboard_js)
        self.assertIn("精确估算：", dashboard_i18n)
        self.assertLess(
            dashboard.index('id="dailyCard"'),
            dashboard.index('id="recentCard"'),
        )
        self.assertLess(
            dashboard.index('id="chartWrap"'),
            dashboard.index('id="dailyCard"'),
        )
        self.assertLess(
            dashboard.index('id="chartWrap"'),
            dashboard.index('id="perfCard"'),
        )
        self.assertLess(
            dashboard.index('id="perfCard"'),
            dashboard.index('id="dailyCard"'),
        )
        self.assertLess(
            dashboard.index('id="dailyCard"'),
            dashboard.index('id="modelTable"'),
        )

        status, headers, body = self.gateway.get("/vendor/chart.umd.min.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("content-type", ""))
        self.assertGreater(len(body), 10000)

        status, headers, body = self.gateway.get(
            "/vendor/air-datepicker.js"
        )
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("content-type", ""))
        self.assertGreater(len(body), 10000)

        status, headers, body = self.gateway.get(
            "/vendor/air-datepicker.css"
        )
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers.get("content-type", ""))
        self.assertGreater(len(body), 10000)

        status, _, _ = self.gateway.get("/vendor/../gateway.py")
        self.assertEqual(status, 404)

        status, headers, body = self.gateway.get(
            "/static/shared/bootstrap.js"
        )
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("content-type", ""))
        self.assertIn("llm-gateway-language", body.decode("utf-8"))

        status, _, _ = self.gateway.get("/static/../gateway.py")
        self.assertEqual(status, 404)

        status, _, body = self.gateway.post(
            "/v1/chat/completions",
            {
                "model": "deepseek/deepseek-chat",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 200)
        chat_data = json.loads(body)
        self.assertEqual(
            chat_data["choices"][0]["message"]["content"], "hello"
        )
        self.assertEqual(
            _DeepSeekUpstream.received_paths[-1], "/chat/completions"
        )
        _, summary = self.gateway.get_json("/api/stats/summary?range=today")
        self.assertEqual(summary["total_requests"], 1)
        status, _, body = self.gateway.get("/api/stats/daily?range=today")
        self.assertEqual(status, 200)
        daily = json.loads(body)
        self.assertEqual(len(daily["days"]), 1)
        self.assertEqual(daily["days"][0]["requests"], 1)
        status, _, body = self.gateway.get("/api/stats/storage")
        self.assertEqual(status, 200)
        storage = json.loads(body)
        self.assertTrue(storage["incremental_auto_vacuum"])
        self.assertEqual(storage["rows"], 1)
        self.assertEqual(storage["retention_days"], 90)

    def test_model_catalog_downstream_visibility_switch(self):
        status, _, body = self.gateway.get("/api/admin/overview")
        self.assertEqual(status, 200)
        overview = json.loads(body)
        targets = [
            item
            for item in overview.get("models", [])
            if item.get("enabled", True)
            and str(item.get("slug") or "").startswith("deepseek/")
        ]
        self.assertTrue(targets)
        slug = str(targets[0]["slug"])
        model_requests_before = len(
            _PrimaryUpstream.received_model_requests
        )

        status, _, body = self.gateway.post(
            "/api/admin/models/visibility",
            {"model": slug, "enabled": False},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            len(_PrimaryUpstream.received_model_requests),
            model_requests_before,
        )
        result = json.loads(body)
        self.assertFalse(result["enabled"])
        self.assertTrue(result["excluded"])
        config = json.loads(
            self.gateway.config_path.read_text(encoding="utf-8")
        )
        self.assertIn(slug, config.get("excluded_models", []))

        _, _, body = self.gateway.get("/v1/models")
        ids = {item["id"] for item in json.loads(body)["data"]}
        self.assertNotIn(slug, ids)
        _, _, body = self.gateway.get("/v1/model_catalog.json")
        catalog_slugs = {
            item["slug"] for item in json.loads(body).get("models", [])
        }
        self.assertNotIn(slug, catalog_slugs)
        status, _, body = self.gateway.get("/api/admin/overview")
        self.assertEqual(status, 200)
        admin_models = {
            item["slug"]: item
            for item in json.loads(body).get("models", [])
        }
        self.assertIn(slug, admin_models)
        self.assertFalse(admin_models[slug]["enabled"])
        status, _, body = self.gateway.post(
            "/v1/chat/completions",
            {
                "model": slug,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 404, body)

        status, _, body = self.gateway.post(
            "/api/admin/models/visibility",
            {"model": slug, "enabled": True},
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["enabled"])
        config = json.loads(
            self.gateway.config_path.read_text(encoding="utf-8")
        )
        self.assertNotIn(slug, config.get("excluded_models", []))
        _, _, body = self.gateway.get("/v1/models")
        ids = {item["id"] for item in json.loads(body)["data"]}
        self.assertIn(slug, ids)


class QuotaEnforcementTests(unittest.TestCase):
    def setUp(self) -> None:
        _DeepSeekUpstream.received_headers.clear()
        _DeepSeekUpstream.received_bodies.clear()
        _DeepSeekUpstream.received_paths.clear()

        self.primary = ThreadingHTTPServer(
            ("127.0.0.1", 0), _PrimaryUpstream
        )
        self.primary.daemon_threads = True
        threading.Thread(target=self.primary.serve_forever, daemon=True).start()
        self.addCleanup(self.primary.server_close)
        self.addCleanup(self.primary.shutdown)

        self.deepseek = ThreadingHTTPServer(
            ("127.0.0.1", 0), _DeepSeekUpstream
        )
        self.deepseek.daemon_threads = True
        threading.Thread(target=self.deepseek.serve_forever, daemon=True).start()
        self.addCleanup(self.deepseek.server_close)
        self.addCleanup(self.deepseek.shutdown)

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        ds_port = self.deepseek.server_address[1]
        config = {
            "listen": {"host": "127.0.0.1", "port": _free_port()},
            "codex_catalog_path": str(root / "models.llm.json"),
            "default_model": "deepseek/deepseek-chat",
            "providers": [
                {
                    "id": "deepseek",
                    "display_name": "DeepSeek",
                    "type": "http",
                    "prefix": "deepseek/",
                    "strip_prefix": True,
                    "api_key_env": "TEST_DEEPSEEK_KEY",
                    "base_url": f"http://127.0.0.1:{ds_port}",
                    "responses_mode": "via_chat_completions",
                    "endpoints": {
                        "chat_completions": (
                            f"http://127.0.0.1:{ds_port}/chat/completions"
                        ),
                        "models": f"http://127.0.0.1:{ds_port}/models",
                    },
                    "models": [{"id": "deepseek-chat"}],
                }
            ],
            "stats": {
                "enabled": True,
                "db_path": str(root / "usage.db"),
                "retention_days": 90,
                "pricing": {
                    "currency": "CNY",
                    "models": {
                        "deepseek/*": {
                            "input": 2.0,
                            "output": 8.0,
                            "cache_read": 0.5,
                        }
                    },
                },
                "quota": {
                    "warn_ratio": 0.8,
                    "rules": [
                        {
                            "id": "ds-req-block",
                            "scope": "provider",
                            "target": "deepseek",
                            "action": "block",
                            "daily": {"requests": 2},
                        },
                        {
                            "id": "ds-token-warn",
                            "scope": "model",
                            "target": "deepseek/deepseek-chat",
                            "action": "warn",
                            "daily": {"tokens": 50},
                        },
                    ],
                },
            },
        }
        self.gateway = _RunningGateway(
            config, env_extra={"TEST_DEEPSEEK_KEY": "sk-test-deepseek"}
        )
        self.addCleanup(self.gateway.close)

    def test_warn_header_then_block(self):
        status1, _, _ = self.gateway.post(
            "/v1/responses",
            {"model": "deepseek/deepseek-chat", "input": "one"},
        )
        self.assertEqual(status1, 200)

        status2, headers2, _ = self.gateway.post(
            "/v1/responses",
            {"model": "deepseek/deepseek-chat", "input": "two"},
        )
        self.assertEqual(status2, 200)
        self.assertEqual(
            headers2.get("x-llm-quota-status"), "exceeded"
        )
        self.assertEqual(headers2.get("x-llm-quota-rule"), "ds-token-warn")

        calls_before = len(_DeepSeekUpstream.received_paths)
        status3, headers3, body3 = self.gateway.post(
            "/v1/responses",
            {"model": "deepseek/deepseek-chat", "input": "three"},
        )
        self.assertEqual(status3, 429)
        self.assertEqual(headers3.get("x-llm-quota-status"), "blocked")
        self.assertEqual(
            len(_DeepSeekUpstream.received_paths), calls_before
        )
        error_body = json.loads(body3)
        self.assertEqual(
            error_body["error"]["type"], "quota_exceeded"
        )

        _, summary = self.gateway.get_json("/api/stats/summary?range=today")
        self.assertEqual(summary["total_requests"], 3)
        self.assertEqual(summary["blocked_requests"], 1)
        self.assertEqual(summary["quota_alert_requests"], 2)

        status, _, body = self.gateway.get("/api/stats/quotas")
        self.assertEqual(status, 200)
        quotas = json.loads(body)
        self.assertEqual(len(quotas["rules"]), 2)
        self.assertTrue(quotas["alerts"])
        by_id = {rule["id"]: rule for rule in quotas["rules"]}
        self.assertEqual(by_id["ds-req-block"]["status"], "blocked")
        self.assertEqual(by_id["ds-token-warn"]["status"], "exceeded")

    def test_local_rejections_do_not_consume_request_quota(self):
        for _ in range(3):
            status, _, body = self.gateway.post(
                "/v1/responses",
                {
                    "model": "deepseek/deepseek-chat",
                    "input": "hi",
                    "store": True,
                },
            )
            self.assertEqual(status, 400, body)
            self.assertIn("unsupported_feature", body.decode("utf-8"))

        _, _, body = self.gateway.get("/api/stats/quotas")
        quotas = json.loads(body)
        by_id = {rule["id"]: rule for rule in quotas["rules"]}
        daily = by_id["ds-req-block"]["daily"]
        self.assertEqual(daily[0]["metric"], "requests")
        self.assertEqual(daily[0]["used"], 0)
        self.assertEqual(daily[0]["status"], "ok")

        status, _, body = self.gateway.post(
            "/v1/responses",
            {"model": "deepseek/deepseek-chat", "input": "ok"},
        )
        self.assertEqual(status, 200, body)
        _, _, body = self.gateway.get("/api/stats/quotas")
        quotas = json.loads(body)
        by_id = {rule["id"]: rule for rule in quotas["rules"]}
        daily = by_id["ds-req-block"]["daily"]
        self.assertEqual(daily[0]["used"], 1)
        self.assertEqual(daily[0]["status"], "ok")


class AccessControlTests(unittest.TestCase):
    def test_ip_allowlist_matching(self):
        self.assertTrue(
            gw_runtime.is_ip_allowed("127.0.0.1", ["192.168.0.0/16"])
        )
        self.assertTrue(
            gw_runtime.is_ip_allowed(
                "198.51.100.25", ["198.51.100.0/24"]
            )
        )
        self.assertFalse(
            gw_runtime.is_ip_allowed("8.8.8.8", ["192.168.0.0/16"])
        )
        self.assertTrue(gw_runtime.is_ip_allowed("8.8.8.8", []))

    def test_token_enforcement_and_dashboard_cookie(self):
        _PrimaryUpstream.received_models.clear()
        _PrimaryUpstream.received_auth.clear()
        _PrimaryUpstream.received_paths.clear()

        primary = ThreadingHTTPServer(("127.0.0.1", 0), _PrimaryUpstream)
        primary.daemon_threads = True
        threading.Thread(target=primary.serve_forever, daemon=True).start()
        self.addCleanup(primary.server_close)
        self.addCleanup(primary.shutdown)

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        primary_port = primary.server_address[1]
        config = {
            "listen": {"host": "127.0.0.1", "port": _free_port()},
            "access": {
                "allowed_ips": ["127.0.0.0/8"],
                "token": "test-access-token",
                "token_label": "shared",
                "user_tokens": [
                    {"label": "alice", "token": "alice-access-token"},
                    {"label": "local", "token": "local-access-token"},
                ],
            },
            "codex_catalog_path": str(root / "models.llm.json"),
            "default_model": "primary/deepseek-v4.1-flash",
            "default_provider": "primary",
            "providers": [
                {
                    "id": "primary",
                    "display_name": "Primary",
                    "type": "http",
                    "prefix": "primary/",
                    "strip_prefix": True,
                    "bearer_token": "primary-token",
                    "base_url": f"http://127.0.0.1:{primary_port}/v1",
                    "models_url": (
                        f"http://127.0.0.1:{primary_port}/v1/models"
                    ),
                }
            ],
            "stats": {
                "enabled": True,
                "db_path": str(root / "usage.db"),
                "retention_days": 90,
            },
        }
        gateway = _RunningGateway(config)
        self.addCleanup(gateway.close)

        self.assertEqual(gateway.get("/health")[0], 200)
        self.assertEqual(gateway.get("/v1/models")[0], 200)

        status, _, body = gateway.get(
            "/api/stats/summary?range=today",
            headers={"Accept": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["enabled"])

        status, headers, body = gateway.get(
            "/dashboard", headers={"Accept": "text/html"}
        )
        self.assertEqual(status, 200)
        self.assertIn("LLM Gateway 用量看板", body.decode("utf-8"))

        for route in (
            "/admin/providers",
            "/admin/models",
            "/admin/system",
            "/admin/api-keys",
            "/api/admin/overview",
        ):
            status, _, _ = gateway.get(
                route,
                headers=(
                    {"Accept": "text/html"}
                    if route.startswith("/admin/")
                    else {"Accept": "application/json"}
                ),
            )
            self.assertEqual(status, 200, route)

        status, _, body = gateway.post("/api/models/refresh", {})
        self.assertEqual(status, 200)
        self.assertIn("models", json.loads(body))
        status, _, body = gateway.post(
            "/api/admin/models/visibility", {}
        )
        self.assertEqual(status, 400)
        status, _, _ = gateway.post(
            "/api/admin/models/visibility",
            {},
            headers={"Authorization": "Bearer test-access-token"},
        )
        self.assertEqual(status, 400)

        status, headers, _ = gateway.get(
            "/dashboard?token=test-access-token",
            headers={"Accept": "text/html"},
        )
        self.assertEqual(status, 200)
        self.assertIn(
            "llm_gateway_token=test-access-token",
            headers.get("set-cookie", ""),
        )
        status, headers, body = gateway.get(
            "/dashboard?token=alice-access-token",
            headers={"Accept": "text/html"},
        )
        self.assertEqual(status, 200)
        self.assertIn(
            "llm_gateway_token=alice-access-token",
            headers.get("set-cookie", ""),
        )
        dashboard_html = body.decode("utf-8")
        self.assertIn('id="tokenSel"', dashboard_html)
        self.assertIn('<option value="">全部用户</option>', dashboard_html)
        self.assertNotIn("全部用户 API Key", dashboard_html)
        self.assertNotIn("本机（local）", dashboard_html)
        self.assertNotIn("默认 Token（default）", dashboard_html)
        log_path = root / "gateway.log"
        for _ in range(50):
            if log_path.is_file() and "token=***" in log_path.read_text(
                encoding="utf-8", errors="replace"
            ):
                break
            time.sleep(0.02)
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        self.assertIn("token=***", log_text)
        self.assertNotIn("test-access-token", log_text)
        self.assertNotIn("alice-access-token", log_text)

        status, _, _ = gateway.get(
            "/api/stats/summary?range=today",
            headers={"Authorization": "Bearer test-access-token"},
        )
        self.assertEqual(status, 200)
        status, _, _ = gateway.get(
            "/api/stats/summary?range=today",
            headers={"x-api-key": "test-access-token"},
        )
        self.assertEqual(status, 200)
        status, _, _ = gateway.get(
            "/api/stats/summary?range=today",
            headers={"Cookie": "llm_gateway_token=test-access-token"},
        )
        self.assertEqual(status, 200)

        status, _, body = gateway.post(
            "/v1/responses",
            {"model": "primary/deepseek-v4.1-flash", "input": "hi"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(
            json.loads(body)["error"]["type"], "authentication_error"
        )
        self.assertEqual(_PrimaryUpstream.received_models, [])

        status, _, body = gateway.post(
            "/v1/responses",
            {"model": "primary/deepseek-v4.1-flash", "input": "hi"},
            headers={"Authorization": "Bearer test-access-token"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "completed")

        status, _, _ = gateway.post(
            "/v1/responses",
            {"model": "primary/deepseek-v4.1-flash", "input": "hi"},
            headers={"x-api-key": "test-access-token"},
        )
        self.assertEqual(status, 200)

        status, _, _ = gateway.post(
            "/v1/responses",
            {"model": "primary/deepseek-v4.1-flash", "input": "hi"},
            headers={"Authorization": "Bearer alice-access-token"},
        )
        self.assertEqual(status, 200)

        status, _, _ = gateway.post(
            "/v1/responses",
            {"model": "primary/deepseek-v4.1-flash", "input": "hi"},
            headers={"Authorization": "Bearer local-access-token"},
        )
        self.assertEqual(status, 200)

        status, _, _ = gateway.post(
            "/v1/responses",
            {"model": "primary/deepseek-v4.1-flash", "input": "hi"},
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(status, 401)

        def wait_summary(token: str, label: str, expected: int) -> dict:
            data: dict = {}
            for _ in range(50):
                status, _, body = gateway.get(
                    "/api/stats/summary?range=today&token_label=" + label,
                    headers={"Authorization": f"Bearer {token}"},
                )
                data = json.loads(body)
                if status == 200 and data.get("total_requests") == expected:
                    return data
                time.sleep(0.05)
            return data

        shared_summary = wait_summary("test-access-token", "shared", 2)
        self.assertEqual(shared_summary["total_requests"], 2)
        alice_summary = wait_summary("alice-access-token", "alice", 1)
        self.assertEqual(alice_summary["total_requests"], 1)
        local_summary = wait_summary("local-access-token", "local", 1)
        self.assertEqual(local_summary["total_requests"], 1)

        status, _, body = gateway.get(
            "/api/stats/models?range=today",
            headers={"Authorization": "Bearer alice-access-token"},
        )
        self.assertEqual(status, 200)
        models = json.loads(body)
        self.assertEqual(
            {
                item["token_label"]
                for item in models["filters"]["tokens"]
            },
            {"shared", "alice", "local"},
        )
        status, _, body = gateway.get(
            "/api/stats/models?range=today&token_label=alice",
            headers={"Authorization": "Bearer alice-access-token"},
        )
        self.assertEqual(status, 200)
        filtered_models = json.loads(body)
        self.assertEqual(
            sum(item["requests"] for item in filtered_models["models"]), 1
        )

        status, _, body = gateway.get(
            "/api/stats/recent?limit=10",
            headers={"Authorization": "Bearer test-access-token"},
        )
        self.assertEqual(status, 200)
        recent = json.loads(body)
        recent_labels = {
            event["token_label"] for event in recent["events"]
        }
        self.assertTrue({"shared", "alice"}.issubset(recent_labels))
        self.assertEqual(recent["limit"], 10)
        self.assertEqual(recent["offset"], 0)
        self.assertIn("total", recent)
        self.assertIn("has_more", recent)

        status, _, body = gateway.get(
            "/api/stats/recent?limit=1&offset=1&result=ok",
            headers={"Authorization": "Bearer test-access-token"},
        )
        self.assertEqual(status, 200)
        paged = json.loads(body)
        self.assertEqual(paged["limit"], 1)
        self.assertEqual(paged["offset"], 1)
        self.assertLessEqual(len(paged["events"]), 1)

    def test_self_service_access_token_apply(self):
        _PrimaryUpstream.received_models.clear()
        _PrimaryUpstream.received_auth.clear()
        _PrimaryUpstream.received_paths.clear()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        primary = ThreadingHTTPServer(("127.0.0.1", 0), _PrimaryUpstream)
        primary.daemon_threads = True
        threading.Thread(
            target=primary.serve_forever, daemon=True
        ).start()
        self.addCleanup(primary.server_close)
        self.addCleanup(primary.shutdown)

        primary_port = primary.server_address[1]
        config = {
            "listen": {"host": "127.0.0.1", "port": _free_port()},
            "access": {
                "allowed_ips": ["127.0.0.0/8"],
                "token": "shared-access-token",
                "token_label": "shared",
            },
            "codex_catalog_path": str(root / "models.llm.json"),
            "default_model": "primary/deepseek-v4.1-flash",
            "default_provider": "primary",
            "providers": [
                {
                    "id": "primary",
                    "display_name": "Primary",
                    "type": "http",
                    "prefix": "primary/",
                    "strip_prefix": True,
                    "bearer_token": "primary-token",
                    "base_url": f"http://127.0.0.1:{primary_port}/v1",
                    "models_url": (
                        f"http://127.0.0.1:{primary_port}/v1/models"
                    ),
                }
            ],
            "stats": {
                "enabled": True,
                "db_path": str(root / "usage.db"),
                "retention_days": 90,
            },
        }
        gateway = _RunningGateway(config)
        self.addCleanup(gateway.close)

        status, _, body = gateway.get(
            "/token", headers={"Accept": "text/html"}
        )
        self.assertEqual(status, 200)
        page = body.decode("utf-8")
        self.assertIn("LLM Gateway 管理中心", page)
        self.assertIn("申请 API Key", page)
        self.assertNotIn("申请访问 Token", page)
        self.assertIn('data-page="api-keys"', page)
        status, _, admin_js_body = gateway.get("/static/admin/admin.js")
        self.assertEqual(status, 200)
        admin_js = admin_js_body.decode("utf-8")
        self.assertIn('id="applyForm"', admin_js)
        self.assertIn('id="codexSnippet"', admin_js)
        self.assertIn('id="tokenEnvSnippet"', admin_js)
        self.assertIn('id="claudeSnippet"', admin_js)
        self.assertIn('id="customEndpoint"', admin_js)
        self.assertIn('id="publicOriginInput"', admin_js)
        self.assertIn('id="vscodeConfig"', admin_js)
        self.assertIn('id="apiKeyHistoryBody"', admin_js)
        self.assertIn("/api/access/revoke", admin_js)
        self.assertIn("statefulResponses: false", admin_js)
        self.assertIn('env_key = "LLM_GATEWAY_API_KEY"', admin_js)
        self.assertNotIn("experimental_bearer_token", admin_js)

        status, _, body = gateway.post(
            "/api/access/apply", {"label": "bob"}
        )
        self.assertEqual(status, 201)
        issued = json.loads(body)
        self.assertEqual(issued["label"], "bob")
        self.assertEqual(
            issued["default_model"], "primary/deepseek-v4.1-flash"
        )
        token = issued["token"]
        self.assertGreaterEqual(len(token), 32)
        self.assertRegex(issued["id"], r"^[0-9a-f]{16}$")

        status, _, body = gateway.get("/api/admin/overview")
        self.assertEqual(status, 200)
        overview = json.loads(body)
        token_history = overview["access"]["tokens"]
        self.assertEqual(len(token_history), 1)
        self.assertEqual(token_history[0]["id"], issued["id"])
        self.assertEqual(token_history[0]["status"], "active")
        overview_body = body.decode("utf-8")
        self.assertNotIn(token, overview_body)
        self.assertNotIn("token_sha256", overview_body)

        status, _, _ = gateway.post(
            "/v1/responses",
            {
                "model": "primary/deepseek-v4.1-flash",
                "input": "hi",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(status, 200)

        summary: dict = {}
        deadline = time.time() + 3
        while time.time() < deadline:
            status, _, body = gateway.get(
                "/api/stats/summary?range=today&token_label=bob"
            )
            summary = json.loads(body)
            if status == 200 and summary.get("total_requests") == 1:
                break
            time.sleep(0.05)
        self.assertEqual(summary["total_requests"], 1)

        status, _, _ = gateway.post(
            "/api/access/apply", {"label": ""}
        )
        self.assertEqual(status, 400)
        status, _, _ = gateway.post(
            "/api/access/apply", {"label": "local"}
        )
        self.assertEqual(status, 400)

        store_path = root / "access-tokens.json"
        self.assertTrue(store_path.is_file())
        stored = store_path.read_text(encoding="utf-8")
        self.assertIn("bob", stored)
        self.assertNotIn(token, stored)

        status, _, _ = gateway.post(
            "/api/access/revoke", {"id": "invalid"}
        )
        self.assertEqual(status, 400)
        status, _, _ = gateway.post(
            "/api/access/revoke", {"id": "0" * 16}
        )
        self.assertEqual(status, 404)
        status, _, body = gateway.post(
            "/api/access/revoke", {"id": issued["id"]}
        )
        self.assertEqual(status, 200)
        revoked_body = json.loads(body)
        self.assertEqual(revoked_body["token"]["status"], "revoked")
        self.assertEqual(revoked_body["tokens"][0]["status"], "revoked")
        self.assertNotIn(token, body.decode("utf-8"))

        status, _, _ = gateway.post(
            "/v1/responses",
            {
                "model": "primary/deepseek-v4.1-flash",
                "input": "hi",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(status, 401)
        stored_after_revoke = store_path.read_text(encoding="utf-8")
        self.assertNotIn(token, stored_after_revoke)
        self.assertIn("revoked_at", stored_after_revoke)


class PricingSyncTests(unittest.TestCase):
    LITELLM_MARKDOWN = """# DeepSeek Chat API Pricing

| Provider | Model name | Input | Output | Cache read |
|---|---|---|---|---|
| DeepSeek | `deepseek-chat` | $0.28 | $0.42 | $0.028 |
| Inference APIs | `inferenceapis/deepseek-chat` | $0.19 | $0.38 | $0.04 |
"""

    @staticmethod
    def _provider(
        provider_id: str,
        base_url: str = "https://api.deepseek.com",
        display_name: str = "",
    ) -> dict:
        return {
            "id": provider_id,
            "display_name": display_name or provider_id.title(),
            "type": "http",
            "prefix": f"{provider_id}/",
            "strip_prefix": True,
            "base_url": base_url,
        }

    def _config(
        self,
        root: Path,
        providers: list[dict],
        *,
        pricing: dict | None = None,
    ) -> gw_config.Config:
        pricing_cfg: dict = {
            "currency": "CNY",
            "exchange_rates": {"USD": 7.2},
            "remote": {"enabled": True},
        }
        for key, value in (pricing or {}).items():
            pricing_cfg[key] = value
        data = {
            "model_cache_path": str(root / "models-cache.json"),
            "codex_catalog_path": str(root / "models.llm.json"),
            "providers": providers,
            "stats": {"enabled": False, "pricing": pricing_cfg},
        }
        path = root / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return gw_config.Config(path)

    @staticmethod
    def _deepseek_multiplier() -> dict:
        return {
            "when": {
                "utc_days": {"in": ["mon", "tue", "wed", "thu", "fri"]},
                "any": [
                    {
                        "all": [
                            {"utc_hours": {"gte": "01:00"}},
                            {"utc_hours": {"lt": "04:00"}},
                        ]
                    },
                    {
                        "all": [
                            {"utc_hours": {"gte": "06:00"}},
                            {"utc_hours": {"lt": "10:00"}},
                        ]
                    },
                ],
                "not": {"holiday": {"equals": "CN"}},
            },
            "factor": 2,
        }

    def _deepseek_shard(
        self,
        price: float = 0.15,
        output: float = 0.6,
        cache_read: float = 0.003,
    ) -> dict:
        return {
            "id": "deepseek",
            "name": "DeepSeek",
            "models": {
                "deepseek-flash": {
                    "id": "deepseek-flash",
                    "canonical_id": "deepseek/deepseek-v4.1-flash-1214",
                    "limit": {"context": 1048576, "output": 393216},
                    "cost": {
                        "text": {
                            "input": {
                                "price": price,
                                "cache": {"read": cache_read},
                            },
                            "output": {"price": output},
                        },
                        "multipliers": [self._deepseek_multiplier()],
                    },
                }
            },
        }

    @staticmethod
    def _index_payload(
        provider_ids: list[str], hash_value: str = "hash-1"
    ) -> dict:
        return {
            "providers": {
                provider_id: {
                    "id": provider_id,
                    "name": provider_id.title(),
                    "doc": f"https://docs.example/{provider_id}",
                    "hash": hash_value,
                }
                for provider_id in provider_ids
            }
        }

    @staticmethod
    def _fetch_result(
        payload: object | None = None,
        *,
        etag: str = "",
        status: int = 200,
        not_modified: bool = False,
    ) -> gw_model_sources.FetchResult:
        return gw_model_sources.FetchResult(
            url="https://example.test",
            body=json.dumps(payload) if payload is not None else "",
            status=status,
            etag=etag,
            last_modified="",
            not_modified=not_modified,
        )

    def _syncer_with_deepseek_shard(
        self,
        config: gw_config.Config,
        shard: dict,
        hash_value: str = "hash-1",
        now: float = 1000.0,
    ) -> gw_pricing_sync.PricingSyncer:
        syncer = gw_pricing_sync.PricingSyncer(config)
        syncer.index = {
            "etag": "idx-1",
            "last_modified": "",
            "checked_at": now,
            "error_at": 0.0,
            "providers": {
                "deepseek": {
                    "id": "deepseek",
                    "name": "DeepSeek",
                    "doc": "https://docs.example/deepseek",
                    "hash": hash_value,
                }
            },
        }
        syncer.providers = {
            "deepseek": {
                "hash": hash_value,
                "etag": "shard-1",
                "last_modified": "",
                "checked_at": now,
                "error_at": 0.0,
                "error_hash": "",
                "models": gw_pricing_sync.PricingSyncer._normalize_provider_shard(
                    shard
                ),
            }
        }
        syncer._provider_map_cache.clear()
        return syncer

    def test_models_dev_provider_mapping_mainstream(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            providers = [
                self._provider("deepseek"),
                self._provider(
                    "moonshot", "https://api.moonshot.ai/v1"
                ),
                self._provider("kimi", "https://api.moonshot.cn/v1"),
                self._provider(
                    "gemini",
                    "https://generativelanguage.googleapis.com/v1beta",
                ),
                self._provider(
                    "vertex",
                    "https://us-central1-aiplatform.googleapis.com/v1",
                ),
                self._provider(
                    "qwen",
                    "https://dashscope.aliyuncs.com/compatible-mode/v1",
                ),
                self._provider(
                    "alibaba",
                    "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                    "Alibaba",
                ),
                self._provider(
                    "glm", "https://open.bigmodel.cn/api/paas/v4"
                ),
                self._provider("zhipu", "https://api.z.ai/api/paas/v4"),
                self._provider("minimax", "https://api.minimax.io/v1"),
                self._provider(
                    "minimax-cn", "https://api.minimax.cn/v1"
                ),
                self._provider(
                    "openrouter", "https://openrouter.ai/api/v1"
                ),
                self._provider(
                    "custom-provider", "https://example.invalid/v1"
                ),
            ]
            config = self._config(
                root,
                providers,
                pricing={
                    "remote": {
                        "enabled": True,
                        "providers": {"custom-provider": "deepseek"},
                    }
                },
            )
            syncer = gw_pricing_sync.PricingSyncer(config)
            syncer.index = {
                "providers": self._index_payload(
                    [
                        "deepseek",
                        "moonshotai",
                        "moonshotai-cn",
                        "google",
                        "google-vertex",
                        "alibaba",
                        "alibaba-cn",
                        "zhipuai",
                        "zai",
                        "minimax",
                        "minimax-cn",
                        "openrouter",
                    ]
                )["providers"]
            }
            syncer._provider_map_cache.clear()
            resolved = {
                provider.id: syncer._resolve_dev_provider_id(provider)
                for provider in config.providers
            }
            self.assertEqual(
                resolved,
                {
                    "deepseek": "deepseek",
                    "moonshot": "moonshotai",
                    "kimi": "moonshotai-cn",
                    "gemini": "google",
                    "vertex": "google-vertex",
                    "qwen": "alibaba-cn",
                    "alibaba": "alibaba",
                    "glm": "zhipuai",
                    "zhipu": "zai",
                    "minimax": "minimax",
                    "minimax-cn": "minimax-cn",
                    "openrouter": "openrouter",
                    "custom-provider": "deepseek",
                },
            )

    def test_models_dev_cache_conditional_and_disk_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = self._config(root, [self._provider("deepseek")])
            index_payload = self._index_payload(["deepseek"], "h1")
            index_mock = mock.Mock(
                return_value=self._fetch_result(
                    index_payload, etag="idx-1"
                )
            )
            shard_mock = mock.Mock(
                return_value=self._fetch_result(
                    self._deepseek_shard(0.15), etag="shard-1"
                )
            )
            litellm_mock = mock.Mock(
                side_effect=AssertionError("shard model must not fall back")
            )
            with (
                mock.patch.object(
                    gw_pricing_sync,
                    "fetch_models_dev_index",
                    index_mock,
                ),
                mock.patch.object(
                    gw_pricing_sync,
                    "fetch_models_dev_provider_shard",
                    shard_mock,
                ),
                mock.patch.object(
                    gw_pricing_sync,
                    "fetch_litellm_markdown_result",
                    litellm_mock,
                ),
            ):
                syncer = gw_pricing_sync.PricingSyncer(config)
                snapshot = syncer.refresh(
                    {"deepseek": ["deepseek/deepseek-flash"]}
                )
                self.assertEqual(snapshot["error"], "")
                self.assertEqual(
                    snapshot["providers"]["deepseek"]["model_count"], 1
                )
                self.assertEqual(index_mock.call_count, 1)
                self.assertEqual(shard_mock.call_count, 1)
                self.assertEqual(index_mock.call_args.kwargs["etag"], "")
                self.assertEqual(shard_mock.call_args.kwargs["etag"], "")
                entries = syncer.pricing_entries()["deepseek"]
                self.assertEqual(entries["deepseek-flash"]["input"], 0.15)
                self.assertEqual(
                    entries["deepseek-flash"]["source"]["type"],
                    "models_dev",
                )
                syncer.refresh({"deepseek": ["deepseek/deepseek-flash"]})
                self.assertEqual(index_mock.call_count, 1)
                self.assertEqual(shard_mock.call_count, 1)
                self.assertTrue(config.pricing_cache_path)
                self.assertTrue(Path(config.pricing_cache_path).is_file())

            with (
                mock.patch.object(
                    gw_pricing_sync,
                    "fetch_models_dev_index",
                    index_mock,
                ),
                mock.patch.object(
                    gw_pricing_sync,
                    "fetch_models_dev_provider_shard",
                    shard_mock,
                ),
                mock.patch.object(
                    gw_pricing_sync,
                    "fetch_litellm_markdown_result",
                    litellm_mock,
                ),
            ):
                reloaded = gw_pricing_sync.PricingSyncer(config)
                self.assertEqual(
                    reloaded.pricing_entries()["deepseek"][
                        "deepseek-flash"
                    ]["input"],
                    0.15,
                )
                index_payload2 = self._index_payload(["deepseek"], "h2")
                index_mock.return_value = self._fetch_result(
                    index_payload2, etag="idx-2"
                )
                shard_mock.return_value = self._fetch_result(
                    self._deepseek_shard(0.20), etag="shard-2"
                )
                reloaded.refresh(
                    {"deepseek": ["deepseek/deepseek-flash"]}, manual=True
                )
                self.assertEqual(index_mock.call_args.kwargs["etag"], "idx-1")
                self.assertEqual(
                    shard_mock.call_args.kwargs["etag"], "shard-1"
                )
                self.assertEqual(
                    reloaded.pricing_entries()["deepseek"][
                        "deepseek-flash"
                    ]["input"],
                    0.20,
                )
                index_mock.return_value = self._fetch_result(
                    status=304, etag="idx-2", not_modified=True
                )
                shard_mock.return_value = self._fetch_result(
                    status=304, etag="shard-2", not_modified=True
                )
                snapshot = reloaded.refresh(
                    {"deepseek": ["deepseek/deepseek-flash"]}, manual=True
                )
                self.assertEqual(snapshot["error"], "")
                self.assertEqual(
                    reloaded.pricing_entries()["deepseek"][
                        "deepseek-flash"
                    ]["input"],
                    0.20,
                )

    def test_models_dev_multiplier_rules_override_local_pricing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = self._config(
                root,
                [self._provider("deepseek")],
                pricing={
                    "models": {
                        "deepseek/deepseek-flash": {
                            "input": 100.0,
                            "output": 200.0,
                        },
                        "deepseek/deepseek-legacy": {
                            "input": 9.0,
                            "output": 18.0,
                        },
                    },
                    "adapters": {
                        "deepseek": {
                            "type": "weekday_peak",
                            "windows": [
                                {
                                    "start": "00:00",
                                    "end": "23:59",
                                    "multiplier": 5.0,
                                }
                            ],
                        }
                    },
                },
            )
            syncer = self._syncer_with_deepseek_shard(
                config, self._deepseek_shard(0.15)
            )
            table = gw_pricing.PricingTable(
                config.pricing_config, syncer.pricing_entries()
            )
            price = table.lookup(
                "deepseek",
                "deepseek/deepseek-flash",
                "deepseek-flash",
            )
            assert price is not None
            self.assertEqual(price.input_per_m, 0.15)
            self.assertEqual(price.output_per_m, 0.6)
            self.assertEqual(price.currency, "USD")
            self.assertEqual(price.source["type"], "models_dev")
            self.assertFalse(price.rate.apply_adapter)
            self.assertEqual(price.peak_multiplier, 2.0)
            self.assertEqual(
                gw_pricing.describe_pricing_rules(
                    price.rate.rules, "zh"
                ),
                "峰时 ×2（周一至周五，01:00–04:00、06:00–10:00 UTC，"
                "CN 节假日除外）",
            )

            metrics = gw_stats.UsageMetrics(
                input_tokens=1_000_000,
                uncached_input_tokens=1_000_000,
                total_tokens=1_000_000,
            )

            def cost_at(*args: int) -> float:
                moment = datetime.datetime(
                    *args, tzinfo=datetime.timezone.utc
                )
                return table.calculate(
                    "deepseek",
                    "deepseek/deepseek-flash",
                    "deepseek-flash",
                    metrics,
                    ts=moment.timestamp(),
                )[0]

            self.assertAlmostEqual(cost_at(2026, 12, 21, 2, 0), 2.16)
            self.assertAlmostEqual(cost_at(2026, 12, 21, 5, 0), 1.08)
            self.assertAlmostEqual(cost_at(2026, 10, 1, 2, 0), 1.08)
            legacy = table.lookup(
                "deepseek",
                "deepseek/deepseek-legacy",
                "deepseek-legacy",
            )
            assert legacy is not None
            self.assertEqual(legacy.input_per_m, 9.0)
            self.assertEqual(legacy.currency, "CNY")
            self.assertEqual(legacy.source["type"], "local")

    def test_remote_prefer_local_uses_local_pricing_for_provider(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = self._config(
                root,
                [self._provider("deepseek")],
                pricing={
                    "remote": {"prefer_local": ["deepseek"]},
                    "adapters": {
                        "deepseek": {
                            "type": "deepseek_weekday_peak",
                        }
                    },
                    "models": {
                        "deepseek/deepseek-flash": {
                            "input": 1.0,
                            "output": 4.0,
                            "cache_read": 0.02,
                        }
                    },
                },
            )
            syncer = self._syncer_with_deepseek_shard(
                config, self._deepseek_shard(0.15)
            )
            table = gw_pricing.PricingTable(
                config.pricing_config, syncer.pricing_entries()
            )
            price = table.lookup(
                "deepseek",
                "deepseek/deepseek-flash",
                "deepseek-flash",
            )
            assert price is not None
            self.assertEqual(price.input_per_m, 1.0)
            self.assertEqual(price.output_per_m, 4.0)
            self.assertEqual(price.currency, "CNY")
            self.assertEqual(price.source["type"], "local")
            self.assertTrue(price.rate.apply_adapter)

            metrics = gw_stats.UsageMetrics(
                input_tokens=1_000_000,
                cache_read_tokens=1_000_000,
                total_tokens=1_000_000,
            )

            def cost_at(*args: int) -> float:
                moment = datetime.datetime(
                    *args, tzinfo=datetime.timezone.utc
                )
                return table.calculate(
                    "deepseek",
                    "deepseek/deepseek-flash",
                    "deepseek-flash",
                    metrics,
                    ts=moment.timestamp(),
                )[0]

            self.assertAlmostEqual(cost_at(2026, 12, 21, 2, 0), 0.04)
            self.assertAlmostEqual(cost_at(2026, 12, 21, 5, 0), 0.02)
            self.assertAlmostEqual(cost_at(2026, 10, 1, 2, 0), 0.02)

            missing = table.lookup(
                "deepseek",
                "deepseek/deepseek-v4.1-flash",
                "deepseek-v4.1-flash",
            )
            assert missing is not None
            self.assertEqual(missing.currency, "USD")
            self.assertEqual(missing.source["type"], "models_dev")

    def test_litellm_hours_boundaries_and_off_peak_rules(self) -> None:
        self.assertEqual(
            gw_model_sources._litellm_hours_condition("14:00-00:00"),
            {"utc_hours": {"gte": "14:00"}},
        )
        self.assertEqual(
            gw_model_sources._litellm_hours_condition("22:00-02:00"),
            {
                "any": [
                    {"utc_hours": {"gte": "22:00"}},
                    {"utc_hours": {"lt": "02:00"}},
                ]
            },
        )

        def table_for(hours: str) -> gw_pricing.PricingTable:
            entry = {
                "input_cost_per_token": 1e-6,
                "output_cost_per_token": 2e-6,
                "off_peak_pricing": {
                    "input_cost_per_token": 0.5e-6,
                    "output_cost_per_token": 1e-6,
                    "hours_utc": hours,
                },
            }
            pricing_entry = gw_model_sources.to_pricing_entry(
                gw_model_sources.normalize_litellm_entry(entry)
            )
            assert pricing_entry is not None
            return gw_pricing.PricingTable(
                {"currency": "USD", "exchange_rates": {"USD": 1.0}},
                {"deepseek": {"deepseek-chat": pricing_entry}},
            )

        metrics = gw_stats.UsageMetrics(
            input_tokens=1_000_000,
            uncached_input_tokens=1_000_000,
            total_tokens=1_000_000,
        )
        table = table_for("14:00-00:00")

        def cost_at(table: gw_pricing.PricingTable, hour: int) -> float:
            moment = datetime.datetime(
                2026, 12, 21, hour, 0, tzinfo=datetime.timezone.utc
            )
            return table.calculate(
                "deepseek",
                "deepseek/deepseek-chat",
                "deepseek-chat",
                metrics,
                ts=moment.timestamp(),
            )[0]

        self.assertAlmostEqual(cost_at(table, 13), 1.0)
        self.assertAlmostEqual(cost_at(table, 14), 0.5)
        self.assertAlmostEqual(cost_at(table, 23), 0.5)
        overnight = table_for("22:00-02:00")
        self.assertAlmostEqual(cost_at(overnight, 23), 0.5)
        self.assertAlmostEqual(cost_at(overnight, 1), 0.5)
        self.assertAlmostEqual(cost_at(overnight, 2), 1.0)

    def test_litellm_fallback_cap_manual_and_provider_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = self._config(
                root,
                [self._provider("deepseek")],
                pricing={
                    "remote": {
                        "enabled": True,
                        "litellm_fallback": True,
                        "litellm_max_models": 2,
                    }
                },
            )
            syncer = self._syncer_with_deepseek_shard(
                config, self._deepseek_shard()
            )
            calls: list[str] = []

            def fake_fetch(
                model_id: str, **kwargs: object
            ) -> gw_model_sources.FetchResult:
                calls.append(model_id)
                return gw_model_sources.FetchResult(
                    url=f"https://models.litellm.ai/models/{model_id}.md",
                    body=self.LITELLM_MARKDOWN,
                    etag=f"etag-{model_id}",
                )

            with mock.patch.object(
                gw_pricing_sync.time, "time", return_value=1001.0
            ), mock.patch.object(
                gw_pricing_sync,
                "fetch_litellm_markdown_result",
                side_effect=fake_fetch,
            ):
                snapshot = syncer.refresh(
                    {
                        "deepseek": [
                            "deepseek/deepseek-flash",
                            "deepseek/deepseek-chat",
                            "deepseek/deepseek-reasoner",
                            "deepseek/deepseek-coder",
                        ]
                    }
                )
                self.assertEqual(
                    calls, ["deepseek-chat", "deepseek-reasoner"]
                )
                self.assertEqual(snapshot["model_fallback_count"], 2)
                self.assertNotIn(
                    "deepseek:deepseek-coder",
                    snapshot["model_fallbacks"],
                )
                entries = syncer.pricing_entries()["deepseek"]
                self.assertEqual(entries["deepseek-chat"]["input"], 0.28)
                self.assertEqual(
                    entries["deepseek-chat"]["source"]["type"], "litellm"
                )
                self.assertNotEqual(entries["deepseek-chat"]["input"], 0.19)

            with mock.patch.object(
                gw_pricing_sync.time, "time", return_value=1002.0
            ), mock.patch.object(
                gw_pricing_sync,
                "fetch_models_dev_index",
                return_value=self._fetch_result(
                    status=304, etag="idx-1", not_modified=True
                ),
            ), mock.patch.object(
                gw_pricing_sync,
                "fetch_models_dev_provider_shard",
                return_value=self._fetch_result(
                    status=304, etag="shard-1", not_modified=True
                ),
            ), mock.patch.object(
                gw_pricing_sync,
                "fetch_litellm_markdown_result",
                side_effect=fake_fetch,
            ):
                snapshot = syncer.refresh(
                    {
                        "deepseek": [
                            "deepseek/deepseek-flash",
                            "deepseek/deepseek-chat",
                            "deepseek/deepseek-reasoner",
                            "deepseek/deepseek-coder",
                        ]
                    },
                    manual=True,
                )
                self.assertIn("deepseek-coder", calls)
                self.assertIn(
                    "deepseek:deepseek-coder",
                    snapshot["model_fallbacks"],
                )
                self.assertEqual(snapshot["model_fallback_count"], 3)

    def test_litellm_fallback_negative_and_error_ttls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = self._config(
                root,
                [self._provider("deepseek")],
                pricing={"remote": {"enabled": True}},
            )
            shard = self._deepseek_shard()
            shard["models"] = {}
            syncer = self._syncer_with_deepseek_shard(config, shard)
            calls: list[str] = []

            def fake_fetch(
                model_id: str, **kwargs: object
            ) -> gw_model_sources.FetchResult | None:
                calls.append(model_id)
                if model_id == "deepseek-missing":
                    return gw_model_sources.FetchResult(
                        url="https://models.litellm.ai/models/deepseek-missing.md",
                        status=404,
                    )
                return None

            def run(now: float) -> dict:
                syncer.index["checked_at"] = now
                syncer.providers["deepseek"]["checked_at"] = now
                with mock.patch.object(
                    gw_pricing_sync.time, "time", return_value=now
                ), mock.patch.object(
                    gw_pricing_sync,
                    "fetch_litellm_markdown_result",
                    side_effect=fake_fetch,
                ):
                    return syncer.refresh(
                        {"deepseek": ["deepseek/deepseek-missing"]}
                    )

            snapshot = run(1000.0)
            self.assertEqual(calls, ["deepseek-missing"])
            self.assertTrue(
                snapshot["model_fallbacks"]["deepseek:deepseek-missing"][
                    "not_found"
                ]
            )
            run(1000.0 + 3600)
            self.assertEqual(calls, ["deepseek-missing"])
            run(1000.0 + 25 * 3600)
            self.assertEqual(calls, ["deepseek-missing", "deepseek-missing"])

            calls.clear()
            syncer.models.clear()

            def run_error(now: float) -> dict:
                syncer.index["checked_at"] = now
                syncer.providers["deepseek"]["checked_at"] = now
                with mock.patch.object(
                    gw_pricing_sync.time, "time", return_value=now
                ), mock.patch.object(
                    gw_pricing_sync,
                    "fetch_litellm_markdown_result",
                    side_effect=fake_fetch,
                ):
                    return syncer.refresh(
                        {"deepseek": ["deepseek/deepseek-error"]}
                    )

            snapshot = run_error(2000.0)
            self.assertEqual(calls, ["deepseek-error"])
            self.assertTrue(
                snapshot["model_fallbacks"]["deepseek:deepseek-error"][
                    "error"
                ]
            )
            run_error(2000.0 + 600)
            self.assertEqual(calls, ["deepseek-error"])
            run_error(2000.0 + 31 * 60)
            self.assertEqual(calls, ["deepseek-error", "deepseek-error"])

    def test_litellm_fallback_cache_is_provider_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = self._config(
                root,
                [
                    self._provider("deepseek"),
                    self._provider(
                        "alias",
                        "https://api.deepseek.com",
                        "DeepSeek",
                    ),
                ],
                pricing={
                    "remote": {
                        "enabled": True,
                        "providers": {"alias": "deepseek"},
                    }
                },
            )
            shard = self._deepseek_shard()
            shard["models"] = {}
            syncer = self._syncer_with_deepseek_shard(config, shard)
            calls: list[str] = []

            def fake_fetch(
                model_id: str, **kwargs: object
            ) -> gw_model_sources.FetchResult:
                calls.append(model_id)
                return gw_model_sources.FetchResult(
                    url=f"https://models.litellm.ai/models/{model_id}.md",
                    body=self.LITELLM_MARKDOWN,
                )

            with mock.patch.object(
                gw_pricing_sync.time, "time", return_value=1001.0
            ), mock.patch.object(
                gw_pricing_sync,
                "fetch_litellm_markdown_result",
                side_effect=fake_fetch,
            ):
                snapshot = syncer.refresh(
                    {
                        "deepseek": ["deepseek/deepseek-chat"],
                        "alias": ["alias/deepseek-chat"],
                    }
                )
            self.assertEqual(calls, ["deepseek-chat", "deepseek-chat"])
            self.assertIn(
                "deepseek:deepseek-chat", snapshot["model_fallbacks"]
            )
            self.assertIn(
                "alias:deepseek-chat", snapshot["model_fallbacks"]
            )
            entries = syncer.pricing_entries()
            self.assertEqual(
                entries["deepseek"]["deepseek-chat"]["input"], 0.28
            )
            self.assertEqual(
                entries["alias"]["deepseek-chat"]["source"]["provider"],
                "alias",
            )

    def test_catalog_sync_applies_remote_pricing_to_stats_and_admin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = self._config(
                root,
                [
                    {
                        "id": "deepseek",
                        "display_name": "DeepSeek",
                        "type": "http",
                        "prefix": "deepseek/",
                        "strip_prefix": True,
                        "base_url": "http://127.0.0.1:1",
                        "models": [
                            {
                                "id": "deepseek-flash",
                                "context_window": 128000,
                                "max_output_tokens": 8192,
                            }
                        ],
                    }
                ],
                pricing={
                    "models": {
                        "deepseek/deepseek-flash": {
                            "input": 100.0,
                            "output": 200.0,
                        }
                    }
                },
            )
            stats = gw_stats.StatsStore(
                db_path=root / "usage.db",
                pricing=config.pricing,
                enabled=False,
            )
            index_payload = self._index_payload(["deepseek"], "h1")
            with (
                mock.patch.object(
                    gw_pricing_sync,
                    "fetch_models_dev_index",
                    return_value=self._fetch_result(
                        index_payload, etag="idx-1"
                    ),
                ),
                mock.patch.object(
                    gw_pricing_sync,
                    "fetch_models_dev_provider_shard",
                    return_value=self._fetch_result(
                        self._deepseek_shard(0.15), etag="shard-1"
                    ),
                ),
                mock.patch.object(
                    gw_pricing_sync,
                    "fetch_litellm_markdown_result",
                    side_effect=AssertionError("unexpected fallback"),
                ),
                mock.patch.object(
                    gw_catalog.CatalogSyncer,
                    "_fetch_json",
                    return_value=(None, "", "", False),
                ),
            ):
                syncer = gw_catalog.CatalogSyncer(config, stats=stats)
                catalog = syncer.sync(force=True, manual=True)
            self.assertEqual(
                [item["slug"] for item in catalog["models"]],
                ["deepseek/deepseek-flash"],
            )
            self.assertIsNot(stats.pricing, config.pricing)
            resolved = stats.pricing.lookup(
                "deepseek",
                "deepseek/deepseek-flash",
                "deepseek-flash",
            )
            assert resolved is not None
            self.assertEqual(resolved.input_per_m, 0.15)
            self.assertEqual(resolved.currency, "USD")
            self.assertEqual(resolved.source["type"], "models_dev")

            off_peak_ts = datetime.datetime(
                2026, 12, 19, 5, 0, tzinfo=datetime.timezone.utc
            ).timestamp()
            event = stats.record(
                provider="deepseek",
                canonical_model="deepseek/deepseek-flash",
                upstream_model="deepseek-flash",
                route="/v1/responses",
                client="test",
                status=200,
                duration_ms=1,
                metrics=gw_stats.UsageMetrics(
                    input_tokens=1_000_000,
                    uncached_input_tokens=1_000_000,
                    total_tokens=1_000_000,
                ),
                ts=off_peak_ts,
            )
            self.assertAlmostEqual(event["cost"], 1.08, places=8)

            overview = gw_admin.build_admin_overview(
                config, syncer, stats
            )
            model = next(
                item
                for item in overview["models"]
                if item["slug"] == "deepseek/deepseek-flash"
            )
            pricing = model["pricing"]
            assert pricing is not None
            self.assertEqual(pricing["currency"], "USD")
            self.assertEqual(pricing["source_type"], "models_dev")
            self.assertEqual(pricing["source_label"], "models.dev")
            self.assertIn(
                "峰时 ×2",
                pricing["rule_summary_zh"],
            )
            self.assertIn(
                "Peak ×2",
                pricing["rule_summary_en"],
            )
            self.assertGreater(pricing["updated_at"], 0)
            self.assertEqual(
                overview["pricing"]["providers"]["deepseek"][
                    "model_count"
                ],
                1,
            )

    def test_config_remote_pricing_options(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "config.json"
            base = {
                "model_cache_path": str(root / "models-cache.json"),
                "providers": [self._provider("deepseek")],
                "stats": {"pricing": {}},
            }
            path.write_text(json.dumps(base), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                default = gw_config.Config(path)
            self.assertTrue(default.pricing_remote_enabled)
            self.assertTrue(default.pricing_litellm_fallback)
            self.assertEqual(default.pricing_litellm_max_models, 8)
            self.assertEqual(
                Path(default.pricing_cache_path),
                root / "pricing-cache.json",
            )

            configured = copy.deepcopy(base)
            configured["stats"]["pricing"]["remote"] = {
                "enabled": False,
                "litellm_fallback": False,
                "litellm_max_models": 3,
                "cache_path": str(root / "custom-pricing-cache.json"),
                "providers": {"Kimi": "moonshotai-cn"},
            }
            path.write_text(json.dumps(configured), encoding="utf-8")
            config = gw_config.Config(path)
            self.assertFalse(config.pricing_remote_enabled)
            self.assertFalse(config.pricing_litellm_fallback)
            self.assertEqual(config.pricing_litellm_max_models, 3)
            self.assertEqual(
                Path(config.pricing_cache_path),
                root / "custom-pricing-cache.json",
            )
            self.assertEqual(
                config.pricing_provider_map,
                {"kimi": "moonshotai-cn"},
            )

            env_only = copy.deepcopy(base)
            env_only["pricing_litellm_fallback"] = True
            path.write_text(json.dumps(env_only), encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_GATEWAY_PRICING_REMOTE": "0",
                    "LLM_GATEWAY_PRICING_LITELLM": "0",
                },
                clear=True,
            ):
                config = gw_config.Config(path)
            self.assertFalse(config.pricing_remote_enabled)
            self.assertTrue(config.pricing_litellm_fallback)


if __name__ == "__main__":
    unittest.main()
