"""FastAPI endpoints for triggering registered FACT automations."""

from __future__ import annotations

import hmac
import os
import uuid

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel

from core.config import load_env
from .jobs import JobStore, SubmissionCooldown
from .schemas import Data_model


SALES_ORDER_AUTOMATION = "fact_automation_01"
FACT_AUTOMATION_03 = "fact_automation_03"


class RunAccepted(BaseModel):
    run_id: str
    automation_id: str
    status: str
    created_at: str
    message: str


class RunStatus(BaseModel):
    run_id: str
    automation_id: str
    status: str
    created_at: str
    updated_at: str
    started_at: str | None = None
    finished_at: str | None = None
    exit_code: int | None = None
    message: str


def create_app(
    *, job_store: JobStore | None = None, api_key: str | None = None
) -> FastAPI:
    load_env()
    configured_api_key = (
        api_key if api_key is not None else os.getenv("FACT_API_KEY", "")
    ).strip()

    app = FastAPI(
        title="FACT Automation API",
        version="1.0.0",
        description="Queue validated data for registered FACT desktop automations.",
    )
    app.state.job_store = job_store or JobStore()

    api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

    def require_api_key(provided_key: str | None = Depends(api_key_header)) -> None:
        if not configured_api_key:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="API key authentication is not configured.",
            )
        if provided_key is None or not hmac.compare_digest(
            provided_key, configured_api_key
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing API key.",
            )

    @app.get("/health")
    def health(request: Request) -> dict[str, object]:
        store: JobStore = request.app.state.job_store
        queue_paused, pause_reason = store.queue_state()
        return {
            "status": "ok",
            "desktop_worker_online": store.worker_is_online(),
            "queue_paused": queue_paused,
            "queue_pause_reason": pause_reason or None,
        }

    def enqueue_sales_order(
        payload: Data_model, request: Request, automation_id: str
    ) -> RunAccepted:
        store: JobStore = request.app.state.job_store
        try:
            record, _created = store.create_run(
                automation_id,
                payload.model_dump(mode="json"),
                str(uuid.uuid4()),
            )
        except SubmissionCooldown as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    "A sales-order request was accepted too recently. "
                    f"Retry after {exc.retry_after} second(s)."
                ),
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc

        return RunAccepted(
            run_id=record.run_id,
            automation_id=record.automation_id,
            status=record.status,
            created_at=record.created_at,
            message=record.message,
        )

    @app.post(
        "/api/v1/sales-orders",
        response_model=RunAccepted,
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_api_key)],
        responses={
            401: {"description": "Missing or invalid API key."},
            429: {"description": "A request was accepted within the last 10 seconds."},
            503: {"description": "API key authentication is not configured."},
        },
    )
    def submit_sales_order(payload: Data_model, request: Request) -> RunAccepted:
        """Queue a sales order for fact_automation_01."""
        return enqueue_sales_order(payload, request, SALES_ORDER_AUTOMATION)

    @app.post(
        "/api/v1/sales-orders/fact-automation-03",
        response_model=RunAccepted,
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_api_key)],
        responses={
            401: {"description": "Missing or invalid API key."},
            429: {"description": "A request was accepted within the last 10 seconds."},
            503: {"description": "API key authentication is not configured."},
        },
    )
    def submit_sales_order_with_fact_automation_03(
        payload: Data_model, request: Request
    ) -> RunAccepted:
        """Queue a sales order for the fact_automation_03 workflow."""
        return enqueue_sales_order(payload, request, FACT_AUTOMATION_03)

    @app.get(
        "/api/v1/runs/{run_id}",
        response_model=RunStatus,
        dependencies=[Depends(require_api_key)],
        responses={
            202: {"description": "The automation is queued or running."},
            401: {"description": "Missing or invalid API key."},
            503: {"description": "API key authentication is not configured."},
            409: {"description": "The automation ended without success."},
        },
    )
    def get_run(run_id: str, request: Request, response: Response) -> RunStatus:
        store: JobStore = request.app.state.job_store
        record = store.get_run(run_id)
        if record is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Run not found."
            )
        if record.status in {"queued", "running"}:
            response.status_code = status.HTTP_202_ACCEPTED
        elif record.status != "succeeded":
            response.status_code = status.HTTP_409_CONFLICT
        return RunStatus(
            run_id=record.run_id,
            automation_id=record.automation_id,
            status=record.status,
            created_at=record.created_at,
            updated_at=record.updated_at,
            started_at=record.started_at,
            finished_at=record.finished_at,
            exit_code=record.exit_code,
            message=record.message,
        )

    return app


app = create_app()
