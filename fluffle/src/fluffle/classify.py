"""Heuristic: does a message read like a request to the recipient?

Errs toward True: a false positive only holds a message for the operator,
a false negative lets an unvetted request through.
"""
import re

_VERBS = (
    "run|rerun|re-run|go|edit|update|change|fix|delete|remove|add|create|write|"
    "peek|check|stop|wait|merge|commit|push|install|restart|send|tell|kill|revert|"
    "make|open|start|read|show|look|test|try|use|apply|rebase|pull|drop|rename|"
    "move|deploy|build|ping|reply|respond|ask|let|take|give|set|clean|reset|"
    "review|look|find|look"
)
# Only an explicit "<verb> is/are/was/were" is treated as a statement
# ("peek is done"); every other leading verb counts as an imperative.
_STATUS_NEXT = r"(?:is|are|was|were)"
_LEAD = r"(?:ok|okay|then|and|so|thanks|thx|also|now|next|sure)\b[\s,:-]*"

_PATTERNS = [
    re.compile(rf"(?:^|[.!?;:,\n-]\s*)(?:{_LEAD})*(?:{_VERBS})\b(?!\s+{_STATUS_NEXT}\b)", re.I),
    re.compile(r"\bplease\b", re.I),
    re.compile(r"\b(?:can|could|would|will)\s+you\b", re.I),
    re.compile(r"\b(?:don't|dont|do\s+not)\b", re.I),
    re.compile(r"\byou\b[^?]*\?", re.I),
    re.compile(r"\b(?:need|want|require)s?\s+you\s+to\b|\bI(?:'d| would)? (?:like|want) you\b", re.I),
    re.compile(r"\b(?:make\s+sure|ensure)\b", re.I),
]


def looks_like_request(body: str) -> bool:
    text = body.strip()
    return any(p.search(text) for p in _PATTERNS)
