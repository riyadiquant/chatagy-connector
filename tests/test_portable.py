"""Unit & integration tests for AGY MCP Hub Portable (Domain Lock & OAuth MCP Server)."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import unittest
import urllib.request
from pathlib import Path

os.environ["AGY_PORTABLE_DATA"] = tempfile.mkdtemp(prefix="agy-mcphub-test-")

from app import mcp_server, paths, settings, tunnel
from app.controller import AppController


class TestMCPHubPortable(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(os.environ["AGY_PORTABLE_DATA"], ignore_errors=True)

    def test_subdomain_validation_and_tailscale_split(self):
        self.assertTrue(settings.valid_subdomain("chatagy"))
        self.assertTrue(settings.valid_subdomain("kmj-dev-01"))
        self.assertFalse(settings.valid_subdomain("-bad"))
        self.assertFalse(settings.valid_subdomain("bad-"))
        self.assertFalse(settings.valid_subdomain("a"))
        self.assertEqual(settings.normalize_subdomain("  ChatAGY_Test! "), "chatagy-test")
        sub, tailnet = tunnel.split_tailscale_dns("chatagy.example.ts.net.")
        self.assertEqual(sub, "chatagy")
        self.assertEqual(tailnet, "example.ts.net")

    def test_domain_lock_persistence_and_guard(self):
        settings.clear_domain_lock()
        self.assertIsNone(settings.load_domain_lock())
        rec = settings.save_domain_lock(
            locked_url="https://chatagy.example.ts.net",
            tunnel_mode="tailscale",
            subdomain="chatagy",
            tailnet="example.ts.net",
        )
        self.assertEqual(rec["mcp_url"], "https://chatagy.example.ts.net/mcp")
        loaded = settings.load_domain_lock()
        self.assertEqual(loaded["subdomain"], "chatagy")

        # While locked, save_settings refuses to overwrite protected domain fields
        ctrl = AppController()
        ctrl.save_settings({"tunnel_mode": "custom", "custom_public_url": "https://other.example.com"})
        self.assertEqual(settings.load_config().tunnel_mode, "tailscale")
        # Unlock cleanly
        ctrl.unlock_domain()
        self.assertIsNone(settings.load_domain_lock())

    def test_reject_ephemeral_trycloudflare_urls(self):
        settings.clear_domain_lock()
        tm = tunnel.TunnelManager()
        with self.assertRaises(RuntimeError):
            tm.start(settings.AppConfig(tunnel_mode="custom", custom_public_url="https://foo.trycloudflare.com").sanitized())
        with self.assertRaises(RuntimeError):
            tm.start(settings.AppConfig(tunnel_mode="cloudflare_token", cloudflare_token="tok", custom_public_url="https://foo.trycloudflare.com").sanitized())

    def test_mcp_server_oauth_ttl_and_tools(self):
        self.assertGreaterEqual(mcp_server.ACCESS_TTL, 30 * 24 * 3600)
        self.assertGreaterEqual(mcp_server.REFRESH_TTL, 365 * 24 * 3600)

        ws = Path(os.environ["AGY_PORTABLE_DATA"]) / "ws"
        ws.mkdir(parents=True, exist_ok=True)
        port = settings.pick_free_port(18891)
        cfg = settings.AppConfig(access_mode="sandbox", workspace=str(ws), port=port).sanitized()
        srv = mcp_server.PortableMCPServer(cfg, public_url=f"http://127.0.0.1:{port}")
        with self.assertRaises(ValueError):
            srv._resolve("../escape.txt")
        srv.start()
        try:
            tools = set(srv.mcp._tool_manager._tools.keys())
            self.assertNotIn("submit_answer", tools)
            self.assertIn("read_file", tools)
            self.assertIn("run_command", tools)
            r = urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5)
            data = json.loads(r.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            r2 = urllib.request.urlopen(f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource", timeout=5)
            self.assertEqual(r2.status, 200)
        finally:
            srv.stop()

    def test_ui_ids_and_no_em_dash(self):
        ui = paths.ui_dir()
        html = (ui / "index.html").read_text(encoding="utf-8")
        css = (ui / "styles.css").read_text(encoding="utf-8")
        js = (ui / "app.js").read_text(encoding="utf-8")
        for text in (html, css, js):
            self.assertNotIn("—", text)
        html_ids = set(re.findall(r'id="([^"]+)"', html))
        js_ids = set(re.findall(r'\$\("([^"]+)"\)', js))
        self.assertEqual(js_ids - html_ids, set())


if __name__ == "__main__":
    unittest.main()
