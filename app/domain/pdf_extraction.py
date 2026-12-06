"""When a PDF capture counts as complete, and how its warnings replace earlier ones."""

import re

_EXTRACTOR_WARNING = re.compile(r"^(Nicht erfasste PDF-Seiten: |Seite \d+: )")


def replace_extractor_warnings(existing, new):
    """A new extraction result replaces, never appends to, the previous result's warnings."""
    kept = [w for w in existing if not _EXTRACTOR_WARNING.match(w)]
    return list(dict.fromkeys([*kept, *new]))


def canonical_read_complete(sections, page_count):
    """Capture completeness is distinct from usable original content and technical validity."""
    return [section.page_number for section in sections] == list(range(1, page_count + 1)) and all(
        section.reader_metadata.get("extraction_completed") == 1
        and section.reader_metadata.get("extraction_state") == "COMPLETE"
        for section in sections
    )
