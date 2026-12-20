"""Exercise the production semester-choice UI in headless Chromium with offline responses."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


APP = Path(__file__).resolve().parents[1] / "app"
CHROME = (shutil.which("chromium") or shutil.which("google-chrome") or
          shutil.which("chrome") or str(Path(os.environ.get("ProgramFiles", "")) /
                                       "Google/Chrome/Application/chrome.exe"))

FIXTURE = """
<script>
const requests = [];
window.fetch = async (url, options) => {
  let body;
  if (url === '/api/context-options') {
    const values = xs => xs.map(value => ({value, label: value || 'Not set'}));
    body = {scheme: values(['', '2022', '2025', '2030']), branch: values(['']), semester: values(['', '3', '5', '7']),
      syllabus_contexts: [{scheme:'2022',semester:'3'}, {scheme:'2022',semester:'5'},
                         {scheme:'2025',semester:'3'}, {scheme:'2030',semester:'7'}]};
  } else if (url === '/api/ask') {
    const payload = JSON.parse(options.body);
    requests.push(payload);
    if (payload.question === 'Show the syllabus' && !payload.context.scheme) {
      body = {status:'select-context', message:'Choose an indexed scheme and semester.'};
    } else if (payload.question === 'Show the syllabus' && !payload.context.semester) {
      body = {status:'context-unavailable', message:'No syllabus is currently indexed for this selection.'};
    } else if (payload.context.scheme === '2025' && !payload.confirmation) {
      body = {status: 'needs-context', selected_semester: '3', requested_semesters: ['5'],
              message: 'Semester 5 is not indexed for this scheme.',
              choices: [{semester: '3', confirmation: 'choice3'}]};
      if (payload.question.includes('regulations')) {
        body.regulation_context = true;
        body.message = 'Which semester should I use for regulations?';
        body.choices.push({semester:'5', confirmation:'choice5'});
      }
    } else {
    body = payload.confirmation
      ? {status: 'no-evidence', message: 'Fixture complete', filters: payload.context}
      : {status: 'needs-context', selected_semester: '3', requested_semesters: ['5'],
         message: 'Semester 3 or Semester 5?', choices: [
           {semester: '3', confirmation: 'choice3'}, {semester: '5', confirmation: 'choice5'}]};
    }
  } else { throw Error('Unexpected URL'); }
  return {ok: true, text: async () => JSON.stringify(body)};
};
</script>
"""

CHECK = """
<script>
window.addEventListener('load', async () => {
  const el = id => document.getElementById(id);
  const select = (id, value) => {
    el(id).value = value;
    el(id).dispatchEvent(new Event('change', {bubbles: true}));
  };
  const check = (ok, message) => { if (!ok) throw Error(message); };
  const settle = () => new Promise(resolve => setTimeout(resolve, 0));
  try {
    for (const choice of ['3', '5']) {
      el('new-chat-btn').click();
      requests.length = 0;
      select('ctx-scheme', '2022');
      select('ctx-semester', '3');
      const question = 'Give me the 5th sem syllabus';
      el('composer-input').value = question;
      el('composer').requestSubmit();
      await settle();
      const buttons = el('semester-choices').querySelectorAll('button');
      check(!el('state-missing-context').hidden && buttons.length === 2, 'clarification panel');
      check(document.activeElement === buttons[0], 'keyboard focus');
      check(buttons[0].textContent === 'Continue with Semester 3', 'keep label');
      check(buttons[1].textContent === 'Switch to Semester 5', 'switch label');
      select('ctx-scheme', '2025');
      select('ctx-scheme', '2022');
      check(requests.length === 1, 'unrelated selector retried');
      const button = buttons[choice === '3' ? 0 : 1];
      button.click();
      button.click();
      await settle();
      check(requests.length === 2, 'retry count');
      check(requests.every(r => r.question === question), 'original question');
      check(requests[1].context.semester === choice && requests[1].confirmation === 'choice' + choice, 'confirmed scope');
      check(el('ctx-semester').value === choice, 'visible semester');
      check(document.querySelectorAll('#message-list .message--user').length === 1, 'duplicate message');
      check(!el('state-no-evidence').hidden, 'retry outcome');
    }
    document.body.dataset.testResult = 'passed';
  } catch (error) { document.body.dataset.testResult = error.message; }
});
</script>
"""


@unittest.skipUnless(Path(CHROME).is_file(), "Headless Chromium unavailable")
class TestSemesterChoiceUI(unittest.TestCase):
    def test_explicit_choices_and_single_retry(self):
        self.run_page(FIXTURE, CHECK)

    def test_dynamic_options_and_unavailable_clarification(self):
        self.run_page(FIXTURE, self.browser_check("""
          const scheme = id('ctx-scheme'), semester = id('ctx-semester');
          const options = () => Array.from(semester.options, entry => entry.value).join(',');
          const choose = (control, value) => {
            control.value = value;
            control.dispatchEvent(new Event('change', {bubbles:true}));
          };
          check(!scheme.disabled && semester.value === '' && options() === ',3,5,7', 'initial options');
          choose(scheme, '2022'); choose(semester, '3'); choose(scheme, '2025');
          check(options() === ',3' && semester.value === '3', 'retaining a valid semester');
          choose(scheme, '2022'); choose(semester, '5'); choose(scheme, '2025');
          check(semester.value === '' && id('semester-note').textContent.includes('Semester 5 was cleared'), 'clear and explain');
          choose(scheme, '2030');
          check(options() === ',7' && semester.value === '', 'metadata-driven pair');
          choose(scheme, '');
          check(options() === ',3,5,7' && semester.value === '', 'unset scheme');
          check(requests.length === 0, 'selector submitted');
          choose(scheme, '2025'); choose(semester, '3');
          id('composer-input').value = 'Give me the 5th sem syllabus';
          id('composer').requestSubmit();
          await new Promise(resolve => setTimeout(resolve, 0));
          check(id('semester-choices').children.length === 1 && !options().includes('5'), 'unavailable choice');
          check(id('context-missing-fields').textContent.includes('not indexed'), 'availability message');
          id('choose-academic-context').click();
          check(document.activeElement === scheme, 'context picker focus');
          choose(scheme, '2022'); choose(semester, '5');
          check(requests.length === 1, 'pending question submitted on change');
          id('retry-academic-context').click();
          check(requests.length === 2 && requests[1].context.semester === '5' &&
                !requests[1].confirmation && requests[1].question === requests[0].question, 'explicit retry');
        """))

    def test_unavailable_or_incomplete_metadata_leaves_controls_unset(self):
        for response in ("throw Error('offline');", "return {ok:true,text:async () => '{}'};"):
            fixture = "<script>window.fetch = async () => {" + response + "};</script>"
            with self.subTest(response=response):
                self.run_page(fixture, self.browser_check("""
                  check(!id('state-error').hidden, 'missing failure notice');
                  for (const key of ['scheme','semester']) {
                    const control = id('ctx-' + key);
                    check(control.disabled && control.options.length === 1 && control.value === '', 'invented choices');
                  }
                """))

    def test_context_outcomes_and_one_question_regulation_choice(self):
        self.run_page(FIXTURE, self.browser_check("""
          const submit = async question => {
            id('composer-input').value = question;
            id('composer').requestSubmit();
            await new Promise(resolve => setTimeout(resolve, 0));
          };
          const choose = (key, value) => {
            const control = id('ctx-' + key);
            control.value = value;
            control.dispatchEvent(new Event('change', {bubbles:true}));
          };
          await submit('Show the syllabus');
          check(!id('state-missing-context').hidden && id('context-missing-fields').textContent.includes('Choose'), 'select-context');
          choose('scheme', '2025');
          id('retry-academic-context').click();
          await new Promise(resolve => setTimeout(resolve, 0));
          check(id('context-missing-fields').textContent.includes('No syllabus'), 'context-unavailable');
          choose('semester','3');
          await submit('What are the semester 5 regulations?');
          const choice = id('semester-choices').lastElementChild;
          check(choice.textContent === 'Use Semester 5 for this question', 'explicit regulation scope');
          choice.click();
          await new Promise(resolve => setTimeout(resolve, 0));
          check(requests.at(-1).context.semester === '5' && requests.at(-1).confirmation === 'choice5', 'regulation retry');
          check(id('ctx-semester').value === '3' && id('ctx-semester').options.length === 2, 'syllabus selector preserved');
        """))

    @staticmethod
    def browser_check(checks):
        return """<script>window.addEventListener('load', async () => {
          const id = key => document.getElementById(key);
          const check = (ok, message) => { if (!ok) throw Error(message); };
          try { """ + checks + """
            document.body.dataset.testResult = 'passed';
          } catch (error) { document.body.dataset.testResult = error.message; }
        });</script>"""

    def run_page(self, fixture_js, checks):
        page = (APP / "templates/index.html").read_text(encoding="utf-8")
        page = re.sub(r"\{\{ url_for\('static', filename='([^']+)'\) \}\}",
                      lambda m: (APP / "static" / m[1]).as_uri(), page)
        page = page.replace("</head>", fixture_js + "</head>").replace("</body>", checks + "</body>")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            fixture = Path(tmp) / "index.html"
            fixture.write_text(page, encoding="utf-8")
            result = subprocess.run([
                CHROME, "--headless", "--disable-gpu", "--disable-background-networking",
                "--no-first-run", "--disable-extensions", "--no-proxy-server",
                "--host-resolver-rules=MAP * ~NOTFOUND", "--virtual-time-budget=3000",
                f"--user-data-dir={Path(tmp) / 'profile'}", "--dump-dom", fixture.as_uri(),
            ], capture_output=True, timeout=45, check=True)
        marker = re.search(rb'<body[^>]* data-test-result="([^"]*)"', result.stdout)
        self.assertIsNotNone(marker, "Browser did not finish the UI checks")
        self.assertEqual(marker[1], b"passed")
