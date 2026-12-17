"""PDF pages fall into paragraphs, lists and tables without losing a character."""

import random
from itertools import pairwise

import pytest

from app.domain.page_blocks import page_blocks


def texts(page):
    blocks = page_blocks(page)
    assert "".join(page[b.start : b.end] for b in blocks) == page
    assert all(page[b.start : b.end].strip() for b in blocks) or not page.strip()
    return [page[b.start : b.end].strip() for b in blocks]


def test_paragraphs_keep_their_heading_and_stay_separate():
    page = (
        "# 3 Technik\n\n## 3.1 Antrieb\n\nDer Antrieb muss elektrisch sein.\n\n"
        "Die Taktzeit beträgt\nmaximal 28 s.\n\n## 3.2 Schutz\nEin Schutzzaun ist vorzusehen.\n"
    )
    assert texts(page) == [
        "# 3 Technik\n\n## 3.1 Antrieb\n\nDer Antrieb muss elektrisch sein.",
        "Die Taktzeit beträgt\nmaximal 28 s.",
        "## 3.2 Schutz\nEin Schutzzaun ist vorzusehen.",
    ]


@pytest.mark.parametrize("gap", ["\n", "\n\n"])
def test_a_list_stays_with_its_introduction(gap):
    page = f"Zum Lieferumfang gehören:\n\n- Montage{gap}- Schulung{gap}- Abnahme\n\nPreise netto."
    assert len(texts(page)) == 2
    assert texts(page)[0].startswith("Zum Lieferumfang") and "Abnahme" in texts(page)[0]


def test_a_long_list_is_divided_between_items_only():
    items = [f"- Punkt {i}: " + "Beschreibung " * 12 for i in range(30)]
    parts = texts("Umfang:\n" + "\n".join(items))
    assert 1 < len(parts) < len(items)
    assert all(part.startswith(("Umfang:", "- Punkt")) for part in parts)


def test_numbered_clauses_are_separate_paragraphs():
    page = "3.2.1 Die Anlage muss leise sein.\n\n3.2.2 Die Anlage muss sicher sein."
    assert len(texts(page)) == 2


def test_tables_stay_whole_even_with_blank_lines_in_html():
    markdown = "| Merkmal | Wert |\n| --- | --- |\n| Takt | 28 s |\n| Druck | 6 bar |"
    html = "<table>\n<tr><td>Takt</td></tr>\n\n<tr><td><table><tr><td>28 s</td></tr></table></td></tr>\n</table>"
    page = f"Davor.\n{markdown}\nDanach.\n\n{html}\nEnde."
    assert texts(page) == ["Davor.", markdown, "Danach.", html, "Ende."]
    assert [b.kind for b in page_blocks(page)] == ["text", "table", "text", "table", "text"]


def test_an_unclosed_html_table_loses_nothing():
    assert len(texts("Davor.\n\n<table><tr><td>A</td>\n\n</tr>\n\nEnde")) == 2


def test_a_visual_description_is_one_marked_block():
    page = (
        "Text.\n\n## Visuelle Beschreibung\n\nLinks steht ein Roboter.\n\nRechts ein Band.\n\n"
        "### Maße\n\nBreite 400 mm.\n\n## 4 Weiteres\n\nDie Farbe ist RAL 7035."
    )
    blocks = page_blocks(page)
    assert [b.kind for b in blocks] == ["text", "visual", "text"]
    assert "Breite 400 mm" in page[blocks[1].start : blocks[1].end]


@pytest.mark.parametrize("page", ["", "   \n\n", "Ein Satz", "\n\n# Nur Überschrift\n"])
def test_small_pages_stay_one_block(page):
    assert len(page_blocks(page)) == 1
    texts(page)


def test_a_bold_line_is_a_heading_too():
    page = "**3.2 Schutz**\n\nEin Zaun ist nötig.\n\n**Visuelle Beschreibung:**\n\nA\n\nB\n\n**4 Rest**\n\nC"
    assert len(texts(page)) == 3
    assert [b.kind for b in page_blocks(page)] == ["text", "visual", "text"]


def test_any_mixture_of_lines_covers_the_page_exactly_once():
    lines = [
        "# A",
        "Text",
        "",
        "- eins",
        "  - zwei",
        "| a | b |",
        "|---|---|",
        "<table>",
        "</table>",
    ]
    lines += [
        "## Visuelle Beschreibung",
        "Liste:",
        "**Fett**",
        "1. Punkt " + "x" * 900,
        "\t",
        "\u2028",
    ]
    generator = random.Random(1)
    for _ in range(3000):
        page = "\n".join(generator.choices(lines, k=generator.randint(1, 14)))
        blocks = page_blocks(page)
        assert blocks[0].start == 0 and blocks[-1].end == len(page)
        assert all(a.end == b.start for a, b in pairwise(blocks))
        assert all(page[b.start : b.end].strip() for b in blocks) or not page.strip()
