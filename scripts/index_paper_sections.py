"""Index PDF sections for paper-level Q&A retrieval.

Usage:
    python scripts/index_paper_sections.py            # all papers with a local PDF, unindexed or stale
    python scripts/index_paper_sections.py 123 456    # specific paper IDs (re-indexes)
    python scripts/index_paper_sections.py --force     # re-index every paper
"""

import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).parents[1]))

from poneglyph.db import fetch_all  # noqa: E402
from poneglyph.services import pdf_sections  # noqa: E402


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv

    if args:
        paper_ids = [int(a) for a in args]
    else:
        rows = fetch_all("SELECT id FROM papers WHERE pdf_local_path IS NOT NULL AND pdf_local_path != ''")
        paper_ids = [r["id"] for r in rows]

    indexed = skipped = empty = 0
    for pid in paper_ids:
        if not force and not args and not pdf_sections.needs_reindex(pid):
            skipped += 1
            continue
        n = pdf_sections.index_paper(pid)
        if n:
            indexed += 1
            print(f"  [{pid}] {n} sections")
        else:
            empty += 1
            print(f"  [{pid}] no sections (missing/unreadable PDF)")

    print(f"\nDone: {indexed} indexed, {skipped} already-indexed, {empty} empty.")


if __name__ == "__main__":
    main()
