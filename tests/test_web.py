"""Offline tests for the Flask application in :mod:`app.web`.

Run from the repository root:

    python -m unittest discover -s tests -t . -v

Every test is offline. No test makes a Gemini request, needs an API key, or
needs FAISS, the embedding model or a network connection. The application is
built with Flask's own test client over a small metadata fixture, and
``POST /api/ask`` is driven with stand-in factories
(:class:`FakeRetriever` / :class:`FakeGenerator`) so the endpoint's own
behaviour is tested without a corpus or a model.

That means the answer path below is a **mocked** path: it proves the endpoint
retrieves, delegates, and returns what it was given, and that it refuses to
invent an answer when a layer fails. It does not prove that a real Gemini call
produces a good answer — that needs a live run, which no test here makes.

The tests that need Flask present are skipped, with the reason printed, in an
interpreter that does not have it (the project ``.venv`` does not).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.indexing.vector_index import (
    DEFAULT_INDEX_DIR,
    ENTRIES_FILENAME,
    MANIFEST_FILENAME,
)

try:
    import flask  # noqa: F401

    _FLASK_ERROR: Exception | None = None
except ImportError as exc:
    _FLASK_ERROR = exc

_FLASK_SKIP_REASON = f"Flask is not installed in this interpreter: {_FLASK_ERROR}"

if _FLASK_ERROR is None:
    from app import web
    from app.generation.gemini import (
        GeneratedAnswer,
        GenerationAPIError,
        GenerationConfigError,
        GenerationResponseError,
    )
    from app.web import build_context_options, create_app


# --------------------------------------------------------------------------- #
# Deterministic, offline index fixture
# --------------------------------------------------------------------------- #


def make_entry(**overrides) -> dict:
    """One index metadata row, with the field names the index really stores."""
    entry = {
        "faiss_id": 0,
        "chunk_id": "vtu-2022-scheme-sem3-syllabus::m1::0001",
        "chunk_index": 0,
        "document_id": "vtu-2022-scheme-sem3-syllabus",
        "version_id": "1111222233334444",
        "filename": "3rd_sem_syllabi.pdf",
        "document_type": "syllabus",
        "scheme": "2022",
        "semester": "3",
        "branch": None,
        "module": 1,
        "module_label": "Module-1",
        "subject_name": "Some Subject",
        "subject_code": "22CS31",
        "page_start": 1,
        "page_end": 2,
        "page_numbers": [1, 2],
        "page_number": 1,
        "approx_token_count": 100,
    }
    entry.update(overrides)
    return entry


FIXTURE_ENTRIES = [
    make_entry(faiss_id=0, chunk_id="a::0001", chunk_index=0),
    make_entry(
        faiss_id=1,
        chunk_id="a::0002",
        chunk_index=1,
        document_id="vtu-2025-scheme-sem3-syllabus",
        version_id="5555666677778888",
        scheme="2025",
    ),
    make_entry(
        faiss_id=2,
        chunk_id="b::0001",
        document_id="vtu-2022-scheme-sem5-syllabus",
        version_id="9999aaaabbbbcccc",
        filename="5th_sem_syllabi.pdf",
        semester="5",
    ),
    make_entry(
        faiss_id=3,
        chunk_id="c::0001",
        document_id="vtu-2025-regulations-be-btech",
        version_id="ddddeeeeffff0000",
        filename="B.E.BTech2025.pdf",
        document_type="regulation",
        scheme=None,
        semester=None,
        module=None,
        module_label=None,
    ),
]

FIXTURE_MANIFEST = {
    "schema_version": 1,
    "index_type": "IndexFlatIP",
    "metric": "inner_product",
    "dimension": 384,
    "vector_count": 4,
    "embedding": {"model_id": "sentence-transformers/all-MiniLM-L6-v2"},
    "canonical": {"chunk_count": 4},
}


def environment_without(*names: str) -> dict:
    """The real environment, minus the named variables."""
    return {key: value for key, value in os.environ.items() if key not in names}


def values_of(options: dict, field: str) -> list[str]:
    return [item["value"] for item in options[field]]


# --------------------------------------------------------------------------- #
# Stand-ins for the two pipeline layers
# --------------------------------------------------------------------------- #
# The endpoint under test must retrieve, delegate and report; it must not
# answer anything itself. These stand-ins record exactly what they were handed,
# so the tests can check that the endpoint passed the retriever's chunks to the
# generator unchanged and returned the generator's result unchanged.


class FakeRetriever:
    """A retriever that returns fixed chunks and records how it was called."""

    def __init__(self, chunks=(), error: Exception | None = None) -> None:
        self.chunks = list(chunks)
        self.error = error
        self.calls: list[dict] = []

    def search(self, query, *, top_k=5, filters=None):
        self.calls.append({"query": query, "top_k": top_k, "filters": filters})
        if self.error is not None:
            raise self.error
        return list(self.chunks)


class FakeGenerator:
    """A generator that returns a fixed result and records what it was given."""

    def __init__(self, answer=None, error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.calls: list[dict] = []

    def generate(self, question, evidence):
        self.calls.append({"question": question, "evidence": list(evidence)})
        if self.error is not None:
            raise self.error
        return self.answer


def raising(error: Exception):
    """A factory that fails, for the "layer could not be built" paths."""

    def build():
        raise error

    return build


def make_answer(**overrides):
    """A stand-in generation result, with the fields the endpoint reads."""
    values = {
        "question": "What is the minimum attendance for the SEE?",
        "answer": "A grounded answer.",
        "model": "gemini-3.8-flash",
        "insufficient_evidence": False,
        "citations": (),
        "evidence": (),
        "rejected_labels": (),
    }
    values.update(overrides)
    return GeneratedAnswer(**values)


CITATION = {
    "chunk_id": "vtu-2022-scheme-sem3-syllabus:4d509f22570f7554",
    "document_id": "vtu-2022-scheme-sem3-syllabus",
    "version_id": "398ab7aa7db60e1e",
    "filename": "3rd_sem_syllabi.pdf",
    "document_type": "syllabus",
    "page_numbers": [1],
    "page_start": 1,
    "page_end": 1,
    "scheme": "2022",
    "semester": "3",
    "branch": None,
    "subject_name": "Mathematics for Computer Science",
    "subject_code": "BCS301",
    "module": None,
    "module_label": None,
}


@unittest.skipIf(_FLASK_ERROR is not None, _FLASK_SKIP_REASON)
class AnswerTestCase(unittest.TestCase):
    """A test client whose retrieval and generation are stand-ins.

    ``create_app`` accepts the two factories for exactly this purpose, so no
    test here loads FAISS, embeds a query, or reaches a model.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.index_dir = self.tmp_path / "index"
        self.index_dir.mkdir()
        write_index(self.index_dir)

        self.chunks = [object(), object(), object()]
        self.retriever = FakeRetriever(chunks=self.chunks)
        self.generator = FakeGenerator(answer=make_answer())
        self.client = self.client_with(lambda: self.retriever, lambda: self.generator)

    def client_with(self, retriever_factory, generator_factory):
        """A test client over the fixture index and the supplied factories."""
        app = create_app(
            self.index_dir,
            retriever_factory=retriever_factory,
            generator_factory=generator_factory,
        )
        app.testing = True
        return app.test_client()

    def ask(self, **payload):
        return self.client.post("/api/ask", json=payload)


@unittest.skipIf(_FLASK_ERROR is not None, _FLASK_SKIP_REASON)
class WebTestCase(unittest.TestCase):
    """A test client over a small, deterministic index fixture."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.index_dir = self.tmp_path / "index"
        self.index_dir.mkdir()
        write_index(self.index_dir)
        self.app = create_app(self.index_dir)
        self.app.testing = True
        self.client = self.app.test_client()


def write_index(
    index_dir: Path,
    entries: list[dict] | None = None,
    manifest: dict | None = None,
) -> None:
    """Write a minimal, valid pair of index artifacts."""
    entries = FIXTURE_ENTRIES if entries is None else entries
    manifest = FIXTURE_MANIFEST if manifest is None else manifest
    index_dir.mkdir(parents=True, exist_ok=True)
    (index_dir / ENTRIES_FILENAME).write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8"
    )
    (index_dir / MANIFEST_FILENAME).write_text(
        json.dumps(manifest), encoding="utf-8"
    )


# --------------------------------------------------------------------------- #
# GET / — the existing frontend, served by Flask
# --------------------------------------------------------------------------- #


class TestFrontendServing(WebTestCase):
    def test_the_root_serves_the_existing_frontend(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("Acadexa", page)
        self.assertIn("Skip to the question box", page)

    def test_the_frontend_is_served_as_html(self):
        response = self.client.get("/")
        self.assertIn("text/html", response.headers["Content-Type"])

    def test_the_page_references_the_assets_by_url_not_by_relative_path(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("../static/", page)
        for asset in (
            "/static/css/tokens.css",
            "/static/css/app.css",
            "/static/js/mock-data.js",
            "/static/js/api.js",
            "/static/js/app.js",
        ):
            self.assertIn(asset, page)

    def test_every_referenced_asset_is_actually_served(self):
        for asset in (
            "css/tokens.css",
            "css/app.css",
            "js/mock-data.js",
            "js/api.js",
            "js/app.js",
        ):
            with self.subTest(asset=asset):
                response = self.client.get(f"/static/{asset}")
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.get_data())
                # A served file holds a handle open; close it so the run is clean.
                response.close()

    def test_stylesheets_and_scripts_have_the_expected_content_type(self):
        css = self.client.get("/static/css/tokens.css")
        script = self.client.get("/static/js/app.js")
        self.addCleanup(css.close)
        self.addCleanup(script.close)
        self.assertIn("text/css", css.headers["Content-Type"])
        self.assertIn("javascript", script.headers["Content-Type"])

    def test_the_root_only_accepts_get(self):
        self.assertEqual(self.client.post("/").status_code, 405)


# --------------------------------------------------------------------------- #
# GET /api/health
# --------------------------------------------------------------------------- #


class TestHealth(WebTestCase):
    def test_health_reports_the_index_it_loaded(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["status"], "ok")
        self.assertIs(body["index"]["available"], True)
        self.assertEqual(body["index"]["metric"], "inner_product")
        self.assertEqual(body["index"]["vector_count"], 4)
        self.assertEqual(
            body["index"]["model_id"], "sentence-transformers/all-MiniLM-L6-v2"
        )

    def test_health_reports_answering_through_the_answer_endpoint(self):
        body = self.client.get("/api/health").get_json()
        self.assertIs(body["answer"]["available"], True)
        self.assertIn("POST /api/ask", body["answer"]["reason"])

    def test_health_does_not_claim_answering_is_available_without_an_index(self):
        app = create_app(self.tmp_path / "absent")
        body = app.test_client().get("/api/health").get_json()
        self.assertIs(body["answer"]["available"], False)
        self.assertIn("index", body["answer"]["reason"])

    def test_health_reports_degraded_when_the_index_is_missing(self):
        app = create_app(self.tmp_path / "absent")
        body = app.test_client().get("/api/health").get_json()
        self.assertEqual(body["status"], "degraded")
        self.assertIs(body["index"]["available"], False)
        self.assertIsNone(body["index"]["metric"])

    def test_health_does_not_reveal_the_api_key_or_its_name(self):
        sentinel = "dummy-not-a-real-key"
        with mock.patch.dict(
            os.environ, {"GEMINI_API_KEY": sentinel}, clear=False
        ):
            body = self.client.get("/api/health").get_data(as_text=True)
        self.assertNotIn(sentinel, body)
        self.assertNotIn("GEMINI_API_KEY", body)

    def test_health_does_not_leak_local_paths(self):
        body = self.client.get("/api/health").get_data(as_text=True)
        self.assertNotIn(str(self.index_dir), body)
        self.assertNotIn(str(self.tmp_path), body)

    def test_health_only_accepts_get(self):
        self.assertEqual(self.client.post("/api/health").status_code, 405)


# --------------------------------------------------------------------------- #
# GET /api/context-options
# --------------------------------------------------------------------------- #


class TestContextOptions(WebTestCase):
    def options(self) -> dict:
        response = self.client.get("/api/context-options")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_options_offer_only_the_values_the_index_records(self):
        options = self.options()
        self.assertEqual(values_of(options, "scheme"), ["", "2022", "2025"])
        self.assertEqual(values_of(options, "semester"), ["", "3", "5"])
        self.assertEqual(values_of(options, "branch"), [""])

    def test_every_offered_value_appears_in_a_real_chunk(self):
        options = self.options()
        for field in ("scheme", "semester", "branch"):
            recorded = {str(entry.get(field)) for entry in FIXTURE_ENTRIES}
            for value in values_of(options, field):
                if value == "":
                    continue
                with self.subTest(field=field, value=value):
                    self.assertIn(value, recorded)

    def test_semester_six_is_not_offered_and_the_reason_is_stated(self):
        options = self.options()
        self.assertNotIn("6", values_of(options, "semester"))
        self.assertIn("semester 6", options["notes"]["semester"])

    def test_branch_is_offered_only_as_not_set_and_the_reason_is_stated(self):
        options = self.options()
        self.assertEqual(values_of(options, "branch"), [""])
        self.assertIn("no indexed chunk records a branch", options["notes"]["branch"])

    def test_regulation_documents_are_not_given_syllabus_contexts(self):
        options = self.options()
        self.assertEqual(
            options["syllabus_contexts"],
            [
                {"scheme": "2022", "semester": "3"},
                {"scheme": "2022", "semester": "5"},
                {"scheme": "2025", "semester": "3"},
            ],
        )
        self.assertIn("regulation", options["notes"]["regulations"])
        regulation = [
            document
            for document in options["documents"]
            if document["document_type"] == "regulation"
        ]
        self.assertEqual(len(regulation), 1)
        self.assertIsNone(regulation[0]["scheme"])
        self.assertIsNone(regulation[0]["semester"])

    def test_documents_are_grouped_by_document_id_not_by_filename(self):
        options = self.options()
        documents = options["documents"]
        self.assertEqual(len(documents), 4)
        filenames = {document["filename"] for document in documents}
        # Two different documents share a filename here; they must stay separate.
        self.assertEqual(
            sum(1 for d in documents if d["filename"] == "3rd_sem_syllabi.pdf"), 2
        )
        self.assertIn("3rd_sem_syllabi.pdf", filenames)

    def test_indexed_counts_are_reported_from_the_metadata(self):
        self.assertEqual(
            self.options()["indexed"],
            {
                "chunks": 4,
                "syllabus_chunks": 3,
                "regulation_chunks": 1,
                "documents": 4,
            },
        )

    def test_the_endpoint_reports_503_without_an_index(self):
        app = create_app(self.tmp_path / "absent")
        response = app.test_client().get("/api/context-options")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["error"], "index-unavailable")

    def test_only_get_is_allowed(self):
        self.assertEqual(self.client.post("/api/context-options").status_code, 405)

    def test_no_entries_is_reported_rather_than_guessed(self):
        options = build_context_options([])
        for field in ("scheme", "branch", "semester"):
            self.assertEqual(values_of(options, field), [""])
        self.assertEqual(options["indexed"]["chunks"], 0)
        self.assertIn("no chunks are recorded", options["notes"]["index"])

    @unittest.skipUnless(
        (DEFAULT_INDEX_DIR / ENTRIES_FILENAME).is_file(),
        "the built index artifacts are not present in this checkout",
    )
    def test_the_real_index_is_described_honestly(self):
        app = create_app()
        response = app.test_client().get("/api/context-options")
        self.assertEqual(response.status_code, 200)
        options = response.get_json()
        self.assertNotIn("6", values_of(options, "semester"))
        self.assertEqual(values_of(options, "branch"), [""])
        self.assertEqual(values_of(options, "scheme"), ["", "2022", "2025"])
        self.assertEqual(
            options["syllabus_contexts"],
            [
                {"scheme": "2022", "semester": "3"},
                {"scheme": "2022", "semester": "5"},
                {"scheme": "2025", "semester": "3"},
            ],
        )
        self.assertGreater(options["indexed"]["regulation_chunks"], 0)


# --------------------------------------------------------------------------- #
# POST /api/ask — request validation, over the real default factories
# --------------------------------------------------------------------------- #
# The fixture index records metadata but holds no vectors, so a valid question
# stops at the retrieval layer and is reported as a search that could not be
# made. That is the behaviour under test here: with no usable index the endpoint
# reports the failure and returns no answer, rather than answering from nothing.


class TestAskEndpoint(WebTestCase):
    def test_a_question_without_a_usable_index_is_reported_not_answered(self):
        response = self.client.post(
            "/api/ask",
            json={
                "question": "What is the minimum attendance for the SEE?",
                "context": {"scheme": "2022", "semester": "5", "branch": "CSE"},
            },
        )
        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["error"], "retrieval-unavailable")
        self.assertNotIn("answer", body)
        self.assertNotIn("citations", body)

    def test_a_non_json_body_is_rejected(self):
        response = self.client.post(
            "/api/ask", data="question=hello", content_type="application/x-www-form-urlencoded"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "invalid-request")

    def test_malformed_json_is_rejected(self):
        response = self.client.post(
            "/api/ask", data="{not json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "invalid-request")

    def test_a_non_object_body_is_rejected(self):
        response = self.client.post("/api/ask", json=["a", "b"])
        self.assertEqual(response.status_code, 400)

    def test_a_missing_question_is_rejected(self):
        response = self.client.post("/api/ask", json={"context": {"scheme": "2022"}})
        self.assertEqual(response.status_code, 400)
        self.assertIn("question", response.get_json()["message"])

    def test_a_blank_question_is_rejected(self):
        response = self.client.post("/api/ask", json={"question": "   "})
        self.assertEqual(response.status_code, 400)

    def test_a_non_string_question_is_rejected(self):
        response = self.client.post("/api/ask", json={"question": 42})
        self.assertEqual(response.status_code, 400)

    def test_only_post_is_allowed(self):
        response = self.client.get("/api/ask")
        self.assertEqual(response.status_code, 405)
        # Flask adds OPTIONS for every route; the check is that no *answering*
        # method other than POST is accepted.
        allowed = response.get_json()["allowed"]
        self.assertIn("POST", allowed)
        self.assertNotIn("GET", allowed)

    def test_asking_does_not_need_an_api_key_and_does_not_return_one(self):
        with mock.patch.dict(
            os.environ, environment_without("GEMINI_API_KEY"), clear=True
        ):
            app = create_app(self.index_dir)
            response = app.test_client().post("/api/ask", json={"question": "hi"})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("api_key", response.get_data(as_text=True).lower())


# --------------------------------------------------------------------------- #
# POST /api/ask — the answer path, with both pipeline layers mocked
# --------------------------------------------------------------------------- #
# Nothing in this class calls Gemini, loads FAISS or embeds a query: the
# retriever and the generator are stand-ins. These tests show what the
# *endpoint* does with each layer's result — that it passes the retrieved chunks
# to the generator unchanged, returns the generator's answer and citations
# unchanged, and turns a failing layer into a reported failure rather than an
# invented answer. A green run here does **not** show that a real model answers
# well; that needs a live call, which no test makes.


class TestSemesterClarification(AnswerTestCase):
    question = "Give me the 5th sem syllabus"
    context = {"scheme": "2022", "semester": "3"}

    def clarify(self):
        return self.ask(question=self.question, context=self.context).get_json()

    def test_conflict_precedes_both_factories(self):
        retrieval, generation = mock.Mock(), mock.Mock()
        self.client = self.client_with(retrieval, generation)
        body = self.clarify()
        self.assertEqual(body["status"], "needs-context")
        self.assertEqual(body["selected_semester"], "3")
        self.assertEqual(body["requested_semesters"], ["5"])
        self.assertIn("Semester 3", body["message"])
        self.assertIn("Semester 5", body["message"])
        self.assertEqual([c["semester"] for c in body["choices"]], ["3", "5"])
        retrieval.assert_not_called()
        generation.assert_not_called()

    def test_semester_expressions(self):
        for phrase in ("5th sem", "5th semester", "Semester 5", "Sem 5", "Fifth semester"):
            with self.subTest(phrase=phrase):
                body = self.ask(question=phrase, context=self.context).get_json()
                self.assertEqual(body["requested_semesters"], ["5"])

    def test_matching_and_unrelated_numbers(self):
        for question in ("Semester 3 syllabus", "BCS503 module 5: 5 marks or 3 credits?",
                         "Semester 3 and 5 credits", "Module 5 semester 3 syllabus",
                         "What are the attendance regulations?"):
            with self.subTest(question=question):
                self.assertEqual(self.ask(question=question, context=self.context).get_json()["status"], "answered")
        self.ask(question="What are the promotion regulations?")
        self.assertTrue(self.retriever.calls[-1]["filters"].is_empty())

    def test_ambiguous_mentions_do_not_pick_a_semester(self):
        for question in ("Compare Semester 3 and Semester 5", "semesters 3 and 5",
                         "3rd and fifth semesters"):
            body = self.ask(question=question).get_json()
            self.assertEqual(body["requested_semesters"], ["3", "5"])
            self.assertIsNone(body["selected_semester"])
        self.assertFalse(self.retriever.calls)
        self.assertFalse(self.generator.calls)

    def test_each_confirmed_choice_preserves_question_and_scopes_answer(self):
        for index in (0, 1):
            choices = self.clarify()["choices"]
            choice = choices[index]
            semester = choice["semester"]
            context = {**self.context, "semester": semester}
            body = self.ask(question=self.question, context=context,
                            confirmation=choice["confirmation"]).get_json()
            self.assertEqual(body["status"], "answered")
            self.assertEqual(body["question"], self.question)
            self.assertEqual(self.retriever.calls[-1]["filters"].to_dict(), context)
            self.assertEqual(self.retriever.calls[-1]["query"], self.question)
            self.assertIn(f"explicitly confirmed Semester {semester}", self.generator.calls[-1]["question"])
            for stale in choices:
                replay = self.ask(question=self.question, context={**self.context, "semester": stale["semester"]},
                                  confirmation=stale["confirmation"])
                self.assertEqual(replay.status_code, 400)
        self.assertEqual(len(self.generator.calls), 2)
        self.assertEqual(len(self.retriever.calls), 2)

    def test_confirmation_requires_original_question_and_chosen_scope(self):
        token = self.clarify()["choices"][0]["confirmation"]
        for changes in ({"question": "Show the fifth semester"}, {"confirmation": None},
                        {"confirmation": {}}, {"confirmation": "invalid"},
                        {"context": {**self.context, "semester": "5"}},
                        {"context": {**self.context, "branch": "CSE"}},
                        {"context": {**self.context, "scheme": "2025"}}):
            payload = dict(question=self.question, context=self.context, confirmation=token)
            self.assertEqual(self.ask(**{**payload, **changes}).status_code, 400)
        with mock.patch("app.semester_context.monotonic", return_value=-1000):
            expired = self.clarify()["choices"][0]["confirmation"]
        self.assertEqual(self.ask(question=self.question, context=self.context,
                                  confirmation=expired).status_code, 400)
        self.assertFalse(self.retriever.calls)
        self.assertFalse(self.generator.calls)


class TestSyllabusAvailability(AnswerTestCase):
    def test_indexed_pairs_reach_retrieval(self):
        for scheme, semester in (("2022", "3"), ("2022", "5"), ("2025", "3")):
            context = {"scheme": scheme, "semester": semester}
            body = self.ask(question="Show the syllabus", context=context).get_json()
            self.assertEqual(body["status"], "answered")
            self.assertEqual(self.retriever.calls[-1]["filters"].to_dict(), context)

    def test_direct_unsupported_pair_short_circuits_both_factories(self):
        retrieval, generation = mock.Mock(), mock.Mock()
        self.client = self.client_with(retrieval, generation)
        context = {"scheme": "2025", "semester": "5"}
        for question in ("Give me the 5th sem syllabus", "Which subjects are taught?"):
            body = self.ask(question=question, context=context, document_type="regulation").get_json()
            self.assertEqual(body["status"], "context-unavailable")
            self.assertEqual(body["filters"], context)
            self.assertIn("not currently indexed", body["message"])
            self.assertNotIn(context, body["available_contexts"])
        response = self.ask(question="Give me the syllabus", context={"scheme": 2025, "semester": 5})
        self.assertEqual(response.status_code, 400)
        retrieval.assert_not_called()
        generation.assert_not_called()

    def test_validation_uses_index_snapshot(self):
        context = {"scheme": "2030", "semester": "7"}
        write_index(self.index_dir, [make_entry(**context)])
        self.client = self.client_with(lambda: self.retriever, lambda: self.generator)
        pairs = self.client.get("/api/context-options").get_json()["syllabus_contexts"]
        self.assertEqual(pairs, [context])
        self.assertEqual(self.ask(question="Syllabus?", context=context).get_json()["status"], "answered")
        old = self.ask(question="Syllabus?", context={"scheme": "2022", "semester": "3"})
        self.assertEqual(old.get_json()["status"], "context-unavailable")

    def test_broad_partial_syllabus_asks_only_for_material_context(self):
        for partial in ({}, {"scheme": "2022"}, {"semester": "3"}):
            body = self.ask(question="Show the syllabus", context=partial).get_json()
            self.assertEqual(body["status"], "select-context")
            self.assertEqual(body["filters"], partial)
            self.assertGreater(len(body["available_contexts"]), 1)
        body = self.ask(question="Give me the 5th sem syllabus", context={"scheme": "2025"}).get_json()
        self.assertEqual(body["status"], "context-unavailable")
        self.assertFalse(self.retriever.calls)
        body = self.ask(question="Show the syllabus", context={"scheme": "2025"}).get_json()
        self.assertEqual(body["filters"], {"scheme": "2025"})
        self.assertEqual(body["status"], "answered")

    def test_regulations_keep_existing_filters(self):
        for context in ({}, {"scheme": "2025", "semester": "5"}):
            body = self.ask(question="What are the course attendance regulations?", context=context).get_json()
            self.assertEqual(body["status"], "answered")
            self.assertEqual(self.retriever.calls[-1]["filters"].to_dict(), context)
        question = "What are the semester 5 attendance regulations?"
        conflict = self.ask(question=question, context={"scheme": "2025", "semester": "3"}).get_json()
        self.assertTrue(conflict["regulation_context"])
        confirmed = self.ask(question=question, context={"scheme": "2025", "semester": "5"},
                             confirmation=conflict["choices"][1]["confirmation"])
        self.assertEqual(confirmed.get_json()["status"], "answered")

    def test_unavailable_clarification_choice_explained_and_omitted(self):
        q = "Give me the 5th sem syllabus"
        context = {"scheme": "2025", "semester": "3"}
        response = self.ask(question=q, context=context).get_json()
        self.assertIn("No syllabus is currently indexed for Semester 5 under Scheme 2025", response["message"])
        self.assertEqual([c["semester"] for c in response["choices"]], ["3"])
        token = response["choices"][0]["confirmation"]
        forged = self.ask(question=q, context={**context, "semester": "5"}, confirmation=token)
        self.assertEqual(forged.status_code, 400)
        self.assertFalse(self.retriever.calls)
        self.assertEqual(self.ask(question=q, context=context, confirmation=token).get_json()["status"], "answered")

    def test_genuine_confirmation_still_checks_availability(self):
        q = "Give me the 5th sem syllabus"
        context = {"scheme": "2022", "semester": "3"}
        choices = self.ask(question=q, context=context).get_json()["choices"]
        # Simulate changed availability between a genuine offer and its retry.
        state = self.client.application.extensions["acadexa"]
        state["entries"] = [row for row in state["entries"] if row.get("semester") != "5"]
        body = self.ask(question=q, context={**context, "semester": "5"},
                        confirmation=choices[1]["confirmation"]).get_json()
        self.assertEqual(body["status"], "context-unavailable")
        self.assertFalse(self.retriever.calls)
        self.assertFalse(self.generator.calls)


class TestAskAnswerPath(AnswerTestCase):
    def test_an_answer_is_returned_with_the_generators_citations_unchanged(self):
        self.generator.answer = make_answer(
            answer="The minimum attendance is 85%.",
            citations=(CITATION,),
            rejected_labels=("E9",),
        )
        response = self.ask(question="What is the minimum attendance?")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["status"], "answered")
        self.assertEqual(body["question"], "What is the minimum attendance?")
        self.assertEqual(body["answer"], "The minimum attendance is 85%.")
        self.assertEqual(body["model"], "gemini-3.8-flash")
        self.assertEqual(body["citations"], [CITATION])
        self.assertEqual(body["rejected_labels"], ["E9"])
        self.assertEqual(body["evidence_count"], 3)
        self.assertEqual(body["filters"], {})

    def test_the_question_and_the_retrieved_chunks_reach_the_generator(self):
        self.ask(question="What credits does BCS301 carry?")
        self.assertEqual(len(self.retriever.calls), 1)
        self.assertEqual(
            self.retriever.calls[0]["query"], "What credits does BCS301 carry?"
        )
        self.assertEqual(self.retriever.calls[0]["top_k"], 5)
        self.assertEqual(len(self.generator.calls), 1)
        self.assertEqual(
            self.generator.calls[0]["question"], "What credits does BCS301 carry?"
        )
        # Exactly the chunks the retriever returned: not copies, not re-fetches.
        self.assertEqual(
            [id(chunk) for chunk in self.generator.calls[0]["evidence"]],
            [id(chunk) for chunk in self.chunks],
        )

    def test_no_context_selected_sends_no_filter_and_echoes_none(self):
        body = self.ask(question="What is the minimum attendance?").get_json()
        applied = self.retriever.calls[0]["filters"]
        self.assertTrue(applied.is_empty())
        self.assertEqual(applied.to_dict(), {})
        self.assertEqual(body["filters"], {})

    def test_selected_context_becomes_a_filter_applied_before_ranking(self):
        body = self.ask(
            question="What is in module 1?",
            context={"scheme": "2022", "semester": "3", "branch": ""},
        ).get_json()
        applied = self.retriever.calls[0]["filters"]
        self.assertEqual(applied.scheme, "2022")
        self.assertEqual(applied.semester, "3")
        # A blank selection is not a selection, so no branch is constrained.
        self.assertIsNone(applied.branch)
        self.assertEqual(body["filters"], {"scheme": "2022", "semester": "3"})

    def test_a_non_string_context_value_is_not_turned_into_a_filter(self):
        self.ask(question="What is in module 1?", context={"scheme": 2022})
        self.assertTrue(self.retriever.calls[0]["filters"].is_empty())

    def test_context_that_is_not_an_object_is_rejected(self):
        response = self.ask(question="What is in module 1?", context=["2022"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "invalid-request")
        self.assertFalse(self.retriever.calls)

    def test_a_refusal_is_returned_as_an_outcome_with_no_citations(self):
        self.generator.answer = make_answer(
            answer="I could not find anything about this in the indexed material.",
            insufficient_evidence=True,
            citations=(),
        )
        response = self.ask(question="What is the exam fee for 1999?")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["status"], "no-evidence")
        self.assertIn("could not find", body["message"])
        self.assertNotIn("citations", body)

    def test_a_refusal_still_reports_what_was_searched(self):
        self.generator.answer = make_answer(insufficient_evidence=True)
        body = self.ask(question="anything").get_json()
        self.assertEqual(body["evidence_count"], 3)
        self.assertEqual(body["filters"], {})

    def test_an_unbuilt_retriever_is_reported_as_unavailable(self):
        client = self.client_with(
            raising(RuntimeError("no faiss, no vectors")),
            lambda: self.generator,
        )
        response = client.post("/api/ask", json={"question": "hello"})
        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["error"], "retrieval-unavailable")
        self.assertNotIn("answer", body)
        # The layer's own error text is not echoed: it can name a local path.
        self.assertNotIn("no faiss", response.get_data(as_text=True))

    def test_a_failed_search_is_reported_as_a_failure_not_an_answer(self):
        client = self.client_with(
            lambda: FakeRetriever(error=RuntimeError("index is corrupt")),
            lambda: self.generator,
        )
        response = client.post("/api/ask", json={"question": "hello"})
        self.assertEqual(response.status_code, 502)
        body = response.get_json()
        self.assertEqual(body["error"], "retrieval-failed")
        self.assertNotIn("answer", body)

    def test_an_unbuilt_generator_is_reported_as_unavailable(self):
        client = self.client_with(
            lambda: self.retriever, raising(RuntimeError("no usable key"))
        )
        response = client.post("/api/ask", json={"question": "hello"})
        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["error"], "generation-unavailable")
        self.assertNotIn("answer", body)
        self.assertNotIn("citations", body)
        self.assertEqual(body["evidence_count"], 3)
        self.assertNotIn("no usable key", response.get_data(as_text=True))

    def test_a_model_failure_is_reported_as_a_failure_not_an_answer(self):
        client = self.client_with(
            lambda: self.retriever,
            lambda: FakeGenerator(error=GenerationAPIError("503 UNAVAILABLE")),
        )
        response = client.post("/api/ask", json={"question": "hello"})
        self.assertEqual(response.status_code, 502)
        body = response.get_json()
        self.assertEqual(body["error"], "generation-failed")
        self.assertNotIn("answer", body)
        self.assertEqual(body["evidence_count"], 3)

    def test_an_unexpected_generator_error_is_also_a_failure(self):
        client = self.client_with(
            lambda: self.retriever,
            lambda: FakeGenerator(error=TypeError("boom")),
        )
        response = client.post("/api/ask", json={"question": "hello"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json()["error"], "generation-failed")

    def test_answering_needs_no_api_key_and_returns_none(self):
        with mock.patch.dict(
            os.environ, environment_without("GEMINI_API_KEY"), clear=True
        ):
            client = self.client_with(
                lambda: self.retriever, lambda: self.generator
            )
            response = client.post("/api/ask", json={"question": "hello"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "answered")
        self.assertNotIn("api_key", response.get_data(as_text=True).lower())

    def test_an_empty_retrieval_is_still_answered_or_refused_by_the_generator(self):
        # Zero chunks is the generator's decision to refuse, not the endpoint's:
        # the endpoint returns what the generator says about it.
        self.generator.answer = make_answer(insufficient_evidence=True)
        client = self.client_with(
            lambda: FakeRetriever(chunks=[]), lambda: self.generator
        )
        response = client.post("/api/ask", json={"question": "hello"})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["status"], "no-evidence")
        self.assertEqual(body["evidence_count"], 0)


# --------------------------------------------------------------------------- #
# POST /api/ask — a failing generation is logged safely (Task 10E)
# --------------------------------------------------------------------------- #
# A failure must leave one diagnosable line without that line ever carrying the
# exception's message, its representation, a traceback, a secret or a student's
# text. The records are captured from the logger Flask names after the module
# that created the application (``app.web``). No test here calls Gemini: every
# failure is a raised stand-in exception.


class SdkApiErrorLike(Exception):
    """A stand-in shaped like ``google.genai.errors.APIError``.

    The real class documents a single relevant attribute — ``code``, the HTTP
    status of the response. The extra attributes below are present on purpose:
    they hold values that must never reach a log line, and the tests assert it.
    """

    def __init__(self, code, message="the service refused the request"):
        super().__init__(message)
        self.code = code
        self.message = "not-to-be-logged"
        self.url = "https://example.invalid/v1/models?key=not-to-be-logged"
        self.headers = {"authorization": "not-to-be-logged"}


def chained(wrapper, cause):
    """``wrapper`` carrying ``cause`` as its ``__cause__``, as the adapter raises it.

    The ``raise ... from ...`` statement cannot be used in a helper that returns
    the value, so the cause is attached the way that statement attaches it.
    """
    error = wrapper("the Gemini request failed")
    error.__cause__ = cause
    return error


@unittest.skipIf(_FLASK_ERROR is not None, _FLASK_SKIP_REASON)
class TestGenerationFailureDiagnostics(AnswerTestCase):
    """What a generation failure writes to the log, and what it never writes."""

    LOGGER_NAME = "app.web"

    def failing(self, error, generator_factory=None):
        """Ask one question whose generation raises, and collect the log lines."""
        client = self.client_with(
            lambda: self.retriever,
            generator_factory or (lambda: FakeGenerator(error=error)),
        )
        with self.assertLogs(self.LOGGER_NAME, level="ERROR") as captured:
            response = client.post("/api/ask", json={"question": "hello"})
        return response, [record.getMessage() for record in captured.records]

    def test_a_generation_failure_logs_one_fixed_event(self):
        _, messages = self.failing(GenerationAPIError("503 UNAVAILABLE"))
        self.assertEqual(len(messages), 1)
        self.assertIn("generation-failure", messages[0])
        self.assertIn("stage=generation", messages[0])
        self.assertIn("error_class=GenerationAPIError", messages[0])

    def test_the_record_carries_the_four_sanitized_fields_and_nothing_else(self):
        _, messages = self.failing(GenerationAPIError("503 UNAVAILABLE"))
        fields = messages[0].split()
        self.assertEqual(fields[0], "generation-failure")
        self.assertEqual(
            [field.split("=", 1)[0] for field in fields[1:]],
            ["stage", "error_class", "status_code", "category"],
        )

    def test_the_exception_message_is_never_logged(self):
        sentinel = "AIzaSyDUMMY-not-a-real-key"
        _, messages = self.failing(
            GenerationAPIError(f"the request failed while sending {sentinel}")
        )
        joined = "\n".join(messages)
        self.assertNotIn(sentinel, joined)
        self.assertNotIn("while sending", joined)

    def test_a_chained_cause_and_its_attributes_are_never_logged(self):
        error = chained(
            GenerationAPIError, SdkApiErrorLike(503, "leaking not-to-be-logged")
        )
        _, messages = self.failing(error)
        joined = "\n".join(messages)
        self.assertNotIn("not-to-be-logged", joined)
        self.assertNotIn("example.invalid", joined)
        self.assertNotIn("authorization", joined)
        self.assertNotIn("Traceback", joined)
        self.assertNotIn("app.generation", joined)
        self.assertNotIn("google.genai", joined)

    def test_a_documented_status_is_read_from_the_documented_type(self):
        cases = {
            401: "authentication",
            403: "authentication",
            429: "quota",
            500: "unavailable",
            503: "unavailable",
            400: "unknown",
            404: "unknown",
        }
        for status, expected in cases.items():
            with self.subTest(status=status):
                error = chained(GenerationAPIError, SdkApiErrorLike(status))
                with mock.patch.object(
                    web, "_sdk_api_error_type", return_value=SdkApiErrorLike
                ):
                    _, messages = self.failing(error)
                self.assertIn(f"status_code={status}", messages[0])
                self.assertIn(f"category={expected}", messages[0])

    def test_a_cause_that_is_not_the_documented_type_is_not_read(self):
        # The object looks like an SDK error but is not the type the SDK
        # documents, so none of its attributes is read.
        other_type = type("OtherApiError", (Exception,), {})
        error = chained(GenerationAPIError, SdkApiErrorLike(429))
        with mock.patch.object(web, "_sdk_api_error_type", return_value=other_type):
            _, messages = self.failing(error)
        self.assertIn("status_code=unknown", messages[0])
        self.assertIn("category=unknown", messages[0])

    def test_an_unreadable_status_is_reported_as_unknown_not_guessed(self):
        # With no SDK importable there is no documented attribute to read.
        error = chained(GenerationAPIError, SdkApiErrorLike(503))
        with mock.patch.object(web, "_sdk_api_error_type", return_value=None):
            _, messages = self.failing(error)
        self.assertIn("status_code=unknown", messages[0])
        self.assertIn("category=unknown", messages[0])

    def test_a_code_that_is_not_an_integer_is_not_reported_as_a_status(self):
        cause = SdkApiErrorLike(503)
        cause.code = "503"
        error = chained(GenerationAPIError, cause)
        with mock.patch.object(web, "_sdk_api_error_type", return_value=SdkApiErrorLike):
            _, messages = self.failing(error)
        self.assertIn("status_code=unknown", messages[0])

    def test_a_shape_failure_is_categorised_as_an_invalid_response(self):
        _, messages = self.failing(
            GenerationResponseError("the model returned no answer text")
        )
        self.assertIn("error_class=GenerationResponseError", messages[0])
        self.assertIn("status_code=unknown", messages[0])
        self.assertIn("category=invalid-response", messages[0])

    def test_an_uncategorisable_failure_is_logged_as_unknown(self):
        _, messages = self.failing(TypeError("boom"))
        self.assertIn("error_class=TypeError", messages[0])
        self.assertIn("category=unknown", messages[0])
        self.assertNotIn("boom", messages[0])

    def test_a_missing_configured_key_is_not_guessed_to_be_a_key_problem(self):
        # A configuration failure can be a missing key or a malformed request,
        # so it is left uncategorised rather than assumed to be authentication.
        _, messages = self.failing(
            GenerationConfigError("the Gemini API key is not set: define GEMINI_API_KEY")
        )
        self.assertIn("error_class=GenerationConfigError", messages[0])
        self.assertIn("category=unknown", messages[0])
        self.assertNotIn("GEMINI_API_KEY", messages[0])

    def test_the_http_response_is_unchanged_by_the_diagnostics(self):
        response, _ = self.failing(GenerationAPIError("503 UNAVAILABLE"))
        self.assertEqual(response.status_code, 502)
        body = response.get_json()
        self.assertEqual(body["error"], "generation-failed")
        self.assertEqual(
            body["message"],
            "The answer could not be generated from the retrieved documents. "
            "No answer has been guessed in its place.",
        )
        self.assertEqual(body["evidence_count"], 3)
        self.assertEqual(body["filters"], {})
        self.assertNotIn("answer", body)
        self.assertNotIn("citations", body)

    def test_a_failure_to_build_the_generator_is_logged_under_setup(self):
        client = self.client_with(
            lambda: self.retriever,
            raising(GenerationConfigError("the Gemini API key is not set")),
        )
        with self.assertLogs(self.LOGGER_NAME, level="ERROR") as captured:
            response = client.post("/api/ask", json={"question": "hello"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["error"], "generation-unavailable")
        message = captured.records[0].getMessage()
        self.assertIn("stage=setup", message)
        self.assertIn("error_class=GenerationConfigError", message)

    def test_an_answered_question_logs_nothing_at_all(self):
        with self.assertNoLogs(self.LOGGER_NAME, level="ERROR"):
            response = self.ask(question="What is the minimum attendance?")
        self.assertEqual(response.status_code, 200)


# --------------------------------------------------------------------------- #
# Error responses and application creation
# --------------------------------------------------------------------------- #


class TestErrorResponses(WebTestCase):
    def test_an_unknown_api_route_returns_json(self):
        response = self.client.get("/api/does-not-exist")
        self.assertEqual(response.status_code, 404)
        self.assertIn("application/json", response.headers["Content-Type"])
        self.assertEqual(response.get_json()["error"], "not-found")

    def test_an_unknown_page_route_is_not_json(self):
        response = self.client.get("/does-not-exist")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("application/json", response.headers["Content-Type"])

    def test_a_wrong_method_on_an_api_route_returns_json(self):
        response = self.client.put("/api/health")
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.get_json()["error"], "method-not-allowed")


class TestApplicationCreation(WebTestCase):
    def test_the_application_starts_without_the_index_artifacts(self):
        app = create_app(self.tmp_path / "absent")
        self.assertEqual(app.test_client().get("/").status_code, 200)

    def test_creating_the_application_reads_no_api_key(self):
        with mock.patch.dict(
            os.environ, environment_without("GEMINI_API_KEY"), clear=True
        ):
            app = create_app(self.index_dir)
            client = app.test_client()
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/api/health").status_code, 200)

    def test_the_index_metadata_is_read_once_at_creation(self):
        with mock.patch(
            "app.web.read_index_entries", wraps=None
        ) as reader:
            reader.return_value = list(FIXTURE_ENTRIES)
            with mock.patch("app.web.read_index_manifest", return_value=dict(FIXTURE_MANIFEST)):
                app = create_app(self.index_dir)
                client = app.test_client()
                client.get("/api/context-options")
                client.get("/api/context-options")
        self.assertEqual(reader.call_count, 1)


if __name__ == "__main__":
    unittest.main()
