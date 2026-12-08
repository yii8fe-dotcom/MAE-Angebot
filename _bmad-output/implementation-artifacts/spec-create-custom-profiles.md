---
title: 'Create custom matrix profiles from a comparison'
type: 'feature'
created: '2026-12-08'
status: 'done'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: 'ca9b561793e577ae5ca1bdce6ff54dcd74d5288b'
context:
  - '{project-root}/docs/ARCHITECTURE.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Users can only choose one of the 15 bundled profiles (13 from `standard-matrix.json`, 2 from `dedicated-profiles.json`). A new machine or project type needs a developer to edit JSON and ship a release.

**Approach:** Let users save a comparison's current criteria, weights and Muss-Prüfungen under a new name as a local custom profile. The profile then appears in the **Neuer Vergleich** profile list next to the bundled ones, and can be removed from that list again. Custom profiles are stored as a new version in the existing local standard store (`matrix-standards.sqlite3`).

**Decisions (2026-12-08):**
- Creation happens only inside a comparison: **Entscheidung → Standardvorlage** gets "Als neues Profil speichern" with a name field. There is no copy action in **Neuer Vergleich**.
- Custom profiles can be created and removed. Renaming is out of scope. Removing takes the profile out of the catalogue in a new revision. Comparisons already created from it keep their own template copy and stay fully usable. Bundled profiles cannot be removed. Removal asks for confirmation in the UI.
- Profiles stay local to this computer. File export/import is deferred.

## Boundaries & Constraints

**Always:** Derive a custom profile like the dedicated profiles: `base_profile_id` is the root bundled profile, and `index` is copied from it. Store custom profiles in the standard snapshot, so every change is a new append-only revision with the same optimistic `standard_revision` check as promotion. Give every criterion a new ID owned by the new profile. Remap weight `sub` keys and manual-requirement `criterion_ids` to those IDs. Copy only active criteria and active Muss-Prüfungen. Clear `requirement_ids` and do not copy scores, reviews or analysis results. Leave existing projects and their stored template copies untouched.

**Never:** Change bundled resource files, the bundled template hash or existing standard additions. Create profiles from comparisons that have no `standard_snapshot` (Excel imports). Send profile data outside the local app.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Save | Standard-based comparison; unique name | New revision; catalogue lists the profile; a new comparison from it gets the same criteria, weights and Muss-Prüfungen | N/A |
| Duplicate name | Name equals any profile name (case-insensitive, trimmed) | Nothing stored | HTTP 400, German message |
| Invalid name | Empty, or longer than 120 characters | Nothing stored | HTTP 400 |
| Stale revision | `standard_revision` or `matrix_revision` is outdated | Nothing stored | HTTP 400, asks to reload |
| Excel-based comparison | `standard_snapshot` is null | Action hidden; endpoint rejects | HTTP 400 |
| Derived again | Comparison created from a custom profile | New profile keeps the root bundled `base_profile_id` | N/A |
| Remove | Custom profile; current `standard_revision` | New revision without it; catalogue no longer lists it; its comparisons still open, edit and export | N/A |
| Remove bundled/unknown | Bundled or unknown profile ID | Nothing stored | HTTP 400 |
| Promote after removal | Comparison whose custom profile was removed | Nothing stored | HTTP 400, says the profile was removed |

</frozen-after-approval>

## Code Map

- `app/domain/matrix_models.py` -- `StandardSnapshot` gets `profiles: list[MaterialProfile] = []`. Keep the default: stored older snapshots must still load. `MaterialProfile` already has `base_profile_id`, `weights` and `mandatory`.
- `app/adapters/outbound/persistence/matrix_standard.py` -- `catalogue()` and `configuration()` must build the template from `bundled_template()` plus `snapshot.profiles`. Add `create_profile(matrix, name, expected_revision)` and `remove_profile(profile_id, expected_revision)`, both following `promote()`: `BEGIN IMMEDIATE`, `_latest`, revision check, insert a new version. `_without_dedicated` already ignores profiles that have a `base_profile_id`, so promotion keeps working for custom-profile comparisons. `_promotion` must reject a comparison whose `profile_id` is custom but no longer in `snapshot.profiles`. Add `custom: bool` to the catalogue entries.
- `app/adapters/outbound/documents/matrix_import.py:367` -- `create_configuration` resolves profiles from `template.profiles`, criteria from `profile.criteria`, and weights from `profile.weights`. Reuse it unchanged.
- `app/adapters/inbound/api/matrix.py` -- add `POST /api/projects/{project_id}/matrix/profile` with `{name, standard_revision, matrix_revision}`, guarded like `promote_standard` (`store.lock`, `editable`, matrix revision check), and `DELETE /api/matrix/profiles/{profile_id}?standard_revision=N`. `validate_configuration` requires `criterion.profile_id == matrix.profile_id`, which is why IDs are remapped.
- `app/adapters/inbound/api/projects.py:102` -- creation calls `standards.configuration(profile_id, revision)`. It needs no change once the store resolves custom profiles.
- `app/adapters/outbound/reporting/evaluation_export.py:166` -- the export uses `profile.index` and `profile.name`. Copying the base `index` keeps it working.
- `frontend/src/features/matrix/StandardPromotion.tsx` -- the panel shown in DecisionView. Add the name field and save action here.
- `frontend/src/features/documents/UploadDialog.tsx`, `frontend/src/api/matrixTypes.ts` -- the profile list comes from `/api/matrix/standard`. Mark custom entries ("Eigenes Profil"). When a custom profile is selected, offer "Eigenes Profil entfernen" with a confirmation, then reload the catalogue and clear the selection.
- `tests/adapters/outbound/persistence/test_matrix_standard.py` -- `create_standard_project` helper and promotion tests to mirror.
- `frontend/src/features/decision/decisionView.test.tsx` -- browser test home for the panel.

## Tasks & Acceptance

**Execution:**
- [x] `app/domain/matrix_models.py` -- add `StandardSnapshot.profiles`.
- [x] `app/adapters/outbound/persistence/matrix_standard.py` -- template with custom profiles, `create_profile`, `remove_profile`, promotion guard, catalogue `custom` flag.
- [x] `app/adapters/inbound/api/matrix.py` -- create and remove endpoints.
- [x] `tests/adapters/outbound/persistence/test_matrix_standard.py` -- cover every I/O matrix row, plus restart persistence (a new `MatrixStandardStore` reads the profile) and that older comparisons are unchanged.
- [x] `frontend/src/api/matrixTypes.ts`, `StandardPromotion.tsx`, `UploadDialog.tsx` -- name input, save, success message, "Eigenes Profil" label, remove with confirmation.
- [x] `frontend/src/features/decision/decisionView.test.tsx` and an UploadDialog browser test -- saving, rejection message, removal.
- [x] `web/` -- rebuild shipped frontend and validate the manifest.

**Acceptance Criteria:**
- Given a saved custom profile, when the app restarts, then **Neuer Vergleich** still lists it, marked as a custom profile.
- Given a comparison created from a custom profile, when the user promotes additions, then they are stored for that custom profile only.
- Given a comparison created from a custom profile, when it is exported to Excel, then the export succeeds and shows the custom profile's name.

## Implementation Notes

Custom profiles live in `StandardSnapshot.profiles`; `standard_template(snapshot)` adds them to the bundled template for the catalogue and for creation. `create_profile` / `remove_profile` share `_append` (same optimistic revision check as promotion). Criteria get ids `eigen-<hex>:<n>`; `sub` and `pairwise_sub` keys and requirement `criterion_ids` are remapped; requirements go to `additions[<id>]`. Names are NFC-normalised with collapsed whitespace before the case-insensitive duplicate check. `profile_preview` keys "Eigene" criteria by id. Review fixes: pairwise regression test, promotion-then-save revision test, preview cleared after save, catalogue load error shown, name normalisation, `position_key`. Validation: 1,449 Python tests (2 known macOS-only failures), 60 native-browser tests, TypeScript check, Ruff lint/format, frontend rebuild and manifest check.

## Spec Change Log

## Review Triage Log

| Finding | Verdict / route | Evidence |
|---|---|---|
| Verification gap + blind review: the `pairwise_sub` remap is never tested; the default `cgp-01` profile is pairwise. | `medium` / `patch` | `customised_project` forces direct mode. A probe showed the remap is correct today (pairwise counts and `weights_from_pairwise` sub-weights match), so the gap is the missing regression test. |
| Edge-case review: renamed own criteria (`eigen-…:N`, position "Eigene") collide in `profile_preview`'s `position_key`. | `medium` / `patch` | `position_key` (`matrix.py:157`) only keys by id for ids starting with `custom-`. Two "Eigene" criteria in one group share the key `(group, "Eigene", "")`, so the added/removed/changed lists lose entries. |
| Verification gap: no test checks that a profile save after a promotion uses the returned revision. | `low` / `patch` | The only panel test stubs neither `/standard-preview` nor `/standard`. The fix is a test only. |
| Blind review: a profile save leaves an open promotion preview with the old revision. | `low` / `patch` | `saveProfile` never clears `preview`, so publishing the preview afterwards is rejected as stale. One-line fix. |
| Blind + edge-case review: `StandardPromotion` swallows catalogue load errors. | `low` / `patch` | `.catch(() => {})` leaves `standardRevision` null, so the button stays disabled with no message. Direct fix: show the error. |
| Blind + edge-case review: names that differ only in Unicode form or inner whitespace pass the duplicate check. | `low` / `patch` | The check compares `strip().casefold()` only. NFC plus whitespace collapsing is a direct correction. |
| Blind + edge-case + verification-gap review: removing a profile leaves `additions[profile_id]` behind. | `low` / rejected | The frozen intent forbids changing existing standard additions. The entry is unreachable because the catalogue only lists existing profiles, and profile ids are unique, so it is never reused. |
| Blind review: every new comparison embeds all custom profiles in its template and snapshot. | `low` / rejected | Each profile adds about 27 KB, against a 409 KB bundled template with 15 profiles. Trimming would change the existing in-comparison profile switching. |
| Blind + edge-case review: a failed delete in the upload dialog keeps retrying with a stale revision. | `low` / rejected | The error banner already offers "Erneut laden", which reloads the catalogue. An automatic reload would clear the error banner through the existing effect, so it is not a direct fix. |
| Blind review: conflicts share HTTP 400 with validation errors. | `low` / rejected | This matches the existing promotion endpoints. The only named harm is the delete retry above, which is mitigated. |
| Blind + edge-case review: requirement links to inactive criteria are dropped silently. | `low` / rejected | Inactive criteria are not part of the profile, so a link to them has no target. The remaining requirement text is kept. |
| Blind review: a missing active scenario raises `StopIteration` (500). | `false` | `validate_configuration` rejects every saved matrix whose active scenario is missing, and creation always sets one. The state cannot be reached. |
| Blind review: custom profiles store no origin (source comparison, date). | `low` / rejected | The intent does not ask for it. It is only visible during audits, and the fix adds model fields. |
| Blind review: untested 250 limit, dedicated root, DELETE without revision, concurrency, Enter key, busy label. | `low` / rejected | Comparisons are already capped at 250 criteria. A probe showed that saving from Prüfstation works and resolves to `cgp-13`. FastAPI returns 422 for a missing query parameter. A stale revision is tested. The rest is UX polish. |
| Edge-case review (claim): comparisons from a removed profile cannot be promoted, which contradicts "fully usable". | `false` | The frozen I/O matrix row "Promote after removal" requires exactly this HTTP 400. |

## Verification

**Commands:**
- `uv run pytest -q` -- expected: no new failures (2 known macOS-only failures: `test_px_is_recognised…`, `test_missing_terminal_record…`)
- `uv run ruff check app scripts tests` and `uv run ruff format --check app scripts tests` -- expected: clean
- `uv run python scripts/check_frontend.py` -- expected: TypeScript check passes
- `uv run python scripts/test_frontend.py` -- expected: all browser tests pass
- `uv run python scripts/build_frontend.py` then `uv run python -m app.adapters.inbound.desktop.frontend_assets` -- expected: rebuild and manifest check succeed


**Environment:** On the implementing Mac `uv` was not on PATH and the project `.venv` was stale; all commands ran through `uv run --frozen` against a separate environment synced from `uv.lock`.
