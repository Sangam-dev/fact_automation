# Sales-order automation endpoints

This API accepts a sales-order JSON payload, validates it with `Data_model`, and
queues it for either the registered `fact_automation_01` or `fact_automation_03`
workflow. The API does not
directly control the FACT window; a separate worker must be running in the
logged-in Windows desktop session.

## Install and start

From the repository root, install the dependencies in the same Python
environment used for FACT:

```powershell
python -m pip install -r requirements.txt
```

Start the desktop worker in one PowerShell window:

```powershell
python -m api.workers
```

Start the HTTP API in a second PowerShell window:

```powershell
python -m uvicorn api.api:app --host 127.0.0.1 --port 8000
```

The worker and API must use the same project folder and Python environment.
Keep the worker running in the interactive Windows session where FACT is
available. Only one worker should be started for this desktop.

Double-click `start_fact_tunnel.bat` to open the Windows dashboard. It starts the
API and desktop worker, then opens the ngrok tunnel when they are ready.
Configure ngrok once for the Windows account before using the launcher:

```powershell
ngrok config add-authtoken <your-ngrok-authtoken>
```

The dashboard has three live service consoles and one database panel. Each
console has Start and Stop controls. Use **Copy tunnel URL** to copy the public
HTTPS address. In the worker console, enter `3` and select **Send** for queue
recovery. Return FACT to `03_entry` when prompted, then send an empty line to
continue. The **Orders** and **Runs** tabs show the latest order mapping and
individual attempts from the same SQLite file. The database view is read-only.

Use **Stop all** to shut down the services. **Keep awake** keeps the display and
system awake while the dashboard is open. The worker still needs an unlocked,
interactive Windows session. To browse the database without starting services,
run `python -m api.dashboard --idle`.

All `/api/v1` endpoints require the `X-API-Key` header. Set a strong,
private `FACT_API_KEY` in the project-root `.env` file before starting the API;
for example, generate a value with:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Add the generated value to `.env` as `FACT_API_KEY=<generated-value>`. The API
loads this file on startup. If the key is missing, `/api/v1` endpoints return
`503` and cannot access the queue. Missing or incorrect request keys return
`401`. Keep `.env` private and do not commit or share the key.

`GET http://127.0.0.1:8000/health` remains public and reports whether the API
can see a live worker. Interactive API documentation is at
`http://127.0.0.1:8000/docs`.

## Submit a sales order

Use `POST /api/v1/sales-orders/fact-automation-03` to post a sales order.
Pass the website's stable order ID in `X-Idempotency-Key` each time you send
that order. The legacy `POST /api/v1/sales-orders` route still runs the fill-only
`fact_automation_01` workflow and has its own 10-second cooldown.

The payload follows the Pydantic model in `api/schemas.py`. The API derives
`header.document_class` when omitted: `F` for `BHAIRAHAWA PLANT` or
`BHAIRAHAWA`, and `S` for `SUNWOL PLANT` or `SUNWOL`. If supplied, an explicit
document class is preserved.

```powershell
$body = Get-Content -Raw data/data.json
$apiKey = "<your FACT_API_KEY>"
$orderId = "ORDER-123"
$headers = @{ "X-API-Key" = $apiKey; "X-Idempotency-Key" = $orderId }
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8000/api/v1/sales-orders/fact-automation-03 `
  -Headers $headers `
  -ContentType "application/json" `
  -Body $body
```

For a new, queued, or running attempt, the endpoint returns `202` with its
`run_id`. A previously successful order returns `200` with the same run.
Distinct orders can be submitted immediately. Reusing an order ID with a
different sales-order payload returns `409` with `detail.code = order_id_conflict`.
Poll `GET /api/v1/sales-orders/status?order_id=ORDER-123` using the same order
ID you sent in `X-Idempotency-Key`. The response includes the latest attempt's
`run_id`, status, and save timestamps. The order ID stays the same across
retries.

```powershell
$encodedOrderId = [Uri]::EscapeDataString($orderId)
Invoke-RestMethod -Method Get `
  -Uri "http://127.0.0.1:8000/api/v1/sales-orders/status?order_id=$encodedOrderId" `
  -Headers @{ "X-API-Key" = $apiKey }
```

Status checks return `202` for queued or running attempts, `200` for success,
`409` with the attempt status for unsuccessful runs, and `404` for unknown
orders.

### Retry an order

Use the same order ID and payload for each attempt. The server retains the
attempt history and updates the order's latest run ID when it queues a retry.

| Latest run status | Website action |
| --- | --- |
| `queued`, `running`, `succeeded` | Poll by order ID. |
| `failed` | POST the same order ID and payload again. The API looks up the latest failed attempt and returns `202` with a new run ID. |
| `needs_review`, `blocked`, `stopped` | The API returns `409` with `detail.code = review_required`. After the operator checks FACT and confirms it is safe to retry, POST the same order ID and payload with `X-FACT-Review-Confirmed: true`. |

Use GET to poll an order. A POST with the same order ID starts another attempt
whenever the latest attempt is `failed`.

The first request for a review-required order leaves the current run in place.
The confirmed retry looks up the latest attempt and returns the new run ID.
Send a fresh operator confirmation for each reviewed attempt. If FACT already
contains the order or its save result is uncertain, stop at the review prompt.

The response's `queue_paused` field indicates that the queue needs desktop
recovery. The API can accept the retry while paused. The worker will claim it
after an operator resumes the queue.

## Run safety

- The worker starts the registered automation selected by the endpoint
  (`fact_automation_01` or `fact_automation_03`) with the `--from-screen`
  behavior used by its launcher. An API posting job starts from login, company
  selection, the entry menu, or a usable `04_view`.
- Jobs run one at a time. Submitted values are removed from the queue database
  after execution; the local runner log remains under `data/api_runs/`.
- If a job ends in any status other than `succeeded`, the worker persists a
  queue pause. Pending jobs remain queued and are not claimed automatically.
- Workflow 03 records its save attempt immediately before Save & Close. It
  records the expected FACT print window when that step is reached after the
  save sequence. Treat the print window as the posting signal. If Cancel or
  another cleanup action fails after that signal, the order stays successful
  and the queue pauses. An uncertain save is marked `needs_review`.
- To resume, use Option `3` in the worker console. Each attempt asks the operator
  to return FACT to a clean `03_entry` menu (or an earlier clean state), then
  checks the active screen and all visible/minimized FACT windows. `04_view`,
  `05_add`, Remarks/UDF dialogs, and unknown windows block the resume attempt.
  Correct the FACT screen and retry; the stopped job is never replayed.
- If the worker stops during a job, it pauses the queue on restart. A recorded
  print-window milestone preserves `succeeded`. Other interrupted runs become
  `needs_review`.
- Keep the API bound to `127.0.0.1` unless it is deployed behind a protected,
  TLS-enabled host. Do not send the API key over plain HTTP across a network.
- A website integration needs a protected API host and a trusted desktop worker
  connection.
