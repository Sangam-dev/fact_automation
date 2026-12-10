"""Single desktop-session worker for API-queued FACT automations.

Run from the project root in the logged-in Windows session with:
    python -m api.workers
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from core.config import project_root
from core.state.run_lock import RunLock, RunLockError

from .jobs import ClaimedRun, JobStore
from .recovery import check_live_recovery_state
from .schemas import Data_model


SALES_ORDER_AUTOMATION = "fact_automation_01"
FACT_AUTOMATION_03 = "fact_automation_03"
API_AUTOMATIONS = frozenset({SALES_ORDER_AUTOMATION, FACT_AUTOMATION_03})
_WORKER_LOCK = project_root() / "data" / "state" / "api-worker.lock"
_OUTCOME_PATTERN = re.compile(r"Outcome:\s+([a-z_]+)\s+\(")


def _result_status(exit_code: int, log_path: Path) -> tuple[str, str]:
    try:
        output = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        output = ""
    match = _OUTCOME_PATTERN.search(output)
    outcome = match.group(1) if match else ""

    if outcome == "saved" and exit_code == 0:
        return "succeeded", "Automation completed and FACT confirmed the save."
    if outcome == "completed" and exit_code == 0:
        return (
            "succeeded",
            "All declared workflow steps completed; the save was not verified.",
        )
    if outcome == "unconfirmed":
        return "needs_review", "Save result is unconfirmed. Check FACT before retrying."
    if outcome == "blocked":
        return "blocked", "Automation was blocked before completing. Review FACT and the local run log."
    if outcome == "stopped":
        return "stopped", "Automation was stopped. Review FACT before starting another run."
    if outcome == "failed":
        return "failed", "Automation failed. Review FACT and the local run log."
    if exit_code == 0:
        return "succeeded", "Automation process completed successfully."
    return "needs_review", "Automation ended without a clear result. Check FACT before retrying."


def _execute_run(claimed: ClaimedRun, store: JobStore, worker_id: str) -> None:
    record = claimed.record
    if record.automation_id not in API_AUTOMATIONS:
        store.complete_run(
            record.run_id,
            status="failed",
            exit_code=None,
            message="Worker rejected an automation that is not enabled by this API.",
            log_path=None,
        )
        return

    run_dir = project_root() / "data" / "api_runs" / record.run_id
    values_path = run_dir / "values.json"
    log_path = run_dir / "runner.log"
    process_started = False

    try:
        payload = Data_model.model_validate_json(claimed.payload_json)
        payload_data = payload.model_dump(mode="json")
        run_dir.mkdir(parents=True, exist_ok=True)
        values_path.write_text(
            json.dumps(payload_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # Each accepted API request is a fresh attempt. The website owns the
        # posted/success decision, so stale local progress must not suppress it.
        command = [
            sys.executable,
            str(project_root() / "cli.py"),
            "automation",
            "run",
            record.automation_id,
            "--values",
            str(values_path),
            "--restart",
            "--from-screen",
        ]
        with log_path.open("w", encoding="utf-8", errors="replace") as log_file:
            process = subprocess.Popen(
                command,
                cwd=project_root(),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            process_started = True
            while process.poll() is None:
                store.heartbeat(worker_id)
                time.sleep(1)
            exit_code = int(process.returncode or 0)

        result_status, message = _result_status(exit_code, log_path)
        store.complete_run(
            record.run_id,
            status=result_status,
            exit_code=exit_code,
            message=message,
            log_path=str(log_path),
        )
    except Exception as exc:  # noqa: BLE001 - record failures at the job boundary
        status = "needs_review" if process_started else "failed"
        message = (
            "Worker failed after starting the automation; check FACT before retrying."
            if process_started
            else f"Worker could not start the automation ({type(exc).__name__})."
        )
        store.complete_run(
            record.run_id,
            status=status,
            exit_code=None,
            message=message,
            log_path=str(log_path) if log_path.exists() else None,
        )
    finally:
        try:
            values_path.unlink(missing_ok=True)
        except OSError:
            pass


def _heartbeat_loop(
    store: JobStore, worker_id: str, stop: threading.Event
) -> None:
    while not stop.wait(5.0):
        try:
            store.heartbeat(worker_id)
        except Exception as exc:  # noqa: BLE001 - keep the operator-visible worker alive
            print(f"WARNING: worker heartbeat failed ({type(exc).__name__}).")


def _wait_for_queue_resume(store: JobStore) -> bool:
    """Wait for Option 3 and a clean FACT recovery check; never auto-resume."""
    while True:
        paused, reason = store.queue_state()
        if not paused:
            return True

        print("\nAPI automation queue is PAUSED.")
        if reason:
            print(f"Reason: {reason}")
        print("1. Recheck FACT without resuming")
        print("2. Exit worker and leave the queue paused")
        print("3. Resume the pending queue after the FACT safety check")
        try:
            choice = input("Select an option: ").strip()
        except EOFError:
            print("No interactive console; queue remains paused.")
            return False

        if choice == "2":
            print("Worker exiting; queued jobs remain paused.")
            return False
        if choice not in {"1", "3"}:
            print("Queue remains paused. Choose option 1, 2, or 3.")
            continue

        try:
            input(
                "Return FACT to 03_entry (or an earlier clean screen), "
                "then press Enter to verify: "
            )
        except EOFError:
            print("No interactive console; queue remains paused.")
            return False

        safe, detail = check_live_recovery_state()
        print(detail)
        if not safe:
            print("Queue remains paused. Correct FACT and retry the safety check.")
            continue
        if choice == "1":
            print("FACT is clear, but the queue remains paused. Choose option 3 to resume.")
            continue

        store.resume_queue()
        print("Queue resumed. The next pending job will run; stopped jobs are not retried.")
        return True


def run_worker(*, poll_interval: float = 1.0) -> int:
    """Poll for jobs and execute them one at a time in this desktop session."""
    store = JobStore()
    lock = RunLock(_WORKER_LOCK)
    try:
        lock.acquire(note="API automation worker")
    except RunLockError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    worker_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    heartbeat_stop = threading.Event()
    heartbeat_thread = threading.Thread(
        target=_heartbeat_loop,
        args=(store, worker_id, heartbeat_stop),
        name="api-worker-heartbeat",
        daemon=True,
    )
    heartbeat_thread.start()
    try:
        interrupted = store.mark_interrupted_runs_for_review()
        if interrupted:
            store.pause_queue(
                "A worker interruption needs review before queued jobs can continue."
            )
            print(
                f"Marked {interrupted} interrupted API run(s) for review; "
                "the queue is paused and they will not be retried automatically."
            )
        print("FACT API worker is online; waiting for sales-order jobs.")
        while True:
            store.heartbeat(worker_id)
            paused, _reason = store.queue_state()
            if paused:
                if not _wait_for_queue_resume(store):
                    return 0
                continue

            claimed = store.claim_next()
            if claimed is None:
                time.sleep(poll_interval)
                continue
            print(f"Running API job {claimed.record.run_id}.")
            _execute_run(claimed, store, worker_id)
            record = store.get_run(claimed.record.run_id)
            if record is not None:
                print(f"Job {record.run_id}: {record.status} ({record.message})")
                if record.status != "succeeded":
                    store.pause_queue(
                        f"Job {record.run_id} ended as {record.status}; "
                        "inspect FACT before resuming the queue."
                    )
                    print("The queue is paused. Pending jobs will not start automatically.")
    except KeyboardInterrupt:
        print("FACT API worker stopped; any queue pause remains persisted.")
        return 0
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=2.0)
        store.clear_heartbeat(worker_id)
        lock.release()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="seconds between queue checks (default: 1)",
    )
    args = parser.parse_args(argv)
    if args.poll_interval <= 0:
        parser.error("--poll-interval must be greater than zero")
    return run_worker(poll_interval=args.poll_interval)


if __name__ == "__main__":
    raise SystemExit(main())
