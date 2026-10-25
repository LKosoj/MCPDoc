from __future__ import annotations

import re
from dataclasses import dataclass
from math import ceil
from typing import Literal, Optional


PAGE_RE = re.compile(r"(?m)^#{1,3}\s*Page\s+(\d+)\s*$")
SYNTHETIC_PAGE_HEADING_RE = re.compile(r"(?m)^#{1,6}[ \t]*Page[ \t]+\d+[ \t]*\r?\n?")
HEADING_RE = re.compile(r"^#{1,6}\s+")
TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
REPEAT_TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]+|\*\)|\)\s*\)")
REPEAT_WORD_BOUNDARY = r"A-Za-zА-Яа-яЁё0-9"
REPEAT_SEPARATOR_RE = r"[\s,;:.!?\-–—]+"
MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
HTML_IMAGE_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
MARKER_ONLY_RE = re.compile(r"^\s*(?:\*\)|\)\s*\))\s*$")
PAREN_NOISE_RUN_RE = re.compile(
    r"(?<!\S)(?:(?:\)\.|\)\*|\)\)|\))(?:[ \t]+|\r?\n[ \t]*)?){10,}(?!\S)"
)


@dataclass(frozen=True)
class MarkdownChoice:
    markdown: Optional[str]
    source: str
    scores: dict[str, float]


@dataclass(frozen=True)
class MarkdownAcceptance:
    accepted: bool
    reason: str
    score: float


@dataclass(frozen=True)
class RepetitionIssue:
    ngram: tuple[str, ...]
    repeats: int


def _repeat_tokens(markdown: str) -> list[str]:
    tokens = []
    for match in REPEAT_TOKEN_RE.finditer(markdown.lower()):
        token = re.sub(r"\s+", "", match.group(0))
        if token == "))":
            token = "*)"
        tokens.append(token)
    return tokens


def _repetition_threshold(ngram_size: int) -> int:
    if ngram_size == 1:
        return 8
    if ngram_size <= 3:
        return 4
    return 3


def _repetition_issues(markdown: Optional[str]) -> list[RepetitionIssue]:
    if not markdown:
        return []

    tokens = _repeat_tokens(_quality_text(markdown))
    issues: list[RepetitionIssue] = []
    for ngram_size in range(1, 9):
        threshold = _repetition_threshold(ngram_size)
        index = 0
        while index + ngram_size <= len(tokens):
            ngram = tuple(tokens[index:index + ngram_size])
            repeats = 1
            next_index = index + ngram_size
            while (
                next_index + ngram_size <= len(tokens)
                and tuple(tokens[next_index:next_index + ngram_size]) == ngram
            ):
                repeats += 1
                next_index += ngram_size
            if repeats >= threshold:
                issues.append(RepetitionIssue(ngram=ngram, repeats=repeats))
                index = next_index
            else:
                index += 1
    return issues


def _max_repeats_for_ngram(markdown: Optional[str], ngram: tuple[str, ...]) -> int:
    if not markdown or not ngram:
        return 0

    tokens = _repeat_tokens(_quality_text(markdown))
    ngram_size = len(ngram)
    best = 0
    index = 0
    while index + ngram_size <= len(tokens):
        if tuple(tokens[index:index + ngram_size]) != ngram:
            index += 1
            continue
        repeats = 1
        next_index = index + ngram_size
        while (
            next_index + ngram_size <= len(tokens)
            and tuple(tokens[next_index:next_index + ngram_size]) == ngram
        ):
            repeats += 1
            next_index += ngram_size
        best = max(best, repeats)
        index = next_index
    return best


def _has_unconfirmed_repetition(candidate: Optional[str], reference: Optional[str]) -> bool:
    for issue in _repetition_issues(candidate):
        threshold = _repetition_threshold(len(issue.ngram))
        if _max_repeats_for_ngram(reference, issue.ngram) < threshold:
            return True
    return False


def _collapse_repeated_markers(text: str) -> str:
    text = PAREN_NOISE_RUN_RE.sub("", text)
    text = re.sub(
        r"(?:(?:^|\n)\s*(?:\*\)|\)\s*\))\s*){4,}",
        "\n*)\n",
        text,
    )
    text = re.sub(r"(?:\*\)\s*){4,}", "*)", text)
    return re.sub(r"\n{3,}", "\n\n", text)


def _limit_marker_only_lines(text: str, max_lines: int = 20) -> str:
    marker_lines = 0
    kept = []
    for line in text.splitlines():
        if MARKER_ONLY_RE.match(line):
            marker_lines += 1
            if marker_lines > max_lines:
                continue
        kept.append(line)
    return "\n".join(kept)


def _collapse_repeated_phrase_once(
    text: str,
    phrase_tokens: tuple[str, ...],
    min_repeats: int,
) -> str:
    phrase = REPEAT_SEPARATOR_RE.join(re.escape(token) for token in phrase_tokens)
    pattern = re.compile(
        r"(?i)(?<!["
        + REPEAT_WORD_BOUNDARY
        + r"])(?P<first>"
        + phrase
        + r")(?P<trail>[\s,;:.!?\-–—]*)"
        + r"(?:"
        + phrase
        + r"[\s,;:.!?\-–—]*){"
        + str(max(min_repeats - 1, 1))
        + r",}(?!["
        + REPEAT_WORD_BOUNDARY
        + r"])"
    )

    def replace(match: re.Match[str]) -> str:
        first = match.group("first").strip()
        next_char = text[match.end():match.end() + 1]
        if next_char and re.match(r"[" + REPEAT_WORD_BOUNDARY + r"]", next_char):
            return first + " "
        return first

    return pattern.sub(replace, text)


def _normalize_block_for_repetition(block: str) -> str:
    tokens = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", block.lower())
    return " ".join(tokens)


def _collapse_repeated_block_sequences(text: str) -> str:
    blocks = [block.strip() for block in re.split(r"\n{2,}", text) if block.strip()]
    if len(blocks) < 3:
        return text

    norms = [_normalize_block_for_repetition(block) for block in blocks]
    collapsed: list[str] = []
    index = 0
    while index < len(blocks):
        matched = False
        max_ngram = min(4, (len(blocks) - index) // 2)
        for ngram_size in range(max_ngram, 0, -1):
            sequence = norms[index:index + ngram_size]
            if not all(sequence):
                continue
            block_token_count = sum(len(item.split()) for item in sequence)
            threshold = 4 if block_token_count < 3 else 3
            repeats = 1
            next_index = index + ngram_size
            while (
                next_index + ngram_size <= len(blocks)
                and norms[next_index:next_index + ngram_size] == sequence
            ):
                repeats += 1
                next_index += ngram_size
            if repeats >= threshold:
                collapsed.extend(blocks[index:index + ngram_size])
                index = next_index
                matched = True
                break
        if not matched:
            collapsed.append(blocks[index])
            index += 1

    return "\n\n".join(collapsed)


def collapse_unconfirmed_repetitions(
    markdown: Optional[str],
    reference: Optional[str] = None,
) -> Optional[str]:
    if not markdown:
        return markdown

    cleaned = _collapse_repeated_block_sequences(_collapse_repeated_markers(markdown))
    for _ in range(8):
        before = cleaned
        issues = sorted(
            _repetition_issues(cleaned),
            key=lambda item: (len(item.ngram), -item.repeats),
        )
        for issue in issues:
            threshold = _repetition_threshold(len(issue.ngram))
            if _max_repeats_for_ngram(reference, issue.ngram) >= threshold:
                continue
            cleaned = _collapse_repeated_phrase_once(cleaned, issue.ngram, threshold)
        cleaned = _collapse_repeated_block_sequences(_collapse_repeated_markers(cleaned))
        if cleaned == before:
            break
    return _limit_marker_only_lines(cleaned)


def _quality_text(markdown: Optional[str]) -> str:
    if not markdown:
        return ""

    text = MARKDOWN_IMAGE_RE.sub("", markdown)
    text = HTML_IMAGE_RE.sub("", text)
    return _without_page_heading(text)


def markdown_quality_score(markdown: Optional[str]) -> float:
    if not markdown:
        return 0.0

    text = _quality_text(markdown).strip()
    if not text:
        return 0.0

    chars = len(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    unique_lines = len(set(lines))
    duplicate_ratio = 1.0 - (unique_lines / len(lines)) if lines else 0.0

    cyrillic = len(re.findall(r"[А-Яа-яЁё]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    letters = cyrillic + latin
    letter_ratio = letters / max(chars, 1)

    table_lines = len([line for line in lines if "|" in line])
    headings = len(re.findall(r"(?m)^#{1,6}\s+", text))
    replacement_chars = text.count("�")
    suspicious_runs = len(re.findall(r"(.)\1{8,}", text))
    placeholder_hits = len(re.findall(r"\b(image|placeholder|unknown)\b", text, re.I))
    repetition_issues = _repetition_issues(text)

    score = 0.0
    score += min(chars / 500.0, 40.0)
    score += min(table_lines, 30) * 0.7
    score += min(headings, 40) * 0.25
    score += min(letter_ratio, 0.8) * 10.0
    score -= duplicate_ratio * 8.0
    score -= replacement_chars * 2.0
    score -= suspicious_runs * 2.5
    score -= placeholder_hits * 1.5
    score -= sum(min(issue.repeats, 20) for issue in repetition_issues) * 1.5
    return round(score, 3)


def markdown_acceptance(
    markdown: Optional[str],
    min_score: float,
    expected_pages: Optional[int] = None,
) -> MarkdownAcceptance:
    if not markdown:
        return MarkdownAcceptance(False, "empty", 0.0)

    text = markdown.strip()
    if not text:
        return MarkdownAcceptance(False, "empty", 0.0)

    score = markdown_quality_score(text)
    chars = len(text)
    page_numbers = {int(match.group(1)) for match in PAGE_RE.finditer(text)}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    unique_lines = len(set(lines))
    duplicate_ratio = 1.0 - (unique_lines / len(lines)) if lines else 0.0
    letters = len(re.findall(r"[A-Za-zА-Яа-яЁё]", text))
    letter_ratio = letters / max(chars, 1)
    replacement_chars = text.count("�")
    suspicious_runs = len(re.findall(r"(.)\1{8,}", text))
    placeholder_hits = len(re.findall(r"\b(image|placeholder|unknown)\b", text, re.I))
    repetition_issues = _repetition_issues(text)

    min_chars = 80
    if expected_pages:
        min_chars = min(max(expected_pages * 120, min_chars), 600)

    if chars < min_chars:
        return MarkdownAcceptance(False, f"too_short chars={chars}", score)
    if expected_pages and page_numbers:
        min_page_coverage = expected_pages if expected_pages <= 3 else ceil(expected_pages * 0.7)
        if len(page_numbers) < min_page_coverage:
            return MarkdownAcceptance(
                False,
                f"missing_pages recognized={len(page_numbers)}/{expected_pages}",
                score,
            )
    if repetition_issues:
        issue = max(repetition_issues, key=lambda item: item.repeats)
        phrase = " ".join(issue.ngram)
        return MarkdownAcceptance(
            False,
            f"repetition phrase={phrase!r} repeats={issue.repeats}",
            score,
        )
    if score < min_score:
        return MarkdownAcceptance(False, f"low_score score={score}", score)
    if letter_ratio < 0.2:
        return MarkdownAcceptance(False, f"low_letters ratio={letter_ratio:.3f}", score)
    if len(lines) >= 5 and duplicate_ratio > 0.45:
        return MarkdownAcceptance(
            False,
            f"duplicates ratio={duplicate_ratio:.3f}",
            score,
        )
    if replacement_chars > 5:
        return MarkdownAcceptance(False, f"replacement_chars={replacement_chars}", score)
    if suspicious_runs > 2:
        return MarkdownAcceptance(False, f"suspicious_runs={suspicious_runs}", score)
    if placeholder_hits > 3:
        return MarkdownAcceptance(False, f"placeholders={placeholder_hits}", score)
    return MarkdownAcceptance(True, f"accepted chars={chars}", score)


def _split_pages(markdown: str) -> dict[int, str]:
    matches = list(PAGE_RE.finditer(markdown))
    if not matches:
        return {}

    pages: dict[int, str] = {}
    for index, match in enumerate(matches):
        page_no = int(match.group(1))
        start = match.start()
        end = (
            matches[index + 1].start()
            if index + 1 < len(matches)
            else len(markdown)
        )
        pages[page_no] = markdown[start:end].strip()
    return pages


def strip_synthetic_page_headings(markdown: Optional[str]) -> Optional[str]:
    if not markdown:
        return markdown

    cleaned = SYNTHETIC_PAGE_HEADING_RE.sub("", markdown)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _is_synthetic_page_heading(line: str) -> bool:
    return bool(re.match(r"^#{1,6}\s*Page\s+\d+\s*$", line.strip()))


def _is_table_line(line: str) -> bool:
    stripped = line.strip()
    return "|" in stripped and (
        stripped.startswith("|")
        or stripped.endswith("|")
        or bool(TABLE_SEPARATOR_RE.match(stripped))
    )


def _split_blocks(markdown: str) -> list[str]:
    blocks = re.split(r"\n\s*\n", markdown.strip())
    return [block.strip() for block in blocks if block.strip()]


def _is_structural_block(block: str) -> bool:
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    if not lines:
        return False
    if any(line.startswith("![") or line.lower().startswith("<img") for line in lines):
        return True
    if all(_is_table_line(line) for line in lines):
        return True
    if len(lines) == 1 and HEADING_RE.match(lines[0]) and not _is_synthetic_page_heading(lines[0]):
        return True
    return False


def markdown_structure_score(markdown: Optional[str]) -> float:
    if not markdown:
        return 0.0

    headings = 0
    table_blocks = 0
    images = 0
    list_blocks = 0
    for block in _split_blocks(_without_page_heading(markdown)):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if any(line.startswith("![") or line.lower().startswith("<img") for line in lines):
            images += 1
        if all(_is_table_line(line) for line in lines):
            table_blocks += 1
        if len(lines) == 1 and HEADING_RE.match(lines[0]) and not _is_synthetic_page_heading(lines[0]):
            headings += 1
        if all(re.match(r"^([-*+]\s+|\d+[.)]\s+)", line) for line in lines):
            list_blocks += 1

    score = 0.0
    score += min(headings, 8) * 0.75
    score += min(table_blocks, 6) * 2.5
    score += min(images, 6) * 2.0
    score += min(list_blocks, 8) * 0.5
    return round(score, 3)


def _without_page_heading(markdown: str) -> str:
    lines = [
        line
        for line in markdown.strip().splitlines()
        if not _is_synthetic_page_heading(line)
    ]
    return "\n".join(lines).strip()


def _is_too_sparse_against_reference(
    candidate: Optional[str],
    reference: Optional[str],
) -> bool:
    if not candidate or not reference:
        return False

    candidate_len = len(_quality_text(candidate))
    reference_len = len(_quality_text(reference))
    if reference_len < 500:
        return False
    return candidate_len < 300 and candidate_len < int(reference_len * 0.25)


def _structural_blocks(markdown: str) -> list[str]:
    return [
        block
        for block in _split_blocks(_without_page_heading(markdown))
        if _is_structural_block(block)
    ]


def _text_blocks(markdown: str) -> list[str]:
    return [
        block
        for block in _split_blocks(_without_page_heading(markdown))
        if not _is_structural_block(block)
    ]


def _merge_docling_structure_page(
    page_no: int,
    deepseek_page: str,
    docling_page: str,
) -> tuple[str, str]:
    docling_structure = _structural_blocks(docling_page)
    cleaned_deepseek_page = collapse_unconfirmed_repetitions(
        deepseek_page,
        docling_page,
    ) or deepseek_page
    if not docling_structure:
        return cleaned_deepseek_page, "deepseek"

    deepseek_text = "\n\n".join(_text_blocks(cleaned_deepseek_page)).strip()
    deepseek_text = collapse_unconfirmed_repetitions(deepseek_text, docling_page) or ""
    docling_text = "\n\n".join(_text_blocks(docling_page)).strip()
    text_source = "deepseek"
    text = deepseek_text
    if not text:
        text_source = "docling"
        text = docling_text

    merged_blocks = [f"### Page {page_no}"]
    headings = [
        block
        for block in docling_structure
        if len(block.splitlines()) == 1 and HEADING_RE.match(block)
    ]
    other_structure = [block for block in docling_structure if block not in headings]
    merged_blocks.extend(headings)
    if text:
        merged_blocks.append(text)
    merged_blocks.extend(other_structure)
    return "\n\n".join(merged_blocks), f"docling_structure+{text_source}_text"


def _docling_structure_only_page(page_no: int, docling_page: str) -> Optional[str]:
    docling_structure = _structural_blocks(docling_page)
    if not docling_structure:
        return None
    return "\n\n".join([f"### Page {page_no}", *docling_structure])


def _merge_docling_structure(
    deepseek_md: str,
    docling_md: str,
) -> Optional[MarkdownChoice]:
    if _is_too_sparse_against_reference(deepseek_md, docling_md):
        return None

    deepseek_pages = _split_pages(deepseek_md)
    docling_pages = _split_pages(docling_md)
    common_pages = set(deepseek_pages) & set(docling_pages)
    if not common_pages:
        return None

    cleaned_deepseek_md = collapse_unconfirmed_repetitions(
        deepseek_md,
        docling_md,
    ) or deepseek_md
    scores = {
        "deepseek": markdown_quality_score(cleaned_deepseek_md),
        "docling": markdown_quality_score(docling_md),
    }
    merged = []
    sources = []
    for page_no in sorted(set(deepseek_pages) | set(docling_pages)):
        deepseek_page = deepseek_pages.get(page_no)
        docling_page = docling_pages.get(page_no)
        if deepseek_page and docling_page:
            page_md, source = _merge_docling_structure_page(
                page_no,
                deepseek_page,
                docling_page,
            )
            merged.append(page_md)
            sources.append(f"{page_no}:{source}")
        elif deepseek_page:
            merged.append(collapse_unconfirmed_repetitions(deepseek_page) or deepseek_page)
            sources.append(f"{page_no}:deepseek")
        elif docling_page:
            structure_only = _docling_structure_only_page(page_no, docling_page)
            if structure_only:
                merged.append(structure_only)
                sources.append(f"{page_no}:docling_structure")

    if not merged:
        return None
    merged_markdown = "\n\n".join(merged)
    return MarkdownChoice(
        merged_markdown,
        "best(" + ",".join(sources) + ")",
        scores,
    )


def choose_markdown(
    deepseek_md: Optional[str],
    docling_md: Optional[str],
    mode: Literal["best", "merge", "deepseek", "docling"] = "best",
) -> MarkdownChoice:
    cleaned_deepseek_md = (
        collapse_unconfirmed_repetitions(deepseek_md, docling_md)
        if deepseek_md
        else deepseek_md
    )
    scores = {
        "deepseek": markdown_quality_score(cleaned_deepseek_md),
        "docling": markdown_quality_score(docling_md),
    }

    if mode == "deepseek":
        return MarkdownChoice(cleaned_deepseek_md, "deepseek", scores)
    if mode == "docling":
        return MarkdownChoice(docling_md, "docling", scores)

    if mode == "best" and docling_md and (
        MARKDOWN_IMAGE_RE.search(docling_md)
        or HTML_IMAGE_RE.search(docling_md)
        or any(TABLE_SEPARATOR_RE.match(line) for line in docling_md.splitlines())
    ):
        return MarkdownChoice(docling_md, "docling", scores)

    if mode == "best" and deepseek_md and docling_md:
        structured_choice = _merge_docling_structure(deepseek_md, docling_md)
        if structured_choice is not None:
            return structured_choice

    if mode == "merge" and deepseek_md and docling_md:
        deepseek_pages = _split_pages(deepseek_md)
        docling_pages = _split_pages(docling_md)
        common_pages = set(deepseek_pages) & set(docling_pages)
        if common_pages:
            merged = []
            sources = []
            for page_no in sorted(set(deepseek_pages) | set(docling_pages)):
                deepseek_page = deepseek_pages.get(page_no)
                docling_page = docling_pages.get(page_no)
                source = "deepseek"
                value = collapse_unconfirmed_repetitions(
                    deepseek_page,
                    docling_page,
                )
                if not value and docling_page:
                    value = _docling_structure_only_page(page_no, docling_page)
                    source = "docling_structure"
                if value:
                    merged.append(value)
                    sources.append(f"{page_no}:{source}")
            return MarkdownChoice(
                "\n\n".join(merged),
                "merge(" + ",".join(sources) + ")",
                scores,
            )

    if cleaned_deepseek_md and not _is_too_sparse_against_reference(
        deepseek_md,
        docling_md,
    ):
        return MarkdownChoice(cleaned_deepseek_md, "deepseek", scores)
    return MarkdownChoice(docling_md, "docling", scores)


def markdown_to_plain_text(markdown: str, *, include_images: bool = True) -> str:
    from bs4 import BeautifulSoup
    from markdown_it import MarkdownIt

    parts = []
    for token in MarkdownIt("commonmark").enable("table").parse(strip_synthetic_page_headings(markdown)):
        if token.type == "inline":
            text = "".join(
                "\n" if child.type in ("softbreak", "hardbreak")
                else f"![{child.content}]({child.attrGet('src')})" if child.type == "image" and include_images
                else child.content if child.type in ("text", "code_inline") else ""
                for child in token.children or []
            )
            text = re.sub(r"(?<=\w)-\s*\n\s*(?=[a-zа-яё])", "", text)
            parts.append(" ".join(text.splitlines()))
        elif token.type in ("fence", "code_block"):
            parts.append(token.content.rstrip())
        elif token.type == "html_block":
            html = BeautifulSoup(token.content, "html.parser")
            for image in html.find_all("img", src=True):
                if include_images:
                    image.replace_with(f"![{image.get('alt', '')}]({image['src']})")
                else:
                    image.decompose()
            parts.append(html.get_text(" ", strip=True))
    return "\n\n".join(part for part in parts if part.strip()).strip()
