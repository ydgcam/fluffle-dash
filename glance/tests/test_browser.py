import pytest

from glance import browser
from glance.browser import REFUSED, browser_argv, open_url, safe_pr_url
from glance.run import Completed
from glance.snapshot import SourceError

WS = 'example-workspace'
GOOD = 'https://bitbucket.org/example-workspace/repo-a/pull-requests/1'


def test_safe_pr_url_accepts():
    assert safe_pr_url(GOOD, WS, 'repo-a', 1) == GOOD


def _u(host='bitbucket.org', path='/example-workspace/repo-a/pull-requests/1', scheme='https', tail=''):
    return scheme + ':' + '//' + host + path + tail


AT = chr(64)
CYR_O = '\u043e'
REFUSE_CASES = [
    _u(scheme='http'),
    _u(host='bitbucket.org.evil.example'),
    _u(host='user' + AT + 'bitbucket.org'),
    _u(host='user:pw' + AT + 'bitbucket.org'),
    _u(host='bitbucket.org:444'),
    _u(host='bitbucket.org:443'),
    _u(host='bitbucket.org.'),
    _u(host='BITBUCKET.org'),
    _u(host='bitbucket.org\\' + AT + 'evil.example'),
    _u(host=f'bitbucket.{CYR_O}rg'),
    _u(host='bitb\u0443cket.org'),
    _u(host='\u0431itbucket.org'),
    _u(path='/other-ws/repo-a/pull-requests/1'),
    _u(path='/example-workspace-two/repo-a/pull-requests/1'),
    _u(path='/example-workspace'),
    _u(path='/example-workspace/'),
    _u(path='/example-workspace/../other-ws/pull-requests/1'),
    _u(path='/example-workspace/./pull-requests/1'),
    _u(path='/example-workspace//pull-requests/1'),
    _u(path='/example-workspace/repo-a/..'),
    _u(path='/example-workspace/repo-a/.'),
    _u(path='/example-workspace/repo-a/'),
    _u(path='/example-workspace/\u0440epo/pull-requests/1'),
    _u(path='/example-workspace/x y'),
    _u(path='/example-workspace/x\ty'),
    _u(path='/example-workspace/x\x00y'),
    _u(path='/example-workspace/x%20y'),
    _u(path='/example-workspace/x;y'),
    _u(tail='?x=1'),
    _u(tail='#frag'),
    _u(tail='\n'),
    _u(tail='\r\n'),
    _u(tail=' '),
    _u(tail='\u2028'),
    _u(tail=';params'),
    ' ' + _u(),
    'javascript:alert(1)',
    'file:///etc/passwd',
    '',
    None,
    123,
    _u().encode(),
]


@pytest.mark.parametrize('url', REFUSE_CASES)
def test_safe_pr_url_refuses(url):
    assert safe_pr_url(url, WS, 'repo-a', 1) is None


def test_safe_pr_url_cyrillic_o_host():
    assert safe_pr_url(_u(host=f'bitbucket.{CYR_O}rg'), WS, 'repo-a', 1) is None


def test_safe_pr_url_empty_workspace_refused():
    assert safe_pr_url(_u(path='//repo-a'), '', 'repo-a', 1) is None


def test_allowed_hosts():
    assert browser.ALLOWED_PR_HOSTS == frozenset({'bitbucket.org'})


def test_browser_argv_whole_element():
    tpl = ('open', '-a', 'Firefox', '{url}')
    assert browser_argv(tpl, GOOD) == ['open', '-a', 'Firefox', GOOD]


def test_browser_argv_no_concatenation():
    # a "{url}" inside a larger element is not substituted
    assert browser_argv(('x', '--u={url}', '{url}'), GOOD) == ['x', '--u={url}', GOOD]


async def test_open_url_uses_argv_no_shell():
    calls = []

    async def fake(argv, timeout):
        calls.append((argv, timeout))
        return Completed(0, '', '')

    argv = ['open', '-a', 'Firefox', GOOD]
    assert await open_url(argv, fake) is None
    assert calls == [(argv, browser.TIMEOUT)]
    assert isinstance(calls[0][0], list)


async def test_open_url_missing_binary():
    async def fake(argv, timeout):
        raise SourceError('open not installed', stop=True)

    got = await open_url(['open', GOOD], fake)
    assert got == 'browser not found: open'
    assert GOOD not in got


async def test_open_url_other_failure_type_only():
    async def fake(argv, timeout):
        raise PermissionError(f'secret {GOOD}')

    got = await open_url(['open', GOOD], fake)
    assert 'PermissionError' in got
    assert GOOD not in got and 'secret' not in got


async def test_open_url_timeout_source_error_type_only():
    async def fake(argv, timeout):
        raise SourceError(f'open timed out {GOOD}')

    got = await open_url(['open', GOOD], fake)
    assert 'SourceError' in got and GOOD not in got


async def test_open_url_nonzero_exit_no_output_echo():
    async def fake(argv, timeout):
        return Completed(1, GOOD, GOOD)

    got = await open_url(['open', GOOD], fake)
    assert got and GOOD not in got


async def test_open_url_never_raises():
    async def fake(argv, timeout):
        raise ValueError('boom')

    assert 'ValueError' in await open_url(['open'], fake)


def test_refused_text():
    assert REFUSED == 'refusing to open unexpected URL'


# ---- only the row's own PR (archritect B4, reversed to FIX)


@pytest.mark.parametrize('url', [
    _u(path='/example-workspace/repo-b/pull-requests/1'),  # same workspace, another repo
    _u(path='/example-workspace/repo-a/pull-requests/2'),  # same repo, another id
    _u(path='/example-workspace/repo-a/pull-requests/12'),
    _u(path='/example-workspace/repo-a/pull-requests/1/diff'),  # extra path after the id
    _u(path='/example-workspace/repo-a/pull-requests/1/'),
    _u(path='/example-workspace/repo-a/pull-requests/01'),
    _u(path='/example-workspace/repo-a'),
    _u(path='/example-workspace/~'),
    _u(scheme='HTTPS'),
    _u(scheme='hTTps'),
])
def test_safe_pr_url_only_the_rows_own_pr(url):
    assert safe_pr_url(url, WS, 'repo-a', 1) is None


def test_safe_pr_url_accepts_the_rows_own_url_only():
    assert safe_pr_url(GOOD, WS, 'repo-a', 1) == GOOD
    assert safe_pr_url(GOOD, WS, 'repo-b', 1) is None
    assert safe_pr_url(GOOD, WS, 'repo-a', 2) is None


@pytest.mark.parametrize('repo,pr_id', [('', 1), (None, 1), ('repo-a', None), ('repo-a', True), ('repo-a', '1')])
def test_safe_pr_url_needs_a_real_repo_and_id(repo, pr_id):
    assert safe_pr_url(GOOD, WS, repo, pr_id) is None
