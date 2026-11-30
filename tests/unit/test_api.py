from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from api import workers
from api.api import SALES_ORDER_AUTOMATION, create_app
from api.jobs import JobStore


PROJECT_ROOT = Path(__file__).resolve().parents[2]
PAYLOAD = json.loads(
    (PROJECT_ROOT / "data" / "data.json").read_text(encoding="utf-8")
)


def make_client(tmp_path):
    store = JobStore(tmp_path / "runs.sqlite3")
    app = create_app(job_store=store)
    return TestClient(app), store



def test_health_reports_worker_presence(tmp_path):
    client, store = make_client(tmp_path)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "desktop_worker_online": False,
    }
    store.heartbeat("test-worker")
    assert client.get("/health").json()["desktop_worker_online"] is True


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
    assert status_response.status_code == 200
    assert status_response.json()["run_id"] == accepted["run_id"]


def test_each_submission_creates_a_distinct_run_without_a_key(tmp_path):
    client, _ = make_client(tmp_path)

    first = client.post("/api/v1/sales-orders", json=PAYLOAD)
    second = client.post("/api/v1/sales-orders", json=PAYLOAD)

    assert first.status_code == second.status_code == 202
    assert first.json()["run_id"] != second.json()["run_id"]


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
    assert "--from-screen" in commands[0]
    values_path = commands[0][commands[0].index("--values") + 1]
    assert not Path(values_path).exists()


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
