"""Per-paper Q&A service — answers a focused question from a single paper's PDF text.

Uses Haiku by default (cheap, fast for short factual answers). Requires a local PDF
with extractable text; no abstract-only fallback (page citations require real page text).
"""

import json
import logging
import re
from pathlib import Path

from poneglyph.config import settings

logger = logging.getLogger(__name__)

# Headroom for multi-part questions; the prompt keeps ordinary answers short
_MAX_ANSWER_TOKENS = 2048
# Papers up to this many chars are sent whole, so "find every mention" questions see every
# page. Longer ones get the sections most relevant to the question, up to the same size.
_MAX_PAPER_CHARS = 250_000
_TRUNCATED_MARK = "[PDF truncated"

# "Find every mention" questions also get an exact text search over the whole PDF, because
# the model alone skips brief mentions (footnotes, summary bullets) even with every page.
_EXHAUSTIVE_RE = re.compile(
    r"\b(all|every|each|list|where|find|mention\w*|occurrences?|instances?|locations?|places?)\b", re.I
)
_FULL_TEXT_CHARS = 2_000_000
_SNIPPET_RADIUS = 150
_MAX_MATCH_CHARS = 40_000
_PAGE_SPLIT = re.compile(r"^\[Page (\d+)\]$", re.M)

# Quotes in answers are checked against the PDF text; shorter ones are too generic to check.
_QUOTE_RE = re.compile(r'"([^"\n]{12,})"|\u201c([^\u201d\n]{12,})\u201d')
_MIN_QUOTE_WORDS = 3
_UNVERIFIED_MARK = " \u26a0\ufe0f*(quote not found in the PDF)*"


def _squash(text: str) -> str:
    """Lowercase letters and digits only, so quotes match despite PDF spacing, hyphenation or dashes."""
    return re.sub(r"[^0-9a-z]", "", text.lower())


def _flag_unverified_quotes(answer: str, page_text: str) -> tuple[str, int]:
    """Mark each quote in the answer that does not appear in the PDF text. Returns (answer, count).

    A quote with an ellipsis is checked fragment by fragment.
    """
    source = _squash(page_text)
    bad = 0

    def check(m: re.Match) -> str:
        nonlocal bad
        quote = m.group(1) or m.group(2)
        fragments = [f for f in re.split(r"\.\.\.|\u2026|\[[^\]]*\]", quote) if len(f.split()) >= _MIN_QUOTE_WORDS]
        if fragments and any(_squash(f) not in source for f in fragments):
            bad += 1
            return m.group(0) + _UNVERIFIED_MARK
        return m.group(0)

    return _QUOTE_RE.sub(check, answer), bad


_TERMS_PROMPT = """\
A user is asking about a research paper. List the words or short phrases to search the paper's \
text for, to find every place that discusses what they are asking about. Include common variants \
and use word stems where useful (e.g. "liquid" matches liquid and liquidity). Leave out words \
about the request itself, such as "find", "mention", "places" or "list". Return only a JSON \
array of 1 to 8 lowercase strings.

Question: {question}"""


async def _search_terms(question: str) -> list[str]:
    """Ask Haiku for the terms to search for. Empty list if it fails or returns no terms."""
    from poneglyph.services.llm import call_haiku

    text, err = await call_haiku(_TERMS_PROMPT.format(question=question), max_tokens=200)
    if err:
        logger.warning("keyword search terms failed: %s", err)
        return []
    m = re.search(r"\[.*\]", text, re.S)
    try:
        terms = json.loads(m.group(0)) if m else []
    except json.JSONDecodeError:
        logger.warning("keyword search terms not JSON: %r", text[:200])
        return []
    return [t.strip().lower() for t in terms if isinstance(t, str) and len(t.strip()) >= 3][:8]


def _keyword_matches(page_text: str, terms: list[str]) -> tuple[str, int]:
    """Snippets around each match of any term, grouped by page. Returns (block, pages matched).

    Terms match case-insensitively at the start of a word, with any whitespace between words,
    so a stem such as "liquid" also finds "liquidity".
    """
    pattern = re.compile("|".join(r"\b" + r"\s+".join(re.escape(w) for w in t.split()) for t in terms), re.I)
    parts = _PAGE_SPLIT.split(page_text)
    lines: list[str] = []
    pages = 0
    for page, body in zip(parts[1::2], parts[2::2]):
        # Rejoin words hyphenated across a line break ("trans-\naction"), then flatten whitespace
        body = re.sub(r"\s+", " ", re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", body)).strip()
        spans: list[list[int]] = []
        for m in pattern.finditer(body):
            start, end = max(0, m.start() - _SNIPPET_RADIUS), min(len(body), m.end() + _SNIPPET_RADIUS)
            if spans and start <= spans[-1][1]:
                spans[-1][1] = end
            else:
                spans.append([start, end])
        if spans:
            pages += 1
            lines.extend(f"[p. {page}] ...{body[s:e]}..." for s, e in spans)
    block = "\n".join(lines)
    if len(block) > _MAX_MATCH_CHARS:
        block = block[:_MAX_MATCH_CHARS] + "\n[More matches not shown]"
    return block, pages


# Skim fields to include in the context block (in display order)
_SKIM_FIELDS = [
    ("main_claim", "Main claim"),
    ("signal_mechanism", "Signal mechanism"),
    ("strategy_type", "Strategy type"),
    ("data_source", "Data source"),
    ("data_details", "Data details"),
    ("sample", "Sample"),
    ("universe", "Universe"),
    ("headline_statistic", "Headline statistic"),
    ("portfolio_construction", "Portfolio construction"),
    ("key_metrics", "Key metrics"),
]


def _build_skim_block(skim_notes: dict) -> str:
    lines = []
    for key, label in _SKIM_FIELDS:
        val = (skim_notes.get(key) or "").strip()
        if val:
            lines.append(f"{label}: {val}")
    return "\n".join(lines)


def _gate_pdf(paper: dict) -> str | None:
    """Return an error string if any PDF gate fails, else None."""
    pdf_path = paper.get("pdf_local_path") or ""
    if not pdf_path:
        return "No PDF linked to this paper."
    if pdf_path.startswith("http://") or pdf_path.startswith("https://"):
        return "PDF path is a remote URL, not a local file."
    p = Path(pdf_path)
    if not p.exists():
        return f"PDF file not found at: {pdf_path}"
    return None


def _checked(answer: str, full_text: str, paper_id: int | None) -> str:
    """Flag quotes the PDF does not contain, with a note at the end if there are any."""
    answer, bad = _flag_unverified_quotes(answer, full_text)
    if bad:
        logger.warning("paper %s Q&A: %d quote(s) not found in the PDF", paper_id, bad)
        answer += (
            f"\n\n> \u26a0\ufe0f {bad} quote(s) above could not be found in the PDF text. "
            "Treat those statements as unverified."
        )
    return answer


async def answer_paper_question(
    paper: dict,
    topic: dict,
    question: str,
    skim_notes: dict | None = None,
    deep_synthesis: str | None = None,
    model: str | None = None,
) -> tuple[str, str | None]:
    """Ask a focused question about a single paper using its PDF text.

    Args:
        paper: DB paper row dict (must have pdf_local_path).
        topic: DB topic row dict.
        question: The user's question verbatim.
        skim_notes: topic_paper_notes row for this (paper, topic), or None.
        deep_synthesis: topic_paper_notes.deep_synthesis text, or None.
        model: LLM model ID override. Defaults to haiku_model.

    Returns:
        (answer_markdown, None) on success.
        ("", error_message) on gate failure or API error.
    """
    from poneglyph.services.llm import call_haiku, call_sonnet
    from poneglyph.services.pdf_manager import extract_pdf_text_with_pages
    from poneglyph.services import pdf_sections

    # Gate: PDF must be a local extractable file
    gate_err = _gate_pdf(paper)
    if gate_err:
        return "", gate_err

    pdf_path = Path(paper["pdf_local_path"])
    paper_id = paper.get("id")

    pdf_text = extract_pdf_text_with_pages(pdf_path, max_chars=_MAX_PAPER_CHARS)
    is_partial = _TRUNCATED_MARK in pdf_text
    full_text = extract_pdf_text_with_pages(pdf_path, max_chars=_FULL_TEXT_CHARS) if is_partial else pdf_text

    # Too long to send whole: use the sections relevant to the question instead of the first
    # pages. Lazy-index on first use; keep the first pages if the paper can't be segmented.
    if is_partial and paper_id is not None:
        try:
            if pdf_sections.needs_reindex(paper_id):
                pdf_sections.index_paper(paper_id, str(pdf_path))
            pdf_text = pdf_sections.retrieve_sections(paper_id, question, _MAX_PAPER_CHARS) or pdf_text
        except Exception as exc:
            logger.warning("section retrieval failed for paper %s: %s", paper_id, exc)

    if not pdf_text:
        return "", "Could not extract text from PDF (encrypted or image-only)."

    match_block = ""
    if _EXHAUSTIVE_RE.search(question):
        terms = await _search_terms(question)
        if terms:
            matches, n_pages = _keyword_matches(full_text, terms)
            logger.info("keyword search for paper %s: terms=%s pages=%d", paper_id, terms, n_pages)
            terms_str = ", ".join(f'"{t}"' for t in terms)
            if matches:
                match_block = (
                    f"--- Text search of the whole paper for {terms_str} ---\n"
                    "Every page below contains a match. Your answer must account for every one of these "
                    "pages: include it in the list, or say briefly why the match is not relevant (for "
                    "example a disclaimer or a different sense of the word). You may also add places that "
                    "discuss the subject in other words.\n"
                    f"{matches}\n\n"
                )
            else:
                match_block = f"--- Text search of the whole paper for {terms_str} found no matches. ---\n\n"

    # Build context blocks
    skim_block = ""
    if skim_notes:
        block = _build_skim_block(skim_notes)
        if block:
            skim_block = (
                "--- Structural skim (what has already been extracted for this topic) ---\n" + block + "\n\n"
                "Use the structural skim to direct your attention to the relevant parts of "
                "the paper. Do not simply repeat what it says — answer the user's specific "
                "question from the PDF text.\n"
            )

    deep_block = ""
    if deep_synthesis and deep_synthesis.strip():
        deep_block = (
            "--- Deep synthesis (prior analysis for this topic) ---\n" + deep_synthesis.strip()[:3000] + "\n\n"
            "Use the deep synthesis as additional orientation — it reflects prior analysis "
            "of this paper in this topic's context.\n"
        )

    title = paper.get("title") or "(untitled)"
    year = (paper.get("published_date") or "")[:4] or "n.d."
    authors = paper.get("authors") or []
    authors_str = (", ".join(authors[:6]) if isinstance(authors, list) else str(authors)) or "Unknown authors"
    topic_name = topic.get("name") or ""
    problems = topic.get("problem_statements") or []
    problems_str = "; ".join(str(p) for p in problems[:3])[:300] if problems else ""
    topic_ctx = f"{topic_name}" + (f" — {problems_str}" if problems_str else "")

    partial_note = (
        "\nNote: the paper is too long to include in full, so the PDF text below is only part of it. "
        "If the answer is not found, say it may be in pages not shown. If asked for every or all "
        "instances, say the list covers only the pages provided and may be incomplete.\n"
        if is_partial
        else ""
    )

    system_prompt = f"""\
You are a research assistant. Answer the user's question about the paper below using only \
the provided PDF text. Be concise (2–5 sentences), unless the question asks for a list or for \
every instance of something: then go through the text page by page and list every match, one \
short bullet each, including brief mentions, footnotes and table notes. Always cite the specific page number(s) \
where you found the answer, e.g. "(p. 4)" or "(pp. 7–8)".

If the answer is not clearly present in the provided text, say so explicitly — e.g. \
"Not found in the provided text." Do not infer, paraphrase loosely, or construct a \
plausible-sounding answer. A missing page citation or a hedged non-answer is always \
preferable to a fabricated one. The user will use these answers as research notes and \
needs to trust that every page reference is real.

Back every statement about what the paper says or does with a short verbatim quote from the \
PDF text in double quotes, followed by its page, e.g. "we implement transaction costs at the \
single-name bond level" (p. 12). Copy the words exactly; never put your own wording in quotes. \
If you cannot find words in the text that support a statement, leave the statement out. In \
particular, if the paper reports a result but not how it was done, say that the method is not \
described rather than describing a likely method.

Paper: {title} ({year})
Authors: {authors_str}
Topic context: {topic_ctx}

{skim_block}{deep_block}{match_block}{partial_note}
PDF text (page-annotated):
{pdf_text}"""

    use_model = model or settings.haiku_model
    is_sonnet = use_model == settings.sonnet_model

    if is_sonnet:
        from poneglyph.services.llm import call_sonnet

        result = await call_sonnet(
            f"{system_prompt}\n\nQuestion: {question}",
            max_tokens=_MAX_ANSWER_TOKENS,
            model=use_model,
        )
        if not result:
            return "", "LLM returned an empty response — check API key and connectivity."
        return _checked(result, full_text, paper_id), None
    else:
        # call_haiku takes a single user prompt string; prepend system as prefix
        full_prompt = f"{system_prompt}\n\nQuestion: {question}"
        result, err = await call_haiku(full_prompt, max_tokens=_MAX_ANSWER_TOKENS)
        if err:
            return "", f"API error: {err}"
        if not result:
            return "", "LLM returned an empty response — check API key and connectivity."
        return _checked(result, full_text, paper_id), None
