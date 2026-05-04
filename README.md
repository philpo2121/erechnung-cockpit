# E-Rechnungs-Cockpit

Eingangsverarbeitung für elektronische Rechnungen (XRechnung / ZUGFeRD / PDF / Bild).
Erkennt das Format, extrahiert strukturierte Daten, validiert mit dem
KoSIT-Validator gegen EN 16931 und prüft Plausibilität (Summen, IBAN, USt-ID).

Aktueller Stand: **Schritt 3 von 5 — Vision-Extraktion (Claude Sonnet 4.6) + Cost-Tracking**.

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
- [x] Schritt 3 — Vision-Extraktion (PDF-Scan / Foto via Claude Sonnet 4.6) + Cost-Tracking
- [ ] Schritt 4 — FastAPI-Endpoint + n8n-Anbindung
- [ ] Schritt 5 — Lexware-Office-Upload
