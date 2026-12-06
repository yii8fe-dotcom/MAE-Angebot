import type { Project, Requirement, Section } from "../api/types";

// Same rule as app/requirement_order.py. The stored order stays as it is: later
// analysis stages fingerprint it, so only the display is sorted.
const PREFIX = "ref-";
// Extracted requirements are `ref-` plus a hex hash; catalogue IDs like ref-ventil:01 stay whole.
const HASH_ID = /^ref-[0-9a-f]{24}$/;
const SHORT_LENGTH = 6;

/** Shortest common prefix (at least six characters) that keeps every hash unique. */
export function shortReferences(requirements: Requirement[]): Map<string, string> {
  const hashes = [...new Set(requirements.filter(r => HASH_ID.test(r.id)).map(r => r.id.slice(PREFIX.length)))];
  // A short reference must never read like another requirement's full ID.
  const taken = new Set(requirements.filter(r => !HASH_ID.test(r.id)).map(r => r.id));
  const longest = Math.max(0, ...hashes.map(hash => hash.length));
  let length = SHORT_LENGTH;
  const clashes = () => new Set(hashes.map(hash => hash.slice(0, length))).size < hashes.length
    || hashes.some(hash => taken.has(PREFIX + hash.slice(0, length)));
  while (length < longest && clashes()) length += 1;
  return new Map(requirements.map(r => [
    r.id,
    HASH_ID.test(r.id) ? PREFIX + r.id.slice(PREFIX.length, PREFIX.length + length) : r.id,
  ]));
}

// Python's str.split() whitespace; JavaScript's \s differs (e.g. U+FEFF, U+001C–U+001F, U+0085).
const SPACE = /[\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/;
const flat = (text: string) => text.split(SPACE).filter(Boolean).join(" ").toLowerCase();

type Place = { key: [number, number, number]; section: Section; document: string };

function earlier(a: [number, number, number], b: [number, number, number]) {
  for (let i = 0; i < a.length; i += 1) if (a[i] !== b[i]) return a[i] < b[i];
  return false;
}

function places(project: Project): Map<string, Place> {
  const sections = new Map(project.documents.map((doc, rank) => [
    doc.id,
    { rank, name: doc.name, byId: new Map(doc.sections.map((section, index) => [section.id, { index, section }])) },
  ]));
  const texts = new Map<Section, string>();
  const found = new Map<string, Place>();
  for (const requirement of project.requirements) {
    for (const evidence of requirement.evidence ?? []) {
      const doc = sections.get(evidence.document_id);
      const entry = doc?.byId.get(evidence.section_id);
      if (!doc || !entry) continue;
      let text = texts.get(entry.section);
      if (text === undefined) { text = flat(entry.section.text); texts.set(entry.section, text); }
      const offset = text.indexOf(flat(evidence.quote));
      const key: [number, number, number] = [doc.rank, entry.index, offset >= 0 ? offset : entry.section.text.length];
      const best = found.get(requirement.id);
      if (!best || earlier(key, best.key)) found.set(requirement.id, { key, section: entry.section, document: doc.name });
    }
  }
  return found;
}

/**
 * Requirements in the order of their first quote in the documents, each with its short
 * reference and the place it was found. Requirements without a located quote (Excel
 * mandatory criteria, manual entries) follow in their stored order.
 */
export function withReadingOrder(project: Project): Project {
  const located = places(project);
  const references = shortReferences(project.requirements);
  const several = new Set([...located.values()].map(place => place.document)).size > 1;
  const requirements = project.requirements
    .map((requirement, index) => ({ requirement, index, place: located.get(requirement.id) }))
    .sort((a, b) => {
      if (!a.place || !b.place) return a.place ? -1 : b.place ? 1 : a.index - b.index;
      return earlier(a.place.key, b.place.key) ? -1 : earlier(b.place.key, a.place.key) ? 1 : a.index - b.index;
    })
    .map(({ requirement, place }) => {
      const where = place ? (place.section.page_number ? `S. ${place.section.page_number}` : place.section.label) : null;
      return {
        ...requirement,
        reference: references.get(requirement.id) ?? requirement.id,
        source_label: where && several ? `${place?.document} · ${where}` : where,
      };
    });
  return { ...project, requirements };
}
