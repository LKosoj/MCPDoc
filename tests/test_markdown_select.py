from pdf_docx_mcp.markdown_select import (
    choose_markdown,
    collapse_unconfirmed_repetitions,
    markdown_acceptance,
    markdown_quality_score,
    markdown_structure_score,
    strip_synthetic_page_headings,
)


def test_quality_score_penalizes_repeated_garbage():
    good = "# Title\n\nНормальный русский текст с таблицей.\n\n| A | B |\n|---|---|\n| 1 | 2 |"
    bad = "аааааааааааааааааааааааааааааааааааааааа\n�\n�\n"

    assert markdown_quality_score(good) > markdown_quality_score(bad)


def test_choose_markdown_can_merge_by_page():
    deepseek = "### Page 1\nShort\n\n### Page 2\nХороший русский текст на второй странице."
    docling = "### Page 1\nХороший русский текст на первой странице.\n\n### Page 2\nBad"

    choice = choose_markdown(deepseek, docling, mode="merge")

    assert choice.markdown is not None
    assert "первой странице" not in choice.markdown
    assert "Short" in choice.markdown
    assert "второй странице" in choice.markdown
    assert choice.source.startswith("merge(")


def test_best_keeps_docling_visual_structure_in_original_order():
    deepseek = (
        "### Page 1\n\n"
        "Точный распознанный текст страницы с правильными словами."
    )
    docling = (
        "### Page 1\n\n"
        "# Раздел\n\n"
        "Ошибочный тхт.\n\n"
        "| Параметр | Значение |\n"
        "|---|---|\n"
        "| A | 1 |\n\n"
        "![figure](data:image/png;base64,abc)"
    )

    choice = choose_markdown(deepseek, docling, mode="best")

    assert choice.markdown is not None
    assert "# Раздел" in choice.markdown
    assert "| Параметр | Значение |" in choice.markdown
    assert "![figure]" in choice.markdown
    assert choice.markdown == docling
    assert choice.source == "docling"


def test_structure_score_ignores_synthetic_page_headings():
    plain = "## Page 1\n\nРаспознанный текст без структуры."
    structured = (
        "## Page 1\n\n"
        "# Раздел\n\n"
        "| A | B |\n"
        "|---|---|\n"
        "| 1 | 2 |"
    )

    assert markdown_structure_score(plain) == 0.0
    assert markdown_structure_score(structured) >= 2.0


def test_strip_synthetic_page_headings_keeps_real_content():
    markdown = "## Page 1\n\nTitle Page 1 stays in text.\n\n### Page 2\n\nBody"

    assert strip_synthetic_page_headings(markdown) == (
        "Title Page 1 stays in text.\n\nBody"
    )


def test_markdown_acceptance_rejects_too_short_deepseek_result():
    decision = markdown_acceptance(
        "## Page 1\n\nСлишком коротко.",
        min_score=8.0,
        expected_pages=3,
    )

    assert decision.accepted is False
    assert "too_short" in decision.reason


def test_markdown_acceptance_accepts_clean_deepseek_result():
    paragraphs = [
        "Нормально распознанный текст страницы с несколькими разными предложениями.",
        "В нем достаточно букв, нет служебного мусора и повторяющихся циклов.",
        "Такой фрагмент должен проходить базовую проверку качества OCR.",
    ]
    markdown = "\n\n".join(
        f"## Page {page}\n\n" + " ".join(
            f"{paragraph} Номер страницы {page}."
            for paragraph in paragraphs
        )
        for page in range(1, 4)
    )

    decision = markdown_acceptance(markdown, min_score=8.0, expected_pages=3)

    assert decision.accepted is True
    assert decision.score >= 8.0


def test_markdown_acceptance_rejects_partial_page_coverage():
    markdown = "\n\n".join(
        f"## Page {page}\n\n" + ("Нормально распознанный текст страницы. " * 80)
        for page in range(1, 4)
    )

    decision = markdown_acceptance(markdown, min_score=8.0, expected_pages=10)

    assert decision.accepted is False
    assert "missing_pages" in decision.reason


def test_markdown_acceptance_rejects_phrase_loop_inside_paragraph():
    markdown = (
        "## Page 1\n\n"
        "свою среду в качестве почетных членов представителей других профессий "
        + ("в том числе: " * 40)
    )

    decision = markdown_acceptance(markdown, min_score=8.0, expected_pages=1)

    assert decision.accepted is False
    assert "repetition" in decision.reason


def test_best_keeps_deepseek_text_and_collapses_unconfirmed_repetition():
    deepseek = (
        "### Page 1\n\n"
        "свою среду в качестве почетных членов представителей других профессий "
        + ("в том числе: " * 40)
    )
    docling = (
        "### Page 1\n\n"
        "# Раздел\n\n"
        "свою среду в качестве почетных членов представителей других профессий "
        "и сословий, могущих быть частью пользующихся."
    )

    choice = choose_markdown(deepseek, docling, mode="best")

    assert choice.markdown is not None
    assert choice.source.startswith("best(")
    assert "deepseek_text" in choice.source
    assert choice.markdown.count("в том числе") <= 1
    assert "представителей других профессий" in choice.markdown


def test_best_without_page_markers_scores_cleaned_deepseek_before_fallback():
    deepseek = (
        "Точный deepseek текст про представителей других профессий и сословий. "
        * 20
    ) + ("\n*)\n" * 80)
    docling = (
        "# Раздел\n\n"
        "Короткий docling текст с худшим распознаванием."
    )

    assert markdown_quality_score(deepseek) < markdown_quality_score(docling)

    choice = choose_markdown(deepseek, docling, mode="best")

    assert choice.source == "deepseek"
    assert choice.markdown is not None
    assert "Точный deepseek текст" in choice.markdown
    assert choice.markdown.count("*)") == 1


def test_collapse_repetitions_removes_parenthesis_noise_run():
    noise = (
        "). "
        + " ".join("))" for _ in range(40))
        + " "
        + " ".join(")" for _ in range(20))
        + " )*"
    )
    markdown = f"Точный текст до OCR мусора. {noise} Продолжение текста."

    cleaned = collapse_unconfirmed_repetitions(markdown)

    assert cleaned is not None
    assert "Точный текст до OCR мусора." in cleaned
    assert "Продолжение текста." in cleaned
    assert "))" not in cleaned
    assert ")*" not in cleaned


def test_collapse_repetitions_removes_punctuated_token_loop():
    markdown = (
        "Начало текста. "
        + ("digit, al, digit, s, " * 14)
        + "Достигнув следующего абзаца."
    )

    cleaned = collapse_unconfirmed_repetitions(markdown)

    assert cleaned is not None
    assert "Начало текста." in cleaned
    assert "Достигнув следующего абзаца." in cleaned
    assert cleaned.count("digit") <= 2


def test_collapse_repetitions_removes_repeated_block_sequence():
    repeated = [
        "Достигнув",
        "Достигнув, что ever, что",
        "Достигнув, что ever, что",
    ]
    markdown = "\n\n".join(repeated * 5 + ["Финальный нормальный абзац."])

    cleaned = collapse_unconfirmed_repetitions(markdown)

    assert cleaned is not None
    assert cleaned.count("Достигнув, что ever, что") <= 2
    assert "Финальный нормальный абзац." in cleaned


def test_best_without_page_markers_keeps_deepseek_text_over_docling_score():
    deepseek = "Точный deepseek текст. " * 20
    docling = (
        "# Раздел\n\n"
        "Docling текст не должен заменять OCR текст. " * 80
    )

    assert markdown_quality_score(docling) > markdown_quality_score(deepseek)

    choice = choose_markdown(deepseek, docling, mode="best")

    assert choice.source == "deepseek"
    assert choice.markdown is not None
    assert "Точный deepseek текст" in choice.markdown
    assert "Docling текст не должен" not in choice.markdown


def test_best_uses_docling_structure_but_not_docling_text_for_missing_page():
    deepseek = "### Page 1\n\nТочный deepseek текст первой страницы."
    docling = (
        "### Page 1\n\nDocling текст первой страницы.\n\n"
        "### Page 2\n\n# Раздел второй страницы\n\nDocling текст второй страницы."
    )

    choice = choose_markdown(deepseek, docling, mode="best")

    assert choice.markdown is not None
    assert "Точный deepseek текст первой страницы" in choice.markdown
    assert "# Раздел второй страницы" in choice.markdown
    assert "Docling текст первой страницы" not in choice.markdown
    assert "Docling текст второй страницы" not in choice.markdown


def test_quality_score_ignores_embedded_image_payloads():
    image_only_docling = (
        "# Раздел\n\n"
        "![Image](data:image/png;base64," + ("A" * 10000) + ")\n\n"
        "OCR мусор."
    )
    text = " ".join(
        f"Нормальный распознанный текст страницы с разным фрагментом {index}."
        for index in range(20)
    )

    assert markdown_quality_score(text) > markdown_quality_score(image_only_docling)


def test_best_keeps_images_even_with_lower_docling_text_score():
    deepseek = (
        "Точный deepseek текст про представителей других профессий и сословий. "
        * 60
    ) + ("\n*)\n" * 80)
    docling = (
        "# Раздел\n\n"
        "![Image](data:image/png;base64," + ("A" * 20000) + ")\n\n"
        "Короткий docling текст."
    )

    choice = choose_markdown(deepseek, docling, mode="best")

    assert choice.source == "docling"
    assert choice.markdown == docling


def test_merge_keeps_deepseek_page_and_collapses_marker_loop():
    deepseek = (
        "### Page 1\n\n"
        "Точный текст до сноски.\n\n"
        + "\n".join("*)" for _ in range(20))
    )
    docling = "### Page 1\n\nНормальный текст страницы."

    choice = choose_markdown(deepseek, docling, mode="merge")

    assert choice.markdown is not None
    assert "Точный текст до сноски" in choice.markdown
    assert choice.markdown.count("*)") == 1


def test_collapse_repetitions_preserves_reference_confirmed_repetition():
    markdown = "в том числе " * 8
    reference = "в том числе " * 8

    assert collapse_unconfirmed_repetitions(markdown, reference).strip() == markdown.strip()
