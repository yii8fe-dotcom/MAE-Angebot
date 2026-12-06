"""Stable content hashes: the same JSON value always yields the same identifier.

Job keys, receipts and issue identifiers are stored; this encoding must never change.
"""

import hashlib
import json


def fingerprint(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
