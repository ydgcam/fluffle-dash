"""glance doctor: read-only checks of the config, the token and the Jira scopes. Never prints the token."""

import asyncio
from dataclasses import fields as dc_fields
from typing import TextIO

from .bitbucket_api import AUTH_FAILED as BB_AUTH_FAILED
from .bitbucket_api import BitbucketClient, BitbucketError
from .browser import safe_pr_url
from .config import Config, effective_available_jql
from .jira_api import AUTH_FAILED, JiraClient, JiraError
from .render import clean
from .secret import SecretMissing
from .sources.jira_sprint import find_sprint_field
from .sources.ticket_repos import project_of

EXAMPLE_HINT = (
    "copy glance.example.toml (next to glance's config.py) to ~/.config/glance/glance.toml and edit it"
)
_REQUIRED = ("api_base", "browse_base", "email")
MY_PRS = "bitbucket my PRs listing"


class _Report:
    def __init__(self, out: TextIO):
        self.out = out
        self.failed = False

    def line(self, status: str, name: str, detail: str = "") -> None:
        detail = clean(detail)  # Jira error text and TOML key names are untrusted
        text = f"{status:<4} {name}" + (f": {detail}" if detail else "")
        print(text, file=self.out)
        if status == "FAIL":
            self.failed = True


def _jira_status(exc: Exception) -> str:
    """Never Jira's error text, which can echo the JQL or a project key.

    With a status: the code only (plus "auth failed" for 401/403). Without one, the message is glance's own fixed
    text (network type, token missing, unexpected response), so it is printed.
    """
    if isinstance(exc, JiraError):
        if exc.status is None:
            return str(exc)
        if exc.status in (401, 403):
            return f"status {exc.status} (auth failed)"
        return f"status {exc.status}"
    return f"unexpected {type(exc).__name__}"


def _is_auth(exc: Exception) -> bool:
    return isinstance(exc, JiraError) and (exc.status in (401, 403) or str(exc) == AUTH_FAILED)


async def doctor(cfg: Config, client: JiraClient | None, out: TextIO, *,
                 bitbucket: BitbucketClient | None = None, launch=None) -> int:
    """Run the Jira checks, then the Bitbucket checks when [reviews] is configured, then (given a
    doctor_launch.Probe) the launch checks. 0 when all pass, else 1; launch problems are warnings only."""
    code = await _jira_checks(cfg, client, out)
    if cfg.found and cfg.reviews is not None:
        code = max(code, await _bitbucket_checks(cfg, bitbucket, out))
    if launch is not None:
        from .doctor_launch import launch_checks
        rep = _Report(out)
        await asyncio.to_thread(launch_checks, cfg, rep, launch)
        code = max(code, 1 if rep.failed else 0)
    return code


def _bb_is_auth(exc: Exception) -> bool:
    return isinstance(exc, BitbucketError) and (exc.status in (401, 403) or str(exc) == BB_AUTH_FAILED)


def _bb_status(exc: Exception) -> str:
    """Status code only (never the API's message, which can name a repository)."""
    if isinstance(exc, BitbucketError):
        return f"status {exc.status}" if exc.status is not None else "no response"
    return f"unexpected {type(exc).__name__}"


async def _bitbucket_checks(cfg: Config, bitbucket: BitbucketClient | None, out: TextIO) -> int:
    """Read-only (GET) checks of the Bitbucket token, user, repos, the operator's own PRs, a task sample and the
    scopes."""
    rep = _Report(out)
    reviews = cfg.reviews
    assert reviews is not None
    rest = ["bitbucket user", "bitbucket repos", MY_PRS, "task creator uuid", "pr link check"]

    def skip_rest(start: int, reason: str) -> None:
        for name in rest[start:]:
            rep.line("skip", name, reason)

    if bitbucket is None:
        rep.line("FAIL", "bitbucket client", "no Bitbucket client available")
        skip_rest(0, "no client")
        return 1

    # token (value is never kept or printed)
    try:
        found = bool(await asyncio.to_thread(bitbucket._token))
    except SecretMissing:
        found = False
    except Exception as exc:
        rep.line("FAIL", "bitbucket token", f"unexpected {type(exc).__name__}")
        skip_rest(0, "no token")
        return 1
    if not found:
        rep.line("FAIL", "bitbucket token", f"missing (kc-save {reviews.token_service})")
        skip_rest(0, "no token")
        return 1
    rep.line("ok", "bitbucket token", "found")

    # user (only needed when me_uuid is not configured)
    me = reviews.me_uuid
    if me:
        rep.line("skip", "bitbucket user", "me_uuid configured")
    else:
        try:
            uuid = (await bitbucket.me()).get("uuid")
            if not isinstance(uuid, str) or not uuid:
                rep.line("FAIL", "bitbucket user", "no uuid in response; set reviews.me_uuid")
                skip_rest(1, "user failed")
                return 1
            me = uuid
            rep.line("ok", "bitbucket user", "ok")
        except Exception as exc:
            rep.line("FAIL", "bitbucket user", _bb_status(exc))
            skip_rest(1, "auth failed" if _bb_is_auth(exc) else "user failed")
            return 1

    # repos: each failure is reported by status only
    ok = 0
    failures: list[str] = []
    first_prs: list[dict] = []
    for i, repo in enumerate(reviews.repos):
        try:
            prs = await bitbucket.open_prs(repo, me)
        except Exception as exc:
            if _bb_is_auth(exc):
                rep.line("FAIL", "bitbucket repos", "auth failed")
                skip_rest(2, "auth failed")
                return 1
            failures.append(_bb_status(exc))
            continue
        ok += 1
        if i == 0:
            first_prs = prs
    detail = f"{ok} ok, {len(failures)} failed" + (f" ({', '.join(failures)})" if failures else "")
    rep.line("FAIL" if failures else "ok", "bitbucket repos", detail)

    # the operator's own open PRs (the Reviews panel's YOURS rows): status only on failure
    try:
        await bitbucket.my_prs(me)
    except Exception as exc:
        rep.line("FAIL", MY_PRS, _bb_status(exc))
    else:
        rep.line("ok", MY_PRS)

    # task sample: verifies the classifier's creator-uuid assumption
    pr_id = first_prs[0].get("id") if first_prs else None
    if not isinstance(pr_id, int):
        rep.line("skip", "task creator uuid", "no open PR in the first repo to sample")
    else:
        try:
            tasks = await bitbucket.tasks(reviews.repos[0], pr_id)
        except Exception as exc:
            rep.line("FAIL", "task creator uuid", _bb_status(exc))
        else:
            if not tasks:
                rep.line("skip", "task creator uuid", "no tasks on the sample PR")
            else:
                n = sum(1 for t in tasks if t["creator"]["uuid"])
                rep.line("ok" if n == len(tasks) else "warn", "task creator uuid",
                         f"present on {n}/{len(tasks)} sample tasks")

    # link check: the app's own URL validator on the sample PR's own link (never printed)
    if not isinstance(pr_id, int):
        rep.line("skip", "pr link check", "no open PR in the first repo to sample")
    else:
        links = first_prs[0].get("links")
        html = links.get("html") if isinstance(links, dict) else None
        href = html.get("href") if isinstance(html, dict) else None
        if safe_pr_url(href, reviews.workspace, reviews.repos[0], pr_id) is not None:
            rep.line("ok", "pr link check", "accepted")
        else:
            rep.line("FAIL", "pr link check", "refused (glance would not open this PR)")

    # scopes cannot be proven
    print("ok   bitbucket scopes: cannot be proven; verify in your Atlassian account settings that the token has:",
          file=out)
    print("       read:pullrequest:bitbucket", file=out)
    print("       read:repository:bitbucket", file=out)
    if not reviews.me_uuid:
        print("       account read, for /2.0/user (not needed once reviews.me_uuid is set)", file=out)
    return 1 if rep.failed else 0


PROJECT_SCAN = 200


async def _project_repo_check(cfg: Config, client: JiraClient, rep: "_Report") -> None:
    """Warn about sprint projects [project_repos] does not map: their tickets group by branch or as "unmapped"."""
    if not cfg.project_repos:
        rep.line("skip", "project repos", "no [project_repos]; sprint tickets group by their branch's repo only")
        return
    try:
        issues = await client.search(cfg.jira.jql, ["summary"], cap=PROJECT_SCAN)
    except Exception as exc:
        rep.line("warn", "project repos", f"could not list sprint issues: {_jira_status(exc)}")
        return
    projects = {project_of(i["key"]) for i in issues if isinstance(i, dict) and isinstance(i.get("key"), str)}
    missing = sorted(projects - cfg.project_repos.keys())
    if missing:
        rep.line("warn", "project repos", f"not in [project_repos]: {', '.join(missing)}")
    else:
        rep.line("ok", "project repos", f"all {len(projects)} sprint project(s) mapped")


async def _jira_checks(cfg: Config, client: JiraClient | None, out: TextIO) -> int:
    """Run steps 1-7 in order; return 0 when every check passes, else 1. Issues no writes."""
    rep = _Report(out)
    names = ["token", "myself", "search", "sprint field", "createmeta", "scopes"]

    def skip_rest(start: int, reason: str) -> None:
        for name in names[start:]:
            rep.line("skip", name, reason)

    # 1. config
    if not cfg.found:
        rep.line("FAIL", "config", f"no file at {cfg.path}")
        print(EXAMPLE_HINT, file=out)
        return 1
    jira = cfg.jira
    if jira is None:
        rep.line("ok", "config", f"{cfg.path} parses; [jira] not configured or disabled")
        skip_rest(0, "jira not configured")
        return 1 if rep.failed else 0
    keys = [f.name for f in dc_fields(jira) if f.name in _REQUIRED or getattr(jira, f.name)]
    rep.line("ok", "config", f"{cfg.path} parses; jira keys set: {', '.join(keys)}")
    for warning in cfg.warnings:
        rep.line("warn", "config", warning)
    if client is None:
        rep.line("FAIL", "client", "no Jira client available")
        skip_rest(0, "no client")
        return 1

    # 2. token (value is never kept or printed)
    try:
        value = await asyncio.to_thread(client._token)
        found = bool(value)
        value = ""
    except SecretMissing:
        found = False
    except Exception as exc:
        rep.line("FAIL", "token", f"unexpected {type(exc).__name__}")
        skip_rest(1, "no token")
        return 1
    if not found:
        rep.line("FAIL", "token", f"missing (kc-save {jira.token_service})")
        skip_rest(1, "no token")
        return 1
    rep.line("ok", "token", "found")

    # 3. myself
    try:
        await client.myself()
    except Exception as exc:
        rep.line("FAIL", "myself", _jira_status(exc))
        skip_rest(2, "myself failed")
        return 1
    rep.line("ok", "myself", "token and gateway work")

    # 4. search with the configured JQL
    try:
        await client.search(jira.jql, ["summary"], cap=1)
        rep.line("ok", "search", "read scope works")
    except Exception as exc:
        rep.line("FAIL", "search", _jira_status(exc))
        if _is_auth(exc):
            skip_rest(3, "auth failed")
            return 1

    # 4b. the Available JQL, one capped search
    available = effective_available_jql(jira)
    if available is None:
        rep.line("skip", "available", "no jira.available_jql or default_project")
    else:
        try:
            await client.search(available, ["summary"], cap=1)
            rep.line("ok", "available", "jql works")
        except Exception as exc:
            rep.line("FAIL", "available", _jira_status(exc))
            if _is_auth(exc):
                skip_rest(3, "auth failed")
                return 1

    # 4c. every sprint project has a repo in [project_repos]
    await _project_repo_check(cfg, client, rep)

    # 5. sprint field discovery
    sprint_field = jira.sprint_field
    try:
        discovered = find_sprint_field(await client.fields())
        if jira.sprint_field:
            rep.line("ok", "sprint field", f"{jira.sprint_field} (configured)")
        elif discovered:
            sprint_field = discovered
            rep.line("ok", "sprint field", discovered)
        else:
            rep.line("FAIL", "sprint field", "not found; set jira.sprint_field")
    except Exception as exc:
        rep.line("FAIL", "sprint field", _jira_status(exc))
        if _is_auth(exc):
            skip_rest(4, "auth failed")
            return 1

    # 6. createmeta for the default project, and whether Sprint is on the create screen
    on_screen: bool | None = None
    if not jira.default_project:
        rep.line("skip", "createmeta", "no jira.create.default_project")
    else:
        try:
            types = await client.issue_types(jira.default_project)
            want = jira.default_type.casefold()
            wanted = next((t for t in types if str(t.get("name", "")).casefold() == want), None)
            rep.line("ok", "createmeta", f"project visible, {len(types)} issue types")
            if wanted is None:
                rep.line("FAIL", "createmeta", f"type {jira.default_type} not in project")
            elif not sprint_field:
                rep.line("skip", "createmeta", "sprint field unknown, cannot check create screen")
            else:
                screen = await client.create_fields(jira.default_project, str(wanted.get("id")))
                on_screen = any(f.get("fieldId") == sprint_field for f in screen)
                note = "" if on_screen else " (agile write:sprint:jira-software scope needed if no)"
                rep.line("ok", "createmeta", f"sprint field on create screen: {'yes' if on_screen else 'no'}{note}")
        except Exception as exc:
            rep.line("FAIL", "createmeta", _jira_status(exc))

    # 7. scopes cannot be proven without writing
    print("ok   scopes: writes are not tested; the token needs these (Atlassian account settings > API tokens):", file=out)
    print("       read:jira-work", file=out)
    print("       write:jira-work", file=out)
    if on_screen is not True:
        print("       write:sprint:jira-software (only if the line above says no)", file=out)
    return 1 if rep.failed else 0
