"""Export one completed chat answer with its question and sources."""

import os
import re
import threading
import unicodedata
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import reportlab
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

_FONT_NAME = "MAEChatUnicode"
_BOLD_FONT_NAME = "MAEChatUnicodeBold"
_FONT_LOCK = threading.Lock()
# Status symbols common in model answers; few text fonts contain them.
_SYMBOLS = {
    "✅": "[Ja]",
    "✔": "[Ja]",
    "✓": "[Ja]",
    "☑": "[Ja]",
    "❌": "[Nein]",
    "✘": "[Nein]",
    "✗": "[Nein]",
    "✖": "[Nein]",
    "⚠": "[Achtung]",
    "🟢": "[Grün]",
    "🟡": "[Gelb]",
    "🟠": "[Orange]",
    "🔴": "[Rot]",
    "→": "->",
    "≥": ">=",
    "≤": "<=",
    "\u2011": "-",
    "\u2009": " ",
    "\u202f": " ",
}
# Variation selectors and joiners only change how the previous symbol looks.
_INVISIBLE = {"\ufe0e", "\ufe0f", "\u200b", "\u200d"}


def _font():
    with _FONT_LOCK:
        if _FONT_NAME in pdfmetrics.getRegisteredFontNames():
            return pdfmetrics.getFont(_FONT_NAME)
        candidates = [
            (
                Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf",
                Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arialbd.ttf",
            ),
            (
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            ),
            (
                Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
                Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"),
            ),
            (
                Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
                Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
            ),
            # Ships with reportlab; covers German when the system has none of the above.
            (
                Path(reportlab.__file__).resolve().parent / "fonts" / "Vera.ttf",
                Path(reportlab.__file__).resolve().parent / "fonts" / "VeraBd.ttf",
            ),
        ]
        for regular, bold in candidates:
            if regular.is_file():
                font = TTFont(_FONT_NAME, str(regular))
                pdfmetrics.registerFont(font)
                pdfmetrics.registerFont(
                    TTFont(_BOLD_FONT_NAME, str(bold if bold.is_file() else regular))
                )
                pdfmetrics.registerFontFamily(
                    _FONT_NAME,
                    normal=_FONT_NAME,
                    bold=_BOLD_FONT_NAME,
                    italic=_FONT_NAME,
                    boldItalic=_BOLD_FONT_NAME,
                )
                return font
        raise ValueError("Für den PDF-Export wurde keine geeignete Unicode-Schrift gefunden.")


def _printable(text, *fonts):
    """Replace what the fonts cannot draw, so one symbol never blocks the export."""
    return "".join(
        char
        if char in "\n\r\t" or all(ord(char) in font for font in fonts)
        else ""
        if char in _INVISIBLE
        else _SYMBOLS.get(char, "?")
        for char in unicodedata.normalize("NFC", text)
    )


def _inline(text):
    parts = re.split(r"(\*\*[^*\n]+\*\*|`[^`\n]+`)", text)
    return "".join(
        f"<b>{escape(part[2:-2])}</b>"
        if part.startswith("**") and part.endswith("**") and len(part) > 4
        else escape(part[1:-1])
        if part.startswith("`") and part.endswith("`") and len(part) > 2
        else escape(part)
        for part in parts
    )


def _paragraphs(text, style):
    return [
        Paragraph("<br/>".join(_inline(line) for line in block.split("\n")), style)
        for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n"))
        if block.strip()
    ]


_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_HEADING = re.compile(r"^\s*(#{1,6})\s+(.*)$")


def _cells(line):
    return [cell.strip() for cell in line.strip().removeprefix("|").removesuffix("|").split("|")]


def _table(header, rows, width, styles):
    columns = max(len(header), *(len(row) for row in rows), 1)
    # Stacked records remain readable when many narrow table columns would not.
    if columns > 4:
        result = []
        for row in rows:
            for index in range(columns):
                label = header[index] if index < len(header) else f"Spalte {index + 1}"
                value = row[index] if index < len(row) else ""
                result.append(
                    Paragraph(f"<b>{_inline(label)}</b>: {_inline(value)}", styles["cell"])
                )
            result.append(Spacer(1, 3 * mm))
        return result
    all_rows = [header, *rows]
    data = [
        [
            Paragraph(_inline(row[i]) if i < len(row) and row[i] else " ", styles["cell"])
            for i in range(columns)
        ]
        for row in all_rows
    ]
    weights = [
        max(1, min(70, max(len(row[i]) if i < len(row) else 0 for row in all_rows)))
        for i in range(columns)
    ]
    total = sum(weights)
    # Give every column enough space even when one cell is very long.
    widths = [width * (0.18 / columns + 0.82 * weight / total) for weight in weights]
    table = LongTable(
        data, colWidths=widths, repeatRows=1, splitByRow=1, splitInRow=1, hAlign="LEFT"
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e5edf5")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f7f9fb")]),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#c8d3df")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return [table, Spacer(1, 4 * mm)]


def _markdown(text, styles, width):
    lines = text.replace("\r\n", "\n").split("\n")
    result = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if line.strip().startswith("```"):
            index += 1
            code = []
            while index < len(lines) and not lines[index].strip().startswith("```"):
                code.append(lines[index])
                index += 1
            if index < len(lines):
                index += 1
            result.extend(_paragraphs("\n".join(code), styles["code"]))
            continue
        heading = _HEADING.match(line)
        if heading:
            result.append(Paragraph(_inline(heading.group(2)), styles["subheading"]))
            index += 1
            continue
        if (
            _TABLE_ROW.match(line)
            and index + 1 < len(lines)
            and _TABLE_SEPARATOR.match(lines[index + 1])
        ):
            header = _cells(line)
            rows = []
            index += 2
            while index < len(lines) and _TABLE_ROW.match(lines[index]):
                rows.append(_cells(lines[index]))
                index += 1
            result.extend(_table(header, rows, width, styles))
            continue
        if _LIST_ITEM.match(line):
            marker = _LIST_ITEM.match(line)
            assert marker is not None
            label = marker.group().strip()
            label = "•" if label in ("-", "*", "•") else label
            item = line[marker.end() :]
            index += 1
            while (
                index < len(lines)
                and lines[index].strip()
                and lines[index][0].isspace()
                and not _LIST_ITEM.match(lines[index])
            ):
                item += " " + lines[index].strip()
                index += 1
            result.append(Paragraph(f"{escape(label)}  {_inline(item)}", styles["list"]))
            continue
        if re.match(r"^\s*>\s?", line):
            quote = []
            while index < len(lines) and re.match(r"^\s*>\s?", lines[index]):
                quote.append(re.sub(r"^\s*>\s?", "", lines[index]))
                index += 1
            result.extend(_paragraphs("\n".join(quote), styles["quote"]))
            continue
        paragraph = [line]
        index += 1
        while index < len(lines) and lines[index].strip():
            current = lines[index]
            if (
                _HEADING.match(current)
                or _LIST_ITEM.match(current)
                or current.strip().startswith(("```", ">"))
                or (
                    _TABLE_ROW.match(current)
                    and index + 1 < len(lines)
                    and _TABLE_SEPARATOR.match(lines[index + 1])
                )
            ):
                break
            paragraph.append(current)
            index += 1
        result.extend(_paragraphs("\n".join(paragraph), styles["body"]))
    return result


def _footer(canvas, document):
    canvas.saveState()
    canvas.setFont(_FONT_NAME, 8)
    canvas.setFillColor(colors.HexColor("#64748b"))
    canvas.drawString(document.leftMargin, 11 * mm, "MAE · Analyse-Chat")
    canvas.drawRightString(A4[0] - document.rightMargin, 11 * mm, f"Seite {document.page}")
    canvas.restoreState()


def chat_answer_pdf(project_name, revision, message):
    if message.get("status") != "completed" or not message.get("answer"):
        raise ValueError("Nur abgeschlossene Chatantworten können als PDF exportiert werden.")
    available = _font().face.charWidths
    bold_available = pdfmetrics.getFont(_BOLD_FONT_NAME).face.charWidths

    def printable(value):
        return _printable(str(value or ""), available, bold_available)

    project_name = printable(project_name)
    model = printable(message.get("model"))
    body = ParagraphStyle(
        "body",
        fontName=_FONT_NAME,
        fontSize=10,
        leading=15,
        alignment=TA_LEFT,
        spaceAfter=8,
        splitLongWords=True,
    )
    heading = ParagraphStyle(
        "heading",
        parent=body,
        fontSize=13,
        leading=18,
        textColor=colors.HexColor("#174a74"),
        spaceBefore=10,
        spaceAfter=5,
    )
    small = ParagraphStyle("small", parent=body, fontSize=9, leading=13)
    styles = {
        "body": body,
        "subheading": ParagraphStyle(
            "subheading",
            parent=heading,
            fontName=_BOLD_FONT_NAME,
            fontSize=11,
            leading=15,
            keepWithNext=True,
        ),
        "cell": ParagraphStyle("cell", parent=body, fontSize=8.5, leading=12, spaceAfter=0),
        "list": ParagraphStyle(
            "list", parent=body, leftIndent=12, firstLineIndent=-10, spaceAfter=4
        ),
        "quote": ParagraphStyle(
            "quote", parent=body, leftIndent=12, textColor=colors.HexColor("#526477")
        ),
        "code": ParagraphStyle("code", parent=small, backColor=colors.HexColor("#f1f5f9")),
    }
    story = [
        Paragraph("MAE Analyse-Chat", heading),
        Paragraph(escape(f"{project_name} · Prüfversion {revision}"), small),
        Paragraph(escape(f"Modell: {model}"), small),
        Paragraph("Frage", heading),
        *_paragraphs(printable(message["question"]), body),
        Paragraph("Antwort", heading),
        *_markdown(printable(message["answer"]), styles, A4[0] - 40 * mm),
    ]
    changes = message.get("changes", [])
    if changes:
        story.append(Paragraph("Gespeicherte Änderungen", heading))
        for change in changes:
            description = change.get("summary", "")
            if change.get("title"):
                description += " · " + change["title"]
            story.extend(_paragraphs(printable(description), body))
    citations = message.get("citations", [])
    if citations:
        story.append(Paragraph("Quellen", heading))
        for index, citation in enumerate(citations, 1):
            story.extend(_paragraphs(f"[{index}] {printable(citation.get('label'))}", body))
            if citation.get("quote"):
                story.extend(_paragraphs(printable(citation["quote"]), small))
            story.append(Spacer(1, 2 * mm))
    output = BytesIO()
    SimpleDocTemplate(
        output,
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title="MAE Analyse-Chat",
    ).build(story, onFirstPage=_footer, onLaterPages=_footer)
    return output.getvalue()
