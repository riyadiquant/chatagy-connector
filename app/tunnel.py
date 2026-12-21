"""Permanent HTTPS tunnel & Domain Lock manager for Windows.

Supports Tailscale Funnel (with custom subdomain lock), Cloudflare Named Tunnel,
and permanent custom HTTPS reverse proxy URLs. Ephemeral quick tunnels are excluded.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

from app import paths, settings, winproc
from app.settings import AppConfig

_TS_URL_RE = re.compile(r"https://login\.tailscale\.com/\S+", re.I)
CLOUDFLARED_DL_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
TAILSCALE_DL_URL = "https://tailscale.com/download/windows"


def check_health(url: str, timeout: float = 4.0) -> bool:
    try:
        req = urllib.request.Request(url.rstrip("/") + "/health", headers={"User-Agent": "agy-mcp-hub"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 400
    except Exception:
        return False


def download_cloudflared(on_log: Callable[[str, str], None] | None = None) -> Path:
    emit = on_log or (lambda lvl, msg: None)
    dest_dir = paths.data_dir() / "bin"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "cloudflared.exe"
    tmp = dest_dir / "cloudflared.exe.part"
    emit("info", "Mengunduh cloudflared.exe resmi dari GitHub Releases...")
    req = urllib.request.Request(CLOUDFLARED_DL_URL, headers={"User-Agent": "agy-mcp-hub"})
    with urllib.request.urlopen(req, timeout=180) as resp, open(tmp, "wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)
    os.replace(tmp, dest)
    emit("info", f"cloudflared.exe berhasil diunduh ({dest.stat().st_size / (1024 * 1024):.1f} MB).")
    return dest


def split_tailscale_dns(dns: str) -> tuple[str, str]:
    """Split 'agy.example.ts.net.' -> ('agy', 'example.ts.net')."""
    clean = (dns or "").strip().rstrip(".").lower()
    if "." not in clean:
        return clean, ""
    sub, tailnet = clean.split(".", 1)
    return sub, tailnet


def inspect_tailscale() -> dict:
    ts = paths.tailscale_path()
    if not ts:
        return {
            "installed": False, "logged_in": False, "dns": "",
            "subdomain": "", "tailnet": "", "backend_state": "NotInstalled", "url": "",
        }
    try:
        r = subprocess.run(
            [str(ts), "status", "--json"],
            capture_output=True, text=True, timeout=6,
            creationflags=winproc.CREATE_NO_WINDOW,
        )
        data = json.loads(r.stdout or "{}") if r.stdout else {}
        backend = str(data.get("BackendState") or "")
        dns = str(((data.get("Self") or {}).get("DNSName") or "")).rstrip(".").lower()
        sub, tailnet = split_tailscale_dns(dns)
        logged_in = backend == "Running" and bool(dns)
        return {
            "installed": True,
            "logged_in": logged_in,
            "dns": dns,
            "subdomain": sub,
            "tailnet": tailnet,
            "backend_state": backend or "Unknown",
            "url": f"https://{dns}" if dns else "",
        }
    except Exception:
        return {
            "installed": True, "logged_in": False, "dns": "",
            "subdomain": "", "tailnet": "", "backend_state": "Error", "url": "",
        }


def set_tailscale_subdomain(subdomain: str, on_log: Callable[[str, str], None] | None = None) -> dict:
    """Rename this device's Tailscale subdomain via `tailscale set --hostname=<name>`."""
    emit = on_log or (lambda lvl, msg: None)
    clean = settings.normalize_subdomain(subdomain)
    if not settings.valid_subdomain(clean):
        raise RuntimeError(
            "Subdomain tidak valid. Gunakan 3 sampai 40 karakter huruf kecil, angka, atau tanda '-' "
            "(tidak boleh diawali/diakhiri '-')."
        )
    ts = paths.tailscale_path()
    if not ts:
        raise RuntimeError("Tailscale belum terpasang di komputer ini.")
    before = inspect_tailscale()
    if not before["logged_in"]:
        raise RuntimeError("Tailscale belum aktif atau belum login.")
    emit("info", f"Mengubah subdomain Tailscale menjadi '{clean}'...")
    r = subprocess.run(
        [str(ts), "set", f"--hostname={clean}"],
        capture_output=True, text=True, timeout=20,
        creationflags=winproc.CREATE_NO_WINDOW,
    )
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "").strip()
        raise RuntimeError(f"Gagal mengubah subdomain Tailscale: {msg[:240]}")

    # Wait up to 8s for MagicDNS to reflect the new hostname.
    after = inspect_tailscale()
    deadline = time.time() + 8.0
    while time.time() < deadline and after.get("subdomain") != clean:
        time.sleep(0.5)
        after = inspect_tailscale()
    fallback_tailnet = before.get("tailnet") or "ts.net"
    active_url = after.get("url") or f"https://{clean}.{fallback_tailnet}"
    emit("info", f"Subdomain Tailscale aktif: {active_url}")
    return after


def install_tailscale_winget(on_log: Callable[[str, str], None] | None = None) -> tuple[bool, str]:
    emit = on_log or (lambda lvl, msg: None)
    wg = shutil.which("winget")
    if not wg:
        return False, "winget tidak ditemukan. Unduh Tailscale dari tailscale.com/download/windows."
    emit("info", "Memasang Tailscale melalui winget...")
    r = subprocess.run(
        [wg, "install", "--id", "Tailscale.Tailscale", "-e", "--accept-package-agreements", "--accept-source-agreements"],
        capture_output=True, text=True, timeout=300,
    )
    if r.returncode == 0:
        emit("info", "Tailscale berhasil dipasang. Buka aplikasi Tailscale di taskbar lalu login.")
        return True, "Tailscale berhasil dipasang."
    msg = (r.stderr or r.stdout or "").strip()[-240:]
    emit("warn", f"Instalasi Tailscale lewat winget gagal: {msg}")
    return False, msg or "Instalasi Tailscale gagal."


class DomainMismatchError(RuntimeError):
    """Raised when the live tunnel URL differs from the permanently locked domain."""

    def __init__(self, locked_url: str, live_url: str, locked_subdomain: str = ""):
        self.locked_url = locked_url
        self.live_url = live_url
        self.locked_subdomain = locked_subdomain
        super().__init__(
            f"Domain berubah! Terkunci: {locked_url}, saat ini: {live_url}. "
            "Server tidak dijalankan agar koneksi OAuth yang sudah terhubung tidak rusak. "
            "Klik 'Pulihkan Subdomain Terkunci' atau 'Buka Kunci Domain' jika memang sengaja pindah."
        )


class TunnelManager:
    def __init__(self, on_log: Callable[[str, str], None] | None = None):
        self._on_log = on_log or (lambda lvl, msg: None)
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self.public_url: str = ""
        self.approval_url: str = ""
        self.mode: str = ""
        self.status: str = "stopped"   # stopped | starting | running | error
        self.last_error: str = ""
        self.mismatch: dict | None = None
        self._lock = threading.Lock()
        self._tailscale_port_used: int | None = None

    def is_running(self) -> bool:
        with self._lock:
            if self.mode in ("custom", "tailscale"):
                return bool(self.public_url) and self.status == "running"
            return bool(self._proc and self._proc.poll() is None and self.status == "running")

    def snapshot(self) -> dict:
        cf = paths.cloudflared_path()
        ts_info = inspect_tailscale()
        lock_info = settings.load_domain_lock()
        return {
            "status": self.status,
            "mode": self.mode,
            "public_url": self.public_url,
            "approval_url": self.approval_url,
            "last_error": self.last_error,
            "mismatch": self.mismatch,
            "domain_lock": lock_info,
            "cloudflared_available": cf is not None,
            "cloudflared_path": str(cf) if cf else "",
            "tailscale_available": ts_info["installed"],
            "tailscale": ts_info,
        }

    def start(self, cfg: AppConfig, timeout: float = 35.0) -> str:
        self.stop()
        lock_info = settings.load_domain_lock()
        # Locked mode always wins over accidental config changes.
        effective_mode = lock_info["tunnel_mode"] if lock_info else cfg.tunnel_mode
        self.mode = effective_mode
        self.last_error = ""
        self.approval_url = ""
        self.public_url = ""
        self.mismatch = None
        self.status = "starting"

        try:
            if effective_mode == "tailscale":
                url, sub, tailnet = self._start_tailscale(cfg, lock_info)
                if lock_info and lock_info["locked_url"].rstrip("/").lower() != url.rstrip("/").lower():
                    self.stop()
                    self.mismatch = {
                        "locked_url": lock_info["locked_url"],
                        "live_url": url,
                        "locked_subdomain": lock_info.get("subdomain", ""),
                    }
                    raise DomainMismatchError(lock_info["locked_url"], url, lock_info.get("subdomain", ""))
                if not lock_info:
                    settings.save_domain_lock(locked_url=url, tunnel_mode="tailscale", subdomain=sub, tailnet=tailnet)
                    self._on_log("info", f"Domain permanen dikunci: {url}")
                return url

            if effective_mode == "cloudflare_token":
                cf = paths.cloudflared_path()
                if cf is None:
                    raise RuntimeError("cloudflared.exe tidak ditemukan. Klik 'Unduh cloudflared.exe'.")
                if not cfg.cloudflare_token:
                    raise RuntimeError("Token Cloudflare Named Tunnel wajib diisi.")
                url = (lock_info["locked_url"] if lock_info else cfg.custom_public_url).rstrip("/")
                if not url.startswith("https://") or "trycloudflare.com" in url.lower():
                    raise RuntimeError("Isi domain HTTPS permanen milikmu di Cloudflare (contoh: https://mcp.domainkamu.com).")
                res_url = self._start_cloudflare_named(
                    [str(cf), "tunnel", "--no-autoupdate", "run", "--token", cfg.cloudflare_token],
                    fixed_url=url,
                    timeout=timeout,
                )
                if not lock_info:
                    settings.save_domain_lock(locked_url=res_url, tunnel_mode="cloudflare_token")
                    self._on_log("info", f"Domain Cloudflare permanen dikunci: {res_url}")
                return res_url

            if effective_mode == "custom":
                url = (lock_info["locked_url"] if lock_info else cfg.custom_public_url).rstrip("/")
                if not url.startswith("https://") or "trycloudflare.com" in url.lower():
                    raise RuntimeError("Wajib menggunakan domain HTTPS permanen (bukan URL sementara trycloudflare.com).")
                if not lock_info:
                    settings.save_domain_lock(locked_url=url, tunnel_mode="custom")
                    self._on_log("info", f"Domain HTTPS kustom dikunci: {url}")
                self.public_url = url
                self.status = "running"
                self._on_log("info", f"Menggunakan domain HTTPS terkunci: {url}")
                return url

            raise RuntimeError("Mode tunnel tidak valid. Pilih Tailscale Funnel atau Cloudflare Named Tunnel.")
        except Exception as exc:
            self.status = "error"
            self.last_error = str(exc)
            self._on_log("error", f"Tunnel gagal: {exc}")
            raise

    def _start_cloudflare_named(self, argv: list[str], fixed_url: str, timeout: float) -> str:
        self._on_log("info", f"Menjalankan Cloudflare Named Tunnel untuk {fixed_url}...")
        proc = winproc.popen_hidden(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        found = threading.Event()
        self.public_url = fixed_url

        def pump():
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    if not line:
                        continue
                    if "Registered tunnel connection" in line or "INF Connection" in line:
                        self.status = "running"
                        found.set()
                        self._on_log("info", f"Cloudflare Named Tunnel aktif: {self.public_url}")
                    elif "ERR" in line or "error" in line.lower():
                        self._on_log("warn", f"cloudflared: {line[:220]}")
            except Exception:
                pass
            finally:
                if self.status == "running" and self._proc is proc:
                    self.status = "stopped"

        with self._lock:
            self._proc = proc
            self._reader = threading.Thread(target=pump, name="agy-tunnel-reader", daemon=True)
            self._reader.start()

        deadline = time.time() + timeout
        while time.time() < deadline:
            if found.is_set():
                return self.public_url
            if proc.poll() is not None:
                raise RuntimeError(f"cloudflared berhenti lebih awal (exit {proc.returncode}). Periksa token tunnel kamu.")
            time.sleep(0.25)

        if proc.poll() is None:
            self.status = "running"
            return self.public_url

        self.stop()
        raise RuntimeError("Timeout menunggu Cloudflare Named Tunnel tersambung.")

    def _start_tailscale(self, cfg: AppConfig, lock_info: dict | None) -> tuple[str, str, str]:
        ts = paths.tailscale_path()
        if not ts:
            raise RuntimeError("Tailscale belum terpasang. Klik 'Pasang Tailscale Gratis'.")
        st = inspect_tailscale()
        if not st["logged_in"]:
            raise RuntimeError("Tailscale belum aktif atau belum login. Buka Tailscale di taskbar Windows.")

        # Apply desired subdomain before locking on first setup.
        if not lock_info and cfg.desired_subdomain and st["subdomain"] != cfg.desired_subdomain:
            st = set_tailscale_subdomain(cfg.desired_subdomain, on_log=self._on_log)

        dns = st["dns"]
        sub = st["subdomain"]
        tailnet = st["tailnet"]

        # Check domain lock BEFORE enabling Funnel if hostname already drifted!
        live_url = f"https://{dns}"
        if lock_info and lock_info["locked_url"].rstrip("/").lower() != live_url.lower():
            return live_url, sub, tailnet

        proc = winproc.popen_hidden(
            [str(ts), "funnel", "--bg", str(cfg.port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        lines: list[str] = []
        found_url = threading.Event()
        done_ev = threading.Event()

        def reader():
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    ln = raw.rstrip("\r\n")
                    lines.append(ln)
                    m = _TS_URL_RE.search(ln)
                    if m and not self.approval_url:
                        self.approval_url = m.group(0).strip()
                        found_url.set()
            except Exception:
                pass
            finally:
                done_ev.set()

        threading.Thread(target=reader, name="agy-ts-funnel-reader", daemon=True).start()

        deadline = time.time() + 25.0
        while time.time() < deadline:
            if found_url.is_set():
                winproc.kill_process_tree(proc.pid)
                self._on_log("warn", f"Tailscale Funnel butuh persetujuan sekali: {self.approval_url}")
                raise RuntimeError(
                    "Tailscale Funnel belum diaktifkan pada akunmu. Klik 'Setujui Funnel di Browser', "
                    "aktifkan Funnel, lalu klik 'Nyalakan Server MCP' lagi."
                )
            if proc.poll() is not None and done_ev.is_set():
                break
            time.sleep(0.2)

        if proc.poll() is None:
            winproc.kill_process_tree(proc.pid)
            raise RuntimeError("Timeout menunggu Tailscale Funnel selesai.")

        out = "\n".join(lines).strip()
        m_url = _TS_URL_RE.search(out)
        if m_url:
            self.approval_url = m_url.group(0).strip()
            raise RuntimeError(
                "Tailscale Funnel belum diaktifkan pada akunmu. Klik 'Setujui Funnel di Browser', "
                "aktifkan Funnel, lalu klik 'Nyalakan Server MCP' lagi."
            )
        if proc.returncode != 0:
            raise RuntimeError(f"Tailscale Funnel gagal diaktifkan: {out[:240]}")

        self._tailscale_port_used = 443
        self.public_url = live_url
        self.status = "running"
        self._on_log("info", f"Tailscale Funnel aktif di {self.public_url}")
        return live_url, sub, tailnet

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            ts_port = self._tailscale_port_used
            self._tailscale_port_used = None
        if proc and proc.poll() is None:
            winproc.kill_process_tree(proc.pid)
        if ts_port is not None:
            ts = paths.tailscale_path()
            if ts:
                try:
                    subprocess.run(
                        [str(ts), "funnel", f"--https={ts_port}", "off"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=8, creationflags=winproc.CREATE_NO_WINDOW,
                    )
                except Exception:
                    pass
        self.status = "stopped"
        self.public_url = ""
