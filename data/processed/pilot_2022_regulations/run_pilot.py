"""Pilot chunking run for the 2022 VTU B.E./B.Tech. regulations.

This script is the reproducible driver behind the two files next to it:

* ``chunks.jsonl``            - one JSON record per chunk (text + metadata)
* ``chunk_quality_report.md`` - the quality report for this run

The work itself is in ``../pilot_common.py``; this file only names the document.

Run from the repository root with the project interpreter:

    .\\.venv\\Scripts\\python.exe data\\processed\\pilot_2022_regulations\\run_pilot.py
"""

from __future__ import annotations

import sys
from pathlib import Path

PILOT_DIR = Path(__file__).resolve().parent
PROCESSED_DIR = PILOT_DIR.parent
REPO_ROOT = PROCESSED_DIR.parent.parent
for _path in (REPO_ROOT, PROCESSED_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from pilot_common import REGULATION, PilotConfig, run_pilot  # noqa: E402

CONFIG = PilotConfig(
    report_title="2022 VTU B.E./B.Tech. regulations",
    source_relative=(
        Path("Regulations") / "Regulations-Clr-BE-BTECH-2022-611-02052023.pdf"
    ),
    document_id="vtu-2022-regulations-be-btech",
    document_type="regulation",
    structure_kind=REGULATION,
    # scheme/semester/branch stay absent: a regulation is not a semester
    # syllabus, and the fields the document does not state are left absent
    # rather than defaulted (FR-META-02).
    extra_notes=(
        "**A running header survives at the top of every page, and is left in "
        "place.** This document prints `Visvesvaraya Technological University`, "
        "the regulations title, and `VTU, Belagavi` as the first lines of every "
        "page. The furniture pass removes a leading line only when it looks "
        "like an annexure or template label, so a plain repeated running "
        "header is not removed. Removing it would need a general rule for "
        "repeated leading lines, which would also change the two already "
        "validated syllabus pilots; that decision is left to the project owner "
        "rather than taken silently here.",
    ),
    extra_limitations=(
        "The regulatory status of this document is **unverified**. The title "
        "page reads `Visvesvaraya Technological University (Award of Bachelor "
        "of Engineering/Technology Degree) Regulations, 2022`, but no source "
        "URL and no stated publication date appear in the extracted text, so "
        "nothing here establishes that it is in force or supersedes another "
        "version. The `effective_date` field is therefore absent (SRC-05).",
        "`scheme` and `semester` are absent by design. Copying the syllabus "
        "scheme onto a regulation would be inventing metadata.",
    ),
)


if __name__ == "__main__":
    raise SystemExit(run_pilot(CONFIG, PILOT_DIR))
