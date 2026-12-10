# Guida passo passo

Cosa fare, in ordine, da adesso al conto reale. I dettagli tecnici sono nel [README](../README.md) e
nell'[architettura](ARCHITECTURE.md).

**Come leggere i comandi.** Ogni riquadro contiene un solo comando: copialo così com'è, incollalo e
premi Invio. Sopra ogni gruppo è scritto dove va lanciato:

- **sul PC**: in PowerShell, sul tuo computer;
- **sul VPS**: nel terminale del VPS, dopo esserti collegato con `ssh root@IP_DEL_VPS`.

Le parole in MAIUSCOLO (per esempio `IP_DEL_VPS`) vanno sostituite con il valore vero.

## Dove siamo

- Le fasi 1–4 sono completate e unite nel branch `main`. Il bot riceve segnali dalle sue strategie
  (o da TradingView), li controlla, calcola il rischio, apre le posizioni e le protegge con gli
  stop. Si ferma da solo se perde troppo, e si comanda da Telegram.
- Manca la Fase 5: Docker, segreti cifrati, controlli prima del live e il live vero e proprio.
  Fino ad allora il codice rifiuta la modalità live: il bot lavora in paper (soldi finti, prezzi
  veri di Binance) o sul testnet.
- In paper gira la strategia `rotation`. Adesso non compra nulla, ed è giusto così: BTC è sotto la
  sua media a 200 giorni dal 12 novembre 2026, e in quel caso la strategia aspetta. Per questo ti
  consiglio di accendere anche `trend`, solo in paper (passo 4).
- Il paper conta già come prova per il live: la Fase 5 cambia come si installa il bot, non come
  decide i trade. Prima lo avvii, prima hai i dati per decidere.

## 1. Aggiorna il VPS (una volta, adesso)

**Sul PC:**

```powershell
ssh root@IP_DEL_VPS
```

**Sul VPS:**

1. Entra nella cartella del bot:

   ```bash
   cd ~/signalsbot
   ```

2. Ferma il bot, se sta girando:

   ```bash
   pkill -TERM -f "ksb (engine|guardian|telegram|api)"
   ```

   Dopo qualche secondo controlla che non sia rimasto acceso nulla:

   ```bash
   pgrep -af "bin/ksb "
   ```

   Non deve stampare niente; se stampa ancora righe, aspetta qualche secondo e ripeti. Poi chiudi
   la sessione tmux del passo 2, se c'è:

   ```bash
   tmux kill-session -t ksb
   ```

   Se risponde `can't find session: ksb`, `no server running` o `command not found`, non c'era:
   va bene così.

3. Controlla che non ci siano modifiche locali ai file del progetto:

   ```bash
   git status --short
   ```

   Non deve stampare niente: `config/settings.yaml`, `.env` e la cartella `data/` sono esclusi da
   git e non compaiono. Se compaiono file, fermati e mandami l'output.

4. Scarica il codice nuovo e passa a `main`:

   ```bash
   git fetch origin
   ```

   ```bash
   git checkout main
   ```

   ```bash
   git pull --ff-only origin main
   ```

5. Attiva l'ambiente Python e installa le dipendenze nuove:

   ```bash
   . .venv/bin/activate
   ```

   ```bash
   pip install -e .
   ```

6. Aggiorna il file di configurazione. La Fase 4 ha aggiunto sezioni nuove (paniere di 8 monete,
   strategie, ricerca): si riparte dal file di esempio e si rimettono i tuoi valori. **Se hai già
   fatto l'aggiornamento della Fase 4 partendo dal file di esempio nuovo, salta questo punto.**

   Salva una copia del file attuale, fuori dalla cartella del progetto:

   ```bash
   cp config/settings.yaml ~/settings.yaml.bak
   ```

   Copia il file di esempio al suo posto:

   ```bash
   cp config/settings.example.yaml config/settings.yaml
   ```

   Guarda le differenze tra il vecchio e il nuovo (le righe con `<` sono del tuo file vecchio,
   quelle con `>` del nuovo):

   ```bash
   diff ~/settings.yaml.bak config/settings.yaml
   ```

   Apri il file nuovo:

   ```bash
   nano config/settings.yaml
   ```

   e rimetti i tuoi valori personali:
   - `allowed_user_ids` (sezione `telegram`): il tuo user ID Telegram, es. `[123456789]`;
   - `daily_report_time` (sezione `telegram`) e `initial_balance` (sezione `paper`), se li avevi
     cambiati;
   - ogni altro valore che avevi cambiato tu e che vedi nel `diff`, tranne le sezioni `symbols` e
     `strategies`, che restano come nel file nuovo.

   Salva con Ctrl-O e Invio, esci con Ctrl-X.

7. Carica i segreti nella shell:

   ```bash
   set -a; . ./.env; set +a
   ```

8. Scarica le candele storiche, che servono a `/backtest` (la prima volta qualche minuto):

   ```bash
   ksb data download
   ```

9. Controlla lo stato:

   ```bash
   ksb status
   ```

   Deve mostrare la modalità paper e nessun blocco (o solo quelli che sai di avere).

## 2. Avvia il bot in modo che resti acceso

Finora i processi del bot vivevano dentro la sessione SSH: se la connessione cadeva, si fermavano.
Con `tmux` restano accesi anche a terminale chiuso. È una soluzione provvisoria: con la Fase 5
(Docker) partiranno da soli.

**Sul VPS**, una volta sola, installa tmux:

```bash
apt install -y tmux
```

**Avvio.** Ogni volta che devi avviare il bot, lancia questi comandi uno alla volta, nel terminale
normale del VPS. Creano una sessione tmux di nome `ksb` con tre finestre, una per processo, e ci
avviano engine, guardian e bot Telegram. Non servono scorciatoie da tastiera.

1. La sessione, con la finestra dell'engine:

   ```bash
   tmux new-session -d -s ksb -n engine
   ```

   Se risponde `duplicate session: ksb`, la sessione c'è già: fermala come in «Fermare il bot»
   qui sotto e ricomincia.

2. Le finestre del guardian e del bot:

   ```bash
   tmux new-window -t ksb -n guardian
   ```

   ```bash
   tmux new-window -t ksb -n telegram
   ```

3. Avvia i tre processi, ognuno nella sua finestra. Ogni riga entra nella cartella, attiva
   l'ambiente Python, carica i segreti e lancia il processo:

   ```bash
   tmux send-keys -t ksb:engine 'cd ~/signalsbot && . .venv/bin/activate && set -a && . ./.env && set +a && ksb engine' Enter
   ```

   ```bash
   tmux send-keys -t ksb:guardian 'cd ~/signalsbot && . .venv/bin/activate && set -a && . ./.env && set +a && ksb guardian' Enter
   ```

   ```bash
   tmux send-keys -t ksb:telegram 'cd ~/signalsbot && . .venv/bin/activate && set -a && . ./.env && set +a && ksb telegram' Enter
   ```

4. Dopo qualche secondo controlla che girino tutti e tre:

   ```bash
   pgrep -af "bin/ksb "
   ```

   Devono comparire tre righe, che finiscono con `ksb engine`, `ksb guardian` e `ksb telegram`. Se
   ne manca una, leggi l'errore nella sua finestra (qui sotto) e mandamelo.

Ora puoi chiudere la connessione con `exit`: il bot continua a girare.

**Leggere cosa scrivono i processi.** Le ultime 60 righe di una finestra, senza entrare in tmux (al
posto di `engine` puoi scrivere `guardian` o `telegram`; nei log non finiscono mai chiavi né
token):

```bash
tmux capture-pane -p -J -t ksb:engine -S -60
```

**Guardare i processi dal vivo.** Entra nella sessione:

```bash
tmux attach -t ksb
```

Dentro tmux i comandi sono due tasti in sequenza: tieni premuto **Ctrl** e premi **b**, **lascia
tutti e due i tasti**, poi premi il secondo tasto da solo, minuscolo:

- **Ctrl-b**, poi **0**, **1** o **2**: le finestre di engine, guardian e telegram. La barra verde
  in basso le elenca; l'asterisco segna quella in cui sei;
- **Ctrl-b**, poi **PagSu**: scorri indietro con le frecce o PagSu e PagGiù; **q** per tornare in
  fondo;
- **Ctrl-b**, poi **d**: esci da tmux lasciando tutto acceso. Anche chiudere la finestra di
  PowerShell va bene.

Se dopo Ctrl-b il secondo tasto non fa niente, di solito Ctrl era ancora premuto o la lettera era
maiuscola (controlla il Bloc Maiusc). Dentro tmux non premere Ctrl-C: ferma il processo della
finestra in cui sei.

**Riavviare un solo processo**, per esempio l'engine dopo un errore. Se è terminato, rilancialo
nella sua finestra, che ha già cartella, ambiente e segreti:

```bash
tmux send-keys -t ksb:engine 'ksb engine' Enter
```

Se invece è acceso ma bloccato, prima fermalo:

```bash
tmux send-keys -t ksb:engine C-c
```

Aspetta che termini (con `capture-pane` vedi tornare il prompt `root@…`), poi rilancialo come sopra.
Per guardian e bot è uguale, con `guardian` o `telegram` al posto di `engine` in entrambi i punti.

**Fermare il bot** (prima di un aggiornamento, o per ripartire da capo): i tre comandi del passo 1,
punto 2.

Se usi i segnali di TradingView (`api.enabled: true`), serve una quarta finestra:
`tmux new-window -t ksb -n api`, poi la riga di avvio con `ksb:api` e `ksb api`. Con il file di
esempio non serve.

**Dopo un riavvio del VPS** (aggiornamenti di sistema, manutenzione del provider) tmux e i processi
non ci sono più: rifai l'avvio dal punto 1.

## 3. Controlli dopo l'avvio (5 minuti)

1. **Sul VPS**, controlla che l'engine abbia caricato le strategie:

   ```bash
   tmux capture-pane -p -J -t ksb:engine -S -200 | grep strategies_ready
   ```

   Deve comparire una riga con `strategies_ready` e l'elenco delle strategie pronte, almeno
   `manual` e `rotation`. Se non compare niente, leggi le ultime righe dell'engine (passo 2) e
   mandamele.
2. Su Telegram:
   - `/status`: modalità PAPER, ingressi consentiti, processi engine, guardian e telegram attivi;
   - `/strategies`: `rotation` accesa;
   - `/backtest rotation tutti 1d 6m`: entro un paio di minuti arriva il report con il grafico.
3. **Sul VPS**, controlla che l'orologio sia sincronizzato (Binance rifiuta gli ordini con l'ora
   sbagliata):

   ```bash
   timedatectl
   ```

   Deve dire `System clock synchronized: yes`. Se dice `no`, scrivimelo.

## 4. Le strategie in paper

- **`rotation` resta accesa.** È la strategia raccomandata, la più stabile nell'analisi
  walk-forward ([STRATEGIES.md](STRATEGIES.md)). Tornerà a comprare quando BTC risalirà sopra la
  media a 200 giorni: non si può sapere quando.
- **Accendi anche `trend`, solo in paper.** Nel backtest ha fatto 18 trade negli ultimi 6 mesi:
  in poche settimane mette alla prova tutto il percorso (segnale, ordine, stop, uscita, notifiche,
  report) mentre `rotation` aspetta. Su Telegram: `/strategies`, tocca il pulsante di `trend`,
  conferma. La scelta resta salvata anche se riavvii il bot.
- **Prima del live `trend` va rispenta**, salvo una decisione diversa presa insieme guardando i
  risultati del paper. Nell'analisi si è fermata spesso per i limiti di perdita del conto, e
  `rotation` + `trend` insieme hanno avuto un drawdown massimo del 29%, contro l'11% della sola
  `rotation`.

## 5. Uso di tutti i giorni

In condizioni normali non devi fare niente: il bot lavora da solo e ti scrive.

- **Ogni mattina** (alle 08:00) arriva il report giornaliero: trade delle ultime 24 ore, variazione
  dell'equity, equity attuale, posizioni aperte, blocchi degli ingressi.
- **Quando vuoi**: `/status` (va tutto bene?), `/positions` (cosa è aperto), `/pnl settimana`.

Le notifiche, e cosa fare:

| Messaggio | Cosa vuol dire | Cosa fai |
|---|---|---|
| segnale, ordine eseguito, stop o target, posizione chiusa | il bot lavora | niente |
| Rifiutato: … | il bot ha scartato un segnale per le sue regole (stop troppo lontano, rischio aperto al massimo, budget esaurito…) | niente: sono le protezioni che funzionano |
| Strategia …: nessun nuovo ingresso dalla barra … calcolata troppo tardi | il calcolo è arrivato in ritardo | niente se capita di rado; se si ripete, guarda la finestra dell'engine |
| Strategia …: errore interno nel calcolo dei segnali | il calcolo è fallito; riprova da solo | se si ripete, mandami le ultime righe dell'engine |
| … errori consecutivi dall'exchange: niente nuovi ingressi per 15 minuti | Binance risponde male | niente: riparte da solo |
| 🛑 KILL SWITCH (perdita su 24 ore o su 7 giorni) | persi più del 3% in 24 ore o del 6% in 7 giorni | niente: gli ingressi ripartono da soli (vedi il passo 6) |
| 🛑 KILL SWITCH (drawdown dal massimo, o drawdown a meno di mezzo trade dal limite) | equity scesa del 15% dal massimo, o quasi | il bot resta fermo finché non decidi tu (passo 6) |
| ⚠️ L'engine non dà segni di vita | engine bloccato o spento | passo 6 |
| ⚠️ Il bot Telegram non dà segni di vita | processo telegram fermo | passo 6 |
| 🛑 Database irraggiungibile | il database non risponde | passo 6 |

## 6. Se qualcosa va storto

**Regola generale: se non capisci cosa succede, `/pause`.** Ferma subito i nuovi ingressi; le
posizioni aperte restano protette dai loro stop e le uscite continuano a funzionare. Poi scrivimi
con il messaggio ricevuto. `/resume` toglie la pausa quando hai capito.

**Kill switch delle 24 ore o dei 7 giorni.** Il bot ha perso più del previsto in poco tempo e si è
fermato da solo: niente nuovi ingressi per 24 ore (o 7 giorni), posizioni protette dagli stop. Non
devi fare niente: alla scadenza riparte. Con `/resume` puoi riprendere prima, ma solo se sai perché
ha perso.

**Blocco per drawdown.** Scatta quando l'equity scende del 15% dal suo massimo, oppure un po'
prima: quando il bot non ha posizioni e il margine rimasto è meno di mezzo trade, perché da lì
potrebbe aprire solo trade sempre più piccoli. Non si toglie da solo. Prima di `/resume`:

1. guarda `/pnl mese` e le notifiche delle ultime settimane: quale strategia ha perso, e quanto;
2. lancia `/backtest` della stessa strategia sullo stesso periodo: se anche il backtest perde in
   modo simile, è il mercato; se il bot ha perso molto di più, scrivimi prima di riprendere;
3. valuta se spegnere una strategia con `/strategies`.

`/resume` chiede due conferme: il massimo dell'equity riparte da quel momento, quindi da lì il bot
può perdere un altro 15%.

**L'engine non dà segni di vita.** Sul VPS leggi le sue ultime righe:

```bash
tmux capture-pane -p -J -t ksb:engine -S -60
```

Se in fondo c'è di nuovo il prompt `root@…`, l'engine è terminato: mandami le righe prima del
prompt. Poi riavvialo, o fermalo e riavvialo se è acceso ma bloccato, come in «Riavviare un solo
processo» (passo 2). All'avvio l'engine si riallinea con l'exchange prima di accettare nuovi
ingressi.

**Il bot Telegram non dà segni di vita.** Il guardian ti avvisa lo stesso: i suoi allarmi non
passano dal bot. Leggi le ultime righe della finestra `telegram` e riavvialo allo stesso modo.

**Database irraggiungibile.** Il guardian ha già cancellato gli ordini d'ingresso in attesa; le
posizioni restano protette dagli stop. Se il database è PostgreSQL sul VPS, guarda se è acceso:

```bash
systemctl status postgresql
```

Se è spento, avvialo:

```bash
systemctl start postgresql
```

Poi scrivimi: un database che si spegne da solo va capito.

**Il VPS si spegne o si riavvia.** I processi si fermano. Le posizioni:

- in paper gli stop li simula il bot: con l'engine spento non scattano. Quando l'engine riparte,
  uno stop superato nel frattempo si chiude al prezzo di quel momento, anche peggiore. Nessun soldo
  vero in gioco;
- in testnet e in live gli stop sono ordini veri su Binance: scattano anche con il VPS spento.

Quando il VPS torna su, rifai il passo 2.

**Binance in manutenzione o lento.** Dopo una serie di errori il bot sospende i nuovi ingressi per
15 minuti, ti avvisa e poi riprova da solo. Niente da fare.

## 7. Controlli periodici

**Ogni settimana** (5 minuti): `/status` e `/pnl settimana`. Sul VPS, lo spazio su disco:

```bash
df -h /
```

La colonna `Use%` deve restare sotto l'80%.

**Ogni mese, l'ultimo giorno** (15 minuti): confronta il paper con il backtest. È il controllo più
importante prima del live: dice se il bot dal vivo fa quello che la strategia fa sulla carta.

1. `/pnl mese`: trade chiusi nel mese, quanti in utile e quanti in perdita, variazione dell'equity.
   Le notifiche di apertura e chiusura dicono a quale strategia appartiene ogni trade.
2. Il backtest degli stessi 30 giorni, una strategia per volta:
   - `/backtest rotation tutti 1d 30d`
   - `/backtest trend tutti 4h 30d`
3. Confronta numero di trade, monete comprate, segno e ordine di grandezza del risultato. Piccole
   differenze sono normali: orari di esecuzione, posizioni aperte a cavallo del mese, il backtest
   che parte da 10.000 USDC. Differenze grandi, o sempre nella stessa direzione, no: in quel caso
   mandami i due messaggi.

**Ogni 6 mesi** (la prossima volta a giugno 2027): l'analisi walk-forward ricontrolla le strategie
sui dati nuovi. Richiede circa 600 MB di RAM: sul VPS controlla prima che la colonna `available` di
questo comando sia sopra 1000:

```bash
free -m
```

Poi:

```bash
ksb data download
```

```bash
nice ksb walkforward
```

Il report finisce in `reports/walkforward-DATA-ORA/report.md`. Prima di cambiare i parametri nel
file, mandami la classifica e la sezione «Parametri per l'uso dal vivo»: li valutiamo insieme.
L'analisi gira anche sul PC (senza `nice`), se il VPS ha poca memoria.

**A ogni nuova versione** che ti consegno: rifai il passo 1 (dal punto 2) e il passo 2.

## 8. Verso il conto reale

Questa parte **arriva con la Fase 5**: i comandi esatti li scriverò lì. Qui l'elenco, per sapere
cosa aspettarti. **Non creare ancora la chiave API del conto reale**: serve solo all'ultimo passo,
e una chiave che non esiste non può essere rubata.

Cosa porta la Fase 5:

- Docker: i processi partono da soli e ripartono se cadono, senza tmux;
- segreti cifrati su disco: dopo ogni riavvio del VPS il bot resta fermo finché non lo sblocchi con
  `ksb unlock` e la tua passphrase;
- controllo automatico dei permessi della chiave Binance: se la chiave può prelevare, il live viene
  rifiutato;
- modalità live con doppia conferma e controlli prima del live;
- la guida d'installazione completa del VPS, con backup del database e orologio sincronizzato.

Checklist prima del live (la versione definitiva sarà nel README della Fase 5):

1. Almeno due mesi di paper senza anomalie non spiegate, con i confronti mensili a posto.
2. La prova sul testnet ripetuta con la versione finale: tutti i controlli superati.
3. La chiave API del conto reale, creata su Binance con:
   - lettura e trading spot abilitati;
   - **prelievi disattivati**;
   - **accesso limitato all'IP del VPS**, lo stesso che usi in `ssh root@IP_DEL_VPS` (in Gestione
     API, «Modifica restrizioni», poi l'opzione che limita l'accesso agli IP attendibili; i nomi
     delle voci possono cambiare un po').

   Con l'IP limitato, una chiave rubata non funziona fuori dal tuo VPS.
4. `trend` spenta, salvo una decisione diversa presa con i dati del paper.
5. Un capitale piccolo all'inizio e, se vuoi (lo consiglio), il rischio per trade allo 0,5% nelle
   prime settimane: `/risk risk_per_trade_pct 0.5`.
6. Il passaggio a live con `/mode live` e la doppia conferma.
7. Sui primi trade reali: controlla che la quantità in `/positions` sia quella che vedi su Binance.
   Binance trattiene la commissione d'acquisto nella moneta comprata (compri 0,01 BTC, ne ricevi
   0,00999): il bot ne tiene conto, ma va verificato con i trade veri. Se c'è differenza, `/pause`
   e scrivimi.
8. Le prime due settimane: `/status` e il report giornaliero ogni giorno.

Tempi, con l'incertezza che hanno:

- la Fase 5 è una fase di sviluppo come le precedenti, più la tua installazione sul VPS seguendo il
  README;
- i due mesi di paper possono correre già da adesso, in parallelo;
- `rotation` può restare senza trade per mesi se BTC resta sotto la media a 200 giorni: anche dal
  vivo, finché il mercato è così, non comprerebbe nulla.
