"""Pilot chunking run for the 2025 VTU B.E./B.Tech. regulations.

This script is the reproducible driver behind the two files next to it:

* ``chunks.jsonl``            - one JSON record per chunk (text + metadata)
* ``chunk_quality_report.md`` - the quality report for this run

The work itself is in ``../pilot_common.py``; this file only names the document.

Run from the repository root with the project interpreter:

    .\\.venv\\Scripts\\python.exe data\\processed\\pilot_2025_regulations\\run_pilot.py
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
    report_title="2025 VTU B.E./B.Tech. regulations",
    source_relative=Path("Regulations") / "B.E.B.Tech2025.pdf",
    document_id="vtu-2025-regulations-be-btech",
    document_type="regulation",
    structure_kind=REGULATION,
    # scheme/semester/branch stay absent: a regulation is not a semester
    # syllabus, and the fields the document does not state are left absent
    # rather than defaulted (FR-META-02).
    extra_notes=(
        "**A running header survives at the top of every page, and is left in "
        "place.** This document prints `Visvesvaraya Technological University, "
        "Belagavi` and the regulations title as the first lines of every page. "
        "The furniture pass removes a leading line only when it looks like an "
        "annexure or template label, so a plain repeated running header is not "
        "removed. The same decision applies to the 2022 regulations PDF and is "
        "left to the project owner rather than taken silently here.",
        "**The final line of every page is the cover's `22052026` token.** It "
        "repeats in the last-line position on every page, so it is removed as "
        "a footer stamp and listed in section 4b. The token is not a date "
        "whose meaning this run can verify; it is removed only because it is "
        "repeated furniture carrying no clause text.",
    ),
    extra_limitations=(
        "The regulatory status of this document is **unverified**. The cover "
        "reads `VTU Regulations Governing the UG Programmes B.E. and B.Tech. - "
        "2025`, but no notification number and no effective date appear in the "
        "extracted text, and clause 1.3 states the regulations `come into "
        "force with effect from the date of their notification`. Nothing here "
        "establishes that they are in force, so the `effective_date` field is "
        "absent (SRC-05).",
        "`scheme` and `semester` are absent by design. Copying the syllabus "
        "scheme onto a regulation would be inventing metadata.",
    ),
)


if __name__ == "__main__":
    raise SystemExit(run_pilot(CONFIG, PILOT_DIR))
