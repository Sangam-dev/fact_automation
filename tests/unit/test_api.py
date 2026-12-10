from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from api import workers
from api.api import FACT_AUTOMATION_03, SALES_ORDER_AUTOMATION, create_app
from api.jobs import JobStore
from api.schemas import Data_model


PROJECT_ROOT = Path(__file__).resolve().parents[2]
PAYLOAD = json.loads(
    (PROJECT_ROOT / "data" / "data.json").read_text(encoding="utf-8")
)


def make_client(tmp_path):
    store = JobStore(tmp_path / "runs.sqlite3")
    app = create_app(job_store=store, api_key="test-key")
    return TestClient(app, headers={"X-API-Key": "test-key"}), store



def test_health_reports_worker_presence(tmp_path):
    client, store = make_client(tmp_path)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "desktop_worker_online": False,
        "queue_paused": False,
        "queue_pause_reason": None,
    }
    store.heartbeat("test-worker")
    assert client.get("/health").json()["desktop_worker_online"] is True
    store.pause_queue("manual recovery")
    health = client.get("/health").json()
    assert health["queue_paused"] is True
    assert health["queue_pause_reason"] == "manual recovery"


def test_document_class_defaults_from_plant_when_omitted():
    for plant, expected in (
        ("BHAIRAHAWA PLANT", "F"),
        ("BHAIRAHAWA", "F"),
        ("SUNWOL PLANT", "S"),
        ("SUNWOL", "S"),
    ):
        payload = json.loads(json.dumps(PAYLOAD))
        payload["header"].pop("document_class")
        payload["plant"] = plant

        parsed = Data_model.model_validate(payload)

        assert parsed.header.document_class == expected
        assert parsed.model_dump(mode="json")["header"]["document_class"] == expected


def test_explicit_document_class_is_preserved():
    payload = json.loads(json.dumps(PAYLOAD))
    payload["header"]["document_class"] = "CUSTOM"
    payload["plant"] = "SUNWOL"

    parsed = Data_model.model_validate(payload)

    assert parsed.header.document_class == "CUSTOM"


def test_sales_order_is_validated_and_queued(tmp_path):
    client, store = make_client(tmp_path)

    response = client.post("/api/v1/sales-orders", json=PAYLOAD)

    assert response.status_code == 202
    accepted = response.json()
    assert accepted["automation_id"] == SALES_ORDER_AUTOMATION
    assert accepted["status"] == "queued"
    record = store.get_run(accepted["run_id"])
    assert record is not None
    assert record.status == "queued"

    status_response = client.get(f"/api/v1/runs/{accepted['run_id']}")
    assert status_response.status_code == 202
    assert status_response.json()["status"] == "queued"
    assert status_response.json()["run_id"] == accepted["run_id"]


def test_fact_automation_03_sales_order_is_validated_and_queued(tmp_path):
    client, store = make_client(tmp_path)

    response = client.post(
        "/api/v1/sales-orders/fact-automation-03", json=PAYLOAD
    )

    assert response.status_code == 202
    accepted = response.json()
    assert accepted["automation_id"] == FACT_AUTOMATION_03
    assert accepted["status"] == "queued"
    record = store.get_run(accepted["run_id"])
    assert record is not None
    assert record.automation_id == FACT_AUTOMATION_03


def test_status_returns_200_only_after_successful_completion(tmp_path):
    client, store = make_client(tmp_path)
    record, _ = store.create_run(SALES_ORDER_AUTOMATION, PAYLOAD, "status-success")
    assert store.claim_next() is not None
    store.complete_run(
        record.run_id,
        status="succeeded",
        exit_code=0,
        message="All declared workflow steps completed.",
        log_path=None,
    )

    response = client.get(f"/api/v1/runs/{record.run_id}")

    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"
    assert response.json()["message"] == "All declared workflow steps completed."


def test_status_uses_non_success_http_code_for_terminal_failure(tmp_path):
    client, store = make_client(tmp_path)
    record, _ = store.create_run(SALES_ORDER_AUTOMATION, PAYLOAD, "status-blocked")
    assert store.claim_next() is not None
    store.complete_run(
        record.run_id,
        status="blocked",
        exit_code=2,
        message="Automation was blocked.",
        log_path=None,
    )

    response = client.get(f"/api/v1/runs/{record.run_id}")

    assert response.status_code == 409
    assert response.json()["status"] == "blocked"


def test_submission_cooldown_rejects_requests_until_10_seconds_pass(
    tmp_path, monkeypatch
):
    now = [datetime(2026, 11, 30, tzinfo=UTC)]
    monkeypatch.setattr(
        JobStore,
        "_now",
        staticmethod(lambda: now[0].isoformat(timespec="microseconds")),
    )
    client, store = make_client(tmp_path)

    first = client.post("/api/v1/sales-orders", json=PAYLOAD)
    immediate_retry = client.post("/api/v1/sales-orders", json=PAYLOAD)
    now[0] += timedelta(seconds=9)
    early_retry = client.post("/api/v1/sales-orders", json=PAYLOAD)

    assert first.status_code == 202
    assert immediate_retry.status_code == 429
    assert immediate_retry.headers["retry-after"] == "10"
    assert early_retry.status_code == 429
    assert early_retry.headers["retry-after"] == "1"
    with store._session() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM automation_runs"
        ).fetchone()[0] == 1

    now[0] += timedelta(seconds=1)
    after_cooldown = client.post("/api/v1/sales-orders", json=PAYLOAD)
    assert after_cooldown.status_code == 202
    assert after_cooldown.json()["run_id"] != first.json()["run_id"]


def test_openapi_does_not_require_an_idempotency_header(tmp_path):
    client, _ = make_client(tmp_path)

    operation = client.get("/openapi.json").json()["paths"][
        "/api/v1/sales-orders"
    ]["post"]

    assert not any(
        parameter.get("in") == "header"
        for parameter in operation.get("parameters", [])
    )



def test_invalid_payload_is_rejected_before_queueing(tmp_path):
    client, store = make_client(tmp_path)
    invalid = {**PAYLOAD, "unexpected": "not allowed"}

    response = client.post("/api/v1/sales-orders", json=invalid)

    assert response.status_code == 422
    assert not store.db_path.exists()


def test_unused_header_fields_are_rejected(tmp_path):
    client, store = make_client(tmp_path)

    for field in ("proforma_no", "customer_order_no", "salesman_code"):
        invalid = {
            **PAYLOAD,
            "header": {**PAYLOAD["header"], field: "not-used"},
        }
        response = client.post("/api/v1/sales-orders", json=invalid)
        assert response.status_code == 422

    assert not store.db_path.exists()


def test_worker_claim_and_completion_clear_queued_payload(tmp_path):
    store = JobStore(tmp_path / "runs.sqlite3")
    record, created = store.create_run(
        SALES_ORDER_AUTOMATION, PAYLOAD, "event-worker"
    )
    assert created

    claimed = store.claim_next()
    assert claimed is not None
    assert claimed.record.run_id == record.run_id
    assert claimed.record.status == "running"
    assert '"customer_code":"CE-1008"' in claimed.payload_json

    store.complete_run(
        record.run_id,
        status="succeeded",
        exit_code=0,
        message="completed",
        log_path=None,
    )
    assert store.claim_next() is None
    completed = store.get_run(record.run_id)
    assert completed is not None
    assert completed.status == "succeeded"


def test_worker_launches_registered_cli_and_records_confirmed_save(
    tmp_path, monkeypatch
):
    store = JobStore(tmp_path / "runs.sqlite3")
    record, _ = store.create_run(SALES_ORDER_AUTOMATION, PAYLOAD, "event-execute")
    claimed = store.claim_next()
    assert claimed is not None
    commands = []

    class FinishedProcess:
        returncode = 0

        def poll(self):
            return self.returncode

    def fake_popen(command, **kwargs):
        commands.append(command)
        kwargs["stdout"].write("Outcome: saved (fact_automation_01)\\n")
        return FinishedProcess()

    monkeypatch.setattr(workers, "project_root", lambda: tmp_path)
    monkeypatch.setattr(workers.subprocess, "Popen", fake_popen)

    workers._execute_run(claimed, store, "test-worker")

    completed = store.get_run(record.run_id)
    assert completed is not None
    assert completed.status == "succeeded"
    assert commands[0][2:5] == ["automation", "run", SALES_ORDER_AUTOMATION]
    assert "--restart" in commands[0]
    assert "--from-screen" in commands[0]
    values_path = commands[0][commands[0].index("--values") + 1]
    assert not Path(values_path).exists()


def test_worker_launches_fact_automation_03(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "runs.sqlite3")
    record, _ = store.create_run(FACT_AUTOMATION_03, PAYLOAD, "event-execute-03")
    claimed = store.claim_next()
    assert claimed is not None
    commands = []

    class FinishedProcess:
        returncode = 0

        def poll(self):
            return self.returncode

    def fake_popen(command, **kwargs):
        commands.append(command)
        kwargs["stdout"].write("Outcome: completed (fact_automation_03)\\n")
        return FinishedProcess()

    monkeypatch.setattr(workers, "project_root", lambda: tmp_path)
    monkeypatch.setattr(workers.subprocess, "Popen", fake_popen)

    workers._execute_run(claimed, store, "test-worker")

    completed = store.get_run(record.run_id)
    assert completed is not None
    assert completed.status == "succeeded"
    assert commands[0][2:5] == ["automation", "run", FACT_AUTOMATION_03]
    assert "--restart" in commands[0]
    assert "--from-screen" in commands[0]


def test_worker_marks_step_driven_completion_as_succeeded(tmp_path):
    log_path = tmp_path / "runner.log"
    log_path.write_text(
        "Outcome: completed (fact_automation_01)\\n", encoding="utf-8"
    )

    run_status, message = workers._result_status(0, log_path)

    assert run_status == "succeeded"
    assert "steps completed" in message
    assert "not verified" in message


def test_worker_marks_unconfirmed_save_for_review(tmp_path):
    log_path = tmp_path / "runner.log"
    log_path.write_text(
        "Outcome: unconfirmed (fact_automation_01)\\n", encoding="utf-8"
    )

    run_status, _ = workers._result_status(1, log_path)

    assert run_status == "needs_review"


def test_interrupted_job_is_marked_for_review_not_requeued(tmp_path):
    store = JobStore(tmp_path / "runs.sqlite3")
    record, _ = store.create_run(SALES_ORDER_AUTOMATION, PAYLOAD, "event-crash")
    assert store.claim_next() is not None

    assert store.mark_interrupted_runs_for_review() == 1
    recovered = store.get_run(record.run_id)
    assert recovered is not None
    assert recovered.status == "needs_review"
    assert store.claim_next() is None


def test_option_3_requires_recovery_check_before_resuming(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "runs.sqlite3")
    store.pause_queue("stopped run")
    choices = iter(("3", ""))
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(choices))
    monkeypatch.setattr(
        workers,
        "check_live_recovery_state",
        lambda: (True, "FACT is at a clean recovery screen."),
    )

    assert workers._wait_for_queue_resume(store)
    assert store.queue_state() == (False, "")


def test_failed_recovery_check_keeps_queue_paused(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "runs.sqlite3")
    store.pause_queue("stopped run")
    choices = iter(("3", "", "2"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(choices))
    monkeypatch.setattr(
        workers,
        "check_live_recovery_state",
        lambda: (False, "05_add is still open."),
    )

    assert not workers._wait_for_queue_resume(store)
    assert store.queue_state() == (True, "stopped run")
