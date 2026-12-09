# Kalarz Signals BOT

Sistema di trading automatico personale per crypto spot su Binance, controllato da un bot Telegram.

Priorità, in quest'ordine: **sicurezza del capitale > correttezza dell'esecuzione > rendimento**.

> **Attenzione:** progetto in sviluppo. La modalità predefinita è paper (nessun ordine reale) e la
> modalità live resta bloccata nel codice fino alla Fase 5.

## Stato

| Fase | Contenuto | Stato |
|---|---|---|
| 1 | Architettura, schema del database, formato del segnale | completata |
| 2 | Ingestion, Validator, Risk Manager, Execution Engine con adapter Binance testnet, guardian (kill switch) | completata ([prova sul testnet](#prova-sul-testnet): 27 controlli superati) |
| 3 | [Bot Telegram](#bot-telegram): comandi, conferme, notifiche, report giornaliero | in revisione |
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

Verifica che l'adapter Binance interpreti bene le risposte e gli errori veri dell'exchange. Superata
alla chiusura della Fase 2; va ripetuta dopo ogni modifica all'adapter e prima del live. Va lanciata
dal VPS o dal tuo PC, perché dall'ambiente cloud in cui lavoro Binance risponde con l'errore 451
(accesso negato da quella regione).

1. Vai su <https://testnet.binance.vision>, accedi con GitHub e crea una chiave con
   "Generate HMAC_SHA256 Key". Copia subito API key e secret: il secret si vede una volta sola. Il
   testnet usa fondi finti e queste chiavi non danno accesso al tuo conto vero.
2. Installa il progetto come sopra.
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

Se un controllo fallisce, incolla in chat tutto l'output, compreso il riepilogo finale. Codice
d'uscita: 0 tutti i controlli passati, 1 almeno un controllo fallito, 2 chiavi mancanti.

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
| `ksb telegram` | avvia il bot Telegram (vedi [Bot Telegram](#bot-telegram)) |
| `ksb status` | modalità, blocchi, processi attivi, capitale, equity, posizioni |
| `ksb mode paper` / `ksb mode testnet` | cambia modalità, con l'engine fermo e niente di aperto; live è rifiutato fino alla Fase 5 |
| `ksb capital show` | capitale del bot nella modalità corrente |
| `ksb capital deposit N` / `ksb capital withdraw N` | in testnet: assegna o toglie capitale al bot, mai oltre il saldo libero del conto; chiede conferma (`--yes` per saltarla) |
| `ksb signal inject buy SIMBOLO --strategy NOME --price P --stop S` | segnale manuale: passa da Validator e Risk Manager come tutti gli altri e aspetta l'esito |
| `ksb signal inject close SIMBOLO --strategy NOME` | chiude la posizione di quella strategia su quel simbolo |

Engine, guardian, api e telegram girano finché non li fermi con Ctrl-C (o SIGTERM), ognuno nel suo
terminale. Seguono da soli la modalità salvata nel database: dopo un `ksb mode` il guardian si
adegua senza riavvio.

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

## Bot Telegram

Il bot è il pannello di controllo: comandi, conferme con pulsanti e notifiche. È un processo a sé
(`ksb telegram`), accanto a engine e guardian, e **non ha le chiavi dell'exchange**: legge dal
database e affida all'engine tutto ciò che tocca gli ordini.

### Creazione e accesso

1. In Telegram apri **@BotFather**, invia `/newbot` e scegli nome e username (deve finire in `bot`).
   BotFather risponde con il token del bot: mettilo in `.env` come `KSB_TELEGRAM_BOT_TOKEN`. Il
   token non va mai nel file YAML né in chat: chi lo ha può farsi passare per il tuo bot. Se
   trapela, in BotFather usa `/revoke` e metti in `.env` quello nuovo.
2. Trova il tuo user ID (un numero, non lo username). In `config/settings.yaml` metti per ora
   `allowed_user_ids: [1]`, avvia `ksb telegram` e scrivi `/start` al tuo bot. Il bot non risponde,
   ma nel terminale compare una riga `telegram_update_ignored` con `"user_id": 123456789`: quel
   numero è il tuo ID.
3. Scrivi il tuo ID in `allowed_user_ids` (es. `[123456789]`) e riavvia `ksb telegram`: ora `/start`
   risponde con l'elenco dei comandi.

Il bot risponde solo in chat privata e solo agli ID in elenco. Tutti gli altri, gruppi compresi,
non ricevono risposta e finiscono nei log (al massimo una riga al minuto per mittente).

### Comandi

| Comando | Cosa fa | Conferma |
|---|---|---|
| `/status` | modalità, blocchi degli ingressi, processi, exchange, equity | no |
| `/balance` | capitale del bot e saldi del conto | no |
| `/positions` | posizioni aperte, con il PnL al prezzo attuale | no |
| `/orders` | ordini aperti, con il numero da usare in `/cancel` | no |
| `/pnl [oggi\|settimana\|mese]` | PnL realizzato e variazione dell'equity, versamenti esclusi | no |
| `/strategies` | strategie, con un pulsante per accenderle o spegnerle | per accendere; spegnere è immediato |
| `/risk` · `/risk CHIAVE VALORE` | limiti di rischio in vigore; cambio di un limite, mai oltre il tetto del file | sì |
| `/pause` | ferma subito i nuovi ingressi | no |
| `/resume` | toglie pausa, kill switch o blocco per drawdown | sì; due per il drawdown |
| `/cancel NUMERO` | annulla un ordine d'ingresso; stop e target no | no, l'engine ricontrolla |
| `/close SIMBOLO` | vende a mercato le posizioni su quel simbolo (`BTC`, `btc`, `BTC/USDC`) | sì |
| `/closeall` | vende a mercato tutte le posizioni; non mette in pausa | sì |
| `/mode paper\|testnet` | cambia modalità, se non c'è nulla di aperto; live rifiutato fino alla Fase 5 | no |
| `/backtest` | arriva con la Fase 4 | |

- **Conferme**: due pulsanti sotto la domanda, validi 60 secondi e solo per chi ha dato il comando.
  Un secondo tocco non fa nulla.
- **Comandi in ritardo**: un comando che arriva al bot con più di 60 secondi di ritardo (bot fermo,
  rete assente) viene ignorato, tranne `/pause`. Un tocco vecchio non deve agire.
- **Esecuzione**: chiusure, annullamenti, cambio di modalità e `/resume` del kill switch li esegue
  l'engine, l'unico con le chiavi. Il bot li mette in coda e ti scrive l'esito. Se l'engine non li
  prende entro 60 secondi scadono senza effetti: un `/closeall` rimasto in coda non parte un'ora
  dopo.
- **Uscite**: sempre consentite, anche in pausa o con il kill switch.
- **`/resume`**: quando toglie il kill switch o il blocco per drawdown, i limiti di perdita ancora
  superati ripartono dall'equity del momento, altrimenti scatterebbero di nuovo al controllo
  successivo.

### Notifiche

Il bot ti scrive quando:

- arriva un segnale, viene scartato o va in errore;
- un ordine viene eseguito, o rifiutato;
- scatta uno stop o un target, o una posizione si chiude;
- engine, exchange o riconciliazione hanno problemi;
- scatta il kill switch.

Ogni mattina manda anche il **report giornaliero** (`telegram.daily_report_time`, predefinito 08:00
ora italiana; `null` per non riceverlo). Più messaggi ravvicinati arrivano come un unico messaggio;
avvisi ed errori partono subito. Se il bot è fermo o Telegram non risponde, le notifiche aspettano
nel database e partono appena possibile. Se il bot tace per più di 2 minuti, il guardian ti avvisa
direttamente: i suoi allarmi non passano dal bot.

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
