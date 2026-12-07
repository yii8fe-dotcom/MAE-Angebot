<!-- bmad:context -->
<!-- Verified 2026-12-07 against b83d88c. Managed by bmad-project-context; edits inside this block are replaced on refresh. Keep anything you want preserved outside the markers. -->

## MAE Agent

MAE Agent is a local technical-offer comparison app packaged for Windows. The backend is Python 3.13/FastAPI; the browser UI is React/TypeScript. Python code lives in `app/`, browser sources in `frontend/`, and shipped assets in `web/`. Current architecture is documented in `docs/ARCHITECTURE.md`; restructuring notes are in `docs/ARCHITECTURE-PLAN.md`.

## Policy

- Run live Copilot analyses or provider stress tests only after explicit user approval; analyses send document content to Copilot and tests may consume account quota.
- Never trigger a release workflow without explicit user approval.

## Where things are

- API and lifecycle: `app/main.py`; dependency wiring: `app/bootstrap.py`; desktop entry point: `app/adapters/inbound/desktop/desktop.py`.
- For Python dependency-boundary changes, follow `docs/ARCHITECTURE.md`; `tests/test_architecture.py` checks layer violations and import cycles.

## Running and verifying

- Use Python 3.13; `pyproject.toml` constrains the supported interpreter range.

## Conventions that differ from defaults

- Add frontend behavior tests through `frontend/src/browserTestHarness.test.ts`; run `uv run python scripts/test_frontend.py` in headless Edge or Chrome, not Jest or Vitest.

## Known pitfalls

- Preserve `prepare(profile)` before importing `app.main`; `store.DATA_DIR` captures the environment at import. See `docs/ARCHITECTURE.md`.

<!-- /bmad:context -->
