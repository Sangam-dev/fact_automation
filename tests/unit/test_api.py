from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import workers
from api.api import FACT_AUTOMATION_03, SALES_ORDER_AUTOMATION, create_app
from api.jobs import JobStore
from api.schemas import Data_model


POSTING_URL = "/api/v1/sales-orders/fact-automation-03"
ORDER_HEADERS = {"X-Idempotency-Key": "ORDER-123"}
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


def test_fact_automation_03_sales_order_is_validated_and_queued(tmp_path):
    client, store = make_client(tmp_path)

    response = client.post(
        POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS
    )

    assert response.status_code == 202
    accepted = response.json()
    assert accepted["automation_id"] == FACT_AUTOMATION_03
    assert accepted["status"] == "queued"
    record = store.get_run(accepted["run_id"])
    assert record is not None
    assert record.automation_id == FACT_AUTOMATION_03
    assert record.order_id == ORDER_HEADERS["X-Idempotency-Key"]


def test_sales_order_status_follows_the_latest_attempt(tmp_path):
    client, store = make_client(tmp_path)
    url = "/api/v1/sales-orders/status"
    order_id = "WEB/ORDER+123#4"
    params = {"order_id": order_id}
    headers = {"X-Idempotency-Key": order_id}

    assert client.get(url, params=params, headers={"X-API-Key": "wrong-key"}).status_code == 401
    assert client.get(url, params=params).status_code == 404
    first = client.post(POSTING_URL, json=PAYLOAD, headers=headers)
    first_id = first.json()["run_id"]
    queued = client.get(url, params=params)
    assert queued.status_code == 202
    assert queued.json()["order_id"] == order_id
    assert queued.json()["run_id"] == first_id
    assert queued.json()["status"] == "queued"

    assert store.claim_next().record.run_id == first_id
    running = client.get(url, params=params)
    assert running.status_code == 202
    assert running.json()["status"] == "running"
    store.complete_run(first_id, status="failed", exit_code=1, message="Failed.", log_path=None)
    failed = client.get(url, params=params)
    assert failed.status_code == 409
    assert failed.json()["status"] == "failed"
    assert failed.json()["run_id"] == first_id
    assert client.get(url, params=params).json()["run_id"] == first_id

    retry = client.post(POSTING_URL, json=PAYLOAD, headers=headers)
    retry_id = retry.json()["run_id"]
    assert retry_id != first_id
    assert client.get(url, params=params).json()["run_id"] == retry_id
    store.resume_queue()
    assert store.claim_next().record.run_id == retry_id
    store.record_save_milestone(retry_id)
    store.record_save_milestone(retry_id, confirmed=True)
    store.complete_run(retry_id, status="succeeded", exit_code=0, message="Saved.", log_path=None)

    success = client.get(url, params=params)
    assert success.status_code == 200
    assert success.json()["status"] == "succeeded"
    assert success.json()["run_id"] == retry_id
    assert success.json()["save_confirmed_at"] is not None


def test_posting_order_id_is_required_and_deduplicates_without_a_cooldown(tmp_path):
    client, store = make_client(tmp_path)
    assert client.post(POSTING_URL, json=PAYLOAD).status_code == 422
    first = client.post(POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS)
    duplicate = client.post(POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS)
    second = client.post(POSTING_URL, json=PAYLOAD, headers={"X-Idempotency-Key": "ORDER-124"})

    assert first.status_code == duplicate.status_code == second.status_code == 202
    run_id = first.json()["run_id"]
    assert duplicate.json()["run_id"] == run_id
    assert second.json()["run_id"] != run_id

    claimed = store.claim_next()
    assert claimed.record.run_id == run_id
    running = client.post(POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS)
    assert running.status_code == 202
    assert running.json()["status"] == "running"
    assert running.json()["run_id"] == run_id

    store.record_save_milestone(run_id)
    store.record_save_milestone(run_id, confirmed=True)
    store.complete_run(run_id, status="succeeded", exit_code=0, message="", log_path=None)
    posted = client.post(POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS)
    assert posted.status_code == 200
    assert posted.json()["run_id"] == run_id

    changed = {**PAYLOAD, "deliveryAddress": "A different address"}
    conflict = client.post(POSTING_URL, json=changed, headers=ORDER_HEADERS)
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "order_id_conflict"


def test_posting_retry_looks_up_the_failed_run_by_order_id(tmp_path):
    client, store = make_client(tmp_path)
    first = client.post(POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS)
    failed_run_id = first.json()["run_id"]
    assert store.claim_next().record.run_id == failed_run_id
    store.complete_run(failed_run_id, status="failed", exit_code=1, message="", log_path=None)

    retry = client.post(POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS)

    assert retry.status_code == 202
    new_run_id = retry.json()["run_id"]
    assert new_run_id != failed_run_id
    assert retry.json()["queue_paused"]
    assert store.get_run(failed_run_id).status == "failed"
    assert store.get_run(new_run_id).order_id == ORDER_HEADERS["X-Idempotency-Key"]
    repeated = client.post(POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS)
    assert repeated.json()["run_id"] == new_run_id


def test_posting_openapi_lists_only_the_current_retry_headers(tmp_path):
    client, _ = make_client(tmp_path)
    parameters = client.get("/openapi.json").json()["paths"][POSTING_URL]["post"]["parameters"]
    headers = {parameter["name"]: parameter["required"] for parameter in parameters}

    assert headers == {"X-Idempotency-Key": True, "X-FACT-Review-Confirmed": False}


@pytest.mark.parametrize("outcome,save_started,expected_status", [
    ("blocked", False, "blocked"),
    ("stopped", False, "stopped"),
    ("failed", True, "needs_review"),
    ("stopped", True, "needs_review"),
])
def test_posting_retry_requires_review_confirmation_but_looks_up_the_run_id(
    tmp_path, outcome, save_started, expected_status
):
    client, store = make_client(tmp_path)
    run_id = client.post(POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS).json()["run_id"]
    store.claim_next()
    if save_started:
        store.record_save_milestone(run_id)
    store.complete_run(run_id, status=outcome, exit_code=1, message="Stopped", log_path=None)

    lookup = client.post(POSTING_URL, json=PAYLOAD, headers=ORDER_HEADERS)
    assert lookup.status_code == 409
    assert lookup.json()["detail"]["status"] == expected_status
    assert lookup.json()["detail"]["run_id"] == run_id
    assert lookup.json()["detail"]["queue_paused"]

    unconfirmed = client.post(
        POSTING_URL, json=PAYLOAD, headers={**ORDER_HEADERS, "X-FACT-Review-Confirmed": "false"}
    )
    assert unconfirmed.status_code == 409
    assert unconfirmed.json()["detail"]["code"] == "review_required"
    assert unconfirmed.json()["detail"]["run_id"] == run_id
    headers = {**ORDER_HEADERS, "X-FACT-Review-Confirmed": "true"}
    retry = client.post(POSTING_URL, json=PAYLOAD, headers=headers)

    assert retry.status_code == 202
    new_run_id = retry.json()["run_id"]
    assert new_run_id != run_id
    assert retry.json()["queue_paused"]
    assert store.claim_next() is None
    assert store.get_run(run_id).status == expected_status
    assert store.get_run(new_run_id).order_id == store.get_run(run_id).order_id

    repeated = client.post(POSTING_URL, json=PAYLOAD, headers=headers)
    assert repeated.json()["run_id"] == new_run_id
    store.resume_queue()
    assert store.claim_next().record.run_id == new_run_id


def test_concurrent_order_submissions_and_retries_create_one_attempt_each(tmp_path):
    path = tmp_path / "runs.sqlite3"
    store = JobStore(path)

    def submit(_):
        return JobStore(path).submit_order("ORDER-123", PAYLOAD).run_id

    with ThreadPoolExecutor(max_workers=6) as pool:
        first_runs = set(pool.map(submit, range(6)))
        assert len(first_runs) == 1
        first_run_id = first_runs.pop()
        assert store.claim_next().record.run_id == first_run_id
        store.complete_run(first_run_id, status="failed", exit_code=1, message="", log_path=None)
        retry_runs = set(pool.map(submit, range(6)))

    assert len(retry_runs) == 1
    retry_run_id = retry_runs.pop()
    assert retry_run_id != first_run_id
    with store._session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM automation_runs").fetchone()[0] == 2
        assert connection.execute(
            "SELECT latest_run_id FROM sales_orders WHERE order_id = 'ORDER-123'"
        ).fetchone()[0] == retry_run_id


@pytest.mark.parametrize("confirmed,crashed,expected", [
    (False, False, "needs_review"),
    (False, True, "needs_review"),
    (True, False, "succeeded"),
    (True, True, "succeeded"),
])
def test_post_save_failures_and_worker_restarts_use_durable_evidence(
    tmp_path, confirmed, crashed, expected
):
    path = tmp_path / "runs.sqlite3"
    store = JobStore(path)
    active = store.submit_order("ORDER-123", PAYLOAD)
    store.submit_order("ORDER-124", PAYLOAD)
    store.claim_next()
    store.record_save_milestone(active.run_id)
    if confirmed:
        store.record_save_milestone(active.run_id, confirmed=True)

    recovered = JobStore(path)
    if crashed:
        assert recovered.mark_interrupted_runs_for_review() == 1
    else:
        recovered.complete_run(
            active.run_id, status="failed", exit_code=1, message="Cleanup failed", log_path=None
        )

    assert recovered.get_run(active.run_id).status == expected
    assert recovered.queue_state()[0]
    assert recovered.claim_next() is None
    with pytest.raises(RuntimeError, match="save milestone"):
        store.record_save_milestone(active.run_id)


def test_run_id_status_route_has_been_removed(tmp_path):
    client, store = make_client(tmp_path)
    record, _ = store.create_run(SALES_ORDER_AUTOMATION, PAYLOAD, "status-success")

    assert client.get(f"/api/v1/runs/{record.run_id}").status_code == 404
    assert "/api/v1/runs/{run_id}" not in client.get("/openapi.json").json()["paths"]


def test_status_uses_non_success_http_code_for_terminal_failure(tmp_path):
    client, store = make_client(tmp_path)
    record = store.submit_order("ORDER-BLOCKED", PAYLOAD)
    assert store.claim_next() is not None
    store.complete_run(
        record.run_id,
        status="blocked",
        exit_code=2,
        message="Automation was blocked.",
        log_path=None,
    )

    response = client.get("/api/v1/sales-orders/status", params={"order_id": record.order_id})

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

        def wait(self):
            return self.returncode

    def fake_popen(command, **kwargs):
        commands.append(command)
        kwargs["stdout"].write("Outcome: saved (fact_automation_01)\n")
        return FinishedProcess()

    monkeypatch.setattr(workers, "project_root", lambda: tmp_path)
    monkeypatch.setattr(workers.subprocess, "Popen", fake_popen)

    workers._execute_run(claimed, store)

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
    record = store.submit_order("ORDER-123", PAYLOAD)
    claimed = store.claim_next()
    assert claimed is not None
    commands = []

    class FinishedProcess:
        returncode = 0

        def wait(self):
            return self.returncode

    def fake_popen(command, **kwargs):
        commands.append(command)
        runner_store = JobStore(command[-1])
        runner_store.record_save_milestone(command[-2])
        runner_store.record_save_milestone(command[-2], confirmed=True)
        kwargs["stdout"].write("Outcome: completed (fact_automation_03)\n")
        return FinishedProcess()

    monkeypatch.setattr(workers, "project_root", lambda: tmp_path)
    monkeypatch.setattr(workers.subprocess, "Popen", fake_popen)

    workers._execute_run(claimed, store)

    completed = store.get_run(record.run_id)
    assert completed is not None
    assert completed.status == "succeeded"
    assert commands[0][2:5] == ["automation", "run", FACT_AUTOMATION_03]
    assert commands[0][-3:] == ["--api-job", record.run_id, str(store.db_path.resolve())]
    assert completed.save_confirmed_at is not None
    assert store.queue_state() == (False, "")
    assert "--restart" in commands[0]
    assert "--from-screen" in commands[0]


def test_worker_marks_step_driven_completion_as_succeeded(tmp_path):
    log_path = tmp_path / "runner.log"
    log_path.write_text(
        "Outcome: completed (fact_automation_01)\n", encoding="utf-8"
    )

    run_status, message = workers._result_status(0, log_path)

    assert run_status == "succeeded"
    assert "steps completed" in message
    assert "not verified" in message


def test_posting_workflow_does_not_succeed_without_a_recorded_print_window(tmp_path):
    store = JobStore(tmp_path / "runs.sqlite3")
    record = store.submit_order("ORDER-123", PAYLOAD)
    assert store.claim_next() is not None
    log_path = tmp_path / "runner.log"
    log_path.write_text("Outcome: completed (fact_automation_03)\n", encoding="utf-8")
    status, message = workers._result_status(0, log_path, posting_workflow=True)
    store.complete_run(record.run_id, status=status, exit_code=0, message=message, log_path=None)

    completed = store.get_run(record.run_id)
    assert completed.status == "needs_review"
    assert store.queue_state()[0]
    assert workers._result_status(0, tmp_path / "missing.log", posting_workflow=True)[0] == "needs_review"
    assert workers._result_status(1, tmp_path / "missing.log", posting_workflow=True)[0] == "failed"


def test_worker_marks_unconfirmed_save_for_review(tmp_path):
    log_path = tmp_path / "runner.log"
    log_path.write_text(
        "Outcome: unconfirmed (fact_automation_01)\n", encoding="utf-8"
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
