# Kalarz Signals BOT

Sistema di trading automatico personale per crypto spot su Binance, controllato da un bot Telegram.

Priorità, in quest'ordine: **sicurezza del capitale > correttezza dell'esecuzione > rendimento**.

> **Attenzione:** progetto in sviluppo. La modalità predefinita è paper (nessun ordine reale) e la
> modalità live resta bloccata nel codice fino alla Fase 5.

## Stato

| Fase | Contenuto | Stato |
|---|---|---|
| 1 | Architettura, schema del database, formato del segnale | completata |
| 2 | Ingestion, Validator, Risk Manager, Execution Engine con adapter Binance testnet, guardian (kill switch) | da chiudere: manca la [prova sul testnet](#prova-sul-testnet) |
| 3 | Bot Telegram | da fare |
| 4 | Strategie, backtest walk-forward, report di performance | da fare |
| 5 | Docker, setup del VPS, checklist prima del live | da fare |

## Documenti

- [Architettura](docs/ARCHITECTURE.md): moduli, processi, flussi, sicurezza, modalità di guasto
- [Formato del segnale](docs/SIGNAL_SPEC.md): specifica del segnale normalizzato v1
- [Database](docs/DATABASE.md): tabelle, vincoli e scelte di progetto

## Installazione

Serve Python 3.11 o successivo. Su Ubuntu (24.04 ha Python 3.12) installa prima venv e git:

```bash
sudo apt update && sudo apt install -y python3-venv git
```

```bash
git clone https://github.com/KALARZ/signalsbot.git
cd signalsbot
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
```

Su Windows (PowerShell) l'ambiente si attiva con `.venv\Scripts\Activate.ps1`.

### Configurazione

**Impostazioni.** Copia `config/settings.example.yaml` in `config/settings.yaml` e adattalo: i
commenti spiegano ogni voce. `config/settings.yaml` è escluso da git perché contiene valori
personali. Per usare un altro file: opzione `--config` o variabile `KSB_CONFIG`.

**Segreti.** Arrivano solo da variabili d'ambiente, mai dai file di configurazione; l'elenco è in
`.env.example`. Il bot non legge `.env` da solo: va caricato nella shell prima dei comandi.

```bash
cp .env.example .env
chmod 600 .env
```

Compila `.env`, poi in ogni nuova shell:

```bash
set -a; . ./.env; set +a
```

L'unica variabile sempre necessaria è `KSB_DATABASE_URL`: in sviluppo basta SQLite
(`sqlite:///data/ksb.db`, dopo `mkdir -p data`), sul VPS PostgreSQL. In Fase 5 i segreti di
produzione passeranno a un file cifrato, da sbloccare con `ksb unlock` dopo ogni riavvio del VPS.

## Prova sul testnet

Verifica che l'adapter Binance interpreti bene le risposte e gli errori veri dell'exchange: **senza
questa prova la Fase 2 non è chiusa**. Va lanciata dal VPS o dal tuo PC, perché dall'ambiente cloud
in cui lavoro Binance risponde con l'errore 451 (accesso negato da quella regione).

1. Vai su <https://testnet.binance.vision>, accedi con GitHub e crea una chiave con
   "Generate HMAC_SHA256 Key". Copia subito API key e secret: il secret si vede una volta sola. Il
   testnet usa fondi finti e queste chiavi non danno accesso al tuo conto vero.
2. Installa il progetto come sopra e passa al branch della fase: `git checkout fase-2-core`.
3. Metti le due chiavi in `.env` (`KSB_BINANCE_TESTNET_API_KEY` e `KSB_BINANCE_TESTNET_API_SECRET`),
   caricalo e lancia lo script:

```bash
set -a; . ./.env; set +a
```

```bash
python scripts/testnet_smoke.py --config config/settings.example.yaml
```

Su Windows (PowerShell), invece di `.env`: `$env:KSB_BINANCE_TESTNET_API_KEY = "..."` e
`$env:KSB_BINANCE_TESTNET_API_SECRET = "..."`, poi `python scripts\testnet_smoke.py --config
config\settings.example.yaml`.

Lo script usa solo `testnet.binance.vision` e le chiavi testnet: quelle del conto reale non vengono
mai lette. Compra circa 20 USDT di BTC, piazza e cancella uno stop e due OCO, prova i rifiuti su cui
conta l'engine (saldo insufficiente, importo sotto il minimo, ordine inesistente, orologio fuori
finestra), rivende quello che ha comprato e alla fine cancella qualsiasi ordine rimasto. Con
`--config` controlla anche che i simboli del paniere siano quotati sul testnet. Opzioni:
`--symbol` (predefinito `BTC/USDT`) e `--notional` (predefinito 20).

**Alla fine incolla in chat tutto l'output**, compreso il riepilogo finale. Codice d'uscita: 0 tutti
i controlli passati, 1 almeno un controllo fallito, 2 chiavi mancanti.

## Uso da terminale

Tutti i comandi leggono le impostazioni da `config/settings.yaml` (o `--config`) e i segreti
dall'ambiente. Codice d'uscita: 0 fatto, 1 errore inatteso, 2 rifiutato (prima va corretto
qualcosa: configurazione, comando o stato).

| Comando | Cosa fa |
|---|---|
| `ksb db init` | crea le tabelle; la modalità parte da paper |
| `ksb engine` | avvia l'engine: segnali, ordini, protezioni, riconciliazione |
| `ksb guardian` | avvia il guardian: kill switch e watchdog |
| `ksb api` | avvia i webhook; parte solo con `api.enabled: true` |
| `ksb status` | modalità, blocchi, processi attivi, capitale, equity, posizioni |
| `ksb mode paper` / `ksb mode testnet` | cambia modalità, con l'engine fermo e niente di aperto; live è rifiutato fino alla Fase 5 |
| `ksb capital show` | capitale del bot nella modalità corrente |
| `ksb capital deposit N` / `ksb capital withdraw N` | in testnet: assegna o toglie capitale al bot, mai oltre il saldo libero del conto; chiede conferma (`--yes` per saltarla) |
| `ksb signal inject buy SIMBOLO --strategy NOME --price P --stop S` | segnale manuale: passa da Validator e Risk Manager come tutti gli altri e aspetta l'esito |
| `ksb signal inject close SIMBOLO --strategy NOME` | chiude la posizione di quella strategia su quel simbolo |

Engine, guardian e api girano finché non li fermi con Ctrl-C (o SIGTERM), ognuno nel suo terminale.
Seguono da soli la modalità salvata nel database: dopo un `ksb mode` il guardian si adegua senza
riavvio.

Esempio in paper, con le impostazioni di esempio (strategia `manual`):

```bash
ksb db init
```

```bash
ksb engine
```

```bash
ksb guardian
```

```bash
ksb signal inject buy BTC/USDC --strategy manual --price PREZZO --stop STOP
```

```bash
ksb status
```

```bash
ksb signal inject close BTC/USDC --strategy manual
```

Engine e guardian vanno in due terminali separati. Nel comando `buy`, `PREZZO` è quello di mercato
del momento (con il punto per i decimali) e `STOP` sta tra lo 0,3% e il 20% più in basso: un prezzo
lontano dal mercato viene scartato dal Validator. In paper il capitale compare al primo avvio
dell'engine, preso da `paper.initial_balance`.

Sul testnet di Binance alcune coppie in USDC possono mancare: in quel caso usa un file di
configurazione con `quote_asset: USDT` e simboli in USDT.

## Sviluppo

```bash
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
