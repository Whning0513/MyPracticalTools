#!/usr/bin/env python3
"""gpu_grab.py - Simple, reliable, agent-friendly GPU queue restricted to GPUs 4,5,6,7.

Design invariants:
  * Hard allowlist: ONLY physical GPUs {4, 5, 6, 7} may ever be queried, held, or used.
    GPUs 0, 1, 2, 3 are never touched under any circumstance.
  * Non-preemptive: never kills, signals, or resets foreign processes.
  * Zero third-party dependencies: Python 3.10+ stdlib + nvidia-smi.
  * Agent-friendly: single-command submit with auto-daemon, structured --json output,
    durable SQLite state, and reliable exit-code recovery across daemon restarts.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from typing import Any

# Hard-coded safety boundary: NEVER touch GPUs 0, 1, 2, 3.
ALLOWED_GPUS: tuple[int, ...] = (4, 5, 6, 7)
ALLOWED_GPU_SET: frozenset[int] = frozenset(ALLOWED_GPUS)
ALLOWED_GPU_CSV: str = ",".join(str(g) for g in ALLOWED_GPUS)

DEFAULT_STATE_DIR = Path(os.environ.get("GPU_GRABBER_HOME", Path.home() / ".local" / "state" / "gpu_grabber"))
DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_STABLE_POLLS = 2
DEFAULT_MAX_MEM_MIB = 1000
DEFAULT_MAX_UTIL = 5

TERMINAL_STATUSES = frozenset({"DONE", "FAILED", "CANCELLED", "SKIPPED"})
ENV_SNAPSHOT_KEYS = (
    "PATH",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "CONDA_EXE",
    "PYTHONPATH",
    "LD_LIBRARY_PATH",
    "HF_HOME",
    "HF_ENDPOINT",
    "HUGGINGFACE_HUB_CACHE",
    "TRANSFORMERS_CACHE",
    "WANDB_MODE",
    "WANDB_DIR",
    "TMPDIR",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_allowed_gpus(spec: str) -> list[int]:
    """Parse comma-separated GPU ids and strictly enforce ALLOWED_GPU_SET (4,5,6,7)."""
    raw_parts = [p.strip() for p in spec.split(",") if p.strip()]
    if not raw_parts:
        raise ValueError("GPU list cannot be empty")
    result: list[int] = []
    seen: set[int] = set()
    for part in raw_parts:
        try:
            gid = int(part)
        except ValueError as exc:
            raise ValueError(f"Invalid GPU id '{part}'") from exc
        if gid not in ALLOWED_GPU_SET:
            raise ValueError(
                f"GPU {gid} is forbidden; only GPUs {ALLOWED_GPU_CSV} are allowed (GPUs 0,1,2,3 are strictly off-limits)"
            )
        if gid in seen:
            raise ValueError(f"Duplicate GPU id: {gid}")
        seen.add(gid)
        result.append(gid)
    return sorted(result)


def validate_num_gpus(n: int) -> int:
    if n < 1 or n > len(ALLOWED_GPUS):
        raise ValueError(f"--num-gpus must be between 1 and {len(ALLOWED_GPUS)} (allowed pool: {ALLOWED_GPU_CSV})")
    return n


def parse_gpu_csv(text: str | None) -> list[int]:
    if not text:
        return []
    return [int(x) for x in text.split(",") if x.strip()]


def format_gpu_csv(gpus: list[int]) -> str:
    return ",".join(str(g) for g in sorted(gpus))


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def read_json_safe(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Check for zombie on Linux
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        state = stat_text.rsplit(")", 1)[1].split()[0]
        if state == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


@dataclass(frozen=True)
class GpuSnapshot:
    index: int
    uuid: str
    mem_used_mib: int
    mem_free_mib: int
    mem_total_mib: int
    util_percent: int
    compute_pids: tuple[int, ...]

    def to_dict(self, allocated_job_id: int | None = None, guard_pid: int | None = None) -> dict[str, Any]:
        foreign_pids = [p for p in self.compute_pids if p != guard_pid]
        return {
            "index": self.index,
            "mem_used_mib": self.mem_used_mib,
            "mem_free_mib": self.mem_free_mib,
            "mem_total_mib": self.mem_total_mib,
            "util_percent": self.util_percent,
            "compute_pids": list(self.compute_pids),
            "foreign_pids": foreign_pids,
            "allocated_job_id": allocated_job_id,
            "guard_pid": guard_pid,
            "idle": (
                allocated_job_id is None
                and len(foreign_pids) == 0
                and self.mem_used_mib <= DEFAULT_MAX_MEM_MIB
                and self.util_percent <= DEFAULT_MAX_UTIL
            ),
        }


def query_allowed_gpus(timeout_sec: float = 10.0) -> dict[int, GpuSnapshot]:
    """Query ONLY GPUs 4,5,6,7 via nvidia-smi. Never touches GPUs 0,1,2,3."""
    gpu_cmd = [
        "nvidia-smi",
        "-i",
        ALLOWED_GPU_CSV,
        "--query-gpu=index,uuid,memory.used,memory.free,memory.total,utilization.gpu",
        "--format=csv,noheader,nounits",
    ]
    res = subprocess.run(gpu_cmd, capture_output=True, text=True, timeout=timeout_sec, check=True)
    uuid_to_idx: dict[str, int] = {}
    raw_rows: dict[int, tuple[str, int, int, int, int]] = {}
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        idx = int(parts[0])
        if idx not in ALLOWED_GPU_SET:
            continue
        uuid = parts[1]
        used = int(float(parts[2]))
        free = int(float(parts[3]))
        total = int(float(parts[4]))
        util = int(float(parts[5]))
        uuid_to_idx[uuid] = idx
        raw_rows[idx] = (uuid, used, free, total, util)

    pids_by_idx: dict[int, list[int]] = {idx: [] for idx in raw_rows}
    app_cmd = [
        "nvidia-smi",
        "-i",
        ALLOWED_GPU_CSV,
        "--query-compute-apps=gpu_uuid,pid",
        "--format=csv,noheader,nounits",
    ]
    app_res = subprocess.run(app_cmd, capture_output=True, text=True, timeout=timeout_sec, check=True)
    for line in app_res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        uuid, pid_s = parts[0], parts[1]
        if uuid in uuid_to_idx and pid_s.isdigit():
            pids_by_idx[uuid_to_idx[uuid]].append(int(pid_s))

    snapshots: dict[int, GpuSnapshot] = {}
    for idx in sorted(raw_rows):
        uuid, used, free, total, util = raw_rows[idx]
        snapshots[idx] = GpuSnapshot(
            index=idx,
            uuid=uuid,
            mem_used_mib=used,
            mem_free_mib=free,
            mem_total_mib=total,
            util_percent=util,
            compute_pids=tuple(sorted(set(pids_by_idx[idx]))),
        )
    return snapshots


def is_gpu_free_for_job(
    snap: GpuSnapshot,
    max_mem_mib: int,
    max_util: int,
    guard_pid: int | None = None,
) -> bool:
    foreign_pids = [p for p in snap.compute_pids if p != guard_pid]
    if foreign_pids:
        return False
    # If our own guard is holding this GPU, its VRAM is expected and will be released before launch.
    if guard_pid is not None and guard_pid in snap.compute_pids:
        return True
    return snap.mem_used_mib <= max_mem_mib and snap.util_percent <= max_util


class StateStore:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir.expanduser().resolve()
        self.db_path = self.state_dir / "queue.db"
        self.logs_dir = self.state_dir / "logs"
        self.meta_dir = self.state_dir / "meta"
        self.guards_dir = self.state_dir / "guards"
        self.daemon_lock_path = self.state_dir / "daemon.lock"
        self.daemon_info_path = self.state_dir / "daemon.json"
        self.daemon_log_path = self.state_dir / "daemon.log"

    def ensure_dirs(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        self.guards_dir.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        self.ensure_dirs()
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                command_mode TEXT NOT NULL,
                command_json TEXT NOT NULL,
                command_display TEXT NOT NULL,
                cwd TEXT NOT NULL,
                env_json TEXT NOT NULL,
                num_gpus INTEGER NOT NULL,
                fixed_gpus TEXT,
                allocated_gpus TEXT,
                after_ids TEXT NOT NULL DEFAULT '[]',
                max_mem_mib INTEGER NOT NULL DEFAULT 1000,
                max_util INTEGER NOT NULL DEFAULT 5,
                hold_partial INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'PENDING',
                pid INTEGER,
                pgid INTEGER,
                log_path TEXT NOT NULL,
                exit_file TEXT NOT NULL,
                exit_code INTEGER,
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT
            );
            """
        )
        conn.commit()
        return conn

    def submit_job(
        self,
        *,
        name: str,
        command_mode: str,
        command_value: Any,
        command_display: str,
        cwd: str,
        env_map: dict[str, str],
        num_gpus: int,
        fixed_gpus: list[int] | None,
        after_ids: list[int],
        max_mem_mib: int,
        max_util: int,
        hold_partial: bool,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    name, command_mode, command_json, command_display, cwd, env_json,
                    num_gpus, fixed_gpus, after_ids, max_mem_mib, max_util, hold_partial,
                    status, log_path, exit_file, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', '', '', 'queued', ?)
                """,
                (
                    name,
                    command_mode,
                    json.dumps(command_value, ensure_ascii=False),
                    command_display,
                    cwd,
                    json.dumps(env_map, ensure_ascii=False),
                    num_gpus,
                    format_gpu_csv(fixed_gpus) if fixed_gpus else None,
                    json.dumps(after_ids),
                    max_mem_mib,
                    max_util,
                    1 if hold_partial else 0,
                    utc_now(),
                ),
            )
            job_id = int(cur.lastrowid)
            log_path = str(self.logs_dir / f"job-{job_id}.log")
            exit_file = str(self.meta_dir / f"job-{job_id}.exit.json")
            conn.execute(
                "UPDATE jobs SET log_path = ?, exit_file = ? WHERE id = ?",
                (log_path, exit_file, job_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return row_to_job_dict(row)

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return row_to_job_dict(row) if row else None

    def list_jobs(self, include_all: bool = False, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if include_all:
                rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status IN ('PENDING', 'RUNNING')
                    UNION ALL
                    SELECT * FROM (
                        SELECT * FROM jobs
                        WHERE status NOT IN ('PENDING', 'RUNNING')
                        ORDER BY id DESC LIMIT 10
                    )
                    ORDER BY id ASC
                    """
                ).fetchall()
            return [row_to_job_dict(r) for r in rows]

    def is_daemon_running(self) -> tuple[bool, dict[str, Any] | None]:
        self.ensure_dirs()
        info = read_json_safe(self.daemon_info_path)
        try:
            fd = os.open(str(self.daemon_lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        except OSError:
            return False, info
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Lock acquired -> no daemon is holding it
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False, info
        except BlockingIOError:
            return True, info
        finally:
            os.close(fd)


def row_to_job_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "status": row["status"],
        "num_gpus": row["num_gpus"],
        "fixed_gpus": parse_gpu_csv(row["fixed_gpus"]),
        "allocated_gpus": parse_gpu_csv(row["allocated_gpus"]),
        "after_ids": json.loads(row["after_ids"]),
        "max_mem_mib": row["max_mem_mib"],
        "max_util": row["max_util"],
        "hold_partial": bool(row["hold_partial"]),
        "command_mode": row["command_mode"],
        "command": row["command_display"],
        "cwd": row["cwd"],
        "pid": row["pid"],
        "pgid": row["pgid"],
        "log_path": row["log_path"],
        "exit_file": row["exit_file"],
        "exit_code": row["exit_code"],
        "note": row["note"] or "",
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def snapshot_env(extra_env: list[str]) -> dict[str, str]:
    env_map: dict[str, str] = {}
    for key in ENV_SNAPSHOT_KEYS:
        if key in os.environ:
            env_map[key] = os.environ[key]
    for item in extra_env:
        if "=" not in item:
            raise ValueError(f"Invalid --env '{item}'; expected KEY=VALUE")
        k, v = item.split("=", 1)
        env_map[k] = v
    return env_map


def find_guard_script() -> Path | None:
    candidate = Path(__file__).resolve().parent.parent / "resourceKeeper" / "gpu_vram_guard.py"
    return candidate if candidate.exists() else None


class GuardManager:
    """Optional partial-hold manager reusing resourceKeeper/gpu_vram_guard.py on GPUs 4,5,6,7 only."""

    def __init__(self, store: StateStore, guard_python: str | None, guard_vram_mib: int) -> None:
        self.store = store
        self.guard_python = guard_python
        self.guard_vram_mib = guard_vram_mib
        self.guard_script = find_guard_script()
        self.procs: dict[int, subprocess.Popen[Any]] = {}

    def enabled(self) -> bool:
        return bool(self.guard_python and self.guard_script and self.guard_vram_mib > 0)

    def active_guard_pid(self, gpu: int) -> int | None:
        proc = self.procs.get(gpu)
        if proc is not None and proc.poll() is None:
            return proc.pid
        return None

    def ensure_guard(self, gpu: int) -> bool:
        if gpu not in ALLOWED_GPU_SET or not self.enabled():
            return False
        if self.active_guard_pid(gpu) is not None:
            return True
        state_file = self.store.guards_dir / f"gpu-{gpu}.json"
        env = os.environ.copy()
        env["CUDA_VISIBLE_DEVICES"] = str(gpu)
        cmd = [
            str(self.guard_python),
            str(self.guard_script),
            "--gpu",
            str(gpu),
            "--mib",
            str(self.guard_vram_mib),
            "--state-file",
            str(state_file),
        ]
        log_f = open(self.store.guards_dir / f"gpu-{gpu}.log", "ab")
        proc = subprocess.Popen(cmd, env=env, stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
        log_f.close()
        self.procs[gpu] = proc
        return True

    def release_gpu(self, gpu: int, timeout_sec: float = 15.0) -> None:
        proc = self.procs.pop(gpu, None)
        if proc is None:
            return
        guard_pid = proc.pid
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
        # Wait briefly for CUDA driver teardown so the launched job does not hit OOM
        deadline = time.monotonic() + min(10.0, timeout_sec)
        while time.monotonic() < deadline:
            try:
                snaps = query_allowed_gpus(timeout_sec=5.0)
            except Exception:
                break
            snap = snaps.get(gpu)
            if snap is None or guard_pid not in snap.compute_pids:
                break
            time.sleep(0.3)

    def release_all(self) -> None:
        for gpu in list(self.procs):
            self.release_gpu(gpu)


class SchedulerDaemon:
    def __init__(
        self,
        store: StateStore,
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        stable_polls: int = DEFAULT_STABLE_POLLS,
        guard_python: str | None = None,
        guard_vram_mib: int = 40960,
        query_fn: Any = query_allowed_gpus,
    ) -> None:
        self.store = store
        self.poll_interval = poll_interval
        self.stable_polls = max(1, stable_polls)
        self.query_fn = query_fn
        self.guards = GuardManager(store, guard_python, guard_vram_mib)
        self.job_gpu_streaks: dict[tuple[int, int], int] = {}
        self.child_procs: dict[int, subprocess.Popen[Any]] = {}
        self.stop_requested = False

    def reconcile_running_jobs(self) -> dict[int, int]:
        """Update finished RUNNING jobs and return {gpu_id: running_job_id}."""
        for jid, proc in list(self.child_procs.items()):
            if proc.poll() is not None:
                self.child_procs.pop(jid, None)
        allocated_map: dict[int, int] = {}
        with self.store.connect() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE status = 'RUNNING' ORDER BY id ASC").fetchall()
            for row in rows:
                job_id = row["id"]
                exit_file = Path(row["exit_file"])
                exit_info = read_json_safe(exit_file)
                if exit_info is not None and "exit_code" in exit_info:
                    rc = int(exit_info["exit_code"])
                    status = "DONE" if rc == 0 else "FAILED"
                    finished_at = str(exit_info.get("finished_at") or utc_now())
                    conn.execute(
                        "UPDATE jobs SET status = ?, exit_code = ?, finished_at = ?, note = ? WHERE id = ?",
                        (status, rc, finished_at, f"exited with code {rc}", job_id),
                    )
                    continue
                if not pid_alive(row["pid"]):
                    conn.execute(
                        "UPDATE jobs SET status = 'FAILED', exit_code = -1, finished_at = ?, note = ? WHERE id = ?",
                        (utc_now(), "process exited without exit record", job_id),
                    )
                    continue
                for g in parse_gpu_csv(row["allocated_gpus"]):
                    allocated_map[g] = job_id
            conn.commit()
        return allocated_map

    def resolve_dependencies(self) -> None:
        """Mark PENDING jobs whose --after dependency failed/cancelled/skipped as SKIPPED."""
        with self.store.connect() as conn:
            rows = conn.execute("SELECT id, after_ids FROM jobs WHERE status = 'PENDING' ORDER BY id ASC").fetchall()
            for row in rows:
                after_ids = json.loads(row["after_ids"])
                if not after_ids:
                    continue
                placeholders = ",".join("?" for _ in after_ids)
                dep_rows = conn.execute(
                    f"SELECT id, status FROM jobs WHERE id IN ({placeholders})", after_ids
                ).fetchall()
                dep_status = {r["id"]: r["status"] for r in dep_rows}
                for dep_id in after_ids:
                    st = dep_status.get(dep_id)
                    if st in ("FAILED", "CANCELLED", "SKIPPED"):
                        conn.execute(
                            "UPDATE jobs SET status = 'SKIPPED', finished_at = ?, note = ? WHERE id = ?",
                            (utc_now(), f"dependency job {dep_id} ended with {st}", row["id"]),
                        )
                        break
            conn.commit()

    def _deps_satisfied(self, conn: sqlite3.Connection, after_ids: list[int]) -> tuple[bool, str]:
        if not after_ids:
            return True, ""
        placeholders = ",".join("?" for _ in after_ids)
        dep_rows = conn.execute(f"SELECT id, status FROM jobs WHERE id IN ({placeholders})", after_ids).fetchall()
        dep_status = {r["id"]: r["status"] for r in dep_rows}
        waiting_on = [str(d) for d in after_ids if dep_status.get(d) != "DONE"]
        if waiting_on:
            return False, f"waiting on job(s): {','.join(waiting_on)}"
        return True, ""

    def _launch_job(self, conn: sqlite3.Connection, row: sqlite3.Row, gpus: list[int]) -> None:
        # Final safety assertion: NEVER touch anything outside ALLOWED_GPU_SET.
        for g in gpus:
            if g not in ALLOWED_GPU_SET:
                raise RuntimeError(f"Refusing to allocate forbidden GPU {g}")

        # Release any partial guards on the chosen GPUs before launching the job.
        for g in gpus:
            if self.guards.active_guard_pid(g) is not None:
                self.guards.release_gpu(g)

        job_id = row["id"]
        alloc_csv = format_gpu_csv(gpus)
        script_path = str(Path(__file__).resolve())
        wrapper_cmd = [
            sys.executable,
            script_path,
            "--state-dir",
            str(self.store.state_dir),
            "_exec",
            str(job_id),
            alloc_csv,
        ]
        log_path = Path(row["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "ab") as log_f:
            header = (
                f"[{utc_now()}] [gpu_grab] launching job {job_id} ({row['name']}) "
                f"on CUDA_VISIBLE_DEVICES={alloc_csv} cwd={row['cwd']}\n"
                f"[{utc_now()}] [gpu_grab] command: {row['command_display']}\n"
            )
            log_f.write(header.encode("utf-8"))
            log_f.flush()
            proc = subprocess.Popen(
                wrapper_cmd,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        self.child_procs[job_id] = proc
        pgid = os.getpgid(proc.pid)
        conn.execute(
            """
            UPDATE jobs
            SET status = 'RUNNING', allocated_gpus = ?, pid = ?, pgid = ?,
                started_at = ?, note = ?
            WHERE id = ?
            """,
            (alloc_csv, proc.pid, pgid, utc_now(), f"running on GPUs {alloc_csv}", job_id),
        )
        # Clear streaks for allocated GPUs and launched job
        for key in list(self.job_gpu_streaks):
            if key[0] == job_id or key[1] in gpus:
                self.job_gpu_streaks.pop(key, None)

    def tick(self) -> dict[str, Any]:
        allocated_map = self.reconcile_running_jobs()
        self.resolve_dependencies()

        try:
            snapshots = self.query_fn()
        except Exception as exc:
            return {"ok": False, "error": f"nvidia-smi query failed: {exc}"}

        launched: list[int] = []
        desired_guard_gpus: set[int] = set()
        active_pending_ids: set[int] = set()

        with self.store.connect() as conn:
            pending = conn.execute("SELECT * FROM jobs WHERE status = 'PENDING' ORDER BY id ASC").fetchall()
            for row in pending:
                job_id = row["id"]
                active_pending_ids.add(job_id)
                after_ids = json.loads(row["after_ids"])
                deps_ok, dep_note = self._deps_satisfied(conn, after_ids)
                if not deps_ok:
                    conn.execute("UPDATE jobs SET note = ? WHERE id = ?", (dep_note, job_id))
                    continue

                fixed = parse_gpu_csv(row["fixed_gpus"])
                needed = int(row["num_gpus"])
                max_mem = int(row["max_mem_mib"])
                max_util = int(row["max_util"])
                candidates = fixed if fixed else list(ALLOWED_GPUS)

                eligible: list[int] = []
                for g in candidates:
                    key = (job_id, g)
                    if g in allocated_map or g in desired_guard_gpus or g not in snapshots:
                        self.job_gpu_streaks[key] = 0
                        continue
                    gpid = self.guards.active_guard_pid(g)
                    snap = snapshots[g]
                    if is_gpu_free_for_job(snap, max_mem, max_util, guard_pid=gpid):
                        self.job_gpu_streaks[key] = self.job_gpu_streaks.get(key, 0) + 1
                    else:
                        self.job_gpu_streaks[key] = 0
                    if self.job_gpu_streaks[key] >= self.stable_polls:
                        eligible.append(g)

                chosen: list[int] | None = None
                if fixed:
                    if len(eligible) == len(fixed):
                        chosen = sorted(fixed)
                else:
                    if len(eligible) >= needed:
                        chosen = sorted(eligible)[:needed]

                if chosen is not None:
                    self._launch_job(conn, row, chosen)
                    for g in chosen:
                        allocated_map[g] = job_id
                    launched.append(job_id)
                else:
                    if row["hold_partial"] and self.guards.enabled() and len(eligible) > 0:
                        desired_guard_gpus.update(eligible)
                    conn.execute(
                        "UPDATE jobs SET note = ? WHERE id = ?",
                        (f"waiting: {len(eligible)}/{needed} ready in {format_gpu_csv(candidates)}", job_id),
                    )
            conn.commit()

        # Prune streaks for jobs that are no longer pending
        for key in list(self.job_gpu_streaks):
            if key[0] not in active_pending_ids:
                self.job_gpu_streaks.pop(key, None)

        # Manage optional partial-hold guards
        for g in list(self.guards.procs):
            if g not in desired_guard_gpus or g in allocated_map:
                self.guards.release_gpu(g)
        for g in sorted(desired_guard_gpus):
            if g not in allocated_map:
                self.guards.ensure_guard(g)

        return {"ok": True, "launched": launched, "allocated": allocated_map}

    def run_forever(self) -> int:
        self.store.ensure_dirs()
        lock_fd = os.open(str(self.store.daemon_lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock_fd)
            return 0

        def _handle_stop(_signum: int, _frame: Any) -> None:
            self.stop_requested = True

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        started_at = utc_now()
        try:
            while not self.stop_requested:
                tick_res = self.tick()
                atomic_write_json(
                    self.store.daemon_info_path,
                    {
                        "pid": os.getpid(),
                        "allowed_gpus": list(ALLOWED_GPUS),
                        "poll_interval": self.poll_interval,
                        "stable_polls": self.stable_polls,
                        "started_at": started_at,
                        "last_tick_at": utc_now(),
                        "last_tick_ok": tick_res.get("ok", False),
                        "last_error": tick_res.get("error"),
                    },
                )
                # Sleep in small increments so SIGTERM responds quickly
                deadline = time.monotonic() + self.poll_interval
                while not self.stop_requested and time.monotonic() < deadline:
                    time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
        finally:
            self.guards.release_all()
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        return 0


def ensure_daemon_started(
    store: StateStore,
    *,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    stable_polls: int = DEFAULT_STABLE_POLLS,
    guard_python: str | None = None,
    guard_vram_mib: int = 40960,
) -> bool:
    running, _ = store.is_daemon_running()
    if running:
        return True
    store.ensure_dirs()
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--state-dir",
        str(store.state_dir),
        "daemon",
        "run",
        "--interval",
        str(poll_interval),
        "--stable-polls",
        str(stable_polls),
    ]
    if guard_python:
        cmd.extend(["--guard-python", guard_python, "--guard-vram-mib", str(guard_vram_mib)])
    with open(store.daemon_log_path, "ab") as log_f:
        subprocess.Popen(
            cmd,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    # Wait briefly for lock acquisition
    for _ in range(30):
        running, _ = store.is_daemon_running()
        if running:
            return True
        time.sleep(0.1)
    return False


def run_exec_wrapper(store: StateStore, job_id: int, alloc_csv: str) -> int:
    """Internal wrapper executed in its own process group to run the job and record exit status."""
    gpus = parse_allowed_gpus(alloc_csv)
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        print(f"[gpu_grab] job {job_id} not found", file=sys.stderr)
        return 127

    command_mode = row["command_mode"]
    command_value = json.loads(row["command_json"])
    env_overrides = json.loads(row["env_json"])
    cwd = row["cwd"]
    exit_file = Path(row["exit_file"])

    env = os.environ.copy()
    env.update(env_overrides)
    env["CUDA_VISIBLE_DEVICES"] = format_gpu_csv(gpus)
    env["GPU_GRAB_JOB_ID"] = str(job_id)
    env["GPU_GRAB_GPUS"] = format_gpu_csv(gpus)

    child: subprocess.Popen[Any] | None = None

    def _forward_sig(signum: int, _frame: Any) -> None:
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signum)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGTERM, _forward_sig)
    signal.signal(signal.SIGINT, _forward_sig)

    rc = 1
    try:
        if command_mode == "shell":
            child = subprocess.Popen(["/bin/bash", "-lc", str(command_value)], cwd=cwd, env=env)
        else:
            child = subprocess.Popen(list(command_value), cwd=cwd, env=env)
        rc = child.wait()
    except Exception as exc:
        print(f"[gpu_grab] failed to execute job {job_id}: {exc}", file=sys.stderr)
        rc = 126
    finally:
        atomic_write_json(
            exit_file,
            {
                "job_id": job_id,
                "exit_code": rc,
                "allocated_gpus": gpus,
                "finished_at": utc_now(),
            },
        )
        print(f"[{utc_now()}] [gpu_grab] job {job_id} finished with exit_code={rc}", flush=True)
    return rc


def cmd_submit(args: argparse.Namespace, store: StateStore) -> int:
    fixed_gpus: list[int] | None = None
    if args.gpus:
        fixed_gpus = parse_allowed_gpus(args.gpus)
        num_gpus = len(fixed_gpus)
        if args.num_gpus is not None and args.num_gpus != num_gpus:
            raise ValueError("--num-gpus conflicts with the number of GPUs in --gpus")
    else:
        num_gpus = validate_num_gpus(args.num_gpus if args.num_gpus is not None else 1)

    trailing = list(args.command or [])
    if trailing and trailing[0] == "--":
        trailing = trailing[1:]
    if args.cmd and trailing:
        raise ValueError("Specify either --cmd or trailing command arguments, not both")
    if args.cmd:
        command_mode = "shell"
        command_value: Any = args.cmd
        command_display = args.cmd
    elif trailing:
        command_mode = "argv"
        command_value = trailing
        command_display = shlex.join(trailing)
    else:
        raise ValueError("Missing command. Use `-- <command...>` or `--cmd '<shell command>'`")

    name = args.name or (trailing[0] if trailing else args.cmd.split()[0])[:48]
    cwd = str(Path(args.cwd or os.getcwd()).expanduser().resolve())
    env_map = snapshot_env(args.env or [])
    after_ids = [int(x) for x in (args.after or [])]
    for dep_id in after_ids:
        if store.get_job(dep_id) is None:
            raise ValueError(f"--after job #{dep_id} does not exist")

    job = store.submit_job(
        name=name,
        command_mode=command_mode,
        command_value=command_value,
        command_display=command_display,
        cwd=cwd,
        env_map=env_map,
        num_gpus=num_gpus,
        fixed_gpus=fixed_gpus,
        after_ids=after_ids,
        max_mem_mib=args.max_mem_mib,
        max_util=args.max_util,
        hold_partial=args.hold_partial,
    )

    daemon_running = False
    if not args.no_daemon:
        daemon_running = ensure_daemon_started(
            store,
            poll_interval=args.interval,
            stable_polls=args.stable_polls,
            guard_python=args.guard_python,
            guard_vram_mib=args.guard_vram_mib,
        )

    if args.wait:
        return cmd_wait(argparse.Namespace(job_id=job["id"], timeout=None, json=args.json), store)

    payload = {"job": job, "daemon_running": daemon_running, "allowed_gpus": list(ALLOWED_GPUS)}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        req = f"gpus={format_gpu_csv(fixed_gpus)}" if fixed_gpus else f"num_gpus={num_gpus} (pool {ALLOWED_GPU_CSV})"
        print(f"Submitted job #{job['id']} ({job['name']}) [{req}] -> status={job['status']}")
        print(f"  log:    {job['log_path']}")
        print(f"  daemon: {'running' if daemon_running else 'not started (--no-daemon)'}")
    return 0


def cmd_status(args: argparse.Namespace, store: StateStore) -> int:
    daemon_running, daemon_info = store.is_daemon_running()
    jobs = store.list_jobs(include_all=args.all, limit=args.limit)
    allocated_map: dict[int, int] = {}
    for j in jobs:
        if j["status"] == "RUNNING":
            for g in j["allocated_gpus"]:
                allocated_map[g] = j["id"]

    gpu_error: str | None = None
    gpus_out: list[dict[str, Any]] = []
    try:
        snaps = query_allowed_gpus()
        for g in ALLOWED_GPUS:
            if g in snaps:
                gpus_out.append(snaps[g].to_dict(allocated_job_id=allocated_map.get(g)))
    except Exception as exc:
        gpu_error = str(exc)

    payload = {
        "allowed_gpus": list(ALLOWED_GPUS),
        "state_dir": str(store.state_dir),
        "daemon": {"running": daemon_running, "info": daemon_info},
        "gpus": gpus_out,
        "gpu_error": gpu_error,
        "jobs": jobs,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"gpu-grab status (allowed GPUs: {ALLOWED_GPU_CSV}; GPUs 0-3 untouched)")
    print(f"Daemon: {'RUNNING' if daemon_running else 'STOPPED'}" + (f" (pid={daemon_info.get('pid')})" if daemon_running and daemon_info else ""))
    print("\nGPUs (4-7):")
    if gpu_error:
        print(f"  [error querying nvidia-smi: {gpu_error}]")
    else:
        for g in gpus_out:
            tag = "IDLE" if g["idle"] else (f"JOB#{g['allocated_job_id']}" if g["allocated_job_id"] else "BUSY")
            pids = ",".join(str(p) for p in g["compute_pids"]) or "none"
            print(
                f"  GPU {g['index']}: {tag:<6} mem={g['mem_used_mib']:>5}/{g['mem_total_mib']} MiB "
                f"util={g['util_percent']:>3}% pids={pids}"
            )
    print("\nJobs:")
    if not jobs:
        print("  (none)")
    else:
        for j in jobs:
            gpu_str = format_gpu_csv(j["allocated_gpus"]) or (
                format_gpu_csv(j["fixed_gpus"]) if j["fixed_gpus"] else f"any {j['num_gpus']}"
            )
            rc_str = f" rc={j['exit_code']}" if j["exit_code"] is not None else ""
            print(f"  #{j['id']:<3} {j['status']:<9} gpus={gpu_str:<7} {j['name']} | {j['note']}{rc_str}")
    return 0


def cmd_logs(args: argparse.Namespace, store: StateStore) -> int:
    job = store.get_job(args.job_id)
    if job is None:
        print(f"Job #{args.job_id} not found", file=sys.stderr)
        return 1
    log_path = Path(job["log_path"])
    if not log_path.exists():
        print(f"(log not created yet; job #{args.job_id} status={job['status']})")
        return 0
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-args.lines :]:
        print(line)
    if args.follow:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(0, os.SEEK_END)
            while True:
                chunk = f.readline()
                if chunk:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
                else:
                    cur = store.get_job(args.job_id)
                    if cur and cur["status"] in TERMINAL_STATUSES:
                        break
                    time.sleep(0.5)
    return 0


def cmd_wait(args: argparse.Namespace, store: StateStore) -> int:
    deadline = time.monotonic() + args.timeout if args.timeout is not None else None
    while True:
        job = store.get_job(args.job_id)
        if job is None:
            print(f"Job #{args.job_id} not found", file=sys.stderr)
            return 1
        if job["status"] in TERMINAL_STATUSES:
            if args.json:
                print(json.dumps(job, ensure_ascii=False, indent=2))
            else:
                print(f"Job #{job['id']} ({job['name']}) finished: status={job['status']} exit_code={job['exit_code']}")
            if job["status"] == "DONE":
                return 0
            return int(job["exit_code"]) if isinstance(job["exit_code"], int) and job["exit_code"] != 0 else 1
        if deadline is not None and time.monotonic() >= deadline:
            if args.json:
                print(json.dumps({"timeout": True, "job": job}, ensure_ascii=False, indent=2))
            else:
                print(f"Timed out waiting for job #{args.job_id} (status={job['status']})", file=sys.stderr)
            return 124
        time.sleep(1.0)


def cmd_cancel(args: argparse.Namespace, store: StateStore) -> int:
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (args.job_id,)).fetchone()
        if row is None:
            print(f"Job #{args.job_id} not found", file=sys.stderr)
            return 1
        status = row["status"]
        if status == "PENDING":
            conn.execute(
                "UPDATE jobs SET status = 'CANCELLED', finished_at = ?, note = 'cancelled by user' WHERE id = ?",
                (utc_now(), args.job_id),
            )
            conn.commit()
        elif status == "RUNNING":
            if not args.kill:
                print(
                    f"Job #{args.job_id} is RUNNING (pid={row['pid']}). Pass --kill to terminate its own process group.",
                    file=sys.stderr,
                )
                return 2
            pgid = row["pgid"]
            if pgid and pgid > 0:
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and pid_alive(row["pid"]):
                    time.sleep(0.2)
                if pid_alive(row["pid"]):
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            conn.execute(
                "UPDATE jobs SET status = 'CANCELLED', finished_at = ?, note = 'killed by user' WHERE id = ?",
                (utc_now(), args.job_id),
            )
            conn.commit()
        else:
            print(f"Job #{args.job_id} is already terminal ({status})", file=sys.stderr)
            return 0
        updated = row_to_job_dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (args.job_id,)).fetchone())

    if args.json:
        print(json.dumps(updated, ensure_ascii=False, indent=2))
    else:
        print(f"Cancelled job #{updated['id']} ({updated['name']}) -> status={updated['status']}")
    return 0


def cmd_daemon(args: argparse.Namespace, store: StateStore) -> int:
    action = args.daemon_action
    if action == "run":
        daemon = SchedulerDaemon(
            store,
            poll_interval=args.interval,
            stable_polls=args.stable_polls,
            guard_python=args.guard_python,
            guard_vram_mib=args.guard_vram_mib,
        )
        return daemon.run_forever()
    if action == "start":
        ok = ensure_daemon_started(
            store,
            poll_interval=args.interval,
            stable_polls=args.stable_polls,
            guard_python=args.guard_python,
            guard_vram_mib=args.guard_vram_mib,
        )
        running, info = store.is_daemon_running()
        if args.json:
            print(json.dumps({"running": running, "info": info}, ensure_ascii=False, indent=2))
        else:
            print(f"Daemon {'running' if ok else 'failed to start'}")
        return 0 if ok else 1
    if action == "stop":
        running, info = store.is_daemon_running()
        if not running or not info or not info.get("pid"):
            print("Daemon is not running")
            return 0
        pid = int(info["pid"])
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        for _ in range(30):
            r, _ = store.is_daemon_running()
            if not r:
                break
            time.sleep(0.2)
        print(f"Stopped daemon (pid={pid})")
        return 0
    if action == "status":
        running, info = store.is_daemon_running()
        if args.json:
            print(json.dumps({"running": running, "info": info}, ensure_ascii=False, indent=2))
        else:
            print(f"Daemon: {'RUNNING' if running else 'STOPPED'} {info or ''}")
        return 0
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gpu-grab",
        description="Simple, reliable, agent-friendly GPU queue restricted strictly to GPUs 4,5,6,7.",
    )
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="State directory (default: ~/.local/state/gpu_grabber)")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # submit
    p_sub = sub.add_parser("submit", help="Queue a command and auto-start daemon (GPUs 4,5,6,7 only)")
    p_sub.add_argument("-n", "--num-gpus", type=int, default=None, help="Number of GPUs to grab dynamically from 4,5,6,7 (default: 1)")
    p_sub.add_argument("--gpus", type=str, default=None, help="Fixed physical GPU list, subset of 4,5,6,7 (e.g. 4,5)")
    p_sub.add_argument("--name", type=str, default=None, help="Short job name")
    p_sub.add_argument("--cwd", type=str, default=None, help="Working directory (default: current dir)")
    p_sub.add_argument("--after", type=int, action="append", default=[], help="Wait for earlier job id to succeed (repeatable)")
    p_sub.add_argument("--env", type=str, action="append", default=[], help="Extra KEY=VAL env var (repeatable)")
    p_sub.add_argument("--cmd", type=str, default=None, help="Shell command string to run via bash -lc")
    p_sub.add_argument("--max-mem-mib", type=int, default=DEFAULT_MAX_MEM_MIB, help="Idle memory threshold in MiB (default: 1000)")
    p_sub.add_argument("--max-util", type=int, default=DEFAULT_MAX_UTIL, help="Idle utilization threshold in %% (default: 5)")
    p_sub.add_argument("--hold-partial", action="store_true", help="Optional: hold already-free GPUs in 4-7 while waiting for multi-GPU job")
    p_sub.add_argument("--guard-python", type=str, default=None, help="Python executable with torch for --hold-partial")
    p_sub.add_argument("--guard-vram-mib", type=int, default=40960, help="VRAM MiB per GPU when --hold-partial is active")
    p_sub.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL, help="Daemon poll interval seconds (default: 5)")
    p_sub.add_argument("--stable-polls", type=int, default=DEFAULT_STABLE_POLLS, help="Consecutive free polls required before launch (default: 2)")
    p_sub.add_argument("--wait", action="store_true", help="Block until job finishes and return its exit code")
    p_sub.add_argument("--no-daemon", action="store_true", help="Do not auto-start daemon")
    p_sub.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_sub.add_argument("command", nargs=argparse.REMAINDER, help="Command after `--`, e.g. -- python train.py")

    # status
    p_st = sub.add_parser("status", help="Show GPU 4-7 availability and job queue")
    p_st.add_argument("--all", action="store_true", help="Include older finished jobs")
    p_st.add_argument("--limit", type=int, default=30, help="Max jobs when --all is set")
    p_st.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    # logs
    p_log = sub.add_parser("logs", help="Show job output log")
    p_log.add_argument("job_id", type=int)
    p_log.add_argument("-n", "--lines", type=int, default=80, help="Tail N lines (default: 80)")
    p_log.add_argument("-f", "--follow", action="store_true", help="Follow log until job finishes")

    # wait
    p_wait = sub.add_parser("wait", help="Wait for a job to finish and exit with its return code")
    p_wait.add_argument("job_id", type=int)
    p_wait.add_argument("--timeout", type=float, default=None, help="Optional timeout in seconds")
    p_wait.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    # cancel
    p_can = sub.add_parser("cancel", help="Cancel a queued job (or --kill your own running job)")
    p_can.add_argument("job_id", type=int)
    p_can.add_argument("--kill", action="store_true", help="Terminate own RUNNING job's process group")
    p_can.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    # daemon
    p_d = sub.add_parser("daemon", help="Manage background scheduler daemon")
    p_d.add_argument("daemon_action", choices=["start", "stop", "run", "status"])
    p_d.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL)
    p_d.add_argument("--stable-polls", type=int, default=DEFAULT_STABLE_POLLS)
    p_d.add_argument("--guard-python", type=str, default=None)
    p_d.add_argument("--guard-vram-mib", type=int, default=40960)
    p_d.add_argument("--json", action="store_true")

    # internal _exec
    p_ex = sub.add_parser("_exec", help=argparse.SUPPRESS)
    p_ex.add_argument("job_id", type=int)
    p_ex.add_argument("alloc_csv", type=str)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    store = StateStore(args.state_dir)
    try:
        if args.subcommand == "submit":
            return cmd_submit(args, store)
        if args.subcommand == "status":
            return cmd_status(args, store)
        if args.subcommand == "logs":
            return cmd_logs(args, store)
        if args.subcommand == "wait":
            return cmd_wait(args, store)
        if args.subcommand == "cancel":
            return cmd_cancel(args, store)
        if args.subcommand == "daemon":
            return cmd_daemon(args, store)
        if args.subcommand == "_exec":
            return run_exec_wrapper(store, args.job_id, args.alloc_csv)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
