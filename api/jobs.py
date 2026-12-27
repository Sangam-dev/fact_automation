"""SQLite-backed job storage for API-triggered desktop automations."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.config import project_root


SUBMISSION_COOLDOWN_SECONDS = 10
FACT_AUTOMATION_03 = "fact_automation_03"
REVIEW_REQUIRED_STATUSES = frozenset({"blocked", "stopped", "needs_review"})


TERMINAL_STATUSES = {
    "succeeded",
    "failed",
    "blocked",
    "stopped",
    "needs_review",
}


class IdempotencyConflict(ValueError):
    """An idempotency key was reused for a different request body."""


class SubmissionCooldown(ValueError):
    """A valid submission arrived during the request cooldown."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, retry_after)
        super().__init__(f"try again in {self.retry_after} second(s)")


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    automation_id: str
    status: str
    created_at: str
    updated_at: str
    started_at: str | None
    finished_at: str | None
    exit_code: int | None
    message: str
    log_path: str | None
    order_id: str | None
    save_started_at: str | None
    save_confirmed_at: str | None


@dataclass(frozen=True)
class ClaimedRun:
    record: RunRecord
    payload_json: str


class JobStore:
    """Persist submitted values and job lifecycle in a local SQLite database."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else project_root() / "data" / "api_runs.sqlite3"
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA foreign_keys = ON")
        if not self._initialized:
            try:
                with connection:
                    self._initialize(connection)
            except BaseException:
                connection.close()
                raise
            self._initialized = True
        return connection

    @staticmethod
    def _initialize(connection: sqlite3.Connection) -> None:
        connection.executescript(
            """
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS automation_runs (
                run_id TEXT PRIMARY KEY,
                automation_id TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT,
                payload_sha256 TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                exit_code INTEGER,
                message TEXT NOT NULL,
                log_path TEXT
            );
            CREATE INDEX IF NOT EXISTS automation_runs_status_created
                ON automation_runs(status, created_at);
            CREATE TABLE IF NOT EXISTS sales_orders (
                order_id TEXT PRIMARY KEY NOT NULL,
                latest_run_id TEXT NOT NULL UNIQUE REFERENCES automation_runs(run_id)
            );
            CREATE TABLE IF NOT EXISTS api_worker_heartbeats (
                worker_id TEXT PRIMARY KEY,
                last_seen TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS api_queue_control (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                paused INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT ''
            );
            INSERT OR IGNORE INTO api_queue_control (singleton, paused, reason)
                VALUES (1, 0, '');
            """
        )
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(automation_runs)")}
        if "order_id" not in columns:
            connection.execute(
                """ALTER TABLE automation_runs ADD COLUMN order_id TEXT
                   REFERENCES sales_orders(order_id) DEFERRABLE INITIALLY DEFERRED"""
            )
        if "save_started_at" not in columns:
            connection.execute("ALTER TABLE automation_runs ADD COLUMN save_started_at TEXT")
        if "save_confirmed_at" not in columns:
            connection.execute("ALTER TABLE automation_runs ADD COLUMN save_confirmed_at TEXT")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS automation_runs_order_id ON automation_runs(order_id)"
        )

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat(timespec="microseconds")

    @staticmethod
    def _record(row: sqlite3.Row) -> RunRecord:
        return RunRecord(
            run_id=row["run_id"],
            automation_id=row["automation_id"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            exit_code=row["exit_code"],
            message=row["message"],
            log_path=row["log_path"],
            order_id=row["order_id"],
            save_started_at=row["save_started_at"],
            save_confirmed_at=row["save_confirmed_at"],
        )

    @staticmethod
    def _serialize(payload: dict[str, Any]) -> tuple[str, str]:
        payload_json = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return payload_json, hashlib.sha256(payload_json.encode("utf-8")).hexdigest()

    def _insert_run(
        self,
        connection: sqlite3.Connection,
        automation_id: str,
        payload_json: str,
        payload_hash: str,
        *,
        idempotency_key: str,
        order_id: str | None = None,
    ) -> RunRecord:
        run_id = str(uuid.uuid4())
        now = self._now()
        connection.execute(
            """INSERT INTO automation_runs (
                   run_id, automation_id, status, payload_json, payload_sha256,
                   idempotency_key, order_id, created_at, updated_at, message
               ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id, automation_id, payload_json, payload_hash, idempotency_key,
                order_id, now, now, "Waiting for the desktop automation worker.",
            ),
        )
        row = connection.execute(
            "SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return self._record(row)

    def create_run(
        self,
        automation_id: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> tuple[RunRecord, bool]:
        """Create a legacy queued job, applying the per-workflow cooldown."""
        payload_json, payload_hash = self._serialize(payload)
        with self._session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            latest = connection.execute(
                """SELECT created_at FROM automation_runs WHERE automation_id = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (automation_id,),
            ).fetchone()
            if latest is not None:
                latest_dt = datetime.fromisoformat(latest["created_at"])
                elapsed = (datetime.fromisoformat(self._now()) - latest_dt).total_seconds()
                remaining = SUBMISSION_COOLDOWN_SECONDS - elapsed
                if remaining > 0:
                    raise SubmissionCooldown(math.ceil(remaining))

            existing = connection.execute(
                "SELECT * FROM automation_runs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing["payload_sha256"] != payload_hash:
                    raise IdempotencyConflict(
                        "Idempotency-Key was already used with a different payload"
                    )
                return self._record(existing), False

            return self._insert_run(
                connection, automation_id, payload_json, payload_hash,
                idempotency_key=idempotency_key,
            ), True

    @staticmethod
    def _latest_order_run_row(
        connection: sqlite3.Connection, order_id: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            """SELECT run.* FROM sales_orders AS orders
               JOIN automation_runs AS run ON run.run_id = orders.latest_run_id
               WHERE orders.order_id = ?""",
            (order_id,),
        ).fetchone()

    def submit_order(
        self,
        order_id: str,
        payload: dict[str, Any],
        *,
        review_confirmed: bool = False,
    ) -> RunRecord:
        """Return the current attempt or atomically queue an authorized new one."""
        payload_json, payload_hash = self._serialize(payload)
        with self._session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            latest = self._latest_order_run_row(connection, order_id)
            if latest is not None:
                if latest["payload_sha256"] != payload_hash:
                    raise IdempotencyConflict(
                        "This order ID was already used with a different payload."
                    )
                can_retry = latest["status"] == "failed" or (
                    latest["status"] in REVIEW_REQUIRED_STATUSES and review_confirmed
                )
                if not can_retry:
                    return self._record(latest)

            record = self._insert_run(
                connection, FACT_AUTOMATION_03, payload_json, payload_hash,
                idempotency_key=str(uuid.uuid4()), order_id=order_id,
            )
            connection.execute(
                """INSERT INTO sales_orders (order_id, latest_run_id) VALUES (?, ?)
                   ON CONFLICT(order_id) DO UPDATE SET latest_run_id = excluded.latest_run_id""",
                (order_id, record.run_id),
            )
            return record

    def get_latest_order_run(self, order_id: str) -> RunRecord | None:
        with self._session() as connection:
            row = self._latest_order_run_row(connection, order_id)
        return self._record(row) if row is not None else None

    def get_run(self, run_id: str) -> RunRecord | None:
        with self._session() as connection:
            row = connection.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return self._record(row) if row is not None else None

    def queue_state(self) -> tuple[bool, str]:
        """Return whether queue processing is paused and the operator-facing reason."""
        with self._session() as connection:
            row = connection.execute(
                "SELECT paused, reason FROM api_queue_control WHERE singleton = 1"
            ).fetchone()
        return (bool(row["paused"]), str(row["reason"] or ""))

    def pause_queue(self, reason: str) -> None:
        """Persist a queue pause so a worker restart cannot resume jobs silently."""
        with self._session() as connection:
            self._pause(connection, reason)

    @staticmethod
    def _pause(connection: sqlite3.Connection, reason: str) -> None:
        connection.execute(
            "UPDATE api_queue_control SET paused = 1, reason = ? WHERE singleton = 1",
            (reason.strip() or "Queue paused for operator review.",),
        )

    def resume_queue(self) -> None:
        """Resume queue processing after the operator recovery check passes."""
        with self._session() as connection:
            connection.execute(
                "UPDATE api_queue_control SET paused = 0, reason = '' WHERE singleton = 1"
            )

    def claim_next(self) -> ClaimedRun | None:
        """Atomically claim one queued job unless the queue is paused."""
        now = self._now()
        with self._session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            queue_state = connection.execute(
                "SELECT paused FROM api_queue_control WHERE singleton = 1"
            ).fetchone()
            if queue_state is not None and queue_state["paused"]:
                return None
            row = connection.execute(
                """SELECT * FROM automation_runs
                   WHERE status = 'queued'
                   ORDER BY created_at, run_id
                   LIMIT 1"""
            ).fetchone()
            if row is None:
                return None
            updated = connection.execute(
                """UPDATE automation_runs
                   SET status = 'running', started_at = ?, updated_at = ?,
                       message = 'Automation is running.'
                   WHERE run_id = ? AND status = 'queued'""",
                (now, now, row["run_id"]),
            )
            if updated.rowcount != 1:
                return None
            claimed = connection.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?", (row["run_id"],)
            ).fetchone()
            return ClaimedRun(self._record(claimed), claimed["payload_json"])

    def record_save_milestone(self, run_id: str, *, confirmed: bool = False) -> None:
        """Write a save milestone only while this posting attempt owns the run."""
        if confirmed:
            statement = """UPDATE automation_runs
                           SET save_confirmed_at = COALESCE(save_confirmed_at, ?), updated_at = ?
                           WHERE run_id = ? AND automation_id = ? AND status = 'running'
                             AND save_started_at IS NOT NULL"""
        else:
            statement = """UPDATE automation_runs SET save_started_at = ?, updated_at = ?
                           WHERE run_id = ? AND automation_id = ? AND status = 'running'
                             AND save_started_at IS NULL"""
        now = self._now()
        with self._session() as connection:
            result = connection.execute(statement, (now, now, run_id, FACT_AUTOMATION_03))
            if result.rowcount != 1:
                raise RuntimeError("The active posting attempt could not record its save milestone.")

    def complete_run(
        self,
        run_id: str,
        *,
        status: str,
        exit_code: int | None,
        message: str,
        log_path: str | None,
    ) -> None:
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"not a terminal run status: {status}")
        now = self._now()
        with self._session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            record = connection.execute(
                "SELECT * FROM automation_runs WHERE run_id = ? AND status = 'running'",
                (run_id,),
            ).fetchone()
            if record is None:
                return

            pause_reason = ""
            if record["automation_id"] == FACT_AUTOMATION_03:
                if record["save_confirmed_at"]:
                    if status != "succeeded" or exit_code != 0:
                        pause_reason = f"Job {run_id} posted. Inspect FACT before resuming the queue."
                        message = "FACT opened the expected print window. Desktop cleanup needs review."
                    else:
                        message = "FACT opened the expected print window after Save & Close."
                    status = "succeeded"
                elif record["save_started_at"] or status == "succeeded":
                    status = "needs_review"
                    message = "Save & Close could not be confirmed. Check FACT before retrying."

            connection.execute(
                """UPDATE automation_runs
                   SET status = ?, payload_json = NULL, updated_at = ?,
                       finished_at = ?, exit_code = ?, message = ?, log_path = ?
                   WHERE run_id = ? AND status = 'running'""",
                (status, now, now, exit_code, message, log_path, run_id),
            )
            if status != "succeeded":
                pause_reason = f"Job {run_id} ended as {status}. Inspect FACT before resuming the queue."
            if pause_reason:
                self._pause(connection, pause_reason)

    def mark_interrupted_runs_for_review(self) -> int:
        """Never automatically replay a job left running by a worker crash."""
        now = self._now()
        with self._session() as connection:
            result = connection.execute(
                """UPDATE automation_runs
                   SET status = CASE WHEN save_confirmed_at IS NOT NULL
                                     THEN 'succeeded' ELSE 'needs_review' END,
                       payload_json = NULL, updated_at = ?, finished_at = ?,
                       message = CASE WHEN save_confirmed_at IS NOT NULL
                                      THEN 'FACT opened the expected print window. Desktop cleanup needs review.'
                                      ELSE 'Worker stopped during this run. Check FACT before retrying.' END
                   WHERE status = 'running'""",
                (now, now),
            )
            if result.rowcount:
                self._pause(
                    connection, "A worker interruption needs review before queued jobs can continue."
                )
            return result.rowcount

    def heartbeat(self, worker_id: str) -> None:
        now = self._now()
        with self._session() as connection:
            connection.execute(
                """INSERT INTO api_worker_heartbeats (worker_id, last_seen)
                   VALUES (?, ?)
                   ON CONFLICT(worker_id) DO UPDATE SET last_seen = excluded.last_seen""",
                (worker_id, now),
            )

    def clear_heartbeat(self, worker_id: str) -> None:
        with self._session() as connection:
            connection.execute(
                "DELETE FROM api_worker_heartbeats WHERE worker_id = ?",
                (worker_id,),
            )

    def worker_is_online(self, *, max_age_seconds: int = 15) -> bool:
        with self._session() as connection:
            row = connection.execute(
                "SELECT MAX(last_seen) AS last_seen FROM api_worker_heartbeats"
            ).fetchone()
        if row is None or row["last_seen"] is None:
            return False
        try:
            last_seen = datetime.fromisoformat(row["last_seen"])
        except ValueError:
            return False
        age = (datetime.now(UTC) - last_seen).total_seconds()
        return 0 <= age <= max_age_seconds


__all__ = [
    "FACT_AUTOMATION_03",
    "REVIEW_REQUIRED_STATUSES",
    "TERMINAL_STATUSES",
    "ClaimedRun",
    "IdempotencyConflict",
    "JobStore",
    "RunRecord",
]
