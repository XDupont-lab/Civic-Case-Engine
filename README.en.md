# Civic Helper (`Civic-Case-Engine`)

[Nederlands](README.md)

**Status:** Open-source tool in active development (MIT License). The desktop interface is called Civic Helper; the repository keeps the name `Civic-Case-Engine`.

Civic Helper makes complex bureaucracies — including tax authorities, insurers, municipalities, healthcare providers, and enforcement or collection agencies — legible and manageable for citizens. Instead of a loose folder of PDFs, it provides a local agentic AI interface that translates between everyday life and institutional administration.

## Why this approach works

Modern language models understand the internal language of institutions. They recognize bureaucratic jargon, are familiar with the registers and database systems used by municipalities and national agencies (such as population registries, case management systems, and healthcare clearinghouses), and understand how statutes, policies, and protocols interact.

Rather than offering open-ended chat, Civic Helper anchors that capability in three core pillars:

- **A local accounting environment (chain ledger / ketengrootboek).** Every action and every incoming or outgoing letter is recorded locally with a timestamp and a SHA-256 checksum. Applying double-entry bookkeeping principles to handovers between institutions, a request or referral remains open until the receiving side demonstrably responds and books the counter-entry. Nothing quietly disappears between desks or departments.
- **Deadline tracking and restraint.** Statutory deadlines (for Dutch administrative law, care, privacy, and FOIA frameworks such as Awb, Wmo, AVG, and Woo) are calculated, logged, and monitored at every step. As long as a normal conversation with a desk remains open, the program does not automatically escalate or send a formal notice of default.
- **Multi-LLM audit protocols.** Language models are strong at translating institutional language, yet they can also invent citations, mix up numbers, or state assumptions as fact. In critical correspondence with tax authorities, insurers, or municipalities, a single fabricated statute, wrong amount, or wrong date can damage a citizen's case. Civic Helper therefore never trusts a single model blindly: multiple independent models cross-check outputs for hallucinations, fabricated details, logical gaps, unsupported assumptions, and tone, paired with deterministic checks for dates and deadlines. The user always reads and decides before anything is sent.

Civic Helper works on real case files locally on the user's own computer. Personal dossiers, letters, and identifiers do not belong in the public repository.

The full build specification is in [APPLICATIE_SPECIFICATIE.md](APPLICATIE_SPECIFICATIE.md) (in Dutch). Most in-depth architecture notes in this repository are written in Dutch.

## Start

1. Clone the repository and enter it:
   ```bash
   git clone https://github.com/XDupont-lab/Civic-Case-Engine.git
   cd Civic-Case-Engine
   ```
2. On Windows, `INSTAP.cmd` (or `INSTAP_WINDOWS.cmd`) runs the two-stage setup, and `CivicHelper.cmd` opens the desktop window directly. On Linux, `hulp/start_venster.sh` opens the same window.
3. A clean machine starts with `ontkiem.py`. API keys stay in environment variables and are never written into files or git.
4. `START.cmd` and `start_linux.sh` are the builder menu for working on the underlying engine.

Whether a handover closes is tested by `Ketengrootboek/sluiting.py`. Without a counter-entry, the entry stays open. The public example uses fictional data (`Voorbeeldstad`). A path into a personal case file never belongs in `interfaces.json`.

## What sits where

| Piece | Role |
|---|---|
| `gui/` | Civic Helper 0.3 multi-agent Tafel interface (PyQt6, indexer, archiver, dispatch). |
| `hulp/` | Lightweight classic window (`venster.py` and `lus.py`). |
| `Ketengrootboek/` | The chain ledger. `sluiting.py` verifies whether a handover has a counter-entry. |
| `_engine/` | Deterministic clocks, timeline weaver, bank audit, letter gates, and relational checks (no vector search). |
| `APPLICATIE_SPECIFICATIE.md` | Full specification and build order (Dutch). |
| `werk/` | Local case folder, ignored by git. |

A local case folder can be pointed at using the `CCE_DOSSIER` environment variable. The repository does not ship a path to one.

---

## Attribution & Related Work

- **Civic Decision Engine** ([civicdecisionengine.ie](https://civicdecisionengine.ie), Nick Moloney):
  The five structural institutional conditions (`TRANSFER_OF_BURDEN`, `PROCEDURAL_DEFLECTION`, `REPEATED_CONTACT_WITHOUT_RESOLUTION`, `INSTITUTIONAL_DELAY`, `ESCALATION_WITHOUT_RESPONSE`) implemented in `_engine/institutional_conditions.py` are adopted from the civil pattern taxonomy developed by Nick Moloney in the Civic Decision Engine (v13.0). Civic Case Engine implements these patterns as internal diagnostic signals combined with Simon Stevin double-entry chain bookkeeping and the Velvet Glove de-escalation protocol (FH-01) for continental administrative law.
