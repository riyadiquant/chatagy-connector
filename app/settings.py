"""Portable JSON configuration, permanent Domain Lock store, and port utilities."""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app import paths

VALID_ACCESS = ("sandbox", "full")
VALID_TUNNELS = ("tailscale", "cloudflare_token", "custom")
VALID_SWARM_MODES = ("reuse_window", "auto_delay", "manual")
_SUBDOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$")

_lock = threading.Lock()


def normalize_subdomain(raw: str) -> str:
    """Clean a requested Tailscale hostname / subdomain (lowercase letters, digits, hyphens)."""
    s = (raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9-]+", "-", s).strip("-")
    return s[:40]


def valid_subdomain(raw: str) -> bool:
    return bool(_SUBDOMAIN_RE.fullmatch((raw or "").strip().lower()))


_GEMINI_U_RE = re.compile(r"/u/(\d+)(?:/|$)", re.I)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def extract_gemini_account_url(raw: str) -> tuple[str, str]:
    """Resolve a user-supplied account slot, email, or Gemini URL to (worker_url, short_label).

    Examples:
      "" -> ("https://gemini.google.com/app", "auto")
      "1" or "u/1" -> ("https://gemini.google.com/u/1/app", "/u/1")
      "https://gemini.google.com/u/2/app/xyz" -> ("https://gemini.google.com/u/2/app", "/u/2")
      "https://gemini.google.com/app?authuser=2" -> ("https://gemini.google.com/u/2/app", "/u/2")
      "name@example.com" -> ("https://gemini.google.com/app?authuser=name%40example.com", "akun email")
    """
    val = (raw or "").strip()
    if not val:
        return "https://gemini.google.com/app", "auto"

    # Bare slot index like "0", "1", "2" or "u/1" or "/u/1/"
    slot_match = re.fullmatch(r"/?(?:u/)?(\d)/?", val, re.I)
    if slot_match:
        idx = slot_match.group(1)
        return f"https://gemini.google.com/u/{idx}/app", f"/u/{idx}"

    # Bare email address -> Google authuser query selects that exact signed-in account
    if _EMAIL_RE.fullmatch(val):
        q = urllib.parse.quote(val, safe="")
        return f"https://gemini.google.com/app?authuser={q}", f"authuser={val}"

    # Full URL (e.g. pasted directly from the Gemini Coordinator tab)
    if val.lower().startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(val)
        m = _GEMINI_U_RE.search(parsed.path or "")
        if m:
            idx = m.group(1)
            return f"https://gemini.google.com/u/{idx}/app", f"/u/{idx}"
        qs = urllib.parse.parse_qs(parsed.query or "")
        authuser = (qs.get("authuser") or [""])[0].strip()
        if authuser:
            if authuser.isdigit():
                return f"https://gemini.google.com/u/{authuser}/app", f"/u/{authuser}"
            q = urllib.parse.quote(authuser, safe="")
            return f"https://gemini.google.com/app?authuser={q}", f"authuser={authuser}"
        if "gemini.google.com" in (parsed.netloc or "").lower():
            return "https://gemini.google.com/u/0/app", "/u/0"

    return "https://gemini.google.com/app", "auto"


def domain_lock_path() -> Path:
    return paths.data_dir() / "domain.lock.json"


def load_domain_lock() -> dict[str, Any] | None:
    p = domain_lock_path()
    with _lock:
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("locked_url"):
                return data
        except (OSError, ValueError):
            pass
    return None


def save_domain_lock(
    *,
    locked_url: str,
    tunnel_mode: str,
    subdomain: str = "",
    tailnet: str = "",
) -> dict[str, Any]:
    url = locked_url.strip().rstrip("/")
    record = {
        "locked": True,
        "locked_url": url,
        "mcp_url": f"{url}/mcp",
        "tunnel_mode": tunnel_mode,
        "subdomain": normalize_subdomain(subdomain) if subdomain else "",
        "tailnet": tailnet.strip().lstrip(".").rstrip(".").lower(),
        "locked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    p = domain_lock_path()
    with _lock:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    return record


def clear_domain_lock() -> None:
    p = domain_lock_path()
    with _lock:
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass


@dataclass
class AppConfig:
    theme: str = "light"
    access_mode: str = "sandbox"
    workspace: str = ""
    allow_network: bool = True
    port: int = 8792
    tunnel_mode: str = "tailscale"
    desired_subdomain: str = ""
    cloudflare_token: str = ""
    custom_public_url: str = ""
    connector_name: str = "ChatAGY"
    auto_start_server: bool = False
    minimize_to_tray: bool = True
    swarm_enabled: bool = True
    swarm_dispatch_mode: str = "reuse_window"
    swarm_delay_sec: int = 12
    swarm_max_workers: int = 3
    swarm_cdp_port: int = 9225
    swarm_account_hint: str = ""
    swarm_auto_approve: bool = False
    extra_hidden: list[str] = field(default_factory=list)

    def sanitized(self) -> "AppConfig":
        if self.theme not in ("light", "dark"):
            self.theme = "light"
        if self.access_mode not in VALID_ACCESS:
            self.access_mode = "sandbox"
        if self.tunnel_mode not in VALID_TUNNELS:
            self.tunnel_mode = "tailscale"
        if self.swarm_dispatch_mode not in VALID_SWARM_MODES:
            self.swarm_dispatch_mode = "reuse_window"
        self.port = max(1024, min(65535, int(self.port or 8791)))
        self.swarm_enabled = bool(self.swarm_enabled)
        self.swarm_delay_sec = max(3, min(180, int(self.swarm_delay_sec or 12)))
        self.swarm_max_workers = max(1, min(6, int(self.swarm_max_workers or 3)))
        self.swarm_cdp_port = max(1024, min(65535, int(self.swarm_cdp_port or 9225)))
        self.swarm_account_hint = (self.swarm_account_hint or "").strip()[:200]
        self.swarm_auto_approve = bool(self.swarm_auto_approve)
        self.desired_subdomain = normalize_subdomain(self.desired_subdomain) if self.desired_subdomain else ""
        self.connector_name = " ".join((self.connector_name or "chatagy").strip().lstrip("@").split())[:60] or "chatagy"
        self.custom_public_url = (self.custom_public_url or "").strip().rstrip("/")
        self.cloudflare_token = (self.cloudflare_token or "").strip()
        if not self.workspace:
            default_ws = paths.data_dir() / "workspace"
            default_ws.mkdir(parents=True, exist_ok=True)
            self.workspace = str(default_ws)
        return self


def load_config() -> AppConfig:
    p = paths.config_path()
    with _lock:
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    valid_keys = set(AppConfig.__dataclass_fields__.keys())
                    filtered = {k: v for k, v in raw.items() if k in valid_keys}
                    return AppConfig(**filtered).sanitized()
            except (OSError, ValueError, TypeError):
                pass
    cfg = AppConfig().sanitized()
    save_config(cfg)
    return cfg


def save_config(cfg: AppConfig) -> AppConfig:
    cfg = cfg.sanitized()
    p = paths.config_path()
    with _lock:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(asdict(cfg), indent=2), encoding="utf-8")
        os.replace(tmp, p)
    return cfg


def update_config(patch: dict[str, Any]) -> AppConfig:
    cfg = load_config()
    valid_keys = set(AppConfig.__dataclass_fields__.keys())
    for k, v in patch.items():
        if k in valid_keys:
            setattr(cfg, k, v)
    return save_config(cfg)


def port_bindable(port: int, host: str = "127.0.0.1") -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_free_port(preferred: int = 8791, max_tries: int = 100) -> int:
    if port_bindable(preferred):
        return preferred
    for cand in range(preferred + 1, min(65535, preferred + max_tries)):
        if port_bindable(cand):
            return cand
    raise RuntimeError(f"Tidak ada port kosong di sekitar {preferred}.")
