"""Ticket template, parsing, validation against Jira createmeta, payload building and draft storage."""

import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .adf import to_adf
from .jira_api import JiraClient, JiraError
from .sources.jira_sprint import Sprint, parse_issues

SEPARATOR = "--- description below this line ---"
ERROR_PREFIX = "# ERROR: "
KEYS = ("project", "type", "summary", "priority", "labels", "sprint", "assign")
SUBMITTED_MARK = "# SUBMITTED? check Jira for this summary before resubmitting"
SUMMARY_MAX = 255
_KEY_RE = re.compile(r"^([A-Za-z]+)\s*:\s*(.*)$")
_PROJECT_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_SUPPORTED = {"project", "issuetype", "summary", "description", "priority", "labels", "assignee", "reporter"}


class TemplateError(Exception):
    """One or more validation errors, each a single line of text."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class Draft:
    project: str
    type: str
    summary: str
    priority: str | None
    labels: tuple[str, ...]
    sprint: str
    assign: str
    description: str


@dataclass(frozen=True)
class Resolved:
    type_id: str
    priority_id: str | None
    account_id: str | None
    sprint_choices: tuple[Sprint, ...]
    sprint_field_on_create: str | None


def render_template(project: str, issue_type: str) -> str:
    """The blank ticket template, pre-filled with project and type."""
    return (
        "# New Jira issue. Lines starting with # are ignored.\n"
        "# Save with an empty Summary to cancel.\n"
        f"Project: {project}\n"
        f"Type: {issue_type}\n"
        "Summary:\n"
        "Priority:\n"
        "Labels:\n"
        "Sprint: current\n"
        "Assign: me\n"
        f"{SEPARATOR}\n"
    )


def with_errors(text: str, errors: list[str]) -> str:
    """text with earlier '# ERROR: ' lines removed and one per error prepended."""
    kept = [ln for ln in text.split("\n") if not ln.startswith(ERROR_PREFIX)]
    return "".join(f"{ERROR_PREFIX}{e}\n" for e in errors) + "\n".join(kept)


def parse(text: str) -> Draft | None:
    """Parse the edited template. None means cancel (empty summary); TemplateError lists every problem."""
    errors: list[str] = []
    values: dict[str, str] = {}
    lines = text.split("\n")
    sep_at = next((i for i, ln in enumerate(lines) if ln.strip() == SEPARATOR), None)
    header = lines if sep_at is None else lines[:sep_at]
    for ln in header:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        m = _KEY_RE.match(ln.strip())
        if not m:
            errors.append(f"unrecognised line: {ln.strip()[:60]}")
            continue
        key, value = m.group(1).lower(), m.group(2).strip()
        if key not in KEYS:
            errors.append(f"unknown key: {m.group(1)}")
        elif key in values:
            errors.append(f"duplicate key: {m.group(1)}")
        else:
            values[key] = value
    if not values.get("summary"):
        return None
    if sep_at is None:
        errors.append(f"missing separator line: {SEPARATOR}")
    summary = values["summary"]
    if len(summary) > SUMMARY_MAX:
        errors.append(f"Summary is {len(summary)} characters; the limit is {SUMMARY_MAX}")
    sprint = values.get("sprint", "none").lower()
    if sprint not in ("current", "none"):
        errors.append(f"Sprint must be current or none, not {values['sprint']}")
    assign = values.get("assign", "none").lower()
    if assign not in ("me", "none"):
        errors.append(f"Assign must be me or none, not {values['assign']}")
    if not values.get("project"):
        errors.append("Project is required")
    elif not _PROJECT_RE.fullmatch(values["project"].upper()):
        errors.append("Project must be a Jira project key such as DEMO")
    if not values.get("type"):
        errors.append("Type is required")
    if errors:
        raise TemplateError(errors)
    description = "\n".join(lines[sep_at + 1:]).strip("\n")
    return Draft(
        project=values["project"].upper(),
        type=values["type"],
        summary=summary,
        priority=values.get("priority") or None,
        labels=tuple(values.get("labels", "").replace(",", " ").split()),
        sprint=sprint,
        assign=assign,
        description=description,
    )


async def _cached(cache: dict, key: tuple, load):
    if key not in cache:
        cache[key] = await load()
    return cache[key]


def _find(items: list[dict], name: str) -> dict | None:
    return next((i for i in items if str(i.get("name", "")).lower() == name.lower()), None)


async def _find_sprints(draft: Draft, client: JiraClient, known: list[Sprint], sprint_field: str) -> tuple[Sprint, ...]:
    if known:
        return tuple(known)
    raw = await client.search(f"project = {draft.project} AND sprint in openSprints()", [sprint_field],
                              cap=1, page=1)
    found: dict[int, Sprint] = {}
    for issue in parse_issues(raw, sprint_field, None):
        for s in issue.sprints:
            found.setdefault(s.id, s)
    return tuple(found.values())


async def resolve(draft: Draft, client: JiraClient, *, known_sprints: list[Sprint], sprint_field: str,
                  meta_cache: dict) -> Resolved:
    """Check the draft against Jira and look up ids. Raises one TemplateError carrying every problem found."""
    try:
        types = await _cached(meta_cache, ("types", draft.project), lambda: client.issue_types(draft.project))
    except JiraError as exc:
        if exc.status in (400, 404):
            raise TemplateError([f"project {draft.project} not found or not visible"]) from None
        raise
    if not types:
        raise TemplateError([f"project {draft.project} not found or not visible"])
    errors: list[str] = []
    itype = _find(types, draft.type)
    type_id = priority_id = None
    on_create = None
    if itype is None:
        names = ", ".join(sorted(str(t.get("name")) for t in types))
        errors.append(f"type {draft.type} not in: {names}")
    else:
        type_id = str(itype["id"])
        fields = await _cached(meta_cache, ("fields", draft.project, type_id),
                               lambda: client.create_fields(draft.project, type_id))
        if draft.priority:
            pri = next((f for f in fields if f.get("fieldId") == "priority"), None)
            allowed = (pri or {}).get("allowedValues") or []
            hit = _find(allowed, draft.priority)
            if hit is None:
                names = ", ".join(str(a.get("name")) for a in allowed)
                errors.append(f"priority {draft.priority} not in: {names}")
            else:
                priority_id = str(hit["id"])
        supported = _SUPPORTED | {sprint_field}
        for f in fields:
            if f.get("required") and not f.get("hasDefaultValue") and f.get("fieldId") not in supported:
                errors.append(f"required field not supported: {f.get('name') or f.get('fieldId')}; "
                              "file this one in the browser")
        if any(f.get("fieldId") == sprint_field for f in fields):
            on_create = sprint_field
    choices: tuple[Sprint, ...] = ()
    if draft.sprint == "current" and not errors:
        choices = await _find_sprints(draft, client, known_sprints, sprint_field)
        if not choices:
            errors.append(f"no open sprint found for {draft.project}; use `Sprint: none`")
    account_id = None
    if draft.assign == "me" and not errors:
        if ("me",) not in meta_cache:
            me = await client.myself()
            meta_cache[("me",)] = me.get("accountId") if isinstance(me, dict) else None
        account_id = meta_cache[("me",)]
        if not account_id:
            errors.append("could not determine your account id")
    if errors:
        raise TemplateError(errors)
    return Resolved(type_id, priority_id, account_id, choices, on_create)


def build_payload(draft: Draft, resolved: Resolved, sprint: Sprint | None) -> dict:
    """The POST /rest/api/3/issue body."""
    fields: dict = {
        "project": {"key": draft.project},
        "issuetype": {"id": resolved.type_id},
        "summary": draft.summary,
        "description": to_adf(draft.description),
    }
    if resolved.priority_id:
        fields["priority"] = {"id": resolved.priority_id}
    if draft.labels:
        fields["labels"] = list(draft.labels)
    if draft.assign == "me" and resolved.account_id:
        fields["assignee"] = {"accountId": resolved.account_id}
    if resolved.sprint_field_on_create and sprint is not None:
        fields[resolved.sprint_field_on_create] = sprint.id
    return {"fields": fields}


def state_dir() -> Path:
    """Draft directory ($GLANCE_STATE_DIR or ~/.local/state/glance), created with mode 0700."""
    env = os.environ.get("GLANCE_STATE_DIR")
    path = Path(env).expanduser() if env else Path.home() / ".local" / "state" / "glance"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def _draft_path() -> Path:
    return state_dir() / "draft.txt"


def save_draft(text: str) -> None:
    """Write the draft atomically with mode 0600."""
    path = _draft_path()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".draft-")
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_draft() -> str | None:
    try:
        return _draft_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def clear_draft() -> None:
    _draft_path().unlink(missing_ok=True)


def unmark(text: str) -> str:
    """text without a leading SUBMITTED_MARK line."""
    head, sep, rest = text.partition("\n")
    return rest if sep and head == SUBMITTED_MARK else text


def mark_submitting(text: str) -> None:
    """Save the draft with SUBMITTED_MARK as its first line: a create is about to be sent."""
    save_draft(f"{SUBMITTED_MARK}\n{unmark(text)}")
