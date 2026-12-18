"""Section-level PDF indexing and retrieval for per-paper Q&A.

Splits a paper's PDF into coarse sections (heuristic academic-header detection over the
page-annotated text), embeds each section, and stores them in ``paper_sections``. At query
time, ranks sections against the question and greedily fills a character budget with whole
sections so the LLM sees the relevant parts of the paper instead of a blind front-truncation.
"""

import logging
import re
from pathlib import Path

import numpy as np

from poneglyph.db import execute, fetch_all, fetch_one
from poneglyph.services.embeddings import EMBEDDING_DIM, encode, from_blob, to_blob

logger = logging.getLogger(__name__)

# Minimum chars for a standalone section; smaller fragments merge into the previous one.
_MIN_SECTION_CHARS = 200
# Maximum chars for a multi-page section. Larger ones (e.g. broker reports whose headers
# the heuristics miss) are split on page boundaries, so one giant section can neither
# exceed the retrieval budget and be dropped whole nor dilute its embedding.
_MAX_SECTION_CHARS = 8_000
# Default character budget for retrieved sections (mirrors the old whole-PDF cap).
DEFAULT_CHAR_BUDGET = 60_000

_PAGE_MARKER = re.compile(r"^\[Page (\d+)\]\s*$")

# Heuristic header detection. A line is a section header if it is short and either a
# numbered heading ("3", "3.1 Methodology") or matches a known academic section word.
_NUMBERED_HEADER = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+([A-Z][^\n]{1,80})$")
_KEYWORD_HEADERS = {
    "abstract": "abstract",
    "introduction": "introduction",
    "background": "background",
    "related work": "background",
    "literature review": "background",
    "data": "data",
    "data and methodology": "method",
    "methodology": "method",
    "methods": "method",
    "method": "method",
    "model": "method",
    "empirical strategy": "method",
    "results": "results",
    "empirical results": "results",
    "findings": "results",
    "discussion": "discussion",
    "robustness": "results",
    "conclusion": "conclusion",
    "conclusions": "conclusion",
    "concluding remarks": "conclusion",
    "references": "references",
    "bibliography": "references",
    "appendix": "appendix",
}


class Section:
    __slots__ = ("section_type", "title", "page_start", "page_end", "lines")

    def __init__(self, section_type: str, title: str, page: int | None):
        self.section_type = section_type
        self.title = title
        self.page_start = page
        self.page_end = page
        self.lines: list[str] = []

    def body(self) -> str:
        return "\n".join(self.lines).strip()


def _classify_header(line: str) -> tuple[str, str] | None:
    """Return (section_type, title) if the line looks like a section header, else None."""
    stripped = line.strip()
    if not stripped or len(stripped) > 90:
        return None

    # Known keyword headers (with or without a leading number).
    bare = re.sub(r"^\s*\d+(?:\.\d+)*\.?\s*", "", stripped).strip().lower().rstrip(":")
    if bare in _KEYWORD_HEADERS:
        return _KEYWORD_HEADERS[bare], stripped

    # Numbered heading whose title is mostly title-case / uppercase words.
    m = _NUMBERED_HEADER.match(stripped)
    if m:
        title = m.group(2).strip()
        words = title.split()
        if words and sum(1 for w in words if w[:1].isupper()) >= max(1, len(words) // 2):
            return "body", stripped
    return None


def segment_pdf(path: Path) -> list[Section]:
    """Split a PDF into sections using its page-annotated text. Empty list on failure."""
    from poneglyph.services.pdf_manager import extract_pdf_text_with_pages

    text = extract_pdf_text_with_pages(path, max_chars=400_000)
    if not text:
        return []

    sections: list[Section] = [Section("front", "", None)]
    current_page: int | None = None

    for line in text.splitlines():
        pm = _PAGE_MARKER.match(line)
        if pm:
            current_page = int(pm.group(1))
            if sections[-1].page_start is None:
                sections[-1].page_start = current_page
            sections[-1].page_end = current_page
            sections[-1].lines.append(line)
            continue

        header = _classify_header(line)
        if header:
            sec = Section(header[0], header[1], current_page)
            sections.append(sec)
        sections[-1].lines.append(line)
        if current_page is not None:
            if sections[-1].page_start is None:
                sections[-1].page_start = current_page
            sections[-1].page_end = current_page

    # Merge tiny sections into the previous one so headers without real content don't
    # produce noise rows.
    merged: list[Section] = []
    for sec in sections:
        if merged and len(sec.body()) < _MIN_SECTION_CHARS:
            prev = merged[-1]
            prev.lines.extend(sec.lines)
            if sec.page_end is not None:
                prev.page_end = sec.page_end
        else:
            merged.append(sec)

    split: list[Section] = []
    for sec in merged:
        split.extend(_split_oversized(sec))
    return [s for s in split if s.body()]


def _split_oversized(sec: Section) -> list[Section]:
    """Split a section longer than _MAX_SECTION_CHARS into runs of whole pages.

    Each part keeps the section type and gets its page range appended to the title. A
    single page is never split, so a part may still exceed the cap when one page does.
    """
    if len(sec.body()) <= _MAX_SECTION_CHARS:
        return [sec]

    # Group lines by page: a new group starts at each page marker.
    pages: list[tuple[int | None, list[str]]] = [(sec.page_start, [])]
    for line in sec.lines:
        pm = _PAGE_MARKER.match(line)
        if pm and pages[-1][1]:
            pages.append((int(pm.group(1)), []))
        elif pm:
            pages[-1] = (int(pm.group(1)), pages[-1][1])
        pages[-1][1].append(line)
    if len(pages) < 2:
        return [sec]

    parts: list[Section] = []
    size = 0
    for page, lines in pages:
        page_chars = sum(len(ln) + 1 for ln in lines)
        if not parts or (size + page_chars > _MAX_SECTION_CHARS and parts[-1].lines):
            parts.append(Section(sec.section_type, sec.title, page))
            size = 0
        part = parts[-1]
        part.lines.extend(lines)
        if page is not None:
            part.page_end = page
        size += page_chars

    for part in parts:
        pages_label = (
            f"p. {part.page_start}" if part.page_start == part.page_end else f"pp. {part.page_start}-{part.page_end}"
        )
        part.title = f"{sec.title} ({pages_label})".strip()
    return parts


def index_paper(paper_id: int, pdf_path: str | None = None) -> int:
    """Segment, embed, and store sections for one paper. Returns the section count.

    Idempotent: clears any existing rows for the paper first. Returns 0 if the PDF is
    missing or yields no extractable sections.
    """
    if pdf_path is None:
        row = fetch_one("SELECT pdf_local_path FROM papers WHERE id = ?", (paper_id,))
        pdf_path = row["pdf_local_path"] if row else None
    if not pdf_path or pdf_path.startswith(("http://", "https://")):
        return 0
    p = Path(pdf_path)
    if not p.exists():
        return 0

    sections = segment_pdf(p)
    if not sections:
        return 0

    bodies = [s.body() for s in sections]
    try:
        vectors = encode(bodies)
    except Exception as exc:
        logger.warning("index_paper: embedding failed for paper %d: %s", paper_id, exc)
        vectors = [None] * len(sections)

    execute("DELETE FROM paper_sections WHERE paper_id = ?", (paper_id,))
    for ordinal, (sec, vec) in enumerate(zip(sections, vectors)):
        body = sec.body()
        execute(
            """INSERT INTO paper_sections
               (paper_id, ordinal, section_type, title, page_start, page_end,
                char_count, body, embedding)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                paper_id,
                ordinal,
                sec.section_type,
                sec.title,
                sec.page_start,
                sec.page_end,
                len(body),
                body,
                to_blob(vec) if vec is not None else None,
            ),
        )
    logger.info("index_paper: indexed %d sections for paper %d", len(sections), paper_id)
    return len(sections)


def has_sections(paper_id: int) -> bool:
    row = fetch_one("SELECT 1 FROM paper_sections WHERE paper_id = ? LIMIT 1", (paper_id,))
    return row is not None


def needs_reindex(paper_id: int) -> bool:
    """True if the paper is unindexed, or was indexed before oversized sections were split."""
    if not has_sections(paper_id):
        return True
    row = fetch_one(
        """SELECT 1 FROM paper_sections
           WHERE paper_id = ? AND char_count > ? AND page_end > page_start LIMIT 1""",
        (paper_id, _MAX_SECTION_CHARS),
    )
    return row is not None


def retrieve_sections(
    paper_id: int,
    query: str,
    char_budget: int = DEFAULT_CHAR_BUDGET,
) -> str:
    """Return relevant section bodies for a question, concatenated in document order.

    Ranks sections by cosine similarity to the query, greedily fills ``char_budget`` with
    whole sections (always keeping the front/abstract section), then re-sorts the chosen
    sections into document order so page citations read naturally. A single oversized
    section is truncated to fit. Returns "" if the paper has no indexed sections.
    """
    rows = fetch_all(
        """SELECT ordinal, section_type, title, char_count, body, embedding
           FROM paper_sections WHERE paper_id = ? ORDER BY ordinal""",
        (paper_id,),
    )
    if not rows:
        return ""

    secs = [dict(r) for r in rows]

    # Rank by relevance to the query.
    try:
        q_vec = encode([query])[0]
        for s in secs:
            if s["embedding"]:
                emb = from_blob(s["embedding"])
                s["score"] = float(np.dot(q_vec, emb))
            else:
                s["score"] = -1.0
    except Exception as exc:
        logger.warning("retrieve_sections: query embed failed for paper %d: %s", paper_id, exc)
        for s in secs:
            s["score"] = 0.0

    chosen: dict[int, dict] = {}
    used = 0

    # Always seed with the front/abstract section for orientation.
    for s in secs:
        if s["section_type"] in ("front", "abstract"):
            chosen[s["ordinal"]] = s
            used += s["char_count"]
            break

    for s in sorted(secs, key=lambda x: x["score"], reverse=True):
        if s["ordinal"] in chosen:
            continue
        if used + s["char_count"] <= char_budget:
            chosen[s["ordinal"]] = s
            used += s["char_count"]
        elif not chosen:
            # First pick already blows the budget — truncate it to fit.
            s = dict(s)
            s["body"] = s["body"][:char_budget] + "\n\n[section truncated to fit budget]"
            chosen[s["ordinal"]] = s
            used = char_budget
            break

    ordered = [chosen[o] for o in sorted(chosen)]
    return "\n\n".join(s["body"] for s in ordered).strip()
