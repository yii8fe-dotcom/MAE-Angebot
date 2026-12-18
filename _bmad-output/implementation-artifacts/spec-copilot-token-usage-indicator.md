---
title: 'Show Copilot token usage in the app'
type: 'feature'
created: '2026-12-15'
status: 'done'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: '29a85f5c82ac905b591fe0eae58a5a03b99ae564'
context:
  - '{project-root}/docs/ARCHITECTURE.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** MAE consumes GitHub Copilot tokens during analysis, page reading and chat, but users cannot see how many. Copilot reports the numbers after every model call; MAE drops them for page reading and chat and never shows a total.

**Approach:** Record the usage Copilot reports for every model call in a small local ledger. Show a running total in the sidebar, visible in every view, with a breakdown on click.

**Decisions (2026-12-15):**
- The main number is the usage of the selected comparison. "Heute gesamt" appears in the details.
- Copilot AI credits are shown next to the tokens when Copilot reports them; the line is hidden otherwise. The remaining monthly quota is out of scope.
- Renegotiated by the user on 2026-12-15 after the first build: GitHub bills in AI Credits, not tokens, so the main number is AI Credits, with the value at 0.01 USD per credit in the details. Tokens move to the details and are the main number only when Copilot reports no credits. A total for the current month is added, because the allowance is monthly.

## Boundaries & Constraints

**Always:** Show only numbers reported by Copilot, never estimates. Total = input + output; cached tokens are part of input and reasoning tokens part of output, so neither is added again. Count every call, including corrections, retries and cancelled or failed calls that reported usage. Count calls without token data separately and say so. A ledger failure must never disturb an analysis or a chat. Keep the ledger on this computer, without prompts, answers or document names.

**Never:** Change prompts, job fingerprints, budgets or stored analysis results. Make extra model calls for this feature. Derive credits or money from token counts; only reported credits are converted to USD. Backfill older analyses: stored jobs lack page reading and chat, and reruns overwrite them.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Analysis running | A model call finishes | Total rises within about 2 s, without a reload | N/A |
| Chat answer | Answer uses several tool rounds | Every round counts, area "Chat" | N/A |
| Resume / restart | Run resumed or app restarted | Earlier usage stays; new calls are added | N/A |
| Missing numbers | Usage event without token fields | Call counted as "ohne Angabe"; totals unchanged | N/A |
| Demo or new comparison | No model call recorded | "Noch kein Verbrauch" | N/A |
| Connection test | Runs outside a comparison | Counts for today only | N/A |
| Ledger not writable | SQLite error | Work continues | Logged once as a warning |
| Server unreachable | Poll fails | Last value stays | Existing connection notice covers it |

</frozen-after-approval>

## Code Map

Existing usage handling (`assistant.usage` SDK event: `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens`, `model`, `copilot_usage.total_nano_aiu`):

- `app/application/analysis/tasks/structured_tasks.py:118` -- `isolated_json_call.on_event`; sums into the job. Also used by `app/support/connection_test.py:520`.
- `app/application/analysis/tasks/comparison_sessions.py:444` -- `on_event`; stores on the job.
- `app/application/ingestion/vision_reader.py:350` -- `on_event`; feeds only the live view, so page-reading usage is lost.
- `app/application/chat/chat.py:434` -- `_on_event`; keeps only the largest input for the context limit. The event arrives even when `live` is None.
- `app/application/analysis/tasks/live_activity.py:614` -- `live_run` / `live_call`: pattern for a run-wide contextvar captured per call. Opened in `app/application/workflow/engine.py:338`. SDK callbacks may run outside the context, so capture the scope before the session is created.
- `app/application/ports.py`, `app/main.py:38` -- port pattern and lifespan wiring. `application` must not import adapters (`tests/test_architecture.py`).
- `app/adapters/outbound/persistence/chat_store.py` -- pattern for a separate SQLite store in `store.directory`.
- `frontend/src/shared/components/Sidebar.tsx` -- place the indicator in `.sidebar-bottom`, above the Copilot button. Below 760 px this block becomes a wrapping row (`styles/responsive.css`).
- Do not change: `EvidenceJob` token fields, `project_view.comparison_diagnostics`, budget observation.

## Tasks & Acceptance

**Execution:**
- [x] `app/domain/token_usage.py` -- usage entry model, areas (Seiten lesen, Analyse, Chat, Verbindungstest) and a tolerant parser for the SDK event.
- [x] `app/adapters/outbound/persistence/usage_store.py` -- `copilot-usage.sqlite3`, one row per usage event (time, project, run, area, model, token fields, credits), indexed by project and time; `summary(project_id)` aggregates in SQL. "Today" is the local calendar day.
- [x] `app/application/ports.py`, `app/application/token_meter.py`, `app/main.py` -- usage sink port, contextvar scope and per-call meter; wire the store in the lifespan. Without a sink (scripts) it does nothing.
- [x] `engine.py`, `structured_tasks.py`, `comparison_sessions.py`, `vision_reader.py`, `chat.py`, `connection_test.py` -- open the scope and pass each SDK event to the meter.
- [x] `app/adapters/inbound/api/usage.py` -- `GET /api/usage?project_id=` returning comparison and today totals, areas, calls, calls without data, and the recording start.
- [x] `frontend/src/shared/components/TokenUsage.tsx`, `Sidebar.tsx`, `api/types.ts`, `styles/sidebar.css` -- compact number ("1,2 Mio. Token"), expandable details, polling every 2 s only while the page is visible.
- [x] `tests/…` and `frontend/src/shared/tokenUsage.test.tsx` -- cover every matrix row, each of the four call paths, and parallel jobs.
- [x] `README.md`, `docs/ARCHITECTURE.md`, `web/` -- document and rebuild.

**Acceptance Criteria:**
- Given an analysis with page reading and comparison, when it ends, then the total equals the sum of all usage events of the run.
- Given any view, when Copilot works in the background, then the indicator is visible and updates.
- Given two comparisons, when the user switches between them, then each shows only its own usage.

## Implementation Notes

The meter is created before each Copilot session and captures the comparison from a contextvar; `SupplierConversation` meters the whole session, so usage that arrives after a call still counts. The sink is connected in the `app.main` lifespan, because the ledger lives in the data folder; scripts record nothing. The connection test has no scope and therefore counts for today only. Credits are `total_nano_aiu / 1e9`; if only some calls report them, the number of those calls is shown.

Implemented and reviewed in one session without subagents; the three review layers of step 4 were not run independently. Checked in headless Chrome with temporary data at 1280×800 and 420×900. One small real call through `isolated_json_call` on 2026-12-15 (model Auto, served by `mai-code-2-flash`) reported `total_nano_aiu` 2,151,000 for 194 input and 9 output tokens; the ledger stored exactly that (0.002151 AI Credits). The reported unit prices (9 and 45 credits per million tokens) are 90 % of the published regular prices at 1e9 nano units per credit, which supports the conversion. A real chat question was not possible: this access offers only Auto, whose catalogue entry has no token limits, and `output_budget` rejects that before any call.

Validation: 1,486 Python tests pass (the 2 known macOS-only failures remain), 66 browser tests, TypeScript check, Ruff, frontend rebuild and manifest check.

## Spec Change Log

- 2026-12-15: main number changed from tokens to AI Credits (user request). Sources: GitHub billing docs (1 AI Credit = 0.01 USD, monthly reset at 00:00 UTC on the first) and the Copilot SDK usage page, whose examples divide nano AI units by 1e9 and ask to confirm this against current billing. The per-call field `copilot_usage.total_nano_aiu` is in SDK 1.0.13 but not described on that page; a real call must confirm it.

## Review Triage Log

| Finding | Verdict / route | Evidence |
|---|---|---|
| The "Gezählt seit" line is unreadable on the dark sidebar. | `medium` / `patch` | Seen in the 420 px screenshot: the global paragraph colour applied. |
| `summary` fails if the start date row is missing after an interrupted first start. | `low` / `patch` | `executescript` commits before the row is inserted, so `fetchone()` could return None. One-line fix. |
| Usage that arrives after a package call is untested. | `low` / `patch` | The session-level meter handles it; a regression test was added. |

## Design Notes

Copilot reports usage when a model call ends, so the number rises in steps, not token by token. A live estimate in between would need correcting afterwards and is excluded.

Local check on two stored analyses (191 calls): every call reported input and output; cached never exceeded input and reasoning never exceeded output, which supports the total formula. Totals were about 668,000 and 532,000 tokens, without page reading and chat.

Credits use `total_nano_aiu`. MAE has never stored this field, so whether the account reports it is only known after the first real call.

## Verification

**Commands:**
- `uv run pytest -q` -- expected: no new failures (2 known macOS-only failures)
- `uv run ruff check app scripts tests` and `uv run ruff format --check app scripts tests` -- expected: clean
- `uv run python scripts/check_frontend.py` and `uv run python scripts/test_frontend.py` -- expected: pass
- `uv run python scripts/build_frontend.py`, then `uv run python -m app.adapters.inbound.desktop.frontend_assets` -- expected: manifest check succeeds

**Manual checks:**
- One short real chat question, only after the user approves the Copilot usage: the indicator rises and shows whether credits are reported.
