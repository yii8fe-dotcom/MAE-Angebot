---
title: 'Per-supplier missing-information PDF reports'
type: 'feature'
created: '2026-12-07'
status: 'done'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: 'd0500f6ef6f0900bbaeac591e4ac1d1ca5778a84'
context:
  - '{project-root}/docs/ARCHITECTURE.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** After comparing offers, buyers need a focused, shareable way to identify information that remains absent or unclear in each supplier's offer. Existing exports are broad workbooks or project data, not separate supplier follow-up documents.

**Approach:** After analysis reaches a terminal successful state, let the user download one German PDF per supplier from that supplier's comparison column. A checkbox, “Bekannte Abweichungen einschließen”, controls whether explicit non-compliance is added as a separate section; it defaults off and applies to each supplier PDF. Generate PDFs on demand from saved analysis results; do not generate or send files automatically.

## Boundaries & Constraints

**Always:** Keep every report strictly supplier-scoped. Treat `partial`, `not_evidenced`, and `contradictory` requirement or condition assessments as missing/uncertain information. Include the requirement/condition, status, available clarification or rationale, and relevant source citations; also include matching supplier-specific unresolved processing issues and disclose when analysis completed with warnings. Return a clear no-gaps result when nothing qualifies. Exclude `not_fulfilled` by default; when the user enables the checkbox, include those assessments in a separate “Bekannte Abweichungen” section. Stream reports through the existing local API; do not persist them or alter project data.

**Never:** Generate reports while analysis is running, alter assessments, invoke a model to invent missing details, combine multiple suppliers in one PDF, or send report content outside the local application.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Findings | Completed analysis; supplier has partial, not-evidenced, or contradictory findings | Download one PDF containing only that supplier's findings, clarifications, and relevant source citations | Return a readable API error if rendering fails |
| No findings | Completed analysis; supplier has no qualifying findings | Download a PDF stating that no missing information was identified | No error |
| Deviations off | Checkbox unchecked (default); supplier has `not_fulfilled` findings | Do not include explicit non-compliance in the PDF | No error |
| Deviations on | Checkbox checked; supplier has `not_fulfilled` findings | Include them in a separate “Bekannte Abweichungen” section of that supplier's PDF | No error |
| Warnings | Completed with warnings; supplier has unresolved processing issues | Include matching supplier-scoped issues and a limitation notice | Do not imply full coverage |
| Not terminal | Idle, running, paused, failed, or cancelled run | No download action; endpoint rejects the request | HTTP 409 |
| Unknown target | Missing project or supplier ID | No file is generated | HTTP 404 |

</frozen-after-approval>

## Code Map

- `app/domain/models.py` -- `Result` and `Run.status` define supplier assessments and terminal states.
- `app/domain/evidence_models.py` -- `ConditionResult` and `ProcessingIssue` provide condition-level detail and processing limitations.
- `app/adapters/inbound/api/downloads.py` -- existing attachment response conventions; add the guarded supplier PDF route here.
- `app/adapters/outbound/reporting/` -- reporting adapter boundary; add a ReportLab PDF renderer here. The project currently has no PDF-writing dependency.
- `pyproject.toml`, `uv.lock`, `packaging/MAE-Agent.spec` -- add ReportLab and bundle its runtime assets for Windows builds.
- `frontend/src/features/matrix/MatrixTable.tsx` -- supplier column headers are the per-company action location; gate actions on terminal run status.
- `frontend/src/features/workflow/runProgress.test.tsx` and `frontend/src/browserTestHarness.test.ts` -- existing native browser test conventions.
- `tests/adapters/inbound/api/` and `tests/adapters/outbound/reporting/` -- API fixture and report-generation test homes.

## Tasks & Acceptance

**Execution:**
- [x] `pyproject.toml`, `uv.lock`, `packaging/MAE-Agent.spec` -- add ReportLab and bundle its runtime assets -- required for source and Windows builds.
- [x] `app/adapters/outbound/reporting/missing_information_pdf.py` and reporting tests -- render readable, German, supplier-scoped PDFs from saved findings, including source citations, no-findings, and warning cases.
- [x] `app/adapters/inbound/api/downloads.py` and API tests -- expose a safe attachment endpoint with an `include_deviations` option; return 404 for unknown targets and 409 unless the run is completed or completed with warnings.
- [x] `frontend/src/features/matrix/MatrixTable.tsx`, `frontend/src/features/matrix/MatrixView.tsx`, and a browser test -- show a separate download action for each supplier only after a terminal successful run, plus a default-off checkbox controlling deviation inclusion.
- [x] `web/` -- rebuild the shipped frontend and validate its manifest after UI changes.

**Acceptance Criteria:**
- Given a completed analysis, when the user downloads a supplier's report, then the PDF contains only that supplier's partial, not-evidenced, or contradictory requirement/condition findings, available clarifications, and relevant source citations.
- Given `not_fulfilled` findings and the default unchecked option, when the user downloads a supplier's report, then those findings are excluded.
- Given `not_fulfilled` findings and the user enables the option, when the user downloads a supplier's report, then those findings appear in a separate “Bekannte Abweichungen” section.
- Given a supplier with no qualifying findings, when the user downloads the report, then the PDF clearly states that no missing information was identified.
- Given a completed-with-warnings analysis, when the user downloads a report, then relevant supplier-scoped unresolved issues and a limitation notice are included.
- Given a non-terminal run, when the user views the comparison, then supplier PDF actions are absent and direct API requests are rejected.
- Given an unknown project or supplier, when the endpoint is requested, then it returns 404 without creating a file.

## Implementation Notes

Implemented a ReportLab PDF renderer, guarded per-supplier download endpoint, and default-off “Bekannte Abweichungen einschließen” checkbox. The report includes condition-scoped findings, source fallbacks, coverage context, and processing-issue status/target details. ReportLab is included in the Windows PyInstaller collection. Validation: 1,444 Python tests, 57 native-browser tests, TypeScript check (121 files), Ruff lint/format, frontend rebuild, and shipped-asset manifest check all passed. The full Windows release package is delegated to the tag-triggered GitHub Actions workflow.

## Spec Change Log


## Review Triage Log

| Finding | Verdict / route | Evidence |
|---|---|---|
| Blind review: German text appeared mojibake in the temporary diff export. | `false` | The report source contains intact German text and PDF text extraction verifies Turkish glyphs after the font fix; the defect was in diff presentation, not repository content. |
| Blind review: requirement provenance was absent. | `medium` / `patch` | Reports now include the requirement source alongside its text; the PDF test asserts the provenance. |
| Blind review: a clean report did not disclose assessment scope. | `medium` / `patch` | Reports now state the number of assessed requirements against the project total. |
| Blind review: reports lacked a generation date and revision. | `low` / `patch` | The header now includes the local report timestamp and project revision. |
| Blind review: unresolved issues could make the no-gap message sound definitive. | `medium` / `patch` | Empty-state wording now qualifies coverage when supplier-scoped processing issues remain; the report test asserts the limitation. |
| Blind review: processing issues omitted status and target context. | `medium` / `patch` | Reports now show issue status, phase, and requirement/document target, falling back to `unit_key`; tested with an unresolved issue. |
| Blind review: citations disappeared when their document or section was unavailable. | `medium` / `patch` | Supplier-scoped citations now retain IDs and quote text with an unavailable-source label; regression test covers both missing locations. |
| Blind review: reports did not state whether deviations were included, or explicitly show an opted-in empty state. | `low` / `patch` | The report states the deviation option and explicitly says when none were identified; renderer tests cover both states. |
| Blind review: aggregate contradictory results could expose `not_fulfilled` details while deviations were off. | `high` / `patch` | Parent results are omitted when detailed conditions exist, and `not_fulfilled` conditions are filtered unless opted in; regression test verifies default exclusion and opt-in inclusion. |
| Blind review: qualifying parent results and conditions could duplicate the same assessment. | `medium` / `patch` | Condition-level findings now replace the aggregate parent summary when present; tests assert single rendering and preserve the relevant condition. |
| Blind review: a direct PDF link can show a raw API error after a render failure or status race. | `low` / `rejected` | The endpoint already returns a readable German error; a polished in-app error/download state requires replacing native links with fetch, blob, and UI state for a rare failure, disproportionate to this feature. |
| Edge-case review: Helvetica substituted unsupported Turkish glyphs. | `medium` / `patch` | ReportLab’s bundled Vera family is registered for report styles; extracted PDF text now preserves `Çağrı Şirketi İğdır`. |
| Verification-gap review: warning-completed API downloads lacked an integration assertion. | `medium` / `patch` | Added an endpoint test that downloads a `completed_with_warnings` PDF and checks its limitation notice. |
| Verification-gap review: citation document/section labels were not pinned by tests. | `medium` / `patch` | Reporting tests now assert the source document and section label appear in extracted PDF text. |
| Verification-gap review: browser gating covered only `running`. | `medium` / `patch` | Browser assertions now verify links and the deviation checkbox are absent for `idle`, `paused`, `failed`, and `cancelled`. |


## Verification

**Commands:**
- `uv run pytest -q` -- 1,444 tests pass (2 existing deprecation warnings).
- `uv run pytest tests/adapters/inbound/api tests/adapters/outbound/reporting -q` -- all focused API/report tests pass.
- `uv run python scripts/test_frontend.py` -- browser behavior tests pass.
- `uv run python scripts/check_frontend.py` -- frontend type and consistency checks pass.
- `uv run ruff check app scripts tests` -- lint passes.
- `uv run ruff format --check app scripts tests` -- formatting passes.
- `uv run python scripts/build_frontend.py` -- shipped frontend rebuild succeeds.
- `uv run python -m app.adapters.inbound.desktop.frontend_assets` -- bundled frontend manifest validates.
