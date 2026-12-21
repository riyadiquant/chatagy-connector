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
import json
import os
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from app import paths, settings
from app.swarm_store import SwarmStore

GEMINI_URL = "https://gemini.google.com/app"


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
        self._browser_proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._start_loop()

    def _start_loop(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="chatagy-swarm-dispatcher", daemon=True)
        self._thread.start()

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

    def _browser_cdp_alive(self, cdp_port: int) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/version", timeout=1.5) as resp:
                return resp.status == 200
        except Exception:
            return False

    def browser_info(self, cdp_port: int | None = None) -> dict[str, Any]:
        cfg = settings.load_config()
        port = cdp_port or cfg.swarm_cdp_port
        exe = find_chromium_browser()
        return {
            "browser_found": bool(exe),
            "browser_name": exe.name if exe else "",
            "cdp_port": port,
            "cdp_alive": self._browser_cdp_alive(port),
            "profile_dir": str(paths.browser_profile_dir()),
        }

    def open_worker_browser(self, open_url: str = GEMINI_URL) -> dict[str, Any]:
        cfg = settings.load_config()
        port = cfg.swarm_cdp_port
        if self._browser_cdp_alive(port):
            self._emit("info", f"Browser worker sudah aktif di port CDP {port}.")
            return {"ok": True, "already_running": True, "cdp_port": port}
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
            open_url,
        ]
        try:
            self._browser_proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            return {"ok": False, "error": f"Gagal membuka browser worker: {exc}"}

        deadline = time.time() + 12.0
        while time.time() < deadline:
            if self._browser_cdp_alive(port):
                self._emit("info", f"Browser worker ({exe.name}) aktif di port CDP {port}. Login Gemini sekali di jendela tersebut.")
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
                "browser": self.browser_info(),
            }

    def _active_worker_count(self) -> int:
        snap = self.store.snapshot()
        return sum(1 for t in snap.get("tasks", []) if t.get("status") in ("dispatched", "claimed"))

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            cfg = settings.load_config()
            with self._lock:
                paused = self._paused or self._state == "blocked"
            if paused or not cfg.swarm_enabled or cfg.swarm_dispatch_mode != "auto_delay":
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
                else:
                    status, note = self._send_via_gemini_cdp(fresh, cfg)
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
            return json.loads(resp.read().decode("utf-8"))

    def _send_via_gemini_cdp(self, task: dict[str, Any], cfg: settings.AppConfig) -> tuple[str, str]:
        port = cfg.swarm_cdp_port
        if not self._browser_cdp_alive(port):
            res = self.open_worker_browser(GEMINI_URL)
            if not res.get("ok"):
                return "manual", res.get("error") or "Browser worker belum aktif."
            time.sleep(2.5)

        tab = self._open_new_tab(port, GEMINI_URL)
        ws_url = tab.get("webSocketDebuggerUrl")
        if not ws_url:
            return "manual", "Tab terbuka tanpa webSocketDebuggerUrl."

        cdp = _LoopbackCDP(ws_url, timeout=15.0)
        try:
            # Wait for Gemini chat input or detect login / anti-bot gate
            input_found = False
            deadline = time.time() + 28.0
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
                        return { href, hasCaptcha, needsLogin, hasInput: Boolean(input) };
                    })()"""
                ) or {}
                if probe.get("hasCaptcha"):
                    return "blocked", "Verifikasi manusia/CAPTCHA terdeteksi di Gemini Web. Selesaikan sendiri di jendela browser lalu klik Lanjutkan."
                if probe.get("needsLogin"):
                    return "blocked", "Browser worker belum login ke akun Google/Gemini. Silakan login dulu di jendela browser lalu klik Lanjutkan."
                if probe.get("hasInput"):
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

            note = (
                f"Terkirim ke tab worker (chip {mention} terpilih)."
                if picked
                else f"Terkirim ke tab worker (cek manual apakah chip {mention} aktif)."
            )
            return "sent", note
        finally:
            cdp.close()
