# Feature Specification: candidatura automatica sull'ATS

**Feature Branch**: `feat/auto-apply`

**Created**: 2026-11-30

**Status**: Draft

**Input**: "Da un'offerta in JobSpy clicco un pulsante e un container compila il modulo dell'ATS con un LLM
che guida un Firefox vero, usando AIHawk come libreria. Guardo il browser via noVNC. Di default non invia."

## Contesto

La candidatura assistita ([ADR 008](../../docs/adr/008-candidatura-assistita.md)) prepara il kit ma la
compilazione resta manuale. [AIHawk](https://github.com/feder-cr/Jobs_Applier_AI_Agent) (MIT) compila i moduli
ATS con un modello e un Firefox stealth. Lo usiamo come libreria in un container separato (`apply/`), che non
tocca il DB: la webapp registra esiti e stato ([ADR 003](../../docs/adr/003-sqlite-un-processo.md)).

## User Scenarios

### US1 - Provo una candidatura senza inviarla (P1)
Nel dettaglio di un'offerta con link diretto all'ATS, «Prova (non invia)» avvia la compilazione. Vedo stato e
riepilogo aggiornati ogni 5 secondi, il link al browser in diretta e alla fine lo screenshot del modulo.

### US2 - Invio davvero (P2)
«Invia davvero», dopo una conferma che dice che la candidatura parte verso l'azienda, compila e invia. Se l'esito
è `submitted` la candidatura passa a «inviata» con la data di oggi.

### US3 - Hermes avvia la candidatura via API (P3)
`POST /applications/auto` e `GET /applications/auto` funzionano senza UI (anche sotto `/mobile/`).

## Requisiti

- FR-001 Un link LinkedIn, Indeed, Glassdoor o Google, o non http(s), è rifiutato con 422.
- FR-002 Una sola esecuzione alla volta: la seconda riceve 409.
- FR-003 Default `dry_run: true`; l'invio richiede `dry_run: false` esplicito.
- FR-004 Ogni avvio e ogni esito diventano una nota nella cronologia della candidatura (creata «da inviare» se manca).
- FR-005 Solo `submitted` con `dry_run: false` segna la candidatura «inviata», senza perdere gli altri campi.
- FR-006 Il worker non va mai giù: un'eccezione diventa esito `failed` con il testo dell'errore.
- FR-007 Chiavi, risposte del candidato e CV solo da `.env` e file git-ignored.

## Fuori scope
Risoluzione CAPTCHA, codici via email, più esecuzioni in parallelo, tool MCP dedicato (da aggiungere in `intecha-mcp`).
