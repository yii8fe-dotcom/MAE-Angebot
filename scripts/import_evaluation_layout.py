"""Extract the approved workbook layout into auditable native Excel resources."""

import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def import_layout(workbook: Path, destination: Path):
    """Keep XML, drawings and images intact; identical images share one resource."""
    destination.mkdir(parents=True, exist_ok=True)
    parts = {}
    with ZipFile(workbook) as archive:
        for name in archive.namelist():
            if (
                not name.endswith((".xml", ".rels", ".wmf", ".vml"))
                or ".." in Path(name).parts
                or Path(name).is_absolute()
            ):
                raise ValueError(f"Unerwarteter Vorlagenbestandteil: {name}")
            content = archive.read(name)
            digest = hashlib.sha256(content).hexdigest()
            resource = f"media/{digest}.wmf" if name.endswith(".wmf") else f"xml/{name}"
            target = destination / resource
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            parts[name] = {"resource": resource, "sha256": digest}
    manifest = {
        "schema_version": 1,
        "source": workbook.name,
        "source_sha256": hashlib.sha256(workbook.read_bytes()).hexdigest(),
        "parts": parts,
    }
    (destination / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    args = parser.parse_args()
    result = import_layout(args.workbook, ROOT / "resources" / "evaluation-template")
    print(f"Original-Layout gespeichert: {len(result['parts'])} Bestandteile.")
