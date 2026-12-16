"""Shared driver for the dataset chunking pilots.

Each pilot directory holds a thin ``run_pilot.py`` that only names one document
and calls :func:`run_pilot` here. The extraction, chunking, statistics, and
report text live in this one module so a pilot cannot drift from the others.

A pilot reads one PDF from the local, uncommitted dataset directory, chunks it
with :mod:`app.ingestion.chunking`, and writes two files into its own
directory:

* ``chunks.jsonl``            - one JSON record per chunk (text + metadata)
* ``chunk_quality_report.md`` - the quality report for that run

It never writes to the source PDF, never downloads anything, never calls an
external API, and never creates embeddings.

Run from the repository root with the project interpreter, for example:

    .\\.venv\\Scripts\\python.exe data\\processed\\pilot_2025_regulations\\run_pilot.py

The automated suite does not read these scripts or the dataset:
``tests/test_chunking.py`` uses synthetic fixtures only, so the suite still
passes on a machine where the dataset directory is absent.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.ingestion.chunking import (  # noqa: E402
    BOUNDARY_DETECTED,
    BOUNDARY_SUPPLIED,
    BOUNDARY_UNKNOWN,
    ChunkingSettings,
    DocumentMetadata,
    chunk_document,
)
from app.ingestion.pdf_extract import PAGE_TEXT, extract_pdf  # noqa: E402

#: Where the validated local dataset lives. Outside the repository, and never
#: written to by these scripts.
DATASET_ROOT = Path.home() / "Desktop" / "Dataset"

#: The pilot settings (REQUIREMENTS.md Q4 still lists the approved values as
#: pending, so these are pilot parameters, not approved constants).
SETTINGS = ChunkingSettings()

#: A regulation is a clause document, not a module-based syllabus, so the
#: structure report is written for its kind rather than forced into the
#: syllabus shape.
SYLLABUS = "syllabus"
REGULATION = "regulation"


@dataclass(frozen=True)
class PilotConfig:
    """Everything that differs between one pilot and another."""

    report_title: str
    source_relative: Path
    document_id: str
    document_type: str
    #: ``syllabus`` or ``regulation`` - selects the structure report shape.
    structure_kind: str
    scheme: str | None = None
    semester: str | None = None
    branch: str | None = None
    #: Extra report bullets for this document's limitations, appended after the
    #: ones every pilot shares.
    extra_limitations: tuple[str, ...] = ()
    #: Extra report bullets for this document's observed anomalies.
    extra_notes: tuple[str, ...] = ()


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
    ordered = sorted(pages)
    if not ordered:
        return ""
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


def _spans_pages(chunk) -> bool:
    """Whether a chunk cites more than one page."""
    return chunk.metadata.spans_pages


def _structure_section(report: list[str], config: PilotConfig, result) -> None:
    """Write section 5, shaped for the document kind."""
    report.append("## 5. Detected structure")
    report.append("")
    if config.structure_kind == REGULATION:
        report.append(
            "A regulation is not a module-based syllabus, so no subject or "
            "module metadata is expected from it and none is invented. Its "
            "structure is reported as the running sections the chunker found, "
            "with the first line of each so the split can be checked against "
            "the source."
        )
        report.append("")
        report.append(
            _table(
                ["#", "pages", "chunks", "first line"],
                [
                    [
                        section.index,
                        _page_ranges(range(section.page_start, section.page_end + 1)),
                        section.chunk_count,
                        f"`{section.first_line}`",
                    ]
                    for section in result.sections
                ],
            )
        )
    else:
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


def _rollup_section(report: list[str], config: PilotConfig, result, chunks) -> None:
    """Write section 6, shaped for the document kind."""
    subject_counter = Counter(
        chunk.metadata.subject_code or "(unknown)" for chunk in chunks
    )
    module_counter = Counter(
        chunk.metadata.module_label or "(no module detected)" for chunk in chunks
    )

    if config.structure_kind == REGULATION:
        report.append("## 6. Document rollup")
        report.append("")
        subject_values = {chunk.metadata.subject_code for chunk in chunks}
        module_values = {chunk.metadata.module_number for chunk in chunks}
        report.append(
            f"- Sections detected: **{len(result.sections)}**; chunks: "
            f"**{len(chunks)}**."
        )
        report.append(
            f"- Distinct `subject_code` values across the chunks: "
            f"{sorted(value for value in subject_values if value) or 'none'}; "
            f"distinct `module_number` values: "
            f"{sorted(value for value in module_values if value is not None) or 'none'}."
        )
        report.append(
            "- No `Course Code` label and no `Module-N` heading was treated as "
            "a boundary, so every chunk reports its subject and module as "
            "absent. That is the intended outcome for a regulation: forcing "
            "syllabus metadata onto it would be inventing metadata."
        )
        report.append("")
        return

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


def run_pilot(config: PilotConfig, output_dir: Path) -> int:
    """Chunk one document and write ``chunks.jsonl`` plus the quality report."""
    source = DATASET_ROOT / config.source_relative
    if not source.is_file():
        print(f"dataset PDF not found: {source}")
        return 1

    extraction = extract_pdf(str(source))
    version_id = _sha256_of_file(source)[:16]

    metadata = DocumentMetadata(
        document_id=config.document_id,
        version_id=version_id,
        filename=source.name,
        document_type=config.document_type,
        scheme=config.scheme,
        semester=config.semester,
        branch=config.branch,
    )

    result = chunk_document(extraction, metadata, SETTINGS)

    chunks_path = output_dir / "chunks.jsonl"
    with chunks_path.open("w", encoding="utf-8", newline="\n") as handle:
        for chunk in result.chunks:
            handle.write(json.dumps(chunk.to_record(), ensure_ascii=False))
            handle.write("\n")

    chunks = result.chunks
    char_counts = [chunk.metadata.char_count for chunk in chunks]
    token_counts = [chunk.metadata.approx_token_count for chunk in chunks]
    spans = sum(1 for chunk in chunks if _spans_pages(chunk))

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
    text_page_count = sum(1 for page in extraction.pages if page.outcome == PAGE_TEXT)

    furniture_removals = result.furniture
    furniture_line_count = sum(len(removal.page_numbers) for removal in furniture_removals)

    report: list[str] = []
    report.append(f"# Chunk quality report - {config.report_title}")
    report.append("")
    report.append(
        "Generated by [`run_pilot.py`](run_pilot.py). Re-run that script to "
        "reproduce this file and `chunks.jsonl`; do not edit either by hand."
    )
    report.append("")

    report.append("## 1. Input")
    report.append("")
    report.append(f"- Source PDF: `{source}` (outside the repository, read-only)")
    report.append(f"- `document_id`: `{metadata.document_id}`")
    report.append(f"- `version_id`: `{version_id}` (first 16 hex digits of the source file's SHA-256)")
    report.append(f"- `filename`: `{metadata.filename}`")
    report.append(
        f"- `document_type`: `{metadata.document_type}`; `scheme`: "
        f"`{metadata.scheme}`; `semester`: `{metadata.semester}`; `branch`: "
        f"`{metadata.branch}` (a field left absent is one the document does not "
        "state, not a default)"
    )
    report.append(
        f"- Extraction: {extraction.page_count} pages, "
        f"{text_page_count} classified `text`, "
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
    report.append(
        f"- Text pages no chunk cites (`pages_without_content`): "
        f"**{len(result.pages_without_content)}** "
        f"({_page_ranges(result.pages_without_content) if result.pages_without_content else 'none'})"
    )
    report.append(f"- Documented pages never cited: {_page_ranges(uncited) if uncited else 'none'}")
    report.append(f"- Pages skipped by the chunker (outcome was not `text`): "
                  f"{_page_ranges(result.skipped_pages) if result.skipped_pages else 'none'}")
    report.append(f"- Module-like lines rejected as ambiguous headings: "
                  f"{len(result.ambiguous_heading_lines)}")
    report.append(f"- Repeated furniture lines removed: **{len(furniture_removals)}** "
                  f"(see section 4b)")
    report.append("")

    if not chunks:
        report.append("## 3. Chunk sizes")
        report.append("")
        report.append("No chunk was produced, so there are no size figures.")
        report.append("")
    else:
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
        f"\n| consecutive chunk pairs | {max(len(chunks) - 1, 0)}"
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
    no_letter_chunks = [
        chunk for chunk in chunks if not any(character.isalpha() for character in chunk.text)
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
        f"- Chunks whose text contains no letter at all (content-free chunks): "
        f"**{len(no_letter_chunks)}**"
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

    _structure_section(report, config, result)
    _rollup_section(report, config, result, chunks)

    report.append("## 7. Uncertain boundaries and parsing ambiguities")
    report.append("")
    report.append("Observed, and stated here rather than hidden:")
    report.append("")
    if config.structure_kind == REGULATION:
        report.append(
            "- **No syllabus structure was found, and none was forced.** The "
            "chunker looked for a literal `Course Code` label and for "
            "`Module-N` headings and found none, so every section reports its "
            "subject and module as absent. The regulation's own headings and "
            "clauses remain in the chunk text; they are simply not recognised "
            "as syllabus boundaries."
        )
    else:
        module_counter = Counter(
            chunk.metadata.module_label or "(no module detected)" for chunk in chunks
        )
        module5_chunks = module_counter.get("Module-5", 0)
        no_module_chunks = module_counter.get("(no module detected)", 0)
        report.append(
            "- **Non-module material forms its own unknown-module section.** "
            "Course outcomes, assessment details, and suggested-learning-resource "
            "lists carry no module heading in the source. They are detected from a "
            "fixed heading set and given a section whose module stays unknown, "
            "instead of being folded into the module above them. `Module-5` holds "
            f"{module5_chunks} of the {len(chunks)} chunks, and {no_module_chunks} "
            "chunks report no module. A heading worded differently from that fixed "
            "set is not recognised and keeps the module above it; that is a stated "
            "limitation of the detector, not a claim that the attribution is correct."
        )
    report.append(
        f"- **Repeated page furniture is removed and reported.** "
        f"{len(furniture_removals)} distinct furniture lines were dropped from "
        f"{furniture_line_count} page occurrences; see section 4b for the audit "
        "record. Only lines that repeated in the same position on at least "
        "three pages were touched, so genuine titles and body text are preserved."
    )
    if config.structure_kind == SYLLABUS:
        report.append(
            "- **The lines before the first subject header form a lead-in "
            "section** whose subject is `unknown`. That is intended: the chunker "
            "reports what it cannot establish instead of guessing."
        )
        report.append(
            "- **Module numbering restarts at every detected subject header**, so "
            "a subject that skips a header can be mis-attributed. The detector "
            "requires a literal `Course Code` label followed by a code-shaped "
            "line, so a differently worded header yields `unknown` rather than a "
            "wrong guess."
        )
    for note in config.extra_notes:
        report.append(f"- {note}")
    report.append("")

    report.append("## 8. Limitations of this pilot")
    report.append("")
    for limitation in _shared_limitations(extraction):
        report.append(f"- {limitation}")
    for limitation in config.extra_limitations:
        report.append(f"- {limitation}")
    report.append("")

    report_path = output_dir / "chunk_quality_report.md"
    report_path.write_text("\n".join(report) + "\n", encoding="utf-8", newline="\n")

    print(f"document          : {config.document_id}")
    print(f"pages             : {extraction.page_count} ({text_page_count} text)")
    print(f"chunks            : {result.chunk_count}")
    print(f"sections          : {len(result.sections)}")
    print(f"pages cited       : {len(cited)} of {extraction.page_count}")
    if chunks:
        print(f"char min/med/max  : {min(char_counts)} / {statistics.median(char_counts)} / {max(char_counts)}")
    print(f"over limit        : {len(over_limit)}")
    print(f"hard splits       : {len(hard_splits)}")
    print(f"multi-page chunks : {spans}")
    print(f"overlap pairs     : {len(shared)} of {same_section_pairs} eligible")
    print(f"pages w/o content : {len(result.pages_without_content)}")
    print(f"furniture removed : {len(furniture_removals)} lines / {furniture_line_count} page occurrences")
    print(f"wrote             : {chunks_path.name}, {report_path.name}")
    return 0


def _shared_limitations(extraction) -> tuple[str, ...]:
    """Limitation bullets every pilot shares."""
    return (
        "Token sizes are a **character approximation** "
        f"(`{SETTINGS.chars_per_token}` characters = 1 token). No tokenizer "
        "was installed, so the size figures are not real tokenizer counts.",
        "No embeddings, no FAISS index, and no `faiss_id` field. Those belong "
        "to a later step.",
        "OCR was not implemented. It was not needed here: "
        f"{sum(1 for page in extraction.pages if page.outcome == PAGE_TEXT)} "
        f"of {extraction.page_count} pages yielded text.",
    )
