"""Semester references and short-lived confirmations for the Flask question flow."""

from collections import OrderedDict
import hashlib
import json
import re
import secrets
from threading import Lock
from time import monotonic


# Match a semester label and its number together. Shared labels in lists
# ("3rd and 5th semesters", "semesters 3 and 5") apply to each member.
ORDINALS = "first second third fourth fifth sixth seventh eighth ninth tenth".split()
SEM_NUMBER = r"(?:10|[1-9])(?:st|nd|rd|th)?"
SEM_VALUE = rf"(?:{SEM_NUMBER}|{'|'.join(ORDINALS)})"
SEM_LIST = rf"{SEM_VALUE}(?:\s*(?:,|/|\band\b|\bor\b)\s*{SEM_VALUE}\b)*"
SEM_REFERENCES = re.compile(
    rf"\b(?:sem(?:ester)?s?\s+(?P<after>{SEM_LIST})|"
    rf"(?P<before>{SEM_LIST})\s+sem(?:ester)?s?\b(?!\s+{SEM_VALUE}\b))\b", re.I
)


def question_semesters(question: str) -> list[str]:
    values = []
    for match in SEM_REFERENCES.finditer(question.lower()):
        group = match.lastgroup
        for item in re.finditer(SEM_VALUE, match[group]):
            # In "semester 3 and 5 credits", 5 qualifies credits.
            offset = match.start(group)
            if group == "before" and re.search(
                r"\b(?:module|unit|course|marks?|credits?)\s+$", question[:offset + item.start()], re.I
            ):
                continue
            tail = question[offset + item.end():]
            if group == "after" and item.start() and re.match(
                r"\s+(?:marks?|credits?|modules?|hours?|points?)\b", tail, re.I
            ):
                continue
            word = item.group()
            value = str(ORDINALS.index(word) + 1) if word in ORDINALS else re.match(r"\d+", word)[0]
            if value not in values:
                values.append(value)
    return values


def scope_digest(question: str, context: dict) -> bytes:
    encoded = json.dumps([question, context], sort_keys=True).encode()
    return hashlib.sha256(encoded).digest()


class SemesterConfirmations:
    """Consume either choice once, atomically, for the exact question and context."""

    def __init__(self):
        self.pending = OrderedDict()
        self.lock = Lock()

    def offer(self, question, context, semesters):
        challenge = secrets.token_urlsafe(16)
        digests = {}
        choices = []
        for semester in semesters:
            token = challenge + "." + secrets.token_urlsafe(16)
            digests[token] = scope_digest(question, {**context, "semester": semester})
            choices.append({"semester": semester, "confirmation": token})
        with self.lock:
            # Bound memory even when users abandon the clarification panel.
            if len(self.pending) >= 256:
                self.pending.popitem(last=False)
            self.pending[challenge] = (monotonic() + 900, digests)
        return choices

    def consume(self, token, question, context):
        if not isinstance(token, str):
            return False
        challenge = token.partition(".")[0]
        with self.lock:
            entry = self.pending.get(challenge)
            if entry is None:
                return False
            deadline, digests = entry
            if monotonic() > deadline:
                del self.pending[challenge]
                return False
            if digests.get(token) != scope_digest(question, context):
                return False
            del self.pending[challenge]
            return True
