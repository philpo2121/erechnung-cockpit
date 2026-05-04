# E-Rechnungs-Cockpit

Eingangsverarbeitung für elektronische Rechnungen (XRechnung / ZUGFeRD / PDF / Bild).
Erkennt das Format einer eingehenden Datei, validiert sie später gegen den
KoSIT-Validator und übergibt strukturierte Daten an n8n / Lexware Office.

Aktueller Stand: **Schritt 1 von 5 — Format-Erkennung**.

## Setup

```bash
# einmalig
make install        # legt venv/ an und installiert Dev-Deps editable

# .env anpassen (Pfade, API-Keys)
cp .env.example .env
$EDITOR .env
```

Voraussetzung: Python 3.11+, `libmagic` installiert (Ubuntu: `sudo apt install libmagic1`).

## Tests

```bash
make test           # pytest -v --cov=src
```

Tests, die echte Sample-Files brauchen (KoSIT-Testsuite, ZUGFeRD-PDF), werden mit
`pytest.skip` übersprungen, wenn die Dateien unter `TEST_DATA_DIR` fehlen.

## CLI

```bash
# rich table (default)
python scripts/detect.py /path/to/invoice.xml

# JSON only
python scripts/detect.py /path/to/invoice.pdf --json

# via Make
make detect FILE=/home/philip/erechnung-demo/test-data/foo.pdf
```

Exit-Code: `0` für jedes erkannte Format, `1` für `unknown`.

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
│   ├── models.py            # InvoiceFormat / DetectionResult / DetectionDetails
│   ├── format_detector.py   # detect_format(path) → DetectionResult
│   └── logging_setup.py     # structlog config
├── tests/
│   ├── conftest.py
│   └── test_format_detector.py
├── scripts/
│   └── detect.py            # typer CLI
├── logs/
├── .env.example
├── pyproject.toml
├── Makefile
└── README.md
```

## Roadmap

- [x] Schritt 1 — Format-Erkennung (XRechnung / ZUGFeRD / PDF / Image)
- [ ] Schritt 2 — KoSIT-Validierung (Java-Subprocess)
- [ ] Schritt 3 — XML-Parser → kanonisches Datenmodell
- [ ] Schritt 4 — FastAPI-Endpoint + n8n-Anbindung
- [ ] Schritt 5 — Lexware-Office-Upload
