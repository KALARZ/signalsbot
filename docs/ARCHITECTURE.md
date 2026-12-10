# Architettura

Versione 0.3, 9 dicembre 2026: aggiornata alla fine della Fase 4. La versione 0.1 è stata approvata
il 3 dicembre; le differenze rispetto a quella sono elencate in §13.

Documenti collegati: [formato del segnale](SIGNAL_SPEC.md), [database](DATABASE.md),
[strategie](STRATEGIES.md).

## 1. Priorità e principi

L'ordine delle priorità è **sicurezza del capitale > correttezza dell'esecuzione > rendimento**.
Ne derivano sette regole che valgono per tutto il sistema:

1. **Fail-closed.** Se un controllo non si può fare (database irraggiungibile, prezzo mancante,
   stato incoerente) non si aprono posizioni. Uscite e riduzioni di rischio restano sempre permesse.
2. **Lo stop sta sull'exchange.** Ogni posizione aperta ha uno stop loss che risiede su Binance, non
   nel bot: se bot, VPS o rete si fermano, lo stop continua a proteggere la posizione.
3. **Prima si salva, poi si invia.** Ogni ordine viene scritto nel database con il suo
   `client_order_id` prima di essere inviato. Un ordine "inviato ma senza risposta" si ritrova
   sempre e non viene mai duplicato.
4. **Un solo scrittore di ordini.** Solo l'Execution Engine invia ordini, uno alla volta. Il
   guardian può soltanto cancellare ordini d'ingresso.
5. **Riconciliare prima di operare.** All'avvio e a intervalli regolari lo stato locale viene
   confrontato con quello reale dell'exchange. Finché i due non coincidono, niente nuovi ingressi.
6. **Stesso codice in backtest e live.** Strategie e calcolo della size sono le stesse classi nei
   due ambienti.
7. **Paper di default.** Il live si attiva solo con doppia conferma e dopo i controlli pre-live.

## 2. Decisioni concordate

| Tema | Decisione |
|---|---|
| Mercato | Crypto, **solo spot, solo long** |
| Exchange | Binance; residente UE |
| Valuta di quotazione | USDC (coppie `BASE/USDC`). Risultati in dollari: il cambio EUR/USD resta fuori dal PnL del bot |
| Capitale | conto piccolo; l'importo sta solo nella configurazione del server, non nel repository |
| Conto Binance | non dedicato al bot (regole in §12) |
| Commissioni | pagate nell'asset ricevuto, senza sconto BNB |
| Timeframe | 1h, 4h, 1d |
| Simboli | paniere fisso di 8 coin: BTC, ETH, SOL, XRP, NEAR, BNB, LINK, DOGE (scelto in Fase 4) |
| Rischio per trade | 1% (0,5% nel primo periodo live, se vuoi) |
| Kill switch | perdita del 3% su 24 ore o del 6% su 7 giorni |
| Blocco totale | −15% dal massimo dell'equity, o a meno di mezzo trade da lì senza posizioni aperte; ripartenza solo manuale |
| Rischio aperto totale | massimo 3% |
| Reazione del kill switch | (A) blocca i nuovi ingressi e cancella quelli pendenti; le posizioni restano protette dai loro stop |
| Hosting | VPS in UE; dopo un riavvio il bot resta fermo finché non lo sblocchi con la passphrase |
| Sorgenti al go-live | solo strategie interne. Webhook TradingView e provider esterni pronti ma spenti |

## 3. Processi e moduli

```mermaid
flowchart LR
  subgraph EXT["Sorgenti esterne - spente al go-live"]
    TV["TradingView<br/>webhook"]
    PR["Provider esterni<br/>webhook / API"]
  end

  subgraph VPS["VPS in UE - processi in Docker Compose"]
    API["api<br/>FastAPI"]
    subgraph ENG["engine - unico scrittore di ordini"]
      SE["Strategy Engine"]
      VAL["Signal Validator"]
      RM["Risk Manager"]
      EX["Execution Engine"]
      REC["Riconciliazione"]
      PF["Portfolio e PnL"]
    end
    GD["guardian<br/>kill switch e watchdog"]
    TG["telegram<br/>bot e notifiche"]
    BT["backtest<br/>processo figlio del bot"]
    DB[("PostgreSQL<br/>sul VPS, fuori da Docker")]
  end

  BX["Binance spot"]
  ME["Tu, da Telegram"]

  TV --> API
  PR --> API
  API -->|"salva il segnale"| DB
  BX -->|"candele chiuse"| SE
  SE -->|"salva il segnale"| DB
  DB -->|"coda dei segnali"| VAL
  VAL --> RM --> EX
  EX -->|"ordini"| BX
  REC <-->|"stato reale"| BX
  EX --> PF
  PF --> DB
  GD <-->|"stato e limiti"| DB
  GD -->|"solo cancellazione ingressi"| BX
  TG <-->|"comandi e notifiche"| DB
  ME <--> TG
  GD -.->|"allarmi diretti"| ME
  TG -->|"/backtest"| BT
  BX -->|"candele pubbliche"| BT
```

Tutti i processi usano lo stesso pacchetto Python (`ksb`) e la stessa immagine Docker, con
entrypoint diversi: `ksb engine`, `ksb guardian`, `ksb api` e `ksb telegram`. Lo stesso comando
`ksb` offre anche le operazioni da terminale (segreti, database, modalità, capitale, stato, dati
storici, backtest: vedi il README), lanciate con `docker compose run --rm ksb`.

Sul VPS i processi girano con Docker Compose (`compose.yaml`): un container per processo, utente
non privilegiato, filesystem in sola lettura, nessuna capability, rete dell'host (PostgreSQL e
l'API ascoltano solo su 127.0.0.1). Docker li riavvia se cadono e all'avvio del VPS, dove aspettano
lo sblocco dei segreti (§7). PostgreSQL sta sul VPS fuori da Docker: lo installa e lo aggiorna
Ubuntu, e il backup giornaliero lo legge con `pg_dump`. Installazione, aggiornamenti e ripristino:
[INSTALL.md](INSTALL.md).

| Processo | Contiene | Perché è separato |
|---|---|---|
| `engine` | Strategy Engine, Signal Validator, Risk Manager, Execution Engine, monitor degli ordini, riconciliazione, PnL | È il cuore e l'unico che invia ordini |
| `guardian` | kill switch, watchdog, controllo dei limiti di perdita | Deve funzionare anche se l'engine è bloccato o in errore |
| `telegram` | bot (polling), conferme, invio delle notifiche, report giornaliero | Il pannello di controllo non deve dipendere dall'engine; non ha le chiavi dell'exchange |
| `api` | webhook FastAPI per TradingView e provider | È l'unico processo raggiungibile da Internet: **spento di default** |
| backtest | un backtest lanciato con /backtest: processo figlio di `telegram`, che dura quanto il calcolo | Calcolo pesante: gira a parte, a bassa priorità, senza segreti e per al massimo 10 minuti (§5.8) |
| PostgreSQL | database, sul VPS ma fuori da Docker; raggiungibile solo da 127.0.0.1 | Unica fonte di verità |

I processi comunicano solo attraverso PostgreSQL: l'engine controlla le tabelle ogni 2 secondi
(polling, senza `LISTEN/NOTIFY`, che non aggiungerebbe nulla con qualche segnale all'ora). Niente
Redis o code di messaggi: un componente in meno è un guasto in meno.

La modalità (paper, testnet, live) sta nel database, non in un flag. Engine e guardian la leggono
all'avvio e la ricontrollano a ogni passo: se cambia, o se il processo perde il suo lock, si
ricostruiscono da capo nello stesso processo (lock, controlli d'avvio, riconciliazione). Se il
database non risponde all'avvio, aspettano che torni.

Dato che al go-live non usi TradingView né provider esterni, il processo `api` resta spento: senza
un endpoint pubblico la superficie d'attacco è molto più piccola. Si accende con un flag di
configurazione quando servirà.

## 4. Flusso di un segnale

```mermaid
sequenceDiagram
  autonumber
  participant S as Sorgente
  participant DB as PostgreSQL
  participant V as Validator
  participant R as Risk Manager
  participant X as Execution
  participant B as Binance
  S->>DB: salva il segnale (dedup_key UNIQUE)
  DB-->>V: nuovo segnale in coda
  V->>DB: scartato con motivo, oppure valido
  V->>R: segnale valido
  R->>DB: decisione + posizione opening + ordine intent, in una transazione
  R->>X: piano: quantità, prezzo limite, stop, target
  X->>DB: ordine submitting
  X->>B: LIMIT IOC con newClientOrderId
  alt risposta ricevuta
    B-->>X: filled oppure expired, anche in parte
  else timeout, errore di rete o 5xx
    X->>DB: ordine unknown
    loop finché lo stato non è certo, al massimo 30 s
      X->>B: cerca l'ordine per origClientOrderId
    end
    B-->>X: stato reale, oppure ordine inesistente
  end
  X->>DB: fill + posizione open
  X->>B: OCO take profit + stop, oppure solo stop
  B-->>X: conferma
  X->>DB: ordini protettivi open + notifica
```

Se l'IOC scade senza esecuzioni, la posizione si chiude con motivo `not_filled` e non serve nessuna
protezione. Se Binance rifiuta l'ordine protettivo, si esce subito a mercato (§5.4).

## 5. I moduli

### 5.1 Signal Ingestion

- Le tre sorgenti producono lo stesso modello `Signal` v1 (`src/ksb/core/signal.py`), descritto in
  [SIGNAL_SPEC.md](SIGNAL_SPEC.md). Ogni segnale viene salvato nella tabella `signals` prima di
  qualsiasi elaborazione: è l'inizio dell'audit trail.
- **Strategie interne**: il `signal_id` è deterministico (strategia, simbolo, timeframe, chiusura
  della barra, azione). Rielaborare la stessa barra, dopo un riavvio o un retry, non crea doppioni.
- **TradingView**: `POST /webhooks/tradingview`. TradingView non permette header personalizzati, quindi
  il secret sta nel corpo JSON: viene confrontato a tempo costante e rimosso prima di salvare il
  payload. In più si può attivare l'allowlist degli IP pubblicati da TradingView. La risposta è
  immediata (TradingView chiude la connessione dopo pochi secondi): il segnale viene solo salvato, e
  l'elaborazione è asincrona.
- **Provider esterni**: `POST /webhooks/providers/{nome}`. Ogni provider è un adapter con un solo
  metodo (`parse(payload) -> Signal`) registrato per nome. Tutti si autenticano allo stesso modo:
  firma HMAC-SHA256 del corpo nell'header `X-KSB-Signature`, con un secret per provider
  (`KSB_PROVIDER_<NOME>_SECRET`). Un provider che manda già il formato v1 non richiede codice.
- **Protezioni dell'API**: corpo massimo 16 KB, rate limit per IP (separato per le due rotte) e per
  sorgente, validazione dello schema, risposta 200 anche ai duplicati (così il mittente non
  ritenta) e nessun dettaglio interno nei messaggi d'errore. Un segnale non valido riceve 422 con i
  nomi dei campi sbagliati, senza ripeterne i valori; con il database irraggiungibile la risposta
  è 503, così il mittente ritenta.

### 5.2 Signal Validator

Controlli in ordine; il primo che fallisce scarta il segnale, con il motivo salvato e notificato
(notifiche raggruppate per evitare raffiche):

1. **Schema**: già verificato all'ingresso dal modello Pydantic.
2. **Abilitazioni**: sorgente attiva, strategia registrata e attiva, simbolo nel paniere e
   negoziabile, timeframe abilitato (1h, 4h, 1d).
3. **Freschezza**: età entro il massimo della sorgente (per i webhook 120 s, configurabile),
   `expires_at` non superato, timestamp non nel futuro (tolleranza 5 s).
4. **Duplicati**, su tre livelli:
   - stesso `(source, signal_id)`: vincolo `UNIQUE` sul database, che regge anche a due richieste
     simultanee;
   - stesso contenuto (`fingerprint`) entro la durata di una barra: cattura i provider che
     reinviano lo stesso segnale con un ID nuovo. Non vale per i `close` interni: tutti i `close`
     hanno lo stesso contenuto, e le strategie del bot ne mandano uno solo per una posizione aperta
     e al massimo uno per barra; uno ripetuto meno di una barra dopo è il nuovo tentativo di una
     chiusura non riuscita (§5.5);
   - posizione o ingresso già presenti per la stessa strategia e lo stesso simbolo: indice univoco
     sul database (vedi §5.3).
5. **Distanza dello stop**: tra 0,3% e 20% del prezzo, configurabile. Uno stop troppo vicino
   produrrebbe una size enorme.
6. **Deriva del prezzo**: se il prezzo attuale si è già spostato di più del 25% della distanza tra
   prezzo e stop, il segnale è vecchio nei fatti, anche se il timestamp è recente.

Un segnale `close` riduce il rischio, quindi passa solo i controlli su sorgente, strategia (che
deve accettare quella sorgente), freschezza e duplicati: una strategia spenta, o un simbolo tolto
dal paniere, può ancora chiudere ciò che ha aperto. Una strategia tolta dal file, invece, non è più
riconosciuta: le sue posizioni restano protette dallo stop e si chiudono con /close.

Un segnale che non si può ancora decidere (manca il prezzo, l'exchange non risponde) resta in coda
e si riesamina al passo successivo, dove la freschezza decide se vale ancora. Un errore inatteso su
un segnale lo segna come `error`, con un allarme, e non blocca quelli dietro.

### 5.3 Risk Manager

Ogni ordine passa da qui, senza eccezioni. Le chiusure riducono il rischio, quindi vengono approvate
se la posizione esiste, anche con il kill switch attivo. Per un ingresso i controlli sono, in ordine:

1. **Stato del sistema**: pausa, kill switch, blocco per drawdown o riconciliazione non completata
   portano al rifiuto.
2. **Solo long**: su spot `sell` viene rifiutato.
3. **Niente piramidazione**: nessuna posizione o ingresso già aperti per (strategia, simbolo). Lo
   garantisce anche l'indice univoco parziale sulla tabella `positions`, che regge anche alle race
   condition.
4. **Size calcolata sul rischio** (formula sotto).
5. **Limiti**: numero di posizioni, notional per posizione, esposizione per asset, rischio aperto
   totale, budget di perdita rimasto su 24 ore e su 7 giorni, liquidità disponibile.
6. **Filtri dell'exchange**: quantità e notional minimi, step di quantità e tick di prezzo. Se dopo
   l'arrotondamento la size scende sotto il minimo, il trade si scarta. **Non si arrotonda mai per
   eccesso**: vorrebbe dire rischiare più del previsto.

Calcolo della size:

```text
prezzo_limite    = prezzo limite dell'IOC (§5.4): il peggiore a cui l'ingresso può essere eseguito
rischio_ammesso  = min( equity × rischio_per_trade,
                        rischio_aperto_massimo − rischio_aperto,
                        budget residuo di ogni limite di perdita: 24 ore, 7 giorni, drawdown )
perdita_unitaria = (prezzo_limite − stop)                   distanza dallo stop
                 + prezzo_limite × commissione              commissione d'ingresso
                 + stop × (commissione + slippage_stop)     uscita sullo stop, peggiorata
quantità         = min( rischio_ammesso / perdita_unitaria,
                        notional_massimo / prezzo_limite,
                        cassa_disponibile / (prezzo_limite × (1 + commissione)) )
                   arrotondata per difetto allo step di quantità
```

- Il calcolo usa il prezzo limite e non il prezzo scritto nel segnale: anche se l'ingresso viene
  eseguito al prezzo peggiore ammesso, il rischio non supera quello approvato.
- **Rischio aperto**: per ogni posizione, quanto si perderebbe dal prezzo attuale allo stop,
  commissioni e slippage stimato compresi. Gli ingressi già decisi ma non ancora conclusi (in
  volo, o con esito sconosciuto) tengono prenotati il loro rischio e la loro cassa.
- **Budget residuo** di un limite di perdita: quanto manca al limite, meno il rischio aperto. Così,
  anche se tutte le posizioni chiudessero sullo stop insieme, nessun limite verrebbe superato: il
  kill switch può scattare solo per gap o slippage oltre gli stop.

Su spot senza leva, con stop stretti scatta prima il limite di notional e il rischio effettivo
risulta inferiore all'1%. Per esempio, con lo stop a circa il 2% dal prezzo e il notional massimo
al 30% dell'equity si rischia circa lo 0,6%. È voluto, e va bene così.

**Equity del bot** = capitale assegnato (dai movimenti in `capital_events`) + PnL realizzato + PnL
non realizzato delle posizioni del bot. Il bot non usa e non vende mai crypto che non ha comprato
lui: le altre crypto sul conto restano fuori dai calcoli. Il conto non è dedicato al bot: vedi le
regole in §12.

**Limiti di perdita**: la perdita su 24 ore è l'equity attuale confrontata con quella di 24 ore
prima (stesso criterio su 7 giorni). Depositi e prelievi non contano come profitti o perdite. Il
blocco da 24 ore scade da solo 24 ore dopo l'attivazione, quello settimanale dopo 7 giorni, e con
/resume (che chiede conferma) puoi riprendere prima. Il blocco per drawdown (−15% dal massimo
dell'equity) si toglie solo a mano, con doppia conferma.

Il blocco per drawdown scatta anche un po' prima: quando il bot non ha posizioni e il margine sopra
il limite è meno di mezzo trade (meno dello 0,5% dell'equity, con il rischio per trade all'1%). Da
lì potrebbe aprire solo trade sempre più piccoli, finché nessuno passa più: resterebbe fermo senza
dirlo. Con una posizione aperta non scatta, perché la posizione può ancora riportare margine. Il
Risk Manager scarta già da subito gli ingressi in quella situazione, e le simulazioni applicano la
stessa regola.

Quando /resume toglie un blocco, ogni limite ancora superato riparte dall'equity del momento:
altrimenti il controllo successivo lo farebbe scattare di nuovo. Il nuovo punto di partenza è uno
snapshot dell'equity con `source` = `reset:` seguito dai limiti ripartiti (`d` 24 ore, `w` 7
giorni, `p` il massimo del drawdown): fa da riferimento finché la finestra non lo supera, e vale
sia per l'engine sia per il guardian. I limiti non superati continuano a contare come prima.

Parametri predefiniti:

| Parametro | Default | Limite rigido |
|---|---|---|
| Rischio per trade | 1% | 2% |
| Rischio aperto totale | 3% | 6% |
| Posizioni aperte | 5 | 10 |
| Notional per posizione | 30% dell'equity | 50% |
| Esposizione per asset | 40% dell'equity | 60% |
| Perdita su 24 ore (kill switch) | 3% | 5% |
| Perdita su 7 giorni (kill switch) | 6% | 10% |
| Drawdown dal massimo (blocco) | 15% | 25% |
| Distanza dello stop | 0,3%–20% | — |
| Slippage massimo d'ingresso | 0,5% | 1% |
| Riserva di cassa | 2% | — |

Il **limite rigido** è il massimo impostabile da Telegram con /risk; per superarlo bisogna
modificare il file di configurazione sul server. Così un tocco sbagliato dal telefono non può
portare il rischio al 10%.

Ogni decisione, approvata o no, viene salvata in `risk_decisions` con tutti gli input usati
(equity, rischio aperto, prezzi, limiti, hash della configurazione), così ogni scelta si può
ricostruire anche a distanza di mesi.

### 5.4 Execution Engine

Interfaccia astratta `BrokerAdapter`. Implementazioni:

- `BinanceAdapter`, per testnet e mainnet. Usa CCXT per firmare le richieste, distanziarle e
  conoscere gli URL del testnet, ma chiama gli endpoint REST di Binance con i metodi "raw" di CCXT
  invece di quelli unificati: il bot si basa sulla semantica esatta di Binance (client order id,
  LIMIT IOC, STOP_LOSS, liste OCO, esecuzioni nella risposta), che lo strato unificato rimaneggia.
  Gli errori si traducono qui, dallo stato HTTP e dal codice di Binance.
- `PaperAdapter`: l'exchange simulato, con regole e prezzi presi dai dati pubblici di Binance
  (senza chiavi) e lo stato salvato su file a ogni modifica.

Nei test si usa lo stesso exchange simulato, che riproduce errori di rete, timeout, rifiuti,
esecuzioni parziali e risposte perse.

#### Policy degli ordini (v1)

- **Ingressi: LIMIT IOC** con prezzo limite = ask × (1 + slippage massimo); per i segnali `limit`,
  il minore tra questo valore e il prezzo del segnale. Funziona come un ordine a mercato che però
  non paga mai più del limite, e non resta appeso: si risolve subito (eseguito, eseguito in parte o
  scaduto).
- **Protezione**: subito dopo l'esecuzione si piazza un OCO (take profit + stop) se c'è un target,
  altrimenti un solo stop. La quantità è quella effettivamente detenuta, arrotondata allo step. Si
  usa uno stop a mercato quando il simbolo lo permette: uno stop-limit, in un crollo, può restare
  ineseguito. Se il simbolo non lo permette, si usa uno stop-limit con il limite l'1% sotto lo stop
  (configurabile).
- **Uscite** (`close`, /close, /closeall): prima si cancellano gli ordini protettivi, poi si vende a
  mercato. Se la cancellazione fallisce perché lo stop è appena scattato, si verifica lo stato prima
  di vendere: la posizione potrebbe essere già chiusa, e non si vende due volte. Se è la vendita a
  essere rifiutata, o a restare senza esito dopo la procedura descritta sotto, lo stop viene
  ripiazzato subito: la posizione non resta senza protezione.
- **Trailing stop**: per ora lo sposta il bot. A ogni controllo degli ordini (ogni 15 secondi) lo
  stop sale dietro il bid più alto visto dall'ingresso, se il nuovo livello supera il vecchio di
  almeno lo 0,25%; non scende mai. Spostarlo vuol dire cancellare lo stop e piazzarne uno nuovo:
  per un istante la posizione resta senza stop, e se il nuovo non si può piazzare si esce a
  mercato, come dopo un ingresso. Il trailing nativo di Binance non si usa: si potrà valutare dopo
  la prova sul testnet.
- **Niente ingressi limit "appesi" (GTC)** nella v1. Su Binance spot non hanno una scadenza lato
  exchange: se l'engine si fermasse (o il VPS si riavviasse e restasse in attesa della passphrase)
  e l'ordine venisse eseguito, la posizione resterebbe senza stop per ore. Con gli IOC questo caso
  non può capitare.

#### client_order_id

Formato `KSB-<modo>-<ruolo>-<ULID>`, per esempio `KSB-L-E-01JEZ5Q7R3VX8M2K4T6W9YBCDF` (34
caratteri, compatibile con le regole di Binance). Codice: `src/ksb/core/ids.py`.

| Codice | Significato |
|---|---|
| modo `P` / `T` / `L` | paper / testnet / live |
| ruolo `E` | ingresso |
| ruolo `X` | uscita |
| ruolo `S` | stop loss |
| ruolo `G` | take profit |
| ruolo `O` | lista OCO (i due rami usano lo stesso ULID) |

Il ruolo si legge dall'exchange stesso: il guardian distingue gli ingressi (da cancellare) dalle
protezioni (da lasciare) anche senza database. Gli ordini senza prefisso `KSB-` sono tuoi e il bot
non li tocca mai.

#### Ordine inviato ma risposta persa

È il caso in cui molti bot aprono posizioni doppie o fantasma. La procedura:

1. L'ordine è già nel database, in stato `submitting` con il suo `client_order_id`, prima
   dell'invio.
2. Timeout, errore di rete o 5xx portano lo stato a `unknown`. **Non si reinvia mai alla cieca.**
3. Si cerca l'ordine su Binance per `origClientOrderId`, con backoff, per un periodo di grazia
   (circa 30 s). Se esiste, lo si adotta con lo stato reale. Se dopo il periodo di grazia non
   esiste, lo stato diventa `not_found`, e solo allora il Risk Manager può decidere un nuovo
   tentativo, con un ID nuovo.
4. Nel frattempo non parte nessun altro ordine per quel simbolo.
5. La riconciliazione periodica copre il caso residuo di un ordine che compare in ritardo.

Un dettaglio di Binance rende indispensabile il punto 3: `newClientOrderId` è unico solo tra gli
ordini **aperti**. Un ordine già eseguito non impedisce un nuovo invio con lo stesso ID, quindi
l'ID da solo non rende sicuro un retry.

#### Errori e retry

| Errore | Trattamento |
|---|---|
| Lettura (GET) fallita | al massimo 3 tentativi, con backoff esponenziale e jitter |
| Invio di un ordine: timeout, rete, 5xx | esito sconosciuto: procedura qui sopra, mai retry cieco |
| 4xx di business (saldo, filtri, parametri) | esito certo: nessun retry, rifiuto salvato e notificato |
| 429, rate limit | tutte le richieste ferme per il tempo indicato da `Retry-After` (10 s se manca) |
| 418, IP bannato | tutte le richieste ferme per il tempo indicato (2 minuti se manca), niente ingressi per almeno 15 minuti, allarme critico |
| -1021, timestamp fuori finestra | risincronizzazione dell'orologio. Una lettura si ripete subito; un ordine risulta rifiutato (motivo `clock`): un ingresso non si ripete, uno stop si ripiazza al controllo successivo |
| Errori consecutivi oltre una soglia | circuit breaker: niente ingressi per 15 minuti e allarme |

Timeout delle richieste 10 secondi; `recvWindow` 5 secondi, così un ordine che arriva in ritardo
viene rifiutato da Binance invece di essere eseguito tardi. Rate limit: CCXT con
`enableRateLimit`. Gli header di peso di Binance non si leggono: con timeframe da 1h in su il
volume di richieste è molto basso, e 429 e 418 fermano comunque tutte le richieste.

#### Esecuzioni parziali, stop rifiutati, commissioni

- **Parziali**: con gli IOC la parte non eseguita scade subito e si protegge la quantità eseguita.
  Se è sotto il minimo per piazzare uno stop, la si chiude subito a mercato (se possibile) e si
  notifica.
- **Stop che scatterebbe subito**: se dopo l'ingresso il prezzo è già sotto lo stop, Binance
  rifiuta l'ordine protettivo. La premessa del trade non vale più: uscita immediata a mercato e
  allarme.
- **Commissioni**: contabilizzate fill per fill, nella valuta in cui sono addebitate (asset base,
  quote o BNB). La quantità della posizione è al netto delle commissioni pagate nell'asset base. La
  polvere residua sotto lo step di quantità viene registrata e ignorata.
- **Aggiornamenti dall'exchange**: nella v1 polling REST (ogni 10–20 s per gli ordini aperti)
  invece dei websocket. Con gli stop residenti sull'exchange e timeframe da 1h in su, accorgersi di
  uno stop eseguito 20 secondi dopo non cambia nulla, e il polling è molto più semplice da rendere
  affidabile.

#### Riconciliazione e invarianti

Si esegue all'avvio, ogni 60 secondi e dopo ogni ordine `unknown`. Verifica cinque invarianti:

| | Invariante | Se è violato |
|---|---|---|
| I1 | Ogni posizione aperta ha uno stop attivo sull'exchange che copre tutta la quantità, e non di più | lo stop mancante viene ripiazzato subito, con allarme; uno stop che copre più della posizione venderebbe coin non del bot (il conto è condiviso), quindi viene cancellato e ripiazzato |
| I2 | Al massimo una posizione o un ingresso attivi per (strategia, simbolo) | impossibile per costruzione (indice univoco); se succede, allarme critico |
| I3 | Per ogni asset, saldo sull'exchange ≥ somma delle posizioni del bot | allarme, simbolo congelato |
| I4 | Ogni ordine `KSB-` aperto sull'exchange, della modalità corrente, esiste nel database | un ingresso sconosciuto viene cancellato; un altro ordine sconosciuto resta dov'è (potrebbe proteggere delle coin), il simbolo si blocca e arriva un allarme; un ordine dato per `not_found` che ricompare viene adottato; uno che il database considera concluso viene cancellato |
| I5 | Ogni posizione nasce da una decisione del Risk Manager registrata | allarme |

Fill che mancano nel database vengono importati. Tutto ciò che non si può sistemare in modo sicuro
porta la posizione in `needs_attention`, blocca quel simbolo e chiede il tuo intervento.

All'avvio l'engine non apre posizioni finché una riconciliazione non è completa, cioè finché
l'exchange non ha risposto a tutte le domande. I problemi trovati bloccano solo i simboli
coinvolti. Vale lo stesso dopo un errore in un passo che tocca gli ordini: niente nuovi ingressi
finché una riconciliazione non si completa. Protezioni e uscite non aspettano mai.

#### Macchina a stati degli ordini

```mermaid
stateDiagram-v2
  [*] --> intent
  intent --> submitting
  intent --> canceled: mai inviato, segnale scaduto o riavvio
  submitting --> filled: eseguito
  submitting --> expired: IOC scaduto, anche dopo un'esecuzione parziale
  submitting --> open: accettato
  submitting --> rejected: rifiuto esplicito 4xx
  submitting --> unknown: timeout, rete, 5xx
  unknown --> filled: trovato
  unknown --> expired: trovato
  unknown --> open: trovato
  unknown --> partially_filled: trovato
  unknown --> canceled: trovato
  unknown --> not_found: assente dopo il periodo di grazia
  open --> partially_filled
  open --> filled
  open --> canceled
  open --> expired
  partially_filled --> filled
  partially_filled --> canceled
  partially_filled --> expired
  filled --> [*]
  expired --> [*]
  canceled --> [*]
  rejected --> [*]
  not_found --> [*]
```

Gli stati `expired` e `canceled` possono avere una quantità eseguita maggiore di zero. Un ordine
ancora in `intent` dopo un riavvio non è mai partito, perché lo stato passa a `submitting` prima
dell'invio: lo si annulla senza interrogare l'exchange. Un ordine rimasto in `submitting` invece
potrebbe essere partito, e segue la procedura degli ordini `unknown`.

### 5.5 Strategy Engine

Logica, risultati e scelta delle strategie sono in [STRATEGIES.md](STRATEGIES.md). Qui come girano
nell'engine.

- **Strategie.** Ogni strategia è una classe (`src/ksb/strategies/`) con i parametri validati dal
  YAML e un metodo puro che riceve le barre chiuse e restituisce, barra per barra, prezzo,
  condizione d'ingresso, condizione d'uscita e stop (take profit e trailing facoltativi); in più una
  durata massima facoltativa (`max_bars`). Cosa farne in base alla posizione lo decidono le stesse
  regole nel backtest e dal vivo. Un test confronta i segnali calcolati dal vivo, con i soli dati
  disponibili a ogni chiusura, con quelli del backtest.
- **Quando.** È un passo del ciclo dell'engine, prima dei segnali in coda. A ogni chiusura di barra
  del timeframe di una strategia (in UTC), 15 secondi dopo perché la candela sia definitiva,
  l'engine scarica via REST le candele chiuse che servono, con il riscaldamento degli indicatori, e
  calcola i segnali. La candela in corso non viene mai usata. Se manca l'ultima barra (exchange in
  ritardo) o l'exchange dà errore, riprova ogni 15 secondi.
- **Ingressi solo su barre fresche.** Un `buy` parte solo se il calcolo avviene entro
  `sources.internal.max_age_seconds` dalla chiusura, meno 30 secondi di margine per il Validator;
  porta come istante la chiusura della barra. Oltre, gli ingressi di quella barra si scartano con
  un avviso, che manca solo per le barre già scadute all'avvio dell'engine.
- **Uscite sempre.** Un `close` si calcola anche in ritardo (con l'istante del calcolo, così passa
  il controllo di freschezza) e anche per una strategia spenta che ha ancora una posizione. Vale
  ogni segnale d'uscita delle ultime 10 barre chiuse dopo l'ingresso: un'uscita arrivata a engine
  fermo si recupera alla ripartenza, e una chiusura non riuscita si ritenta alla barra dopo. La
  durata massima si conta dall'istante del segnale d'ingresso.
- **Un segnale alla volta** per strategia e simbolo. Con un segnale in coda (`received`) non se ne
  crea un altro. Senza posizione si valuta solo l'ingresso; con una posizione aperta solo l'uscita;
  con una posizione in apertura, in chiusura o da controllare a mano, niente. Lo stato `approved`
  non conta come attesa: dopo un crash potrebbe restare così per sempre e bloccare la strategia,
  mentre lo stato della posizione copre già quel caso.
- **Identificativi deterministici.** L'ID del segnale deriva da strategia, simbolo, timeframe,
  barra e azione: un ricalcolo della stessa barra, anche dopo un riavvio, produce lo stesso ID e il
  database lo rifiuta come duplicato.
- **Isolamento.** Un'eccezione in una strategia si registra nei log, manda un allarme (al massimo
  uno ogni 10 minuti per strategia) e ripete il calcolo dopo 15 secondi; le altre strategie e il
  resto dell'engine proseguono.
- **Backtester e indicatori propri**, al posto di vectorbt o backtrader e di pandas-ta o TA-Lib
  indicati nella specifica. Il backtest deve riprodurre le regole del bot: esecuzione all'apertura
  della barra oraria successiva, size calcolata dalla stessa funzione del Risk Manager, rischio
  aperto massimo, limiti di perdita, controlli del Validator, stop che scattano sull'exchange. Con
  vectorbt o backtrader queste regole andrebbero riscritte comunque nei loro callback, cioè
  duplicate in un secondo posto che può divergere dal bot; in più vectorbt porta numba e llvmlite,
  e backtrader non riceve aggiornamenti da anni. Gli indicatori sono pochi (SMA, EMA, ATR, RSI,
  ADX, Bollinger, Donchian, rendimento su N barre): scritti su pandas sono poche decine di righe,
  evitano la libreria C di TA-Lib da compilare sul VPS e non cambiano con la versione di una
  libreria. I test controllano RSI e ATR con il calcolo di Wilder fatto a mano, Bollinger e
  Donchian sui valori attesi, l'ADX sul suo comportamento (alto in trend, basso in laterale).
- **All'avvio** l'engine costruisce tutte le strategie del file: parametri sbagliati, una strategia
  accesa con la sorgente `internal` spenta o con `max_age_seconds` sotto 60 secondi bloccano
  l'avvio con il motivo. Paniere e timeframe sono già controllati con il file delle impostazioni.
- I segnali interni hanno sorgente `internal` e passano per gli stessi controlli di tutti gli altri.

### 5.6 Portfolio e PnL

- Posizioni per (strategia, simbolo), fill, PnL realizzato al netto delle commissioni e PnL non
  realizzato a prezzo di mercato.
- Uno snapshot dell'equity ogni 5 minuti: serve per i limiti di perdita, il drawdown, /pnl e il
  report giornaliero.
- Depositi, prelievi e cambi di capitale assegnato sono registrati a parte (`capital_events`), così
  non vengono scambiati per profitti o perdite.

### 5.7 Guardian e kill switch

- Processo separato e minimale: dipende solo dal database, dalle API di Binance (prezzi pubblici,
  saldi e cancellazioni) e da Telegram per gli allarmi. Non carica le librerie delle strategie
  (pandas, numpy, matplotlib), che servono solo all'engine: un loro problema non gli impedisce di
  partire, e un test lo controlla. Lo stesso vale per bot e API.
- Ogni 30 secondi controlla gli heartbeat dell'engine e del bot Telegram e calcola l'equity per
  conto suo, separatamente dall'engine: posizioni dal database, prezzi letti direttamente
  dall'exchange. Poi verifica i limiti (3% su 24 ore, 6% su 7 giorni, −15% dal massimo o mezzo
  trade da lì senza posizioni, §5.3).
- **Se un limite viene superato** scrive nel database lo stato di blocco (`halted`, o `locked` per il
  drawdown), cancella direttamente sull'exchange ogni ordine d'ingresso `KSB-…-E-…` ancora aperto e
  manda un allarme critico. Le posizioni restano aperte con i loro stop (scelta A).
- **Se l'engine non dà segni di vita da 2 minuti**: allarme. **Se il bot Telegram tace da 2
  minuti** (`guardian.telegram_heartbeat_timeout_seconds`): allarme diretto, perché comandi e
  notifiche non passano; il trading non si ferma. **Se il database non risponde da 2
  minuti**: allarme diretto su Telegram e cancellazione degli ingressi (fail-closed). Anche
  all'avvio: se il database non risponde, il guardian riprova finché non torna, e dopo 2 minuti
  manda un allarme diretto.
- Gli allarmi partono direttamente su Telegram, nel caso il processo telegram sia fermo, e vengono
  registrati nella coda delle notifiche come già inviati, così non arrivano due volte.
- Il guardian non apre e non chiude mai posizioni: può solo cancellare ordini d'ingresso. Meno
  poteri ha, meno danni può fare un suo bug.
- /pause da Telegram scrive lo stato nel database: l'engine smette di aprire posizioni, e il
  guardian fa rispettare il blocco anche se l'engine è inchiodato.

### 5.8 Bot Telegram

Elenco dei comandi e procedura per creare il bot nel README. Qui le scelte di progetto.

- **Accesso.** Polling, quindi nessuna porta aperta in ingresso. Solo chat private e solo gli user ID
  in `telegram.allowed_user_ids`: ogni altro update viene scartato prima di qualsiasi handler e
  registrato nei log, al massimo una volta al minuto per mittente. Senza user ID in elenco, o senza
  token, il processo non parte.
- **Niente chiavi dell'exchange.** Il bot legge dal database; per il PnL di /positions usa i prezzi
  pubblici di Binance. Da solo fa soltanto ciò che non tocca l'exchange: la pausa (subito), e dopo la
  conferma la fine della pausa, i limiti di rischio e l'accensione di una strategia. Spegnere una
  strategia è immediato: ferma solo i suoi ingressi.
- **Comandi per l'engine.** /close, /closeall, /cancel, /mode e il /resume che toglie kill switch o
  blocco per drawdown diventano righe `queued` della tabella `commands`. L'engine le prende a ogni
  passo, in ordine, e scrive l'esito, che il bot segue e manda in chat. **Un comando non preso entro
  60 secondi scade**: un /closeall rimasto in coda per un'ora non deve partire quando l'engine si
  riprende. Prendere un comando e farlo scadere sono aggiornamenti condizionali dello stato, quindi
  un comando viene eseguito una volta oppure scade, mai entrambe le cose.
- **Conferme.** Pulsanti con un token casuale monouso, validi 60 secondi e solo per chi ha dato il
  comando. Ogni passo (confermato, in coda, preso, scaduto, annullato) è un aggiornamento
  condizionale: due tocchi, o un tocco e la scadenza, non possono riuscire entrambi. Servono per
  /close, /closeall, /risk, /resume e l'accensione di una strategia; il blocco per drawdown e
  /mode live ne vogliono due, e /mode live passa poi dai controlli pre-live (§6). /cancel e /mode
  tra paper e testnet non chiedono conferma: l'engine ricontrolla tutto prima di eseguirli.
- **/resume** mostra i blocchi in vigore e toglie solo quelli confermati: un blocco comparso dopo la
  domanda resta, e va visto e confermato con un nuovo /resume. I limiti ripartono come in §5.3.
- **Comandi in ritardo.** Un comando che arriva al bot più di 60 secondi dopo essere stato scritto
  (bot fermo, rete assente) viene ignorato, tranne /pause.
- **Cambio di modalità** solo senza posizioni né ordini aperti nella modalità corrente: niente
  posizioni paper orfane, né posizioni live lasciate senza gestione. Lo esegue l'engine: controlla
  che l'exchange della nuova modalità risponda e quoti il paniere, cambia la modalità, poi si
  ricostruisce; il guardian si adegua da solo. Per live controlla anche i permessi della chiave
  (§7). Da terminale resta `ksb mode`, a engine fermo.
- /cancel non cancella gli ordini protettivi: per togliere uno stop si chiude la posizione con
  /close.
- **/backtest** lancia `ksb backtest` in un processo figlio. Un calcolo lungo nello stesso processo
  tratterrebbe l'interprete Python e farebbe aspettare anche /pause; in un processo a parte la
  memoria torna libera alla fine. Il figlio parte a bassa priorità (nice 10) e senza nessuna
  variabile `KSB_*` dell'ambiente: niente token, chiavi né database, che non gli servono. Uno alla
  volta, al massimo 10 minuti, poi viene terminato. Gli argomenti sono controllati prima di partire
  e passati come lista, mai attraverso una shell. In chat arrivano solo i rifiuti previsti
  (argomenti sbagliati, errori dell'exchange); ogni altro errore va nei log, con un messaggio
  generico in chat.
- **Notifiche.** Passano dalla tabella `notifications` (outbox), che il bot svuota ogni 2 secondi,
  dalla più vecchia, verso tutti gli utenti in elenco. Più messaggi ravvicinati partono come uno
  solo: le notifiche informative aspettano fino a 5 secondi, avvisi e allarmi partono subito con
  quello che è in coda. Errori di rete e 429 si ritentano con pause crescenti (fino a 5 minuti); un
  messaggio che Telegram rifiuta per tutti gli utenti (bot bloccato) non si ritenta. Il guardian
  manda i suoi allarmi anche direttamente, nel caso il bot sia fermo.
- **Report giornaliero** all'ora `telegram.daily_report_time` (Europe/Rome), una volta al giorno: se
  il bot era fermo a quell'ora, parte alla ripartenza.
- **Un solo bot.** Il processo prende un lock come engine e guardian: un secondo `ksb telegram` sullo
  stesso database aspetta, così non ci sono doppie risposte né doppie notifiche.

### 5.9 Log e audit trail

- Log JSON strutturati (structlog) con ID di correlazione: `signal_id` → decisione →
  `client_order_id` → fill.
- La fonte di verità è il database: `signals`, `risk_decisions` (con gli input), `orders`, `fills`,
  `commands` ed `events`, un registro append-only di ogni cambio di stato (chi, cosa, quando).
- Un filtro di redazione toglie chiavi e token dai log; i segreti sono `SecretStr` e non vengono mai
  stampati.

## 6. Modalità: paper, testnet, live

| | paper | testnet | live |
|---|---|---|---|
| Ordini | simulati in locale | API Binance testnet | API Binance reale |
| Prezzi | reali, dall'API pubblica di Binance | quelli del testnet | reali |
| A cosa serve | valutare strategie e sistema | collaudare l'esecuzione | denaro reale |
| Chiavi API | nessuna | chiavi testnet | reali, senza prelievo e con IP whitelist |

Paper è la modalità predefinita. Sul testnet prezzi e liquidità spesso non sono realistici, quindi
lì si collauda l'esecuzione ma non si giudicano le strategie. Da Telegram la modalità si cambia
con `/mode paper|testnet|live` (§5.8).

- **Live**: da Telegram con `/mode live` e due conferme, o da terminale con `ksb mode live`, a
  engine fermo, scrivendo a mano `live` e poi `denaro reale`. Prima del cambio: niente di aperto
  nella modalità corrente, Binance risponde con le chiavi reali e quota tutto il paniere, la chiave
  supera il controllo dei permessi (§7). Se un controllo non passa la modalità non cambia, e il
  motivo arriva per iscritto. Il capitale live parte da zero e si registra con `ksb capital
  deposit`, mai oltre il saldo libero del conto. A ogni avvio in live l'engine ricontrolla i
  permessi: una chiave con permessi in più ne blocca l'avvio; se Binance non risponde al controllo,
  l'engine parte e avvisa. Le chiavi del conto reale si leggono solo dal file cifrato, mai
  dall'ambiente.
- **Testnet**: usa solo le chiavi testnet (`KSB_BINANCE_TESTNET_API_KEY` e `_SECRET`), mai quelle
  reali. Il capitale del bot si registra con `ksb capital deposit`, che non permette di assegnare
  più del saldo libero del conto.
- **Paper**: al primo avvio il saldo iniziale del file di configurazione (`paper.initial_balance`)
  diventa il capitale del bot. Limiti della simulazione, da tenere presenti quando si giudicano i
  risultati: stop e take profit si controllano solo quando l'engine interroga l'exchange (ogni 15
  secondi al massimo), quindi un picco più breve sfugge; uno stop scatta al bid di quel momento; le
  esecuzioni assumono che tutta la quantità sia disponibile al miglior prezzo, il che vale solo per
  ordini piccoli. In paper il guardian legge solo i prezzi: gli ingressi IOC non restano mai aperti,
  quindi non c'è nulla da cancellare.

## 7. Sicurezza

- **Segreti** (chiavi Binance, token Telegram, secret dei webhook, password del database) in un file
  cifrato con AES-256-GCM, con la chiave derivata dalla passphrase tramite scrypt. Dopo un riavvio
  del VPS lanci `ksb unlock` via SSH: i segreti decifrati restano solo in RAM (tmpfs) fino al
  riavvio successivo. Ogni processo riceve solo quelli che usa, in una cartella sua
  (`/run/ksb/<processo>`, montata in sola lettura nel suo container): le chiavi dell'exchange solo
  engine e guardian, il token di Telegram solo il bot e il guardian, i secret dei webhook solo
  l'API. In sviluppo si usano variabili d'ambiente (elenco in `.env.example`), tranne le chiavi del
  conto reale, che stanno solo nel file cifrato. I
  segreti non passano mai dai log: un filtro maschera i loro valori ovunque compaiano, anche dentro
  i messaggi d'errore, e le firme delle richieste a Binance.
- **Controlli pre-live**: prima del passaggio a live e a ogni avvio in live, il bot legge da
  Binance le restrizioni della chiave (`/sapi/v1/account/apiRestrictions`). Servono lettura e
  trading spot; la chiave è rifiutata se non è limitata per IP, se può prelevare, trasferire fondi,
  usare margine, futures o opzioni, o se ha attivo un permesso che Binance dovesse aggiungere in
  futuro. Se Binance non indica i permessi principali, la chiave è rifiutata lo stesso.
- **Telegram**: whitelist di user ID, solo chat private, conferme monouso. Il token arriva solo
  dai segreti e non compare nei log: le librerie (che scriverebbero l'URL, e nell'URL c'è il
  token) loggano solo da WARNING in su, sempre filtrate. Il processo del bot non ha le chiavi
  dell'exchange.
- **Webhook**, se attivati: HTTPS tramite reverse proxy, secret confrontato a tempo costante,
  validazione dello schema, limiti di dimensione e di frequenza, allowlist degli IP di TradingView.
  Il reverse proxy non è ancora preparato: l'API è spenta e ascolta solo su 127.0.0.1.
- **PostgreSQL** raggiungibile solo da 127.0.0.1, con un utente del bot che non è superutente e una
  password casuale che sta solo nel file cifrato.
- **Container**: utente non privilegiato, filesystem in sola lettura, nessuna capability,
  `no-new-privileges`. Le dipendenze dell'immagine hanno versione e hash fissati
  (`docker/requirements.lock`).
- **VPS**: accesso SSH solo con chiave, firewall con solo SSH aperto, aggiornamenti di sicurezza
  automatici, orologio sincronizzato ([INSTALL.md](INSTALL.md)).
- **Backup** giornalieri in `/var/backups/ksb`, leggibili solo da root; il file dei segreti ci
  entra cifrato.
- **Repository**: nessun segreto nel codice; `.env` e file dei segreti sono esclusi da git.

## 8. Modalità di guasto

| Scenario | Come ce ne accorgiamo | Reazione |
|---|---|---|
| Ordine inviato, risposta persa | timeout, 5xx, errore di rete | stato `unknown`, ricerca per client ID, nessun reinvio cieco |
| Engine in crash a metà flusso | heartbeat, riavvio di Docker | riconciliazione prima di operare; posizioni protette dagli stop |
| Due engine sullo stesso database | lock esclusivo (advisory lock di PostgreSQL; su SQLite, in sviluppo, un lock su file) | il secondo aspetta; chi perde il lock si ferma subito |
| Database a una versione diversa da quella del codice | revisione dello schema, all'avvio | il processo non parte e dice di lanciare `ksb db upgrade` |
| Chiave del conto reale con permessi in più | controllo dei permessi, all'avvio in live | l'engine non parte, allarme con il motivo; Docker lo riprova finché la chiave non è corretta |
| Modalità cambiata mentre i processi girano | controllo a ogni passo | engine e guardian si ricostruiscono da capo, senza riavvio |
| VPS riavviato | il bot resta in attesa della passphrase | gli stop sull'exchange proteggono; nessun allarme automatico, perché il monitor esterno non è previsto (§11) |
| Binance irraggiungibile o errori in serie | errori consecutivi | circuit breaker, niente ingressi, allarme |
| Database irraggiungibile | errori di connessione | nessun ordine, perché non si può salvare prima di inviare; il guardian dà l'allarme e cancella gli ingressi |
| PostgreSQL riavviato (aggiornamento di sistema) | lock perso: `lock_lost` nei log | il processo si ferma, aspetta 30 secondi e riparte da capo. Al riavvio del VPS non succede: Docker parte dopo PostgreSQL e si ferma prima (`docker/ksb-docker.conf`) |
| Telegram irraggiungibile | errori di invio | notifiche in coda, ritentate con pause crescenti; trading e kill switch non dipendono da Telegram |
| Bot Telegram fermo | heartbeat `telegram`, controllato dal guardian | allarme diretto dal guardian; le notifiche aspettano nel database; trading e kill switch proseguono |
| Comando arrivato in ritardo (bot fermo, rete) | data del messaggio | ignorato oltre 60 secondi, tranne /pause |
| Engine fermo quando arriva un comando | comando non preso entro 60 secondi | il comando scade senza effetti e il bot lo dice |
| Ingresso eseguito, stop rifiutato | errore sull'ordine protettivo | uscita immediata a mercato e allarme |
| Segnale duplicato | `UNIQUE`, fingerprint, posizione già aperta | rifiuto, nessun ordine |
| Segnale vecchio o prezzo già scappato | età, deriva del prezzo | rifiuto |
| Operazioni manuali sul conto | riconciliazione (I3, I4) | allarme, simbolo congelato |
| Orologio del VPS sbagliato | errore -1021 | risincronizzazione; NTP attivo sul VPS |
| Rate limit o IP bannato | 429 / 418 | backoff, oppure stop e allarme |

## 9. Struttura delle cartelle

```text
signalsbot/
├── pyproject.toml
├── README.md
├── compose.yaml             i processi in Docker Compose                        (F5)
├── .env.example             nomi dei segreti, senza valori                      (F2)
├── config/                  settings.example.yaml; settings.yaml resta fuori da git (F2, F4)
├── docs/                    architettura, specifiche, strategie, runbook
├── schemas/                 JSON Schema del segnale ed esempi
├── scripts/                 export dello schema, smoke test sul testnet (F1, F2),
│                            backup giornaliero (F5)
├── src/ksb/
│   ├── cli.py               comando ksb: processi e operazioni da terminale     (F2)
│   ├── core/                Signal, enum, ID ordini, tempo, decimali            (F1)
│   ├── db/                  modelli SQLAlchemy, tipi, sessioni (F1, F2),
│   │                        migrazioni Alembic, copia da SQLite (transfer.py)   (F5)
│   ├── config/              caricamento di YAML ed env, validazione             (F2)
│   ├── ingestion/           salvataggio dei segnali, TradingView, provider      (F2)
│   ├── validation/          Signal Validator                                    (F2)
│   ├── risk/                Risk Manager, size, limiti                          (F2)
│   ├── execution/           ordini, engine, riconciliazione, circuit breaker    (F2)
│   │   └── adapters/        BrokerAdapter, Binance (CCXT), Paper                (F2)
│   ├── sim/                 exchange simulato per test e paper                  (F2)
│   ├── portfolio/           contabilità delle posizioni, equity, limiti di perdita (F2)
│   ├── guardian/            kill switch e watchdog                              (F2)
│   ├── api/                 app FastAPI dei webhook, rate limiter               (F2)
│   ├── runtime/             costruzione dei processi, ciclo dell'engine, lock,
│   │                        pipeline dei segnali, operazioni (modalità, capitale) (F2),
│   │                        calcolo delle strategie dal vivo (strategies.py)    (F4)
│   ├── observability/       log strutturati e redazione, audit, notifiche, heartbeat (F2)
│   ├── security/            file cifrato dei segreti, ksb secrets e ksb unlock  (F5)
│   ├── telegram_bot/        bot di controllo: comandi, conferme, notifiche (F3),
│   │                        /backtest in un processo figlio (backtests.py)      (F4)
│   ├── strategies/          indicatori e le cinque strategie                    (F4)
│   └── research/            storico delle candele, backtest, metriche,
│                            walk-forward, report e grafici                      (F4)
├── tests/                   un test per modulo; support/ con exchange simulato,
│                            Binance finto (HTTP) e orologio controllabile
└── docker/                  Dockerfile, dipendenze con hash, cartelle in RAM,
                             Docker avviato dopo PostgreSQL                      (F5)
```

## 10. Fuori dalla v1, di proposito

- Short, margin, futures e leva.
- Ingressi limit GTC (vedi §5.4).
- Websocket: si usa il polling REST.
- Più exchange contemporaneamente: l'interfaccia c'è, gli altri adapter si aggiungono quando
  servono. Un adapter mai collaudato contro l'API reale è un rischio, non una funzionalità.
- Redis o code di messaggi.
- Reverse proxy HTTPS per i webhook: l'API resta spenta; il proxy si prepara quando servirà una
  sorgente esterna.

## 11. Proposte

Non erano nella specifica iniziale. Approvate il 3 dicembre 2026, tranne la 6:

1. Tre modalità (paper, testnet, live) invece di due.
2. Ingressi solo LIMIT IOC nella v1.
3. Controllo automatico dei permessi della chiave API prima del live.
4. Cambio di modalità consentito solo a posizioni chiuse.
5. Processo `api` (webhook) spento di default.
6. **Respinta.** Un monitor esterno di tipo "dead man's switch", che avvisa se il bot smette di
   dare segni di vita anche quando il VPS è spento o bloccato in attesa della passphrase. Senza,
   un VPS fermo si nota solo dal silenzio del bot; le posizioni restano protette dagli stop
   sull'exchange.
7. Limiti rigidi sulle modifiche fatte da Telegram (§5.3).
8. Scadenza automatica del blocco da 24 ore e di quello settimanale (§5.3).

## 12. Regole operative per il conto

- **Conto non dedicato al bot.** Puoi tenere altre crypto e altri USDC: il bot usa solo il capitale
  che gli assegni. Però non fare operazioni manuali sulle coin del paniere: il bot se ne
  accorgerebbe (I3) e congelerebbe il simbolo. Se spendi a mano gli USDC del bot, i suoi ordini
  verranno rifiutati per saldo insufficiente.
- **Commissioni senza BNB.** Lascia spenta su Binance l'opzione che paga le commissioni in BNB. Il
  bot saprebbe contabilizzarle, ma BNB è nel paniere: le commissioni consumerebbero il BNB del
  conto, il saldo potrebbe scendere sotto la posizione del bot (I3) e il simbolo verrebbe
  congelato.

## 13. Differenze rispetto alla versione 0.1

Scelte fatte durante le Fasi dalla 2 alla 5, già riportate nelle sezioni indicate:

| | Versione 0.1 | Ora | Dove |
|---|---|---|---|
| 1 | Processi avvisati con `LISTEN/NOTIFY` | polling della tabella dei segnali ogni 2 secondi | §3 |
| 2 | Cambio di modalità a processi accesi, lock perso: non descritti | il processo si ricostruisce da solo; all'avvio aspetta il database | §3 |
| 3 | Riconciliazione d'avvio "pulita" prima di operare | basta una riconciliazione completa; i problemi bloccano solo i simboli coinvolti | §5.4 |
| 4 | I4: ogni ordine `KSB-` sconosciuto viene importato | solo gli ingressi sconosciuti si cancellano; gli altri restano, con simbolo bloccato e allarme | §5.4 |
| 5 | I1: solo stop mancanti | anche lo stop che copre più della posizione viene sostituito | §5.4 |
| 6 | I5 sugli ordini | I5 sulle posizioni: ognuna nasce da una decisione registrata | §5.4 |
| 7 | Trailing: nativo di Binance o a ogni barra, da decidere | spostato dal bot ogni 15 secondi, di almeno lo 0,25%; per un istante senza stop | §5.4 |
| 8 | Stop-limit senza dettagli | limite all'1% sotto lo stop, quando lo stop a mercato non è ammesso | §5.4 |
| 9 | Letture: fino a 5 tentativi; header di peso letti | 3 tentativi; header di peso non letti | §5.4 |
| 10 | -1021: si ripete la lettura | in più, l'ordine risulta rifiutato con motivo `clock` | §5.4 |
| 11 | CCXT, senza dettagli | endpoint REST di Binance tramite i metodi raw di CCXT | §5.4 |
| 12 | Segnali `close` con tutti i controlli | `close` controllati solo su sorgente, strategia, freschezza e duplicati | §5.2 |
| 13 | Errore su un segnale: non previsto | il segnale va in `error` con allarme, gli altri proseguono | §5.2 |
| 14 | Rischio aperto delle sole posizioni | anche gli ingressi in volo tengono prenotati rischio e cassa | §5.3 |
| 15 | Provider con secret o firma HMAC | sempre firma HMAC-SHA256 nell'header `X-KSB-Signature` | §5.1 |
| 16 | Risposte dell'API: 200 e "nessun dettaglio" | in più 422 con i soli nomi dei campi, 503 se il database non risponde | §5.1 |
| 17 | Guardian: heartbeat di engine e telegram | entrambi dalla Fase 3; il bot che tace dà un allarme, non blocca il trading | §5.7 |
| 18 | Allarmi del guardian anche diretti | diretti, e registrati nella coda come già inviati | §5.7 |
| 19 | Modalità da Telegram | /mode paper\|testnet\|live eseguito dall'engine; da terminale `ksb mode`, a engine fermo; per live, controlli e due conferme | §5.8, §6 |
| 20 | Capitale paper non definito | `paper.initial_balance` registrato al primo avvio | §6 |
| 21 | Cartelle previste | in più `runtime/` e `cli.py`; `security/` dalla Fase 5 | §9 |
| 22 | Comandi tutti eseguiti dall'engine | il bot fa da solo ciò che non tocca l'exchange: pausa, limiti, strategie | §5.8 |
| 23 | Conferma per /closeall, /mode live, limiti | anche per /close, /resume e l'accensione di una strategia; due per il blocco per drawdown | §5.8 |
| 24 | /resume: non descritto | toglie solo i blocchi visti e confermati; i limiti superati ripartono dall'equity del momento | §5.3, §5.8 |
| 25 | Comandi arrivati in ritardo: non previsti | ignorati oltre 60 secondi, tranne /pause | §5.8 |
| 26 | Notifiche una per messaggio | raggruppate: le informative aspettano fino a 5 secondi | §5.8 |
| 27 | Paniere di 5–8 coin, da scegliere | 8 coin in USDC: BTC, ETH, SOL, XRP, NEAR, BNB, LINK, DOGE | §2 |
| 28 | Processo `worker` per i backtest, con accesso al database | processo figlio del bot, solo per la durata del calcolo, senza database né segreti | §3, §5.8 |
| 29 | Strategy Engine: le ultime N candele a ogni chiusura | in più: ingressi solo su barre fresche, uscite anche in ritardo e recuperate dopo un riavvio, ID deterministici, strategie isolate | §5.5 |
| 30 | Strategia: riceve barre e posizione, restituisce segnali | restituisce le condizioni barra per barra; la posizione la gestiscono regole comuni a backtest e live | §5.5 |
| 31 | Cartella `backtest/` | `research/`: storico, backtest, walk-forward e report; gli indicatori stanno in `strategies/` | §9 |
| 32 | Backtest con vectorbt o backtrader, indicatori con pandas-ta o TA-Lib (stack della specifica) | backtester e indicatori propri, su pandas e numpy | §5.5 |
| 33 | Duplicati per contenuto: per tutti i segnali | non per i `close` interni, ritentati alla barra dopo se una chiusura non riesce | §5.2 |
| 34 | Blocco per drawdown solo a −15% | anche senza posizioni a meno di mezzo trade dal limite, con lo stesso sblocco manuale | §5.3 |
| 35 | PostgreSQL in un container, nella rete interna di Docker | PostgreSQL sul VPS fuori da Docker, solo su 127.0.0.1; i container usano la rete dell'host | §3, §7 |
| 36 | Controlli pre-live: niente prelievi, restrizione per IP | solo lettura e trading spot, ogni altro permesso rifiutato; anche a ogni avvio in live | §6, §7 |
| 37 | Segreti sbloccati per tutti i processi | ogni processo riceve solo i segreti che usa | §7 |

Aggiunte non previste nella versione 0.1, fatte perché servono a far girare e collaudare la Fase 2
senza Telegram:

- il comando `ksb` con `db init`, `engine`, `guardian`, `api`, `mode`, `capital`, `signal inject` e
  `status` (uso nel README);
- `scripts/testnet_smoke.py`: ordini veri sul testnet di Binance per verificare che l'adapter
  interpreti bene risposte ed errori reali;
- `config/settings.example.yaml` e `.env.example`.

In Fase 4, per la ricerca sulle strategie: `ksb data download`, `ksb backtest` e `ksb walkforward`
(README, "Ricerca e backtest").

In Fase 5, perché il paper partito su SQLite non perda lo storico: `ksb db copy`, che copia tutto
in un database PostgreSQL vuoto e rilegge ogni riga prima di salvare.

Limiti noti, da rivedere nelle fasi indicate:

- Il simulatore non riproduce il filtro `PERCENT_PRICE_BY_SIDE` di Binance. I prezzi usati dal bot
  stanno molto dentro i suoi margini; se Binance rifiutasse uno stop per quel filtro, la posizione
  verrebbe chiusa a mercato.
- L'API si fida degli header del proxy solo da 127.0.0.1: va bene per un reverse proxy sul VPS
  (i container usano la rete dell'host); un proxy altrove andrebbe indicato, altrimenti
  l'allowlist di TradingView rifiuterebbe tutto.
- I permessi della chiave si controllano al passaggio a live e a ogni avvio, non mentre l'engine
  gira: una modifica fatta su Binance a bot acceso si vede al riavvio successivo.
- Dopo un riavvio del VPS il bot resta fermo, e non può avvisare, finché non lo sblocchi (§11,
  proposta 6).
- I backup restano sul VPS finché non li copi altrove (una volta al mese, guida passo passo).
- Sul testnet di Binance alcune coppie in USDC possono mancare: in quel caso si collauda con un file
  di configurazione in USDT.
