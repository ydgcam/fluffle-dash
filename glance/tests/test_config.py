import ast
from pathlib import Path

import pytest

import glance.config
from glance.config import AVAILABLE_TEMPLATE, ConfigError, JiraConfig, Refresh, effective_available_jql, load

# Split so the privacy test's URL scan does not try to parse these bad URLs.
HTTPS = "https://"
EXAMPLE = Path(glance.config.__file__).resolve().with_name("glance.example.toml")


def write(tmp_path, text):
    p = tmp_path / "glance.toml"
    p.write_text(text)
    return p


def test_missing_file_gives_defaults(tmp_path):
    cfg = load(tmp_path / "none.toml")
    assert cfg.found is False
    assert cfg.jira is None
    assert cfg.roots is None
    assert cfg.refresh == Refresh()


def test_example_config_loads():
    cfg = load(EXAMPLE)
    assert cfg.found is True
    assert cfg.jira.api_base.endswith("00000000-0000-0000-0000-000000000000")
    assert cfg.jira.default_project == "DEMO"
    assert cfg.roots == [Path("~/code").expanduser()]
    assert cfg.warnings == []


def test_jira_interval_clamped(tmp_path):
    cfg = load(write(tmp_path, "[refresh]\njira = 5\n"))
    assert cfg.refresh.jira == 60.0
    assert any("jira" in w for w in cfg.warnings)


def test_jira_disabled(tmp_path):
    cfg = load(write(tmp_path, "[jira]\nenabled = false\n"))
    assert cfg.jira is None


def test_jira_missing_keys(tmp_path):
    with pytest.raises(ConfigError) as e:
        load(write(tmp_path, '[jira]\nemail = "you@example.com"\n'))
    assert "api_base" in str(e.value)
    assert "browse_base" in str(e.value)


def test_malformed_toml_reports_line(tmp_path):
    with pytest.raises(ConfigError) as e:
        load(write(tmp_path, "[refresh\n"))
    assert "line 1" in str(e.value)


def test_unknown_key_warns(tmp_path):
    cfg = load(write(tmp_path, "[podman]\ncolour = 1\n"))
    assert cfg.warnings == ["unknown key podman.colour"]


def test_unknown_section_warns(tmp_path):
    cfg = load(write(tmp_path, "[bogus]\nx = 1\n"))
    assert cfg.warnings == ["unknown section bogus"]


def test_empty_roots_is_list(tmp_path):
    cfg = load(write(tmp_path, "[worktrees]\nroots = []\n"))
    assert cfg.roots == []


def test_token_account_defaults_to_user(tmp_path, monkeypatch):
    monkeypatch.setenv("USER", "alice")
    body = '[jira]\napi_base = "https://api.atlassian.com/x"\nbrowse_base = "https://example.atlassian.net/browse/"\n'
    body += 'email = "you@example.com"\n'
    cfg = load(write(tmp_path, body))
    assert cfg.jira.token_account == "alice"
    assert cfg.jira.default_type == "Story"


@pytest.mark.parametrize("text, line", [("[refresh", 1), ('a = "abc', 1), ("[refresh]\njira =", 2), ("[refresh]\njira =\n", 2)])
def test_eof_errors_report_line(tmp_path, text, line):
    with pytest.raises(ConfigError) as e:
        load(write(tmp_path, text))
    assert f"line {line}" in str(e.value)


JIRA_OK = {
    "api_base": "https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000",
    "browse_base": "https://example.atlassian.net/browse/",
}


@pytest.mark.parametrize("key", ["api_base", "browse_base"])
@pytest.mark.parametrize("value", [
    "http://example.atlassian.net",
    HTTPS + "[bad",
    HTTPS + "/no-host",
    "https://example.atlassian.net:notaport",
    "example.atlassian.net",
])
def test_jira_urls_must_be_https(tmp_path, key, value):
    urls = {**JIRA_OK, key: value}
    p = write(tmp_path, (
        "[jira]\n"
        f'api_base = "{urls["api_base"]}"\n'
        f'browse_base = "{urls["browse_base"]}"\n'
        'email = "you@example.com"\n'
    ))
    with pytest.raises(ConfigError) as ei:
        load(p)
    assert str(ei.value) == f"jira.{key} must be an https URL"
    assert value not in str(ei.value)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_refresh_numbers_must_be_finite(tmp_path, value):
    p = write(tmp_path, f"[refresh]\nsessions = {value}\n")
    with pytest.raises(ConfigError, match="refresh.sessions must be a finite number"):
        load(p)


def test_config_source_has_no_backslash_in_fstring_field():
    # Python before 3.12 rejects a backslash inside an f-string replacement field.
    src = Path(glance.config.__file__).read_text()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FormattedValue):
            assert "\\" not in (ast.get_source_segment(src, node.value) or "")


REVIEWS_OK = (
    "[reviews]\n"
    'workspace = "example-workspace"\n'
    'repos = ["repo-a", "repo-b"]\n'
    'email = "you@example.com"\n'
)


def test_reviews_defaults_and_clamps(tmp_path, monkeypatch):
    monkeypatch.setenv("USER", "demo-user")
    cfg = load(write(tmp_path, REVIEWS_OK))
    r = cfg.reviews
    assert r.workspace == "example-workspace"
    assert r.repos == ("repo-a", "repo-b")
    assert r.token_service == "bitbucket-api-token"
    assert r.token_account == "demo-user"
    assert r.me_uuid == ""
    assert r.browser == ()  # the system opener
    assert r.stale_days == 5
    assert cfg.refresh.reviews == 180.0
    assert cfg.refresh.available == 300.0
    assert Refresh().reviews == 180.0 and Refresh().available == 300.0

    cfg = load(write(tmp_path, "[refresh]\nreviews = 10\navailable = 30\n"))
    assert cfg.refresh.reviews == 60.0
    assert cfg.refresh.available == 120.0
    assert any("refresh.reviews" in w for w in cfg.warnings)
    assert any("refresh.available" in w for w in cfg.warnings)
    assert cfg.warnings == [w for w in cfg.warnings if "unknown" not in w]


def test_reviews_missing_is_none(tmp_path):
    assert load(write(tmp_path, "[podman]\nenabled = true\n")).reviews is None
    assert load(tmp_path / "none.toml").reviews is None


def test_reviews_disabled(tmp_path):
    assert load(write(tmp_path, "[reviews]\nenabled = false\n")).reviews is None


@pytest.mark.parametrize("edit,key", [
    ('workspace = "Bad Slug"', "reviews.workspace"),
    ('workspace = ""', "reviews.workspace"),
    ('repos = ["repo-a", "Bad/Repo"]', "reviews.repos"),
    ("repos = []", "reviews.repos"),
    ('email = "nobody"', "reviews.email"),
    ('me_uuid = "not-a-uuid"', "reviews.me_uuid"),
])
def test_reviews_bad_slug_rejected(tmp_path, edit, key):
    name = edit.split(" =")[0]
    body = "\n".join(line for line in REVIEWS_OK.splitlines() if not line.startswith(name)) + "\n" + edit + "\n"
    with pytest.raises(ConfigError) as ei:
        load(write(tmp_path, body))
    assert key in str(ei.value)
    for secret in ("Bad Slug", "Bad/Repo", "nobody", "not-a-uuid"):
        assert secret not in str(ei.value)


def test_reviews_good_me_uuid(tmp_path):
    uid = "{00000000-0000-0000-0000-000000000000}"
    assert load(write(tmp_path, REVIEWS_OK + f'me_uuid = "{uid}"\n')).reviews.me_uuid == uid


@pytest.mark.parametrize("browser", [
    '["open", "--url={url}"]',
    '["open", "-a", "Firefox"]',
    '["open", "{url}", "{url}"]',
    '["open", "{url}", "x{url}"]',
    "[]",
    '"open {url}"',
    '["open", 3]',
])
def test_browser_needs_whole_url_placeholder(tmp_path, browser):
    with pytest.raises(ConfigError) as ei:
        load(write(tmp_path, REVIEWS_OK + f"browser = {browser}\n"))
    assert "reviews.browser" in str(ei.value)
    assert "--url=" not in str(ei.value)


def test_browser_custom_ok(tmp_path):
    cfg = load(write(tmp_path, REVIEWS_OK + 'browser = ["xdg-open", "{url}"]\n'))
    assert cfg.reviews.browser == ("xdg-open", "{url}")


def test_available_jql_from_default_project(tmp_path):
    jira = '[jira]\napi_base = "https://example.atlassian.net"\nbrowse_base = "https://example.atlassian.net/browse/"\nemail = "you@example.com"\n'
    cfg = load(write(tmp_path, jira + '[jira.create]\ndefault_project = "DEMO"\n'))
    assert cfg.jira.available_jql == ""
    assert effective_available_jql(cfg.jira) == AVAILABLE_TEMPLATE.format(project="DEMO")
    assert effective_available_jql(cfg.jira) == (
        'project = DEMO AND assignee is EMPTY AND sprint in openSprints() '
        'AND statusCategory = "To Do" ORDER BY Rank'
    )
    cfg = load(write(tmp_path, jira.replace("[jira]\n", '[jira]\navailable_jql = "project = DEMO ORDER BY Rank"\n')
                     + '[jira.create]\ndefault_project = "DEMO"\n'))
    assert effective_available_jql(cfg.jira) == "project = DEMO ORDER BY Rank"


def test_available_off_without_project_or_jql(tmp_path):
    jira = '[jira]\napi_base = "https://example.atlassian.net"\nbrowse_base = "https://example.atlassian.net/browse/"\nemail = "you@example.com"\n'
    cfg = load(write(tmp_path, jira))
    assert effective_available_jql(cfg.jira) is None


def test_example_config_loads_with_reviews():
    cfg = load(EXAMPLE)
    assert cfg.warnings == []
    assert cfg.reviews.workspace == "example-workspace"
    assert cfg.reviews.repos == ("repo-a", "repo-b")
    assert cfg.reviews.email == "you@example.com"
    assert cfg.refresh.reviews == 180.0 and cfg.refresh.available == 300.0
    assert cfg.jira.available_jql.startswith("project = DEMO")
    assert effective_available_jql(cfg.jira) == cfg.jira.available_jql


# ---- final review, finding 7

JIRA_MIN = (
    '[jira]\napi_base = "https://example.atlassian.net"\n'
    'browse_base = "https://example.atlassian.net/browse/"\nemail = "you@example.com"\n'
)


@pytest.mark.parametrize("host", ['"github"', '"Bitbucket"', '""', "3"])
def test_reviews_host_other_than_bitbucket_rejected(tmp_path, host):
    with pytest.raises(ConfigError) as ei:
        load(write(tmp_path, REVIEWS_OK + f"host = {host}\n"))
    assert str(ei.value) == 'reviews.host must be "bitbucket"'


def test_reviews_host_bitbucket_ok(tmp_path):
    assert load(write(tmp_path, REVIEWS_OK + 'host = "bitbucket"\n')).reviews.workspace == "example-workspace"


@pytest.mark.parametrize("project", [
    "DEMO OR project = X",
    "DEMO)",
    "1DEMO",
    "",
    "DÉMO",
    "DEMO\n",
])
def test_default_project_validated_before_available_jql(tmp_path, project):
    body = JIRA_MIN + "[jira.create]\ndefault_project = " + '"' + project.replace("\n", "\\n") + '"\n'
    if project == "":
        # Empty means "not set": Available is simply off.
        assert effective_available_jql(load(write(tmp_path, body)).jira) is None
        return
    with pytest.raises(ConfigError) as ei:
        load(write(tmp_path, body))
    assert "jira.create.default_project" in str(ei.value)
    assert project.strip() not in str(ei.value)


def test_default_project_lowercase_still_accepted(tmp_path):
    # ticket.py upper-cases the project before checking it, so a lowercase key keeps working.
    cfg = load(write(tmp_path, JIRA_MIN + '[jira.create]\ndefault_project = "demo"\n'))
    assert cfg.jira.default_project == "demo"


@pytest.mark.parametrize("browser", ['["{url}"]', '["{url}", "open"]'])
def test_browser_url_placeholder_cannot_be_the_program(tmp_path, browser):
    with pytest.raises(ConfigError) as ei:
        load(write(tmp_path, REVIEWS_OK + f"browser = {browser}\n"))
    assert "reviews.browser" in str(ei.value)


def test_duplicate_repos_deduplicated_in_order(tmp_path):
    body = REVIEWS_OK.replace('repos = ["repo-a", "repo-b"]', 'repos = ["repo-b", "repo-a", "repo-b", "repo-a"]')
    assert load(write(tmp_path, body)).reviews.repos == ("repo-b", "repo-a")


@pytest.mark.parametrize("jql", ["   ", "\t\n"])
def test_whitespace_only_available_jql_is_unset(tmp_path, jql):
    cfg = JiraConfig(api_base="x", browse_base="y", email="you@example.com", available_jql=jql)
    assert effective_available_jql(cfg) is None
    cfg = JiraConfig(api_base="x", browse_base="y", email="you@example.com", available_jql=jql, default_project="DEMO")
    assert effective_available_jql(cfg) == AVAILABLE_TEMPLATE.format(project="DEMO")
    cfg = JiraConfig(api_base="x", browse_base="y", email="you@example.com", available_jql="  project = DEMO  ")
    assert effective_available_jql(cfg) == "project = DEMO"


def test_example_shows_the_wsl_firefox_line_commented_out():
    text = EXAMPLE.read_text()
    wsl = '# browser = ["/mnt/c/Program Files/Mozilla Firefox/firefox.exe", "{url}"]'
    assert wsl in text
    assert "never cmd.exe" in text
    # Uncommented, it is a valid browser argv.
    import tomllib

    assert tomllib.loads(wsl.lstrip("# "))["browser"][-1] == "{url}"
    assert load(EXAMPLE).reviews.browser == ()  # the example leaves it to the system opener


def test_task_ttl_clamped(tmp_path):
    assert load(write(tmp_path, REVIEWS_OK)).reviews.task_ttl == 900.0
    assert load(write(tmp_path, REVIEWS_OK + "task_ttl = 1200\n")).reviews.task_ttl == 1200.0
    cfg = load(write(tmp_path, REVIEWS_OK + "task_ttl = 60\n"))
    assert cfg.reviews.task_ttl == 300.0
    assert any("reviews.task_ttl" in w and "300" in w for w in cfg.warnings)
    with pytest.raises(ConfigError) as ei:
        load(write(tmp_path, REVIEWS_OK + 'task_ttl = "soon"\n'))
    assert "reviews.task_ttl" in str(ei.value)


def test_example_config_documents_task_ttl():
    assert "# task_ttl = 900" in EXAMPLE.read_text()
    cfg = load(EXAMPLE)
    assert cfg.warnings == [] and cfg.reviews.task_ttl == 900.0


# --- [containers] -----------------------------------------------------------------------------------------------

def test_containers_defaults(tmp_path):
    from glance.config import ContainersConfig

    cfg = load(tmp_path / "none.toml")
    assert cfg.containers == ContainersConfig(True, True, 0.0, 80.0, 90.0, 5.0)
    assert cfg.podman_enabled is True
    assert cfg.refresh.containers == 10.0 and cfg.refresh.podman == 10.0
    assert cfg.refresh.container_stats == 15.0 and cfg.refresh.container_disk == 60.0


def test_example_config_loads_containers_section():
    cfg = load(EXAMPLE)
    assert cfg.warnings == []
    assert cfg.containers.docker is True and cfg.containers.podman is True
    assert cfg.containers.warn_pct == 80.0 and cfg.containers.crit_pct == 90.0
    assert cfg.containers.prune_hint_gb == 5.0 and cfg.containers.docker_disk_gb == 0.0
    text = EXAMPLE.read_text()
    assert "[containers]" in text and "[podman]" not in text


def test_containers_section_values(tmp_path):
    cfg = load(write(tmp_path, "[containers]\npodman = false\ndocker = false\ndocker_disk_gb = 64\n"
                               "warn_pct = 70\ncrit_pct = 95\nprune_hint_gb = 2.5\n"))
    assert cfg.warnings == []
    assert cfg.containers.podman is False and cfg.containers.docker is False
    assert cfg.containers.docker_disk_gb == 64.0 and cfg.containers.prune_hint_gb == 2.5
    assert cfg.containers.warn_pct == 70.0 and cfg.containers.crit_pct == 95.0
    assert cfg.podman_enabled is False


def test_old_podman_enabled_maps_with_warning(tmp_path):
    cfg = load(write(tmp_path, "[podman]\nenabled = false\n"))
    assert cfg.containers.podman is False
    assert cfg.podman_enabled is False
    assert len(cfg.warnings) == 1
    assert "podman.enabled" in cfg.warnings[0] and "deprecated" in cfg.warnings[0]


def test_new_containers_podman_wins_over_old(tmp_path):
    cfg = load(write(tmp_path, "[podman]\nenabled = false\n[containers]\npodman = true\n"))
    assert cfg.containers.podman is True
    assert any("podman.enabled" in w for w in cfg.warnings)


def test_old_refresh_podman_maps_with_warning(tmp_path):
    cfg = load(write(tmp_path, "[refresh]\npodman = 20\n"))
    assert cfg.refresh.containers == 20.0 and cfg.refresh.podman == 20.0
    assert len(cfg.warnings) == 1
    assert "refresh.podman" in cfg.warnings[0] and "deprecated" in cfg.warnings[0]


def test_new_refresh_containers_wins_over_old(tmp_path):
    cfg = load(write(tmp_path, "[refresh]\npodman = 20\ncontainers = 30\n"))
    assert cfg.refresh.containers == 30.0 and cfg.refresh.podman == 30.0
    assert any("refresh.podman" in w for w in cfg.warnings)


def test_podman_aliases_are_read_only_views_of_containers():
    from dataclasses import replace

    from glance.config import ContainersConfig

    assert Refresh(containers=7).podman == 7
    assert replace(Refresh(), containers=30).podman == 30
    with pytest.raises(TypeError):
        Refresh(podman=5)
    cfg = load(Path("/nonexistent/glance.toml"))
    assert replace(cfg, containers=ContainersConfig(podman=False)).podman_enabled is False
    with pytest.raises(AttributeError):
        cfg.podman_enabled = False


@pytest.mark.parametrize("key,given,floor", [("container_stats", 5, 10), ("container_disk", 10, 30)])
def test_container_refresh_clamped(tmp_path, key, given, floor):
    cfg = load(write(tmp_path, f"[refresh]\n{key} = {given}\n"))
    assert getattr(cfg.refresh, key) == float(floor)
    assert cfg.warnings == [f"refresh.{key} {given} is below {floor}; using {floor}"]


def test_warn_pct_must_be_below_crit_pct(tmp_path):
    for body in ("warn_pct = 90\ncrit_pct = 90\n", "warn_pct = 95\ncrit_pct = 90\n"):
        with pytest.raises(ConfigError) as e:
            load(write(tmp_path, f"[containers]\n{body}"))
        assert "containers.warn_pct" in str(e.value) and "containers.crit_pct" in str(e.value)


def test_containers_pct_out_of_range_rejected(tmp_path):
    for body in ("warn_pct = 0\n", "crit_pct = 101\n"):
        with pytest.raises(ConfigError, match=r"containers\.(warn|crit)_pct"):
            load(write(tmp_path, f"[containers]\n{body}"))


@pytest.mark.parametrize("key", ["docker_disk_gb", "prune_hint_gb"])
def test_containers_negative_sizes_rejected(tmp_path, key):
    with pytest.raises(ConfigError) as e:
        load(write(tmp_path, f"[containers]\n{key} = -1\n"))
    assert f"containers.{key}" in str(e.value)


@pytest.mark.parametrize("key", ["docker_disk_gb", "warn_pct", "crit_pct", "prune_hint_gb"])
def test_containers_bool_rejected_for_numbers(tmp_path, key):
    with pytest.raises(ConfigError, match=f"containers.{key} must be a number"):
        load(write(tmp_path, f"[containers]\n{key} = true\n"))


@pytest.mark.parametrize("key", ["container_stats", "container_disk", "containers"])
def test_refresh_container_bool_rejected(tmp_path, key):
    with pytest.raises(ConfigError, match=f"refresh.{key} must be a number"):
        load(write(tmp_path, f"[refresh]\n{key} = true\n"))


def test_containers_engine_flags_must_be_booleans(tmp_path):
    with pytest.raises(ConfigError, match="containers.docker must be true or false"):
        load(write(tmp_path, '[containers]\ndocker = "yes"\n'))


def test_containers_unknown_key_warns_without_echoing_value(tmp_path):
    cfg = load(write(tmp_path, '[containers]\ncolour = "secret-ish"\n'))
    assert cfg.warnings == ["unknown key containers.colour"]


def test_containers_must_be_a_table(tmp_path):
    with pytest.raises(ConfigError, match=r"\[containers\] must be a table"):
        load(write(tmp_path, "containers = 3\n"))


def test_example_documents_the_containers_ranges():
    lines = {line.split("=", 1)[0].strip(): line for line in EXAMPLE.read_text().splitlines() if "=" in line}
    assert "above 0, at most 100; below crit_pct" in lines["warn_pct"]
    assert "above 0, at most 100" in lines["crit_pct"]
    assert "0 = whenever anything is reclaimable" in lines["prune_hint_gb"]


# --- [launch] -----------------------------------------------------------------------------------------------------


def test_launch_defaults_are_the_ticket_kit_skills(tmp_path):
    for cfg in (load(tmp_path / "none.toml"), load(write(tmp_path, "[refresh]\n"))):
        assert cfg.launch.prompts == {"start": "/start-ticket {key}", "resume": "/resume-ticket {key}",
                                      "assist": "/pr-assist {key}", "review": "/review-pr {url}"}


def test_example_launch_table_matches_the_defaults():
    from glance.config import LaunchConfig
    assert load(EXAMPLE).launch == LaunchConfig()


def test_launch_templates_and_off(tmp_path):
    cfg = load(write(tmp_path, '[launch]\nstart = " /go {key} now "\nresume = ""\nreview = "/look {url}"\n'))
    assert cfg.launch.prompts == {"start": "/go {key} now", "resume": "", "assist": "/pr-assist {key}",
                                  "review": "/look {url}"}
    assert cfg.warnings == []


@pytest.mark.parametrize("value", ['"/go"', '"/go {url}"', '"/go {key} {key}"', '"/go {key} {x}"', '"/go {key} }"',
                                   '"/go {key}\\nrm"', '3', '"/' + 'x' * 200 + ' {key}"'])
def test_bad_launch_template_keeps_the_default_and_never_echoes_it(tmp_path, value):
    cfg = load(write(tmp_path, f"[launch]\nstart = {value}\nfrobnicate = 1\n"))
    assert cfg.launch.prompts["start"] == "/start-ticket {key}"
    text = "\n".join(cfg.warnings)
    assert "launch.start must be" in text and "unknown" in text and "frobnicate" in text
    assert "/go" not in text


def test_default_path_order(tmp_path, monkeypatch):
    from glance.config import default_path
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GLANCE_CONFIG", raising=False)
    assert default_path() == tmp_path / ".config/glance/glance.toml"
    monkeypatch.setenv("GLANCE_CONFIG", str(tmp_path / "x.toml"))
    assert default_path() == tmp_path / "x.toml"


# --- [needs] ------------------------------------------------------------------------------------------------------

def test_needs_defaults_and_values(tmp_path):
    from glance.config import NeedsConfig

    assert load(tmp_path / "none.toml").needs == NeedsConfig(True, True, True, True, False)
    assert load(tmp_path / "none.toml").needs.reviews is True
    assert load(EXAMPLE).needs == NeedsConfig()
    cfg = load(write(tmp_path, "[needs]\nprs = false\nbell = true\nmystery = 1\n"))
    assert cfg.needs == NeedsConfig(sessions=True, fluffle=True, prs=False, reviews=True, bell=True)
    assert any("mystery" in w for w in cfg.warnings)
    assert load(write(tmp_path, "[needs]\nreviews = false\n")).needs == NeedsConfig(reviews=False)


def test_needs_values_must_be_booleans(tmp_path):
    with pytest.raises(ConfigError):
        load(write(tmp_path, '[needs]\nbell = "yes"\n'))
