# Database

PostgreSQL 16 in produzione, SQLite in sviluppo e nei test. Modelli SQLAlchemy 2.0 in
`src/ksb/db/models.py`, tipi di colonna in `src/ksb/db/types.py`. I test in `tests/db/` girano su
entrambi i database.

## Relazioni principali

```mermaid
erDiagram
  signals ||--o{ risk_decisions : "valutato in"
  commands ||--o{ risk_decisions : "valutato in"
  signals |o--o{ positions : "apre o chiude"
  risk_decisions |o--o{ positions : "autorizza"
  positions ||--|{ orders : "ha"
  risk_decisions |o--o{ orders : "autorizza"
  orders ||--o{ fills : "eseguito in"

  signals {
    bigint id PK
    string mode
    string dedup_key UK
    string fingerprint
    string source
    string external_id
    string strategy
    string symbol
    string action
    decimal price
    decimal stop_loss
    decimal take_profit
    string timeframe
    timestamptz signal_ts
    string status
  }
  risk_decisions {
    bigint id PK
    bigint signal_id FK
    bigint command_id FK
    bool approved
    json checks
    json inputs
    decimal risk_amount
    decimal quantity
    string config_hash
  }
  positions {
    bigint id PK
    string mode
    string venue
    string strategy
    string symbol
    string status
    decimal quantity
    decimal avg_entry_price
    decimal stop_loss
    decimal realized_pnl
    int version
  }
  orders {
    bigint id PK
    string client_order_id UK
    string exchange_order_id
    bigint position_id FK
    string role
    string order_type
    string status
    decimal quantity
    decimal filled_quantity
    int version
  }
  fills {
    bigint id PK
    bigint order_id FK
    string exchange_trade_id
    decimal price
    decimal quantity
    decimal fee
    string fee_asset
  }
  commands {
    bigint id PK
    bigint user_id
    string name
    string status
    timestamptz expires_at
  }
```

Le altre tabelle (`system_state`, `equity_snapshots`, `capital_events`, `notifications`, `events`,
`heartbeats`, `runtime_settings`) non hanno chiavi esterne.

## Tabelle

| Tabella | A cosa serve | Vincoli importanti |
|---|---|---|
| `signals` | ogni segnale ricevuto, valido o no, con il payload originale (senza segreti) e l'esito | `dedup_key` UNIQUE; indici per la coda e per la ricerca del fingerprint |
| `risk_decisions` | esito del Risk Manager con tutti gli input: equity, rischio aperto, prezzi, limiti, hash della configurazione | deve riferirsi a un segnale o a un comando |
| `positions` | posizione di una strategia su un simbolo; quantità al netto delle commissioni pagate nell'asset base; costo di carico (`cost_basis_quote`, commissioni comprese) e massimo dal quale parte il trailing stop (`trail_high`) | **una sola posizione non chiusa per (mode, venue, strategy, symbol)**; `closed_at` obbligatorio se chiusa; versione per il locking ottimistico |
| `orders` | ogni ordine, salvato prima dell'invio, con ruolo, stato e tentativi | `client_order_id` UNIQUE; la posizione deve esistere; versione |
| `fills` | ogni esecuzione con prezzo, quantità e commissione (e la valuta della commissione) | UNIQUE su (mode, venue, symbol, exchange_trade_id): importare due volte lo stesso trade non ha effetto |
| `equity_snapshots` | equity ogni 5 minuti, calcolata dall'engine e, separatamente, dal guardian | indice su (mode, ts) |
| `capital_events` | depositi, prelievi, cambi del capitale assegnato | così non vengono scambiati per PnL |
| `system_state` | una sola riga: modalità, pausa, kill switch (`halted_until`), blocco per drawdown (`locked`) | `CHECK (id = 1)`; versione |
| `commands` | comandi da Telegram con la loro conferma: eseguiti dall'engine (ordini, modalità, /resume) o dal bot stesso (fine della pausa, limiti, strategie) | scadenza obbligatoria (`expires_at`); token di conferma UNIQUE |
| `notifications` | coda dei messaggi Telegram (outbox), con retry | indice su stato e data |
| `events` | registro append-only dei cambi di stato: chi, cosa, quando | indici per data e per entità |
| `heartbeats` | ultimo segno di vita di ogni processo | una riga per componente |
| `runtime_settings` | valori cambiati a runtime (/risk, /strategies), sempre entro i limiti rigidi del file YAML | chiave primaria testuale |

## Scelte di progetto

- **Decimali esatti.** `NUMERIC(38, 18)` su PostgreSQL e testo su SQLite, che non ha un tipo decimale
  (SQLAlchemy passerebbe per i float). I valori che non ci stanno vengono rifiutati invece di essere
  arrotondati, su entrambi i database, così sviluppo e produzione si comportano allo stesso modo. I
  float vengono rifiutati: un float che arriva al database è un bug a monte.
- **Date sempre in UTC con fuso.** Le date senza fuso vengono rifiutate.
- **Enum come stringhe con vincolo `CHECK`**, non come enum nativi di PostgreSQL: più facili da far
  evolvere e con lo stesso comportamento su SQLite.
- **Colonna `mode`** (paper, testnet, live) in tutte le tabelle operative. Ogni query la filtra, e il
  cambio di modalità è permesso solo senza posizioni aperte.
- **Indice univoco parziale sulle posizioni.** È l'ultima barriera contro i doppi ingressi: anche due
  processi che ci provano nello stesso istante non possono superarla.
- **Locking ottimistico** (`version`) su posizioni, ordini e stato del sistema. Chi aggiorna una riga
  cambiata nel frattempo da un altro processo riceve un errore invece di sovrascriverla.
- **Vincoli `CHECK` numerici** (quantità maggiori di zero e simili) solo su PostgreSQL: su SQLite i
  decimali sono testo e il confronto numerico non funzionerebbe.
- **Candele e dati storici** non stanno nel database ma in file Parquet, molto più efficienti per le
  serie storiche.
- **Migrazioni**: Alembic, dalla Fase 5 (`src/ksb/db/migrations/`). La revisione 0001 è lo schema
  delle Fasi 1-4: un database creato prima, se corrisponde ai modelli, viene adottato così com'è.
  Ogni cambio di schema è una migrazione nuova, e i processi non partono su un database di una
  revisione diversa da quella del codice (`ksb db upgrade`).
- **`events` append-only**: il codice aggiunge righe e non ne modifica né cancella. Il database non
  lo impone ancora: l'utente del bot è proprietario delle tabelle, e togliergli `UPDATE` e `DELETE`
  (o un trigger che li rifiuti) è rimasto fuori dalla Fase 5. È tra le proposte aperte.
- **Nomi dei vincoli** generati da una convenzione fissa (`uq_`, `ck_`, `fk_`, `ix_`), così le
  migrazioni future sono prevedibili.
