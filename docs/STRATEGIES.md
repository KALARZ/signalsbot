# Strategie: logica, analisi walk-forward e proposta

Analisi eseguita il 09/12/2026 con `ksb walkforward` su candele Binance dal 01/01/2018 al
09/12/2026. Il report generato dal comando, con le tabelle finestra per finestra, i
parametri scelti e i segnali non eseguiti, si rigenera in qualsiasi momento (README,
"Ricerca e backtest"). Questo documento lo riassume e aggiunge le verifiche di robustezza
fatte a parte: costi doppi, paniere ridotto, timeframe vicini, coppie USDC contro USDT.

## In sintesi

- Cinque strategie di tipo diverso: trend following, mean reversion, breakout, momentum
  multi-timeframe, rotazione per forza relativa. **Quattro reggono su dati mai visti.**
  **La mean reversion è scartata**: perde out-of-sample (Sharpe −0,52) e già in-sample non
  aveva un vantaggio reale (Sharpe 0,12).
- Le quattro tenute guadagnano out-of-sample (2020-2026) con Sharpe tra 1,12 e 1,47 e
  drawdown massimi tra 11,5% e 28,6%, contro il 77% di chi ha tenuto BTC. In rendimento
  puro solo il trend eguaglia BTC comprato e tenuto. Il loro vantaggio è il rischio, non il
  guadagno.
- Sono correlate tra loro (0,52-0,66): sono tutte posizioni lunghe sullo stesso mercato.
  L'unica poco correlata è quella che perde. Qui la diversificazione tra strategie rende
  poco.
- Con tutti i limiti del bot sul conto (−3% in 24 ore, −6% in 7 giorni, −15% di
  drawdown) e il paniere di otto monete, il miglior rendimento corretto per il rischio lo
  dà **rotation da sola**: CAGR 16,4%, Sharpe 1,48, drawdown massimo 11,4%, nessun blocco
  per drawdown in sette anni. Il portafoglio delle quattro rende di più (CAGR 21,8%) con
  più del doppio del drawdown (26,4%). Con solo BTC ed ETH, invece, le combinazioni fanno
  meglio di rotation da sola: il risultato delle combinazioni dipende molto dalle
  condizioni.
- Gli ultimi due anni sono stati i più difficili. I parametri scelti sugli ultimi 24 mesi
  hanno Sharpe in-sample tra 0,27 e 0,96, sotto la media storica. Aspettati risultati più
  modesti di quelli delle tabelle.
- Raccomandazione: **attivare solo rotation**, prima in paper trading. Le altre tre restano
  nel file di configurazione, spente, con i parametri attuali.

## Come è stata fatta l'analisi

**Dati.** Candele spot Binance delle coppie USDT, usate al posto delle coppie USDC che il
bot scambia. Le coppie USDC hanno uno storico continuo solo dal 2023-2024, troppo corto per
un walk-forward. Il confronto diretto sul periodo comune è in "USDC contro USDT": per
quattro strategie su cinque i risultati coincidono.

**Paniere.** BTC, ETH, SOL, XRP, NEAR, BNB, LINK, DOGE, tutte quotate in USDC su Binance.
SOL e NEAR entrano quando arrivano su Binance (2020).

**Simulazione.**
- Ogni strategia calcola i segnali alla chiusura delle sue barre (4h o 1d). L'ordine si
  esegue all'apertura della barra oraria successiva, come farà il bot.
- Costi:
  - commissione 0,10% per esecuzione (Binance senza sconto BNB);
  - spread 0,05%;
  - slippage 0,05% sugli ordini a mercato;
  - slittamento di 0,20% sotto il prezzo degli stop.
- La dimensione di ogni posizione la calcola la stessa funzione del Risk Manager:
  - 1% di rischio per trade;
  - rischio aperto massimo 3%;
  - al massimo 5 posizioni;
  - al massimo il 40% dell'equity su una moneta.
- Lo stop è un ordine fermo sull'exchange: se il prezzo apre oltre lo stop, l'uscita
  avviene all'apertura.
- Conto nominale: 10.000 USDC.
- Due test automatici escludono l'uso di dati futuri (look-ahead):
  - i segnali calcolati con i soli dati disponibili alla chiusura di ogni barra coincidono
    con quelli del backtest;
  - la scelta dei parametri di una finestra non cambia se si alterano i dati successivi.

**Walk-forward.**
- Finestre di 24 mesi in-sample e 6 mesi out-of-sample, che avanzano di 6 mesi: 14
  finestre, con l'out-of-sample dal 01/01/2020 al 09/12/2026.
- In ogni finestra provo una griglia di 12-18 combinazioni di parametri. Non di più: più
  combinazioni, più rischio di adattarsi al rumore.
- Scelgo la combinazione con lo Sharpe in-sample migliore, preso come il minore tra il suo
  e la media delle combinazioni vicine. Così premio le zone stabili della griglia, non i
  picchi isolati. Servono almeno 15 trade in-sample.
- I parametri scelti operano sui 6 mesi successivi, che non hanno mai visto.
- Le 14 porzioni out-of-sample, cucite, formano un'unica simulazione continua di quasi sette
  anni: è il risultato che conta.
- I parametri non vengono mai scelti sull'intero storico.

**Scarto e giudizio.** Regole fissate prima di vedere i risultati.
- Una strategia è scartata se, out-of-sample:
  - ha meno di 30 trade;
  - ha rendimento o Sharpe non positivi;
  - oppure ha uno Sharpe sotto il 30% di quello in-sample (crollo).
- Fra le tenute:
  - "buona": Sharpe ≥ 1 e Calmar ≥ 0,5;
  - "discreta": Sharpe ≥ 0,5;
  - altrimenti "mediocre".

**Classifica.** Prima le tenute. Poi per la media dei posti in Sharpe, Calmar e stabilità
(quota di finestre out-of-sample senza perdite), tutti out-of-sample.

**Limiti di perdita.** Ogni strategia è valutata da sola senza i limiti di perdita del
conto, per misurarne la logica. Il portafoglio è simulato con tutti i limiti del bot. Il
blocco per drawdown riparte dopo 7 giorni con un nuovo picco, come dopo uno sblocco
manuale.

## Le cinque strategie

Il codice è in `src/ksb/strategies/`, una classe per strategia. I parametri si impostano in
`config/settings.yaml` (sezione "Configurazione" in fondo). Rendimenti per anno: tutti
out-of-sample, senza i limiti del conto.

### 1. trend: trend following EMA + ADX [4h]

**Logica.**
- Long quando la media esponenziale veloce è sopra quella lenta e l'ADX conferma il trend:
  ADX sopra una soglia, +DI sopra −DI.
- Ingresso sulla prima barra in cui tutto questo vale.
- Uscita quando la media veloce scende sotto la lenta, o allo stop (un multiplo dell'ATR
  sotto l'ingresso).
- Griglia: medie 10/50, 20/100, 50/200; soglia ADX 15, 20, 25; stop 2 o 3 ATR.

**Funziona** nei trend lunghi e persistenti: +179% nel 2020, +88% nel 2023, +28% nel 2025.

**Fallisce** nei mercati laterali e nelle inversioni brusche. Gli incroci arrivano tardi e
i falsi segnali si pagano in commissioni e piccole perdite: −13% nel 2022, −11% nel 2026
finora. Vince solo il 27% dei trade: il risultato dipende da pochi trend lunghi.

**Esito: buona, seconda in classifica.** Ha il CAGR più alto (33,6%), ma è la strategia
che soffre di più i limiti del conto. Da sola, con i limiti, scende a CAGR 16,2% e Sharpe
0,92, con 54 fermi per il limite a 24 ore. Il motivo è doppio:
- il rischio aperto massimo (3%) è uguale al limite di perdita a 24 ore;
- i limiti guardano l'equity, quindi scattano anche quando un trend restituisce profitti
  non ancora incassati.

**Parametri attuali** (scelti sugli ultimi 24 mesi): `fast=50, slow=200, adx_min=15,
stop_atr=3`, con Sharpe in-sample 0,54. Sono molto più lenti di quelli scelti in passato
(10/50 e 20/100).

### 2. reversion: mean reversion Bollinger + RSI [4h]

**Logica.**
- Compra un ribasso brusco: chiusura sotto la banda di Bollinger inferiore e RSI in
  ipervenduto.
- Solo con il prezzo sopra la sua media a 200 barre: un ribasso dentro un rialzo, non un
  mercato che crolla.
- Uscita al ritorno sopra la banda centrale, allo stop, o dopo 30 barre.
- Griglia: bande a 1,5, 2 o 2,5 deviazioni; RSI massimo 25, 30, 35; stop 2 o 3 ATR.

**Funzionerebbe** nei rialzi con correzioni e nei mercati calmi.

**Fallisce** quando il ribasso è l'inizio di un crollo, e sulle cripto succede spesso: i
ribassi tendono a continuare (momentum), non a rientrare. I guadagni per trade sono
piccoli, quindi i costi pesano più che nelle altre strategie.

**Esito: scartata.**
- Out-of-sample perde: CAGR −2,5%, Sharpe −0,52. In nessun anno supera il +4%.
- Già in-sample lo Sharpe medio era 0,12: non c'era un vantaggio da ottimizzare.
- Vince il 55% dei trade ma ha un profit factor di 0,72: guadagni piccoli e frequenti,
  perdite più grandi.
- È l'unica poco correlata con le altre (0,10-0,21). Ma una strategia che perde non
  diversifica: riduce il rendimento.

### 3. breakout: canale di Donchian + volumi [1d]

**Logica.**
- Compra quando la chiusura supera il massimo delle ultime N barre e il volume della barra
  supera di un multiplo la sua media a 20 barre: una rottura con partecipazione.
- Esce quando la chiusura scende sotto il minimo delle ultime M barre, o allo stop.
- Griglia: canali 20/10, 40/20, 55/20; moltiplicatore del volume 1, 1,5, 2; stop 2 o
  3 ATR.

**Funziona** quando la volatilità esplode da una fase laterale verso un trend: +61% nel
2020, +40% nel 2021.

**Fallisce** nelle fasi laterali con false rotture: −8% nel 2022, quasi piatta nel
2025-2026.

**Esito: buona, quarta.** Sharpe 1,12, drawdown 16,9%. Ma ha tre debolezze:
- pochi trade: 120 in sette anni, circa 17 l'anno;
- un risultato che poggia su pochissimi trade: i 5 migliori fanno l'84% del totale,
  misurato in R;
- il filtro sui volumi si comporta diversamente sulle coppie USDC (vedi "Il filtro sui
  volumi del breakout").

**Parametri attuali:** `entry_period=55, exit_period=20, volume_mult=2, stop_atr=2`, con
Sharpe in-sample di appena 0,27 sugli ultimi 24 mesi.

### 4. momentum: momentum multi-timeframe [4h]

**Logica.** Il timeframe giornaliero dà la direzione, il 4h il momento.
- Si opera solo se il rendimento delle ultime N barre giornaliere è positivo.
- Ingresso quando l'RSI a 4h torna sopra una soglia, con la chiusura sopra la sua media a
  50 barre: compra la ripresa del movimento dopo una pausa, non la rottura.
- Uscita quando il rendimento giornaliero diventa negativo, quando l'RSI scende sotto 40, o
  allo stop.
- Griglia: 30, 60 o 90 giorni; soglia RSI 50, 55, 60; stop 2 o 3 ATR.

**Funziona** nei trend con pause: +89% nel 2020, +104% nel 2021.

**Fallisce** ai punti di svolta, perché il filtro giornaliero reagisce con giorni di
ritardo, e nei mercati piatti: −7% nel 2022, −11% nel primo semestre 2023.

**Esito: buona, terza.** CAGR 28,4%, Sharpe 1,25. Ma è la meno solida al cambiare dei
dettagli:
- lo stesso codice sul timeframe 1h è mediocre: Sharpe 0,48, drawdown 65%;
- il passaggio da in-sample a out-of-sample le costa più che alle altre: lo Sharpe
  out-of-sample è il 77% di quello in-sample, il CAGR il 57%;
- con costi doppi peggiora cinque delle sette combinazioni in cui entra.

**Parametri attuali:** `trend_bars=30, trigger_rsi=50, stop_atr=2`, con Sharpe in-sample
0,96.

### 5. rotation: rotazione per forza relativa con filtro BTC [1d] (la mia proposta)

**Perché per questo mercato.**
- Le cripto si muovono insieme, guidate da BTC, ma a velocità molto diverse. Le monete più
  forti delle ultime settimane tendono a restare in testa per un po'. È il momentum
  "trasversale", documentato per le cripto da Liu, Tsyvinski e Wu ("Common Risk Factors in
  Cryptocurrency", Journal of Finance, 2022).
- I mercati ribassisti delle cripto sono lunghi e profondi: −64% per BTC nel 2022, −89% di
  drawdown per il paniere. Un bot che può solo comprare li evita solo stando in stablecoin.
  BTC sotto la sua media a 200 giorni segna quel regime.

**Logica.**
- Ogni giorno ordina il paniere per rendimento degli ultimi N giorni.
- Tiene le prime 2 o 3 monete con rendimento positivo, solo mentre BTC chiude sopra la sua
  media a 200 giorni.
- Esce quando una moneta scivola oltre il posto successivo (un margine che evita scambi
  avanti e indietro), quando il suo rendimento diventa negativo, quando il regime si spegne,
  o allo stop.
- Griglia: 30, 60 o 90 giorni; 2 o 3 monete; stop 2 o 3 ATR.

**Funziona** nelle fasi rialziste con una leadership chiara: +42% nel 2021, +40% nel 2023.
Nel 2022 non ha mai operato: il filtro su BTC l'ha tenuta fuori dal mercato ribassista
(0%, contro −64% di BTC).

**Fallisce** nei cambi di regime rapidi, perché esce solo alla chiusura giornaliera, dopo
il primo calo. E quando la leadership cambia ogni pochi giorni: compra tardi e vende basso
(−2,2% nel primo semestre 2024, −1,9% nel primo semestre 2025).

**Esito: buona, prima in classifica.**
- Sharpe 1,47, Calmar 1,41, drawdown 11,5%, 86% delle finestre senza perdite.
- È l'unica con lo Sharpe out-of-sample pari a quello in-sample (rapporto 1,03).
- Il CAGR (16,2%) è contenuto perché l'esposizione media è bassa (7,6%). Con l'1% di
  rischio per trade e uno stop a 3 ATR giornalieri ogni posizione vale circa il 7%
  dell'equity, e la strategia è investita la metà del tempo.

**Parametri attuali:** `lookback_bars=30, top=3, stop_atr=3`, con Sharpe in-sample 0,74
sugli ultimi 24 mesi.

## Risultati in-sample e out-of-sample

Out-of-sample: le 14 porzioni da 6 mesi cucite, dal 01/01/2020 al 09/12/2026, senza i
limiti di perdita del conto.

| Strategia | ROI | CAGR | Sharpe | Sortino | Calmar | Max DD | Profit factor | Win rate | Trade | Esposizione media |
|:--|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| rotation [1d] | +183,7% | +16,2% | 1,47 | 2,57 | 1,41 | 11,5% | 3,60 | 47% | 196 | 7,6% |
| trend [4h] | +649,0% | +33,6% | 1,44 | 2,41 | 1,30 | 26,0% | 1,83 | 27% | 446 | 24,4% |
| momentum [4h] | +465,9% | +28,4% | 1,25 | 2,25 | 0,99 | 28,6% | 1,62 | 31% | 552 | 18,0% |
| breakout [1d] | +190,1% | +16,6% | 1,12 | 1,77 | 0,98 | 16,9% | 3,02 | 42% | 120 | 11,5% |
| reversion [4h] | −16,3% | −2,5% | −0,52 | −0,59 | −0,11 | 24,0% | 0,72 | 55% | 181 | 1,5% |

In-sample: media delle 14 finestre di 24 mesi. ROI e trade sono per finestra.

| Strategia | ROI | CAGR | Sharpe | Sortino | Calmar | Max DD | Profit factor | Win rate | Trade | Esposizione media |
|:--|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| rotation [1d] | +37,4% | +16,9% | 1,43 | 2,45 | 1,72 | 10,0% | 4,18 | 42% | 53,6 | 7,7% |
| trend [4h] | +114,6% | +44,9% | 1,63 | 2,81 | 2,70 | 18,1% | 3,13 | 31% | 113,9 | 24,1% |
| momentum [4h] | +140,8% | +49,4% | 1,64 | 3,04 | 2,77 | 17,5% | 2,62 | 35% | 145,4 | 17,3% |
| breakout [1d] | +40,9% | +17,9% | 1,15 | 1,86 | 1,52 | 11,5% | 5,38 | 43% | 30 | 10,5% |
| reversion [4h] | +1,6% | +0,7% | 0,12 | 0,23 | 0,15 | 6,0% | 1,09 | 60% | 51,5 | 1,5% |

Passando dall'in-sample all'out-of-sample:
- rotation e breakout tengono quasi tutto;
- trend e momentum cedono di più: il CAGR perde 11 e 21 punti, il profit factor si
  dimezza circa;
- il drawdown out-of-sample è più alto per tutte, come c'è da aspettarsi su sette anni
  continui contro finestre di due.

## Classifica

| # | Strategia | Esito | Sharpe OOS | Calmar OOS | Finestre senza perdite | Sharpe OOS / IS | Parametri cambiati |
|--:|:--|:--|--:|--:|--:|--:|--:|
| 1 | rotation [1d] | buona | 1,47 | 1,41 | 86% | 1,03 | 10 su 13 |
| 2 | trend [4h] | buona | 1,44 | 1,30 | 64% | 0,88 | 9 su 13 |
| 3 | momentum [4h] | buona | 1,25 | 0,99 | 64% | 0,77 | 8 su 13 |
| 4 | breakout [1d] | buona | 1,12 | 0,98 | 64% | 0,98 | 10 su 13 |
| 5 | reversion [4h] | **scartata** | −0,52 | −0,11 | 43% | negativo | 10 su 13 |

**Scartata: reversion**, perché perde out-of-sample (e già in-sample non guadagnava). Sui
timeframe principali nessuna strategia ha troppo pochi trade. Nella variante sul
giornaliero, reversion ne fa solo 28 in sette anni: sarebbe scartata anche per questo.

I parametri migliori cambiano spesso da una finestra all'altra (8-10 volte su 13 rinnovi).
Nessuna combinazione domina: la superficie dei risultati è piatta o rumorosa. Per questo la
scelta usa la media delle combinazioni vicine, e per questo serve il confronto che segue.

## Riottimizzare ogni sei mesi serve?

Stessi mesi out-of-sample, con i parametri predefiniti nel codice (scritti prima
dell'analisi) mai cambiati:

| Strategia | CAGR walk-forward | Sharpe walk-forward | CAGR parametri fissi | Sharpe parametri fissi |
|:--|--:|--:|--:|--:|
| rotation | +16,2% | 1,47 | +10,2% | 1,17 |
| trend | +33,6% | 1,44 | +25,6% | 1,24 |
| momentum | +28,4% | 1,25 | +20,7% | 1,07 |
| breakout | +16,6% | 1,12 | +18,0% | 1,17 |
| reversion | −2,5% | −0,52 | −0,0% | 0,00 |

Riottimizzare aiuta tre strategie su quattro, di poco: lo Sharpe sale di 0,2-0,3. È
un'informazione utile anche al contrario: con parametri fissi ragionevoli quattro
strategie su quattro guadagnano lo stesso. Il vantaggio viene dalla logica più che dalla
taratura.

## Anno per anno (out-of-sample)

| | 2020 | 2021 | 2022 | 2023 | 2024 | 2025 | 2026 (al 09/12) |
|:--|--:|--:|--:|--:|--:|--:|--:|
| rotation | +18% | +42% | 0% | +40% | +9% | +4% | +7% |
| trend | +179% | +32% | −13% | +88% | +9% | +28% | −11% |
| momentum | +89% | +104% | −7% | +19% | +10% | +20% | +1% |
| breakout | +61% | +40% | −8% | +16% | +13% | +1% | +5% |
| reversion | +4% | −1% | −9% | +3% | −10% | −2% | −3% |
| portafoglio (con i limiti del bot) | +63% | +47% | −11% | +13% | +16% | +19% | +20% |
| BTC comprato e tenuto | +305% | +59% | −64% | +156% | +121% | −6% | −43% |
| BTC sopra la media a 200 giorni | +175% | −23% | 0% | +93% | +80% | −18% | +3% |
| paniere comprato e tenuto | +272% | +673% | −60% | +47% | +164% | −36% | −51% |

- La maggior parte dei guadagni viene dal 2020-21 e dal 2023.
- Negli anni ribassisti le strategie perdono poco: tra 0% e −13% nel 2022 (BTC −64%), tra
  −11% e +7% nel 2026 (BTC −43% finora).
- Dal 2024 i rendimenti sono modesti.
- Il +20% del portafoglio nel 2026 viene quasi tutto da un solo trade: momentum su NEAR,
  settembre 2026, +6.471 USDC su circa 33.000. Ne parlo in "Portafoglio".

![Equity out-of-sample](img/strategies-equity.png)

## Confronto con il semplice possesso

Stessi mesi, agli stessi costi per operazione:

| Riferimento | CAGR | Sharpe | Calmar | Max drawdown | Esposizione |
|:--|--:|--:|--:|--:|--:|
| BTC comprato e tenuto | +32,1% | 0,77 | 0,42 | 77,2% | 100% |
| BTC sopra la media a 200 giorni | +30,2% | 0,85 | 0,46 | 65,7% | 58,4% |
| paniere comprato e tenuto | +46,4% | 0,87 | 0,52 | 89,1% | 100% |

Il paniere comprato e tenuto ha pesi uguali sulle 6 monete già quotate a inizio 2020.

Comprare e tenere ha reso più di quasi tutte le strategie, ma con drawdown del 77-89%: chi
l'ha fatto ha visto sparire tre quarti del capitale nel 2022. Le quattro strategie tenute
rendono meno o uguale, con drawdown da un terzo a un settimo. Su Sharpe e Calmar battono
tutti i riferimenti.

## Correlazione

Correlazione dei rendimenti giornalieri out-of-sample:

| | rotation | trend | momentum | breakout | reversion |
|:--|--:|--:|--:|--:|--:|
| rotation | 1,00 | 0,62 | 0,55 | 0,57 | 0,15 |
| trend | 0,62 | 1,00 | 0,66 | 0,58 | 0,18 |
| momentum | 0,55 | 0,66 | 1,00 | 0,52 | 0,10 |
| breakout | 0,57 | 0,58 | 0,52 | 1,00 | 0,21 |
| reversion | 0,15 | 0,18 | 0,10 | 0,21 | 1,00 |

![Correlazione](img/strategies-correlation.png)

## Portafoglio

**Regola, fissata prima dei risultati.** Prendo le strategie tenute in ordine di classifica
e salto quelle con correlazione superiore a 0,7 con una già inclusa. Le correlazioni sono
tutte tra 0,52 e 0,66, quindi entrano tutte e quattro: rotation, trend, momentum,
breakout.

Il portafoglio è simulato su un solo conto con tutte le regole del bot: limiti di perdita a
24 ore e 7 giorni, blocco per drawdown. Accanto, ogni strategia da sola con le stesse
regole. Il portafoglio vale la pena solo se fa meglio della migliore da sola.

| | Portafoglio | rotation da sola | trend da sola | momentum da sola | breakout da sola |
|:--|--:|--:|--:|--:|--:|
| CAGR | +21,8% | +16,4% | +16,2% | +22,7% | +14,8% |
| Sharpe | 1,17 | 1,48 | 0,92 | 1,11 | 1,03 |
| Sortino | 1,96 | 2,58 | 1,43 | 1,95 | 1,62 |
| Calmar | 0,83 | 1,45 | 0,50 | 0,81 | 0,76 |
| Max drawdown | 26,4% | 11,4% | 32,4% | 28,2% | 19,3% |
| Profit factor | 1,88 | 3,75 | 1,53 | 1,61 | 2,77 |
| Win rate | 33% | 46% | 25% | 31% | 39% |
| Trade | 583 | 193 | 446 | 535 | 120 |
| Esposizione media | 19,1% | 7,6% | 20,4% | 16,3% | 11,1% |

![Portafoglio](img/strategies-portfolio.png)

Ho simulato anche tutte le 15 combinazioni delle quattro strategie, in tutte e tre le
verifiche con le stesse strategie e gli stessi timeframe. Ogni cella riporta tre valori:
analisi principale / costi doppi / solo BTC ed ETH.

| Combinazione | CAGR | Max drawdown | Calmar | Riprese dopo un blocco |
|:--|--:|--:|--:|--:|
| rotation | 16 / 13 / 11% | 11 / 12 / 11% | 1,45 / 1,09 / 1,04 | 0 / 0 / 0 |
| rotation + trend | 23 / 24 / 15% | 29 / 30 / 16% | 0,78 / 0,79 / 0,95 | 8 / 12 / 1 |
| rotation + trend + breakout | 25 / 26 / 17% | 22 / 22 / 18% | 1,13 / 1,17 / 0,99 | 5 / 7 / 2 |
| rotation + trend + momentum | 26 / 21 / 23% | 34 / 37 / 12% | 0,75 / 0,57 / 1,92 | 6 / 8 / 0 |
| tutte e quattro | 22 / 19 / 21% | 26 / 37 / 12% | 0,83 / 0,51 / 1,66 | 3 / 8 / 0 |

"Riprese dopo un blocco" conta le ripartenze dopo un blocco per drawdown o una sosta appena
sopra il limite (vedi "Limiti e rischi"). Ognuna equivale a un `/resume` che azzera il
picco.

Cosa dicono questi numeri:

1. **Con otto monete e i limiti del conto, aggiungere strategie alza il rendimento ma
   alza di più il drawdown.** Nessuna combinazione batte rotation da sola sul Calmar in
   tutte e tre le verifiche.
   - Nell'analisi principale rotation da sola è la prima; con costi doppi è seconda.
   - Con solo BTC ed ETH, invece, quasi tutte le combinazioni la battono (Calmar fino a
     1,92 contro 1,04). Con due monete le strategie aprono meno posizioni insieme e i
     limiti del conto pesano meno. Il problema non è combinare: è il rischio che si
     accumula quando molte posizioni sono aperte insieme sotto limiti stretti.
   - L'unica combinazione vicina a rotation da sola in tutte e tre le verifiche è rotation
     + trend + breakout. Ma l'ho individuata guardando i risultati out-of-sample di 15
     combinazioni: anche questa è un'ottimizzazione, quindi i suoi numeri sono
     ottimistici.
2. **I risultati delle combinazioni dipendono molto dal percorso.**
   - Il portafoglio delle quattro ha Calmar 0,83, 0,51 o 1,66 a seconda della verifica.
   - La combinazione migliore con solo BTC ed ETH (rotation + trend + momentum, Calmar
     1,92) è tra le peggiori nelle altre due (0,75 e 0,57).
   - Nel 2026 deve quasi tutto il suo +20% a un solo trade (momentum su NEAR, da 1,89 a
     4,61 tra settembre e ottobre 2026). Quel trade nelle simulazioni delle singole
     strategie non c'è: lì il budget di rischio era impegnato altrove.
3. **Non esistono, qui, strategie poco correlate che guadagnino.** Le quattro tenute sono
   tutte long sullo stesso mercato e salgono e scendono insieme. Lo dico apertamente perché
   era la richiesta: un portafoglio di strategie poco correlate, su questo mercato e con
   posizioni solo long, non l'ho trovato.

**Proposta.**
- **Per partire: rotation da sola.** È prima in classifica. Con i limiti del conto è la
  migliore per Calmar nell'analisi principale e la seconda con costi doppi. In nessuna
  verifica ha mai fatto scattare il blocco per drawdown.
- **Per più rendimento, accettando circa il doppio del drawdown:** rotation + trend +
  breakout, la combinazione più coerente tra le verifiche. CAGR 17-26%, drawdown 18-22%, da
  2 a 7 riprese dopo un blocco in sette anni.
  - Il breakout va usato con `volume_mult: 1.0` (vedi "Il filtro sui volumi del
    breakout").
  - La attiverei solo dopo qualche mese di rotation senza sorprese, prima in paper e poi
    dal vivo.

## Verifiche di robustezza

### Costi doppi, solo BTC ed ETH, timeframe vicini

Out-of-sample, ogni strategia da sola, senza i limiti del conto. Ogni cella riporta CAGR /
Sharpe / max drawdown.

| Strategia | Analisi principale | Costi doppi | Solo BTC ed ETH | Timeframe vicino |
|:--|:--|:--|:--|:--|
| rotation | 16,2% / 1,47 / 11,5% | 12,7% / 1,26 / 11,9% | 11,1% / 1,30 / 10,7% | [4h] 24,3% / 1,33 / 21,6% |
| trend | 33,6% / 1,44 / 26,0% | 36,7% / 1,49 / 23,7% | 16,5% / 1,14 / 15,9% | [1d] 11,0% / 0,84 / 21,3% |
| momentum | 28,4% / 1,25 / 28,6% | 25,9% / 1,16 / 31,9% | 11,1% / 1,06 / 19,1% | [1h] 9,8% / 0,48 / 65,3% |
| breakout | 16,6% / 1,12 / 16,9% | 16,3% / 1,11 / 16,9% | 9,8% / 1,03 / 13,8% | [4h] 30,4% / 1,30 / 29,9% |
| reversion | −2,5% / −0,52 / 24,0% | −3,3% / −0,68 / 26,8% | −2,6% / −0,92 / 18,3% | [1d] −0,2% / −0,07 / 6,4% |

**Costi doppi** (spread 0,10%, slippage 0,10%, slittamento degli stop 0,40%; la
commissione resta 0,10%):
- nessun giudizio cambia;
- rotation perde di più (Sharpe da 1,47 a 1,26);
- il trend fa persino meglio. Non è un effetto dei costi: con costi diversi la scelta dei
  parametri cambia percorso. Dà un'idea del rumore: ±3 punti di CAGR.

**Solo BTC ed ETH**, le due monete che nessuno avrebbe escluso nel 2018:
- rendimenti dimezzati, Sharpe tutti sopra 1;
- è la verifica meno toccata dal problema del paniere scelto oggi (vedi "Limiti e
  rischi").

**Timeframe vicini:**
- rotation e breakout reggono anche su 4h;
- il trend sul giornaliero è solo "discreto";
- il momentum su 1h è "mediocre", con un drawdown del 65%. È il segnale più chiaro che il
  momentum è fragile.

### USDC contro USDT

Le coppie USDC di tutte le otto monete hanno uno storico continuo dal settembre 2024. Su
quel periodo (01/09/2024-09/12/2026) ho simulato le strategie con i parametri attuali sulle
candele USDC, quelle che il bot scambia davvero, e sulle USDT usate nell'analisi.

Non è una misura di rendimento: i parametri sono stati scelti su quasi lo stesso periodo.
Serve solo a confrontare le due serie di prezzi.

| Strategia | CAGR USDT / USDC | Sharpe USDT / USDC | Trade USDT / USDC | Stessi trade | Correlazione giornaliera |
|:--|--:|--:|--:|--:|--:|
| rotation [1d] | 11,6% / 11,7% | 1,46 / 1,47 | 64 / 63 | 98% | 1,00 |
| trend [4h] | 17,4% / 17,6% | 0,98 / 0,98 | 60 / 61 | 75% | 1,00 |
| momentum [4h] | 31,0% / 31,8% | 1,46 / 1,50 | 190 / 189 | 93% | 1,00 |
| breakout [1d] | 11,1% / 4,0% | 1,01 / 0,47 | 18 / 23 | 32% | 0,94 |
| reversion [4h] | −2,4% / −2,5% | −0,74 / −0,72 | 30 / 32 | 88% | 0,97 |

Per quattro strategie su cinque le due serie danno lo stesso risultato. Nel trend i trade
diversi sono gli stessi movimenti presi una barra prima o dopo: la correlazione è 0,996.
Il breakout no.

### Il filtro sui volumi del breakout

Stesso periodo e stessi parametri, cambiando solo il moltiplicatore del volume:

| volume_mult | Sharpe USDT | Sharpe USDC | Stessi trade |
|--:|--:|--:|--:|
| 0 (nessun filtro) | 0,85 | 0,84 | 100% |
| 1,0 | 0,88 | 0,88 | 91% |
| 1,5 | 0,80 | 0,88 | 73% |
| 2,0 | 1,01 | 0,47 | 32% |

La causa è il volume, non il prezzo:
- il volume delle coppie USDC è tra il 9% e il 31% di quello delle coppie USDT;
- i giorni con volume doppio della media sono più frequenti su USDC (58-87 contro 42-76 in
  15 mesi, a seconda della moneta), e solo in parte gli stessi.

Un filtro a 2 volte la media, tarato sui volumi USDT, sulle coppie USDC è un'altra
strategia. Con `volume_mult: 1.0` le due serie concordano al 91%. È anche il valore scelto
più spesso dal walk-forward (8 finestre su 14). Per questo, se attivi il breakout, nel file
di configurazione c'è 1.0 e non il 2.0 scelto sugli ultimi 24 mesi.

### Da quanti trade dipende il risultato

Somma dei risultati dei trade out-of-sample, in R (multipli del rischio iniziale, così i
trade del 2020 pesano come quelli del 2026):

| Strategia | Trade | I 5 trade migliori | Il 10% migliore dei trade | Trade mediano |
|:--|--:|--:|--:|--:|
| rotation | 196 | 55% del totale | 106% | −0,04 R |
| trend | 446 | 47% | 147% | −0,49 R |
| momentum | 552 | 53% | 145% | −0,41 R |
| breakout | 120 | 84% | 108% | −0,33 R |

È il profilo tipico di chi segue i trend:
- il trade mediano perde;
- il 10% migliore dei trade fa più di tutto il risultato;
- il restante 90%, nel complesso, perde.

Due conseguenze pratiche:
- **saltare pochi segnali buoni cambia l'anno.** Bot fermo, exchange irraggiungibile, un
  segnale scartato: ognuno può costare il trade che faceva il risultato. Per questo conta
  che il bot resti acceso e che i rifiuti siano rari;
- **un anno piatto non vuol dire che la strategia si è rotta.** Con 25-30 trade l'anno, un
  anno senza il trade grande è normale (rotation: 0% nel 2022, +4% nel 2025).

## Limiti e rischi

1. **Il paniere è scelto oggi.** Le otto monete sono quelle grandi e liquide nel 2026.
   Nell'analisi mancano quelle che nel frattempo sono crollate o sparite (per esempio LUNA
   nel 2022), che una strategia di momentum avrebbe potuto comprare al momento sbagliato.
   È un errore a favore delle strategie, e non so misurarlo con questi dati. La verifica
   solo BTC ed ETH ne è quasi immune: rendimenti dimezzati, Sharpe sopra 1.
2. **Gli ultimi due anni sono deboli.** Dal 2024 i rendimenti sono modesti, e sugli ultimi
   24 mesi le strategie hanno Sharpe in-sample tra 0,27 (breakout) e 0,96 (momentum). Non
   so se è un regime passeggero o la fine di un'anomalia: il walk-forward se ne accorgerà
   prima di me.
3. **Il risultato poggia su pochi trade grandi** (sezione precedente).
4. **I limiti del conto penalizzano chi segue i trend.** Il rischio aperto massimo (3%) è
   uguale al limite di perdita a 24 ore, e i limiti misurano l'equity, profitti non
   incassati compresi. Una giornata storta su tre posizioni aperte basta a fermare il bot
   per 24 ore: il trend da solo, con i limiti, si è fermato 54 volte. Non propongo di
   cambiare i limiti: sono una tua scelta di prudenza, e rotation, la strategia che
   raccomando, li tocca poco.
5. **Ogni sblocco del limite di drawdown azzera il picco.** Il −15% limita la perdita da
   un picco, non la perdita totale. Nelle simulazioni ogni blocco riparte dopo 7 giorni con
   un nuovo picco. Con trend + breakout sui timeframe vicini, 13 ripartenze hanno portato
   il drawdown complessivo al 61%. Dal vivo lo sblocco è a mano: dopo un blocco, prima di
   `/resume`, conviene capire cosa è successo.
6. **Vicino al limite di drawdown il bot non si blocca: rimpicciolisce.**
   - Il rischio di ogni trade è limitato dal margine rimasto sopra il −15%. Con poco
     margine il bot continua a operare con trade sempre più piccoli, finché scendono sotto
     il minimo dell'exchange e ogni segnale viene rifiutato.
   - In quella situazione arrivano le notifiche dei rifiuti, ma non scatta il blocco
     formale né l'avviso critico che chiede una decisione.
   - Nelle simulazioni la tratto come un blocco ("fermo appena sopra il limite di
     drawdown").
   - **Propongo** di farlo anche dal vivo: quando il margine rimasto è meno di metà del
     rischio di un trade, blocco formale con avviso e sblocco manuale. Non l'ho
     implementato: tocca il Risk Manager e la guardia, aspetto il tuo ok.
7. **Il capitale lavora poco.** Con l'1% di rischio per trade e stop larghi, rotation
   impegna in media il 7,6% dell'equity, e il resto resta in USDC. Rendimento e drawdown
   crescono all'incirca insieme al rischio per trade. Il rischio per trade è una tua
   decisione: non la cambio.
8. **Dal vivo non sarà identico al backtest.**
   - Ordini IOC eseguiti in parte, un minuto di ritardo, il bot fermo per manutenzione.
   - Le commissioni pagate nella moneta comprata: da verificare sui primi trade reali, è
     nella checklist della Fase 5.
   - In paper trading confronta ogni mese i trade del bot con `ksb backtest` sullo stesso
     periodo. Se divergono, fermati e cerchiamo il motivo.

## Raccomandazione

1. Attivare **rotation [1d]** con i parametri attuali, in paper trading. Le altre strategie
   restano configurate ma spente (`enabled: false`).
2. **Ogni sei mesi** (il prossimo: giugno 2027) rifare l'analisi:
   ```bash
   ksb data download
   ```
   ```bash
   nice ksb walkforward
   ```
   Poi copiare nel file di configurazione i "Parametri per l'uso dal vivo" del report e
   riavviare l'engine. È lo stesso passo che il walk-forward ha simulato ogni sei mesi.
   L'analisi completa richiede circa 600 MB di RAM e qualche minuto.
3. **Se dopo qualche mese vuoi più rendimento**, aggiungere trend e breakout (con
   `volume_mult: 1.0`), sapendo che il drawdown atteso raddoppia.
4. **Non attivare momentum**, anche se il giudizio formale è "buona": è la più fragile tra
   le tenute. E non attivare reversion, scartata.

## Configurazione

In `config/settings.yaml`, sezione `strategies` (la stessa di
`config/settings.example.yaml`):

```yaml
strategies:
  manual:
    enabled: true
    sources: [internal]
  rotation:
    enabled: true
    kind: rs_rotation
    timeframes: [1d]
    params: {lookback_bars: 30, top: 3, stop_atr: 3.0}
  trend:
    enabled: false
    kind: ema_adx_trend
    timeframes: [4h]
    params: {fast: 50, slow: 200, adx_min: 15.0, stop_atr: 3.0}
  breakout:
    enabled: false
    kind: donchian_breakout
    timeframes: [1d]
    params: {entry_period: 55, exit_period: 20, volume_mult: 1.0, stop_atr: 2.0}
  momentum:
    enabled: false
    kind: mtf_momentum
    timeframes: [4h]
    params: {trend_bars: 30, trigger_rsi: 50.0, stop_atr: 2.0}
  reversion:
    enabled: false
    kind: bollinger_rsi_reversion
    timeframes: [4h]
    params: {bb_std: 2.0, rsi_max: 30.0, stop_atr: 2.0}
```

- Le strategie spente restano disponibili per `ksb backtest`, `/backtest` e
  `ksb walkforward`.
- Un parametro omesso prende il valore predefinito del codice; uno sconosciuto o fuori
  intervallo blocca l'avvio.
- Ogni strategia usa tutto il paniere (`symbols`), salvo una lista `symbols` sua.
- Rotation richiede BTC nel paniere: è la moneta del filtro di regime.
