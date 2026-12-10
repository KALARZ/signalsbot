# Kalarz Signals BOT

Sistema di trading automatico personale per crypto spot su Binance, controllato da un bot Telegram.

Priorità, in quest'ordine: **sicurezza del capitale > correttezza dell'esecuzione > rendimento**.

> **Attenzione:** in modalità live il bot opera con denaro reale. La modalità predefinita è paper
> (nessun ordine reale); il passaggio a live chiede due conferme e avviene solo se la chiave API e
> il conto superano i controlli (vedi [Prima del live](#prima-del-live)).

## Stato

| Fase | Contenuto | Stato |
|---|---|---|
| 1 | Architettura, schema del database, formato del segnale | completata |
| 2 | Ingestion, Validator, Risk Manager, Execution Engine con adapter Binance testnet, guardian (kill switch) | completata ([prova sul testnet](#prova-sul-testnet): 27 controlli superati) |
| 3 | [Bot Telegram](#bot-telegram): comandi, conferme, notifiche, report giornaliero | completata |
| 4 | [Strategie](#strategie), backtest walk-forward, report di performance | completata |
| 5 | [Docker](docs/INSTALL.md), [segreti cifrati](#segreti), migrazioni del database, backup, [live](#prima-del-live) con controlli e doppia conferma | completata |

## Documenti

- [Guida passo passo](docs/GUIDA.md): cosa fare, in ordine, dal passaggio a Docker all'uso di tutti
  i giorni, cosa fare se qualcosa va storto, la strada verso il live
- [Installazione sul VPS](docs/INSTALL.md): installazione da zero con Docker e PostgreSQL,
  protezione del VPS, aggiornamenti, backup e ripristino
- [Architettura](docs/ARCHITECTURE.md): moduli, processi, flussi, sicurezza, modalità di guasto
- [Formato del segnale](docs/SIGNAL_SPEC.md): specifica del segnale normalizzato v1
- [Database](docs/DATABASE.md): tabelle, vincoli e scelte di progetto
- [Strategie](docs/STRATEGIES.md): logica delle cinque strategie, analisi walk-forward, classifica,
  correlazione e portafoglio

## Installazione

**Sul VPS, con Docker.** Engine, guardian e bot Telegram girano in container (`compose.yaml`), con
PostgreSQL sul VPS stesso. Ripartono da soli se cadono e all'avvio del VPS, dove aspettano che tu
sblocchi i segreti. Installazione da zero, aggiornamenti, backup e ripristino:
[docs/INSTALL.md](docs/INSTALL.md). Per passare a Docker un VPS su cui il bot gira già con tmux:
[guida passo passo](docs/GUIDA.md), passo 1.

**Sul PC, per sviluppo e ricerca.** Serve Python 3.11 o successivo:

```bash
git clone https://github.com/KALARZ/signalsbot.git
cd signalsbot
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
```

Su Windows (PowerShell) l'ambiente si attiva con `.venv\Scripts\Activate.ps1`.

Dopo ogni aggiornamento del codice (`git pull` o cambio di branch) ripeti `pip install -e .`: una
nuova versione può aggiungere dipendenze (la Fase 5 ha aggiunto alembic e cryptography).

### Configurazione

**Impostazioni.** Copia `config/settings.example.yaml` in `config/settings.yaml` e adattalo: i
commenti spiegano ogni voce. `config/settings.yaml` è escluso da git perché contiene valori
personali. Per usare un altro file: opzione `--config` o variabile `KSB_CONFIG`. In Docker i
processi leggono il file all'avvio: dopo una modifica, `docker compose restart`.

**Database.** Sul VPS è PostgreSQL, raggiungibile solo dal VPS stesso; in sviluppo basta SQLite.
Lo schema ha una versione (migrazioni Alembic): `ksb db upgrade` lo crea o lo aggiorna, e i
processi non partono su un database di una versione diversa da quella del codice. `ksb db copy
FILE` copia tutto da un file SQLite in un database vuoto: è il passaggio da SQLite a PostgreSQL.

### Segreti

Token di Telegram, chiavi di Binance, indirizzo del database con la sua password e segreti dei
webhook non stanno mai nel codice né nel file delle impostazioni, e non finiscono nei log. Sul VPS
stanno in un solo file cifrato, `secrets/ksb.secrets` (AES-256-GCM, con la chiave ricavata dalla
passphrase tramite scrypt). I nomi sono in `.env.example`.

| Comando | Cosa fa |
|---|---|
| `ksb secrets set [NOME...]` | crea il file o cambia dei segreti: chiede la passphrase, poi i valori, che non si vedono mentre scrivi. Senza nomi li propone tutti |
| `ksb secrets import FILE` | importa i segreti di un file `.env`; poi il file va cancellato con `shred -u` |
| `ksb unlock` | decifra i segreti in RAM, in `/run/ksb`: un file per processo |

- **Passphrase**: almeno 12 caratteri, non salvata da nessuna parte (tienila in un password
  manager). Se la perdi i segreti non si recuperano: si rifanno (token nuovo da BotFather, chiavi
  nuove su Binance, password nuova del database).
- **Dopo ogni riavvio del VPS** i processi aspettano `ksb unlock`: i segreti decifrati stanno solo
  in RAM e spariscono allo spegnimento. Finché non sblocchi, il bot non lavora e non può avvisarti.
- **Ogni processo vede solo i suoi segreti**: le chiavi dell'exchange solo engine e guardian, il
  token di Telegram solo il bot e il guardian, i segreti dei webhook solo l'API.
- **Cambiare un segreto**: `ksb secrets set NOME`, poi `ksb unlock` e il riavvio dei processi che
  lo usano.

**In sviluppo** (senza la variabile `KSB_UNLOCK_DIR`, che in Docker è sempre impostata) i segreti
arrivano dalle variabili d'ambiente: copia `.env.example` in `.env` (`chmod 600 .env`), compilalo e
caricalo in ogni nuova shell con `set -a; . ./.env; set +a`. Fanno eccezione le chiavi del conto
reale, che si leggono solo dal file cifrato. L'unica variabile sempre necessaria è
`KSB_DATABASE_URL`, per esempio `sqlite:///data/ksb.db` (dopo `mkdir -p data`).

## Prova sul testnet

Verifica che l'adapter Binance interpreti bene le risposte e gli errori veri dell'exchange. Superata
alla chiusura della Fase 2; va ripetuta dopo ogni modifica all'adapter e prima del live. Va lanciata
dal VPS o dal tuo PC, perché dall'ambiente cloud in cui lavoro Binance risponde con l'errore 451
(accesso negato da quella regione).

1. Vai su <https://testnet.binance.vision>, accedi con GitHub e crea una chiave con
   "Generate HMAC_SHA256 Key". Copia subito API key e secret: il secret si vede una volta sola. Il
   testnet usa fondi finti e queste chiavi non danno accesso al tuo conto vero.
2. Sul VPS, nella cartella del bot, metti le due chiavi nel file cifrato (chiede la passphrase, poi
   le chiavi), sblocca e lancia lo script nel container:

```bash
docker compose run --rm ksb secrets set KSB_BINANCE_TESTNET_API_KEY KSB_BINANCE_TESTNET_API_SECRET
```

```bash
docker compose run --rm ksb unlock
```

```bash
docker compose run --rm --entrypoint python ksb scripts/testnet_smoke.py --config config/settings.yaml
```

Sul PC, con il progetto installato come sopra: le due chiavi in `.env`, caricato con
`set -a; . ./.env; set +a`, poi `python scripts/testnet_smoke.py --config
config/settings.example.yaml`. Su Windows (PowerShell), invece di `.env`:
`$env:KSB_BINANCE_TESTNET_API_KEY = "..."` e `$env:KSB_BINANCE_TESTNET_API_SECRET = "..."`, poi
`python scripts\testnet_smoke.py --config config\settings.example.yaml`.

Lo script usa solo `testnet.binance.vision` e le chiavi testnet: quelle del conto reale non vengono
mai lette. Compra circa 20 USDT di BTC, piazza e cancella uno stop e due OCO, prova i rifiuti su cui
conta l'engine (saldo insufficiente, importo sotto il minimo, ordine inesistente, orologio fuori
finestra), rivende quello che ha comprato e alla fine cancella qualsiasi ordine rimasto. Con
`--config` controlla anche che i simboli del paniere siano quotati sul testnet. Opzioni:
`--symbol` (predefinito `BTC/USDT`) e `--notional` (predefinito 20).

Se un controllo fallisce, incolla in chat tutto l'output, compreso il riepilogo finale. Codice
d'uscita: 0 tutti i controlli passati, 1 almeno un controllo fallito, 2 chiavi mancanti.

## Uso da terminale

Sul VPS i comandi si lanciano dalla cartella del bot, nel container degli strumenti:
`docker compose run --rm ksb COMANDO`, per esempio `docker compose run --rm ksb status`. In
sviluppo, con l'ambiente Python attivo, basta `ksb COMANDO`. Tutti leggono le impostazioni da
`config/settings.yaml` (o `--config`). Codice d'uscita: 0 fatto, 1 errore inatteso, 2 rifiutato
(prima va corretto qualcosa: configurazione, comando o stato).

| Comando | Cosa fa |
|---|---|
| `ksb secrets set [NOME...]` · `ksb secrets import FILE` · `ksb unlock` | il file cifrato dei segreti (vedi [Segreti](#segreti)) |
| `ksb db upgrade` | crea le tabelle o porta lo schema all'ultima versione; su un database nuovo la modalità parte da paper (`ksb db init` fa lo stesso) |
| `ksb db copy FILE` | copia tutto da un file SQLite nel database configurato, che deve essere vuoto, con il bot fermo; rilegge ogni riga prima di salvare |
| `ksb engine` | avvia l'engine: strategie, segnali, ordini, protezioni, riconciliazione |
| `ksb guardian` | avvia il guardian: kill switch e watchdog |
| `ksb api` | avvia i webhook; parte solo con `api.enabled: true` |
| `ksb telegram` | avvia il bot Telegram (vedi [Bot Telegram](#bot-telegram)) |
| `ksb status` | modalità, blocchi, processi attivi, capitale, equity, posizioni |
| `ksb mode paper` / `ksb mode testnet` / `ksb mode live` | cambia modalità, con l'engine fermo e niente di aperto; per live, i controlli e due conferme scritte (vedi [Prima del live](#prima-del-live)) |
| `ksb capital show` | capitale del bot nella modalità corrente |
| `ksb capital deposit N` / `ksb capital withdraw N` | in testnet e in live: assegna o toglie capitale al bot, mai oltre il saldo libero del conto; chiede conferma (`--yes` per saltarla) |
| `ksb signal inject buy SIMBOLO --strategy NOME --price P --stop S` | segnale manuale: passa da Validator e Risk Manager come tutti gli altri e aspetta l'esito |
| `ksb signal inject close SIMBOLO --strategy NOME` | chiude la posizione di quella strategia su quel simbolo |
| `ksb data download` | scarica o aggiorna le candele storiche (dati pubblici di Binance, senza chiavi): la prima volta qualche minuto, poi solo le barre nuove |
| `ksb backtest STRATEGIA SIMBOLO TIMEFRAME PERIODO` | backtest di una strategia con i parametri attuali, es. `ksb backtest rotation tutti 1d 2y` (vedi [Ricerca e backtest](#ricerca-e-backtest)) |
| `ksb walkforward` | analisi walk-forward delle strategie, con report e grafici (vedi [Ricerca e backtest](#ricerca-e-backtest)) |

In Docker engine, guardian e telegram sono servizi: `docker compose up -d` li avvia,
`docker compose stop` li ferma, `docker compose restart engine` ne riavvia uno,
`docker compose logs --tail 100 engine` mostra le ultime righe. In sviluppo girano finché non li
fermi con Ctrl-C (o SIGTERM), ognuno nel suo terminale. Seguono da soli la modalità salvata nel
database: dopo un `ksb mode` il guardian si adegua senza riavvio. La modalità si cambia più
comodamente da Telegram (`/mode`), con l'engine acceso; da terminale serve l'engine fermo
(`docker compose stop engine`, il comando, poi `docker compose start engine`).

Esempio in paper, sul VPS con il bot acceso (strategia `manual` delle impostazioni di esempio):

```bash
docker compose run --rm ksb signal inject buy BTC/USDC --strategy manual --price PREZZO --stop STOP
```

```bash
docker compose run --rm ksb status
```

```bash
docker compose run --rm ksb signal inject close BTC/USDC --strategy manual
```

Nel comando `buy`, `PREZZO` è quello di mercato del momento (con il punto per i decimali) e `STOP`
sta tra lo 0,3% e il 20% più in basso: un prezzo lontano dal mercato viene scartato dal Validator.
In sviluppo gli stessi comandi si lanciano senza `docker compose run --rm`, dopo `ksb db upgrade` e
con `ksb engine` e `ksb guardian` accesi in due terminali. In paper il capitale compare al primo
avvio dell'engine, preso da `paper.initial_balance`. Con le impostazioni di esempio l'engine fa
girare anche la strategia `rotation` (vedi [Strategie](#strategie)).

Sul testnet di Binance alcune coppie in USDC possono mancare: in quel caso usa un file di
configurazione con `quote_asset: USDT` e simboli in USDT.

## Strategie

Cinque strategie, una classe ciascuna in `src/ksb/strategies/`, con i parametri nella sezione
`strategies` di `config/settings.yaml`. Logica, regimi in cui funzionano e in cui falliscono,
risultati in-sample e out-of-sample, classifica e portafoglio: [docs/STRATEGIES.md](docs/STRATEGIES.md).

| Nome | Tipo | Timeframe | Esito out-of-sample | Nel file di esempio |
|---|---|---|---|---|
| `rotation` | rotazione per forza relativa con filtro su BTC (proposta mia) | 1d | buona, prima in classifica | **accesa** |
| `trend` | trend following, incrocio di EMA con filtro ADX | 4h | buona | spenta |
| `breakout` | canale di Donchian con conferma sui volumi | 1d | buona | spenta |
| `momentum` | momentum multi-timeframe | 4h | buona sulla carta, ma fragile | spenta |
| `reversion` | mean reversion, Bollinger Bands + RSI | 4h | scartata: perde | spenta |

La raccomandazione è di partire con la sola `rotation`, in paper trading, per qualche mese.

### Come girano

- Le strategie accese girano dentro l'engine, senza processi in più. Alla chiusura di ogni barra
  del loro timeframe (in UTC, più 15 secondi perché la candela sia definitiva) l'engine scarica le
  candele chiuse e calcola i segnali, con lo stesso codice del backtest. La `rotation` calcola una
  volta al giorno, alle 00:00 UTC (le 01:00 in Italia, le 02:00 con l'ora legale).
- In paper le candele sono quelle vere di Binance (dati pubblici). Sul testnet sono quelle del
  testnet, con prezzi e volumi poco realistici: lì le strategie servono a collaudare il flusso, non a
  giudicare i segnali.
- I segnali hanno sorgente `internal` e passano da Validator e Risk Manager come tutti gli altri:
  pausa, kill switch e limiti di rischio valgono anche per loro.
- **Ingressi solo su barre fresche.** Se il calcolo arriva tardi (exchange lento, engine fermo o
  occupato) oltre `sources.internal.max_age_seconds` dalla chiusura della barra, meno 30 secondi di
  margine, l'ingresso non parte e ricevi un avviso: comprare su un segnale vecchio vuol dire
  comprare a un altro prezzo.
- **Uscite sempre.** Le uscite si calcolano anche in ritardo e anche con la strategia spenta. Dopo
  un riavvio l'engine guarda le ultime 10 barre chiuse dopo l'ingresso, così un segnale d'uscita
  arrivato mentre era fermo non va perso; una chiusura non riuscita si ritenta alla barra dopo.
- **Accendere e spegnere**: con `enabled` nel file (vale al riavvio dell'engine) o con
  `/strategies` da Telegram (vale subito). Spegnere ferma solo i nuovi ingressi: le posizioni aperte
  restano protette dal loro stop e la strategia continua a gestirne l'uscita. Per questo una
  strategia con posizioni aperte va spenta, non tolta dal file: tolta, le sue posizioni restano
  protette dallo stop, ma nessuno ne calcola più l'uscita (si chiudono con `/close`). Lo stesso
  vale per un simbolo tolto dal paniere mentre c'è una posizione aperta.
- Un errore interno di una strategia non ferma le altre né l'engine: ricevi un allarme e il calcolo
  si ripete dopo 15 secondi.
- Ogni strategia usa tutto il paniere (`symbols`), salvo una lista `symbols` sua. Una strategia con
  parametri sbagliati, o accesa con la sorgente `internal` spenta, blocca l'avvio dell'engine con il
  motivo.

### Ricerca e backtest

Comandi da terminale senza database né chiavi: usano i dati pubblici di Binance e girano anche sul
tuo PC. Le candele vanno in `data/candles`, report e grafici in `reports/`. Sul VPS si lanciano
come gli altri, con `docker compose run --rm ksb` davanti.

1. Scarica lo storico, una volta (qualche minuto; le volte successive solo le barre nuove):

   ```bash
   ksb data download
   ```

   Per l'analisi si usano le stesse monete quotate in USDT (`research.history_quote`): le coppie in
   USDC hanno uno storico continuo solo dal 2023-2024. Il confronto tra le due serie è in
   docs/STRATEGIES.md.

2. Backtest di una strategia con i parametri attuali del file, sull'ultimo periodo:

   ```bash
   ksb backtest rotation tutti 1d 2y
   ```

   Gli argomenti: il nome della strategia (anche spenta); il simbolo (`BTC`, `BTC/USDC` o `tutti`
   per tutto il paniere); il timeframe; il periodo (`30d`, `12w`, `6m`, `2y`, da 7 giorni a 10
   anni). Stampa il report (ROI, CAGR, Sharpe, Sortino, Calmar, drawdown massimo, profit factor,
   win rate, trade, esposizione media, segnali non eseguiti) e salva il grafico dell'equity.
   `--update` aggiorna prima le candele, `--chart FILE` sceglie dove salvare il grafico. Simula
   costi, limiti di rischio e di perdita del bot su un conto di `paper.initial_balance`. Non è una
   prova out-of-sample, perché i parametri attuali sono stati scelti su quei dati: serve a vedere
   cosa fa una strategia, non a stimarne il rendimento futuro.

3. Analisi walk-forward completa, da rifare ogni sei mesi (la prossima: giugno 2027):

   ```bash
   nice ksb walkforward
   ```

   Richiede circa 600 MB di RAM e qualche minuto; `nice` la tiene a bassa priorità (su Windows si
   lancia senza `nice`). Sul VPS, accanto al bot:

   ```bash
   docker compose run --rm --entrypoint nice ksb -n 10 python -m ksb.cli walkforward
   ```

   Scrive in `reports/walkforward-DATA-ORA/` il report (`report.md`) con i grafici: risultati
   in-sample e out-of-sample, classifica, correlazione, portafoglio e i "Parametri per l'uso dal
   vivo". Questi vanno copiati in `config/settings.yaml`, poi si riavvia l'engine.
   `--strategy NOME` limita l'analisi a una strategia.

Prima di attivare una strategia dal vivo: qualche mese in paper, confrontando ogni mese i suoi trade
con `ksb backtest` sullo stesso periodo. Se divergono, ci si ferma e si cerca il motivo.

## Bot Telegram

Il bot è il pannello di controllo: comandi, conferme con pulsanti e notifiche. È un processo a sé
(`ksb telegram`), accanto a engine e guardian, e **non ha le chiavi dell'exchange**: legge dal
database e affida all'engine tutto ciò che tocca gli ordini.

### Creazione e accesso

1. In Telegram apri **@BotFather**, invia `/newbot` e scegli nome e username (deve finire in `bot`).
   BotFather risponde con il token del bot: mettilo nel file cifrato. Sul VPS:

   ```bash
   docker compose run --rm ksb secrets set KSB_TELEGRAM_BOT_TOKEN
   ```

   Il token non va mai nel file YAML né in chat: chi lo ha può farsi passare per il tuo bot. Se
   trapela, in BotFather usa `/revoke`, metti quello nuovo con lo stesso comando, poi
   `docker compose run --rm ksb unlock` e `docker compose restart telegram guardian`.
2. Trova il tuo user ID (un numero, non lo username). In `config/settings.yaml` metti per ora
   `allowed_user_ids: [1]`, avvia il bot (`docker compose up -d`) e scrivi `/start` al tuo bot. Il
   bot non risponde, ma nei log compare una riga `telegram_update_ignored` con
   `"user_id": 123456789`: quel numero è il tuo ID.

   ```bash
   docker compose logs telegram | grep telegram_update_ignored
   ```

3. Scrivi il tuo ID in `allowed_user_ids` (es. `[123456789]`) e riavvia il bot
   (`docker compose restart telegram`): ora `/start` risponde con l'elenco dei comandi.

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
| `/mode paper\|testnet\|live` | cambia modalità, se non c'è nulla di aperto; per live, prima del cambio l'engine controlla chiave API, simboli e saldo (vedi [Prima del live](#prima-del-live)) | per live, due |
| `/backtest STRATEGIA SIMBOLO TIMEFRAME PERIODO` | backtest con i parametri attuali (es. `/backtest rotation tutti 1d 2y`): report e grafico dell'equity | no |

- **Conferme**: due pulsanti sotto la domanda, validi 60 secondi e solo per chi ha dato il comando.
  Un secondo tocco non fa nulla.
- **Comandi in ritardo**: un comando che arriva al bot con più di 60 secondi di ritardo (bot fermo,
  rete assente) viene ignorato, tranne `/pause`. Un tocco vecchio non deve agire.
- **Esecuzione**: chiusure, annullamenti, cambio di modalità e `/resume` del kill switch li esegue
  l'engine, l'unico processo che manda ordini (il guardian ha le chiavi solo per annullare gli
  ordini d'ingresso in emergenza). Il bot li mette in coda e ti scrive l'esito. Se l'engine non li
  prende entro 60 secondi scadono senza effetti: un `/closeall` rimasto in coda non parte un'ora
  dopo.
- **Uscite**: sempre consentite, anche in pausa o con il kill switch.
- **`/resume`**: quando toglie il kill switch o il blocco per drawdown, i limiti di perdita ancora
  superati ripartono dall'equity del momento, altrimenti scatterebbero di nuovo al controllo
  successivo.
- **`/backtest`**: è lo stesso `ksb backtest` (vedi [Ricerca e backtest](#ricerca-e-backtest)),
  lanciato dal bot in un processo a parte, a bassa priorità e senza i segreti del bot. Aggiorna
  prima le candele: fai `ksb data download` una volta, altrimenti il primo backtest scarica tutto lo
  storico. Uno alla volta, al massimo 10 minuti; nel frattempo
  gli altri comandi rispondono normalmente.

### Notifiche

Il bot ti scrive quando:

- arriva un segnale, viene scartato o va in errore;
- un ordine viene eseguito, o rifiutato;
- scatta uno stop o un target, o una posizione si chiude;
- engine, exchange o riconciliazione hanno problemi;
- una strategia salta gli ingressi di una barra calcolata in ritardo, o va in errore;
- scatta il kill switch o il blocco per drawdown. Il blocco scatta al −15% dal massimo, o poco
  prima se il bot non ha posizioni e il margine rimasto è meno di mezzo trade (dettagli in
  [Architettura](docs/ARCHITECTURE.md), §5.3).

Ogni mattina manda anche il **report giornaliero** (`telegram.daily_report_time`, predefinito 08:00
ora italiana; `null` per non riceverlo). Più messaggi ravvicinati arrivano come un unico messaggio;
avvisi ed errori partono subito. Se il bot è fermo o Telegram non risponde, le notifiche aspettano
nel database e partono appena possibile. Se il bot tace per più di 2 minuti, il guardian ti avvisa
direttamente: i suoi allarmi non passano dal bot.

## Chiave API di Binance

Serve solo per il live. Creala il più tardi possibile ([guida passo passo](docs/GUIDA.md), passo 9):
una chiave che non esiste non può essere rubata.

1. Su binance.com: profilo → **Gestione API** (API Management) → **Crea API**, tipo **generata dal
   sistema** (System generated). Dalle un nome (per esempio `kalarz-bot`) e completa la verifica di
   sicurezza.
2. Copia **API Key** e **Secret Key**: il secret si vede una volta sola. Non incollarli in chat, in
   email o in file in chiaro.
3. In **Modifica restrizioni** (Edit restrictions):
   - **Enable Reading**: acceso (lo è sempre);
   - **Enable Spot & Margin Trading**: acceso. Il nome comprende il margine, ma il bot fa solo spot;
   - **Enable Withdrawals**: **spento**;
   - tutte le altre voci spente: Enable Margin Loan, Repay & Transfer, Enable Futures, Enable
     European Options, Permits Universal Transfer, Enable Symbol Whitelist e qualsiasi voce nuova;
   - accesso per IP: **Restrict access to trusted IPs only (Recommended)**, con l'IP del VPS (lo
     stesso di `ssh root@IP_DEL_VPS`). Salva.
4. Sul VPS metti le due chiavi nel file cifrato (chiede la passphrase, poi le chiavi), sblocca e
   riavvia engine e guardian:

   ```bash
   docker compose run --rm ksb secrets set KSB_BINANCE_API_KEY KSB_BINANCE_API_SECRET
   ```

   ```bash
   docker compose run --rm ksb unlock
   ```

   ```bash
   docker compose restart engine guardian
   ```

Il bot legge da Binance i permessi della chiave prima di passare a live e a ogni avvio in live:
rifiuta una chiave che può prelevare, trasferire fondi, usare margine, futures o opzioni, o che
funziona da qualsiasi IP, e dice cosa cambiare. Se a un avvio in live Binance non risponde a quel
controllo, l'engine parte lo stesso, ti avvisa e ricontrolla all'avvio successivo.

Con l'IP limitato una chiave rubata non funziona fuori dal VPS. Se il VPS cambia IP (nuovo VPS,
cambio del provider) aggiorna l'IP sulla chiave, altrimenti Binance rifiuta ogni richiesta del bot
(`Invalid API-key, IP, or permissions for action`). Se la chiave trapela, cancellala su Binance e
creane una nuova.

## Prima del live

Il passaggio a live è una lista di controlli: alcuni li fa il bot, gli altri li fai tu. Il percorso
completo, in ordine, è nella [guida passo passo](docs/GUIDA.md), passo 9.

**Li fa il bot**, prima di cambiare modalità (da Telegram con `/mode live`, o da terminale con
`ksb mode live`):

- niente posizioni né ordini aperti nella modalità di adesso;
- la chiave del conto reale può solo leggere e fare trading spot, solo dall'IP del VPS (vedi
  [Chiave API di Binance](#chiave-api-di-binance));
- Binance risponde con quelle chiavi e tutti i simboli del paniere sono quotati;
- due conferme: su Telegram due pulsanti; da terminale le parole `live` e `denaro reale`, scritte a
  mano.

Se un controllo non passa, la modalità non cambia e il motivo ti arriva per iscritto. Al primo
passaggio il capitale del bot in live è zero: il bot non apre niente finché non registri un
capitale con `ksb capital deposit IMPORTO`, mai oltre il saldo libero in USDC del conto.

**Li fai tu:**

- almeno due mesi di paper senza anomalie non spiegate, con i confronti mensili tra paper e
  backtest a posto;
- la [prova sul testnet](#prova-sul-testnet) ripetuta con la versione definitiva del bot;
- su Binance, il pagamento delle commissioni con BNB **spento**: BNB è nel paniere, e commissioni
  pagate in BNB consumerebbero il BNB delle posizioni del bot (la riconciliazione bloccherebbe il
  simbolo);
- sul conto spot solo i soldi destinati al bot: il resto nel portafoglio Funding, che la chiave non
  può toccare (non ha il permesso di trasferire);
- il VPS protetto, con accesso SSH solo con chiave e firewall ([docs/INSTALL.md](docs/INSTALL.md),
  passo 2), e con almeno 2 GB di RAM;
- un capitale iniziale piccolo e, nelle prime settimane, il rischio per trade ridotto
  (`/risk risk_per_trade_pct 0.5`);
- `trend` spenta, salvo una decisione diversa presa con i dati del paper;
- sui primi trade reali, la quantità in `/positions` uguale a quella su Binance. Binance trattiene
  la commissione d'acquisto nella moneta comprata (compri 0,01 BTC, ne ricevi 0,00999): il bot ne
  tiene conto, ma va verificato con i trade veri. Se non torna: `/pause`, poi capire perché.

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

**Schema del database.** Le migrazioni stanno in `src/ksb/db/migrations/versions/`: una modifica ai
modelli richiede una migrazione nuova, e un test controlla che le migrazioni producano esattamente
lo schema dei modelli.

**Immagine Docker.** Installa le dipendenze da `docker/requirements.lock`: versioni esatte, ogni
file controllato con il suo hash. Per aggiornarle, rigenera il file con il comando scritto in cima
al file stesso, ricostruisci l'immagine e fai girare i test dentro l'immagine, con le versioni che
userà il VPS (`-e KSB_TEST_PG_URL=...` per i test su PostgreSQL). Il contenitore di prova è usa e
getta: i pacchetti dei test non entrano nell'immagine.

```bash
docker compose build --pull
```

```bash
docker run --rm --user 0 --network host -v "$PWD:/src:ro" -w /src --entrypoint sh ksb:local -c 'pip install -q pytest jsonschema rfc3339-validator && python -m pytest -q -p no:cacheprovider'
```
