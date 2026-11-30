# Feature Specification: chiusure delle offerte sugli ATS

**Feature Branch**: `feat/ats-liveness`

**Created**: 2026-11-30

**Status**: Draft

**Input**: "Analisi di AIHawk da inserire in JobSpy, fase 1: il liveness check."

## Contesto

Molte offerte nel feed (soprattutto da LinkedIn) puntano con `job_url_direct` a un ATS. Secondo le misure di
[AIHawk](https://github.com/feder-cr/Jobs_Applier_AI_Agent) (MIT) circa un'offerta su sei è già chiusa.
Portiamo il suo `liveness.py`: una sola richiesta HTTP per offerta, con il segnale che ogni ATS dà per un'offerta chiusa.
È la fase 1 dell'integrazione; le fasi 2 (worker di candidatura) e 3 (UI e MCP) sono fuori da questa spec.

## User Scenarios

### US1 - Le offerte chiuse escono dal feed da sole (P1)
Al giro dello scheduler, dopo il controllo freehire, ogni offerta del feed senza verdetto né candidatura il cui
indirizzo (`job_url_direct`, altrimenti `job_url`) è su Lever, Ashby, Greenhouse, Workable, BambooHR, Paylocity o
Workday viene controllata. Se l'ATS dice chiaramente che è chiusa, l'offerta è archiviata con `closed_at_source`.

## Requisiti

- FR-001: solo un segnale chiaro archivia; errore, timeout, 429, muro o ATS sconosciuto non cambiano nulla.
- FR-002: offerte con verdetto o candidatura non vengono né interrogate né archiviate.
- FR-003: una richiesta alla volta, timeout 8 s; nessun login, captcha o proxy (ADR 004).
- FR-004: ogni giro scrive un log `archive` con trigger `ats_closed`.
- FR-005: nessuna dipendenza nuova (usa `requests`).

## Fuori scope

Altri ATS (iCIMS, SmartRecruiters, Oracle, ADP: serve un browser), compilazione dei form, risoluzione degli
annunci LinkedIn senza `job_url_direct`.
