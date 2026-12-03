# Kalarz Signals BOT

Sistema di trading automatico personale per crypto spot su Binance, controllato da un bot Telegram.

Priorità, in quest'ordine: **sicurezza del capitale > correttezza dell'esecuzione > rendimento**.

> **Attenzione:** progetto in sviluppo. La modalità predefinita è paper (nessun ordine reale) e
> nessuna parte del sistema è ancora pronta per operare con denaro reale.

## Stato

| Fase | Contenuto | Stato |
|---|---|---|
| 1 | Architettura, schema del database, formato del segnale | in revisione |
| 2 | Ingestion, Validator, Risk Manager, Execution Engine con adapter Binance testnet, guardian (kill switch) | da fare |
| 3 | Bot Telegram | da fare |
| 4 | Strategie, backtest walk-forward, report di performance | da fare |
| 5 | Docker, setup del VPS, checklist prima del live | da fare |

## Documenti

- [Architettura](docs/ARCHITECTURE.md): moduli, processi, flussi, sicurezza, modalità di guasto
- [Formato del segnale](docs/SIGNAL_SPEC.md): specifica del segnale normalizzato v1
- [Database](docs/DATABASE.md): tabelle, vincoli e scelte di progetto

## Sviluppo

Serve Python 3.11 o successivo.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
pytest
```

I test del database girano su SQLite e, se imposti `KSB_TEST_PG_URL`, anche su PostgreSQL:

```bash
KSB_TEST_PG_URL=postgresql+psycopg://utente:password@localhost:5432/ksb_test pytest
```

Controlli statici:

```bash
ruff check . && ruff format --check . && mypy
```
