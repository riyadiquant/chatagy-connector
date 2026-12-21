"""Unit & integration tests for AGY MCP Hub Portable (Domain Lock & OAuth MCP Server)."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

os.environ["AGY_PORTABLE_DATA"] = tempfile.mkdtemp(prefix="agy-mcphub-test-")

from app import mcp_server, paths, settings, tunnel
from app.controller import AppController
from app.swarm_dispatcher import SwarmDispatcher
from app.swarm_store import SwarmStore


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
            for sw_tool in ("swarm_dispatch", "swarm_claim", "swarm_complete", "swarm_post", "swarm_status"):
                self.assertIn(sw_tool, tools)
            self.assertEqual(len(tools), 14)
            r = urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5)
            data = json.loads(r.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            r2 = urllib.request.urlopen(f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource", timeout=5)
            self.assertEqual(r2.status, 200)
        finally:
            srv.stop()

    def test_swarm_store_file_locks_and_lifecycle(self):
        store = SwarmStore()
        res = store.create_run(
            goal="Refactor auth dan docs",
            tasks=[
                {"title": "Edit auth", "prompt": "Perbaiki auth", "files": ["app/auth.py"]},
                {"title": "Conflict auth", "prompt": "Ubah auth juga", "files": ["app/auth.py"]},
                {"title": "Edit docs", "prompt": "Update README", "files": ["README.md"]},
            ],
            delay_sec=3,
            dispatch_mode="manual",
            connector_name="chatagy",
        )
        t1, t2, t3 = res["tasks"]
        self.assertTrue(t1["full_prompt"].startswith("@chatagy "))

        c1 = store.claim_task(task_id=t1["id"], worker_id="w1")
        self.assertTrue(c1["ok"])
        # t2 overlaps app/auth.py so must fail while t1 holds lock
        with self.assertRaises(ValueError):
            store.claim_task(task_id=t2["id"], worker_id="w2")
        # t3 has no overlap so auto-claim picks t3 safely
        c3 = store.claim_task(worker_id="w2", run_id=res["run"]["id"])
        self.assertTrue(c3["ok"])
        self.assertEqual(c3["task"]["id"], t3["id"])

        # Releasing t1 unlocks t2
        store.complete_task(t1["id"], "Auth selesai", worker_id="w1", ok=True)
        c2 = store.claim_task(task_id=t2["id"], worker_id="w2")
        self.assertTrue(c2["ok"])
        store.complete_task(t2["id"], "Conflict selesai", worker_id="w2", ok=True)
        done = store.complete_task(t3["id"], "Docs selesai", worker_id="w2", ok=True)
        self.assertEqual(done["run"]["status"], "completed")
        self.assertEqual(store.snapshot()["file_locks"], {})

    def test_swarm_dispatcher_sequential_delay(self):
        settings.update_config({"swarm_enabled": True, "swarm_dispatch_mode": "auto_delay", "swarm_delay_sec": 3, "swarm_max_workers": 3})
        store = SwarmStore()
        events: list[tuple[str, float]] = []

        def fake_sender(task, cfg):
            events.append((task["id"], time.monotonic()))
            return "sent", "ok"

        disp = SwarmDispatcher(store, sender_fn=fake_sender)
        try:
            res = store.create_run(
                goal="Tes jeda berurutan",
                tasks=[
                    {"title": "T1", "prompt": "satu"},
                    {"title": "T2", "prompt": "dua"},
                ],
                delay_sec=3,
                dispatch_mode="auto_delay",
                connector_name="chatagy",
            )
            disp.notify()
            deadline = time.time() + 7.5
            while len(events) < 2 and time.time() < deadline:
                time.sleep(0.15)
            self.assertEqual(len(events), 2, f"Expected 2 sequential dispatches, got {events}")
            gap = events[1][1] - events[0][1]
            self.assertGreaterEqual(gap, 2.7, f"Dispatches fired too close together: {gap:.2f}s")
            self.assertEqual(events[0][0], res["tasks"][0]["id"])
            self.assertEqual(events[1][0], res["tasks"][1]["id"])
        finally:
            disp.shutdown()
            store.cancel_run()

    def test_ui_ids_and_no_em_dash(self):
        ui = paths.ui_dir()
        html = (ui / "index.html").read_text(encoding="utf-8")
        css = (ui / "styles.css").read_text(encoding="utf-8")
        js = (ui / "app.js").read_text(encoding="utf-8")
        for text in (html, css, js):
            self.assertNotIn("—", text)
        self.assertEqual(settings.AppConfig().desired_subdomain, "")
        self.assertEqual(settings.AppConfig().swarm_dispatch_mode, "reuse_window")
        self.assertEqual(settings.AppConfig().swarm_account_hint, "")
        self.assertFalse(settings.AppConfig().swarm_auto_approve)
        self.assertNotIn("atau kmj", html.lower())
        self.assertNotIn("|| ts.subdomain", js)
        html_ids = set(re.findall(r'id="([^"]+)"', html))
        js_ids = set(re.findall(r'\$\("([^"]+)"\)', js))
        self.assertEqual(js_ids - html_ids, set())

    def test_gemini_multi_account_url_resolution(self):
        self.assertEqual(
            settings.extract_gemini_account_url(""),
            ("https://gemini.google.com/app", "auto"),
        )
        self.assertEqual(
            settings.extract_gemini_account_url("1"),
            ("https://gemini.google.com/u/1/app", "/u/1"),
        )
        self.assertEqual(
            settings.extract_gemini_account_url("u/2"),
            ("https://gemini.google.com/u/2/app", "/u/2"),
        )
        self.assertEqual(
            settings.extract_gemini_account_url("https://gemini.google.com/u/3/app/abc123def"),
            ("https://gemini.google.com/u/3/app", "/u/3"),
        )
        self.assertEqual(
            settings.extract_gemini_account_url("https://gemini.google.com/app?authuser=2"),
            ("https://gemini.google.com/u/2/app", "/u/2"),
        )
        self.assertEqual(
            settings.extract_gemini_account_url("https://gemini.google.com/app/xyz"),
            ("https://gemini.google.com/u/0/app", "/u/0"),
        )
        self.assertEqual(
            settings.extract_gemini_account_url("worker@example.com"),
            ("https://gemini.google.com/app?authuser=worker%40example.com", "authuser=worker@example.com"),
        )
        self.assertEqual(
            settings.extract_gemini_account_url("https://gemini.google.com/app?authuser=worker%40example.com"),
            ("https://gemini.google.com/app?authuser=worker%40example.com", "authuser=worker@example.com"),
        )

    def test_auto_delay_follows_coordinator_tab_not_worker_tab(self):
        from unittest.mock import patch

        store = SwarmStore()
        disp = SwarmDispatcher(store)
        try:
            disp._worker_target_ids.add("worker-1")
            fake_targets = json.dumps([
                {"id": "worker-1", "type": "page", "url": "https://gemini.google.com/u/0/app/oldworker"},
                {"id": "coord-1", "type": "page", "url": "https://gemini.google.com/u/2/app/coordinator"},
            ]).encode("utf-8")

            class _FakeResp:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self): return fake_targets

            with patch("urllib.request.urlopen", return_value=_FakeResp()):
                port, tab = disp._find_existing_gemini_cdp(9225, exclude_ids=disp._worker_target_ids)
                self.assertEqual(port, 9225)
                self.assertEqual(tab["id"], "coord-1")

            cfg = settings.AppConfig(swarm_dispatch_mode="auto_delay", swarm_account_hint="").sanitized()
            target_url, label, _ = disp._resolve_target_url(cfg, coord_tab=tab)
            self.assertEqual(target_url, "https://gemini.google.com/u/2/app")
            self.assertEqual(label, "/u/2")
        finally:
            disp.shutdown()

    def test_auto_approve_js_safety_and_swarm_annotations(self):
        store = SwarmStore()
        disp = SwarmDispatcher(store)
        try:
            js = disp._build_auto_approve_js("ChatAGY")
            self.assertIn("https://gemini.google.com/", js)
            self.assertIn("selalu izinkan", js)
            self.assertIn("always allow", js)
            self.assertIn("recaptcha", js)
            self.assertIn("chatagy", js)
            self.assertIn("swarm_dispatch", js)
            self.assertIn("swarm complete", js)
            self.assertIn("izinkan gemini menggunakan", js)
            self.assertIn("shadowRoot", js)
        finally:
            disp.shutdown()

        ws = Path(os.environ["AGY_PORTABLE_DATA"]) / "ws2"
        ws.mkdir(parents=True, exist_ok=True)
        cfg = settings.AppConfig(access_mode="sandbox", workspace=str(ws), port=18892).sanitized()
        srv = mcp_server.PortableMCPServer(cfg, public_url="http://127.0.0.1:18892")
        tools = srv.mcp._tool_manager._tools
        for tname in ("swarm_dispatch", "swarm_claim", "swarm_complete", "swarm_post", "stop_background"):
            self.assertFalse(tools[tname].annotations.destructive_hint, f"{tname} should not be destructive")
        for tname in ("write_file", "edit_file", "run_command"):
            self.assertTrue(tools[tname].annotations.destructive_hint, f"{tname} must stay destructive")


if __name__ == "__main__":
    unittest.main()
