"""The Flask application: serves the interface and connects the API to the pipeline.

This is the web layer. It serves the existing frontend from ``app/templates`` and
``app/static`` and exposes the three read-only endpoints the interface needs plus
the answer endpoint it calls.

``POST /api/ask`` is connected. It retrieves candidate chunks with
:class:`app.retrieval.search.Retriever`, using only the academic context the
student explicitly selected, then asks
:class:`app.generation.gemini.GeminiGenerator` to answer from that evidence
alone, and returns the answer together with the citations the generator resolved
from the chunks the retriever actually returned. Both layers are imported
lazily, on the first question, so the server still starts — and still serves the
interface and the read-only endpoints — when FAISS, the embedding model or the
generation SDK is not installed.

Context is a filter, never an assumption. A value the student did not select is
not applied, so a question asked with nothing selected is not silently narrowed
to a scheme the index would then match nothing for, and a regulation document
(which records no scheme, semester or branch) is not excluded by a filter the
student never asked for (REQUIREMENTS.md FR-CTX-03, section 5.2). When a value
*is* selected it is applied before ranking by the retriever itself (FR-RET-01).

Secrets stay server-side: the API key is read and used inside
:mod:`app.generation` and is never stored, logged or returned, and nothing here
reads it.

When generation fails, one line is logged so an operator can tell a transient
model outage from a misconfiguration: a fixed event name, the exception's class
name, the SDK's documented HTTP status when there is one, and a category drawn
from a fixed vocabulary. Nothing else is logged — no exception message, no
representation, no traceback, no prompt, no retrieved text, no response body and
no environment value — so a failure can be diagnosed without any risk of a log
entry carrying a secret or a student's question.

Scope boundaries: no retrieval algorithm, no chunking, no indexing and no prompt.
This module reads the index *metadata* for its read-only endpoints and delegates
retrieval and generation to their own modules; it loads no FAISS vectors and no
embedding model itself.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from pathlib import Path
from typing import Callable, Iterable, Mapping

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import BadRequest

from app.semester_context import SemesterConfirmations, question_semesters
from app.indexing.vector_index import (
    DEFAULT_INDEX_DIR,
    ENTRIES_FILENAME,
    MANIFEST_FILENAME,
)

#: The package directory. The template and static folders are resolved from it,
#: so the server finds them no matter which directory it is started from.
PACKAGE_DIR = Path(__file__).resolve().parent

#: The context fields the interface asks about, in the order it shows them.
#: These are the same fields :class:`app.retrieval.search.MetadataFilter` may
#: constrain, which is why they are what the interface is offered.
CONTEXT_FIELDS = ("scheme", "branch", "semester")

#: The leading option: no context chosen. It matches the placeholder the
#: interface already renders from its own fixtures.
NOT_SET_LABEL = "Not set"

#: How many chunks are retrieved per question. The number is fixed rather than
#: taken from the request so a caller cannot ask for the whole corpus; the
#: retriever returns fewer when fewer match.
DEFAULT_TOP_K = 5

#: The message returned when generation cannot be attempted because the server
#: is not configured for it. It deliberately does not name the environment
#: variable the key lives in, so a response can never hint at, or be used to
#: probe for, the secret's name.
GENERATION_UNAVAILABLE_MESSAGE = (
    "Answer generation is not available on this server, so the question could "
    "not be answered. No answer has been guessed in its place."
)


# --------------------------------------------------------------------------- #
# Generation-failure diagnostics
# --------------------------------------------------------------------------- #
# A failure is logged as one fixed event carrying four fields and nothing else:
# the event name, the exception's class name, the HTTP status when the SDK
# documents one, and a conservative category. No exception message, no
# representation, no traceback, no request or response data and no environment
# value is ever written, because none of them can be shown to be free of a
# secret or of a student's text.

#: The fixed event name every generation failure is logged under, so records
#: can be filtered on it without matching any other log line.
GENERATION_FAILURE_EVENT = "generation-failure"

#: The statuses whose meaning is documented and unambiguous: the request was
#: not authenticated, or it exceeded the account's rate limit.
AUTHENTICATION_STATUSES = frozenset({401, 403})
QUOTA_STATUSES = frozenset({429})

#: The categories a failure can be placed in. Each is a conclusion drawn from a
#: fact — the SDK's documented status, or one of our own error classes whose
#: meaning is fixed. ``CATEGORY_UNKNOWN`` is the answer whenever that fact is
#: not available: a category inferred from a message or a class name would be a
#: guess, and a wrong category is worse than an honest "unknown".
CATEGORY_AUTHENTICATION = "authentication"
CATEGORY_QUOTA = "quota"
CATEGORY_UNAVAILABLE = "unavailable"
CATEGORY_INVALID_RESPONSE = "invalid-response"
CATEGORY_UNKNOWN = "unknown"


def _sdk_api_error_type():
    """``google.genai.errors.APIError``, or ``None`` when the SDK is absent.

    Imported on demand so this module — and the read-only endpoints — still work
    in an interpreter without the generation SDK, where there is simply no
    documented status to read.
    """
    try:
        from google.genai import errors as genai_errors
    except Exception:  # noqa: BLE001 - the SDK need not be installed at all
        return None
    error_type = getattr(genai_errors, "APIError", None)
    return error_type if isinstance(error_type, type) else None


def documented_status_code(exc: BaseException) -> int | None:
    """The HTTP status the GenAI SDK documents for a failed call, if there is one.

    Only ``google.genai.errors.APIError.code`` is read, and only from an
    instance of that documented type — the adapter chains the SDK's own error as
    the cause of its :class:`~app.generation.gemini.GenerationAPIError`, so the
    documented object is what is found. No other attribute of any exception is
    touched: an undocumented one could hold a URL, a header or a response body.
    ``None`` means there is no reliable status, which is reported as ``unknown``
    rather than guessed at.
    """
    error_type = _sdk_api_error_type()
    if error_type is None:
        return None
    for candidate in (exc, getattr(exc, "__cause__", None)):
        if isinstance(candidate, error_type):
            code = getattr(candidate, "code", None)
            if isinstance(code, int) and not isinstance(code, bool):
                return code
    return None


def safe_error_class_name(exc: BaseException) -> str:
    """The exception's class name as a bare identifier, or ``unknown``.

    Only the class name is taken, never the module path, the message or the
    representation. A name that is not a plain identifier is replaced rather
    than echoed, so nothing that reached the exception can pass through here
    into the log.
    """
    name = type(exc).__name__
    if isinstance(name, str) and name.isidentifier() and len(name) <= 64:
        return name
    return CATEGORY_UNKNOWN


def generation_failure_category(exc: BaseException, status_code: int | None) -> str:
    """A conservative category for a generation failure.

    A category is returned only for a fact that can be established: the SDK's
    documented HTTP status, or our own response-shape error, which is raised
    only when the model's answer could not be parsed into the required object.
    Everything else — a missing key, a missing SDK, an unreadable status — is
    ``unknown``.
    """
    if status_code is not None:
        if status_code in AUTHENTICATION_STATUSES:
            return CATEGORY_AUTHENTICATION
        if status_code in QUOTA_STATUSES:
            return CATEGORY_QUOTA
        if 500 <= status_code < 600:
            # The SDK documents this range as a server-side error, which is the
            # service being temporarily unable to handle the request.
            return CATEGORY_UNAVAILABLE
        return CATEGORY_UNKNOWN

    try:
        from app.generation.gemini import GenerationResponseError
    except Exception:  # noqa: BLE001 - any import failure leaves us without a fact
        return CATEGORY_UNKNOWN
    if isinstance(exc, GenerationResponseError):
        return CATEGORY_INVALID_RESPONSE
    return CATEGORY_UNKNOWN


def log_generation_failure(
    logger: logging.Logger, stage: str, exc: BaseException
) -> None:
    """Log one generation failure as a fixed event, sanitized to four fields.

    ``stage`` is one of this module's own fixed tokens, never a value taken from
    a request. The record is written through the logging call's own arguments —
    no exception object is passed — so no traceback, no message and no
    representation can accompany it.
    """
    status_code = documented_status_code(exc)
    logger.error(
        "%s stage=%s error_class=%s status_code=%s category=%s",
        GENERATION_FAILURE_EVENT,
        stage,
        safe_error_class_name(exc),
        status_code if status_code is not None else CATEGORY_UNKNOWN,
        generation_failure_category(exc, status_code),
    )


# --------------------------------------------------------------------------- #
# Pipeline construction (lazy, so the server starts without FAISS or the SDK)
# --------------------------------------------------------------------------- #


def default_retriever_factory(index_dir: str | Path | None = None) -> Callable[[], object]:
    """Build the retriever used to answer questions, on demand.

    The import lives here rather than at module scope so that importing this
    module — and serving the interface and the read-only endpoints — does not
    require FAISS or the embedding model. Only a question needs them, and the
    failure is reported as a response rather than at start-up.
    """

    def build():
        from app.retrieval.search import (
            DEFAULT_CANONICAL_DIR,
            DEFAULT_INDEX_DIR as SEARCH_DEFAULT_INDEX_DIR,
            Retriever,
        )

        directory = Path(index_dir) if index_dir is not None else SEARCH_DEFAULT_INDEX_DIR
        return Retriever(directory, DEFAULT_CANONICAL_DIR)

    return build


def default_generator_factory() -> object:
    """Build the answer generator, on demand.

    The generator reads the API key from the server environment (with the
    repository-root ``.env`` as a fallback) when it is constructed, so it is
    built here, once, at the first question, and never at start-up.
    """
    from app.generation.gemini import GeminiGenerator

    return GeminiGenerator()


def generation_error_types() -> dict | None:
    """The generation error classes, imported lazily.

    ``ask`` has to catch a model failure and report it as a failure, which needs
    :class:`app.generation.gemini.GenerationError`. Importing the generation
    package at module scope would make the whole server depend on the SDK's
    import graph at start-up, so it is imported here instead, on the first
    question. ``None`` means the package could not be imported at all, which
    ``ask`` reports as generation being unavailable rather than as a failure to
    answer.
    """
    try:
        from app.generation.gemini import GenerationError
    except Exception:  # noqa: BLE001 - any import failure means "not available"
        return None
    return {"GenerationError": GenerationError}


def context_filters(context: object, filter_class):
    """Metadata filters from the academic context the student selected.

    Only a value that was actually selected becomes a constraint; a value that
    is absent, empty or not a string is left unconstrained. Nothing is assumed,
    so "no context selected" retrieves across the whole index instead of being
    narrowed to a scheme the student never chose.
    """
    selected = context if isinstance(context, Mapping) else {}

    def chosen(name: str) -> str | None:
        value = selected.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    return filter_class(
        scheme=chosen("scheme"),
        branch=chosen("branch"),
        semester=chosen("semester"),
    )


# --------------------------------------------------------------------------- #
# Index metadata (read-only; no FAISS and no embedding model)
# --------------------------------------------------------------------------- #


def read_index_entries(index_dir: str | Path | None = None) -> list[dict]:
    """The index metadata rows, in ``faiss_id`` order.

    Only ``entries.jsonl`` is read. The vectors are never loaded, so this needs
    neither FAISS nor the embedding model, and the server can start without
    them.
    """
    directory = Path(index_dir) if index_dir is not None else DEFAULT_INDEX_DIR
    path = directory / ENTRIES_FILENAME
    if not path.is_file():
        raise FileNotFoundError(
            f"the index metadata is missing at {path}; build the index first"
        )
    entries: list[dict] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


def read_index_manifest(index_dir: str | Path | None = None) -> dict:
    """The index manifest, for the health summary.

    It records the metric, the vector count and the embedding model, which are
    what a caller needs to know the index is the right one. No document text and
    no path is exposed from it.
    """
    directory = Path(index_dir) if index_dir is not None else DEFAULT_INDEX_DIR
    path = directory / MANIFEST_FILENAME
    if not path.is_file():
        raise FileNotFoundError(f"the index manifest is missing at {path}")
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Context options, derived from the indexed metadata
# --------------------------------------------------------------------------- #


def _option_label(field: str, value: str) -> str:
    """A human label for one recorded value."""
    if field == "scheme":
        return f"{value} scheme"
    if field == "semester":
        return f"Semester {value}"
    return value


def _recorded_values(rows: Iterable[Mapping], field: str) -> list[str]:
    """The distinct values the index actually records for one field.

    A value is offered only because a chunk records it. An absent value is not
    an option: offering one would let the interface ask a question that matches
    nothing.
    """
    seen = {str(row[field]) for row in rows if row.get(field) not in (None, "")}
    return sorted(seen)


def _document_summary(rows: Iterable[Mapping]) -> list[dict]:
    """One entry per indexed document, grouped by ``document_id``.

    Grouping by ``document_id`` rather than by filename is deliberate: two
    different documents can share a filename, and reporting them as one would
    misstate what is indexed.
    """
    documents: dict = {}
    for row in rows:
        key = row.get("document_id")
        document = documents.setdefault(
            key,
            {
                "document_id": key,
                "filename": row.get("filename"),
                "document_type": row.get("document_type"),
                "scheme": row.get("scheme"),
                "semester": row.get("semester"),
                "branch": row.get("branch"),
                "chunk_count": 0,
            },
        )
        document["chunk_count"] += 1
    return [documents[key] for key in sorted(documents, key=str)]


def _syllabus_contexts(rows: Iterable[Mapping]) -> list[dict]:
    """The scheme/semester pairs that syllabus chunks really exist for."""
    pairs = {
        (str(row.get("scheme")), str(row.get("semester")))
        for row in rows
        if row.get("document_type") == "syllabus"
        and row.get("scheme") is not None
        and row.get("semester") is not None
    }
    return [{"scheme": scheme, "semester": semester} for scheme, semester in sorted(pairs)]


REGULATION_TERMS = re.compile(
    r"\b(regulations?|rules?|eligibility|attendance|promotion|backlogs?|ordinances?)\b", re.I
)


def is_syllabus_question(question: str) -> bool:
    """Apply syllabus availability checks to curricular requests, not academic rules."""
    if REGULATION_TERMS.search(question):
        return False
    return bool(re.search(
        r"\b(syllabus|syllabi|curricul(?:um|a)|subjects?|courses?|modules?|topics?|units?)\b"
        r"|\b(?:study|taught|covered)\b|\b[A-Z]{2,5}\d{3}[A-Z]?\b", question, re.I
    ))


def build_context_options(entries: Iterable[Mapping]) -> dict:
    """The context choices, derived from the index rather than assumed.

    Each field is offered only with the values chunks record, and every reason a
    context is *not* offered is stated in ``notes`` rather than left to be
    discovered by a failed question.
    """
    rows = [row for row in entries if isinstance(row, Mapping)]

    options: dict = {
        field: [{"value": "", "label": NOT_SET_LABEL}]
        + [
            {"value": value, "label": _option_label(field, value)}
            for value in _recorded_values(rows, field)
        ]
        for field in CONTEXT_FIELDS
    }

    schemes = _recorded_values(rows, "scheme")
    semesters = _recorded_values(rows, "semester")
    branches = _recorded_values(rows, "branch")
    syllabus_contexts = _syllabus_contexts(rows)
    regulation_chunks = sum(1 for row in rows if row.get("document_type") == "regulation")
    syllabus_chunks = sum(1 for row in rows if row.get("document_type") == "syllabus")

    if not rows:
        notes = {
            "index": "no chunks are recorded, so no context can be offered",
        }
    else:
        if branches:
            branch_note = f"the indexed branches are {', '.join(branches)}"
        else:
            branch_note = (
                'no indexed chunk records a branch, so only "Not set" is offered; '
                "any branch value would match nothing"
            )
        notes = {
            "branch": branch_note,
            "semester": (
                f"the indexed semesters are {', '.join(semesters)}; any other "
                "semester, including semester 6, is not indexed and is not offered"
            )
            if semesters and "6" not in semesters
            else (
                f"the indexed semesters are {', '.join(semesters)}"
                if semesters
                else "no indexed chunk records a semester"
            ),
            "scheme": (
                f"the indexed schemes are {', '.join(schemes)}; a scheme is "
                "recorded only on syllabus chunks"
            )
            if schemes
            else "no indexed chunk records a scheme",
            "regulations": (
                "regulation documents record no scheme, semester or branch, so "
                "these filters do not apply to them; applying them would exclude "
                "every regulation chunk"
            ),
        }

    options["indexed"] = {
        "chunks": len(rows),
        "syllabus_chunks": syllabus_chunks,
        "regulation_chunks": regulation_chunks,
        "documents": len({row.get("document_id") for row in rows}),
    }
    options["syllabus_contexts"] = syllabus_contexts
    options["documents"] = _document_summary(rows)
    options["notes"] = notes
    return options


# --------------------------------------------------------------------------- #
# Application
# --------------------------------------------------------------------------- #


def create_app(
    index_dir: str | Path | None = None,
    *,
    retriever_factory: Callable[[], object] | None = None,
    generator_factory: Callable[[], object] | None = None,
) -> Flask:
    """Build the Flask application.

    The index metadata is read once, here, so every read-only request is answered
    from one snapshot. The retriever and the generator are *not* built here: each
    is constructed on the first question, through the factory, so the server
    starts without FAISS, the embedding model or the generation SDK. If the
    artifacts are missing the application still starts and the endpoints that
    need them report it, so ``GET /`` keeps working.

    ``retriever_factory`` and ``generator_factory`` exist so tests can supply
    stand-ins and so no automated run needs FAISS, an embedding model, a key or a
    network call. When they are omitted, the real retriever and the real Gemini
    adapter are built lazily.
    """
    app = Flask(
        __name__,
        template_folder=str(PACKAGE_DIR / "templates"),
        static_folder=str(PACKAGE_DIR / "static"),
    )

    confirmations = SemesterConfirmations()
    state: dict = {
        "entries": None,
        "manifest": None,
        "available": False,
        # Built on first use; ``None`` means "not built yet".
        "retriever": None,
        "generator": None,
    }
    try:
        state["entries"] = read_index_entries(index_dir)
        state["manifest"] = read_index_manifest(index_dir)
        state["available"] = True
    except (OSError, ValueError):
        # A missing or malformed artifact is reported by the endpoints that need
        # it. The reason is deliberately not echoed: it names a local path.
        state["available"] = False
    app.extensions["acadexa"] = state

    build_retriever = retriever_factory or default_retriever_factory(index_dir)
    build_generator = generator_factory or default_generator_factory

    def get_retriever():
        """The retriever, built once. A failed build is retried next time."""
        if state["retriever"] is None:
            state["retriever"] = build_retriever()
        return state["retriever"]

    def get_generator():
        """The generator, built once. A failed build is retried next time."""
        if state["generator"] is None:
            state["generator"] = build_generator()
        return state["generator"]

    def index_unavailable():
        """A 503 for the endpoints that cannot be answered without the index."""
        return (
            jsonify(
                error="index-unavailable",
                message=(
                    "The index metadata is not available, so this endpoint cannot "
                    "be answered. Build the index (or point the server at it) and "
                    "try again."
                ),
            ),
            503,
        )

    def invalid_request(message: str):
        """A 400 for a request that does not match the endpoint's contract."""
        return jsonify(error="invalid-request", message=message), 400

    def log_failure(stage: str, exc: Exception):
        """Log a generation failure safely, without exposing secrets or data."""
        log_generation_failure(app.logger, stage, exc)

    # -- Pages ------------------------------------------------------------ #

    @app.get("/")
    def frontend():
        """Serve the existing interface.

        The interface requests its data from the endpoints below; serving the
        files from Flask only changes where they come from.
        """
        return render_template("index.html")

    # -- API -------------------------------------------------------------- #

    @app.get("/api/health")
    def health():
        """A status response with no secrets and no local paths."""
        manifest = state["manifest"] or {}
        embedding = manifest.get("embedding") or {}
        return jsonify(
            status="ok" if state["available"] else "degraded",
            index={
                "available": state["available"],
                "metric": manifest.get("metric"),
                "vector_count": manifest.get("vector_count"),
                "dimension": manifest.get("dimension"),
                "model_id": embedding.get("model_id"),
            },
            answer={
                # True when the answer endpoint is wired and the index it needs is
                # present. Whether a question can actually be answered also
                # depends on the generation key, which is checked per request and
                # is deliberately not probed here.
                "available": state["available"],
                "reason": (
                    "grounded answers are served from POST /api/ask; a question "
                    "needs the retrieval index and a generation key configured on "
                    "the server at request time"
                )
                if state["available"]
                else (
                    "the retrieval index is not available, so POST /api/ask cannot "
                    "answer questions"
                ),
            },
        )

    @app.get("/api/context-options")
    def context_options():
        """The context choices the indexed documents actually support."""
        if state["entries"] is None:
            return index_unavailable()
        return jsonify(build_context_options(state["entries"]))

    @app.post("/api/ask")
    def ask():
        """Answer a question from the indexed documents, with citations.

        The request is validated, then the question is retrieved against the
        index using only the academic context the student selected, and the
        generator answers from the chunks the retriever returned. The citations
        are the ones the generator resolved from those chunks, so a document or
        page the retriever did not supply can never appear. When retrieval
        returns nothing the generator refuses without a model call, and that
        refusal is returned as an outcome rather than as an error.
        """
        if state["entries"] is None:
            return index_unavailable()
        if not request.is_json:
            return invalid_request(
                "POST /api/ask expects a JSON body (Content-Type: application/json)."
            )
        try:
            payload = request.get_json(silent=False)
        except BadRequest:
            return invalid_request("The request body is not valid JSON.")
        if not isinstance(payload, dict):
            return invalid_request(
                'The request body must be a JSON object with a "question".'
            )
        question = payload.get("question")
        if not isinstance(question, str) or not question.strip():
            return invalid_request('A non-empty "question" string is required.')
        question = question.strip()

        context = payload.get("context")
        if context is not None and not isinstance(context, Mapping):
            return invalid_request('"context" must be an object when it is present.')

        selected_fields = context_filters(context, dict)
        applied = {key: value for key, value in selected_fields.items() if value is not None}
        selected = selected_fields["semester"]
        scheme = selected_fields["scheme"]
        requested = question_semesters(question)
        generation_question = question
        confirmed = "confirmation" in payload
        if confirmed:
            if not confirmations.consume(payload["confirmation"], question, applied):
                return invalid_request("Semester confirmation is invalid or expired. Submit the question again.")
            generation_question = (
                f"{question}\n\nThe student explicitly confirmed Semester {selected} "
                "for this question. Answer only for that semester using the supplied evidence."
            )
        syllabus = is_syllabus_question(question)
        if (syllabus and context and context.get("scheme") and context.get("semester")
                and (not isinstance(context["scheme"], str) or not isinstance(context["semester"], str))):
            return invalid_request("Supply scheme and semester as strings or leave them unset.")
        pairs = _syllabus_contexts(state["entries"]) if syllabus else []
        semesters = {p["semester"] for p in pairs if not scheme or p["scheme"] == scheme}
        # The selection and any explicit retry must pass the same availability check.
        target = selected or (requested[0] if len(requested) == 1 else None)
        if syllabus and target and target not in semesters:
            return jsonify(
                status="context-unavailable", filters=applied, available_contexts=pairs,
                message=("The syllabus for " + (f"Scheme {scheme}, " if scheme else "") +
                         f"Semester {target} is not currently indexed. Choose an available academic context."),
            )
        if not confirmed and (len(requested) > 1 or (requested and selected and selected != requested[0])):
            if selected and not (selected.isascii() and selected.isdecimal() and len(selected) <= 2):
                return invalid_request("Select a numeric semester to clarify this question.")
            choices = list(dict.fromkeys(([selected] if selected else []) + requested))
            if len(requested) == 1:
                message = f"You selected Semester {selected}, but your question asks for Semester {requested[0]}."
            else:
                message = "Your question mentions multiple semesters: " + ", ".join(requested) + "."
            unavailable = [value for value in choices if syllabus and value not in semesters]
            if unavailable:
                message += " No syllabus is currently indexed for Semester " + ", ".join(unavailable)
                message += (f" under Scheme {scheme}." if scheme else ".")
                choices = [value for value in choices if value not in unavailable]
            return jsonify(
                status="needs-context", selected_semester=selected, requested_semesters=requested,
                regulation_context=bool(REGULATION_TERMS.search(question)),
                message=message + " Which semester should I use?",
                choices=confirmations.offer(question, applied, choices) if choices else [],
            )

        # A broad syllabus can differ by both fields. Keep unset selections
        # visible until the student resolves a material ambiguity.
        if syllabus and not confirmed and (not scheme or not selected) and re.search(
            r"\b(syllabus|syllabi|curriculum|curricula)\b", question, re.I
        ):
            candidates = [p for p in pairs if (not scheme or p["scheme"] == scheme)
                          and (not target or p["semester"] == target)]
            if len(candidates) != 1 or (target and not selected):
                message = ("Choose the indexed scheme and semester for this syllabus."
                           if candidates else "No syllabus is currently indexed for this selection.")
                return jsonify(status="select-context" if candidates else "context-unavailable",
                               message=message, filters=applied, available_contexts=candidates)

        # -- Retrieval ---------------------------------------------------- #
        try:
            from app.retrieval.search import MetadataFilter

            filters = MetadataFilter(**applied)
            retriever = get_retriever()
        except Exception:
            # The error text is not echoed: it can name a local path or a missing
            # package. The caller needs to know the question was not answered.
            return (
                jsonify(
                    error="retrieval-unavailable",
                    message=(
                        "The retrieval index could not be opened on this server, so "
                        "the question could not be searched. No answer has been "
                        "guessed in its place."
                    ),
                ),
                503,
            )

        try:
            chunks = retriever.search(question, top_k=DEFAULT_TOP_K, filters=filters)
        except Exception:
            return (
                jsonify(
                    error="retrieval-failed",
                    message=(
                        "The question could not be searched against the indexed "
                        "documents. No answer has been guessed in its place."
                    ),
                ),
                502,
            )

        evidence_count = len(chunks)

        # -- Generation --------------------------------------------------- #
        errors = generation_error_types()
        if errors is None:
            return (
                jsonify(
                    error="generation-unavailable",
                    message=GENERATION_UNAVAILABLE_MESSAGE,
                    filters=applied,
                    evidence_count=evidence_count,
                ),
                503,
            )

        try:
            generator = get_generator()
        except Exception as exc:
            log_failure("setup", exc)
            return (
                jsonify(
                    error="generation-unavailable",
                    message=GENERATION_UNAVAILABLE_MESSAGE,
                    filters=applied,
                    evidence_count=evidence_count,
                ),
                503,
            )

        try:
            answer = generator.generate(generation_question, chunks)
        except errors["GenerationError"] as exc:
            log_failure("generation", exc)
            # A model failure is not a refusal: the question is unanswered, and it
            # is reported as a failure so the interface shows the error state
            # rather than an answer it does not have.
            return (
                jsonify(
                    error="generation-failed",
                    message=(
                        "The answer could not be generated from the retrieved "
                        "documents. No answer has been guessed in its place."
                    ),
                    filters=applied,
                    evidence_count=evidence_count,
                ),
                502,
            )
        except Exception as exc:
            log_failure("generation", exc)
            return (
                jsonify(
                    error="generation-failed",
                    message=(
                        "The answer could not be generated from the retrieved "
                        "documents. No answer has been guessed in its place."
                    ),
                    filters=applied,
                    evidence_count=evidence_count,
                ),
                502,
            )

        if answer.insufficient_evidence:
            # A refusal is an outcome, not an error: it is a 200 with no
            # citations, and the interface renders it in the no-evidence state.
            return (
                jsonify(
                    status="no-evidence",
                    message=answer.answer,
                    model=answer.model,
                    filters=applied,
                    evidence_count=evidence_count,
                ),
                200,
            )

        return (
            jsonify(
                status="answered",
                question=question,
                answer=answer.answer,
                model=answer.model,
                citations=[dict(citation) for citation in answer.citations],
                rejected_labels=list(answer.rejected_labels),
                filters=applied,
                evidence_count=evidence_count,
            ),
            200,
        )

    # -- Errors ----------------------------------------------------------- #

    def api_request() -> bool:
        return request.path.startswith("/api/")

    @app.errorhandler(404)
    def not_found(error):
        if api_request():
            return (
                jsonify(
                    error="not-found",
                    message=f"No API endpoint matches {request.path}.",
                ),
                404,
            )
        return error.get_response()

    @app.errorhandler(405)
    def method_not_allowed(error):
        if api_request():
            body = {
                "error": "method-not-allowed",
                "message": f"{request.method} is not allowed for {request.path}.",
            }
            allowed = sorted(getattr(error, "valid_methods", None) or ())
            if allowed:
                body["allowed"] = allowed
            return jsonify(body), 405
        return error.get_response()

    return app


def main(argv: list[str] | None = None) -> int:
    """Start the development server.

    Run from the repository root with an interpreter that has Flask installed::

        python -m app.web
    """
    parser = argparse.ArgumentParser(
        description="Serve the VTU Assistant interface and API."
    )
    parser.add_argument("--host", default="127.0.0.1", help="interface to bind")
    parser.add_argument("--port", type=int, default=5000, help="port to bind")
    parser.add_argument(
        "--index-dir", default=None, help="index directory to read metadata from"
    )
    parser.add_argument(
        "--debug", action="store_true", help="enable the reloader and debugger"
    )
    args = parser.parse_args(argv)

    create_app(args.index_dir).run(
        host=args.host, port=args.port, debug=args.debug
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
