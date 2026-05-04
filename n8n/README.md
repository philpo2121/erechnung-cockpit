# n8n Workflow — Erechnung-Cockpit

Sample workflow that wires the cockpit API into n8n's webhook triggers and Slack
notifications. Used for the live demo.

## Import

1. Open n8n → **Workflows** → **Import from File**
2. Select `erechnung-cockpit-workflow.json`
3. The flow appears in the editor

## Required env vars (in n8n)

| Variable | Beispiel |
|---|---|
| `COCKPIT_API_URL` | `https://abc123.ngrok-free.app` |
| `COCKPIT_API_KEY` | `demo-key-change-me` (matches `API_KEY` in `.env`) |
| `SLACK_WEBHOOK_OK` | `https://hooks.slack.com/services/...` (success) |
| `SLACK_WEBHOOK_REVIEW` | `https://hooks.slack.com/services/...` (manuelle Prüfung) |
| `SLACK_WEBHOOK_FAIL` | `https://hooks.slack.com/services/...` (Fehler) |

Set them under **Settings → Variables** (or as system env vars before
starting n8n).

## Workflow shape

```
Webhook ─▶ POST /process ─▶ Wait 5s ─▶ GET /jobs/:id ─▶ Still running?
                                                          │  yes
                                                          └──▶ Wait 5s (loop)
                                                          │  no
                                                          ▼
                                              Route by status (Switch)
                                              ├── completed + !review  → Slack (success)
                                              ├── requires_review      → Slack (review)
                                              └── failed               → Slack (failure)
```

The polling is naive (5 s loop). For production replace with the cockpit's
"completed" webhook (TODO).

## Local exposure via ngrok

```bash
ngrok http 8000           # exposes the cockpit API
# copy https://*.ngrok-free.app into COCKPIT_API_URL
```

## Test

```bash
curl -X POST \
  -H 'X-API-Key: demo-key-change-me' \
  -F file=@/path/to/invoice.pdf \
  https://<your-n8n>/webhook/erechnung-inbox
```
