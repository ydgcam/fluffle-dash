"""Validate a pull-request URL and open it in the configured browser, never through a shell."""

import re
from urllib.parse import urlsplit

from glance.run import run
from glance.snapshot import SourceError

ALLOWED_PR_HOSTS = frozenset({'bitbucket.org'})
REFUSED = 'refusing to open unexpected URL'
TIMEOUT = 5.0
PLACEHOLDER = '{url}'

_PATH = re.compile(r'/[A-Za-z0-9._~/-]+')


def safe_pr_url(url: str, workspace: str, repo: str, pr_id: int) -> str | None:
    """Return url unchanged if it is exactly this row's PR link, else None.

    That is: plain lowercase https on an allowed host, and the path is exactly /{workspace}/{repo}/pull-requests/{id}.
    """
    if not isinstance(url, str) or not isinstance(workspace, str) or not url or not workspace:
        return None
    if not isinstance(repo, str) or not repo or not isinstance(pr_id, int) or isinstance(pr_id, bool):
        return None
    if not url.startswith('https://'):  # the literal lowercase scheme only
        return None
    if not url.isascii() or any(c.isspace() or not c.isprintable() for c in url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme != 'https' or parts.query or parts.fragment or '?' in url or '#' in url:
        return None
    if host not in ALLOWED_PR_HOSTS or parts.netloc != host:
        return None
    prefix = f'/{workspace}/'
    if not _PATH.fullmatch(parts.path) or not parts.path.startswith(prefix) or len(parts.path) == len(prefix):
        return None
    if any(seg in ('', '.', '..') for seg in parts.path.split('/')[1:]):
        return None
    if parts.path != f'/{workspace}/{repo}/pull-requests/{pr_id}':
        return None  # another repo's PR, another id, or a sub-page: only the row's own PR opens
    return url


def browser_argv(template: tuple[str, ...], url: str) -> list[str]:
    """Substitute url for each element that is exactly the placeholder; other elements are left as they are."""
    return [url if part == PLACEHOLDER else part for part in template]


async def open_url(argv: list[str], runner=run) -> str | None:
    """Run the browser argv. None on success, else a short notice. Never raises, never echoes the URL."""
    try:
        done = await runner(argv, TIMEOUT)
    except SourceError as e:
        return f'browser not found: {argv[0]}' if e.stop else f'browser failed: {type(e).__name__}'
    except FileNotFoundError:
        return f'browser not found: {argv[0]}'
    except Exception as e:  # the opener must never take the UI down
        return f'browser failed: {type(e).__name__}'
    if done.rc != 0:
        return f'browser exited with code {done.rc}'
    return None
