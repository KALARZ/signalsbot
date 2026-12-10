# Guida passo passo

Cosa fare, in ordine, da adesso al conto reale. I dettagli tecnici sono nel [README](../README.md),
nella [guida d'installazione](INSTALL.md) e nell'[architettura](ARCHITECTURE.md).

**Come leggere i comandi.** Ogni riquadro contiene un solo comando: copialo così com'è, incollalo e
premi Invio. Sopra ogni gruppo è scritto dove va lanciato:

- **sul PC**: in PowerShell, sul tuo computer;
- **sul VPS**: nel terminale del VPS, dopo esserti collegato con `ssh root@IP_DEL_VPS`.

Le parole in MAIUSCOLO (per esempio `IP_DEL_VPS`) vanno sostituite con il valore vero. Sul VPS i
comandi `docker compose` funzionano solo dentro la cartella del bot: appena collegato, entra con
`cd ~/signalsbot`.

## Dove siamo

- Le fasi 1–5 sono completate. Il bot riceve segnali dalle sue strategie (o da TradingView), li
  controlla, calcola il rischio, apre le posizioni e le protegge con gli stop. Si ferma da solo se
  perde troppo, e si comanda da Telegram.
- Dal 10 dicembre 2026 il bot è installato come prevede la Fase 5 (passo 1, fatto) e aggiornato la
  sera stessa (passo 8, «Una volta sola»):
  - i processi girano in Docker: partono da soli e ripartono se cadono, senza tmux;
  - i segreti (token di Telegram, chiavi di Binance, password del database) stanno in un file
    cifrato. Dopo ogni riavvio del VPS il bot resta fermo finché non lo sblocchi con la tua
    passphrase (passo 2);
  - il database è PostgreSQL, con tutto lo storico del paper;
  - il live esiste, ma parte solo dopo i controlli del passo 9 e con due conferme. Finché non lo
    decidi tu, il bot resta in paper.
- In paper sono accese tre strategie:
  - `manual`: i segnali che mandi tu (`ksb signal inject`). È accesa di serie e da sola non fa
    niente;
  - `rotation`: non compra finché BTC resta sotto la sua media a 200 giorni;
  - `trend`: accesa la sera del 10 dicembre per collaudare il percorso completo (passo 4).
- Dal 10 dicembre 2026 il VPS è protetto: SSH entra solo con la tua chiave, il firewall lascia
  passare solo SSH, e la password di root serve solo per la console web del provider.
- Prossimo passo: il paper. Ogni settimana i controlli del passo 7; il 31 dicembre il primo
  confronto tra paper e backtest. Il live non prima di metà febbraio 2027 (passo 9).

## 1. Passa a Docker (fatto il 10 dicembre 2026)

Fatto: resta qui come riferimento. Per installare il bot su un VPS nuovo segui
[INSTALL.md](INSTALL.md).

Fino al punto 10 il bot vecchio resta acceso; da lì è fermo per qualche minuto. Le posizioni aperte
in paper non si perdono: passano nel database nuovo e il bot le ritrova quando riparte.

Se un punto non dà il risultato scritto, fermati e mandami l'output. Fino al punto 16 non si perde
niente: il file SQLite resta com'è e `.env` resta dov'è.

**Sul PC:**

```powershell
ssh root@IP_DEL_VPS
```

**Sul VPS:**

1. Entra nella cartella del bot:

   ```bash
   cd ~/signalsbot
   ```

2. Controlla che il database di adesso sia il file SQLite. Deve stampare `1`:

   ```bash
   grep -c '^KSB_DATABASE_URL=sqlite:///data/ksb.db' .env
   ```

   Se stampa `0`, fermati e scrivimi: i passi qui sotto valgono per il file SQLite.

3. Installa Docker e PostgreSQL (qualche minuto):

   ```bash
   apt update
   ```

   ```bash
   apt install -y docker.io docker-compose-v2 docker-buildx postgresql
   ```

   Se compare una finestra (per esempio «Pending kernel upgrade», o l'elenco dei servizi da
   riavviare), premi Invio: va bene la scelta proposta.

   Controlla che Docker risponda. Deve stampare `Docker Compose version` seguito da un numero:

   ```bash
   docker compose version
   ```

4. Scarica il codice nuovo. Il primo comando non deve stampare niente (se compaiono file, fermati e
   mandami l'output):

   ```bash
   git status --short
   ```

   ```bash
   git pull --ff-only origin main
   ```

   Da qui al punto 14 non usare `/backtest` su Telegram: il bot vecchio lo lancerebbe con il codice
   nuovo e risponderebbe con un errore (senza danni).

5. Costruisci l'immagine del bot. La prima volta ci vogliono alcuni minuti; alla fine compare una
   riga con `Built`:

   ```bash
   docker compose build --pull
   ```

6. Prepara le cartelle. Quella dei segreti sbloccati sta in RAM e si ricrea a ogni avvio del VPS:

   ```bash
   cp docker/ksb-tmpfiles.conf /etc/tmpfiles.d/ksb.conf
   ```

   ```bash
   systemd-tmpfiles --create /etc/tmpfiles.d/ksb.conf
   ```

   L'ordine di avvio: Docker parte dopo PostgreSQL e si ferma prima (passo 8, «Una volta sola»,
   punto 3).

   Quella del file cifrato, leggibile solo dal bot:

   ```bash
   install -d -m 700 -o 10001 -g 10001 secrets
   ```

   Quella dei report:

   ```bash
   install -d -o 10001 -g 10001 reports
   ```

7. Crea il database PostgreSQL. La password è casuale: non la vedi e non devi ricordarla, finisce
   nel file cifrato.

   ```bash
   P=$(openssl rand -hex 24)
   ```

   ```bash
   sudo -u postgres psql -c "CREATE ROLE ksb LOGIN PASSWORD '$P'"
   ```

   Deve stampare `CREATE ROLE`. Un avviso `could not change directory to "/root/signalsbot"` è
   innocuo: ignoralo, qui e nel comando dopo.

   ```bash
   sudo -u postgres createdb -O ksb ksb
   ```

   Prepara il file da importare: una copia di `.env` con l'indirizzo del database nuovo al posto di
   quello di SQLite.

   ```bash
   (umask 077; sed "s|^KSB_DATABASE_URL=.*|KSB_DATABASE_URL=postgresql+psycopg://ksb:$P@127.0.0.1:5432/ksb|" .env > secrets/import.env)
   ```

   ```bash
   chown 10001:10001 secrets/import.env
   ```

   ```bash
   unset P
   ```

   Se la connessione cade prima di `unset P`, la password si perde: ricollegati, rientra nella
   cartella e rifai questo punto da `P=...`, con `ALTER ROLE` al posto di `CREATE ROLE` e senza
   `createdb`.

8. Crea il file cifrato dei segreti, con la tua passphrase:

   ```bash
   docker compose run --rm ksb secrets import secrets/import.env
   ```

   Ti chiede una passphrase nuova, due volte. Almeno 12 caratteri; meglio una frase di 4-5 parole a
   caso. **Salvala nel tuo password manager**: serve a ogni riavvio del VPS e, se la perdi, i
   segreti non si recuperano (si possono solo rifare: un token nuovo da BotFather, chiavi nuove su
   Binance, una password nuova per il database). Il comando deve elencare i segreti importati,
   tra cui `KSB_DATABASE_URL` e `KSB_TELEGRAM_BOT_TOKEN`.

   Cancella la copia in chiaro (l'originale, `.env`, resta fino al punto 16):

   ```bash
   shred -u secrets/import.env
   ```

9. Sblocca i segreti (chiede la passphrase):

   ```bash
   docker compose run --rm ksb unlock
   ```

   Deve stampare `Sbloccato: segreti pronti in /run/ksb per engine, guardian, telegram, api, cli`.

10. Ferma il bot vecchio. Da qui il bot è fermo.

    ```bash
    pkill -TERM -f "ksb (engine|guardian|telegram|api)"
    ```

    Dopo qualche secondo controlla. Non deve stampare niente; se stampa righe, aspetta e ripeti:

    ```bash
    pgrep -af "bin/ksb "
    ```

    Chiudi la sessione tmux (se risponde `can't find session` o `no server running`, va bene così):

    ```bash
    tmux kill-session -t ksb
    ```

11. Dai la cartella `data` (database SQLite, conto paper, candele) all'utente del bot nei
    container:

    ```bash
    chown -R 10001:10001 data
    ```

12. Copia lo storico da SQLite a PostgreSQL:

    ```bash
    docker compose run --rm ksb db copy data/ksb.db
    ```

    Deve finire con `Copia riuscita da data/ksb.db: ... righe` e `Modalità: paper`. La copia è
    tutta o niente: prima di salvare rilegge ogni riga e la confronta con l'originale. Se risponde
    `sul database di origine è ancora acceso il processo ...`, il bot vecchio non è fermo: torna
    al punto 10.

13. Controlla lo stato: modalità paper, le posizioni di prima, il capitale. I processi risultano
    spenti, ed è giusto: non sono ancora partiti.

    ```bash
    docker compose run --rm ksb status
    ```

14. Avvia il bot:

    ```bash
    docker compose up -d
    ```

    Dopo una ventina di secondi:

    ```bash
    docker compose ps
    ```

    `engine`, `guardian` e `telegram` devono essere `Up` (non `Restarting`). Poi guarda le ultime
    righe dell'engine: tra le altre devono esserci `engine_started` e `strategies_ready`.

    ```bash
    docker compose logs --tail 40 engine
    ```

15. Su Telegram:
    - `/status`: modalità PAPER, engine, guardian e telegram attivi;
    - `/strategies`: accese le stesse di prima (il 10 dicembre: `manual` e `rotation`);
    - `/positions`: le stesse posizioni di prima.

    Subito dopo l'avvio possono arrivare due avvisi del guardian: «⚠️ L'engine non dà segni di
    vita da … secondi» e «⚠️ Il bot Telegram non dà segni di vita …». Sono normali se entro un
    paio di minuti seguono «✅ L'engine è di nuovo attivo» e «✅ Il bot Telegram è di nuovo
    attivo»: il guardian è partito per primo e ha visto l'ultimo segno di vita di prima dello
    stop.

16. Se tutto torna, cancella `.env`: i segreti adesso sono solo nel file cifrato.

    ```bash
    shred -u .env
    ```

    Il file `data/ksb.db` resta lì come copia del vecchio database: non serve più al bot, lo
    cancelleremo tra qualche settimana.

17. Attiva il backup giornaliero (database, impostazioni, file cifrato e conto paper, conservati
    14 giorni in `/var/backups/ksb`):

    ```bash
    ln -s /root/signalsbot/scripts/backup.sh /etc/cron.daily/ksb-backup
    ```

    Provalo subito. Deve stampare `backup riuscito: /var/backups/ksb/ksb-...`:

    ```bash
    /etc/cron.daily/ksb-backup
    ```

Da adesso i comandi `ksb` si lanciano così: `docker compose run --rm ksb COMANDO`, per esempio
`docker compose run --rm ksb status`. L'ambiente Python `.venv` e tmux non servono più.

## 2. Dopo ogni riavvio del VPS

Docker riavvia i container da solo, ma il bot resta fermo in attesa dei segreti: chi li ha
decifrati li teneva in RAM, che il riavvio ha svuotato. **Finché non sblocchi, il bot non lavora e
non può avvisarti**: anche il guardian aspetta, perché senza token non scrive su Telegram.

**Sul VPS:**

```bash
cd ~/signalsbot
```

```bash
docker compose run --rm ksb unlock
```

Entro pochi secondi i processi partono. Controlla con `/status` su Telegram. Subito dopo lo sblocco
possono arrivare «⚠️ L'engine non dà segni di vita…» e «⚠️ Il bot Telegram non dà segni di
vita…»: sono normali se entro un paio di minuti seguono i «✅ … di nuovo attivo». Il guardian
parte per primo e vede l'ultimo segno di vita di prima del riavvio.

Come accorgerti di un riavvio: il report delle 08:00 non arriva, oppure il provider ti scrive per
una manutenzione. In quel caso collegati e guarda le ultime righe dell'engine:

```bash
docker compose logs --tail 5 engine
```

Se compare `waiting_for_unlock`, il VPS si è riavviato: sblocca come sopra.

Mentre il bot è fermo, le posizioni:

- in paper gli stop li simula il bot: non scattano. Quando l'engine riparte, uno stop superato nel
  frattempo si chiude al prezzo di quel momento, anche peggiore. Nessun soldo vero in gioco;
- in testnet e in live gli stop sono ordini veri su Binance: scattano anche con il bot fermo.

## 3. Controlli dopo l'avvio (5 minuti)

1. **Sul VPS**, controlla che l'engine abbia caricato le strategie:

   ```bash
   docker compose logs engine | grep strategies_ready
   ```

   Deve comparire almeno una riga con `strategies_ready` e l'elenco delle strategie pronte, tra cui
   `rotation` e `trend`. Se non compare niente, mandami le ultime righe dell'engine (passo 1,
   punto 14).
2. Su Telegram:
   - `/status`: modalità PAPER, ingressi consentiti, processi engine, guardian e telegram attivi;
   - `/strategies`: accese quelle che hai scelto (oggi `manual`, `rotation` e `trend`, passo 4);
   - `/backtest rotation tutti 1d 6m`: entro un paio di minuti arriva il report con il grafico.
3. **Sul VPS**, controlla che l'orologio sia sincronizzato (Binance rifiuta gli ordini con l'ora
   sbagliata):

   ```bash
   timedatectl
   ```

   Deve dire `System clock synchronized: yes` e `NTP service: active`. Se no, scrivimelo.

## 4. Le strategie in paper

- **`rotation` resta accesa.** È la strategia raccomandata, la più stabile nell'analisi
  walk-forward ([STRATEGIES.md](STRATEGIES.md)). Tornerà a comprare quando BTC risalirà sopra la
  media a 200 giorni: non si può sapere quando.
- **`trend` è accesa solo in paper.** Nel backtest ha fatto 18 trade negli ultimi 6 mesi: in poche
  settimane mette alla prova tutto il percorso (segnale, ordine, stop, uscita, notifiche, report)
  mentre `rotation` aspetta. Si accende e si spegne da `/strategies`; la scelta resta salvata anche
  se riavvii il bot.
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
| Strategia …: nessun nuovo ingresso dalla barra … calcolata troppo tardi | il calcolo è arrivato in ritardo | niente se capita di rado; se si ripete, guarda le righe dell'engine |
| Strategia …: errore interno nel calcolo dei segnali | il calcolo è fallito; riprova da solo | se si ripete, mandami le ultime righe dell'engine |
| … errori consecutivi dall'exchange: niente nuovi ingressi per 15 minuti | Binance risponde male | niente: riparte da solo |
| 🛑 KILL SWITCH (perdita su 24 ore o su 7 giorni) | persi più del 3% in 24 ore o del 6% in 7 giorni | niente: gli ingressi ripartono da soli (vedi il passo 6) |
| 🛑 KILL SWITCH (drawdown dal massimo, o drawdown a meno di mezzo trade dal limite) | equity scesa del 15% dal massimo, o quasi | il bot resta fermo finché non decidi tu (passo 6) |
| ⚠️ L'engine non dà segni di vita | engine bloccato o spento; subito dopo un avvio o uno sblocco è normale, se segue «✅ L'engine è di nuovo attivo» | passo 6, se il ✅ non arriva entro 5 minuti |
| ⚠️ Il bot Telegram non dà segni di vita | processo telegram fermo; subito dopo un avvio o uno sblocco è normale, se segue «✅ Il bot Telegram è di nuovo attivo» | passo 6, se il ✅ non arriva entro 5 minuti |
| 🛑 Database irraggiungibile | il database non risponde | passo 6 |
| ⚠️ Non ho potuto verificare i permessi della chiave API | solo in live: all'avvio Binance non ha risposto al controllo della chiave | niente se capita una volta; se si ripete, scrivimi |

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

**L'engine non dà segni di vita.** Sul VPS guarda lo stato dei container:

```bash
docker compose ps
```

- `Restarting`: l'engine si ferma appena partito e Docker lo riavvia di continuo. Mandami le sue
  ultime righe:

  ```bash
  docker compose logs --tail 60 engine
  ```

- `Up` ma nessun segno di vita: in fondo alle righe qui sopra c'è `waiting_for_unlock`? Allora il
  VPS si è riavviato: passo 2. Altrimenti l'engine è bloccato: mandami le righe e riavvialo.

  ```bash
  docker compose restart engine
  ```

All'avvio l'engine si riallinea con l'exchange prima di accettare nuovi ingressi.

**Il bot Telegram non dà segni di vita.** Il guardian ti avvisa lo stesso: i suoi allarmi non
passano dal bot. Guarda allo stesso modo, con `telegram` al posto di `engine`.

**Database irraggiungibile.** Il guardian ha già cancellato gli ordini d'ingresso in attesa; le
posizioni restano protette dagli stop. Guarda se PostgreSQL è acceso:

```bash
systemctl status postgresql
```

Se è spento, avvialo:

```bash
systemctl start postgresql
```

Poi scrivimi: un database che si spegne da solo va capito.

**Il VPS si spegne o si riavvia.** Passo 2.

**Binance in manutenzione o lento.** Dopo una serie di errori il bot sospende i nuovi ingressi per
15 minuti, ti avvisa e poi riprova da solo. Niente da fare.

## 7. Controlli periodici

**Ogni settimana** (5 minuti): `/status` e `/pnl settimana`. Sul VPS, lo spazio su disco:

```bash
df -h /
```

La colonna `Use%` deve restare sotto l'80%. E i backup: deve comparire una riga
`backup riuscito` per ogni giorno.

```bash
journalctl -t ksb-backup --since "8 days ago"
```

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

Solo per dicembre 2026 usa `21d` invece di `30d`: paper e `trend` sono partiti il 10.

**Ogni mese, anche**: una copia del backup sul tuo PC, così sopravvive anche alla perdita del VPS.
Sul VPS guarda i nomi dei backup e scegli l'ultimo:

```bash
ls /var/backups/ksb
```

**Sul PC**, sostituisci `NOME` con quel nome (per esempio `ksb-20270131-062512`); la copia finisce
nella cartella in cui si trova PowerShell:

```powershell
scp -r root@IP_DEL_VPS:/var/backups/ksb/NOME .
```

Il file dei segreti nel backup è cifrato: senza la passphrase non serve a nessuno.

**Ogni 6 mesi** (la prossima volta a giugno 2027): l'analisi walk-forward ricontrolla le strategie
sui dati nuovi. Richiede circa 600 MB di RAM: sul VPS controlla prima che la colonna `available` di
questo comando sia sopra 1000:

```bash
free -m
```

Poi aggiorna le candele e lancia l'analisi, a bassa priorità per non disturbare il bot:

```bash
docker compose run --rm ksb data download
```

```bash
docker compose run --rm --entrypoint nice ksb -n 10 python -m ksb.cli walkforward
```

Il report finisce in `reports/walkforward-DATA-ORA/report.md`. Prima di cambiare i parametri nel
file, mandami la classifica e la sezione «Parametri per l'uso dal vivo»: li valutiamo insieme.

## 8. Aggiornamenti

A ogni nuova versione che ti consegno, **sul VPS**:

```bash
cd ~/signalsbot
```

```bash
git pull --ff-only origin main
```

```bash
docker compose build --pull
```

Poi ferma il bot, aggiorna il database e riavvia:

```bash
docker compose stop
```

```bash
docker compose run --rm ksb db upgrade
```

```bash
docker compose up -d
```

Poi cancella le immagini vecchie, se ne sono rimaste. Spesso non ce ne sono:
`Total reclaimed space: 0B` è normale.

```bash
docker image prune -f
```

`db upgrade` dice `Database già aggiornato` quando la versione nuova non cambia il database. Se una
versione richiede altro (per esempio una voce nuova nelle impostazioni), te lo scrivo io.

Una volta al mese, anche senza versioni nuove, aggiorna il sistema e l'immagine con le correzioni
di sicurezza: `apt update`, poi `apt upgrade -y`, poi i comandi qui sopra da `build --pull`. Se al
login compare `*** System restart required ***`, riavvia il VPS con `reboot` quando ti è comodo,
poi sblocca (passo 2).

Durante `apt upgrade` può comparire una finestra (per esempio «Pending kernel upgrade», o l'elenco
dei servizi da riavviare) o una domanda su un file di configurazione che finisce con
`[default=N] ?`: premi Invio, va bene la scelta proposta. Se l'aggiornamento riavvia PostgreSQL,
nelle righe dell'engine compare `lock_lost`: il bot si ferma 30 secondi e riparte da solo.

Due righe del login, spiegate:

- `1 updates could not be installed automatically`: sul tuo VPS è cloud-init. Il provider ne ha
  modificato un file di configurazione, e gli aggiornamenti automatici saltano i pacchetti che
  farebbero quella domanda. Lo installa l'aggiornamento di ogni mese: alla domanda premi Invio,
  che tiene la versione del provider.
- `New release '…' available`: **non** lanciare `do-release-upgrade`. La nuova versione di Ubuntu
  cambia anche PostgreSQL: il passaggio lo prepariamo insieme.

### Una volta sola: l'aggiornamento del 10 dicembre 2026 (fatto)

Corregge tre cose viste nel passaggio a Docker:

- la prima costruzione dell'immagine poteva fallire con `image "docker.io/library/ksb:local":
  already exists`: adesso l'immagine si costruisce una volta sola;
- al riavvio del VPS PostgreSQL si fermava prima del bot: adesso Docker parte dopo PostgreSQL e si
  ferma prima;
- il guardian, quando si ferma, adesso lo scrive (in `/status` risultava acceso).

**Sul VPS:**

1. Scarica la versione nuova:

   ```bash
   cd ~/signalsbot
   ```

   ```bash
   git pull --ff-only origin main
   ```

2. Installa il componente con cui Docker costruisce le immagini. Senza, a ogni costruzione compare
   l'avviso `buildx isn't installed`, e le prossime versioni di Docker Compose non sapranno più
   farne a meno. Se compare una finestra, premi Invio:

   ```bash
   apt install -y docker-buildx
   ```

3. Fai partire Docker dopo PostgreSQL e fermarlo prima:

   ```bash
   install -D -m 644 docker/ksb-docker.conf /etc/systemd/system/docker.service.d/ksb.conf
   ```

   ```bash
   systemctl daemon-reload
   ```

   Controlla. Deve stampare `postgresql.service`:

   ```bash
   systemctl show docker -p After | grep -o postgresql.service
   ```

4. Costruisci l'immagine nuova (alla fine compare una riga con `Built`), ferma il bot, aggiorna il
   database (deve dire `Database già aggiornato`) e riavvia:

   ```bash
   docker compose build --pull
   ```

   ```bash
   docker compose stop
   ```

   ```bash
   docker compose run --rm ksb db upgrade
   ```

   ```bash
   docker compose up -d
   ```

5. Cancella le immagini vecchie (`Total reclaimed space: 0B` è normale):

   ```bash
   docker image prune -f
   ```

6. Su Telegram, `/status`: modalità PAPER, engine, guardian e telegram attivi. Se arrivano gli
   avvisi «⚠️ … non dà segni di vita» seguiti dai «✅ … di nuovo attivo», sono normali (passo 2).

## 9. Verso il conto reale

Il live non prima di metà febbraio 2027. **Non creare ancora la chiave API del conto reale**: serve
solo al punto 5, e una chiave che non esiste non può essere rubata.

1. **Almeno due mesi di paper** senza anomalie non spiegate, con i confronti mensili a posto.

2. **La prova sul testnet ripetuta** con la versione finale. Se le chiavi del testnet non sono già
   nel file cifrato (le avevi in `.env` per la prova della Fase 2), aggiungile: il comando chiede
   la passphrase, poi le due chiavi (incolla e premi Invio, non si vedono).

   ```bash
   docker compose run --rm ksb secrets set KSB_BINANCE_TESTNET_API_KEY KSB_BINANCE_TESTNET_API_SECRET
   ```

   ```bash
   docker compose run --rm ksb unlock
   ```

   ```bash
   docker compose run --rm --entrypoint python ksb scripts/testnet_smoke.py --config config/settings.yaml
   ```

   Alla fine deve dire che tutti i controlli sono superati. Se no, mandami tutto l'output.

3. **Su Binance, il pagamento delle commissioni in BNB spento** (nel pannello del conto, la voce
   che usa BNB per pagare le commissioni con lo sconto). BNB è nel paniere: le commissioni pagate in
   BNB consumerebbero il BNB delle posizioni del bot, e la riconciliazione bloccherebbe il simbolo.

4. **Il VPS pronto.**
   - **Protetto** (fatto il 10 dicembre 2026): SSH solo con chiave, firewall, password di root
     cambiata. La chiave API funzionerà solo dall'IP del VPS: il VPS va chiuso bene. Su un VPS
     nuovo si rifà con la [guida d'installazione](INSTALL.md), passo 2 («Proteggi il VPS»).
   - **Almeno 2 GB di RAM**, come chiede la guida d'installazione. Oggi il VPS ha circa 1 GB e,
     con il bot acceso, ne restano liberi circa 200 MB. Un picco di memoria (un aggiornamento, un
     `/backtest`) fa lavorare il disco al posto della RAM e rallenta tutto; nel caso peggiore il
     sistema chiude un processo. Aumentala dal pannello del provider prima del punto 5: se
     servisse un VPS nuovo cambierebbe l'IP, e la chiave API va limitata all'IP definitivo. Il
     cambio di solito riavvia il VPS: poi sblocca (passo 2).

5. **La chiave API del conto reale.** Su Binance, in Gestione API, crea una chiave (tipo generato
   dal sistema). Poi, in «Modifica restrizioni»:
   - **abilitati solo** la lettura e il trading spot; tutto il resto spento, **prelievi
     compresi**;
   - **accesso limitato agli IP attendibili**, con l'IP del VPS (lo stesso di
     `ssh root@IP_DEL_VPS`). Con l'IP limitato, una chiave rubata non funziona fuori dal tuo VPS.

   Le voci una per una sono nel README, sezione «Chiave API di Binance». Copia API key e secret: il
   secret si vede una volta sola. Mettili nel file cifrato e riavvia engine e guardian perché li
   leggano:

   ```bash
   docker compose run --rm ksb secrets set KSB_BINANCE_API_KEY KSB_BINANCE_API_SECRET
   ```

   ```bash
   docker compose run --rm ksb unlock
   ```

   ```bash
   docker compose restart engine guardian
   ```

   Il bot controlla i permessi della chiave prima di passare a live e a ogni avvio in live: se la
   chiave può prelevare, o non è limitata a un IP, il live viene rifiutato con il motivo.

6. **`trend` spenta**, salvo una decisione diversa presa con i dati del paper: `/strategies`.

7. **Rischio ridotto nelle prime settimane** (lo consiglio): `/risk risk_per_trade_pct 0.5`.

8. **Niente di aperto in paper.** Il cambio di modalità è rifiutato se ci sono posizioni o ordini
   aperti: chiudili con `/closeall` e aspetta gli esiti.

9. **Il passaggio a live**: `/mode live` su Telegram, con due conferme. Prima di cambiare, l'engine
   controlla permessi della chiave, simboli e saldo del conto: se qualcosa non va rifiuta e ti
   scrive il motivo, e il bot resta in paper. Se tutto è a posto, ti scrive anche il capitale
   assegnato al bot in live: zero.

10. **Il capitale**: quanto il bot può usare, mai oltre il saldo libero in USDC del conto. Comincia
    piccolo. Il comando mostra il saldo e chiede conferma:

    ```bash
    docker compose run --rm ksb capital deposit IMPORTO
    ```

11. **Sui primi trade reali**: controlla che la quantità in `/positions` sia quella che vedi su
    Binance. Binance trattiene la commissione d'acquisto nella moneta comprata (compri 0,01 BTC,
    ne ricevi 0,00999): il bot ne tiene conto, ma va verificato con i trade veri. Se c'è
    differenza, `/pause` e scrivimi.

12. **Le prime due settimane**: `/status` e il report giornaliero ogni giorno.

Tempi, con l'incertezza che hanno: `rotation` può restare senza trade per mesi se BTC resta sotto
la media a 200 giorni. Anche dal vivo, finché il mercato è così, non comprerebbe nulla.
