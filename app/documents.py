import csv
import hashlib
import io
import re
import unicodedata
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from openpyxl import load_workbook
from openpyxl.utils import range_boundaries

from .models import Document, Requirement, Section

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TEXT_CHARS = 5_000_000
MAX_REQUIREMENTS = 250
MAX_NAME_LENGTH = 180


def clean_name(name: str) -> str:
    base = Path(name.replace("\\", "/")).name or "Dokument"
    if len(base) <= MAX_NAME_LENGTH:
        return base
    # Shorten the stem, never the file type: readers and resume logic depend on it.
    suffix = Path(base).suffix
    if not suffix or len(suffix) > 16:
        return base[:MAX_NAME_LENGTH]
    return base[: MAX_NAME_LENGTH - len(suffix)] + suffix


_EXCEL_ESCAPE = re.compile(r"_x(00[01][0-9A-Fa-f])_")  # Excel's escape for C0 characters
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0e-\x1f]")


def clean_cell_text(value: str, *, excel: bool = False) -> str:
    """Catalog text without characters that XML/Excel cannot store.

    Excel stores control characters as _xHHHH_; vertical tab (Word line break)
    and form feed become line breaks, other C0 control characters a space.
    """
    if excel:
        value = _EXCEL_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), value)
    value = value.replace("\x0b", "\n").replace("\x0c", "\n")
    return _CONTROL_CHARACTERS.sub(" ", value)


def _merged_ranges(data: bytes, worksheet_path: str) -> list[str]:
    with (
        zipfile.ZipFile(io.BytesIO(data)) as archive,
        archive.open(worksheet_path.lstrip("/")) as source,
    ):
        ranges = []
        for _, node in ET.iterparse(source):
            if node.tag.rsplit("}", 1)[-1] == "mergeCell" and node.get("ref"):
                ranges.append(node.get("ref"))
            node.clear()
        return ranges


def _fill_merged_cells(rows, merges, header_row, columns, sheet_name, warnings):
    """Rows inside a vertically merged block repeat that block's visible top value.

    Identifiers are unique per row: a merged ID cell is not copied (that would turn a
    previously importable catalogue into a duplicate-ID error); such rows keep the
    generated ID as before.
    """
    mapped = {column for key, column in columns.items() if key != "id"}
    blank = {i for i, row in enumerate(rows) if not any(str(v or "").strip() for v in row)}
    for reference in merges:
        min_col, min_row, max_col, max_row = range_boundaries(reference)
        top = min_row - 1
        if max_row == min_row or top <= header_row or top >= len(rows):
            continue
        filled = False
        for column in sorted(c for c in mapped if min_col - 1 <= c <= max_col - 1):
            value = rows[top][column] if column < len(rows[top]) else None
            if value is None:
                continue
            for index in range(top + 1, min(max_row, len(rows))):
                if index in blank:
                    continue
                row = rows[index]
                row.extend([None] * (column + 1 - len(row)))
                row[column] = value
                filled = True
        if filled:
            warnings.append(
                f"Verbundene Zellen {sheet_name}!{reference}: Der sichtbare Wert wurde für "
                "jede enthaltene Anforderungszeile übernommen."
            )


def text_decode(content: bytes) -> str:
    encoding = "utf-16" if content[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        return content.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ValueError("Bitte Text- und CSV-Dateien als UTF-8 speichern.") from exc


def make_doc(name: str, data: bytes, kind: str, sections: list[Section], warnings=None):
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("Jede Datei muss Inhalt haben und darf höchstens 50 MB groß sein.")
    return Document(
        id=hashlib.sha256((kind + name).encode() + data).hexdigest()[:20],
        name=clean_name(name),
        kind=kind,
        sections=sections,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        warnings=warnings or [],
    )


def normalize_header(value) -> str:
    value = unicodedata.normalize("NFKD", str(value or "").lower())
    return re.sub(r"[^a-z0-9]", "", value)


ALIASES = {
    "id": {"id", "anforderungsid", "reqid", "requirementid", "nummer", "nr"},
    "text": {"anforderung", "beschreibung", "anforderungstext", "requirement", "text"},
    "title": {"titel", "bezeichnung", "kurzbeschreibung", "title"},
    "category": {"kategorie", "kapitel", "bereich", "category"},
    "priority": {
        "prioritat",
        "prioritaet",
        "prioritatmusskann",
        "prioritatmusssoll",
        "prio",
        "priority",
    },
}


def find_header(rows):
    for index, row in enumerate(rows[:30]):
        columns = {}
        for column, value in enumerate(row):
            for key, aliases in ALIASES.items():
                if normalize_header(value) in aliases:
                    if key in columns:
                        raise ValueError(
                            f"Die Spalte {key} ist im Tabellenkopf mehrfach vorhanden."
                        )
                    columns[key] = column
        if "text" in columns:
            return index, columns
    return None


def read_catalog(name: str, data: bytes) -> tuple[Document, list[Requirement]]:
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Der Anforderungskatalog darf höchstens 50 MB groß sein.")
    suffix = Path(name).suffix.lower()
    sheets = []
    warnings = []
    if suffix == ".xlsx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if (
                    len(archive.infolist()) > 2000
                    or sum(i.file_size for i in archive.infolist()) > 50 * 1024 * 1024
                ):
                    raise ValueError("Die entpackte Excel-Datei ist für den Prototyp zu groß.")
            book = load_workbook(
                io.BytesIO(data), read_only=True, data_only=False, keep_links=False
            )
            for sheet in book.worksheets:
                if sheet.sheet_state != "visible":
                    warnings.append(f"Ausgeblendetes Tabellenblatt nicht importiert: {sheet.title}")
                    continue
                if sheet.max_row and sheet.max_row > 5000:
                    raise ValueError(
                        "Bitte einen Anforderungskatalog mit höchstens 5.000 Tabellenzeilen verwenden."
                    )
                if sheet.max_column and sheet.max_column > 100:
                    raise ValueError("Bitte den Katalog auf höchstens 100 Spalten begrenzen.")
                rows = []
                for row in sheet.iter_rows():
                    values = []
                    for cell in row:
                        if cell.data_type == "f":
                            raise ValueError(
                                f"Formel in {sheet.title}!{cell.coordinate}: Bitte vor dem Import in einen festen Wert umwandeln."
                            )
                        value = cell.value
                        values.append(
                            clean_cell_text(value, excel=True) if isinstance(value, str) else value
                        )
                    rows.append(values)
                if find_header(rows):
                    merges = _merged_ranges(data, sheet._worksheet_path)
                    sheets.append((sheet.title, rows, merges))
            book.close()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(
                "Die XLSX-Datei konnte nicht gelesen werden. Bitte eine gültige, unverschlüsselte Excel-Datei verwenden."
            ) from exc
    elif suffix == ".csv":
        content = text_decode(data)
        try:
            dialect = csv.Sniffer().sniff(content[:10000], delimiters=";,\t")
        except csv.Error:
            dialect = csv.excel
        rows = [
            [clean_cell_text(value) for value in row]
            for row in csv.reader(io.StringIO(content), dialect)
        ]
        sheets.append(("CSV", rows, []))
    else:
        raise ValueError("Für den Anforderungskatalog werden XLSX und CSV unterstützt.")
    if len(sheets) != 1:
        raise ValueError(
            "Bitte genau ein sichtbares Anforderungsblatt mit der Spalte 'Anforderung' oder 'Beschreibung' bereitstellen. Die Excel-Vorlage zeigt das Format."
        )
    sheet_name, rows, merges = sheets[0]
    header = find_header(rows)
    if not header:
        raise ValueError("Die Spalte 'Anforderung' oder 'Beschreibung' fehlt.")
    header_row, columns = header
    _fill_merged_cells(rows, merges, header_row, columns, sheet_name, warnings)
    requirements = []
    seen = set()
    for index, row in enumerate(rows[header_row + 1 :], start=header_row + 2):
        if not any(str(v or "").strip() for v in row):
            continue

        def value(key, default="", row=row):
            column = columns.get(key)
            return str(
                row[column]
                if column is not None and column < len(row) and row[column] is not None
                else default
            ).strip()

        description = value("text")
        if not description:
            raise ValueError(
                f"{sheet_name}, Zeile {index}: Eine befüllte Zeile enthält keinen Anforderungstext."
            )
        req_id = value("id") or f"REQ-{len(requirements) + 1:03}"
        if req_id.casefold() in seen:
            raise ValueError(f"Doppelte Anforderungs-ID '{req_id}' in Zeile {index}.")
        seen.add(req_id.casefold())
        if len(description) > 10000 or len(req_id) > 120:
            raise ValueError(f"Zeile {index}: Anforderungstext oder ID ist zu lang.")
        requirements.append(
            Requirement(
                id=req_id,
                text=description,
                title=value("title") or description[:85],
                category=value("category") or "Allgemein",
                priority=value("priority") or "Muss",
                source=f"{sheet_name}!Zeile {index}",
            )
        )
    if not 1 <= len(requirements) <= MAX_REQUIREMENTS:
        raise ValueError(f"Bitte 1 bis {MAX_REQUIREMENTS} Anforderungen bereitstellen.")
    sections = [
        Section(id=f"r{i + 1}", label=r.source, text=f"{r.id} · {r.title}\n{r.text}")
        for i, r in enumerate(requirements)
    ]
    return make_doc(name, data, "catalog", sections, warnings), requirements


def read_docx(data: bytes) -> list[Section]:
    from .word_reader import read_word

    return read_word(data)[0]


def read_document(
    name: str, data: bytes, kind: str, reader="copilot_vision", root=None
) -> Document:
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("Jede Datei muss Inhalt haben und darf höchstens 50 MB groß sein.")
    suffix = Path(name).suffix.lower()
    sections = []
    warnings = []
    if suffix == ".pdf":
        from .pdf_assets import prepare_pdf
        from .store import DATA_DIR

        return prepare_pdf(name, data, kind, reader, root if root is not None else DATA_DIR)
    elif suffix in (".md", ".txt"):
        text = text_decode(data)
        blocks = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        sections = [
            Section(id=f"s{i + 1}", label=f"Abschnitt {i + 1}", text=t)
            for i, t in enumerate(blocks)
        ]
    elif suffix == ".docx":
        from .word_reader import WORD_IMPORT_VERSION, read_word

        sections, images, unprocessed = read_word(data)
        if not any(s.text.strip() for s in sections) and not images and not unprocessed:
            raise ValueError("Das Dokument enthält keinen auswertbaren Text.")
        if sum(len(s.text) for s in sections) > MAX_TEXT_CHARS:
            raise ValueError("Das Dokument enthält zu viel Text (höchstens 5 Millionen Zeichen).")
        document = make_doc(name, data, kind, sections)
        document.importer_version = WORD_IMPORT_VERSION
        # Formatting definitions are a document dictionary, not repeated hundreds
        # of times in the model input. Paragraphs retain explicit dictionary IDs.
        document.structure_metadata = {"styles": {}, "numbering": {}}
        for section in sections:
            for block in section.blocks:
                for field, catalog, references in (
                    ("style_definitions", "styles", "style_ids"),
                    ("numbering_definitions", "numbering", "numbering_ids"),
                ):
                    definitions = block.pop(field, {})
                    if definitions:
                        block[references] = list(definitions)
                        document.structure_metadata[catalog].update(definitions)
        document.images = images
        document.unprocessed_objects = unprocessed
        document.read_complete = not images and not unprocessed
        document.warnings = list(
            dict.fromkeys(
                [i.reason for i in images if i.reason] + [u["reason"] for u in unprocessed]
            )
        )
        return document
    elif suffix == ".doc":
        raise ValueError("Bitte ältere Word-Dateien (.doc) zuerst als .docx speichern.")
    else:
        raise ValueError(
            "Für Lastenheft und Angebote werden PDF, TXT, Markdown (.md) "
            "und Word (.docx) unterstützt."
        )
    if not sections or not any(s.text.strip() for s in sections):
        raise ValueError("Das Dokument enthält keinen auswertbaren Text.")
    if sum(len(s.text) for s in sections) > MAX_TEXT_CHARS:
        raise ValueError("Das Dokument enthält zu viel Text (höchstens 5 Millionen Zeichen).")
    return make_doc(name, data, kind, sections, warnings)
