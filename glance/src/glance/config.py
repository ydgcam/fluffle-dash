"""glance configuration: ~/.config/glance/glance.toml, machine-local."""

import math
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_JQL = "assignee = currentUser() AND sprint in openSprints() ORDER BY Rank"
MIN_JIRA_INTERVAL = 60.0
MIN_REVIEWS_INTERVAL = 60.0
MIN_TASK_TTL = 300.0
MIN_AVAILABLE_INTERVAL = 120.0
MIN_CONTAINER_STATS_INTERVAL = 10.0
MIN_CONTAINER_DISK_INTERVAL = 30.0
AVAILABLE_TEMPLATE = (
    'project = {project} AND assignee is EMPTY AND sprint in openSprints() '
    'AND statusCategory = "To Do" ORDER BY Rank'
)
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,61}")
UUID_BRACED_RE = re.compile(r"\{[0-9a-f-]{36}\}")
_PROJECT_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


class ConfigError(Exception):
    """The config file is unusable; the message says where and why."""


def is_https_url(value: str) -> bool:
    """True when value parses as an https URL with a host (and a valid port, if any)."""
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 (raises ValueError on a bad port)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname)


@dataclass(frozen=True)
class Refresh:
    sessions: float = 3.0
    containers: float = 10.0
    worktrees: float = 15.0
    worktrees_full: float = 120.0
    jira: float = 120.0
    reviews: float = 180.0
    available: float = 300.0
    container_stats: float = 15.0
    container_disk: float = 60.0

    @property
    def podman(self) -> float:
        """Deprecated read-only alias of `containers`."""
        return self.containers


@dataclass(frozen=True)
class ContainersConfig:
    podman: bool = True
    docker: bool = True
    docker_disk_gb: float = 0.0
    warn_pct: float = 80.0
    crit_pct: float = 90.0
    prune_hint_gb: float = 5.0


@dataclass(frozen=True)
class NeedsConfig:
    """The key bar's "needs you" badge: which signals count, and whether a rise rings the terminal bell."""

    sessions: bool = True
    fluffle: bool = True
    prs: bool = True  # the operator's own PRs
    reviews: bool = True  # PRs the operator reviews
    bell: bool = False


@dataclass(frozen=True)
class JiraConfig:
    api_base: str
    browse_base: str
    email: str
    token_service: str = "jira-api-token"
    token_account: str = ""
    jql: str = DEFAULT_JQL
    sprint_field: str = ""
    points_field: str = ""
    dry_run: bool = False
    default_project: str = ""
    default_type: str = "Story"
    available_jql: str = ""


def effective_available_jql(cfg: JiraConfig) -> str | None:
    """The JQL for the Available panel, or None when it is off (no JQL and no default project)."""
    jql = cfg.available_jql.strip()
    if jql:
        return jql  # whitespace-only counts as unset: an empty JQL would list arbitrary issues
    if cfg.default_project:
        return AVAILABLE_TEMPLATE.format(project=cfg.default_project)
    return None


@dataclass(frozen=True)
class ReviewsConfig:
    workspace: str
    repos: tuple[str, ...]
    email: str
    token_service: str = "bitbucket-api-token"
    token_account: str = ""
    me_uuid: str = ""
    browser: tuple[str, ...] = ()  # empty: the system opener (open on macOS, wslview or xdg-open elsewhere)
    stale_days: int = 5
    task_ttl: float = 900.0


@dataclass(frozen=True)
class SprintFlagsConfig:
    """The swimlane check's board columns: the review and hold names set a role; the others name suggested moves."""

    progress_status: str = "In Progress"
    review_status: str = "Ready"
    done_status: str = "Done"
    hold_statuses: tuple[str, ...] = ("Blocked",)


# kind -> (default first prompt, the placeholder its argument fills). The defaults are the tk plugin's skills.
LAUNCH_DEFAULTS = {
    "start": ("/start-ticket {key}", "{key}"),
    "resume": ("/resume-ticket {key}", "{key}"),
    "assist": ("/pr-assist {key}", "{key}"),
    "review": ("/review-pr {url}", "{url}"),
}
LAUNCH_MAX = 200


@dataclass(frozen=True)
class LaunchConfig:
    """The first prompt of each launch shortcut: a template with one placeholder, or "" for a shortcut that is off."""

    prompts: dict[str, str] = field(default_factory=lambda: {k: v[0] for k, v in LAUNCH_DEFAULTS.items()})


@dataclass(frozen=True)
class Config:
    refresh: Refresh
    roots: list[Path] | None
    exclude: list[str]
    jira: JiraConfig | None
    warnings: list[str]
    path: Path
    found: bool
    reviews: ReviewsConfig | None = None
    containers: ContainersConfig = ContainersConfig()
    sprint_flags: SprintFlagsConfig | None = None  # None: the swimlane check is off
    project_repos: dict[str, str] = field(default_factory=dict)  # Jira project key -> repo name, for grouping
    launch: LaunchConfig = LaunchConfig()
    needs: NeedsConfig = NeedsConfig()

    @property
    def podman_enabled(self) -> bool:
        """Deprecated read-only alias of `containers.podman`."""
        return self.containers.podman


DEFAULT_PATH = "~/.config/glance/glance.toml"


def default_path() -> Path:
    """$GLANCE_CONFIG, else ~/.config/glance/glance.toml."""
    env = os.environ.get("GLANCE_CONFIG")
    if env:
        return Path(env).expanduser()
    return Path(DEFAULT_PATH).expanduser()


_JIRA_KEYS = {"enabled", "api_base", "browse_base", "email", "token_service", "token_account",
              "jql", "available_jql", "sprint_field", "points_field", "dry_run", "create"}
_REVIEWS_KEYS = {"enabled", "host", "workspace", "repos", "email", "token_service", "token_account",
                 "me_uuid", "browser", "stale_days", "task_ttl"}
_SECTIONS = {
    "refresh": {f.name for f in fields(Refresh)} | {"podman"},  # podman: deprecated alias
    "worktrees": {"roots", "exclude"},
    "podman": {"enabled"},
    "containers": {f.name for f in fields(ContainersConfig)},
    "jira": _JIRA_KEYS,
    "reviews": _REVIEWS_KEYS,
    "sprint_flags": {"enabled", *(f.name for f in fields(SprintFlagsConfig))},
    "project_repos": None,  # any key: each is a Jira project key
    "launch": set(LAUNCH_DEFAULTS),
    "needs": {f.name for f in fields(NeedsConfig)},
}
_CREATE_KEYS = {"default_project", "default_type"}


def _table(data: dict, name: str, warnings: list[str]) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table")
    return value


def _warn_unknown(name: str, table: dict, known: set[str], warnings: list[str]) -> None:
    for key in table:
        if key not in known:
            warnings.append(f"unknown key {name}.{key}")


def _number(section: str, key: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{section}.{key} must be a number")
    if not math.isfinite(value):
        raise ConfigError(f"{section}.{key} must be a finite number")
    return float(value)


def _string(section: str, key: str, value) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{section}.{key} must be a string")
    return value


def _string_list(section: str, key: str, value) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{section}.{key} must be a list of strings")
    return value


def _boolean(section: str, key: str, value) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{section}.{key} must be true or false")
    return value


def _load_reviews(data: dict, warnings: list[str]) -> ReviewsConfig | None:
    if "reviews" not in data:
        return None
    table = _table(data, "reviews", warnings)
    _warn_unknown("reviews", table, _REVIEWS_KEYS, warnings)
    if not _boolean("reviews", "enabled", table.get("enabled", True)):
        return None
    if "host" in table and table["host"] != "bitbucket":
        # Only Bitbucket is built; a future "github" must not silently run the Bitbucket client.
        raise ConfigError('reviews.host must be "bitbucket"')
    missing = [k for k in ("workspace", "repos", "email") if k not in table]
    if missing:
        raise ConfigError(f"[reviews] missing required keys: {', '.join(missing)}")
    workspace = _string("reviews", "workspace", table["workspace"])
    if not SLUG_RE.fullmatch(workspace):
        raise ConfigError("reviews.workspace must be a lowercase slug")
    repos = _string_list("reviews", "repos", table["repos"])
    if not repos or not all(SLUG_RE.fullmatch(r) for r in repos):
        raise ConfigError("reviews.repos must be a non-empty list of lowercase slugs")
    email = _string("reviews", "email", table["email"])
    if "@" not in email:
        raise ConfigError("reviews.email must be an email address")
    # Duplicates would list (and fetch) every PR twice; keep the first of each, in order.
    opts: dict = {"workspace": workspace, "repos": tuple(dict.fromkeys(repos)), "email": email}
    for key in ("token_service", "token_account", "me_uuid"):
        if key in table:
            opts[key] = _string("reviews", key, table[key])
    if opts.get("me_uuid") and not UUID_BRACED_RE.fullmatch(opts["me_uuid"]):
        raise ConfigError("reviews.me_uuid must be empty or a braced uuid")
    if "browser" in table:
        browser = _string_list("reviews", "browser", table["browser"])
        # The placeholder can't be argv0: the URL would be run as the program and echoed as "not found".
        if (not browser or browser.count("{url}") != 1 or browser[0] == "{url}"
                or any("{url}" in a for a in browser if a != "{url}")):
            raise ConfigError('reviews.browser must be a non-empty list with exactly one "{url}" element')
        opts["browser"] = tuple(browser)
    if "stale_days" in table:
        days = _number("reviews", "stale_days", table["stale_days"])
        if days < 0 or days != int(days):
            raise ConfigError("reviews.stale_days must be a non-negative whole number")
        opts["stale_days"] = int(days)
    if "task_ttl" in table:
        ttl = _number("reviews", "task_ttl", table["task_ttl"])
        if ttl < MIN_TASK_TTL:
            warnings.append(f"reviews.task_ttl {ttl:g} is below {MIN_TASK_TTL:g}; using {MIN_TASK_TTL:g}")
            ttl = MIN_TASK_TTL
        opts["task_ttl"] = ttl
    if not opts.get("token_account"):
        opts["token_account"] = os.environ.get("USER", "")
    return ReviewsConfig(**opts)


def _load_sprint_flags(data: dict, warnings: list[str]) -> SprintFlagsConfig | None:
    """[sprint_flags]: on when the table is there and not disabled. It needs [jira] and [reviews] to do anything."""
    if "sprint_flags" not in data:
        return None
    table = _table(data, "sprint_flags", warnings)
    _warn_unknown("sprint_flags", table, _SECTIONS["sprint_flags"], warnings)
    if not _boolean("sprint_flags", "enabled", table.get("enabled", True)):
        return None
    opts: dict = {}
    for key in ("progress_status", "review_status", "done_status"):
        if key in table:
            value = _string("sprint_flags", key, table[key]).strip()
            if not value:
                raise ConfigError(f"sprint_flags.{key} must not be empty")
            opts[key] = value
    if "hold_statuses" in table:
        opts["hold_statuses"] = tuple(
            v.strip() for v in _string_list("sprint_flags", "hold_statuses", table["hold_statuses"]) if v.strip()
        )
    return SprintFlagsConfig(**opts)


def _load_containers(data: dict, warnings: list[str]) -> ContainersConfig:
    opts: dict = {}
    table = _table(data, "podman", warnings)
    _warn_unknown("podman", table, _SECTIONS["podman"], warnings)
    if "enabled" in table:
        opts["podman"] = _boolean("podman", "enabled", table["enabled"])
        warnings.append("podman.enabled is deprecated; use containers.podman")
    table = _table(data, "containers", warnings)
    _warn_unknown("containers", table, _SECTIONS["containers"], warnings)
    for key in ("podman", "docker"):
        if key in table:
            opts[key] = _boolean("containers", key, table[key])
    for key in ("docker_disk_gb", "warn_pct", "crit_pct", "prune_hint_gb"):
        if key in table:
            opts[key] = _number("containers", key, table[key])
    for key in ("docker_disk_gb", "prune_hint_gb"):
        if opts.get(key, 0.0) < 0:
            raise ConfigError(f"containers.{key} must not be negative")
    result = ContainersConfig(**opts)
    for key in ("warn_pct", "crit_pct"):
        if not 0 < getattr(result, key) <= 100:
            raise ConfigError(f"containers.{key} must be above 0 and at most 100")
    if result.warn_pct >= result.crit_pct:
        raise ConfigError("containers.warn_pct must be below containers.crit_pct")
    return result


_REPO_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")


def _load_project_repos(data: dict, warnings: list[str]) -> dict[str, str]:
    """[project_repos]: Jira project key -> the repo its tickets belong to (a repo directory name).

    Machine-local: keys and names are work identifiers, so a bad entry is skipped with a warning that names neither.
    """
    table = _table(data, "project_repos", warnings)
    out: dict[str, str] = {}
    bad = 0
    for key, value in table.items():
        name = value.strip() if isinstance(value, str) else ""
        if not _PROJECT_KEY_RE.fullmatch(key) or not _REPO_NAME_RE.fullmatch(name) or name in (".", ".."):
            bad += 1
            continue
        out[key.upper()] = name
    if bad:
        warnings.append(f"project_repos: skipped {bad} entr{'y' if bad == 1 else 'ies'}; each must be "
                        f'PROJECT = "repo-name" (a Jira project key and a repo directory name)')
    return out


def _defaults(path: Path, found: bool, warnings: list[str] | None = None) -> Config:
    return Config(Refresh(), None, [], None, warnings or [], path, found)


def load(path: Path | None = None) -> Config:
    """Read the config. A missing file gives defaults; a malformed one raises ConfigError."""
    path = path or default_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _defaults(path, False)
    except OSError as e:
        raise ConfigError(f"{path}: cannot read ({e.strerror})") from e
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        msg = str(e)
        if "(at line " in msg:
            head, _, tail = msg.rpartition(" (at line ")
            line, _, rest = tail.partition(",")
            msg = f"{head} (line {line.strip()},{rest}"
        elif msg.endswith("(at end of document)"):
            lines = raw.count(b"\n") + 1
            msg = f"{msg[:-len('(at end of document)')]}(line {lines}, end of document)"
        raise ConfigError(f"{path}: {msg}") from e

    warnings: list[str] = []
    for name in data:
        if name not in _SECTIONS:
            warnings.append(f"unknown section {name}")

    # [refresh]
    table = _table(data, "refresh", warnings)
    _warn_unknown("refresh", table, _SECTIONS["refresh"], warnings)
    values = {k: _number("refresh", k, v) for k, v in table.items() if k in _SECTIONS["refresh"]}
    if "podman" in values:
        warnings.append("refresh.podman is deprecated; use refresh.containers")
        old = values.pop("podman")
        values.setdefault("containers", old)  # the new key wins when both are set
    refresh = Refresh(**values)
    for key, floor in (("jira", MIN_JIRA_INTERVAL), ("reviews", MIN_REVIEWS_INTERVAL),
                       ("available", MIN_AVAILABLE_INTERVAL),
                       ("container_stats", MIN_CONTAINER_STATS_INTERVAL),
                       ("container_disk", MIN_CONTAINER_DISK_INTERVAL)):
        current = getattr(refresh, key)
        if current < floor:
            warnings.append(f"refresh.{key} {current:g} is below {floor:g}; using {floor:g}")
            values[key] = floor
            refresh = Refresh(**values)

    # [worktrees]
    table = _table(data, "worktrees", warnings)
    _warn_unknown("worktrees", table, _SECTIONS["worktrees"], warnings)
    roots = None
    if "roots" in table:
        roots = [Path(r).expanduser() for r in _string_list("worktrees", "roots", table["roots"])]
    exclude = _string_list("worktrees", "exclude", table["exclude"]) if "exclude" in table else []

    # [podman] (deprecated) and [containers]
    containers = _load_containers(data, warnings)

    # [jira]
    jira = None
    if "jira" in data:
        table = _table(data, "jira", warnings)
        _warn_unknown("jira", table, _JIRA_KEYS, warnings)
        create = table.get("create", {})
        if not isinstance(create, dict):
            raise ConfigError("[jira.create] must be a table")
        _warn_unknown("jira.create", create, _CREATE_KEYS, warnings)
        if _boolean("jira", "enabled", table.get("enabled", True)):
            missing = [k for k in ("api_base", "browse_base", "email") if not table.get(k)]
            if missing:
                raise ConfigError(f"[jira] missing required keys: {', '.join(missing)}")
            opts = {}
            for key in ("api_base", "browse_base", "email", "token_service", "token_account",
                        "jql", "available_jql", "sprint_field", "points_field"):
                if key in table:
                    opts[key] = _string("jira", key, table[key])
            for key in ("api_base", "browse_base"):
                if not is_https_url(opts[key]):
                    raise ConfigError(f"jira.{key} must be an https URL")
            if "dry_run" in table:
                opts["dry_run"] = _boolean("jira", "dry_run", table["dry_run"])
            for key in _CREATE_KEYS & create.keys():
                opts[key] = _string("jira.create", key, create[key])
            # It is formatted into the Available JQL, so it must be a bare project key (any case, as ticket.py
            # upper-cases it). The message names the key, never the value.
            if opts.get("default_project") and not _PROJECT_KEY_RE.fullmatch(opts["default_project"]):
                raise ConfigError("jira.create.default_project must be a Jira project key")
            if not opts.get("token_account"):
                opts["token_account"] = os.environ.get("USER", "")
            jira = JiraConfig(**opts)

    reviews = _load_reviews(data, warnings)
    sprint_flags = _load_sprint_flags(data, warnings)
    project_repos = _load_project_repos(data, warnings)
    launch = _load_launch(data, warnings)

    return Config(refresh, roots, exclude, jira, warnings, path, True, reviews, containers, sprint_flags,
                  project_repos, launch, _load_needs(data, warnings))


def _load_needs(data: dict, warnings: list[str]) -> NeedsConfig:
    """[needs]: which signals the key bar's "needs you" badge counts, and the bell."""
    table = _table(data, "needs", warnings)
    _warn_unknown("needs", table, _SECTIONS["needs"], warnings)
    return NeedsConfig(**{k: _boolean("needs", k, v) for k, v in table.items() if k in _SECTIONS["needs"]})


def _load_launch(data: dict, warnings: list[str]) -> LaunchConfig:
    """[launch]: each shortcut's first-prompt template. A bad one is reported and keeps its default; the values are
    never echoed in a warning."""
    if "launch" not in data:
        return LaunchConfig()
    table = _table(data, "launch", warnings)
    _warn_unknown("launch", table, _SECTIONS["launch"], warnings)
    prompts = LaunchConfig().prompts
    for kind, (_, placeholder) in LAUNCH_DEFAULTS.items():
        if kind not in table:
            continue
        value = table[kind]
        if not isinstance(value, str):
            warnings.append(f"launch.{kind} must be a string; using the default")
            continue
        value = value.strip()
        if value == "":
            prompts[kind] = ""
            continue
        rest = value.replace(placeholder, "", 1)
        if (placeholder not in value or "{" in rest or "}" in rest or len(value) > LAUNCH_MAX
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            warnings.append(f"launch.{kind} must be one line of at most {LAUNCH_MAX} characters with {placeholder} "
                            f"exactly once and no other braces; using the default")
            continue
        prompts[kind] = value
    return LaunchConfig(prompts)
