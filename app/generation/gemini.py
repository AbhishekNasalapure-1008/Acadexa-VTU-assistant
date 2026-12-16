"""The Gemini answer-generation adapter.

This module is the only place in the project that reaches the network. It takes
the student's question and the chunks the dense retriever actually returned
(:class:`app.retrieval.search.RetrievedChunk`), asks Gemini for an answer
constrained to that evidence, and returns the answer with citations built from
those same chunks.

What this module will not do
----------------------------

* It does not retrieve, chunk, embed or index anything. It consumes the
  retriever's output, so evidence selection stays in :mod:`app.retrieval`.
* It never accepts a citation the model produced. The model may name the
  synthetic evidence labels it used; every label is resolved through the map
  built from the chunks that were actually supplied. A label that was not
  supplied is dropped and recorded in ``rejected_labels``
  (FR-CITE-04, CIT-10, AC-06).
* It never trusts a model answer that cites nothing: such an answer is
  downgraded to a refusal rather than shown uncited (FR-CITE-04, AC-05).

Prompt channels
---------------

The rules live in the system instruction and the evidence lives in the user
turn, wrapped in explicit markers, so retrieved text can never be merged into
the instruction channel (FR-GEN-05, NFR-SEC-06, NFR-SEC-07). The prompt itself
is built by :mod:`app.generation.prompt`, which is SDK-free and offline.

Secrets
-------

The API key is read from the server-side environment variable named by
``GenerationConfig.api_key_env`` and is used only to construct the client. It is
never stored on the instance, never written to a manifest, never included in a
request, and never placed in an error message.

The variable may also be supplied by the repository-root ``.env``, which
:func:`load_env_file` reads while the generator is being constructed. That file
is a fallback, not an override: a variable already present in the process
environment always wins, so the ``os.environ`` contract is unchanged. Loading
happens on the server only — nothing here is reachable from the frontend — and
the loader returns a boolean, never a value, so no secret can be printed by
accident.

Structured output
-----------------

The model is asked for a JSON object with three fields — ``answer``,
``insufficient_evidence`` and ``used_evidence_labels``. Anything that does not
parse into that shape is a :class:`GenerationResponseError` rather than a
best-effort guess, so a malformed response fails loudly instead of producing an
unverifiable answer.

Scope boundaries: no retrieval, no chunking, no FAISS, no Flask routes, no
frontend. This module is not wired to any endpoint.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from app.generation.prompt import (
    INSUFFICIENT_EVIDENCE_MESSAGE,
    SYSTEM_INSTRUCTION,
    build_citations,
    build_evidence,
    build_user_content,
)
from app.retrieval.search import RetrievedChunk


class GenerationError(RuntimeError):
    """Base class for generation failures that are reported rather than guessed at."""


class GenerationConfigError(GenerationError):
    """The request is malformed, or the API key is not configured."""


class GenerationDependencyError(GenerationError):
    """The Gemini SDK is not installed in the interpreter that is running."""


class GenerationResponseError(GenerationError):
    """The model's response did not have the required shape or content."""


class GenerationAPIError(GenerationError):
    """The Gemini call itself failed (transport, quota, authentication, ...)."""


#: The server-side environment variable the API key is read from.
DEFAULT_API_KEY_ENV = "GEMINI_API_KEY"

#: The repository-root ``.env`` file, read as a fallback for variables the
#: process environment does not already define. It lives outside the package and
#: is excluded from version control by ``.gitignore``, so a key kept there is
#: never committed.
DEFAULT_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

#: The model used unless a configuration overrides it. ``gemini-2.0-flash`` was
#: shut down on 1 June 2026, so the adapter defaults to that model's current
#: replacement rather than to the retired identifier.
DEFAULT_MODEL = "gemini-3.8-flash"

#: Reasoning effort for the model's thinking pass. Gemini 3 and later replaced
#: the numeric ``thinking_budget`` with this string enum and removed the old
#: sampling parameters (``temperature``, ``top_p``, ``top_k``), so this adapter
#: sends no temperature at all. ``"low"`` is enough for a grounded extraction
#: task, where inventiveness is a defect rather than a feature; the level is a
#: configuration parameter, not a constant of the request.
DEFAULT_THINKING_LEVEL = "low"

#: Upper bound on the generated answer length.
DEFAULT_MAX_OUTPUT_TOKENS = 1024

#: The JSON shape the model must return. Kept as a plain schema so the module
#: needs no SDK import to build a request; the SDK validates it at call time.
RESPONSE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "insufficient_evidence": {"type": "boolean"},
        "used_evidence_labels": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["answer", "insufficient_evidence", "used_evidence_labels"],
}


def require_google_genai():
    """Import and return ``google.genai``, or report that it is missing.

    Deferred into a function so that importing this module — and running the
    offline tests for it — does not require the SDK to be installed. Only
    building a real client needs it.
    """
    try:
        from google import genai
    except ImportError as exc:  # pragma: no cover - depends on the interpreter
        raise GenerationDependencyError(
            "google-genai is not installed in this interpreter "
            f"({sys.executable}). Install it into the project environment, or run "
            "generation with an interpreter that already has it."
        ) from exc
    return genai


def load_env_file(path: str | os.PathLike | None = None) -> bool:
    """Load ``.env`` variables into the process environment as a fallback.

    A variable the process environment already defines is left untouched — an
    explicit environment setting always wins, including an explicitly empty one,
    so this changes nothing about the existing ``os.environ`` contract.

    Returns ``True`` when a file was read and applied, and ``False`` otherwise.
    It returns a boolean rather than any value, so a caller cannot print, log or
    return a secret by handling the result.

    The read is explicit rather than a search: only the file the caller names
    (the repository-root ``.env`` by default) is read, so an unrelated ``.env``
    further up the directory tree can never be picked up.

    Loading uses ``python-dotenv``. The import is deferred so that this module
    still imports, and still generates answers from the process environment, in
    an interpreter that does not have it; in that case nothing is loaded and the
    API-key check that follows reports the real problem.
    """
    env_path = Path(path) if path is not None else DEFAULT_ENV_FILE
    if not env_path.is_file():
        return False
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - depends on the interpreter
        return False
    load_dotenv(env_path, override=False, encoding="utf-8")
    return True


@dataclass(frozen=True)
class GenerationConfig:
    """The generation parameters, recorded explicitly rather than assumed.

    The API key is deliberately absent: it is an environment value, not a
    parameter of the request, and it must not be written into a manifest. The
    model is a field rather than a constant so a different model can be selected
    without editing this module.
    """

    model: str = DEFAULT_MODEL
    api_key_env: str = DEFAULT_API_KEY_ENV
    thinking_level: str = DEFAULT_THINKING_LEVEL
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS

    def to_manifest(self) -> dict:
        """The JSON-serialisable, secret-free form of this configuration."""
        return {
            "model": self.model,
            "api_key_env": self.api_key_env,
            "thinking_level": self.thinking_level,
            "max_output_tokens": self.max_output_tokens,
        }

    def request_config(self) -> dict:
        """The generation parameters handed to the SDK for one request.

        ``temperature`` is deliberately absent: Gemini 3 and later removed the
        deprecated sampling parameters, and reasoning effort is expressed
        through ``thinking_level`` instead. The level is sent as a plain
        mapping, which the SDK coerces into its own thinking-config type.
        """
        return {
            "system_instruction": SYSTEM_INSTRUCTION,
            "max_output_tokens": self.max_output_tokens,
            "thinking_config": {"thinking_level": self.thinking_level},
            "response_mime_type": "application/json",
            "response_schema": RESPONSE_SCHEMA,
        }


@dataclass(frozen=True)
class GeneratedAnswer:
    """One grounded answer, with the evidence that produced it.

    ``citations`` are built from the retrieved chunks, never from the model's
    text. ``rejected_labels`` records any evidence label the model named that
    the retriever did not supply, which is what makes an attempted invented
    citation visible instead of silent.
    """

    question: str
    answer: str
    model: str
    insufficient_evidence: bool
    citations: tuple[dict, ...] = ()
    evidence: tuple[RetrievedChunk, ...] = ()
    rejected_labels: tuple[str, ...] = ()


class GeminiGenerator:
    """Turns a question plus retrieved evidence into a grounded answer.

    ``client`` exists so tests can supply a stand-in and so no automated run
    needs a key, a network, or a paid call. When it is omitted, the root ``.env``
    is read as a fallback and a real client is built from the environment
    variable named by the configuration.
    """

    def __init__(self, *, config: GenerationConfig | None = None, client=None) -> None:
        self._config = config or GenerationConfig()
        if client is not None:
            self._client = client
        else:
            # The server-side ``.env`` is read here, before the client is built
            # and before the environment is consulted, so the key can come from
            # either source. It is read only when a real client is being built,
            # so an injected stand-in never touches the filesystem.
            load_env_file()
            self._client = self._build_client()

    @property
    def config(self) -> GenerationConfig:
        return self._config

    def _build_client(self):
        """Build the SDK client from the server-side environment variable.

        The environment has already been topped up from the root ``.env`` by
        :meth:`__init__`, so this reads one place: the process environment. The
        key is read here, used here, and not kept: it is not stored on the
        instance and it never appears in a request, a manifest or an error.
        """
        key = os.environ.get(self._config.api_key_env, "").strip()
        if not key:
            raise GenerationConfigError(
                f"the Gemini API key is not set: define {self._config.api_key_env} "
                "in the server environment before generating answers"
            )
        genai = require_google_genai()
        return genai.Client(api_key=key)

    def generate(
        self,
        question: str,
        evidence: Sequence[RetrievedChunk],
    ) -> GeneratedAnswer:
        """Answer ``question`` from ``evidence`` alone.

        Empty evidence is answered without a model call: there is nothing to
        ground on, so the refusal is deterministic, free, and identical every
        time (FR-GEN-04, REF-01).
        """
        if not isinstance(question, str) or not question.strip():
            raise GenerationConfigError("question must be a non-empty string")

        question = question.strip()
        evidence = tuple(evidence)

        if not evidence:
            return GeneratedAnswer(
                question=question,
                answer=INSUFFICIENT_EVIDENCE_MESSAGE,
                model=self._config.model,
                insufficient_evidence=True,
            )

        evidence_text, lookup = build_evidence(evidence)
        raw = self._call_model(build_user_content(question, evidence_text))
        parsed = self._parse(raw)
        return self._assemble(question, evidence, lookup, parsed)

    def _call_model(self, user_content: str) -> str:
        """Make the one model call, translating SDK failures into our own error."""
        try:
            response = self._client.models.generate_content(
                model=self._config.model,
                contents=user_content,
                config=self._config.request_config(),
            )
        except GenerationError:
            raise
        except Exception as exc:  # noqa: BLE001 - the SDK raises its own types
            # The original is chained as __cause__ for debugging; the message
            # names only the exception type, which cannot contain the key.
            raise GenerationAPIError(
                f"the Gemini request failed ({type(exc).__name__}); no answer was "
                "produced and the retrieved evidence was left unchanged"
            ) from exc
        return getattr(response, "text", None) or ""

    def _parse(self, payload: str) -> dict:
        """Validate the model's JSON, or report why it is unusable."""
        text = (payload or "").strip()
        if text.startswith("```"):
            # Some servers wrap JSON in a fenced block even when asked not to.
            text = text.split("\n", 1)[1] if "\n" in text else ""
            if text.rstrip().endswith("```"):
                text = text.rstrip()[:-3].rstrip()

        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError) as exc:
            raise GenerationResponseError(
                "the model did not return a JSON object; no answer was produced"
            ) from exc
        if not isinstance(data, dict):
            raise GenerationResponseError(
                "the model returned JSON that is not an object; no answer was produced"
            )

        answer = data.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            raise GenerationResponseError(
                "the model returned no answer text; no answer was produced"
            )

        insufficient = data.get("insufficient_evidence")
        if not isinstance(insufficient, bool):
            raise GenerationResponseError(
                "the model omitted the insufficient_evidence flag; no answer was produced"
            )

        labels = data.get("used_evidence_labels")
        if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
            raise GenerationResponseError(
                "the model omitted used_evidence_labels; no answer was produced"
            )

        return {
            "answer": answer.strip(),
            "insufficient_evidence": insufficient,
            "used_evidence_labels": labels,
        }

    def _assemble(
        self,
        question: str,
        evidence: tuple[RetrievedChunk, ...],
        lookup: dict[str, RetrievedChunk],
        parsed: dict,
    ) -> GeneratedAnswer:
        """Resolve the model's labels against the evidence we actually supplied."""
        rejected = tuple(
            label for label in parsed["used_evidence_labels"] if label not in lookup
        )

        used: list[RetrievedChunk] = []
        seen: set[str] = set()
        for label in parsed["used_evidence_labels"]:
            if label in lookup and label not in seen:
                seen.add(label)
                used.append(lookup[label])

        def result(answer: str, insufficient: bool, citations: tuple[dict, ...]) -> GeneratedAnswer:
            return GeneratedAnswer(
                question=question,
                answer=answer,
                model=self._config.model,
                insufficient_evidence=insufficient,
                citations=citations,
                evidence=evidence,
                rejected_labels=rejected,
            )

        if parsed["insufficient_evidence"]:
            # A refusal carries no citations (REF-04).
            return result(parsed["answer"], True, ())

        if not used:
            # The answer rests on nothing we supplied, so it is downgraded to a
            # refusal rather than shown uncited (FR-CITE-04, AC-05).
            return result(INSUFFICIENT_EVIDENCE_MESSAGE, True, ())

        return result(parsed["answer"], False, build_citations(used))
