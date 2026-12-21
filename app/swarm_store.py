"""Persistent shared Swarm Board, task queue, and file-lock coordinator."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from app import paths

MAX_TASKS_PER_RUN = 8
MAX_MESSAGES = 300
MAX_RUNS_KEPT = 20

TERMINAL_TASK_STATES = ("done", "failed", "cancelled")


def _norm_file(raw: str) -> str:
    s = (raw or "").strip().replace("\\", "/")
    s = re.sub(r"/+", "/", s)
    if s.startswith("./"):
        s = s[2:]
    return s.rstrip("/").lower()


def _ts_now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _short_ts() -> str:
    return time.strftime("%H:%M:%S")


def swarm_dir() -> Path:
    d = paths.data_dir() / "swarm"
    d.mkdir(parents=True, exist_ok=True)
    return d


def board_path() -> Path:
    return swarm_dir() / "board.json"


def build_worker_prompt(
    *,
    connector_name: str,
    run_id: str,
    goal: str,
    task: dict[str, Any],
    index: int,
) -> tuple[str, str]:
    """Return (mention_token, body_text) for clean Gemini Web dispatch & copy fallback."""
    cname = " ".join((connector_name or "chatagy").strip().lstrip("@").split()) or "chatagy"
    mention = f"@{cname}"
    role = (task.get("role") or "worker").strip() or "worker"
    tid = task["id"]
    wid = task.get("worker_id") or f"worker-{index}"
    files = task.get("files") or []
    files_txt = ", ".join(files) if files else "(tentukan sesuai ruang lingkup tugas)"
    body = (
        f"Kamu adalah Worker #{index} ({role}) untuk Swarm {run_id}.\n"
        f"Tujuan swarm: {goal}\n"
        f"Tugas [{tid}]: {task.get('title', tid)}\n"
        f"File target: {files_txt}\n\n"
        "Instruksi wajib:\n"
        f'1. Panggil tool swarm_claim(task_id="{tid}", worker_id="{wid}") terlebih dahulu.\n'
        "2. Kerjakan hanya ruang lingkup tugas berikut:\n"
        f"{task.get('prompt', '').strip()}\n"
        "3. Jangan mengubah file di luar ruang lingkup tugas ini.\n"
        f'4. Setelah selesai, panggil tool swarm_complete(task_id="{tid}", worker_id="{wid}", summary="<ringkasan hasil & verifikasi>", ok=true).'
    )
    return mention, body


class SwarmStore:
    """Thread-safe JSON-backed Swarm Board stored inside data/swarm/board.json."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state: dict[str, Any] = self._empty_state()
        self._load()

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "active_run_id": "",
            "runs": {},
            "tasks": {},
            "file_locks": {},
            "messages": [],
            "msg_seq": 0,
        }

    def _load(self) -> None:
        p = board_path()
        with self._lock:
            if not p.is_file():
                return
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    base = self._empty_state()
                    base.update({k: v for k, v in raw.items() if k in base})
                    self._state = base
            except (OSError, ValueError):
                self._state = self._empty_state()

    def _save(self) -> None:
        p = board_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(self._state, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)

    def _append_msg_locked(self, sender: str, body: str, run_id: str = "", kind: str = "note") -> dict[str, Any]:
        self._state["msg_seq"] = int(self._state.get("msg_seq", 0)) + 1
        rec = {
            "seq": self._state["msg_seq"],
            "ts": _short_ts(),
            "run_id": run_id,
            "sender": (sender or "system").strip()[:40],
            "kind": kind,
            "body": (body or "").strip()[:1200],
        }
        msgs = self._state.setdefault("messages", [])
        msgs.append(rec)
        if len(msgs) > MAX_MESSAGES:
            del msgs[:-MAX_MESSAGES]
        return rec

    def _refresh_run_status_locked(self, run_id: str) -> None:
        run = self._state["runs"].get(run_id)
        if not run:
            return
        run_tasks = [t for t in self._state["tasks"].values() if t.get("run_id") == run_id]
        if not run_tasks:
            return
        states = [t.get("status") for t in run_tasks]
        if all(s == "cancelled" for s in states):
            run["status"] = "cancelled"
        elif all(s in TERMINAL_TASK_STATES for s in states):
            run["status"] = "completed"
        elif any(s == "claimed" for s in states):
            run["status"] = "running"
        elif any(s == "dispatched" for s in states) or any(t.get("dispatch_status") in ("opening", "sending") for t in run_tasks):
            run["status"] = "dispatching"
        else:
            run["status"] = "queued"
        run["updated_at"] = _ts_now()

    def _prune_old_runs_locked(self) -> None:
        runs = self._state["runs"]
        if len(runs) <= MAX_RUNS_KEPT:
            return
        ordered = sorted(runs.values(), key=lambda r: r.get("created_at", ""))
        removable = [r["id"] for r in ordered[:-MAX_RUNS_KEPT] if r.get("id") != self._state.get("active_run_id")]
        for rid in removable:
            runs.pop(rid, None)
            for tid in [k for k, t in self._state["tasks"].items() if t.get("run_id") == rid]:
                self._state["tasks"].pop(tid, None)

    def _has_file_conflict_locked(self, task: dict[str, Any]) -> str | None:
        locks = self._state.get("file_locks", {})
        for f in task.get("files") or []:
            nf = _norm_file(f)
            if not nf:
                continue
            holder = locks.get(nf)
            if holder and holder != task["id"]:
                return f"{nf} (dikunci oleh {holder})"
        return None

    def _lock_files_locked(self, task: dict[str, Any]) -> None:
        locks = self._state.setdefault("file_locks", {})
        for f in task.get("files") or []:
            nf = _norm_file(f)
            if nf:
                locks[nf] = task["id"]

    def _release_files_locked(self, task_id: str) -> None:
        locks = self._state.setdefault("file_locks", {})
        for k in [fp for fp, holder in locks.items() if holder == task_id]:
            locks.pop(k, None)

    def create_run(
        self,
        *,
        goal: str,
        tasks: list[dict[str, Any]],
        delay_sec: int = 12,
        dispatch_mode: str = "reuse_window",
        connector_name: str = "chatagy",
        account_hint: str = "",
    ) -> dict[str, Any]:
        goal_clean = (goal or "").strip()
        if not goal_clean:
            raise ValueError("Tujuan swarm (goal) tidak boleh kosong.")
        if not isinstance(tasks, list) or not tasks:
            raise ValueError("Daftar tugas swarm harus berisi minimal 1 item.")
        if len(tasks) > MAX_TASKS_PER_RUN:
            raise ValueError(f"Maksimal {MAX_TASKS_PER_RUN} tugas per swarm run.")

        delay_sec = max(3, min(180, int(delay_sec or 12)))
        run_id = f"SW-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:4]}"
        created = _ts_now()

        with self._lock:
            run_rec = {
                "id": run_id,
                "goal": goal_clean[:600],
                "status": "queued",
                "delay_sec": delay_sec,
                "dispatch_mode": dispatch_mode if dispatch_mode in ("reuse_window", "auto_delay", "manual") else "reuse_window",
                "connector_name": (connector_name or "chatagy").strip().lstrip("@") or "chatagy",
                "account_hint": (account_hint or "").strip()[:200],
                "created_at": created,
                "updated_at": created,
            }
            self._state["runs"][run_id] = run_rec
            self._state["active_run_id"] = run_id

            created_tasks: list[dict[str, Any]] = []
            for idx, item in enumerate(tasks, 1):
                if not isinstance(item, dict):
                    raise ValueError(f"Item tugas #{idx} harus berupa objek JSON.")
                title = str(item.get("title") or f"Tugas {idx}").strip()[:140]
                prompt = str(item.get("prompt") or item.get("instruction") or title).strip()[:3000]
                raw_files = item.get("files") or []
                if isinstance(raw_files, str):
                    raw_files = [x.strip() for x in raw_files.split(",") if x.strip()]
                files = [str(x).strip()[:200] for x in raw_files if str(x).strip()][:20]
                role = str(item.get("role") or "worker").strip()[:40]
                tid = f"{run_id}-T{idx}"
                wid = f"worker-{idx}"
                task_rec = {
                    "id": tid,
                    "run_id": run_id,
                    "index": idx,
                    "title": title,
                    "prompt": prompt,
                    "files": files,
                    "role": role,
                    "status": "queued",
                    "worker_id": wid,
                    "dispatch_status": "manual" if dispatch_mode == "manual" else "waiting",
                    "dispatch_note": "",
                    "dispatched_at": "",
                    "claimed_at": "",
                    "completed_at": "",
                    "summary": "",
                    "attempts": 0,
                }
                mention, body = build_worker_prompt(
                    connector_name=run_rec["connector_name"],
                    run_id=run_id,
                    goal=goal_clean,
                    task=task_rec,
                    index=idx,
                )
                task_rec["mention"] = mention
                task_rec["full_prompt"] = f"{mention} {body}"
                self._state["tasks"][tid] = task_rec
                created_tasks.append(dict(task_rec))

            self._append_msg_locked(
                "coordinator",
                f"Swarm {run_id} dibuat ({len(created_tasks)} tugas, jeda {delay_sec} detik, mode {run_rec['dispatch_mode']}): {goal_clean}",
                run_id=run_id,
                kind="dispatch",
            )
            self._prune_old_runs_locked()
            self._save()
            return {"run": dict(run_rec), "tasks": created_tasks}

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            t = self._state["tasks"].get(task_id)
            return dict(t) if t else None

    def next_waiting_dispatch(self, run_id: str = "") -> dict[str, Any] | None:
        """Return the earliest task waiting to be dispatched sequentially."""
        with self._lock:
            target_run = run_id or self._state.get("active_run_id") or ""
            candidates = [
                t for t in self._state["tasks"].values()
                if (not target_run or t.get("run_id") == target_run)
                and t.get("status") == "queued"
                and t.get("dispatch_status") == "waiting"
            ]
            if not candidates:
                # Fallback across any active queued run
                candidates = [
                    t for t in self._state["tasks"].values()
                    if t.get("status") == "queued" and t.get("dispatch_status") == "waiting"
                ]
            if not candidates:
                return None
            candidates.sort(key=lambda t: (t.get("run_id", ""), int(t.get("index", 0))))
            return dict(candidates[0])

    def update_dispatch(self, task_id: str, dispatch_status: str, note: str = "", mark_dispatched: bool = False) -> None:
        with self._lock:
            t = self._state["tasks"].get(task_id)
            if not t:
                return
            t["dispatch_status"] = dispatch_status
            if note:
                t["dispatch_note"] = note[:300]
            if dispatch_status in ("opening", "sending"):
                t["attempts"] = int(t.get("attempts", 0)) + 1
            if mark_dispatched and t.get("status") == "queued":
                t["status"] = "dispatched"
                t["dispatched_at"] = _ts_now()
            self._refresh_run_status_locked(t["run_id"])
            if note:
                kind = "error" if dispatch_status == "error" else "warn" if dispatch_status in ("blocked", "manual") else "dispatch"
                self._append_msg_locked("dispatcher", f"[{task_id}] {note}", run_id=t["run_id"], kind=kind)
            self._save()

    def claim_task(self, task_id: str = "", worker_id: str = "worker", run_id: str = "") -> dict[str, Any]:
        wid = (worker_id or "worker").strip()[:40]
        with self._lock:
            if task_id:
                t = self._state["tasks"].get(task_id)
                if not t:
                    raise ValueError(f"Tugas '{task_id}' tidak ditemukan.")
                if t["status"] in TERMINAL_TASK_STATES:
                    raise ValueError(f"Tugas '{task_id}' sudah berstatus '{t['status']}'.")
                if t["status"] == "claimed" and t.get("worker_id") not in ("", wid):
                    raise ValueError(f"Tugas '{task_id}' sedang dikerjakan oleh '{t.get('worker_id')}'.")
                conflict = self._has_file_conflict_locked(t)
                if conflict:
                    raise ValueError(f"Konflik file lock pada {conflict}.")
                selected = t
            else:
                target_run = run_id or self._state.get("active_run_id") or ""
                pool = [
                    t for t in self._state["tasks"].values()
                    if (not target_run or t.get("run_id") == target_run)
                    and t.get("status") in ("queued", "dispatched")
                ]
                pool.sort(key=lambda t: (0 if t.get("worker_id") == wid else 1, int(t.get("index", 0))))
                selected = None
                for cand in pool:
                    if not self._has_file_conflict_locked(cand):
                        selected = cand
                        break
                if not selected:
                    return {"ok": False, "message": "Tidak ada tugas bebas yang tersedia saat ini."}

            selected["status"] = "claimed"
            selected["worker_id"] = wid
            selected["claimed_at"] = _ts_now()
            self._lock_files_locked(selected)
            self._refresh_run_status_locked(selected["run_id"])
            self._append_msg_locked(wid, f"Mengambil tugas {selected['id']}: {selected['title']}", run_id=selected["run_id"], kind="note")
            self._save()
            return {"ok": True, "task": dict(selected)}

    def complete_task(self, task_id: str, summary: str, worker_id: str = "worker", ok: bool = True) -> dict[str, Any]:
        wid = (worker_id or "worker").strip()[:40]
        with self._lock:
            t = self._state["tasks"].get(task_id)
            if not t:
                raise ValueError(f"Tugas '{task_id}' tidak ditemukan.")
            t["status"] = "done" if ok else "failed"
            t["worker_id"] = wid
            t["summary"] = (summary or "").strip()[:2000]
            t["completed_at"] = _ts_now()
            self._release_files_locked(task_id)
            self._refresh_run_status_locked(t["run_id"])
            self._append_msg_locked(
                wid,
                f"{'Selesai' if ok else 'Gagal'} [{task_id}] {t['title']}: {t['summary'][:400]}",
                run_id=t["run_id"],
                kind="result" if ok else "error",
            )
            self._save()
            return {"ok": True, "task": dict(t), "run": dict(self._state["runs"].get(t["run_id"], {}))}

    def post_message(self, sender: str, body: str, run_id: str = "", kind: str = "note") -> dict[str, Any]:
        if not (body or "").strip():
            raise ValueError("Pesan tidak boleh kosong.")
        with self._lock:
            rid = run_id or self._state.get("active_run_id") or ""
            rec = self._append_msg_locked(sender, body, run_id=rid, kind=kind)
            self._save()
            return rec

    def cancel_run(self, run_id: str = "") -> dict[str, Any]:
        with self._lock:
            rid = run_id or self._state.get("active_run_id") or ""
            run = self._state["runs"].get(rid)
            if not run:
                return {"ok": False, "error": "Tidak ada swarm run aktif."}
            cancelled = 0
            for t in self._state["tasks"].values():
                if t.get("run_id") == rid and t.get("status") not in TERMINAL_TASK_STATES:
                    t["status"] = "cancelled"
                    t["dispatch_status"] = "cancelled"
                    t["completed_at"] = _ts_now()
                    self._release_files_locked(t["id"])
                    cancelled += 1
            self._refresh_run_status_locked(rid)
            self._append_msg_locked("system", f"Swarm {rid} dibatalkan ({cancelled} tugas dihentikan).", run_id=rid, kind="warn")
            self._save()
            return {"ok": True, "run_id": rid, "cancelled": cancelled}

    def clear_finished(self) -> dict[str, Any]:
        with self._lock:
            active_runs = {
                rid: r for rid, r in self._state["runs"].items()
                if r.get("status") not in ("completed", "cancelled")
            }
            removed = set(self._state["runs"].keys()) - set(active_runs.keys())
            self._state["runs"] = active_runs
            self._state["tasks"] = {
                tid: t for tid, t in self._state["tasks"].items()
                if t.get("run_id") not in removed
            }
            if self._state.get("active_run_id") in removed:
                self._state["active_run_id"] = next(iter(active_runs.keys()), "")
            self._save()
            return {"ok": True, "removed_runs": len(removed)}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            rid = self._state.get("active_run_id") or ""
            active_run = dict(self._state["runs"][rid]) if rid in self._state["runs"] else None
            tasks = [
                dict(t) for t in self._state["tasks"].values()
                if not rid or t.get("run_id") == rid
            ]
            tasks.sort(key=lambda t: int(t.get("index", 0)))
            runs = sorted((dict(r) for r in self._state["runs"].values()), key=lambda r: r.get("created_at", ""), reverse=True)
            return {
                "active_run_id": rid,
                "active_run": active_run,
                "runs": runs[:10],
                "tasks": tasks,
                "file_locks": dict(self._state.get("file_locks", {})),
                "messages": list(self._state.get("messages", []))[-60:],
            }

    def format_status(self, run_id: str = "", dispatcher_info: dict[str, Any] | None = None) -> str:
        with self._lock:
            rid = run_id or self._state.get("active_run_id") or ""
            if not rid or rid not in self._state["runs"]:
                return "Belum ada swarm run aktif."
            run = self._state["runs"][rid]
            tasks = [t for t in self._state["tasks"].values() if t.get("run_id") == rid]
            tasks.sort(key=lambda t: int(t.get("index", 0)))
            lines = [
                f"Swarm: {rid} | status={run.get('status')} | mode={run.get('dispatch_mode')} | jeda={run.get('delay_sec')}s",
                f"Goal: {run.get('goal')}",
            ]
            if dispatcher_info:
                ds = dispatcher_info.get("state", "idle")
                cd = dispatcher_info.get("next_dispatch_in", 0)
                extra = f" (berikutnya dalam {cd}s)" if cd else ""
                note = dispatcher_info.get("message", "")
                lines.append(f"Dispatcher: {ds}{extra}{(' | ' + note) if note else ''}")
            lines.append("Tasks:")
            for t in tasks:
                files = ", ".join(t.get("files") or []) or "-"
                lines.append(
                    f"- {t['id']} [{t['status']} / dispatch={t.get('dispatch_status')}] "
                    f"worker={t.get('worker_id')} | {t['title']} (files: {files})"
                )
                if t.get("summary"):
                    lines.append(f"  summary: {t['summary'][:400]}")
                elif t.get("dispatch_note"):
                    lines.append(f"  note: {t['dispatch_note'][:240]}")
            locks = self._state.get("file_locks") or {}
            if locks:
                lines.append("File locks: " + ", ".join(f"{k}->{v}" for k, v in list(locks.items())[:12]))
            msgs = [m for m in self._state.get("messages", []) if m.get("run_id") == rid][-10:]
            if msgs:
                lines.append("Recent messages:")
                for m in msgs:
                    lines.append(f"  [{m['ts']}] {m['sender']}: {m['body'][:240]}")
            return "\n".join(lines)
