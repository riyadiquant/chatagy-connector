"""Lean desktop controller for AGY MCP Hub Portable.

Focuses purely on:
- Permanent HTTPS Domain Lock & custom Tailscale subdomain management
- Local MCP Server lifecycle (OAuth 2.1 + 9 workspace/shell tools)
- Persistent OAuth token inspection & revocation
- Live tool activity & HTTP diagnostic logs
"""

from __future__ import annotations

import json
import os
import threading
import time
import webbrowser
from collections import deque
from pathlib import Path
from typing import Any

from app import __version__, paths, settings, tunnel
from app.mcp_server import PortableMCPServer, ensure_passphrase, reset_passphrase
from app.swarm_dispatcher import SwarmDispatcher
from app.swarm_store import SwarmStore

MCP_TOOL_CATALOG = [
    {"name": "list_files", "kind": "read", "desc": "Lihat struktur folder dan file di workspace."},
    {"name": "read_file", "kind": "read", "desc": "Baca isi file teks beserta nomor baris."},
    {"name": "search", "kind": "read", "desc": "Cari teks atau regex di seluruh file workspace."},
    {"name": "write_file", "kind": "write", "desc": "Buat file baru atau timpa file yang sudah ada."},
    {"name": "edit_file", "kind": "write", "desc": "Ubah potongan teks spesifik dalam file."},
    {"name": "run_command", "kind": "exec", "desc": "Jalankan perintah PowerShell dengan batas timeout."},
    {"name": "start_background", "kind": "exec", "desc": "Mulai proses latar belakang (dev server / watcher)."},
    {"name": "stop_background", "kind": "write", "desc": "Hentikan proses latar belakang aktif."},
    {"name": "list_background", "kind": "read", "desc": "Tampilkan daftar proses latar belakang aktif."},
    {"name": "swarm_dispatch", "kind": "write", "desc": "Buat swarm run dan antrekan tugas berjeda satu per satu."},
    {"name": "swarm_claim", "kind": "write", "desc": "Ambil tugas bebas dengan penguncian target file."},
    {"name": "swarm_complete", "kind": "write", "desc": "Laporkan hasil tugas, lepas file lock, dan perbarui board."},
    {"name": "swarm_post", "kind": "write", "desc": "Kirim catatan koordinasi ke papan pesan swarm."},
    {"name": "swarm_status", "kind": "read", "desc": "Baca status tugas, hitungan jeda dispatcher, dan ringkasan hasil."},
]


class AppController:
    def __init__(self) -> None:
        self._window = None
        self._lock = threading.Lock()
        self.cfg = settings.load_config()
        self.logs: deque[dict[str, Any]] = deque(maxlen=500)
        self._log_seq = 0
        self.activities: deque[dict[str, Any]] = deque(maxlen=200)
        self._activity_seq = 0

        self.server: PortableMCPServer | None = None
        self.tunnel = tunnel.TunnelManager(on_log=self.add_log)
        self.swarm_store = SwarmStore()
        self.swarm_dispatcher = SwarmDispatcher(self.swarm_store, on_log=self.add_log)
        self._busy_stack = False
        self._downloading_cf = False
        self._installing_ts = False
        self._renaming_ts = False

        self.add_log("info", f"ChatAGY Connector v{__version__} siap digunakan.")

    def set_window(self, window) -> None:
        self._window = window

    def add_log(self, level: str, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self._log_seq += 1
            self.logs.append({"seq": self._log_seq, "ts": ts, "level": level, "message": message})
        try:
            with open(paths.logs_dir() / "app.log", "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level.upper()}] {message}\n")
        except Exception:
            pass

    def _on_activity(self, rec: dict[str, Any]) -> None:
        with self._lock:
            self._activity_seq += 1
            item = dict(rec)
            item["seq"] = self._activity_seq
            self.activities.append(item)

    def _saved_oauth_summary(self) -> dict[str, int]:
        if self.server:
            return {
                "clients": len(self.server.provider.clients),
                "access": len(self.server.provider.access),
                "refresh": len(self.server.provider.refresh),
            }
        oauth_file = paths.server_state_dir() / "oauth.json"
        if not oauth_file.is_file():
            return {"clients": 0, "access": 0, "refresh": 0}
        try:
            d = json.loads(oauth_file.read_text(encoding="utf-8"))
            return {
                "clients": len(d.get("clients", {})),
                "access": len(d.get("access", {})),
                "refresh": len(d.get("refresh", {})),
            }
        except Exception:
            return {"clients": 0, "access": 0, "refresh": 0}

    def get_state(self) -> dict[str, Any]:
        cfg = settings.load_config()
        self.cfg = cfg
        srv_running = bool(self.server and self.server.is_running())
        tun_snap = self.tunnel.snapshot()
        lock_info = tun_snap.get("domain_lock")
        effective_url = tun_snap["public_url"] or (lock_info["locked_url"] if lock_info else "")
        mcp_url = f"{effective_url}/mcp" if effective_url else ""

        return {
            "version": __version__,
            "data_dir": str(paths.data_dir()),
            "config": {
                "theme": cfg.theme,
                "access_mode": cfg.access_mode,
                "workspace": cfg.workspace,
                "allow_network": cfg.allow_network,
                "port": cfg.port,
                "tunnel_mode": cfg.tunnel_mode,
                "desired_subdomain": cfg.desired_subdomain,
                "cloudflare_token": cfg.cloudflare_token,
                "custom_public_url": cfg.custom_public_url,
                "connector_name": cfg.connector_name,
                "auto_start_server": cfg.auto_start_server,
                "minimize_to_tray": cfg.minimize_to_tray,
                "swarm_enabled": cfg.swarm_enabled,
                "swarm_dispatch_mode": cfg.swarm_dispatch_mode,
                "swarm_delay_sec": cfg.swarm_delay_sec,
                "swarm_max_workers": cfg.swarm_max_workers,
                "swarm_cdp_port": cfg.swarm_cdp_port,
                "swarm_account_hint": cfg.swarm_account_hint,
                "swarm_auto_approve": cfg.swarm_auto_approve,
            },
            "server": {
                "running": srv_running,
                "port": cfg.port,
                "local_url": f"http://127.0.0.1:{cfg.port}",
                "started_at": self.server.started_at if self.server else None,
                "last_error": self.server.last_error if self.server else "",
            },
            "tunnel": tun_snap,
            "domain_lock": lock_info,
            "mcp_url": mcp_url,
            "passphrase": ensure_passphrase(),
            "oauth": self._saved_oauth_summary(),
            "mcp_tools": MCP_TOOL_CATALOG,
            "swarm": self.swarm_store.snapshot(),
            "swarm_dispatcher": self.swarm_dispatcher.snapshot(),
            "busy": self._busy_stack,
            "downloading_cf": self._downloading_cf,
            "installing_ts": self._installing_ts,
            "renaming_ts": self._renaming_ts,
            "logs": list(self.logs)[-250:],
            "activities": list(self.activities)[-80:],
        }

    # ------------------------------------------------------------------ domain lock & subdomain

    def apply_tailscale_subdomain(self, subdomain: str, lock_now: bool = True) -> dict[str, Any]:
        if self._renaming_ts:
            return {"ok": False, "error": "Pengubahan subdomain sedang berlangsung."}
        lock_info = settings.load_domain_lock()
        if lock_info:
            return {
                "ok": False,
                "error": "Domain sedang terkunci. Klik 'Buka Kunci Domain' terlebih dahulu jika memang ingin mengganti subdomain.",
                "state": self.get_state(),
            }
        clean = settings.normalize_subdomain(subdomain)
        if not settings.valid_subdomain(clean):
            return {
                "ok": False,
                "error": "Subdomain tidak valid. Gunakan 3 sampai 40 karakter huruf kecil, angka, atau '-' (tidak diawali/diakhiri '-').",
                "state": self.get_state(),
            }
        self._renaming_ts = True
        try:
            after = tunnel.set_tailscale_subdomain(clean, on_log=self.add_log)
            settings.update_config({"desired_subdomain": clean, "tunnel_mode": "tailscale"})
            if lock_now and after.get("url"):
                settings.save_domain_lock(
                    locked_url=after["url"],
                    tunnel_mode="tailscale",
                    subdomain=after.get("subdomain") or clean,
                    tailnet=after.get("tailnet", ""),
                )
                self.add_log("info", f"Subdomain custom '{clean}' diterapkan dan dikunci permanen: {after['url']}")
            return {"ok": True, "url": after.get("url", ""), "state": self.get_state()}
        except Exception as exc:
            self.add_log("error", f"Gagal menerapkan subdomain: {exc}")
            return {"ok": False, "error": str(exc), "state": self.get_state()}
        finally:
            self._renaming_ts = False

    def restore_locked_subdomain(self) -> dict[str, Any]:
        lock_info = settings.load_domain_lock()
        if not lock_info or lock_info.get("tunnel_mode") != "tailscale" or not lock_info.get("subdomain"):
            return {"ok": False, "error": "Tidak ada subdomain Tailscale terkunci yang bisa dipulihkan."}
        self._renaming_ts = True
        try:
            sub = lock_info["subdomain"]
            after = tunnel.set_tailscale_subdomain(sub, on_log=self.add_log)
            self.tunnel.mismatch = None
            self.tunnel.last_error = ""
            self.add_log("info", f"Subdomain terkunci dipulihkan ke {after.get('url')}.")
            return {"ok": True, "url": after.get("url", ""), "state": self.get_state()}
        except Exception as exc:
            self.add_log("error", f"Gagal memulihkan subdomain: {exc}")
            return {"ok": False, "error": str(exc), "state": self.get_state()}
        finally:
            self._renaming_ts = False

    def lock_current_domain(self) -> dict[str, Any]:
        cfg = settings.load_config()
        try:
            if cfg.tunnel_mode == "tailscale":
                ts = tunnel.inspect_tailscale()
                if not ts["logged_in"]:
                    return {"ok": False, "error": "Tailscale belum aktif atau belum login.", "state": self.get_state()}
                rec = settings.save_domain_lock(
                    locked_url=ts["url"],
                    tunnel_mode="tailscale",
                    subdomain=ts["subdomain"],
                    tailnet=ts["tailnet"],
                )
            else:
                url = cfg.custom_public_url.rstrip("/")
                if not url.startswith("https://") or "trycloudflare.com" in url.lower():
                    return {"ok": False, "error": "Masukkan domain HTTPS permanen terlebih dahulu.", "state": self.get_state()}
                rec = settings.save_domain_lock(locked_url=url, tunnel_mode=cfg.tunnel_mode)
            self.add_log("info", f"Domain permanen dikunci: {rec['locked_url']}")
            return {"ok": True, "lock": rec, "state": self.get_state()}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "state": self.get_state()}

    def unlock_domain(self) -> dict[str, Any]:
        if self.server or self.tunnel.is_running():
            self.stop_stack()
        settings.clear_domain_lock()
        self.tunnel.mismatch = None
        self.tunnel.last_error = ""
        self.add_log("warn", "Kunci domain dibuka. Pastikan perbarui URL konektor di Gemini jika domain berubah.")
        return {"ok": True, "state": self.get_state()}

    # ------------------------------------------------------------------ stack lifecycle

    def start_stack(self) -> dict[str, Any]:
        if self._busy_stack:
            return {"ok": False, "error": "Proses mulai/berhenti sedang berlangsung."}
        self._busy_stack = True
        try:
            cfg = settings.load_config()
            self.cfg = cfg
            if not settings.port_bindable(cfg.port) and not (self.server and self.server.is_running()):
                new_port = settings.pick_free_port(cfg.port)
                self.add_log("warn", f"Port {cfg.port} sedang dipakai; beralih otomatis ke {new_port}.")
                cfg = settings.update_config({"port": new_port})
                self.cfg = cfg

            pub_url = self.tunnel.start(cfg)
            self.server = PortableMCPServer(
                cfg,
                public_url=pub_url,
                on_log=self.add_log,
                on_activity=self._on_activity,
                swarm_store=self.swarm_store,
                swarm_dispatcher=self.swarm_dispatcher,
            )
            self.server.start()
            return {"ok": True, "mcp_url": f"{pub_url}/mcp", "state": self.get_state()}
        except Exception as exc:
            self.add_log("error", f"Gagal menyalakan server MCP: {exc}")
            try:
                if self.tunnel.status != "error":
                    self.tunnel.stop()
            except Exception:
                pass
            return {"ok": False, "error": str(exc), "state": self.get_state()}
        finally:
            self._busy_stack = False

    def stop_stack(self) -> dict[str, Any]:
        if self._busy_stack:
            return {"ok": False, "error": "Proses mulai/berhenti sedang berlangsung."}
        self._busy_stack = True
        try:
            if self.server:
                self.server.stop()
                self.server = None
            self.tunnel.stop()
            return {"ok": True, "state": self.get_state()}
        finally:
            self._busy_stack = False

    # ------------------------------------------------------------------ settings & utilities

    def save_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        try:
            lock_info = settings.load_domain_lock()
            if lock_info:
                # Prevent accidental mutation of locked domain/mode fields while lock is active.
                for protected in ("tunnel_mode", "desired_subdomain", "custom_public_url"):
                    patch.pop(protected, None)
            cfg = settings.update_config(patch)
            self.cfg = cfg
            self.add_log("info", "Pengaturan tersimpan.")
            return {"ok": True, "state": self.get_state()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pick_folder(self) -> dict[str, Any]:
        if not self._window:
            return {"ok": False, "error": "Jendela aplikasi belum siap."}
        try:
            import webview
            res = self._window.create_file_dialog(webview.FOLDER_DIALOG, directory=self.cfg.workspace or str(Path.home()))
            if res and len(res) > 0:
                chosen = str(res[0])
                settings.update_config({"workspace": chosen})
                self.cfg = settings.load_config()
                self.add_log("info", f"Workspace diubah ke: {chosen}")
                return {"ok": True, "path": chosen, "state": self.get_state()}
            return {"ok": False, "cancelled": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def regenerate_passphrase(self) -> dict[str, Any]:
        pw = reset_passphrase()
        if self.server:
            self.server.passphrase = pw
        self.add_log("info", "Passphrase baru dibuat.")
        return {"ok": True, "passphrase": pw, "state": self.get_state()}

    def revoke_all_tokens(self) -> dict[str, Any]:
        oauth_file = paths.server_state_dir() / "oauth.json"
        if oauth_file.is_file():
            try:
                oauth_file.unlink()
            except OSError:
                pass
        if self.server:
            self.server.provider.clients.clear()
            self.server.provider.access.clear()
            self.server.provider.refresh.clear()
            self.server.provider.authorized_count = 0
        self.add_log("warn", "Semua token OAuth dicabut. Klien harus otorisasi ulang saat berikutnya tersambung.")
        return {"ok": True, "state": self.get_state()}

    def download_cloudflared(self) -> dict[str, Any]:
        if self._downloading_cf:
            return {"ok": False, "error": "Pengunduhan sedang berlangsung."}
        self._downloading_cf = True
        try:
            p = tunnel.download_cloudflared(on_log=self.add_log)
            return {"ok": True, "path": str(p), "state": self.get_state()}
        except Exception as exc:
            self.add_log("error", f"Gagal mengunduh cloudflared: {exc}")
            return {"ok": False, "error": str(exc), "state": self.get_state()}
        finally:
            self._downloading_cf = False

    def install_tailscale(self) -> dict[str, Any]:
        if self._installing_ts:
            return {"ok": False, "error": "Instalasi Tailscale sedang berlangsung."}
        self._installing_ts = True
        try:
            ok, msg = tunnel.install_tailscale_winget(on_log=self.add_log)
            if not ok:
                webbrowser.open(tunnel.TAILSCALE_DL_URL)
            return {"ok": ok, "message": msg, "error": "" if ok else msg, "state": self.get_state()}
        except Exception as exc:
            self.add_log("error", f"Gagal memasang Tailscale: {exc}")
            return {"ok": False, "error": str(exc), "state": self.get_state()}
        finally:
            self._installing_ts = False

    def clear_logs(self) -> dict[str, Any]:
        with self._lock:
            self.logs.clear()
            self.activities.clear()
        return {"ok": True, "state": self.get_state()}

    def open_data_folder(self) -> dict[str, Any]:
        try:
            os.startfile(str(paths.data_dir()))
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_external(self, url: str) -> dict[str, Any]:
        if url.startswith(("https://", "http://")):
            webbrowser.open(url)
            return {"ok": True}
        return {"ok": False, "error": "URL tidak valid."}

    # ------------------------------------------------------------------ swarm controls

    def swarm_open_browser(self, prefer_cdp: bool = False) -> dict[str, Any]:
        res = self.swarm_dispatcher.open_worker_browser(prefer_cdp=bool(prefer_cdp))
        res["state"] = self.get_state()
        return res

    def swarm_pause(self) -> dict[str, Any]:
        self.swarm_dispatcher.pause()
        return {"ok": True, "state": self.get_state()}

    def swarm_resume(self) -> dict[str, Any]:
        self.swarm_dispatcher.resume()
        return {"ok": True, "state": self.get_state()}

    def swarm_skip_wait(self) -> dict[str, Any]:
        self.swarm_dispatcher.skip_wait()
        return {"ok": True, "state": self.get_state()}

    def swarm_create_run(self, goal: str, task_lines: str) -> dict[str, Any]:
        try:
            cfg = settings.load_config()
            raw_items = [ln.strip() for ln in (task_lines or "").splitlines() if ln.strip()]
            if not raw_items:
                return {"ok": False, "error": "Isi minimal satu baris tugas.", "state": self.get_state()}
            tasks = []
            for idx, ln in enumerate(raw_items, 1):
                if "|" in ln:
                    parts = [p.strip() for p in ln.split("|", 2)]
                    title = parts[0] or f"Tugas {idx}"
                    prompt = parts[1] if len(parts) > 1 and parts[1] else title
                    files = [f.strip() for f in parts[2].split(",") if f.strip()] if len(parts) > 2 else []
                else:
                    title = ln[:90]
                    prompt = ln
                    files = []
                tasks.append({"title": title, "prompt": prompt, "files": files, "role": "worker"})
            res = self.swarm_store.create_run(
                goal=goal,
                tasks=tasks,
                delay_sec=cfg.swarm_delay_sec,
                dispatch_mode=cfg.swarm_dispatch_mode,
                connector_name=cfg.connector_name,
            )
            self.swarm_dispatcher.notify()
            self.add_log("info", f"Swarm {res['run']['id']} dibuat dari GUI ({len(tasks)} tugas, jeda {cfg.swarm_delay_sec}s).")
            return {"ok": True, "run": res["run"], "state": self.get_state()}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "state": self.get_state()}

    def swarm_cancel_run(self, run_id: str = "") -> dict[str, Any]:
        res = self.swarm_store.cancel_run(run_id)
        self.swarm_dispatcher.notify()
        res["state"] = self.get_state()
        return res

    def swarm_clear_finished(self) -> dict[str, Any]:
        res = self.swarm_store.clear_finished()
        res["state"] = self.get_state()
        return res

    def shutdown(self) -> None:
        try:
            self.swarm_dispatcher.shutdown()
        except Exception:
            pass
        if self.server:
            try:
                self.server.stop()
            except Exception:
                pass
            self.server = None
        try:
            self.tunnel.stop()
        except Exception:
            pass
