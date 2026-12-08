---
title: 'Create a machine type directly in Neuer Vergleich'
type: 'feature'
created: '2026-12-08'
status: 'done'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: '593679dabe4f946c080eb7ad6231b8610d2c0c54'
context:
  - '{project-root}/_bmad-output/implementation-artifacts/spec-create-custom-profiles.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Custom profiles can only be saved from inside an existing comparison (Entscheidung → Standardvorlage). In testing, the user looked for a way to add a new Maschinentyp in **Neuer Vergleich** and could not find one.

**Approach:** Add a "Neuen Maschinentyp anlegen" action next to the Maschinentyp list in **Neuer Vergleich**. The user enters a name and picks an existing profile as the basis. A custom profile is created as a copy of that profile's current standard configuration. It then appears in the list and is selected. The existing in-comparison save and the removal stay as they are.

**Decisions (2026-12-08):** Entry point is a button in Neuer Vergleich (chosen over a full editor there). The basis select defaults to the currently selected profile, otherwise the first profile. The new type behaves exactly like a custom profile saved from a comparison: same name rules, same storage, removable.

## Boundaries & Constraints

**Always:** Reuse the custom-profile rules of `spec-create-custom-profiles.md`: name normalisation and the duplicate check, the bundled root as `base_profile_id`, criterion-ID remapping, active criteria and Muss-Prüfungen only, requirements copied into `additions`, and an append-only revision with the optimistic `standard_revision` check. The copy is based on the basis profile's configuration in the current standard, including that profile's stored additions. Keep the dialog usable while the form is open: Enter in the name field creates the type and never submits the upload form, and Cancel closes the form without a request.

**Never:** Add an editor for criteria or weights in this dialog. Change how comparisons are created. Change how the in-comparison save or the removal behave.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Create | Unique name, bundled basis | New revision; the type is listed as "Eigenes Profil", selected, with the basis's criteria, weights, Muss-Prüfungen and requirements | N/A |
| Custom basis | Basis is a custom profile | Copy keeps that profile's bundled root as `base_profile_id` | N/A |
| Invalid name | Empty, too long, or a duplicate after normalisation | Nothing stored; form stays open with the name kept | HTTP 400, message shown in the form |
| Unknown basis | `base_profile_id` not in the current catalogue | Nothing stored | HTTP 400 |
| Stale revision | `standard_revision` outdated | Nothing stored; the catalogue is reloaded so a retry works | HTTP 400 |

</frozen-after-approval>

## Code Map

- `app/adapters/outbound/persistence/matrix_standard.py` -- `_custom_profile(matrix, snapshot, name)` already does all the copying and checks from a `MatrixConfiguration`. The new `create_profile_from(base_profile_id, name, expected_revision)` runs inside `_append`. It builds the source with `standard_configuration(standard_template(snapshot), snapshot, base_profile_id)`, raising a German `ValueError` first when the ID is not in `standard_template(snapshot).profiles`, and passes the result to `_custom_profile`. That configuration has `standard_snapshot` set and a bundled template, so `_require_standard_basis` passes. Return the same `{revision, profile_id, name}` as `create_profile`.
- `app/adapters/inbound/api/matrix.py` -- add `POST /api/matrix/profiles` with body `{name, base_profile_id, standard_revision}`, next to the existing `DELETE /api/matrix/profiles/{profile_id}`.
- `frontend/src/features/documents/UploadDialog.tsx` -- the profile picker lives in `section.standard-picker`. `selectProfile(id)` filters requirement links against the loaded catalogue. Calling it with the new ID before the reload clears links to the basis's criterion IDs, which is correct because the IDs change. `removeProfile` shows the confirm/reload pattern to follow. Reload the catalogue with `setReload`. The dialog sits inside the upload form, so every new button needs `type="button"`.
- `frontend/src/api/matrixTypes.ts` -- `CustomProfileResult` already exists.
- `tests/adapters/outbound/persistence/test_matrix_standard.py` -- `custom_entry` and the custom-profile tests to extend.
- `frontend/src/features/documents/uploadDialog.test.tsx` -- browser test home for the dialog.

## Tasks & Acceptance

**Execution:**
- [x] `app/adapters/outbound/persistence/matrix_standard.py` -- `create_profile_from`.
- [x] `app/adapters/inbound/api/matrix.py` -- `POST /api/matrix/profiles`.
- [x] `tests/adapters/outbound/persistence/test_matrix_standard.py` -- cover every I/O row. Check that a comparison created from the new type equals one created from the basis, apart from the remapped IDs and `profile_id`. Check that a basis with stored additions carries them over.
- [x] `frontend/src/features/documents/UploadDialog.tsx` -- the button, an inline form (name, basis select, "Anlegen", "Abbrechen"), the error in the form, and on success: select the new ID, reload the catalogue and close the form.
- [x] `frontend/src/features/documents/uploadDialog.test.tsx` -- creating and selecting the type, an error keeping the form and the name, Cancel sending no request, and Enter not submitting the upload form.
- [x] `web/` -- rebuild the shipped frontend and validate the manifest.

**Acceptance Criteria:**
- Given a type created in Neuer Vergleich, when the user creates the comparison right away, then the comparison uses the new type and lists it in its template.
- Given a type created in Neuer Vergleich, when it is removed, then it behaves exactly like a removed custom profile.

## Implementation Notes

`create_profile_from` builds the source with `standard_configuration(standard_template(snapshot), snapshot, base_profile_id)` inside `_append` and hands it to `_custom_profile`, so all copy rules are shared with the in-comparison save. `POST /api/matrix/profiles` takes `{name, base_profile_id, standard_revision}`. In the dialog, "Neuen Maschinentyp anlegen" opens an inline group (name, Basis, Anlegen, Abbrechen); every button is `type="button"` and Enter in the name field calls `preventDefault`. After every create request (success or rejection) the catalogue is reloaded with `setReload`, so a stale-revision retry uses the new revision; on rejection the form, name and basis stay. "Anlegen" is disabled while the name is blank (as in the in-comparison save); the server still rejects blank names. The equality test compares the two comparisons with criterion, profile and scenario ids mapped back; the scenario name differs by design ("Standardgewichtung", as in the in-comparison save). Validation: 1,460 Python tests (2 known macOS-only failures), 61 native-browser tests, TypeScript check, Ruff lint/format, frontend rebuild and manifest check.

## Spec Change Log

## Review Triage Log

| Finding | Verdict / route | Evidence |
|---|---|---|
| Verification gap + blind review: new-type creation is tested only from bases rooted in `cgp-01`. Dedicated and other bundled bases are untested. | `medium` / `patch` | The basis select offers all 15 profiles and defaults to the selected one. Dedicated profiles take the `source.base_profile_id` branch and other roots take the equal-weight branch. The reviewers' probe shows they work today, so the gap is the missing regression test. |
| Blind review: the dialog can be closed (Escape/X) while a create or removal is in flight. | `low` / `patch` | The `Modal` `onClose` guard checks only `loading`. Extending the condition is a direct fix. |
| Blind + edge-case review: Enter skips the `!typeBase` check, and a create can run during the comparison import. | `low` / `patch` | The `createType` guard lacks `!typeBase` and `loading`. Direct fix. |
| Blind review: "Auswahl aktualisieren" stays enabled during a create or removal. | `low` / `patch` | Its `disabled` is `loading` only. Direct fix. |
| Blind review: the frontend test labels a stale revision but mocks a duplicate name. | `low` / `patch` | The first rejected POST returns "… gibt es bereits", so the stale message path never runs. This is a test-only fix. |
| Blind review: selecting the new type before the reload clears links from session requirements to the basis criteria. | `low` / rejected | It is real, but the IDs change and the requirement texts stay. Keeping the links would need the endpoint to return an ID mapping, which is new public surface, and it only matters for requirements written before the type is created. |
| Blind review: every rejection reloads the catalogue, so the picker briefly flickers. | `low` / rejected | Cosmetic. A real fix needs a distinct conflict status across all standard endpoints. |
| Edge-case + blind + verification-gap review: the basis can go stale if it is removed while the form is open. | `low` / rejected | This takes removing the very profile chosen as basis while the form is open. The server then rejects it with a clear message. The fix adds a syncing effect. |
| Edge-case review (claim): removal is now also disabled during a create, contrary to "never change removal". | `false` | Removal itself is unchanged. It is only blocked while a create request is running, just as it already was while loading. |
| Blind review: focus is lost after cancel or success, and there is no `aria-busy`. | `low` / rejected | An accessibility polish item. The fix adds refs and focus management. |
| Blind review: the copy names the weighting "Standardgewichtung", and the test ignores the name. | `low` / rejected | The weights are copied exactly. The name follows the in-comparison save, which this spec requires to be reused. |
| Blind review: client and server count `maxLength` differently. | `low` / rejected | The server is authoritative and answers with a clear message. This is an edge case for emoji or extra spaces. |
| Blind review: `NewProfileRequest` has no field length limits. | `low` / rejected | This is a local single-user API, and `_custom_profile` rejects bad input inside the same transaction. |
| Verification gap: the in-flight lock (`creatingType`) is never observed during a pending request. | `low` / rejected | The revision check already blocks a duplicate write. The reviewer also filed it as non-blocking. |
| Verification gap (other): copies of Prüfstation lose its 2-decimal weight display. | `low` / rejected | Cosmetic. `WeightingEditor` keys on `profile_id === "cgp-13-pruefstation"`, and a copy has a new ID with only `cgp-13` as its root, so it cannot be detected without new metadata. |

## Verification

**Commands:**
- `uv run pytest -q` -- expected: no new failures (2 known macOS-only failures: `test_px_is_recognised…`, `test_missing_terminal_record…`)
- `uv run ruff check app scripts tests` and `uv run ruff format --check app scripts tests` -- expected: clean
- `uv run python scripts/check_frontend.py` -- expected: TypeScript check passes
- `uv run python scripts/test_frontend.py` -- expected: all browser tests pass
- `uv run python scripts/build_frontend.py` then `uv run python -m app.adapters.inbound.desktop.frontend_assets` -- expected: rebuild and manifest check succeed


**Environment:** On the implementing Mac `uv` was not on PATH and the project `.venv` was stale; all commands ran through `uv run --frozen` against a separate environment synced from `uv.lock`.
