import pypdfium2

from app.adapters.outbound.reporting.chat_answer_pdf import chat_answer_pdf


def pdf_text(data):
    with pypdfium2.PdfDocument(data) as document:
        pages = []
        for page in document:
            text = page.get_textpage()
            try:
                pages.append(text.get_text_range())
            finally:
                text.close()
                page.close()
        return pages


def test_pdf_long_answer_paginates_without_losing_end():
    message = {
        "status": "completed",
        "question": "Frage",
        "answer": "\n\n".join(
            f"Abschnitt {i}: genügend langer Text zur Prüfung." for i in range(160)
        ),
        "citations": [],
    }
    pages = pdf_text(chat_answer_pdf("Projekt", 1, message))
    assert len(pages) > 1
    assert "Abschnitt 0:" in pages[0]
    assert "Abschnitt 159:" in pages[-1]


def test_markdown_table_spans_pages_and_retains_all_cells():
    rows = [
        f"| Anforderung {i} | **Nicht erfüllt** | {'Langer Nachweis. ' * 35} Ende {i} |"
        for i in range(24)
    ]
    answer = "\n".join(["## Liste", "| Anforderung | Status | Frage |", "|---|---|---|", *rows])
    pages = pdf_text(
        chat_answer_pdf(
            "Projekt",
            1,
            {
                "status": "completed",
                "question": "Frage",
                "answer": answer,
                "citations": [],
            },
        )
    )
    text = "\n".join(pages)
    assert len(pages) > 2
    assert (
        sum("Anforderung" in page and "Status" in page and "Frage" in page for page in pages) >= 2
    )
    for i in range(24):
        assert f"Anforderung {i}" in text
        assert f"Ende {i}" in text
    assert "**Nicht erfüllt**" not in text
    assert "Nicht erfüllt" in text


def test_markdown_lists_escape_html_and_wide_tables_keep_all_columns():
    answer = (
        "### Ergebnis\n- **Wichtig**: <Prüfung>\n1. Zweiter Punkt\n\n"
        "| A | B | C | D | E |\n|---|---|---|---|---|\n| 1 | 2 | 3 | 4 | 5 |"
    )
    text = "\n".join(
        pdf_text(
            chat_answer_pdf(
                "Projekt",
                1,
                {
                    "status": "completed",
                    "question": "Frage",
                    "answer": answer,
                    "citations": [],
                },
            )
        )
    )
    assert "Ergebnis" in text and "###" not in text
    assert "Wichtig: <Prüfung>" in text
    assert "Zweiter Punkt" in text
    assert "E: 5" in text


def test_symbols_missing_from_the_font_never_block_the_export():
    message = {
        "status": "completed",
        "question": "Erfüllt? 🚀",
        "answer": "✅ Nordwerk\n\n❌ Vektor\n\n⚠️ **Taktzeit 🔴**",
        "citations": [{"label": "Angebot 🟢", "quote": "Maß 20\u202fmm, Pru\u0308fung"}],
    }
    text = "\n".join(pdf_text(chat_answer_pdf("Projekt", 1, message)))
    assert "Nordwerk" in text and "Vektor" in text
    assert "[Nein] Vektor" in text
    assert "Taktzeit [Rot]" in text
    assert "Angebot [Grün]" in text
    assert "Maß 20" in text and "Prüfung" in text
