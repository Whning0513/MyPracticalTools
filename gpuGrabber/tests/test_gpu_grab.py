from __future__ import annotations

import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gpu_grab  # noqa: E402


def make_snaps(free_gpus: set[int]) -> dict[int, gpu_grab.GpuSnapshot]:
    snaps: dict[int, gpu_grab.GpuSnapshot] = {}
    for g in gpu_grab.ALLOWED_GPUS:
        if g in free_gpus:
            snaps[g] = gpu_grab.GpuSnapshot(
                index=g,
                uuid=f"GPU-000{g}",
                mem_used_mib=14,
                mem_free_mib=81000,
                mem_total_mib=81920,
                util_percent=0,
                compute_pids=(),
            )
        else:
            snaps[g] = gpu_grab.GpuSnapshot(
                index=g,
                uuid=f"GPU-000{g}",
                mem_used_mib=73000,
                mem_free_mib=8000,
                mem_total_mib=81920,
                util_percent=65,
                compute_pids=(99990 + g,),
            )
    return snaps


class TestGpuGrabber(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.store = gpu_grab.StateStore(self.state_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hard_allowlist_rejects_0123(self) -> None:
        for bad in ("0", "1", "2", "3", "0,4", "3,4,5,6", "8", "-1", "4,4"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                gpu_grab.parse_allowed_gpus(bad)
        self.assertEqual(gpu_grab.parse_allowed_gpus("7,4,6"), [4, 6, 7])
        for bad_n in (0, -1, 5):
            with self.assertRaises(ValueError):
                gpu_grab.validate_num_gpus(bad_n)

        # CLI level check
        err = io.StringIO()
        with redirect_stderr(err):
            rc = gpu_grab.main(["--state-dir", str(self.state_dir), "submit", "--gpus", "0,1", "--no-daemon", "--", "echo", "hi"])
        self.assertEqual(rc, 2)
        self.assertIn("forbidden", err.getvalue())

        # Nonexistent --after job id rejected
        err2 = io.StringIO()
        with redirect_stderr(err2):
            rc2 = gpu_grab.main(["--state-dir", str(self.state_dir), "submit", "-n", "1", "--after", "999", "--no-daemon", "--", "echo", "hi"])
        self.assertEqual(rc2, 2)
        self.assertIn("does not exist", err2.getvalue())

    def test_debounce_and_dynamic_allocation(self) -> None:
        out_file = Path(self.tmp.name) / "env_out.txt"
        out = io.StringIO()
        with redirect_stdout(out):
            rc = gpu_grab.main(
                [
                    "--state-dir",
                    str(self.state_dir),
                    "submit",
                    "-n",
                    "2",
                    "--name",
                    "dyn2",
                    "--no-daemon",
                    "--json",
                    "--cmd",
                    f"printf '%s|%s' \"$CUDA_VISIBLE_DEVICES\" \"$GPU_GRAB_GPUS\" > {out_file}",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        job_id = payload["job"]["id"]
        self.assertEqual(payload["allowed_gpus"], [4, 5, 6, 7])

        # Tick 1: GPUs 5,7 free -> streak=1 < stable_polls=2 -> still PENDING
        current_free = {5, 7}
        daemon = gpu_grab.SchedulerDaemon(self.store, stable_polls=2, query_fn=lambda: make_snaps(current_free))
        res1 = daemon.tick()
        self.assertEqual(res1["launched"], [])
        self.assertEqual(self.store.get_job(job_id)["status"], "PENDING")

        # Tick 2: GPU 5 becomes busy briefly -> streak resets for 5
        current_free = {7}
        daemon.tick()
        self.assertEqual(self.store.get_job(job_id)["status"], "PENDING")

        # Tick 3: 5,7 free -> 5 has streak 1, 7 has streak 3 -> still not enough
        current_free = {5, 7}
        daemon.tick()
        self.assertEqual(self.store.get_job(job_id)["status"], "PENDING")

        # Tick 4: 5,7 free -> both >= 2 -> launches on 5,7!
        res4 = daemon.tick()
        self.assertEqual(res4["launched"], [job_id])

        # Wait for wrapper to finish and reconcile
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            daemon.reconcile_running_jobs()
            job = self.store.get_job(job_id)
            if job["status"] in gpu_grab.TERMINAL_STATUSES:
                break
            time.sleep(0.1)

        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "DONE")
        self.assertEqual(job["exit_code"], 0)
        self.assertEqual(job["allocated_gpus"], [5, 7])
        self.assertEqual(out_file.read_text(encoding="utf-8"), "5,7|5,7")

    def test_disjoint_concurrent_jobs(self) -> None:
        self.store.submit_job(
            name="j1",
            command_mode="argv",
            command_value=[sys.executable, "-c", "import time; time.sleep(0.6)"],
            command_display="sleep 0.6",
            cwd=self.tmp.name,
            env_map={},
            num_gpus=1,
            fixed_gpus=None,
            after_ids=[],
            max_mem_mib=1000,
            max_util=5,
            hold_partial=False,
        )
        self.store.submit_job(
            name="j2",
            command_mode="argv",
            command_value=[sys.executable, "-c", "import time; time.sleep(0.6)"],
            command_display="sleep 0.6",
            cwd=self.tmp.name,
            env_map={},
            num_gpus=2,
            fixed_gpus=None,
            after_ids=[],
            max_mem_mib=1000,
            max_util=5,
            hold_partial=False,
        )
        daemon = gpu_grab.SchedulerDaemon(self.store, stable_polls=1, query_fn=lambda: make_snaps({4, 5, 6}))
        res = daemon.tick()
        self.assertEqual(res["launched"], [1, 2])
        j1 = self.store.get_job(1)
        j2 = self.store.get_job(2)
        self.assertEqual(j1["allocated_gpus"], [4])
        self.assertEqual(j2["allocated_gpus"], [5, 6])
        self.assertTrue(set(j1["allocated_gpus"]).isdisjoint(set(j2["allocated_gpus"])))

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            daemon.reconcile_running_jobs()
            if self.store.get_job(1)["status"] == "DONE" and self.store.get_job(2)["status"] == "DONE":
                break
            time.sleep(0.1)
        self.assertEqual(self.store.get_job(1)["status"], "DONE")
        self.assertEqual(self.store.get_job(2)["status"], "DONE")

    def test_after_dependency_skip_on_failure(self) -> None:
        j1 = self.store.submit_job(
            name="fail-first",
            command_mode="argv",
            command_value=[sys.executable, "-c", "raise SystemExit(7)"],
            command_display="exit 7",
            cwd=self.tmp.name,
            env_map={},
            num_gpus=1,
            fixed_gpus=[4],
            after_ids=[],
            max_mem_mib=1000,
            max_util=5,
            hold_partial=False,
        )
        j2 = self.store.submit_job(
            name="downstream",
            command_mode="argv",
            command_value=[sys.executable, "-c", "print('should not run')"],
            command_display="downstream",
            cwd=self.tmp.name,
            env_map={},
            num_gpus=1,
            fixed_gpus=[4],
            after_ids=[j1["id"]],
            max_mem_mib=1000,
            max_util=5,
            hold_partial=False,
        )
        daemon = gpu_grab.SchedulerDaemon(self.store, stable_polls=1, query_fn=lambda: make_snaps({4}))
        daemon.tick()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            daemon.tick()
            if self.store.get_job(j2["id"])["status"] == "SKIPPED":
                break
            time.sleep(0.1)
        self.assertEqual(self.store.get_job(j1["id"])["status"], "FAILED")
        self.assertEqual(self.store.get_job(j1["id"])["exit_code"], 7)
        self.assertEqual(self.store.get_job(j2["id"])["status"], "SKIPPED")

    def test_cancel_pending_and_kill_running(self) -> None:
        j1 = self.store.submit_job(
            name="long-run",
            command_mode="argv",
            command_value=[sys.executable, "-c", "import time; time.sleep(30)"],
            command_display="sleep 30",
            cwd=self.tmp.name,
            env_map={},
            num_gpus=1,
            fixed_gpus=[6],
            after_ids=[],
            max_mem_mib=1000,
            max_util=5,
            hold_partial=False,
        )
        j2 = self.store.submit_job(
            name="queued-only",
            command_mode="argv",
            command_value=[sys.executable, "-c", "print(1)"],
            command_display="print 1",
            cwd=self.tmp.name,
            env_map={},
            num_gpus=1,
            fixed_gpus=[7],
            after_ids=[],
            max_mem_mib=1000,
            max_util=5,
            hold_partial=False,
        )
        # Cancel pending j2
        out = io.StringIO()
        with redirect_stdout(out):
            rc = gpu_grab.main(["--state-dir", str(self.state_dir), "cancel", str(j2["id"]), "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "CANCELLED")

        # Launch j1 on GPU 6, then cancel --kill
        daemon = gpu_grab.SchedulerDaemon(self.store, stable_polls=1, query_fn=lambda: make_snaps({6}))
        daemon.tick()
        running = self.store.get_job(j1["id"])
        self.assertEqual(running["status"], "RUNNING")

        # Without --kill should refuse with rc=2
        err = io.StringIO()
        with redirect_stderr(err):
            rc_refuse = gpu_grab.main(["--state-dir", str(self.state_dir), "cancel", str(j1["id"])])
        self.assertEqual(rc_refuse, 2)

        # With --kill should terminate own job
        out2 = io.StringIO()
        with redirect_stdout(out2):
            rc_kill = gpu_grab.main(["--state-dir", str(self.state_dir), "cancel", str(j1["id"]), "--kill", "--json"])
        self.assertEqual(rc_kill, 0)
        self.assertEqual(json.loads(out2.getvalue())["status"], "CANCELLED")
        self.assertFalse(gpu_grab.pid_alive(running["pid"]))


if __name__ == "__main__":
    unittest.main()
