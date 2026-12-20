/* ==========================================================================
   VTU Assistant — data seam
   --------------------------------------------------------------------------
   This is the only file in the interface that knows where data comes from.
   app.js calls these functions and never reads storage itself.

   Every call is answered by the Flask application in app/web.py:

     getContextOptions()   -> GET  /api/context-options
     askQuestion(...)      -> POST /api/ask

   The academic context is offered from the index itself, so an option exists
   only because an indexed chunk records it (FR-CTX-01, FR-SCH-03).

   Context is a filter, never an assumption. The selection is forwarded as it
   stands; an unselected value is not sent, so the server never applies a
   constraint the student did not ask for and a regulation document (which
   records no scheme, semester or branch) is not excluded by one
   (REQUIREMENTS.md FR-CTX-03, section 5.2). The server reports back which
   filters it applied, and the reply states them.

   Two things are deliberately still local:

     * Suggested questions are the interface strings from the design brief in
       mock-data.js (UI-04 is not implemented yet: they are not yet drawn from
       the indexed material, and one of them names a section — circulars — that
       this index does not contain).
     * getCitationTarget() resolves inside the citation record. No indexed
       document records a source URL, so it resolves to 'unavailable' and the
       panel says so rather than linking somewhere invented (FR-CITE-06).

   Public interface
     getContextOptions()                 -> Promise<{scheme[],branch[],semester[]}>
     getSuggestedPrompts()               -> Promise<[{label,meta,question}]>
     findMissingContext(context)         -> string[]   (synchronous rule)
     askQuestion({question, context, confirmation?}) -> Promise<result>
     getCitationTarget(citation)         -> Promise<{status,url?,reason?}>

   askQuestion resolves to:
     { status:'needs-context', message, selected_semester, requested_semesters, choices }
     { status:'answered',     answer:{blocks[], sources[]} }
     { status:'no-evidence',  message }        <- refusal is an outcome, not an error
   and rejects with an Error carrying .userMessage when the request itself
   fails. Refusal (REF-03) and failure are deliberately different paths, so
   the interface can never present "I don't know" as a crash.
   ========================================================================== */

(function () {
  'use strict';

  var FIXTURES = window.VTU_FIXTURES;

  /* The context fields the interface offers and the server can filter on. */
  var CONTEXT_FIELDS = ['scheme', 'branch', 'semester'];

  var NETWORK_FAILURE =
    'The request could not reach the server. Your question has not been answered, ' +
    'and no answer has been guessed in its place.';
  var UNREADABLE_RESPONSE =
    'The server\'s response could not be read. Your question has not been answered, ' +
    'and no answer has been guessed in its place.';
  var UNKNOWN_OUTCOME =
    'The server returned an outcome this page does not know how to show. Your ' +
    'question has not been answered, and no answer has been guessed in its place.';

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function makeError(code, userMessage) {
    var error = new Error(userMessage);
    error.code = code;
    error.userMessage = userMessage;
    return error;
  }

  /* One request, parsed. A body that is not JSON yields null rather than a
     thrown parse error, so a plain-text 500 is reported as a failed request
     instead of as an unreadable one. */
  function requestJson(url, options) {
    return window.fetch(url, options).then(
      function (response) {
        return response.text().then(function (text) {
          var body = null;
          if (text) {
            try { body = JSON.parse(text); } catch (parseError) { body = null; }
          }
          return { ok: response.ok, body: body };
        });
      },
      function () { throw makeError('network-failed', NETWORK_FAILURE); }
    );
  }

  function failureMessage(body, fallback) {
    if (body && typeof body.message === 'string' && body.message.trim() !== '') {
      return body.message;
    }
    return fallback;
  }

  /* The selected context, minus every value the student did not choose. */
  function selectedContext(context) {
    var input = context || {};
    var chosen = {};
    CONTEXT_FIELDS.forEach(function (key) {
      var value = input[key];
      if (value === undefined || value === null) { return; }
      var text = String(value).trim();
      if (text !== '') { chosen[key] = text; }
    });
    return chosen;
  }

  /* No context value is demanded before a question is sent, and none is
     invented. Nothing here can know whether resolving a missing value would
     change the answer, and two of the three fields cannot: no indexed chunk
     records a branch, and a scheme or semester filter excludes every
     regulation document, which records neither. Requiring either would ask the
     student for a value that cannot improve the answer and can only narrow it.
     So the question is always asked, and the reply states the filter that was
     actually applied (REQUIREMENTS.md FR-CTX-03, section 5.2). */
  function findMissingContext() {
    return [];
  }

  function getContextOptions() {
    return requestJson('/api/context-options', { method: 'GET' }).then(function (result) {
      if (!result.ok || !result.body || !Array.isArray(result.body.syllabus_contexts) ||
          !CONTEXT_FIELDS.every(function (key) { return Array.isArray(result.body[key]); }) ||
          !result.body.syllabus_contexts.every(function (pair) {
            return pair && typeof pair.scheme === 'string' && typeof pair.semester === 'string';
          })) {
        throw makeError('context-unavailable', UNREADABLE_RESPONSE);
      }
      return result.body;
    });
  }

  /* Still the design-brief strings in mock-data.js; see the header note. */
  function getSuggestedPrompts() {
    var prompts = (FIXTURES && FIXTURES.suggestedPrompts) || [];
    return Promise.resolve(clone(prompts));
  }

  /* ------------------------------------------------------------------------
     Citation records
     ------------------------------------------------------------------------
     The server's citations are built from stored chunk metadata only, so this
     only renames and shapes them; it never adds a document, a version or a
     page the server did not send (FR-CITE-01, CIT-10).
     ------------------------------------------------------------------------ */

  function toSource(citation) {
    return {
      /* The chunk is the citation's identity: it is what binds this source to
         one exact document version and page. */
      citation_id: citation.chunk_id,
      document_id: citation.document_id,
      version_id: citation.version_id,
      title: citation.filename,
      document_type: citation.document_type,
      page_start: citation.page_start,
      page_end: citation.page_end,
      scheme: citation.scheme,
      branch: citation.branch,
      semester: citation.semester,
      subject_name: citation.subject_name,
      subject_code: citation.subject_code,
      module: citation.module,
      module_label: citation.module_label,
      /* No indexed document is served to the browser, so there is no preview
         URL. It is left null rather than filled with a guessed destination. */
      source_url: null
    };
  }

  function sourcesOf(body) {
    return (body.citations || []).map(toSource);
  }

  /* ------------------------------------------------------------------------
     Answer text
     ------------------------------------------------------------------------
     The model answers in markdown. It is converted into the structured blocks
     app.js renders, and every cell of text reaches the page through
     textContent, so document text can never execute as markup (NFR-SEC-03).
     ------------------------------------------------------------------------ */

  function stripInline(text) {
    return String(text === undefined || text === null ? '' : text)
      .replace(/`([^`]*)`/g, '$1')
      .replace(/\*\*([^*]+)\*\*/g, '$1')
      .replace(/__([^_]+)__/g, '$1')
      .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
      .replace(/(^|\s)\*([^*\n]+)\*(?=\s|$)/g, '$1$2')
      .replace(/(^|\s)_([^_\n]+)_(?=\s|$)/g, '$1$2')
      .trim();
  }

  function pipeCount(line) {
    var count = 0;
    for (var i = 0; i < line.length; i += 1) {
      if (line.charAt(i) === '|') { count += 1; }
    }
    return count;
  }

  function isTableSeparator(line) {
    return line.indexOf('-') !== -1 && /^[\s:|-]*$/.test(line);
  }

  function splitTableRow(line) {
    var inner = line.trim().replace(/^\|/, '').replace(/\|$/, '');
    return inner.split('|').map(function (cell) { return stripInline(cell); });
  }

  function markdownToBlocks(markdown) {
    var lines = String(markdown === undefined || markdown === null ? '' : markdown)
      .replace(/\r\n?/g, '\n')
      .split('\n');

    var blocks = [];
    var paragraph = [];
    var list = null;
    var table = null;

    function flushParagraph() {
      if (paragraph.length === 0) { return; }
      blocks.push({ kind: 'paragraph', text: stripInline(paragraph.join(' ')), refs: [] });
      paragraph = [];
    }

    function flushList() {
      if (!list) { return; }
      blocks.push({ kind: 'list', ordered: list.ordered, items: list.items });
      list = null;
    }

    function flushTable() {
      if (!table) { return; }
      var block = { kind: 'table', rows: table.rows, refs: [] };
      if (table.headers) { block.headers = table.headers; }
      blocks.push(block);
      table = null;
    }

    function flushAll() {
      flushParagraph();
      flushList();
      flushTable();
    }

    lines.forEach(function (raw, index) {
      var line = raw.trim();

      if (line === '') { flushAll(); return; }

      var heading = /^(#{1,6})\s+(.+)$/.exec(line);
      if (heading) {
        flushAll();
        blocks.push({ kind: 'heading', text: stripInline(heading[2]) });
        return;
      }

      if (pipeCount(line) >= 2) {
        flushParagraph();
        flushList();
        if (isTableSeparator(line)) { return; }
        var cells = splitTableRow(line);
        if (!table) { table = { headers: null, rows: [] }; }
        var next = (lines[index + 1] || '').trim();
        if (!table.headers && table.rows.length === 0 && isTableSeparator(next)) {
          table.headers = cells;
        } else {
          table.rows.push(cells);
        }
        return;
      }

      var bullet = /^[-*+]\s+(.+)$/.exec(line);
      var numbered = /^\d+[.)]\s+(.+)$/.exec(line);
      if (bullet || numbered) {
        flushParagraph();
        flushTable();
        var ordered = Boolean(numbered);
        if (!list || list.ordered !== ordered) {
          flushList();
          list = { ordered: ordered, items: [] };
        }
        list.items.push({ text: stripInline((bullet || numbered)[1]), refs: [] });
        return;
      }

      flushList();
      flushTable();
      paragraph.push(line);
    });

    flushAll();
    return blocks;
  }

  /* The filter the server reports it applied, in words. It is taken from the
     server's own echo, so it states what actually happened rather than what
     this page assumed (REQUIREMENTS.md section 5.2). */
  function appliedFilters(body) {
    var applied = body && body.filters && typeof body.filters === 'object' ? body.filters : {};
    var parts = [];
    if (applied.scheme) { parts.push(applied.scheme + ' scheme'); }
    if (applied.branch) { parts.push('Branch ' + applied.branch); }
    if (applied.semester) { parts.push('Semester ' + applied.semester); }
    return parts;
  }

  function scopeBlock(body) {
    var parts = appliedFilters(body);
    if (parts.length === 0) {
      return {
        kind: 'paragraph',
        text: 'Scope: no scheme, branch or semester filter was applied, so the ' +
          'whole indexed corpus was searched.',
        refs: []
      };
    }
    return {
      kind: 'paragraph',
      text: 'Scope: answered within ' + parts.join(' \u00b7 ') + '.',
      refs: []
    };
  }

  function toAnswer(body) {
    var blocks = markdownToBlocks(body.answer);
    /* Only a real answer carries a scope statement; a refusal says so itself. */
    blocks.push(scopeBlock(body));
    return { blocks: blocks, sources: sourcesOf(body) };
  }

  /* FR-SCH-04: a search that found nothing inside the selected context says so
     and points at clearing it, rather than silently widening the search. */
  function noEvidenceMessage(body) {
    var parts = appliedFilters(body);
    var message = failureMessage(body, 'No indexed document answers this question.');
    if (parts.length === 0) { return message; }
    return message + ' The search was limited to ' + parts.join(' \u00b7 ') +
      '; clearing the academic context searches the whole index instead.';
  }

  function askQuestion(payload) {
    var request = payload || {};
    var question = String(
      request.question === undefined || request.question === null ? '' : request.question
    ).trim();

    if (question === '') {
      return Promise.reject(makeError('empty-question', 'No question was provided.'));
    }

    var body = { question: question, context: selectedContext(request.context) };
    if (request.confirmation) { body.confirmation = request.confirmation; }
    return requestJson('/api/ask', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }).then(function (result) {
      var body = result.body || {};

      if (!result.ok) {
        throw makeError(body.error || 'request-failed', failureMessage(body, UNREADABLE_RESPONSE));
      }

      if (['needs-context', 'select-context', 'context-unavailable'].indexOf(body.status) !== -1) { return body; }
      if (body.status === 'answered') {
        return { status: 'answered', answer: toAnswer(body) };
      }

      if (body.status === 'no-evidence') {
        return { status: 'no-evidence', message: noEvidenceMessage(body) };
      }

      throw makeError('unexpected-outcome', UNKNOWN_OUTCOME);
    });
  }

  /* Resolves to the target the viewer should show. A citation whose source URL
     is absent or empty resolves to 'unavailable' rather than to a guessed
     destination — there is no branch here that invents a URL or a page. */
  function getCitationTarget(citation) {
    if (!citation) {
      return Promise.reject(makeError('unknown-citation', 'That source is not part of the current answer.'));
    }
    var raw = citation.source_url;
    var url = typeof raw === 'string' && raw.trim() !== '' ? raw.trim() : null;

    if (url) {
      return Promise.resolve({ status: 'available', url: url, citation: clone(citation) });
    }
    return Promise.resolve({ status: 'unavailable', reason: 'no-source-url', citation: clone(citation) });
  }

  window.VTUApi = {
    /* No consumer should mistake this module for fixture data any more: every
       answer and every citation now comes from the server. */
    isFixture: false,
    findMissingContext: findMissingContext,
    getContextOptions: getContextOptions,
    getSuggestedPrompts: getSuggestedPrompts,
    askQuestion: askQuestion,
    getCitationTarget: getCitationTarget
  };
})();
