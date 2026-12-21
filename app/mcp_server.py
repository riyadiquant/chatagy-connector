"""Native Windows MCP server for AGY at Home Portable.

Replaces Linux bubblewrap/systemd/proc dependencies with:
- strict realpath & symlink/junction confinement in sandbox mode
- protected path blocking in full mode (data/, browser-profile/, SSH, credentials)
- PowerShell execution with Windows process-tree timeout cleanup
- in-process background job manager (start_background / stop_background / list_background)
- native submit_answer tool so Gemini delivers answers directly over MCP
- OAuth 2.1 Dynamic Client Registration protected by passphrase
"""

from __future__ import annotations

import asyncio
import functools
import html
import json
import os
import re
import secrets
import stat
import subprocess
import threading
import time
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any, Callable

import uvicorn
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mcp.types import ToolAnnotations

from app import paths, winproc
from app.settings import AppConfig
from app.swarm_store import SwarmStore

SCOPE = "workspace"
ACCESS_TTL = 30 * 24 * 3600    # 30 days so connected clients stay authorized
REFRESH_TTL = 365 * 24 * 3600  # 1 year refresh lifetime to avoid repeated logins
MAX_OUTPUT = 30_000
MAX_CLIENTS = 100
MAX_PENDING = 100
FAIL_WINDOW, FAIL_LIMIT = 900, 10
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".next", "dist", "build", "$RECYCLE.BIN"}

PAGE_HEADERS = {
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
}

LOGIN_PAGE = """<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Otorisasi ChatAGY Connector</title>
<style>
  body{{font:15px/1.5 "Segoe UI",system-ui,sans-serif;background:#F6F5F2;color:#1A1D1B;max-width:28rem;margin:4rem auto;padding:0 1.25rem}}
  .card{{background:#FFFFFF;border:1px solid #D4D7D3;border-radius:10px;padding:1.5rem}}
  h1{{font-size:1.25rem;margin:0 0 .75rem}}
  p{{margin:.5rem 0;color:#3A403C}}
  .err{{color:#A62626;background:#FDF0F0;border:1px solid #EBC6C6;border-radius:6px;padding:.5rem .75rem}}
  label{{display:block;font-weight:600;margin:1rem 0 .35rem}}
  input,button{{font:inherit;padding:.65rem .75rem;width:100%;box-sizing:border-box;border-radius:6px}}
  input{{border:1px solid #B7BCB7;background:#FFFFFF;color:#1A1D1B}}
  input:focus{{outline:2px solid #0F6B66;outline-offset:1px}}
  button{{margin-top:.75rem;border:0;background:#0F6B66;color:#FFFFFF;font-weight:600;cursor:pointer}}
  button:hover{{background:#0B5551}}
</style>
</head>
<body>
<div class="card">
  <h1>Otorisasi ChatAGY Connector</h1>
  <p>{scope}</p>
  <p>Klien <b>{client}</b> meminta akses dan hasilnya akan dikirim ke <b>{host}</b>. Lanjutkan hanya jika kamu sendiri baru menambahkan konektor ini.</p>
  {error}
  <form method="post">
    <input type="hidden" name="req" value="{req}">
    <label for="pw">Passphrase</label>
    <input id="pw" type="password" name="passphrase" placeholder="Tempel passphrase dari aplikasi" autofocus required>
    <button type="submit">Setujui Akses</button>
  </form>
</div>
</body>
</html>"""


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def _under(path: str, roots: list[str]) -> bool:
    np = _norm(path)
    for r in roots:
        if not r:
            continue
        nr = _norm(r).rstrip("\\/")
        if np == nr or np.startswith(nr + os.sep):
            return True
    return False


def ensure_passphrase(state_dir: Path | None = None) -> str:
    sd = state_dir or paths.server_state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    pw_file = sd / "passphrase"
    if not pw_file.is_file() or not pw_file.read_text(encoding="utf-8").strip():
        pw_file.write_text(secrets.token_urlsafe(18), encoding="utf-8")
    return pw_file.read_text(encoding="utf-8").strip()


def reset_passphrase(new_pw: str | None = None) -> str:
    sd = paths.server_state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    pw = (new_pw or secrets.token_urlsafe(18)).strip()
    pw_file = sd / "passphrase"
    pw_file.write_text(pw, encoding="utf-8")
    return pw


class OAuthProvider:
    """Minimal persistent OAuth 2.1 provider backed by oauth.json."""

    def __init__(self, path: Path, public_url_getter: Callable[[], str]):
        self.path = path
        self._public_url_getter = public_url_getter
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.access: dict[str, AccessToken] = {}
        self.refresh: dict[str, RefreshToken] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.pending: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self.failures: dict[str, int] = {}
        self.authorized_count = 0
        self._lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.clients = {k: OAuthClientInformationFull.model_validate(v) for k, v in data.get("clients", {}).items()}
            self.access = {k: AccessToken.model_validate(v) for k, v in data.get("access", {}).items()}
            self.refresh = {k: RefreshToken.model_validate(v) for k, v in data.get("refresh", {}).items()}
            self.authorized_count = len(self.access)
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        now = time.time()
        self.access = {k: v for k, v in self.access.items() if not v.expires_at or v.expires_at > now}
        self.refresh = {k: v for k, v in self.refresh.items() if not v.expires_at or v.expires_at > now}
        self.authorized_count = len(self.access)
        data = {
            "clients": {k: v.model_dump(mode="json") for k, v in self.clients.items()},
            "access": {k: v.model_dump(mode="json") for k, v in self.access.items()},
            "refresh": {k: v.model_dump(mode="json") for k, v in self.refresh.items()},
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self.path)

    async def get_client(self, client_id: str):
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with self._lock:
            if len(self.clients) >= MAX_CLIENTS:
                live = {t.client_id for t in (*self.access.values(), *self.refresh.values())}
                idle = sorted(
                    (c for c in self.clients if c not in live),
                    key=lambda c: self.clients[c].client_id_issued_at or 0,
                )
                for cid in idle[: len(self.clients) - MAX_CLIENTS + 1]:
                    del self.clients[cid]
            self.clients[client_info.client_id] = client_info
            self._save()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        with self._lock:
            for k in [k for k, v in self.pending.items() if v[2] < now]:
                self.pending.pop(k, None)
                self.failures.pop(k, None)
            while len(self.pending) >= MAX_PENDING:
                k = next(iter(self.pending))
                self.pending.pop(k, None)
                self.failures.pop(k, None)
            req = secrets.token_urlsafe(24)
            self.pending[req] = (client.client_id, params, now + 600)
        return f"{self._public_url_getter().rstrip('/')}/login?req={req}"

    async def load_authorization_code(self, client, authorization_code: str):
        code = self.codes.get(authorization_code)
        if code and code.client_id == client.client_id and code.expires_at > time.time():
            return code
        return None

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        at, rt = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self._lock:
            self.access[at] = AccessToken(
                token=at, client_id=client_id, scopes=scopes,
                expires_at=now + ACCESS_TTL, resource=resource, subject="owner",
            )
            self.refresh[rt] = RefreshToken(
                token=rt, client_id=client_id, scopes=scopes,
                expires_at=now + REFRESH_TTL, resource=resource, subject="owner",
            )
            self._save()
        return OAuthToken(access_token=at, expires_in=ACCESS_TTL, scope=" ".join(scopes), refresh_token=rt)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token: str):
        rt = self.refresh.get(refresh_token)
        if rt and rt.client_id == client.client_id and (not rt.expires_at or rt.expires_at > time.time()):
            return rt
        return None

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        self.refresh.pop(refresh_token.token, None)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str):
        at = self.access.get(token)
        if at and (not at.expires_at or at.expires_at > time.time()):
            return at
        return None

    async def revoke_token(self, token) -> None:
        with self._lock:
            self.access.pop(token.token, None)
            self.refresh.pop(token.token, None)
            self._save()


class _BackgroundJob:
    def __init__(self, name: str, proc: subprocess.Popen, cmd: str, cwd: str):
        self.name = name
        self.proc = proc
        self.cmd = cmd
        self.cwd = cwd
        self.started = time.time()
        self.lines: deque[str] = deque(maxlen=200)
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self) -> None:
        if self.proc.stdout is None:
            return
        try:
            for raw in self.proc.stdout:
                self.lines.append(raw.rstrip("\r\n"))
        except Exception:
            pass

    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    def output(self) -> str:
        return "\n".join(self.lines)[-MAX_OUTPUT:]


class PortableMCPServer:
    """Thread-managed MCP HTTP server with Windows-native tools."""

    def __init__(
        self,
        cfg: AppConfig,
        public_url: str,
        on_log: Callable[[str, str], None] | None = None,
        on_activity: Callable[[dict[str, Any]], None] | None = None,
        on_answer: Callable[[str, str], None] | None = None,
        on_oauth_authorized: Callable[[], None] | None = None,
        swarm_store: SwarmStore | None = None,
        swarm_dispatcher: Any = None,
    ):
        self.cfg = cfg
        self.public_url = public_url.rstrip("/") if public_url else f"http://127.0.0.1:{cfg.port}"
        self.full = cfg.access_mode == "full"
        self.root = os.path.realpath(cfg.workspace) if not self.full else ""
        if not self.full:
            os.makedirs(self.root, exist_ok=True)
        self.state_dir = paths.server_state_dir()
        self.passphrase = ensure_passphrase(self.state_dir)
        self.activity_log = self.state_dir / "activity.jsonl"
        self._on_log = on_log or (lambda level, msg: None)
        self._on_activity = on_activity or (lambda rec: None)
        self._on_answer = on_answer or (lambda qid, text: None)
        self._on_oauth = on_oauth_authorized or (lambda: None)
        self.swarm_store = swarm_store or SwarmStore()
        self.swarm_dispatcher = swarm_dispatcher
        self._activity_lock = threading.Lock()
        self._failed_at: list[float] = []
        self._jobs: dict[str, _BackgroundJob] = {}
        self._jobs_lock = threading.Lock()
        self._job_obj = winproc.ManagedJob()
        self._uvicorn: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.started_at: float | None = None
        self.last_error: str = ""

        # Protect portable data dir, app executable dir, and common credential stores in full mode.
        home = str(Path.home())
        self.hidden = [
            str(paths.data_dir()),
            str(paths.app_base_dir()),
            os.path.join(home, ".ssh"),
            os.path.join(home, ".cloudflared"),
            os.path.join(home, ".aws"),
            *cfg.extra_hidden,
        ]
        # Allow workspace inside data_dir/workspace when in sandbox mode, or exclude only non-workspace secrets.
        self.hidden = [os.path.realpath(p) for p in self.hidden if p]

        self.provider = OAuthProvider(self.state_dir / "oauth.json", lambda: self.public_url)
        self.mcp = self._build_mcp()

    def _emit_log(self, level: str, msg: str) -> None:
        self._on_log(level, msg)

    def _record_activity(self, **rec: Any) -> None:
        rec["ts"] = time.time()
        try:
            with self._activity_lock:
                if self.activity_log.exists() and self.activity_log.stat().st_size > 5 * 1024 * 1024:
                    self.activity_log.replace(self.activity_log.with_suffix(".jsonl.1"))
                with open(self.activity_log, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass
        try:
            self._on_activity(rec)
        except Exception:
            pass

    def _resolve(self, path: str, write: bool = False) -> str:
        raw = (path or ".").strip()
        if self.full:
            base = os.path.realpath(self.cfg.workspace) if self.cfg.workspace and os.path.isdir(self.cfg.workspace) else str(Path.home())
            cand = raw if os.path.isabs(raw) else os.path.join(base, os.path.expanduser(raw))
            full = os.path.realpath(cand)
            if _under(full, self.hidden):
                raise ValueError(f"Path '{raw}' dilindungi dan tidak dapat diakses.")
            return full

        # Sandbox mode: strictly confine to self.root
        if raw in ("/workspace", "workspace", "."):
            full = self.root
        elif raw.startswith("/workspace/") or raw.startswith("\\workspace\\"):
            rel = raw[len("/workspace/"):].lstrip("/\\")
            full = os.path.realpath(os.path.join(self.root, rel))
        elif os.path.isabs(raw):
            cand = os.path.realpath(raw)
            if _under(cand, [self.root]):
                full = cand
            else:
                raise ValueError(f"Akses ditolak: '{raw}' berada di luar folder workspace ({self.root}).")
        else:
            full = os.path.realpath(os.path.join(self.root, raw))

        if not _under(full, [self.root]):
            raise ValueError(f"Akses ditolak: '{raw}' keluar dari folder workspace.")
        return full

    def _shown(self, full: str) -> str:
        if self.full:
            return full
        try:
            rel = os.path.relpath(full, self.root)
        except ValueError:
            return full
        return "." if rel == "." else rel.replace("\\", "/")

    def _is_regular_non_link(self, full: str) -> bool:
        try:
            st = os.lstat(full)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return False
        return stat.S_ISREG(st.st_mode)

    def _build_mcp(self) -> MCPServer:
        mode_desc = (
            f"You have full access to this Windows PC. Relative paths resolve against {self.cfg.workspace or Path.home()}. "
            "run_command runs Windows PowerShell. Sensitive app folders are protected."
            if self.full
            else (
                f"You can read, create and edit files strictly inside the Windows workspace folder: {self.root}. "
                "Paths may be relative to it. run_command runs Windows PowerShell inside that workspace."
            )
        )
        mcp = MCPServer(
            name="chatagy-connector",
            instructions=(
                f"{mode_desc} Prefer edit_file for small changes and read a file before editing it. "
                "For multi-task delegation across Gemini Web workers, use swarm_dispatch (tasks are sent sequentially with a configured delay), "
                "swarm_claim, swarm_complete, swarm_post, and swarm_status."
            ),
            auth_server_provider=self.provider,
            auth=AuthSettings(
                issuer_url=self.public_url,
                resource_server_url=f"{self.public_url}/mcp",
                validate_token_resource=False,
                client_registration_options=ClientRegistrationOptions(
                    enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
                ),
                revocation_options=RevocationOptions(enabled=True),
            ),
        )

        scope_note = (
            "Ini memberi akses penuh ke komputer Windows ini (baca/tulis file dan jalankan PowerShell)."
            if self.full
            else f"Ini memberi akses file dan PowerShell khusus untuk folder workspace: {self.root}"
        )

        def login_html(req: str, error: str = "", status: int = 200) -> HTMLResponse:
            client_id, params, _ = self.provider.pending[req]
            client = self.provider.clients.get(client_id)
            name = (client.client_name if client else None) or client_id
            host = urllib.parse.urlsplit(str(params.redirect_uri)).hostname or str(params.redirect_uri)
            body = LOGIN_PAGE.format(
                req=html.escape(req),
                error=error,
                scope=html.escape(scope_note),
                client=html.escape(name[:100]),
                host=html.escape(host),
            )
            return HTMLResponse(body, status, headers=PAGE_HEADERS)

        @mcp.custom_route("/login", methods=["GET", "POST"])
        async def login(request: Request) -> Response:
            if request.method == "GET":
                req = request.query_params.get("req", "")
                if req not in self.provider.pending:
                    return HTMLResponse("Permintaan otorisasi kedaluwarsa. Ulangi dari Gemini.", 400)
                return login_html(req)

            form = await request.form()
            req = str(form.get("req", ""))
            entry = self.provider.pending.get(req)
            if not entry or entry[2] < time.time():
                self.provider.pending.pop(req, None)
                return HTMLResponse("Permintaan otorisasi kedaluwarsa. Ulangi dari Gemini.", 400)
            client_id, params, _ = entry
            now = time.time()
            self._failed_at[:] = [t for t in self._failed_at if t > now - FAIL_WINDOW]
            if len(self._failed_at) >= FAIL_LIMIT:
                wait = int((self._failed_at[0] + FAIL_WINDOW - now) / 60) + 1
                return HTMLResponse(f"Terlalu banyak percobaan gagal. Coba lagi dalam {wait} menit.", 429)
            if not secrets.compare_digest(str(form.get("passphrase", "")).strip(), self.passphrase):
                self._failed_at.append(now)
                self.provider.failures[req] = self.provider.failures.get(req, 0) + 1
                self._emit_log("warn", "OAuth login gagal: passphrase salah.")
                if self.provider.failures[req] >= 5:
                    self.provider.pending.pop(req, None)
                    return HTMLResponse("Terlalu banyak percobaan. Ulangi dari Gemini.", 403)
                await asyncio.sleep(1)
                if req not in self.provider.pending:
                    return HTMLResponse("Permintaan otorisasi kedaluwarsa. Ulangi dari Gemini.", 400)
                return login_html(req, '<p class="err">Passphrase tidak cocok.</p>', 401)

            self.provider.pending.pop(req, None)
            self.provider.failures.pop(req, None)
            self.provider.codes = {k: v for k, v in self.provider.codes.items() if v.expires_at > now}
            code = secrets.token_urlsafe(32)
            self.provider.codes[code] = AuthorizationCode(
                code=code,
                scopes=params.scopes or [SCOPE],
                expires_at=time.time() + 300,
                client_id=client_id,
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource,
                subject="owner",
            )
            self._emit_log("info", "Klien OAuth berhasil diotorisasi.")
            try:
                self._on_oauth()
            except Exception:
                pass
            return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)

        @mcp.custom_route("/health", methods=["GET"])
        async def health(_: Request) -> Response:
            return JSONResponse({
                "ok": True,
                "mode": "full" if self.full else "sandbox",
                "workspace": self.root if not self.full else "ALL",
                "authorized_tokens": self.provider.authorized_count,
                "platform": "windows",
            })

        @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
        async def protected_resource_root(_: Request) -> Response:
            return JSONResponse({
                "resource": f"{self.public_url}/mcp",
                "authorization_servers": [self.public_url],
                "bearer_methods_supported": ["header"],
            })

        def safe(fn):
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                call_id = secrets.token_hex(6)
                short_args = {k: (v[:400] if isinstance(v, str) else v) for k, v in kwargs.items()}
                self._emit_log("tool", f"{fn.__name__} {json.dumps(short_args, ensure_ascii=False)[:180]}")
                self._record_activity(id=call_id, tool=fn.__name__, phase="start", args=short_args)
                try:
                    result = fn(*args, **kwargs)
                except (ValueError, OSError, re.error) as exc:
                    msg = f"{type(exc).__name__}: {exc}"
                    self._record_activity(id=call_id, tool=fn.__name__, phase="end", ok=False, preview=msg[:1200])
                    raise ToolError(msg) from exc
                except Exception as exc:
                    self._record_activity(id=call_id, tool=fn.__name__, phase="end", ok=False, preview=repr(exc)[:1200])
                    raise
                self._record_activity(id=call_id, tool=fn.__name__, phase="end", ok=True, preview=str(result)[:1200])
                return result
            return wrapper

        READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
        SWARM_STATE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
        WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
        EXEC = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=self.cfg.allow_network)

        @mcp.tool(annotations=READ)
        @safe
        def list_files(path: str = ".", depth: int = 3) -> str:
            """List files and folders under a workspace path, up to `depth` levels."""
            base = self._resolve(path)
            if not os.path.isdir(base):
                raise ValueError(f"{self._shown(base)} bukan folder.")
            depth = max(1, min(int(depth), 8))
            out: list[str] = []
            base_depth = base.rstrip("\\/").count(os.sep)
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in SKIP_DIRS and (not self.full or not _under(os.path.join(dirpath, d), self.hidden))
                )
                level = dirpath.rstrip("\\/").count(os.sep) - base_depth
                if level >= depth:
                    dirnames[:] = []
                for d in dirnames:
                    out.append(self._shown(os.path.join(dirpath, d)) + "/")
                for f in sorted(filenames):
                    out.append(self._shown(os.path.join(dirpath, f)))
                if len(out) > 1000:
                    out.append("... (truncated)")
                    break
            return "\n".join(sorted(out)) or "(empty)"

        @mcp.tool(annotations=READ)
        @safe
        def read_file(path: str, offset: int = 1, limit: int = 2000) -> str:
            """Read a text file with 1-based line numbers."""
            full = self._resolve(path)
            if not os.path.isfile(full):
                raise ValueError(f"File tidak ditemukan: {self._shown(full)}")
            if os.path.islink(full):
                raise ValueError("Symlink tidak diizinkan.")
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            start = max(int(offset), 1) - 1
            limit = max(1, min(int(limit), 5000))
            chunk = lines[start:start + limit]
            body = "".join(f"{i:>6}\t{line}" for i, line in enumerate(chunk, start + 1))
            more = f"\n... {len(lines) - start - len(chunk)} more lines" if start + len(chunk) < len(lines) else ""
            return (body or "(empty file)") + more

        @mcp.tool(annotations=WRITE)
        @safe
        def write_file(path: str, content: str) -> str:
            """Create or overwrite a text file. Parent folders are created automatically."""
            full = self._resolve(path, write=True)
            if os.path.islink(full):
                raise ValueError("Symlink tidak diizinkan.")
            os.makedirs(os.path.dirname(full), exist_ok=True)
            existed = os.path.exists(full)
            tmp = full + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(tmp, full)
            return f"{'Overwrote' if existed else 'Created'} {self._shown(full)} ({len(content)} chars)"

        @mcp.tool(annotations=WRITE)
        @safe
        def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
            """Replace exact text in a file. old_string must match once unless replace_all is true."""
            full = self._resolve(path, write=True)
            if not os.path.isfile(full) or os.path.islink(full):
                raise ValueError(f"File tidak valid: {self._shown(full)}")
            with open(full, "r", encoding="utf-8") as f:
                text = f.read()
            count = text.count(old_string)
            if not old_string or count == 0:
                raise ValueError("old_string not found in file")
            if count > 1 and not replace_all:
                raise ValueError(f"old_string matches {count} times; add context or set replace_all=true")
            text = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
            tmp = full + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, full)
            return f"Edited {self._shown(full)} ({count if replace_all else 1} replacement{'s' if replace_all and count > 1 else ''})"

        @mcp.tool(annotations=READ)
        @safe
        def search(pattern: str, path: str = ".", file_glob: str = "*", max_results: int = 200) -> str:
            """Search file contents with a Python regular expression. Returns path:line: text."""
            base = self._resolve(path)
            rx = re.compile(pattern)
            max_results = max(1, min(int(max_results), 500))
            hits: list[str] = []
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [
                    d for d in dirnames
                    if d not in SKIP_DIRS and (not self.full or not _under(os.path.join(dirpath, d), self.hidden))
                ]
                for name in filenames:
                    if not Path(name).match(file_glob):
                        continue
                    fp = os.path.join(dirpath, name)
                    try:
                        if not self._is_regular_non_link(fp):
                            continue
                        if os.path.getsize(fp) > 2_000_000:
                            continue
                        with open(fp, "r", encoding="utf-8") as f:
                            for n, line in enumerate(f, 1):
                                if rx.search(line):
                                    hits.append(f"{self._shown(fp)}:{n}: {line.rstrip()[:300]}")
                                    if len(hits) >= max_results:
                                        return "\n".join(hits) + "\n... (max_results reached)"
                    except (UnicodeDecodeError, OSError):
                        continue
            return "\n".join(hits) or "No matches"

        @mcp.tool(annotations=EXEC)
        @safe
        def run_command(command: str, timeout_seconds: int = 120, cwd: str = ".") -> str:
            """Run a Windows PowerShell command. Returns exit code and combined stdout/stderr."""
            timeout_seconds = max(1, min(int(timeout_seconds), 600))
            workdir = self._resolve(cwd)
            if not os.path.isdir(workdir):
                raise ValueError(f"Working directory bukan folder: {self._shown(workdir)}")
            ps = winproc.find_powershell()
            argv = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]
            proc = winproc.popen_hidden(
                argv,
                cwd=workdir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
            self._job_obj.assign(proc.pid)
            try:
                out, _ = proc.communicate(timeout=timeout_seconds)
                status = f"exit code {proc.returncode}"
            except subprocess.TimeoutExpired:
                winproc.kill_process_tree(proc.pid)
                out, _ = proc.communicate()
                status = f"killed after {timeout_seconds}s timeout"
            text = out.decode("utf-8", errors="replace")
            if len(text) > MAX_OUTPUT:
                text = text[:MAX_OUTPUT // 2] + f"\n... ({len(text) - MAX_OUTPUT} chars cut) ...\n" + text[-MAX_OUTPUT // 2:]
            return f"[{status}]\n{text}"

        @mcp.tool(annotations=EXEC)
        @safe
        def start_background(name: str, command: str, cwd: str = ".") -> str:
            """Start a long-running PowerShell background process (dev server, watcher, etc.)."""
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", name):
                raise ValueError("name hanya boleh huruf, angka, '_', '.', '-'")
            workdir = self._resolve(cwd)
            with self._jobs_lock:
                old = self._jobs.pop(name, None)
            if old and old.running:
                winproc.kill_process_tree(old.proc.pid)
            ps = winproc.find_powershell()
            argv = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]
            proc = winproc.popen_hidden(
                argv,
                cwd=workdir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self._job_obj.assign(proc.pid)
            job = _BackgroundJob(name, proc, command, workdir)
            with self._jobs_lock:
                self._jobs[name] = job
            time.sleep(1.5)
            state = "running" if job.running else f"exited ({proc.returncode})"
            return f"job {name}: {state}\n--- first output ---\n{job.output()}"

        @mcp.tool(annotations=SWARM_STATE)
        @safe
        def stop_background(name: str) -> str:
            """Stop a background process started with start_background."""
            with self._jobs_lock:
                job = self._jobs.pop(name, None)
            if not job:
                return f"Tidak ada background job bernama '{name}'."
            if job.running:
                winproc.kill_process_tree(job.proc.pid)
            return f"Stopped {name}"

        @mcp.tool(annotations=READ)
        @safe
        def list_background() -> str:
            """List background processes managed by AGY MCP Hub."""
            with self._jobs_lock:
                items = list(self._jobs.values())
            if not items:
                return "Tidak ada background job aktif."
            lines = []
            for j in items:
                st = "running" if j.running else f"exited ({j.proc.returncode})"
                lines.append(f"- {j.name} [{st}] cwd={self._shown(j.cwd)} cmd={j.cmd[:80]}")
            return "\n".join(lines)

        @mcp.tool(annotations=SWARM_STATE)
        @safe
        def swarm_dispatch(goal: str, tasks_json: str, delay_seconds: int = 0, account_hint: str = "") -> str:
            """Create a swarm run and queue tasks for sequential staggered delivery (one by one with delay).
            tasks_json must be a JSON array of objects: [{"title": "...", "prompt": "...", "files": ["a.py"], "role": "worker"}].
            Optional account_hint: Google account slot (e.g. "0", "1", "2"), coordinator Gemini URL containing /u/N/, or Google email so new worker tabs match the coordinator account.
            """
            try:
                tasks = json.loads(tasks_json)
            except ValueError as exc:
                raise ValueError(f"tasks_json harus berupa JSON array yang valid: {exc}")
            delay = int(delay_seconds) if delay_seconds and int(delay_seconds) > 0 else int(self.cfg.swarm_delay_sec or 12)
            res = self.swarm_store.create_run(
                goal=goal,
                tasks=tasks,
                delay_sec=delay,
                dispatch_mode=self.cfg.swarm_dispatch_mode,
                connector_name=self.cfg.connector_name,
                account_hint=account_hint.strip(),
            )
            if self.swarm_dispatcher:
                self.swarm_dispatcher.notify()
            run = res["run"]
            lines = [
                f"Swarm {run['id']} dibuat ({len(res['tasks'])} tugas).",
                f"Mode pengiriman: {run['dispatch_mode']} | jeda berurutan: {run['delay_sec']} detik per worker (tidak dikirim serentak).",
                "Tugas terdaftar:",
            ]
            for t in res["tasks"]:
                files = ", ".join(t.get("files") or []) or "-"
                lines.append(f"- {t['id']}: {t['title']} (files: {files})")
            lines.append("Gunakan swarm_status untuk memantau progres dan membaca ringkasan hasil tiap worker.")
            return "\n".join(lines)

        @mcp.tool(annotations=SWARM_STATE)
        @safe
        def swarm_claim(task_id: str = "", worker_id: str = "worker", run_id: str = "") -> str:
            """Claim a specific swarm task or the next unlocked task from the shared Swarm Board."""
            res = self.swarm_store.claim_task(task_id=task_id.strip(), worker_id=worker_id.strip() or "worker", run_id=run_id.strip())
            if not res.get("ok"):
                return res.get("message") or "Tidak ada tugas tersedia."
            t = res["task"]
            files = ", ".join(t.get("files") or []) or "(sesuai ruang lingkup)"
            return (
                f"Claimed {t['id']} ({t['title']}) oleh {t['worker_id']}.\n"
                f"File target (terkunci untukmu): {files}\n"
                f"Instruksi:\n{t.get('prompt', '')}"
            )

        @mcp.tool(annotations=SWARM_STATE)
        @safe
        def swarm_complete(task_id: str, summary: str, worker_id: str = "worker", ok: bool = True) -> str:
            """Mark a swarm task done or failed, release its file locks, and post the summary to the board."""
            res = self.swarm_store.complete_task(
                task_id=task_id.strip(),
                summary=summary,
                worker_id=worker_id.strip() or "worker",
                ok=bool(ok),
            )
            if self.swarm_dispatcher:
                self.swarm_dispatcher.notify()
            t = res["task"]
            r = res.get("run") or {}
            return f"Task {t['id']} ditandai {t['status']}. Status swarm {r.get('id', '')}: {r.get('status', '')}."

        @mcp.tool(annotations=SWARM_STATE)
        @safe
        def swarm_post(message: str, sender: str = "coordinator", run_id: str = "") -> str:
            """Post a coordination message to the shared Swarm Board."""
            rec = self.swarm_store.post_message(sender=sender.strip() or "coordinator", body=message, run_id=run_id.strip(), kind="note")
            return f"Posted #{rec['seq']} to swarm board."

        @mcp.tool(annotations=READ)
        @safe
        def swarm_status(run_id: str = "") -> str:
            """Read the current Swarm Board status, task summaries, file locks, dispatcher countdown, and recent messages."""
            d_info = self.swarm_dispatcher.snapshot() if self.swarm_dispatcher else None
            return self.swarm_store.format_status(run_id=run_id.strip(), dispatcher_info=d_info)

        return mcp

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and self._uvicorn and self._uvicorn.started)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.last_error = ""
        host = self.public_url.split("://", 1)[-1].split("/", 1)[0]
        inner_app = self.mcp.streamable_http_app(
            session_idle_timeout=3 * 24 * 3600,
            transport_security=TransportSecuritySettings(
                allowed_hosts=[host, "127.0.0.1:*", "localhost:*", "*.trycloudflare.com", "*.ts.net"],
                allowed_origins=[
                    self.public_url,
                    "https://gemini.google.com",
                    "https://oauth-redirect.googleusercontent.com",
                    "https://oauth-redirect-sandbox.googleusercontent.com",
                    "https://oauth-redirect-test.googleusercontent.com",
                    "https://www.google.com",
                    "http://127.0.0.1:*",
                    "http://localhost:*",
                ],
            ),
        )

        # Wrap with CORS preflight + request diagnostics logging so Google/Gemini
        # handshake failures are visible immediately in data/logs/app.log.
        async def wrapped_app(scope, receive, send):
            if scope["type"] != "http":
                return await inner_app(scope, receive, send)

            method = scope.get("method", "")
            path = scope.get("path", "")
            headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
            origin = headers.get("origin", "")
            ua = headers.get("user-agent", "-")[:48]
            has_auth = "yes" if headers.get("authorization") else "no"
            sid = headers.get("mcp-session-id", "-")[:8]
            accept = headers.get("accept", "-")[:48]

            if method == "OPTIONS":
                resp_headers = [
                    (b"access-control-allow-origin", (origin or "https://gemini.google.com").encode("latin1")),
                    (b"access-control-allow-methods", b"GET, POST, DELETE, OPTIONS"),
                    (b"access-control-allow-headers", b"Authorization, Content-Type, Accept, Mcp-Session-Id, Mcp-Protocol-Version"),
                    (b"access-control-expose-headers", b"Mcp-Session-Id"),
                    (b"access-control-max-age", b"86400"),
                ]
                await send({"type": "http.response.start", "status": 204, "headers": resp_headers})
                await send({"type": "http.response.body", "body": b""})
                self._emit_log("info", f"HTTP OPTIONS {path} -> 204 origin={origin or '-'}")
                return

            status_box = {"code": 0}

            async def send_logged(msg):
                if msg["type"] == "http.response.start":
                    status_box["code"] = msg["status"]
                    out_headers = list(msg.get("headers") or [])
                    if origin:
                        out_headers.append((b"access-control-allow-origin", origin.encode("latin1")))
                        out_headers.append((b"access-control-expose-headers", b"Mcp-Session-Id"))
                    msg = {**msg, "headers": out_headers}
                await send(msg)

            await inner_app(scope, receive, send_logged)
            code = status_box["code"]
            if path != "/health" or code >= 400:
                lvl = "warn" if code >= 400 else "info"
                self._emit_log(
                    lvl,
                    f"HTTP {method} {path} -> {code} auth={has_auth} sid={sid} origin={origin or '-'} accept={accept} ua={ua}",
                )

        config = uvicorn.Config(
            wrapped_app,
            host="127.0.0.1",
            port=self.cfg.port,
            log_level="warning",
            proxy_headers=True,
            access_log=False,
        )
        self._uvicorn = uvicorn.Server(config)

        def run():
            try:
                asyncio.run(self._uvicorn.serve())
            except BaseException as exc:
                self.last_error = str(exc)
                self._emit_log("error", f"MCP server berhenti: {exc}")

        self._thread = threading.Thread(target=run, name="agy-mcp-server", daemon=True)
        self._thread.start()

        deadline = time.time() + 10.0
        while time.time() < deadline:
            if self._uvicorn.started:
                self.started_at = time.time()
                self._emit_log("info", f"MCP server aktif di http://127.0.0.1:{self.cfg.port} (mode: {self.cfg.access_mode})")
                return
            if not self._thread.is_alive():
                break
            time.sleep(0.1)
        if not self._uvicorn.started:
            raise RuntimeError(self.last_error or f"MCP server gagal mulai di port {self.cfg.port}.")

    def stop(self) -> None:
        with self._jobs_lock:
            jobs = list(self._jobs.values())
            self._jobs.clear()
        for j in jobs:
            if j.running:
                winproc.kill_process_tree(j.proc.pid)
        if self._uvicorn:
            self._uvicorn.should_exit = True
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self._job_obj.close()
        self.started_at = None
        self._emit_log("info", "MCP server dihentikan.")
