# Installazione sul VPS

Questa guida installa il bot da zero, su un VPS nuovo o per ricostruire tutto dopo un guasto. Il
bot che gira già sul tuo VPS non si reinstalla: si passa a Docker con la
[guida passo passo](GUIDA.md), passo 1.

**Come leggere i comandi.** Ogni riquadro contiene un solo comando. Sopra c'è scritto dove
lanciarlo:

- **sul PC**: in PowerShell, sul tuo computer;
- **sul VPS**: nel terminale del VPS, come root, dopo `ssh root@IP_DEL_VPS`.

Le parole in MAIUSCOLO vanno sostituite con il valore vero.

## Cosa serve

- Un VPS con Ubuntu 24.04 LTS, almeno 2 GB di RAM e 20 GB di disco. L'immagine del bot occupa
  circa 1 GB; l'analisi walk-forward usa circa 600 MB di RAM.
- Un indirizzo IP fisso: in live la chiave API di Binance funzionerà solo da quell'IP.
- L'accesso `ssh root@IP_DEL_VPS` dal PC.
- Il token del bot Telegram e il tuo user ID Telegram (README, «Bot Telegram»).
- Un password manager, per la passphrase dei segreti.

## 1. Programmi

**Sul VPS:**

```bash
apt update
```

```bash
apt upgrade -y
```

Se durante l'aggiornamento compare una finestra (per esempio «Pending kernel upgrade», o l'elenco
dei servizi da riavviare) o una domanda su un file di configurazione che finisce con
`[default=N] ?`, premi Invio: va bene la scelta proposta. Alla domanda, Invio tiene il file com'è
adesso, con le modifiche del provider.

```bash
apt install -y docker.io docker-compose-v2 docker-buildx postgresql git ufw cron
```

Controlla che Docker risponda. Deve stampare `Docker Compose version` seguito da un numero:

```bash
docker compose version
```

## 2. Proteggi il VPS

In live, sul VPS ci sono le chiavi del tuo conto Binance. Una chiave rubata non può prelevare e non
funziona fuori dal VPS, ma chi entra nel VPS può usarla per fare trading. Questi passi chiudono le
porte più comuni.

### Accesso SSH solo con chiave

Con la password, chiunque su internet può provare a indovinarla; con la chiave serve un file che
sta solo sul tuo PC.

**Attento: un errore in questo punto può lasciarti fuori dal VPS.** Tieni aperta la sessione in
cui lavori finché non hai provato l'accesso da una finestra nuova. Se ti chiudi fuori, la console
web del provider del VPS permette di entrare lo stesso.

1. **Sul PC**, crea la chiave. Premi Invio per accettare il percorso proposto. La passphrase della
   chiave è facoltativa ma consigliata. Se chiede `Overwrite (y/n)?`, una chiave c'è già: rispondi
   `n` e usa quella.

   ```powershell
   ssh-keygen -t ed25519
   ```

2. **Sul PC**, copia la parte pubblica della chiave sul VPS (chiede la password del VPS un'ultima
   volta):

   ```powershell
   type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh root@IP_DEL_VPS "mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
   ```

3. **Sul PC**, apri una **nuova** finestra di PowerShell e collegati. Deve entrare senza chiedere
   la password del VPS (al massimo chiede la passphrase della chiave). Se chiede la password,
   fermati e scrivimi.

   ```powershell
   ssh root@IP_DEL_VPS
   ```

4. **Sul VPS**, spegni l'accesso con password:

   ```bash
   printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/00-ksb.conf
   ```

   Controlla la configurazione. Non deve stampare niente:

   ```bash
   sshd -t
   ```

   Controlla che valgano queste righe e non quelle del provider. Deve stampare
   `permitrootlogin without-password` (è un altro nome di `prohibit-password`),
   `passwordauthentication no` e `kbdinteractiveauthentication no`:

   ```bash
   sshd -T | grep -E '^(permitrootlogin|passwordauthentication|kbdinteractiveauthentication) '
   ```

   Se una delle tre righe è diversa, fermati e scrivimi. Altrimenti applica:

   ```bash
   systemctl reload ssh
   ```

5. **Sul PC**, da un'altra finestra nuova, riprova a collegarti. Deve entrare come al punto 3:

   ```powershell
   ssh root@IP_DEL_VPS
   ```

   **Solo se non entra**: nella sessione ancora aperta sul VPS annulla il punto 4 con
   `rm /etc/ssh/sshd_config.d/00-ksb.conf`, poi `systemctl reload ssh`, e scrivimi.

6. **Sul PC**, controlla che il VPS non accetti più la password. Deve rispondere
   `Permission denied (publickey).`; se tra le parentesi compare anche `password`, scrivimi:

   ```powershell
   ssh -o PubkeyAuthentication=no -o BatchMode=yes root@IP_DEL_VPS
   ```

7. **Sul VPS**, cambia la password di root. Da qui in poi serve solo per la console web del
   provider, l'ingresso d'emergenza se perdi la chiave; quella di prima è passata per il pannello
   e per i file d'installazione del provider. Chiede la password nuova due volte e non la mostra
   mentre scrivi. Salvala nel password manager:

   ```bash
   passwd
   ```

   Poi prova una volta la console web del provider: entra come `root` con la password nuova ed
   esci con `exit`. Se al login compare un avviso di cloud-init che parla della password (una
   CVE), questo punto lo risolve: puoi cancellare il file che l'avviso indica. Non lanciare
   `cloud-init query ds`: mostrerebbe a schermo i dati del provider, password compresa.

Il file della chiave sul PC (`id_ed25519`, nella cartella `.ssh` del tuo utente) adesso è l'unico
modo di entrare con SSH. Tienine una copia fuori dal PC (una chiavetta USB o il password manager) e
conserva la passphrase: senza, la chiave non serve.

### Firewall

Il bot non riceve connessioni da fuori: è lui a interrogare Telegram e Binance, e PostgreSQL
ascolta solo sul VPS stesso. Basta lasciare aperto SSH.

**Sul VPS:**

```bash
ufw allow OpenSSH
```

Su alcuni provider il firewall è già attivo con SSH aperto: allora risponde
`Skipping adding existing rule`, e va bene così.

```bash
ufw enable
```

Alla domanda `Proceed with operation (y|n)?` rispondi `y`. Controlla: deve comparire
`Status: active`, e `OpenSSH` con `ALLOW` (due righe, la seconda con `(v6)`).

```bash
ufw status
```

### Aggiornamenti e orologio

Ubuntu installa da solo gli aggiornamenti di sicurezza. Deve stampare `enabled`:

```bash
systemctl is-enabled unattended-upgrades
```

Non attivare il riavvio automatico dopo gli aggiornamenti: dopo un riavvio il bot resta fermo
finché non lo sblocchi. Quando Ubuntu chiede un riavvio (al login compare `*** System restart
required ***`), riavvia tu, poi sblocca (vedi [Dopo un riavvio](#dopo-un-riavvio)).

Quando un aggiornamento riavvia PostgreSQL, i processi del bot perdono il database per un momento:
nelle loro righe compare `lock_lost`, poi aspettano 30 secondi e ripartono da soli.

Su alcuni provider un file di configurazione di cloud-init è modificato. Gli aggiornamenti
automatici saltano i pacchetti che chiederebbero che cosa fare di un file così, e al login compare
`1 updates could not be installed automatically`. Lo installa l'aggiornamento di ogni mese
([guida passo passo](GUIDA.md), passo 8): alla domanda che finisce con `[default=N] ?` premi
Invio.

Se al login compare `New release '…' available`, non lanciare `do-release-upgrade`: la nuova
versione di Ubuntu cambia anche PostgreSQL, e il passaggio va preparato.

L'orologio deve essere sincronizzato: Binance rifiuta gli ordini con l'ora sbagliata. Deve
comparire `System clock synchronized: yes` e `NTP service: active`:

```bash
timedatectl
```

Se `NTP service` è `inactive`:

```bash
timedatectl set-ntp true
```

## 3. Il codice e l'immagine

**Sul VPS:**

```bash
cd ~
```

```bash
git clone https://github.com/KALARZ/signalsbot.git
```

```bash
cd ~/signalsbot
```

Le impostazioni: copia l'esempio, poi aprilo. I commenti spiegano ogni voce. In
`allowed_user_ids` metti il tuo user ID Telegram, per esempio `[123456789]` (se non lo conosci:
README, «Bot Telegram»). Con nano: salvi con Ctrl-O e Invio, esci con Ctrl-X.

```bash
cp config/settings.example.yaml config/settings.yaml
```

```bash
nano config/settings.yaml
```

Le cartelle. Quella dei segreti sbloccati sta in RAM e si ricrea a ogni avvio del VPS:

```bash
cp docker/ksb-tmpfiles.conf /etc/tmpfiles.d/ksb.conf
```

```bash
systemd-tmpfiles --create /etc/tmpfiles.d/ksb.conf
```

L'ordine di avvio: Docker, e con lui il bot, parte dopo PostgreSQL e si ferma prima. Così a ogni
riavvio del VPS i processi si fermano mentre il database risponde ancora:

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

Quella del file cifrato, leggibile solo dal bot (nei container il bot è l'utente 10001):

```bash
install -d -m 700 -o 10001 -g 10001 secrets
```

Quelle dei dati (conto paper, candele) e dei report:

```bash
install -d -o 10001 -g 10001 data reports
```

L'immagine del bot. La prima volta ci vogliono alcuni minuti; alla fine compare una riga con
`Built`:

```bash
docker compose build --pull
```

## 4. Il database

PostgreSQL gira sul VPS, fuori da Docker, e accetta connessioni solo dal VPS stesso. La password
del bot è casuale: non la vedi e non devi ricordarla, finisce nel file cifrato.

**Sul VPS**, nella cartella del bot:

```bash
P=$(openssl rand -hex 24)
```

```bash
sudo -u postgres psql -c "CREATE ROLE ksb LOGIN PASSWORD '$P'"
```

Deve stampare `CREATE ROLE`. Un avviso `could not change directory to "/root/signalsbot"` è
innocuo: ignoralo, qui e nei comandi dopo.

```bash
sudo -u postgres createdb -O ksb ksb
```

L'indirizzo del database, in un file temporaneo da importare nei segreti:

```bash
(umask 077; echo "KSB_DATABASE_URL=postgresql+psycopg://ksb:$P@127.0.0.1:5432/ksb" > secrets/db.env)
```

```bash
chown 10001:10001 secrets/db.env
```

```bash
unset P
```

Se la connessione cade prima di `unset P` e `secrets/db.env` non esiste, rifai questo punto da
`P=...`, con `ALTER ROLE` al posto di `CREATE ROLE` e senza `createdb`.

## 5. I segreti

Tutti i segreti (indirizzo del database, token di Telegram, chiavi di Binance) stanno in un solo
file cifrato, `secrets/ksb.secrets`, protetto da una passphrase che scegli tu.

**Sul VPS:**

```bash
docker compose run --rm ksb secrets import secrets/db.env
```

Chiede una passphrase nuova, due volte. Almeno 12 caratteri; meglio una frase di 4-5 parole a caso.
**Salvala nel tuo password manager**: serve a ogni riavvio del VPS e, se la perdi, i segreti non si
recuperano (si possono solo rifare). Deve stampare `Importati in secrets/ksb.secrets:
KSB_DATABASE_URL.`

```bash
shred -u secrets/db.env
```

Il token del bot Telegram. Chiede la passphrase, poi il token: incollalo e premi Invio (non si
vede).

```bash
docker compose run --rm ksb secrets set KSB_TELEGRAM_BOT_TOKEN
```

Le chiavi del testnet servono solo per la prova sul testnet e per la modalità testnet; quelle del
conto reale solo prima del live ([guida passo passo](GUIDA.md), passo 9). Non metterle adesso.

Sblocca i segreti (chiede la passphrase):

```bash
docker compose run --rm ksb unlock
```

Deve stampare `Sbloccato: segreti pronti in /run/ksb per engine, guardian, telegram, api, cli`.

## 6. Avvio

**Sul VPS.** Crea le tabelle. Deve stampare `Database creato (revisione 0001). Modalità: paper.`:

```bash
docker compose run --rm ksb db upgrade
```

```bash
docker compose up -d
```

Dopo una ventina di secondi `engine`, `guardian` e `telegram` devono essere `Up` (non
`Restarting`):

```bash
docker compose ps
```

Tra le ultime righe dell'engine devono esserci `engine_started` e `strategies_ready`:

```bash
docker compose logs --tail 40 engine
```

Su Telegram, `/start` risponde con l'elenco dei comandi e `/status` dice modalità PAPER, con
engine, guardian e telegram attivi. In paper il bot parte con un conto simulato di
`paper.initial_balance` (10.000 USDC nel file di esempio).

## 7. Backup giornaliero

Ogni giorno, verso le 06:25 (ora del VPS), il database, le impostazioni, il file cifrato e il conto
paper vanno in una cartella di `/var/backups/ksb`, leggibile solo da root. I backup più vecchi di
14 giorni si cancellano da soli.

**Sul VPS:**

```bash
ln -s /root/signalsbot/scripts/backup.sh /etc/cron.daily/ksb-backup
```

Provalo subito. Deve stampare `backup riuscito: /var/backups/ksb/ksb-...`:

```bash
/etc/cron.daily/ksb-backup
```

I backup restano sul VPS: una volta al mese copiane uno sul PC ([guida passo passo](GUIDA.md),
passo 7).

## Dopo un riavvio

Docker riavvia i container da solo, ma il bot resta fermo finché non sblocchi i segreti: i file
sbloccati erano in RAM. **Sul VPS:**

```bash
cd ~/signalsbot
```

```bash
docker compose run --rm ksb unlock
```

Entro pochi secondi i processi partono. Dettagli e come accorgerti di un riavvio:
[guida passo passo](GUIDA.md), passo 2.

## Aggiornare il bot

**Sul VPS**, nella cartella del bot:

```bash
git pull --ff-only origin main
```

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

Poi cancella le immagini vecchie, se ne sono rimaste. Spesso non ce ne sono:
`Total reclaimed space: 0B` è normale.

```bash
docker image prune -f
```

## Ripristinare un backup

Il database si ripristina sempre insieme al conto paper (`paper_exchange.json`): insieme
descrivono le posizioni in paper. Impostazioni e file cifrato solo se li hai persi.

In testnet e in live il conto vero sta su Binance: quello che è successo dopo il backup (ordini
eseguiti, stop scattati) il database ripristinato non lo sa. All'avvio l'engine confronta il
database con Binance e segnala le differenze; non riprendere finché non le abbiamo sistemate.

### Sullo stesso VPS

**Sul VPS**, nella cartella del bot:

1. Ferma il bot:

   ```bash
   docker compose stop
   ```

2. Guarda i backup e scegli il più recente prima del problema:

   ```bash
   ls /var/backups/ksb
   ```

   ```bash
   B=/var/backups/ksb/NOME
   ```

3. Metti da parte il database di adesso (non si cancella niente) e creane uno vuoto:

   ```bash
   sudo -u postgres psql -c "ALTER DATABASE ksb RENAME TO ksb_prima_del_ripristino"
   ```

   ```bash
   sudo -u postgres createdb -O ksb ksb
   ```

4. Ripristina il database. Non deve stampare errori:

   ```bash
   sudo -u postgres pg_restore --exit-on-error -d ksb < "$B/database.dump"
   ```

5. Ripristina il conto paper:

   ```bash
   install -m 644 -o 10001 -g 10001 "$B/paper_exchange.json" data/paper_exchange.json
   ```

   Solo se li hai persi, anche impostazioni e file cifrato:

   ```bash
   install -m 644 "$B/settings.yaml" config/settings.yaml
   ```

   ```bash
   install -m 600 -o 10001 -g 10001 "$B/ksb.secrets" secrets/ksb.secrets
   ```

6. Porta il database alla versione del bot (il backup può venire da una versione precedente):

   ```bash
   docker compose run --rm ksb db upgrade
   ```

7. Se il VPS è stato riavviato, sblocca (`docker compose run --rm ksb unlock`). Poi riavvia il bot e
   controlla `/status` e `/positions` su Telegram:

   ```bash
   docker compose up -d
   ```

8. Quando tutto funziona da qualche giorno, cancella il database messo da parte:

   ```bash
   sudo -u postgres dropdb ksb_prima_del_ripristino
   ```

### Su un VPS nuovo

Serve una copia del backup sul PC (quella mensile del passo 7 della guida passo passo) e la
passphrase dei segreti.

1. Sul VPS nuovo fai i punti 1, 2 e 3 di questa guida, poi il punto 4 (database vuoto, con una
   password nuova, e il file `secrets/db.env`).

2. **Sul PC**, nella cartella in cui c'è la copia del backup, mandala al VPS:

   ```powershell
   scp -r NOME root@IP_DEL_VPS:/root/
   ```

3. **Sul VPS**, nella cartella del bot:

   ```bash
   B=/root/NOME
   ```

   ```bash
   install -m 644 "$B/settings.yaml" config/settings.yaml
   ```

   ```bash
   install -m 600 -o 10001 -g 10001 "$B/ksb.secrets" secrets/ksb.secrets
   ```

   ```bash
   install -m 644 -o 10001 -g 10001 "$B/paper_exchange.json" data/paper_exchange.json
   ```

4. Metti nel file cifrato l'indirizzo del database nuovo. Chiede la passphrase di sempre:

   ```bash
   docker compose run --rm ksb secrets import secrets/db.env
   ```

   ```bash
   shred -u secrets/db.env
   ```

5. Ripristina il database. Non deve stampare errori:

   ```bash
   sudo -u postgres pg_restore --exit-on-error -d ksb < "$B/database.dump"
   ```

6. Sblocca, aggiorna il database e avvia:

   ```bash
   docker compose run --rm ksb unlock
   ```

   ```bash
   docker compose run --rm ksb db upgrade
   ```

   ```bash
   docker compose up -d
   ```

7. Attiva il backup giornaliero (punto 7).

8. In live: il VPS nuovo ha un altro IP. Su Binance, nella chiave API, sostituisci l'IP vecchio con
   quello nuovo (README, «Chiave API di Binance»), altrimenti Binance rifiuta gli ordini.

## Bloccare di nuovo i segreti

Per togliere dalla RAM i segreti decifrati senza riavviare il VPS (per esempio prima di dare
l'accesso al VPS a qualcun altro): ferma il bot e cancella i file sbloccati.

```bash
docker compose stop
```

```bash
rm -f /run/ksb/*/secrets.json
```

Per ripartire: `docker compose run --rm ksb unlock`, poi `docker compose up -d`.

## Log

Le ultime righe di un processo (al posto di `engine`: `guardian` o `telegram`):

```bash
docker compose logs --tail 100 engine
```

Con `-f` le righe nuove compaiono mentre arrivano; esci con Ctrl-C. Docker tiene al massimo 50 MB
di log per processo (5 file da 10 MB), poi cancella i più vecchi.

## Webhook di TradingView

Il servizio `api`, che riceve i segnali di TradingView, è spento. Si accende con `api.enabled: true`
nelle impostazioni e `docker compose --profile webhook up -d`, ma ascolta solo sul VPS stesso
(127.0.0.1): per ricevere i segnali da internet servono un proxy HTTPS davanti (per esempio Caddy) e
una regola del firewall. Li prepariamo insieme quando servirà.
