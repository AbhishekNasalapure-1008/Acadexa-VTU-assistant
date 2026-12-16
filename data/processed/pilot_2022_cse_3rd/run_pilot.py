"""Pilot chunking run for the 2022-scheme 3rd-semester syllabus.

This script is the reproducible driver behind the two files next to it:

* ``chunks.jsonl``            - one JSON record per chunk (text + metadata)
* ``chunk_quality_report.md`` - the quality report for this run

The work itself is in ``../pilot_common.py``; this file only names the document.

Run from the repository root with the project interpreter:

    .\\.venv\\Scripts\\python.exe data\\processed\\pilot_2022_cse_3rd\\run_pilot.py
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

from pilot_common import SYLLABUS, PilotConfig, run_pilot  # noqa: E402

CONFIG = PilotConfig(
    report_title="2022-scheme 3rd-semester syllabus",
    source_relative=Path("Syllabus") / "2022-scheme" / "3rd_sem_syllabi.pdf",
    document_id="vtu-2022-scheme-sem3-syllabus",
    document_type="syllabus",
    structure_kind=SYLLABUS,
    scheme="2022",
    semester="3",
    # branch is deliberately absent: the document body never states it, and a
    # value that was not read from the document would be invented (FR-META-02).
    extra_notes=(
        "**This document's footer is not one stamp but two.** Some pages end "
        "with a dotted date (`15.09.2023`) and the rest with the same stamp "
        "carrying stray punctuation in front (`@# 16032024`). Both repeat in "
        "the final-line position on well over three pages, so both are "
        "removed and listed separately in section 4b.",
        "**Practical/lab course pages are part of this document and are "
        "chunked like any other page.** They are not separated into their own "
        "document type, and the same subject/module rules apply to them.",
    ),
    extra_limitations=(
        "The `Course Code` + `Semester` subject-header rule was written "
        "against the observed layouts of the 2022-scheme 5th-semester and "
        "2025-scheme 3rd-semester syllabi. This document was read with it "
        "unchanged, so any subject this run reports as `unknown` is a layout "
        "the rule does not cover rather than a subject that is absent.",
    ),
)


if __name__ == "__main__":
    raise SystemExit(run_pilot(CONFIG, PILOT_DIR))
