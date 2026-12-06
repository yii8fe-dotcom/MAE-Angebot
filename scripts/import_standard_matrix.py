"""One-time, source-faithful conversion of the approved CGP workbook to bundled data."""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from import_evaluation_layout import import_layout

from app.adapters.outbound.documents.matrix_import import create_configuration, import_matrix


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    args = parser.parse_args()
    template = import_matrix(args.workbook.name, args.workbook.read_bytes())
    template.initial_weights.id = "cgp-standard-weights"
    for profile in template.profiles:
        create_configuration(template, profile.id)
    target = ROOT / "resources" / "standard-matrix.json"
    target.write_text(template.model_dump_json(indent=2) + "\n", encoding="utf-8")
    import_layout(args.workbook, ROOT / "resources" / "evaluation-template")
    print(
        f"Standard gespeichert: {len(template.profiles)} Profile, Quelle SHA-256 {template.sha256}"
    )


if __name__ == "__main__":
    main()
