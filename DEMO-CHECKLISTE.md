# Demo-Checkliste — E-Rechnungs-Cockpit

Für Sales / LinkedIn-Video. Reihenfolge ist erprobt; einmal komplett vorab durchspielen.

## Vor der Demo (5 min)

```bash
# 1. Aktuell? Pull, deps installieren
make install

# 2. Tests grün?
make lint && make test

# 3. Dirs vorhanden?
mkdir -p ~/erechnung-demo/inbox ~/erechnung-demo/archive ~/erechnung-demo/validated

# 4. Alte Demo-Daten weg (Job-DB + Archiv-Inhalt)
rm -f  ~/erechnung-demo/archive/jobs.db
rm -rf ~/erechnung-demo/archive/2026

# 5. .env-Check: API_KEY gesetzt? LEXWARE_DRY_RUN=true?
grep -E '^(API_KEY|LEXWARE_DRY_RUN)=' .env

# 6. Test-PDF in der Hinterhand
ls ~/erechnung-demo/test-data/vision-samples/clean.pdf
```

## 3 Terminals

| # | Befehl | Was tut es |
|---|---|---|
| 1 | `python scripts/serve.py` | FastAPI auf `127.0.0.1:8000` |
| 2 | `python scripts/watch_inbox.py` | Beobachtet `INBOX_DIR`, postet neue Files an `/process` |
| 3 | (frei für Demo-Befehle) | curl, Datei kopieren, Logs |

Plus Browser auf <http://127.0.0.1:8000/>.

## Demo-Ablauf (3-4 min)

### 1. Dashboard zeigen (10 s)

Browser auf <http://127.0.0.1:8000/>. Stats-Kacheln stehen auf 0. Tabelle leer.

> "Hier landen alle eingehenden Rechnungen. Live-Refresh, mobile-tauglich."

### 2. Manueller Upload via curl (30 s)

Terminal 3:

```bash
curl -X POST http://127.0.0.1:8000/process \
  -H 'X-API-Key: demo-key-change-me' \
  -F file=@$HOME/erechnung-demo/test-data/xrechnung-testsuite/src/test/business-cases/standard/01.01a-INVOICE_ubl.xml
```

> "Beispiel: B2B-Rechnung als XRechnung. KoSIT-Validierung läuft im Hintergrund."

Browser zeigt nach ~3 s Job in der Tabelle, Status springt von **pending** → **running** → **completed**.

### 3. Auf Detail-Seite klicken (30 s)

> "Pipeline-Stages mit Dauer. Lieferant erkannt, Summen extrahiert, Validierung gegen EN 16931, Plausibilität geprüft. Vollständiges Audit-Trail im Archiv."

Highlights pointen:
- Stages-Timeline
- Lieferant + USt-ID + IBAN
- Brutto-Summe
- Lexware-Push: dry-run

### 4. Inbox-Watcher live (45 s)

Terminal 3:

```bash
cp ~/erechnung-demo/test-data/vision-samples/clean.pdf ~/erechnung-demo/inbox/
```

Terminal 2 zeigt: `→ clean.pdf → job abc123… (pending)`.

Dashboard zeigt neuen Job, **Vision-Extraction** läuft (~10 s API-Call).

> "Datei kommt per E-Mail-Anhang im Posteingang an, n8n speichert sie im Inbox-Ordner — der Watcher feuert die Pipeline automatisch."

### 5. Idempotenz-Demo (15 s)

```bash
# Selbe Datei nochmal:
curl -X POST http://127.0.0.1:8000/process \
  -H 'X-API-Key: demo-key-change-me' \
  -F file=@$HOME/erechnung-demo/test-data/xrechnung-testsuite/src/test/business-cases/standard/01.01a-INVOICE_ubl.xml
```

Response: `{"status": "duplicate", "duplicate_of": "..."}`. Dashboard zeigt's nicht doppelt.

> "Idempotenz: SHA-256-Hash. Kein Duplikat in der Buchhaltung, egal wie oft die Mail durchläuft."

### 6. n8n-Workflow erwähnen (15 s)

```bash
ls n8n/
```

> "Fertig importierbarer n8n-Workflow: Webhook → /process → Polling → Slack-Notification je nach Status."

## Fragen, die kommen werden — Antworten

| Frage | Antwort |
|---|---|
| Wie genau ist die Vision-Extraktion? | Sonnet 4.6, ~95% Confidence bei sauberen PDFs, ~60-70% bei schiefen Scans. Confidence-Threshold flaggt Manual-Review automatisch. |
| Was kostet ein Beleg? | XRechnung XML ≈ 0 €. Vision-Extraktion ≈ 2-5 ¢ je nach Seitenzahl. Live im Cost-Report. |
| KoSIT-Validierung? | Java-Subprocess, offizieller KoSIT-Validator 1.6.2. Schema + Schematron. |
| Lexware-Anbindung? | Echte API (`api.lexware.io/v1`). Im Demo `LEXWARE_DRY_RUN=true`. Sandbox-Test geplant. |
| ZUGFeRD-Generator? | `scripts/run_pipeline.py --generate-zugferd path` baut PDF/A-3 mit eingebettetem CII-XML. |
| Datenschutz? | Alles lokal, kein Cloud-Forward. Anthropic-Vision sendet nur Bilder, kein Speichern. |

## Nach der Demo (cleanup)

```bash
# 1. Server stoppen (Ctrl+C in Terminal 1+2)

# 2. Demo-DB + Archiv leeren
rm -f  ~/erechnung-demo/archive/jobs.db
rm -rf ~/erechnung-demo/archive/2026
rm -f  ~/erechnung-demo/inbox/*

# 3. Cost-Log archivieren falls echte API-Calls passiert
mv logs/api_costs.jsonl logs/api_costs.$(date +%Y%m%d-%H%M).jsonl 2>/dev/null || true
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| Dashboard zeigt nur „Lade Jobs…" | Server läuft nicht oder API_KEY-Mismatch. Browser-Konsole prüfen. |
| Watcher feuert nicht | Inbox-Dir falsch oder Datei mit ungültiger Endung (.docx etc.) |
| `pipeline_status: validation_failed` | Datei kaputt oder KoSIT-Schematron-Fehler. Detail-Seite zeigt Issues. |
| `extraction_failed` bei Image | Anthropic-Key fehlt oder Sonnet-4.6-Quota erschöpft. |
| Lexware-Push hängt | `LEXWARE_DRY_RUN=true` setzen. Default. |
