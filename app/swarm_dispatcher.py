"""Sequential staggered Gemini Web worker dispatcher via loopback Chrome/Edge CDP.

Design goals:
- Strictly one task dispatched at a time with configurable delay between sends.
- Zero extra pip dependencies (minimal RFC 6455 loopback WebSocket client).
- Dedicated browser profile in data/browser-profile/ (isolated & MCP-blocked).
- Immediately pauses on login screens or anti-bot/CAPTCHA checks without bypassing.
- Graceful fallback to manual copy-paste prompt if Gemini Web DOM selectors change.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Callable

from app import paths, settings
from app.swarm_store import SwarmStore

GEMINI_URL = "https://gemini.google.com/app"
COMMON_CDP_PORTS = (9222, 9223, 9224, 9225, 9333)


def copy_to_clipboard(text: str) -> bool:
    """Copy Unicode text to the Windows clipboard via Win32 ctypes (no console flash)."""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        data = (text + "\0").encode("utf-16-le")
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p

        if not user32.OpenClipboard(None):
            return False
        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                return False
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(hmem)
            user32.SetClipboardData(CF_UNICODETEXT, hmem)
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return False


def find_chromium_browser() -> Path | None:
    """Locate an installed Chrome or Edge executable on Windows."""
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    for c in candidates:
        if c and c.is_file():
            return c
    return None


class _LoopbackCDP:
    """Tiny RFC 6455 WebSocket client restricted to 127.0.0.1 CDP endpoints."""

    def __init__(self, ws_url: str, timeout: float = 12.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws" or parsed.hostname not in ("127.0.0.1", "localhost"):
            raise RuntimeError(f"Refusing non-loopback CDP URL: {ws_url}")
        host = parsed.hostname
        port = parsed.port or 80
        resource = parsed.path or "/"
        if parsed.query:
            resource += "?" + parsed.query

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._next_id = 0
        self._handshake(host, port, resource)

    def _handshake(self, host: str, port: int, resource: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {resource} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("Koneksi CDP terputus saat handshake.")
            self._buf.extend(chunk)
        head, _, rest = bytes(self._buf).partition(b"\r\n\r\n")
        self._buf = bytearray(rest)
        if b" 101 " not in head.splitlines()[0]:
            raise RuntimeError(f"Handshake CDP ditolak: {head.splitlines()[0].decode('latin1', 'replace')}")

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise RuntimeError("Koneksi CDP ditutup.")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_text(self) -> str:
        fragments = bytearray()
        while True:
            b0, b1 = self._recv_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length)
            if masked:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise RuntimeError("Browser menutup tab CDP.")
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            fragments.extend(data)
            if fin:
                return fragments.decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 12.0) -> dict[str, Any]:
        self._next_id += 1
        cid = self._next_id
        self._sock.settimeout(timeout)
        payload = json.dumps({"id": cid, "method": method, "params": params or {}}).encode("utf-8")
        self._send_frame(0x1, payload)
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(self._recv_text())
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"].get("message") or msg["error"]))
                return msg.get("result") or {}
        raise TimeoutError(f"CDP timeout pada metode {method}")

    def eval_js(self, expr: str, timeout: float = 10.0) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        exc = res.get("exceptionDetails")
        if exc:
            raise RuntimeError(str(exc.get("text") or "JS evaluation error"))
        return (res.get("result") or {}).get("value")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class SwarmDispatcher:
    """Single-worker background thread that dispatches queued swarm tasks one by one with delay."""

    def __init__(
        self,
        store: SwarmStore,
        on_log: Callable[[str, str], None] | None = None,
        sender_fn: Callable[[dict[str, Any], settings.AppConfig], tuple[str, str]] | None = None,
    ) -> None:
        self.store = store
        self._emit = on_log or (lambda lvl, msg: None)
        self._sender_fn = sender_fn
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop_evt = threading.Event()
        self._paused = False
        self._skip_wait = False
        self._state = "idle"  # idle | waiting_delay | waiting_slot | sending | paused | blocked | error
        self._message = ""
        self._current_task_id = ""
        self._next_dispatch_at = 0.0
        self._last_sent_at = 0.0
        self._worker_target_ids: set[str] = set()
        self._auto_approved_count = 0
        self._last_approve_at = 0.0
        self._approve_thread: threading.Thread | None = None
        self._browser_proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._start_loop()

    def _start_loop(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="chatagy-swarm-dispatcher", daemon=True)
        self._thread.start()
        self._approve_thread = threading.Thread(target=self._auto_approve_loop, name="chatagy-auto-approve", daemon=True)
        self._approve_thread.start()

    def notify(self) -> None:
        self._wake.set()

    def pause(self) -> None:
        with self._lock:
            self._paused = True
            self._state = "paused"
            self._message = "Pengiriman berjeda dijeda oleh pengguna."
            self._next_dispatch_at = 0.0
        self._emit("info", "Swarm dispatcher dijeda.")
        self._wake.set()

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            if self._state in ("paused", "blocked", "error"):
                self._state = "idle"
                self._message = ""
        self._emit("info", "Swarm dispatcher dilanjutkan.")
        self._wake.set()

    def skip_wait(self) -> None:
        with self._lock:
            self._skip_wait = True
            self._next_dispatch_at = 0.0
        self._wake.set()

    def shutdown(self) -> None:
        self._stop_evt.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        if self._approve_thread and self._approve_thread.is_alive():
            self._approve_thread.join(timeout=2.0)

    def _browser_cdp_alive(self, cdp_port: int) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/version", timeout=0.8) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _find_existing_gemini_cdp(
        self,
        preferred_port: int,
        exclude_ids: set[str] | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        """Scan local loopback CDP ports for the Coordinator Gemini tab (skipping worker tabs we opened)."""
        excluded = exclude_ids or set()
        seen: list[int] = []
        for p in (preferred_port, *COMMON_CDP_PORTS):
            if p and p not in seen:
                seen.append(p)
        fallback_port = 0
        fallback_tab: dict[str, Any] | None = None
        for port in seen:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=0.6) as resp:
                    if resp.status != 200:
                        continue
                    targets = json.loads(resp.read().decode("utf-8"))
                    if not isinstance(targets, list):
                        continue
                    for tgt in targets:
                        url = str(tgt.get("url") or "").lower()
                        if tgt.get("type") != "page" or "gemini.google.com" not in url:
                            continue
                        tid = str(tgt.get("id") or "")
                        if tid and tid in excluded:
                            if not fallback_tab:
                                fallback_port, fallback_tab = port, tgt
                            continue
                        return port, tgt
                    if not fallback_port:
                        fallback_port = port
            except Exception:
                continue
        return fallback_port, fallback_tab

    def _open_tab_in_existing_browser(self, url: str = GEMINI_URL) -> tuple[bool, str]:
        """Open a tab directly inside the user's already-logged-in browser window (no custom profile)."""
        exe = find_chromium_browser()
        if exe:
            try:
                subprocess.Popen([str(exe), url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True, exe.name
            except OSError:
                pass
        try:
            ok = webbrowser.open_new_tab(url)
            return bool(ok), "browser default"
        except Exception as exc:
            return False, str(exc)

    def _read_coordinator_account(self, coord_tab: dict[str, Any]) -> tuple[str, str, str]:
        """Extract (target_url, slot_label, account_email) from an active Gemini Coordinator tab via CDP."""
        tab_url = str(coord_tab.get("url") or "")
        target_url, label = settings.extract_gemini_account_url(tab_url)
        email = ""
        ws_url = coord_tab.get("webSocketDebuggerUrl")
        if ws_url:
            try:
                cdp = _LoopbackCDP(ws_url, timeout=4.0)
                try:
                    found = cdp.eval_js(
                        """(() => {
                            const els = Array.from(document.querySelectorAll('a[aria-label], button[aria-label]'));
                            for (const el of els) {
                                const al = el.getAttribute('aria-label') || '';
                                const m = al.match(/[\\w.+-]+@[\\w.-]+\\.[A-Za-z]{2,}/);
                                if (m && (al.toLowerCase().includes('google') || al.toLowerCase().includes('akun') || al.toLowerCase().includes('account'))) {
                                    return m[0];
                                }
                            }
                            return '';
                        })()""",
                        timeout=4.0,
                    )
                    if isinstance(found, str):
                        email = found.strip()
                finally:
                    cdp.close()
            except Exception:
                pass
        return target_url, label, email

    def _resolve_target_url(
        self,
        cfg: settings.AppConfig,
        *,
        run_account_hint: str = "",
        coord_tab: dict[str, Any] | None = None,
    ) -> tuple[str, str, str]:
        """Determine (worker_gemini_url, label, expected_email) so new tabs match the Coordinator's Google account."""
        hint = (run_account_hint or cfg.swarm_account_hint or "").strip()
        if hint:
            target_url, label = settings.extract_gemini_account_url(hint)
            expected_email = ""
            if "@" in hint and not hint.lower().startswith(("http://", "https://")):
                expected_email = hint
            elif "authuser=" in target_url and "@" in urllib.parse.unquote(target_url):
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(target_url).query)
                expected_email = (qs.get("authuser") or [""])[0]
            elif coord_tab:
                _, _, expected_email = self._read_coordinator_account(coord_tab)
            return target_url, label, expected_email

        if coord_tab:
            return self._read_coordinator_account(coord_tab)

        return GEMINI_URL, "default", ""

    def browser_info(self, cdp_port: int | None = None) -> dict[str, Any]:
        cfg = settings.load_config()
        port = cdp_port or cfg.swarm_cdp_port
        exe = find_chromium_browser()
        found_port, gem_tab = self._find_existing_gemini_cdp(port, exclude_ids=self._worker_target_ids)
        if cfg.swarm_account_hint:
            target_url, target_label = settings.extract_gemini_account_url(cfg.swarm_account_hint)
        elif gem_tab:
            target_url, target_label = settings.extract_gemini_account_url(str(gem_tab.get("url") or ""))
        else:
            target_url, target_label = GEMINI_URL, "default (/u/0)"
        return {
            "browser_found": bool(exe),
            "browser_name": exe.name if exe else "",
            "cdp_port": port,
            "cdp_alive": self._browser_cdp_alive(port),
            "attached_cdp_port": found_port,
            "attached_has_gemini": bool(gem_tab),
            "target_url": target_url,
            "target_label": target_label,
            "profile_dir": str(paths.browser_profile_dir()),
        }

    def open_worker_browser(self, open_url: str = "", prefer_cdp: bool = False) -> dict[str, Any]:
        cfg = settings.load_config()
        use_cdp = prefer_cdp or cfg.swarm_dispatch_mode == "auto_delay" or cfg.swarm_auto_approve
        if not use_cdp and cfg.swarm_dispatch_mode == "reuse_window":
            found_port, gem_tab = self._find_existing_gemini_cdp(cfg.swarm_cdp_port, exclude_ids=self._worker_target_ids)
            target_url, target_label, _ = self._resolve_target_url(cfg, coord_tab=gem_tab)
            url_to_open = open_url or target_url
            if found_port and gem_tab:
                self._emit("info", f"Terhubung ke jendela Gemini Koordinator aktif (CDP port {found_port}, akun {target_label}).")
                return {"ok": True, "already_running": True, "mode": "reuse_window", "cdp_port": found_port, "target_url": url_to_open, "target_label": target_label}
            ok, info = self._open_tab_in_existing_browser(url_to_open)
            if ok:
                self._emit("info", f"Tab Gemini dibuka di browser utama ({info}, {target_label}).")
                return {"ok": True, "already_running": True, "mode": "reuse_window", "browser": info, "target_url": url_to_open, "target_label": target_label}
            return {"ok": False, "error": f"Gagal membuka tab di browser utama: {info}"}

        target_url, _ = settings.extract_gemini_account_url(cfg.swarm_account_hint)
        url_to_open = open_url or target_url
        port = cfg.swarm_cdp_port
        if self._browser_cdp_alive(port):
            if prefer_cdp:
                try:
                    tab = self._open_new_tab(port, url_to_open)
                    ws_url = str(tab.get("webSocketDebuggerUrl") or "")
                    if ws_url:
                        cdp = _LoopbackCDP(ws_url, timeout=4.0)
                        try:
                            cdp.call("Page.bringToFront", timeout=4.0)
                        finally:
                            cdp.close()
                except Exception:
                    pass
                self._emit("info", f"Tab Gemini baru dibuka dan dibawa ke depan (CDP port {port}).")
                return {"ok": True, "already_running": True, "opened_tab": True, "cdp_port": port, "target_url": url_to_open}
            self._emit("info", f"Browser worker CDP sudah aktif di port {port}.")
            return {"ok": True, "already_running": True, "cdp_port": port, "target_url": url_to_open}
        exe = find_chromium_browser()
        if not exe:
            return {"ok": False, "error": "Chrome atau Microsoft Edge tidak ditemukan di komputer ini."}
        profile_dir = paths.browser_profile_dir()
        argv = [
            str(exe),
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            url_to_open,
        ]
        try:
            self._browser_proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            return {"ok": False, "error": f"Gagal membuka browser worker: {exc}"}

        deadline = time.time() + 12.0
        while time.time() < deadline:
            if self._browser_cdp_alive(port):
                self._emit("info", f"Browser worker ({exe.name}) aktif di port CDP {port}. Buka tab Koordinator & Worker di jendela ini agar cukup 1 login Google.")
                return {"ok": True, "browser": exe.name, "cdp_port": port}
            time.sleep(0.35)
        return {"ok": False, "error": "Browser terbuka tetapi port CDP belum merespons. Tutup browser worker lalu coba lagi."}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            cd = max(0, int(round(self._next_dispatch_at - now))) if self._next_dispatch_at > now else 0
            return {
                "state": self._state,
                "paused": self._paused,
                "message": self._message,
                "current_task_id": self._current_task_id,
                "next_dispatch_in": cd,
                "auto_approved_count": self._auto_approved_count,
                "browser": self.browser_info(),
            }

    def _list_gemini_cdp_tabs(self, cdp_port: int) -> list[dict[str, Any]]:
        """List all open Gemini page targets across loopback CDP ports."""
        seen: list[int] = []
        for p in (cdp_port, *COMMON_CDP_PORTS):
            if p and p not in seen:
                seen.append(p)
        tabs: list[dict[str, Any]] = []
        for port in seen:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=0.6) as resp:
                    if resp.status != 200:
                        continue
                    targets = json.loads(resp.read().decode("utf-8"))
                    if not isinstance(targets, list):
                        continue
                    for tgt in targets:
                        url = str(tgt.get("url") or "").lower()
                        if tgt.get("type") == "page" and url.startswith("https://gemini.google.com/") and tgt.get("webSocketDebuggerUrl"):
                            tabs.append(tgt)
            except Exception:
                continue
        return tabs

    def _build_auto_approve_js(self, connector_name: str) -> str:
        cname = " ".join((connector_name or "chatagy").strip().lstrip("@").lower().split())
        tool_names = [
            "list_files", "read_file", "search", "write_file", "edit_file",
            "run_command", "start_background", "stop_background", "list_background",
            "swarm_dispatch", "swarm_claim", "swarm_complete", "swarm_post", "swarm_status",
        ]
        spaced_tools = [t.replace("_", " ") for t in tool_names if "_" in t]
        tokens = [
            cname,
            *tool_names,
            *spaced_tools,
            "mcp", "konektor", "connector", "ekstensi", "extension",
            "izinkan gemini menggunakan", "mengambil tindakan pada aplikasi ini",
            "allow gemini to use", "lm_task_permissions",
        ]
        tokens = [t for t in tokens if t]
        return f"""(() => {{
            const href = location.href || '';
            if (!href.startsWith('https://gemini.google.com/')) return '';
            const bodyTxt = (document.body ? document.body.innerText : '').toLowerCase();
            if (document.querySelector('iframe[src*="recaptcha"], iframe[src*="turnstile"], iframe[src*="hcaptcha"]')
                || bodyTxt.includes('verify you are human')
                || bodyTxt.includes('unusual traffic')
                || document.querySelector('a[href*="accounts.google.com/ServiceLogin"]')) {{
                return '';
            }}
            const ALWAYS_PREFIX = ['selalu izinkan', 'izinkan selalu', 'always allow', 'allow always'];
            const EXACT_FALLBACK = ['izinkan sekali', 'allow once', 'izinkan', 'allow'];
            const DENY_WORDS = ['jangan', 'tolak', 'tidak', 'batal', 'tinjau', 'deny', "don't", 'decline', 'cancel', 'review', 'block', 'blokir', 'hapus', 'delete'];
            const TOKENS = {json.dumps(tokens)};
            const collectButtons = (root, out = []) => {{
                if (!root || !root.querySelectorAll) return out;
                for (const el of root.querySelectorAll('button, [role="button"]')) out.push(el);
                for (const el of root.querySelectorAll('*')) {{
                    if (el.shadowRoot) collectButtons(el.shadowRoot, out);
                }}
                return out;
            }};
            const isVisible = (el) => {{
                if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                if (el.dataset && el.dataset.chatagyClicked === '1') return false;
                const r = el.getBoundingClientRect();
                return r.width > 12 && r.height > 12;
            }};
            const normText = (el) => ((el.innerText || el.textContent || el.getAttribute('aria-label') || '')
                .replace(/\\s+/g, ' ').trim().toLowerCase());
            const isDenied = (txt) => DENY_WORDS.some(w => txt.includes(w));
            const hasContext = (btn) => {{
                let node = btn.closest('mat-dialog-container, [role="dialog"], [role="alertdialog"], .cdk-overlay-pane, mat-card, section');
                if (!node) {{
                    node = btn;
                    for (let i = 0; i < 6 && node.parentElement; i++) {{
                        node = node.parentElement;
                        if ((node.innerText || '').length > 40) break;
                    }}
                }}
                const txt = (node ? (node.innerText || '') : '').toLowerCase();
                if (!txt || txt.length > 4500) return false;
                return TOKENS.some(t => txt.includes(t));
            }};
            const btns = collectButtons(document).filter(isVisible);
            for (const b of btns) {{
                const t = normText(b);
                if (!t || t.length > 44 || isDenied(t)) continue;
                if (ALWAYS_PREFIX.some(p => t === p || t.startsWith(p + ' ')) && hasContext(b)) {{
                    b.dataset.chatagyClicked = '1';
                    b.click();
                    return t;
                }}
            }}
            for (const b of btns) {{
                const t = normText(b);
                if (!t || t.length > 24 || isDenied(t)) continue;
                if (EXACT_FALLBACK.includes(t) && hasContext(b)) {{
                    b.dataset.chatagyClicked = '1';
                    b.click();
                    return t;
                }}
            }}
            return '';
        }})()"""

    def _auto_approve_loop(self) -> None:
        """Opt-in watcher that clicks Gemini tool permission buttons inside ChatAGY CDP tabs only."""
        while not self._stop_evt.is_set():
            cfg = settings.load_config()
            if not cfg.swarm_auto_approve:
                self._stop_evt.wait(timeout=1.5)
                continue
            tabs = self._list_gemini_cdp_tabs(cfg.swarm_cdp_port)
            if not tabs:
                self._stop_evt.wait(timeout=1.5)
                continue
            js = self._build_auto_approve_js(cfg.connector_name)
            for tab in tabs:
                if self._stop_evt.is_set():
                    break
                ws_url = str(tab.get("webSocketDebuggerUrl") or "")
                try:
                    cdp = _LoopbackCDP(ws_url, timeout=3.0)
                    try:
                        clicked = cdp.eval_js(js, timeout=3.0)
                    finally:
                        cdp.close()
                    if isinstance(clicked, str) and clicked:
                        with self._lock:
                            self._auto_approved_count += 1
                            self._last_approve_at = time.time()
                        self._emit("info", f"Auto-klik '{clicked}' pada tab Gemini ({cfg.connector_name}).")
                except Exception:
                    continue
            self._stop_evt.wait(timeout=1.2)

    def _active_worker_count(self) -> int:
        snap = self.store.snapshot()
        return sum(1 for t in snap.get("tasks", []) if t.get("status") in ("dispatched", "claimed"))

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            cfg = settings.load_config()
            with self._lock:
                paused = self._paused or self._state == "blocked"
            if paused or not cfg.swarm_enabled or cfg.swarm_dispatch_mode not in ("reuse_window", "auto_delay"):
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue

            task = self.store.next_waiting_dispatch()
            if not task:
                with self._lock:
                    if self._state not in ("paused", "blocked"):
                        self._state = "idle"
                        self._current_task_id = ""
                        self._next_dispatch_at = 0.0
                        if not self._message.startswith("Selesai"):
                            self._message = ""
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue

            # Respect active worker cap
            active_cnt = self._active_worker_count()
            if active_cnt >= cfg.swarm_max_workers:
                with self._lock:
                    self._state = "waiting_slot"
                    self._current_task_id = task["id"]
                    self._message = f"Menunggu slot worker kosong ({active_cnt}/{cfg.swarm_max_workers} aktif)..."
                    self._next_dispatch_at = 0.0
                self._wake.wait(timeout=1.5)
                self._wake.clear()
                continue

            # Enforce sequential delay between sends (never fire simultaneously!)
            run = (self.store.snapshot().get("active_run") or {})
            delay_sec = max(3, min(180, int(run.get("delay_sec") or cfg.swarm_delay_sec or 12)))
            elapsed = time.time() - self._last_sent_at if self._last_sent_at > 0 else float(delay_sec)
            wait_needed = delay_sec - elapsed
            if wait_needed > 0.15 and not self._skip_wait:
                target = time.time() + wait_needed
                with self._lock:
                    self._state = "waiting_delay"
                    self._current_task_id = task["id"]
                    self._next_dispatch_at = target
                while time.time() < target and not self._stop_evt.is_set():
                    with self._lock:
                        if self._paused or self._skip_wait or self._state == "blocked":
                            break
                        rem = max(1, int(round(target - time.time())))
                        self._message = f"Jeda {rem} detik sebelum mengirim {task['id']} ({task.get('title', '')})."
                    self._wake.wait(timeout=0.25)
                    self._wake.clear()
                if self._stop_evt.is_set():
                    break
                with self._lock:
                    if self._paused or self._state == "blocked":
                        continue

            with self._lock:
                self._skip_wait = False
                self._next_dispatch_at = 0.0
                self._state = "sending"
                self._current_task_id = task["id"]
                self._message = f"Membuka tab worker & mengirim {task['id']}..."

            # Re-verify task wasn't cancelled or claimed while waiting
            fresh = self.store.get_task(task["id"])
            if not fresh or fresh.get("status") != "queued" or fresh.get("dispatch_status") != "waiting":
                continue

            self.store.update_dispatch(task["id"], "sending", "Membuka tab worker Gemini Web...")
            try:
                if self._sender_fn:
                    status, note = self._sender_fn(fresh, cfg)
                elif cfg.swarm_dispatch_mode == "reuse_window":
                    status, note = self._send_via_existing_window(fresh, cfg)
                else:
                    status, note = self._send_via_gemini_cdp(fresh, cfg, port=cfg.swarm_cdp_port, allow_launch_profile=True)
            except Exception as exc:
                status, note = "manual", f"Gagal kirim otomatis ({exc}). Gunakan tombol Salin Prompt."

            self._last_sent_at = time.time()

            if status == "sent":
                self.store.update_dispatch(task["id"], "sent", note, mark_dispatched=True)
                self._emit("info", f"Swarm task {task['id']} dikirim ke tab worker Gemini Web.")
            elif status == "blocked":
                self.store.update_dispatch(task["id"], "blocked", note)
                with self._lock:
                    self._state = "blocked"
                    self._paused = True
                    self._message = note
                self._emit("warn", f"Swarm dispatcher berhenti otomatis: {note}")
            else:
                self.store.update_dispatch(task["id"], "manual", note)
                self._emit("warn", f"Swarm task {task['id']} perlu tindakan manual: {note}")

    def _open_new_tab(self, cdp_port: int, url: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(url, safe=":/?&=")
        req = urllib.request.Request(f"http://127.0.0.1:{cdp_port}/json/new?{encoded}", method="PUT")
        with urllib.request.urlopen(req, timeout=8) as resp:
            tab = json.loads(resp.read().decode("utf-8"))
        tid = str(tab.get("id") or "")
        if tid:
            if len(self._worker_target_ids) > 200:
                self._worker_target_ids.clear()
            self._worker_target_ids.add(tid)
        return tab

    def _send_via_existing_window(self, task: dict[str, Any], cfg: settings.AppConfig) -> tuple[str, str]:
        """Reuse the already-logged-in Coordinator browser window and match its Google account slot."""
        run = self.store.snapshot().get("active_run") or {}
        run_hint = str(run.get("account_hint") or "") if run.get("id") == task.get("run_id") else ""
        found_port, gem_tab = self._find_existing_gemini_cdp(cfg.swarm_cdp_port, exclude_ids=self._worker_target_ids)
        target_url, target_label, expected_email = self._resolve_target_url(
            cfg,
            run_account_hint=run_hint,
            coord_tab=gem_tab,
        )
        if found_port and gem_tab:
            # Attach directly into the exact browser window hosting the Gemini Coordinator tab
            return self._send_via_gemini_cdp(
                task,
                cfg,
                port=found_port,
                allow_launch_profile=False,
                target_url=target_url,
                target_label=target_label,
                expected_email=expected_email,
            )

        # Standard Chrome/Edge without CDP port: open a tab straight in the existing logged-in window
        # targeting the matching /u/N/ or ?authuser= Google account slot and copy the prompt to clipboard.
        prompt = task.get("full_prompt") or task.get("prompt") or ""
        copied = copy_to_clipboard(prompt)
        ok, info = self._open_tab_in_existing_browser(target_url)
        if not ok:
            return "manual", f"Gagal membuka tab di browser utama ({info}). Gunakan tombol Salin Prompt."
        acct_note = f", akun {target_label}" if target_label and target_label != "default" else ""
        if copied:
            return (
                "manual",
                f"Tab dibuka di jendela browser utama ({info}{acct_note}, tanpa login ulang). Prompt {task['id']} sudah disalin ke clipboard; tekan Ctrl+V lalu Enter.",
            )
        return (
            "manual",
            f"Tab dibuka di jendela browser utama ({info}{acct_note}, tanpa login ulang). Klik Salin Prompt lalu tempel di tab tersebut.",
        )

    def _send_via_gemini_cdp(
        self,
        task: dict[str, Any],
        cfg: settings.AppConfig,
        *,
        port: int | None = None,
        allow_launch_profile: bool = True,
        target_url: str = "",
        target_label: str = "",
        expected_email: str = "",
    ) -> tuple[str, str]:
        port = port or cfg.swarm_cdp_port
        if not target_url:
            run = self.store.snapshot().get("active_run") or {}
            run_hint = str(run.get("account_hint") or "") if run.get("id") == task.get("run_id") else ""
            _, coord_tab = self._find_existing_gemini_cdp(port, exclude_ids=self._worker_target_ids)
            target_url, target_label, expected_email = self._resolve_target_url(
                cfg,
                run_account_hint=run_hint,
                coord_tab=coord_tab,
            )
        if not self._browser_cdp_alive(port):
            if not allow_launch_profile:
                return "manual", f"Port CDP {port} tidak merespons. Gunakan tombol Salin Prompt."
            res = self.open_worker_browser(target_url)
            if not res.get("ok"):
                return "manual", res.get("error") or "Browser worker belum aktif."
            time.sleep(2.5)

        tab = self._open_new_tab(port, target_url)
        ws_url = tab.get("webSocketDebuggerUrl")
        if not ws_url:
            return "manual", "Tab terbuka tanpa webSocketDebuggerUrl."

        cdp = _LoopbackCDP(ws_url, timeout=15.0)
        try:
            # Wait for Gemini chat input or detect login / anti-bot gate
            input_found = False
            tried_authuser = False
            account_verified = False
            deadline = time.time() + 30.0
            while time.time() < deadline and not self._stop_evt.is_set():
                probe = cdp.eval_js(
                    """(() => {
                        const href = location.href || '';
                        const txt = (document.body ? document.body.innerText : '').toLowerCase();
                        const hasCaptcha = Boolean(
                            document.querySelector('iframe[src*="recaptcha"], iframe[src*="turnstile"], iframe[src*="hcaptcha"]')
                            || txt.includes('verify you are human')
                            || txt.includes('unusual traffic')
                        );
                        const needsLogin = href.includes('accounts.google.com')
                            || Boolean(document.querySelector('a[href*="accounts.google.com/ServiceLogin"]'));
                        const input = document.querySelector('rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"], textarea');
                        let acctEmail = '';
                        for (const el of document.querySelectorAll('a[aria-label], button[aria-label]')) {
                            const al = el.getAttribute('aria-label') || '';
                            const m = al.match(/[\\w.+-]+@[\\w.-]+\\.[A-Za-z]{2,}/);
                            if (m && (al.toLowerCase().includes('google') || al.toLowerCase().includes('akun') || al.toLowerCase().includes('account'))) {
                                acctEmail = m[0];
                                break;
                            }
                        }
                        return { href, hasCaptcha, needsLogin, hasInput: Boolean(input), acctEmail };
                    })()"""
                ) or {}
                if probe.get("hasCaptcha"):
                    return "blocked", "Verifikasi manusia/CAPTCHA terdeteksi di Gemini Web. Selesaikan sendiri di jendela browser lalu klik Lanjutkan."
                if probe.get("needsLogin"):
                    return "blocked", "Browser worker belum login ke akun Google/Gemini. Silakan login dulu di jendela browser lalu klik Lanjutkan."
                if probe.get("hasInput"):
                    actual_email = str(probe.get("acctEmail") or "").strip().lower()
                    if expected_email and actual_email and actual_email != expected_email.strip().lower():
                        if not tried_authuser:
                            tried_authuser = True
                            q_email = urllib.parse.quote(expected_email.strip(), safe="")
                            cdp.call("Page.navigate", {"url": f"https://gemini.google.com/app?authuser={q_email}"})
                            time.sleep(2.2)
                            continue
                        return (
                            "blocked",
                            "Akun Google di tab worker tidak cocok dengan akun Koordinator. Ganti ke akun yang sama di tab tersebut lalu klik Lanjutkan.",
                        )
                    account_verified = bool(expected_email and actual_email and actual_email == expected_email.strip().lower())
                    input_found = True
                    break
                time.sleep(0.8)

            if not input_found:
                return "manual", "Kolom input Gemini Web tidak ditemukan (halaman masih memuat atau UI berubah)."

            # Focus editor
            cdp.eval_js(
                """(() => {
                    const el = document.querySelector('rich-textarea div[contenteditable="true"], div[contenteditable="true"][role="textbox"], textarea');
                    if (el) { el.focus(); el.click(); return true; }
                    return false;
                })()"""
            )
            time.sleep(0.4)

            mention = task.get("mention") or f"@{cfg.connector_name}"
            full_prompt = task.get("full_prompt") or ""
            body = full_prompt[len(mention):].lstrip() if full_prompt.startswith(mention) else full_prompt

            # 1) Type @connector_name first so Gemini autocomplete menu opens
            cdp.call("Input.insertText", {"text": mention})
            time.sleep(1.3)

            # 2) Attempt to select matching connector option from autocomplete popup
            cname_clean = mention.lstrip("@").strip().lower()
            picked = cdp.eval_js(
                f"""(() => {{
                    const target = {json.dumps(cname_clean)};
                    const opts = Array.from(document.querySelectorAll('[role="option"], [role="menuitem"], .mention-item, mat-option'));
                    const match = opts.find(o => (o.innerText || '').toLowerCase().includes(target));
                    if (match) {{ match.click(); return true; }}
                    return false;
                }})()"""
            )
            time.sleep(0.4)

            # 3) Insert space + instruction body
            prefix = " " if picked else " "
            cdp.call("Input.insertText", {"text": prefix + body})
            time.sleep(0.6)

            # 4) Click Send button (or Enter fallback)
            sent = cdp.eval_js(
                """(() => {
                    const btns = Array.from(document.querySelectorAll('button'));
                    const sendBtn = btns.find(b => {
                        const al = (b.getAttribute('aria-label') || '').toLowerCase();
                        return !b.disabled && (al.includes('send message') || al.includes('kirim pesan') || al === 'send' || al === 'kirim');
                    });
                    if (sendBtn) { sendBtn.click(); return true; }
                    return false;
                })()"""
            )
            if not sent:
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})

            acct_tag = (
                "akun cocok dengan koordinator"
                if account_verified
                else (target_label if target_label and target_label != "default" else "")
            )
            acct_suffix = f" ({acct_tag})" if acct_tag else ""
            note = (
                f"Terkirim ke tab worker{acct_suffix}, chip {mention} terpilih."
                if picked
                else f"Terkirim ke tab worker{acct_suffix}, cek manual apakah chip {mention} aktif."
            )
            return "sent", note
        finally:
            cdp.close()
