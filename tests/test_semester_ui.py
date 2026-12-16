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
    body = {scheme: values(['', '2022', '2025']), branch: values(['']), semester: values(['', '3', '5'])};
  } else if (url === '/api/ask') {
    const payload = JSON.parse(options.body);
    requests.push(payload);
    body = payload.confirmation
      ? {status: 'no-evidence', message: 'Fixture complete', filters: payload.context}
      : {status: 'needs-context', selected_semester: '3', requested_semesters: ['5'],
         message: 'Semester 3 or Semester 5?', choices: [
           {semester: '3', confirmation: 'choice3'}, {semester: '5', confirmation: 'choice5'}]};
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
        page = (APP / "templates/index.html").read_text(encoding="utf-8")
        page = re.sub(r"\{\{ url_for\('static', filename='([^']+)'\) \}\}",
                      lambda m: (APP / "static" / m[1]).as_uri(), page)
        page = page.replace("</head>", FIXTURE + "</head>").replace("</body>", CHECK + "</body>")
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
