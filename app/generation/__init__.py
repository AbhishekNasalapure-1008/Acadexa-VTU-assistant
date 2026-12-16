"""Grounded answer generation with Google Gemini for the VTU Assistant.

This package is the last stage of the pipeline. It takes the student's question
and the chunks the dense retriever in :mod:`app.retrieval` actually returned, and
asks Gemini for an answer constrained to that evidence.

What lives here:

* :mod:`app.generation.prompt` - the pure assembly step: the grounding rules, the
  labelled and explicitly delimited untrusted-evidence channel (FR-GEN-01,
  FR-GEN-05, GEN-05), and the citation records built from stored chunk metadata
  alone (FR-CITE-01, CIT-10).
* :mod:`app.generation.gemini` - the Gemini adapter: the SDK boundary, the
  generation configuration, the structured-output contract, and the result.

Scope boundaries: no retrieval, no chunking, no FAISS, no Flask routes, no
frontend. This package never selects evidence; it consumes what
:class:`app.retrieval.search.Retriever` returned, so a citation can never name a
document, version or page the retriever did not supply. The API key is read on
the server from an environment variable, with the repository-root ``.env`` as a
fallback for variables the environment does not define, and it never appears in
output, in a manifest, in source, or in a log.
"""
