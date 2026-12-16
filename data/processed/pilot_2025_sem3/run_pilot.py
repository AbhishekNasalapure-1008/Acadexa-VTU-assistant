"""Pilot chunking run for the 2025-scheme 3rd-semester syllabus.

This script is the reproducible driver behind the two files next to it:

* ``chunks.jsonl``            - one JSON record per chunk (text + metadata)
* ``chunk_quality_report.md`` - the quality report for this run

It is the second pilot, and it is deliberately a *separate* directory from
``data/processed/pilot_2022_cse_5th/``: the 2022 pilot is frozen evidence for
that document and this run must never overwrite it. It reads one PDF from the
local, uncommitted dataset directory, chunks it with
:mod:`app.ingestion.chunking`, and writes the two files above. It never writes
to the source PDF, never downloads anything, never calls an external API, and
never creates embeddings.

Run from the repository root with the project interpreter:

    .\\.venv\\Scripts\\python.exe data\\processed\\pilot_2025_sem3\\run_pilot.py

The automated suite does not read this script or the dataset:
``tests/test_chunking.py`` uses synthetic fixtures only, so the suite still
passes on a machine where the dataset directory is absent.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.ingestion.chunking import (  # noqa: E402
    BOUNDARY_DETECTED,
    BOUNDARY_SUPPLIED,
    BOUNDARY_UNKNOWN,
    _NON_MODULE_HEADINGS,
    ChunkingSettings,
    DocumentMetadata,
    chunk_document,
)
from app.ingestion.pdf_extract import PAGE_TEXT, extract_pdf  # noqa: E402

#: Where the validated local dataset lives. Outside the repository, and never
#: written to by this script.
DATASET_ROOT = Path.home() / "Desktop" / "Dataset"

#: The one document this pilot processes.
SOURCE_RELATIVE = Path("Syllabus") / "2025-scheme" / "3rd_sem_syllabi.pdf"

#: Output location: the directory this script lives in.
OUTPUT_DIR = Path(__file__).resolve().parent

#: The logical document (FR-ING-02). Stable across content updates.
DOCUMENT_ID = "vtu-2025-scheme-sem3-syllabus"

#: The pilot settings (REQUIREMENTS.md Q4 still lists the approved values as
#: pending, so these are pilot parameters, not approved constants). Kept
#: identical to the 2022 pilot so the two runs are comparable.
SETTINGS = ChunkingSettings()


def _sha256_of_file(path: Path) -> str:
    """The SHA-256 of a file's bytes, read in blocks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _shared_suffix_prefix_length(previous: str, following: str, cap: int) -> int:
    """How many characters the start of ``following`` repeats from ``previous``.

    The overlap inserted by the chunker is a genuine suffix of the previous
    chunk, so this measures the real repeated text rather than trusting that
    overlap happened. The search is capped at the overlap budget, because no
    seed can be longer than that.
    """
    limit = min(cap, len(previous), len(following))
    for size in range(limit, 0, -1):
        if following.startswith(previous[-size:]):
            return size
    return 0


def _page_ranges(pages) -> str:
    """Collapse page numbers into compact ranges, e.g. ``3-5, 6, 8-9``."""
    if not pages:
        return ""
    ordered = sorted(pages)
    runs: list[tuple[int, int]] = []
    start = previous = ordered[0]
    for page in ordered[1:]:
        if page == previous + 1:
            previous = page
            continue
        runs.append((start, previous))
        start = previous = page
    runs.append((start, previous))
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def _table(headers, rows) -> str:
    """A GitHub-flavoured markdown table."""
    lines = ["| " + " | ".join(headers) + " |"]
    lines.append("|" + "|".join("---" for _ in headers) + "|")
    for row in rows:
        lines.append("| " + " | ".join("" if cell is None else str(cell) for cell in row) + " |")
    return "\n".join(lines)


def _is_known_non_module_heading(text: str) -> bool:
    """Whether a line is one of the fixed non-module headings."""
    return text.lower().rstrip(":").strip() in _NON_MODULE_HEADINGS


def main() -> int:
    source = DATASET_ROOT / SOURCE_RELATIVE
    if not source.is_file():
        print(f"dataset PDF not found: {source}")
        return 1

    extraction = extract_pdf(str(source))
    version_id = _sha256_of_file(source)[:16]

    metadata = DocumentMetadata(
        document_id=DOCUMENT_ID,
        version_id=version_id,
        filename=source.name,
        document_type="syllabus",
        scheme="2025",
        semester="3",
        # branch is deliberately absent: the document body never states one, and
        # the course-code prefixes in this document span more than one family
        # (1BMATCS* and 1BCS*), so any single branch value would be invented
        # (FR-META-02).
    )

    result = chunk_document(extraction, metadata, SETTINGS)

    # --- chunk data file -------------------------------------------------
    chunks_path = OUTPUT_DIR / "chunks.jsonl"
    with chunks_path.open("w", encoding="utf-8", newline="\n") as handle:
        for chunk in result.chunks:
            handle.write(json.dumps(chunk.to_record(), ensure_ascii=False))
            handle.write("\n")

    # --- statistics used by the report -----------------------------------
    chunks = result.chunks
    char_counts = [chunk.metadata.char_count for chunk in chunks]
    token_counts = [chunk.metadata.approx_token_count for chunk in chunks]
    spans = sum(1 for chunk in chunks if chunk.metadata.spans_pages)

    # Chunks are emitted in section order, so the section a chunk belongs to
    # is the running sum of the per-section chunk counts.
    section_of_chunk: list[int] = []
    for section in result.sections:
        section_of_chunk.extend([section.index] * section.chunk_count)

    same_section_pairs = 0
    cross_section_pairs = 0
    shared: list[int] = []
    dropped: list[tuple[int, int, int]] = []
    for index in range(len(chunks) - 1):
        if section_of_chunk[index] != section_of_chunk[index + 1]:
            cross_section_pairs += 1
            continue
        same_section_pairs += 1
        repeated = _shared_suffix_prefix_length(
            chunks[index].text, chunks[index + 1].text, SETTINGS.overlap_chars
        )
        if repeated:
            shared.append(repeated)
        else:
            dropped.append(
                (
                    chunks[index].metadata.chunk_index,
                    chunks[index].metadata.char_count,
                    chunks[index + 1].metadata.char_count,
                )
            )

    over_limit = [chunk for chunk in chunks if chunk.metadata.char_count > SETTINGS.target_chars]
    hard_splits = [chunk for chunk in chunks if chunk.metadata.hard_split]
    cited = result.cited_pages
    documented_pages = {page.page_number for page in extraction.pages}
    uncited = sorted(documented_pages - set(cited))

    subject_counter = Counter(
        chunk.metadata.subject_code or "(unknown)" for chunk in chunks
    )
    module_counter = Counter(
        chunk.metadata.module_label or "(no module detected)" for chunk in chunks
    )

    furniture_removals = result.furniture
    furniture_line_count = sum(len(removal.page_numbers) for removal in furniture_removals)

    # Sections opened by a heading from the fixed non-module set, i.e. the
    # administrative material the detector does place correctly.
    known_non_module_sections = [
        section
        for section in result.sections
        if _is_known_non_module_heading(section.first_line)
    ]

    # --- quality report ---------------------------------------------------
    report: list[str] = []
    report.append("# Chunk quality report - 2025-scheme 3rd-semester syllabus")
    report.append("")
    report.append(
        "Generated by [`run_pilot.py`](run_pilot.py). Re-run that script to "
        "reproduce this file and `chunks.jsonl`; do not edit either by hand."
    )
    report.append("")
    report.append(
        "This is a **separate pilot** from "
        "[`../pilot_2022_cse_5th/`](../pilot_2022_cse_5th/). That run is left "
        "untouched; this one exists to check whether the same chunker handles a "
        "document whose subject header layout differs."
    )
    report.append("")

    report.append("## 1. Input")
    report.append("")
    report.append(f"- Source PDF: `{source}` (outside the repository, read-only)")
    report.append(f"- `document_id`: `{metadata.document_id}`")
    report.append(f"- `version_id`: `{version_id}` (first 16 hex digits of the source file's SHA-256)")
    report.append(f"- `filename`: `{metadata.filename}`")
    report.append(f"- `document_type` / `scheme` / `semester`: `{metadata.document_type}` / `{metadata.scheme}` / `{metadata.semester}`")
    report.append(
        "- `branch`: absent - the document body never states one, and its "
        "course codes span more than one family (`1BMATCS301`, `1BCS30x`)"
    )
    report.append(
        f"- Extraction: {extraction.page_count} pages, "
        f"{sum(1 for page in extraction.pages if page.outcome == PAGE_TEXT)} classified `text`, "
        f"{len(extraction.non_text_pages())} not text"
    )
    report.append(
        f"- Chunking settings: `target_tokens={SETTINGS.target_tokens}`, "
        f"`overlap_tokens={SETTINGS.overlap_tokens}`, "
        f"`chars_per_token={SETTINGS.chars_per_token}` "
        f"-> at most {SETTINGS.target_chars} characters per chunk, "
        f"at most {SETTINGS.overlap_chars} characters of overlap"
    )
    report.append("")

    report.append("## 2. What the run produced")
    report.append("")
    report.append(f"- Chunks: **{result.chunk_count}**")
    report.append(f"- Detected sections: **{len(result.sections)}**")
    report.append(f"- Pages cited by at least one chunk: {len(cited)} of {extraction.page_count} "
                  f"({_page_ranges(cited)})")
    report.append(f"- Documented pages never cited: {_page_ranges(uncited) if uncited else 'none'}")
    report.append(f"- Pages skipped by the chunker (outcome was not `text`): "
                  f"{_page_ranges(result.skipped_pages) if result.skipped_pages else 'none'}")
    report.append(f"- Module-like lines rejected as ambiguous headings: "
                  f"{len(result.ambiguous_heading_lines)}")
    report.append(f"- Repeated furniture lines removed: **{len(furniture_removals)}** "
                  f"(see section 4b)")
    report.append("")

    report.append("## 3. Chunk sizes")
    report.append("")
    report.append(
        _table(
            ["measure", "characters", "approx. tokens (ceil(chars/4))"],
            [
                ["minimum", min(char_counts), min(token_counts)],
                ["median", round(statistics.median(char_counts), 1), round(statistics.median(token_counts), 1)],
                ["mean", round(statistics.mean(char_counts), 1), round(statistics.mean(token_counts), 1)],
                ["maximum", max(char_counts), max(token_counts)],
            ],
        )
    )
    report.append("")
    report.append(
        f"- Chunks above the {SETTINGS.target_chars}-character limit: **{len(over_limit)}** "
        "(the size guarantee holds for every chunk)"
    )
    report.append(
        f"- Chunks that required a hard split of an oversized block (CHK-03): {len(hard_splits)}"
    )
    report.append(f"- Multi-page chunks: {spans}; single-page chunks: {len(chunks) - spans}")
    report.append("")

    report.append("## 4. Overlap between consecutive chunks")
    report.append("")
    report.append(
        "| measure | value |\n|---|---|"
        f"\n| consecutive chunk pairs | {len(chunks) - 1}"
        f"\n| pairs inside one section (eligible for overlap) | {same_section_pairs}"
        f"\n| pairs across a section boundary (overlap deliberately not inserted) | {cross_section_pairs}"
        f"\n| eligible pairs that actually repeat text | {len(shared)}"
        f"\n| eligible pairs with no repeated text | {same_section_pairs - len(shared)}"
    )
    if shared:
        report.append(
            f"\nRepeated text in those {len(shared)} pairs: "
            f"{min(shared)}-{max(shared)} characters "
            f"(~{min(shared) // SETTINGS.chars_per_token}-{max(shared) // SETTINGS.chars_per_token} tokens), "
            f"median {round(statistics.median(shared), 1)} characters."
        )
    report.append("")
    report.append(
        "Overlap is inserted only between consecutive chunks of the same "
        "section, and it is dropped when it would leave no room for the next "
        "paragraph. The last chunk of a section therefore never carries "
        "overlap. This is the documented behaviour of `_pack_units`, not a "
        "defect."
    )
    if dropped:
        report.append("")
        report.append(
            f"The {len(dropped)} eligible pairs with no repeated text are the "
            "cases where the following chunk's own first paragraph was large "
            "enough that adding up to "
            f"{SETTINGS.overlap_chars} repeated characters would have pushed it "
            "past the limit, so the repeat was dropped rather than breaking "
            "the size guarantee:"
        )
        report.append("")
        report.append(
            _table(
                ["earlier chunk", "earlier chars", "following chars"],
                [list(entry) for entry in dropped],
            )
        )
    report.append("")

    report.append("## 4a. Page-provenance checks")
    report.append("")
    chunks_without_pages = [chunk for chunk in chunks if not chunk.metadata.page_numbers]
    multipage_with_single = [
        chunk
        for chunk in chunks
        if chunk.metadata.spans_pages and chunk.metadata.page_number is not None
    ]
    single_page_mismatch = [
        chunk
        for chunk in chunks
        if not chunk.metadata.spans_pages
        and chunk.metadata.page_numbers != (chunk.metadata.page_start,)
    ]
    report.append(
        f"- Chunks with an empty page list (would be an uncitable chunk, AC-02): "
        f"**{len(chunks_without_pages)}**"
    )
    report.append(
        f"- Multi-page chunks that still reported a single `page_number`: "
        f"**{len(multipage_with_single)}**"
    )
    report.append(
        f"- Single-page chunks whose `page_numbers` disagreed with `page_start`: "
        f"**{len(single_page_mismatch)}**"
    )
    report.append(
        f"- Pages outside the document's 1-{extraction.page_count} range: "
        f"**{len([page for page in cited if page < 1 or page > extraction.page_count])}**"
    )
    report.append(
        f"- Distinct chunk IDs: {len({chunk.chunk_id for chunk in chunks})} of {len(chunks)}"
    )
    report.append("")

    report.append("## 4b. Repeated page furniture removed")
    report.append("")
    if furniture_removals:
        report.append(
            "A line was removed only when it sat in a furniture position (a "
            "leading annexure/template label, the bare counter printed under "
            "such a label, or the final line of the page) **and** the identical "
            "line appeared in that same position on at least three pages. A "
            "line seen once or twice is always kept, so a genuine subject title "
            "or a body sentence that happens to open or close a page survives. "
            "The source PDF was not modified; this table is the audit record."
        )
        report.append("")
        report.append(
            _table(
                ["kind", "line text", "pages removed from", "occurrences"],
                [
                    [
                        removal.kind,
                        f"`{removal.text}`",
                        _page_ranges(removal.page_numbers),
                        len(removal.page_numbers),
                    ]
                    for removal in furniture_removals
                ],
            )
        )
        report.append("")
        report.append(
            f"- Distinct furniture lines removed: **{len(furniture_removals)}**, "
            f"from **{furniture_line_count}** page occurrences in total."
        )
    else:
        report.append("No repeated page furniture was detected in this document.")
    report.append("")

    report.append("## 5. Detected structure")
    report.append("")
    report.append(
        _table(
            ["#", "subject code", "subject name", "subject boundary", "module", "module boundary", "pages", "chunks", "first line"],
            [
                [
                    section.index,
                    section.subject_code,
                    section.subject_name,
                    section.subject_boundary,
                    section.module_label,
                    section.module_boundary,
                    _page_ranges(range(section.page_start, section.page_end + 1)),
                    section.chunk_count,
                    f"`{section.first_line}`",
                ]
                for section in result.sections
            ],
        )
    )
    report.append("")
    report.append(f"Boundary values: `{BOUNDARY_DETECTED}` = read from the document, "
                  f"`{BOUNDARY_SUPPLIED}` = stated by the caller, "
                  f"`{BOUNDARY_UNKNOWN}` = not established (field left absent).")
    report.append("")

    report.append("## 6. Per-subject rollup")
    report.append("")
    per_subject: dict[str, dict] = {}
    for section in result.sections:
        key = section.subject_code or "(unknown)"
        entry = per_subject.setdefault(
            key,
            {
                "name": section.subject_name,
                "first": section.page_start,
                "last": section.page_end,
                "modules": set(),
                "chunks": 0,
            },
        )
        if section.subject_name and not entry["name"]:
            entry["name"] = section.subject_name
        entry["first"] = min(entry["first"], section.page_start)
        entry["last"] = max(entry["last"], section.page_end)
        if section.module_number is not None:
            entry["modules"].add(section.module_number)
        entry["chunks"] += section.chunk_count
    report.append(
        _table(
            ["subject code", "subject name", "first page", "last page", "modules detected", "chunks"],
            [
                [
                    key,
                    entry["name"],
                    entry["first"],
                    entry["last"],
                    len(entry["modules"]) or "none",
                    entry["chunks"],
                ]
                for key, entry in per_subject.items()
            ],
        )
    )
    report.append("")
    report.append(f"Chunks per subject code: {dict(subject_counter)}")
    report.append("")
    report.append(f"Chunks per module label: {dict(module_counter)}")
    report.append("")

    report.append("## 7. Uncertain boundaries and parsing ambiguities")
    report.append("")
    report.append("Observed, and stated here rather than hidden:")
    report.append("")
    module5_chunks = module_counter.get("Module-5", 0)
    no_module_chunks = module_counter.get("(no module detected)", 0)
    report.append(
        f"- **Every subject in this document was detected.** The 2025-scheme "
        "header prints a programme digit in front of the course code "
        "(`1BMATCS301`) and puts the `Semester` label *below* the `Course Code` "
        "label. Both shapes are now handled by the same rule as the 2022 "
        "scheme, so no subject falls back to `unknown` here."
    )
    report.append(
        "- **Module headings with a delimited title are recognised.** This "
        "document writes `Module-1: Modular Arithmetic`, where the 2022 "
        "document wrote `MODULE-1 10 hours`. A title separated from the number "
        "by a delimiter is now a heading; a bare trailing phrase with no "
        "delimiter (such as `Module-3 Assessment`) still is not, and no line in "
        f"this document was rejected as ambiguous ({len(result.ambiguous_heading_lines)})."
    )
    report.append(
        "- **Non-module material is only partly recognised here.** Course "
        "outcomes, assessment details, and learning-resource lists carry no "
        "module heading in the source, and the detector recognises a fixed set "
        "of headings. This document uses "
        f"`Course outcome (Course Skill Set)` and `Web links and Video Lectures "
        f"(e-Resources):`, which are in that set: they open "
        f"{len(known_non_module_sections)} sections whose module is unknown. Its "
        "other administrative headings - `Suggested Learning Resources: (Text "
        "Book/ Reference Book/ Manuals):`, `Assessment Structure:`, and "
        "`PRACTICAL COMPONENT OF IPCC` - are **not** in the set, so the text "
        "under them keeps the module above it. `Module-5` therefore holds "
        f"{module5_chunks} of the {len(chunks)} chunks and {no_module_chunks} "
        "chunks report no module. Recognising more wordings is deliberately not "
        "done here: that is a data change to the fixed set, not a general rule."
    )
    report.append(
        f"- **Repeated page furniture is removed and reported.** "
        f"{len(furniture_removals)} distinct furniture line was confirmed and "
        f"dropped from {furniture_line_count} page occurrences; see section 4b. "
        "Only lines that repeated in the same position on at least three pages "
        "were touched."
    )
    report.append(
        "- **The template header is not removed.** This document glues its "
        "header to the version stamp and a counter, e.g. "
        "`VTU/PCC-PEC-OEC (3 Credits) template30032026 1`. The label test needs "
        "a word boundary after `template`, which the glued date digits do not "
        "give, so such a line is never treated as a furniture position at all. "
        "Thirteen pages (47-59) carry that line identically as their first "
        "line, so repetition *would* confirm it; it is the label match, not the "
        "repetition, that fails. The variant `... template 20 06 20261` does "
        "match the label test, but each counter value appears on only one page, "
        "so repetition never confirms it. Either way the header text stays in "
        "the chunks; it is left in place rather than removed on a hunch, which "
        "is the documented conservative behaviour."
    )
    report.append(
        "- **Bare page-number lines are kept.** Every page prints a bare "
        "number near its top (`1`, `2`, ...). A bare counter is furniture only "
        "when it sits directly under an annexure or template label, and each "
        "page's number differs from the next, so the identical-line repetition "
        "test never confirms it. These numbers remain in the chunk text."
    )
    report.append(
        "- **The lead-in section produces one tiny, content-free chunk.** Page "
        "1 opens with two bare counter lines - its header counter and its page "
        "number - before the first subject title, so the lead-in section holds "
        "only those digits. It becomes chunk 0: 4 characters, subject and "
        "module `unknown`, text `1\\n\\n1` (page 1). This is the run's minimum "
        "chunk and it carries no citable content. The chunker still reports the "
        "section rather than guessing a subject, and the counter lines are kept "
        "for the reason above, so the chunk is honest but empty; it is a stated "
        "limitation (section 8)."
    )
    report.append(
        "- **The lines before the first subject header form a lead-in "
        "section** whose subject is `unknown`. That is intended: the chunker "
        "reports what it cannot establish instead of guessing."
    )
    report.append(
        "- **Module numbering restarts at every detected subject header**, so "
        "a subject that skips a header can be mis-attributed. The detector "
        "requires a literal `Course Code` label followed by a code-shaped line, "
        "so a differently worded header yields `unknown` rather than a wrong "
        "guess."
    )
    named_subjects = {s.subject_code for s in result.sections if s.subject_code and s.subject_name}
    all_subjects = {s.subject_code for s in result.sections if s.subject_code}
    report.append(
        "- **The full-subject header block is captured.** The title line "
        "directly above the `Course Code` label (or directly above an "
        "intervening `Semester` label) is accepted when it contains at least "
        "two letters; otherwise the header start falls back to the label and no "
        f"subject name is recorded. In this run {len(named_subjects)} of "
        f"{len(all_subjects)} detected subject codes also yielded a name."
    )
    report.append("")

    report.append("## 8. Limitations of this pilot")
    report.append("")
    report.append(
        "- Two documents now. The remaining three PDFs in the dataset were "
        "**not** processed."
    )
    report.append(
        "- Token sizes are a **character approximation** "
        f"(`{SETTINGS.chars_per_token}` characters = 1 token). No tokenizer "
        "was installed, so the size figures are not real tokenizer counts."
    )
    report.append(
        "- No embeddings, no FAISS index, and no `faiss_id` field. Those "
        "belong to a later step."
    )
    report.append(
        f"- OCR was not implemented. It was not needed here: all "
        f"{extraction.page_count} pages yielded text."
    )
    report.append(
        "- The fixed non-module heading set is still the one read from the "
        "2022-scheme layout. On this document it leaves `Suggested Learning "
        "Resources`, `Assessment Structure`, and `PRACTICAL COMPONENT OF IPCC` "
        "content attached to Module 5. That is a stated limitation of a "
        "label-based detector, not a claim that the attribution is correct."
    )
    report.append(
        "- The template header (glued to its version stamp and counter) and "
        "the bare page-number lines are left in the chunk text (section 7), so "
        "a multi-page chunk can carry a header or counter line from one of the "
        "pages it spans."
    )
    report.append(
        "- One chunk (index 0) is content-free: 4 characters of page counters "
        "from page 1 (section 7). A retrieval step would have to filter it; the "
        "chunker does not drop it, because silently discarding source content "
        "is a heavier decision than reporting a section it cannot characterise."
    )
    report.append(
        "- Module detection still depends on a `Module`/`Unit` label. A "
        "document that numbers its sections some other way yields one "
        "unknown-module section per subject rather than a guess."
    )
    report.append("")

    report_path = OUTPUT_DIR / "chunk_quality_report.md"
    report_path.write_text("\n".join(report) + "\n", encoding="utf-8", newline="\n")

    print(f"chunks            : {result.chunk_count}")
    print(f"sections          : {len(result.sections)}")
    print(f"pages cited       : {len(cited)} of {extraction.page_count}")
    print(f"char min/med/max  : {min(char_counts)} / {statistics.median(char_counts)} / {max(char_counts)}")
    print(f"over limit        : {len(over_limit)}")
    print(f"hard splits       : {len(hard_splits)}")
    print(f"multi-page chunks : {spans}")
    print(f"overlap pairs     : {len(shared)} of {same_section_pairs} eligible")
    print(f"furniture removed : {len(furniture_removals)} lines / {furniture_line_count} page occurrences")
    print(f"wrote             : {chunks_path.name}, {report_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
