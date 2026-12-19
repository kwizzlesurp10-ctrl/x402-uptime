# x402-uptime

Backup health check for the x402 apps linked from [kwizzlesurp.com](https://kwizzlesurp.com/). It runs every 15 minutes on GitHub-hosted runners, so it keeps watching even when Grok Bot is down or out of usage.

This repository holds no secrets and only calls public URLs.

## What it checks

Every run confirms:

- These pages return HTTP 200 within 20 seconds:
  - https://kwizzlesurp.com/
  - https://x402-mcp.onrender.com/health (JSON `status` is `ok` and `pay_to_configured` is `true`)
  - https://alpha-sentinel-mcp.vercel.app
  - https://x402-crediting-swarm.vercel.app
  - https://oracle.kwizzlesurp.com
- These paid routes reject unpaid calls with HTTP 402, and the 402 payload (`PAYMENT-REQUIRED` header, base64 JSON, or JSON body) names payTo `0x0d25A44f74868eCE53B305C97139CF4B62963410` (compared case-insensitively):
  - x402-mcp `GET /us/sd/property-check`
  - alpha-sentinel `POST /tools/fetch_price`
  - creditor `POST /api/swarm`
  - oracle `POST /api/consult/oracle_ask`

A paid route that returns 200 without payment is treated as a failure (it handed out data for free). Each failed check is retried once after 30 seconds before it counts.

## Alerts

When an app fails, the workflow opens a GitHub issue titled `DOWN: <app>` with the `outage` label and assigns it to `kwizzlesurp10-ctrl`. If that issue is already open, it comments at most once an hour. When the app recovers, it comments and closes the issue. As the repository owner, you get the usual GitHub issue emails.

## Adding an app

1. Edit `apps.json`.
2. Add an object to `apps` with a short `id`.
3. Put always-open pages under `health`. Use `require_json` if the response must include specific JSON fields (as x402-mcp `/health` does).
4. Put unpaid payment checks under `paid`. Set `method` to the verb that actually returns 402 (`GET` for x402-mcp property-check, `POST` for the others). Optional `body` is sent as JSON.
5. Push to `main`. The next scheduled or manual run will include it.

## Running it yourself

- On GitHub: Actions → Uptime → Run workflow.
- Locally (no issues opened):

```bash
X402_UPTIME_DRY_RUN=1 python3 check.py
```

To exercise a failure without filing a real issue, override one health URL:

```bash
X402_UPTIME_DRY_RUN=1 X402_UPTIME_OVERRIDE=landing=http://127.0.0.1:1/ python3 check.py
```
