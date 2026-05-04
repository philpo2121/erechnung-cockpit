# E-Rechnungs-Cockpit

Eingangsverarbeitung für elektronische Rechnungen (XRechnung / ZUGFeRD / PDF / Bild).
Erkennt das Format, extrahiert strukturierte Daten, validiert mit dem
KoSIT-Validator gegen EN 16931 und prüft Plausibilität (Summen, IBAN, USt-ID).

Aktueller Stand: **Schritt 5 — Demo-tauglich**: FastAPI-Service + Inbox-Watcher + SQLite-Job-Store mit Idempotenz + Web-Dashboard + n8n-Workflow.

Siehe [`DEMO-CHECKLISTE.md`](DEMO-CHECKLISTE.md) für die 3-Terminal-Demo.

## Screenshots

> Lokale Screenshots werden nicht versioniert. Zum Erstellen:
>
> 1. `python scripts/serve.py` starten
> 2. `curl -X POST http://127.0.0.1:8000/process -H 'X-API-Key: demo-key-change-me' -F file=@$HOME/erechnung-demo/test-data/demo-rechnung.xml` ausführen
> 3. Browser → <http://127.0.0.1:8000/> → Cmd/Ctrl+Shift+P → „Capture full size screenshot"
> 4. Detail-Seite via Klick auf Tabellen-Zeile, gleicher Screenshot-Befehl
>
> Empfohlene Frame-Größen für LinkedIn / Pitch-Deck: 1440×900 (Desktop), 390×844 (Mobile).
> Drei Aufnahmen reichen: leeres Dashboard (Skeleton-Loader), gefüllt (5+ Jobs), Detail-Seite einer XRechnung mit grünen Stages.

## Setup

```bash
# einmalig
make install        # legt venv/ an und installiert Dev-Deps editable

# .env anpassen (Pfade, API-Keys)
cp .env.example .env
$EDITOR .env
```

Voraussetzungen:

- Python 3.11+
- `libmagic` installiert (Ubuntu: `sudo apt install libmagic1`)
- **Java 11+** (für KoSIT-Validator-Subprocess)
- KoSIT-Validator-Setup unter `KOSIT_RESOURCES_DIR`:
  - `validator-1.6.2-standalone.jar` (Download:
    [github.com/itplr-kosit/validator/releases](https://github.com/itplr-kosit/validator/releases))
  - `scenarios.xml` aus dem
    `validator-configuration-xrechnung-*.zip` Release entpacken

## Tests

```bash
make test           # pytest -v --cov=src
```

Tests, die echte Sample-Files brauchen (KoSIT-Testsuite, ZUGFeRD-PDF), werden mit
`pytest.skip` übersprungen, wenn die Dateien unter `TEST_DATA_DIR` fehlen.

## CLI

### Format erkennen

```bash
python scripts/detect.py /path/to/invoice.xml          # rich table
python scripts/detect.py /path/to/invoice.pdf --json   # JSON
make detect FILE=/path/to/invoice.pdf
```

### Universeller Extraktor (XML, ZUGFeRD, PDF-Scan, Foto)

```bash
# Auto-Routing nach erkanntem Format
python scripts/extract.py /path/to/invoice.xml      # → XML-Mapper
python scripts/extract.py /path/to/scan.jpg         # → Claude Vision
python scripts/extract.py /path/to/invoice.pdf --json
python scripts/extract.py /path/to/file.xml --format vision  # Vision erzwingen
```

PDF-Scans und Bilder gehen über Claude Sonnet 4.6 Vision.
Pro Vision-Call: ~$0.02-$0.10 je nach Seitenzahl + Bildgröße. Cost-Log:
`logs/api_costs.jsonl`.

```bash
python scripts/cost_report.py                 # heute
python scripts/cost_report.py --period week   # 7 Tage
python scripts/cost_report.py --period all    # gesamt
```

### Strukturierter Workflow (XML-Pfad: extrahieren / validieren / Pipeline)

```bash
# strukturierte Daten extrahieren
python scripts/process_xml.py extract /path/to/invoice.xml
python scripts/process_xml.py extract /path/to/invoice.xml --json

# nur KoSIT-Validierung
python scripts/process_xml.py validate /path/to/invoice.xml

# komplette Pipeline: detect → extract → validate → plausibility
python scripts/process_xml.py pipeline /path/to/invoice.xml
python scripts/process_xml.py pipeline /path/to/zugferd.pdf --json
```

Exit-Codes:

| Code | Bedeutung                                                    |
|------|--------------------------------------------------------------|
| 0    | Pipeline grün (KoSIT valid + Plausibility plausibel)         |
| 1    | KoSIT invalid oder Plausibility-Fehler                       |
| 2    | Extraction fehlgeschlagen (fehlendes BT-Feld, kaputtes XML)  |
| 3    | KoSIT-Setup fehlt (JAR / scenarios.xml / Java)               |

## HTTP-API (FastAPI)

```bash
python scripts/serve.py                    # 127.0.0.1:8000
python scripts/serve.py --port 9000 --reload

# oder direkt mit uvicorn
./venv/bin/uvicorn src.api:app --host 0.0.0.0 --port 8000
```

| Endpoint | Method | Body | Zweck |
|---|---|---|---|
| `/healthz` | GET | — | Liveness |
| `/detect` | POST | multipart `file` | Format-Erkennung |
| `/extract` | POST | multipart `file` (+ `?force_vision`) | InvoiceData |
| `/pipeline` | POST | multipart `file` | Detect → Extract → Validate → Plausibility → PipelineResult |
| `/lexware/push` | POST | JSON InvoiceData | Lexware-Office-Voucher anlegen |
| `/lexware/push-from-pipeline` | POST | multipart `file` | Pipeline laufen lassen, **nur bei status="ok"** an Lexware pushen |

Auth: optional via `API_AUTH_TOKEN`. Wenn gesetzt, alle Endpoints außer `/healthz`
brauchen `Authorization: Bearer <token>`.

### n8n-Workflow

1. n8n-Webhook empfängt eingehende E-Mail mit PDF/XML-Anhang
2. **HTTP-Request-Node** → `POST /pipeline` (multipart upload)
3. **Switch-Node** auf `pipeline_status`:
   - `ok` → `POST /lexware/push` mit `invoice` aus Body
   - `review` → E-Mail/Slack an Buchhaltung mit `requires_human_review=true`
   - `validation_failed` → Alert + Archiv-Pfad mit Issues
   - `extraction_failed` → manuelle Sichtung + ggf. Re-Run mit `force_vision`

## Run-Pipeline-CLI

```bash
python scripts/run_pipeline.py /path/to/file.pdf                 # full pipeline
python scripts/run_pipeline.py /path/to/file.pdf --no-upload --no-archive
python scripts/run_pipeline.py /path/to/file.pdf --generate-zugferd /tmp/zf.pdf
python scripts/run_pipeline.py /path/to/file.pdf --json          # raw PipelineResult JSON
```

Live-Tabelle zeigt Stage-für-Stage Status. Am Ende: Pipeline-ID, Dauer,
Review-Flag, Lexware-Permalink, Archive-Pfad, API-Tageskosten.

## Archive-Layout

```
ARCHIVE_DIR/
└── YYYY/
    └── MM/
        └── {pipeline_id}/
            ├── original-file.pdf
            ├── invoice_data.json
            ├── validation_result.json   # nur bei XRechnung XML
            ├── plausibility_result.json
            ├── manifest.json            # sha256 + Metadaten
            └── pipeline_result.json
```

Schreibvorgang ist atomar (tmp-dir → rename), so dass Crashes keine
halben Datensätze hinterlassen.

## ZUGFeRD-Generator

Aus `InvoiceData` + Original-PDF wird ein PDF/A-3 mit eingebettetem
`factur-x.xml` (BASIC-Profil) erzeugt:

```bash
python scripts/run_pipeline.py /path/to/scan.pdf \
  --generate-zugferd /tmp/scan-zugferd.pdf
```

Verwendung im Code:

```python
from src.zugferd_generator import generate_zugferd_from_pdf
generate_zugferd_from_pdf(pdf_in, invoice_data, pdf_out)
```

## Integration-Test (echter Lexware-Sandbox-Hit)

```bash
python scripts/integration_test.py
```

Skipped automatisch wenn `LEXWARE_API_TOKEN` leer.

## Pipeline-Status

| Status | Bedeutung |
|---|---|
| `ok` | KoSIT valid (oder XML nicht vorhanden), Plausibility OK, Confidence ≥ Threshold |
| `review` | Extraktion + Plausibility OK, aber Vision-Confidence < Threshold |
| `validation_failed` | KoSIT-Reject ODER Plausibility-Fehler |
| `extraction_failed` | Format unbekannt, Datei kaputt, oder BT-Feld fehlt |

## Lint

```bash
make lint           # ruff + mypy --strict
make format         # ruff format + auto-fix
```

## Projektstruktur

```
erechnung-cockpit/
├── src/
│   ├── config.py            # pydantic-settings, .env loader
│   ├── models.py            # Detection / Invoice / Validation models
│   ├── format_detector.py   # detect_format(path) → DetectionResult
│   ├── xml_extractor.py     # UBL/CII → InvoiceData (BT-Code-Mapping)
│   ├── validator.py         # KositValidator (Java-Subprocess + Report-Parsing)
│   ├── plausibility.py      # Summen/IBAN/USt-ID/Datums-Checks
│   └── logging_setup.py     # structlog config
├── tests/
│   ├── conftest.py
│   ├── test_format_detector.py
│   ├── test_xml_extractor.py
│   ├── test_validator.py
│   └── test_plausibility.py
├── scripts/
│   ├── detect.py
│   └── process_xml.py
├── logs/
├── .env.example
├── pyproject.toml
├── Makefile
└── README.md
```

## Roadmap

- [x] Schritt 1 — Format-Erkennung (XRechnung / ZUGFeRD / PDF / Image)
- [x] Schritt 2 — XML-Extraktion + KoSIT-Validierung + Plausibility
- [x] Schritt 3 — Vision-Extraktion (PDF-Scan / Foto via Claude Sonnet 4.6) + Cost-Tracking + Confidence-Threshold
- [x] Schritt 4 — FastAPI-Service + Pipeline-Orchestrator + Lexware-Office-Push + n8n-Routing-Schema
- [x] Schritt 5 — Inbox-Watcher + SQLite-Persistenz mit Idempotenz + Web-Dashboard (Tailwind via CDN) + n8n-Workflow
