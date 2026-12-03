# Formato del segnale normalizzato, v1

Tutte le sorgenti (strategie interne, webhook TradingView, provider esterni) producono questo
oggetto. Le fonti di verità sono due, tenute allineate dai test:

- il modello eseguibile: `src/ksb/core/signal.py`;
- lo JSON Schema per chi produce segnali dall'esterno: `schemas/signal.v1.schema.json`, generato
  con `python scripts/export_signal_schema.py`. Gli esempi in `schemas/examples/` vengono validati a
  ogni esecuzione dei test.

## Campi

| Campo | Tipo | Obbligatorio | Note |
|---|---|---|---|
| `schema_version` | `"1"` | no, default `"1"` | versione del formato |
| `signal_id` | stringa di 1–128 caratteri `A-Z a-z 0-9 . _ : / @ -` | sì | univoco **all'interno della sorgente** |
| `source` | `internal`, `tradingview` oppure `provider:<nome>` | sì | `<nome>`: minuscole, cifre, `_` e `-`, massimo 32 caratteri |
| `strategy` | minuscole, cifre, `_` e `-`, massimo 64 caratteri | sì | strategia che ha generato il segnale |
| `symbol` | `BASE/QUOTE` in maiuscolo, es. `BTC/USDC` | sì | formato unificato di CCXT |
| `action` | `buy`, `sell` oppure `close` | sì | vedi sotto |
| `order_type` | `market` oppure `limit` | no, default `market` | tipo d'ingresso |
| `price` | decimale > 0 | per `buy` e `sell` | prezzo di riferimento, o prezzo limite |
| `stop_loss` | decimale > 0 | per `buy` e `sell` | **sempre obbligatorio per gli ingressi** |
| `take_profit` | decimale > 0 | no | |
| `trailing_stop_pct` | decimale in (0, 50] | no | distanza del trailing stop, in % |
| `timeframe` | `1m 5m 15m 30m 1h 2h 4h 6h 12h 1d 1w` | sì | il validator accetta solo quelli abilitati (1h, 4h, 1d) |
| `timestamp` | data e ora ISO 8601 **con fuso** | sì | quando è stato generato; per le strategie, la chiusura della barra |
| `expires_at` | data e ora ISO 8601 con fuso | no | dopo questo istante il segnale non vale più |
| `metadata` | oggetto piatto (stringhe, numeri, booleani, null), massimo 32 chiavi e 2 KB | no | dati per l'audit, per esempio i valori degli indicatori |

- I decimali si possono inviare come numero o come stringa: nel sistema diventano sempre `Decimal`
  esatti e in uscita sono serializzati come stringhe. **Consiglio di inviarli come stringhe**: alcuni
  produttori convertono i numeri in float prima di spedirli e perdono cifre.
- Le date senza fuso orario vengono rifiutate: non identificano un istante preciso.
- I campi sconosciuti vengono rifiutati. Un refuso come `stoploss` al posto di `stop_loss` deve far
  fallire il segnale, non farlo passare senza stop.
- **Non c'è un campo per la size.** La quantità la decide solo il Risk Manager: nessuna sorgente può
  chiedere di rischiare di più.

## Significato di `action`

- **`buy`**: apri una posizione long. Richiede `price` e `stop_loss`, con `stop_loss` < `price` e,
  se presente, `take_profit` > `price`.
- **`sell`**: apri uno short, con le regole speculari. **Su spot il Risk Manager lo rifiuta**: la v1
  è solo long. Esiste nel formato perché il formato non dipende dall'exchange.
- **`close`**: chiudi la posizione della strategia `strategy` sul simbolo `symbol`. Non porta stop,
  target né trailing, e si esegue a mercato. Se non c'è una posizione da chiudere, il segnale viene
  scartato senza errori.

Molte strategie Pine di TradingView mandano "sell" per uscire da un long: nell'adapter TradingView
quell'uscita va tradotta in `close`, mai in `sell`.

## Tre livelli di controllo

1. **Schema**, all'ingresso (modello Pydantic): tipi, formati, campi obbligatori, coerenza di stop e
   target con il prezzo, fuso orario, nessun campo sconosciuto.
2. **Signal Validator**, che conosce lo stato del sistema: sorgente, strategia, simbolo e timeframe
   abilitati, età massima, duplicati, distanza dello stop, deriva del prezzo.
3. **Risk Manager**: stato del sistema, solo long, size, limiti, filtri dell'exchange.

Il JSON Schema esprime i controlli del primo livello che si possono scrivere in JSON Schema: tipi,
formati, campi obbligatori per azione. Le regole sulle posizioni relative di stop, target e prezzo le
applica il modello Pydantic. Chi valida con lo JSON Schema deve **attivare il controllo dei formati**
(`format_checker` in Python): senza, `"format": "date-time"` è solo un'annotazione e una data senza
fuso passerebbe.

## Duplicati

| Livello | Chiave | Cosa intercetta |
|---|---|---|
| 1 | `dedup_key = sha256(source, signal_id)`, vincolo `UNIQUE` | lo stesso segnale ricevuto due volte, anche con due richieste simultanee |
| 2 | `fingerprint = sha256(source, strategy, symbol, action, timeframe, price, stop_loss, take_profit)` entro la durata di una barra | un provider che reinvia lo stesso segnale con un ID nuovo |
| 3 | indice univoco parziale sulle posizioni non chiuse | qualunque secondo ingresso sulla stessa strategia e sullo stesso simbolo |

Nel fingerprint i decimali sono normalizzati: `90000.10` e `90000.1` danno lo stesso valore.

## ID dei segnali interni

Formato `<strategia>:<simbolo>:<timeframe>:<chiusura barra UTC>:<azione>`, per esempio
`trend_ema_adx:BTC/USDC:4h:20261203T080000Z:buy`. Rielaborare la stessa barra (riavvio, retry)
produce lo stesso ID, che il database rifiuta come duplicato.

## Esempi

Ingresso di una strategia interna (`schemas/examples/buy_internal.json`):

```json
{
  "schema_version": "1",
  "signal_id": "trend_ema_adx:BTC/USDC:4h:20261203T080000Z:buy",
  "source": "internal",
  "strategy": "trend_ema_adx",
  "symbol": "BTC/USDC",
  "action": "buy",
  "order_type": "market",
  "price": "90000.10",
  "stop_loss": "88200.00",
  "take_profit": "93600.00",
  "timeframe": "4h",
  "timestamp": "2026-12-03T08:00:00Z",
  "expires_at": "2026-12-03T08:10:00Z",
  "metadata": {"adx": 27.4, "ema_fast": 89880.5, "ema_slow": 88950.2}
}
```

Chiusura (`schemas/examples/close_internal.json`):

```json
{
  "signal_id": "trend_ema_adx:BTC/USDC:4h:20261205T120000Z:close",
  "source": "internal",
  "strategy": "trend_ema_adx",
  "symbol": "BTC/USDC",
  "action": "close",
  "timeframe": "4h",
  "timestamp": "2026-12-05T12:00:00Z"
}
```

Un provider esterno, dopo la normalizzazione del suo adapter, è in
`schemas/examples/buy_provider.json`.

## TradingView

Se un giorno attiverai i webhook (serve un piano a pagamento), il messaggio dell'alert sarà un JSON
come questo:

```json
{
  "secret": "<secret dei webhook>",
  "signal_id": "{{ticker}}-{{interval}}-{{time}}-buy",
  "strategy": "nome_strategia",
  "symbol": "{{ticker}}",
  "action": "buy",
  "price": "{{close}}",
  "stop_loss": "<calcolato in Pine>",
  "timeframe": "{{interval}}",
  "timestamp": "{{timenow}}"
}
```

Lo stop si calcola nello script Pine e si passa nel messaggio dell'alert (`alert_message` o
`alert()`). L'adapter TradingView verifica e rimuove `secret`, converte il simbolo (`BTCUSDC` →
`BTC/USDC`) e il timeframe (`60` → `1h`, `240` → `4h`, `D` o `1D` → `1d`), aggiunge
`"source": "tradingview"` e poi valida il risultato con il modello v1. Usare `{{time}}`, l'apertura
della barra, nel `signal_id` fa sì che un alert scattato due volte sulla stessa barra venga
riconosciuto come duplicato.

## Versioni

`schema_version` permette di far evolvere il formato: una futura v2 conviverà con la v1 finché tutte
le sorgenti non saranno migrate. Un campo nuovo richiede una versione nuova, perché la v1 rifiuta i
campi sconosciuti di proposito.
