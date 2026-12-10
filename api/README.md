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

For convenience, `start_fact_tunnel.bat` in the repository root starts the
API, worker, and ngrok in separate windows. It checks for a configured
`FACT_API_KEY`, waits for the API and worker to be ready, then starts
`ngrok http 8000`. Configure ngrok once for the Windows account before using
the launcher:

```powershell
ngrok config add-authtoken <your-ngrok-authtoken>
```

The stable HTTPS URL is shown in the ngrok window. Keep all three windows
running; the worker window is also where the operator can use Option 3 to
resume a paused queue after the FACT recovery check. If the queue is paused,
new requests are still accepted but remain queued until recovery succeeds. Stop
each process with `Ctrl+C` in its own window.

The launcher optionally sets the display and sleep timeouts to Never while on
AC power. This changes the active Windows power plan and does not override an
organization's auto-lock policy; the worker still requires its logged-in,
interactive desktop session.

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

Use `POST /api/v1/sales-orders` for `fact_automation_01`, or
`POST /api/v1/sales-orders/fact-automation-03` for `fact_automation_03`. Both
routes use the same validated payload and shared 10-second submission cooldown.

The payload follows the Pydantic model in `api/schemas.py`. The API derives
`header.document_class` when omitted: `F` for `BHAIRAHAWA PLANT` or
`BHAIRAHAWA`, and `S` for `SUNWOL PLANT` or `SUNWOL`. If supplied, an explicit
document class is preserved.

```powershell
$body = Get-Content -Raw data/data.json
$apiKey = "<your FACT_API_KEY>"
$headers = @{ "X-API-Key" = $apiKey }
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8000/api/v1/sales-orders `
  -Headers $headers `
  -ContentType "application/json" `
  -Body $body
```

The endpoint returns `202 Accepted` and a `run_id`. Check the run with:

```powershell
Invoke-RestMethod -Method Get `
  -Uri "http://127.0.0.1:8000/api/v1/runs/<run_id>" `
  -Headers $headers
```

The endpoint has no client idempotency key. After accepting a valid request, it
rejects further sales-order requests for 10 seconds with `429 Too Many Requests`
and a `Retry-After` header; rejected requests are not queued. After that window,
a repeated request creates a new run. Requests accepted after the cooldown can
still queue while the desktop worker is busy and will run sequentially, so the
website should avoid retrying a request unless it intends another order.

## Run safety

- The worker starts the registered automation selected by the endpoint
  (`fact_automation_01` or `fact_automation_03`) with the `--from-screen`
  behavior used by its launcher.
- Jobs run one at a time. Submitted values are removed from the queue database
  after execution; the local runner log remains under `data/api_runs/`.
- If a job ends in any status other than `succeeded`, the worker persists a
  queue pause. Pending jobs remain queued and are not claimed automatically.
- To resume, use Option `3` in the worker console. Each attempt asks the operator
  to return FACT to a clean `03_entry` menu (or an earlier clean state), then
  checks the active screen and all visible/minimized FACT windows. `04_view`,
  `05_add`, Remarks/UDF dialogs, and unknown windows block the resume attempt.
  Correct the FACT screen and retry; the stopped job is never replayed.
- If the worker stops during a job, that run becomes `needs_review` on restart
  and the queue remains paused until the same recovery check passes.
- Keep the API bound to `127.0.0.1` unless it is deployed behind a protected,
  TLS-enabled host. Do not send the API key over plain HTTP across a network.
- A website integration needs a protected API host and a trusted desktop worker
  connection.
