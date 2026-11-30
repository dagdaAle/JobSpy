# Candidatura automatica

Da un'offerta in JobSpy un modello compila il modulo di candidatura sull'ATS dell'azienda (Greenhouse, Lever,
Workday, ...) guidando un Firefox vero. Il motore è [AIHawk](https://github.com/feder-cr/Jobs_Applier_AI_Agent)
(MIT), usato come libreria e fissato a un commit. Gira nel container `jobspy-apply`, separato dalla webapp:
non scrive sul DB, la webapp registra gli eventi nella cronologia della candidatura.

Di default è una **prova**: compila il modulo, trova il pulsante di invio e non invia nulla.

## Come funziona

1. Nel dettaglio dell'offerta, «Candidatura automatica» → «Prova (non invia)» o «Invia davvero» (con conferma).
   Via API: `POST /applications/auto {"job_url": ..., "dry_run": true}`.
2. La webapp prende `job_url_direct` (o `job_url`): se è LinkedIn, Indeed, Glassdoor o Google risponde 422,
   serve l'indirizzo diretto dell'ATS.
3. Il worker controlla che l'annuncio sia ancora aperto, poi apre il browser e lascia lavorare il modello.
   Una sola esecuzione alla volta: una seconda richiesta riceve 409.
4. Il browser si guarda in diretta su noVNC (link «Guarda il browser»).
5. A fine corsa la cronologia della candidatura riceve una nota `auto_apply <esito>`; lo screenshot finale
   è in `GET /applications/auto/proof?url=...`. Solo un invio vero con esito `submitted` segna la
   candidatura come «inviata» con la data di oggi.

Esiti: `submitted` (inviata e confermata), `unconfirmed` (inviata, conferma non vista), `refused`,
`blocked` (CAPTCHA, annuncio chiuso, modulo non caricato...), `failed` (errore, con il testo).

## Setup

Nel `.env` (git-ignored) accanto a `DEEPSEEK_API_KEY`:

```bash
APPLY_MODEL=deepseek-chat          # default
APPLY_BASE_URL=                    # vuoto = DEEPSEEK_BASE_URL o https://api.deepseek.com
APPLY_API_KEY=                     # vuoto = DEEPSEEK_API_KEY
APPLY_VISION=0                     # 1 solo se il modello accetta immagini: con 0 gli strumenti screenshot sono nascosti
VNC_PASSWORD=xxxxxxxx              # obbligatoria, il container non parte senza; VNC usa solo i primi 8 caratteri
APPLY_VNC_URL=http://<server>:6080/vnc.html?autoconnect=1   # link «Guarda il browser»; vuoto = niente link
```

Risposte del candidato:

```bash
cp apply/answers.example.yaml apply/answers.yaml   # git-ignored, poi compila i tuoi dati
```

È testo libero che il modello legge (email, telefono, RAL, preavviso, permesso di lavoro, ...).
`account_password` serve ai siti che chiedono un account (Workday, iCIMS): usane una mai usata altrove.
Gli account creati sono salvati in `/data/apply/accounts.json` e riusati sullo stesso host.

Il CV è lo stesso `webapp/cv/cv.pdf` della webapp, montato in sola lettura.

```bash
docker compose up -d --build jobspy-apply
```

La prima esecuzione scarica il motore del browser (~430 MB) in `/data/apply/browser`: ci mette qualche minuto.

## Provare

1. Scegli un'offerta con link diretto a un ATS (es. `boards.greenhouse.io/...`).
2. «Prova (non invia)», poi «Guarda il browser».
3. Controlla lo stato nel pannello e lo screenshot finale; il log passo passo della prova è in
   `/data/apply/trace.log` nel volume `apply-data`.

## Limiti

- Solo Linux x86-64: il Firefox stealth non ha build arm64 (sul Mac non gira).
- Una candidatura alla volta; la cronologia delle esecuzioni sopravvive al riavvio del worker
  (`/data/apply/runs.jsonl`), il legame offerta → esecuzione nella webapp no.
- CAPTCHA → `blocked`, il bot non li risolve.
- Codici via email non supportati, a meno che la casella sia già aperta nel profilo del browser
  (`/data/apply/profile`).
- La porta 6080 (noVNC) è esposta sull'host: tienila sulla LAN o dietro Authentik.
- `Invia davvero` va oltre l'[ADR 008](adr/008-candidatura-assistita.md) («Ale invia»): l'invio lo fa il bot,
  dopo la conferma esplicita nel dialogo.
