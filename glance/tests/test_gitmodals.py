import pytest
from textual.app import App
from textual.widgets import OptionList, Static

from glance.gitmodals import BranchPicker, ConfirmScreen, DirtyChoiceScreen, ErrorScreen
from glance.gitops import BranchChoice

CHOICES = [BranchChoice("main", False), BranchChoice("feature/Login", False), BranchChoice("origin/fix-login", True)]


class Host(App):
    def __init__(self, screen):
        super().__init__()
        self._screen = screen
        self.result = "unset"

    def on_mount(self) -> None:
        self.push_screen(self._screen, lambda value: setattr(self, "result", value))


def shown_text(app) -> str:
    return "\n".join(str(s.render()) for s in app.screen.query(Static))


async def run_keys(screen, *keys):
    app = Host(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        for key in keys:
            await pilot.press(key)
        await pilot.pause()
    return app.result


async def test_picker_filters_and_picks():
    app = Host(BranchPicker("checkout", CHOICES))
    async with app.run_test() as pilot:
        await pilot.pause()
        for key in "LOGIN":
            await pilot.press(key)
        await pilot.pause()
        assert app.screen.query_one(OptionList).option_count == 2
        await pilot.press("down")
        await pilot.press("enter")
        await pilot.pause()
    assert app.result == BranchChoice("origin/fix-login", True)


async def test_picker_enter_picks_first_match_by_default():
    assert await run_keys(BranchPicker("checkout", CHOICES), "f", "e", "enter") == CHOICES[1]


async def test_picker_escape_returns_none():
    assert await run_keys(BranchPicker("checkout", CHOICES), "escape") is None


async def test_picker_enter_on_empty_does_nothing():
    app = Host(BranchPicker("checkout", CHOICES))
    async with app.run_test() as pilot:
        await pilot.pause()
        for key in "zzz":
            await pilot.press(key)
        await pilot.press("enter")
        await pilot.pause()
        assert app.result == "unset"
        assert isinstance(app.screen, BranchPicker)


async def test_confirm_y_and_enter_true():
    assert await run_keys(ConfirmScreen("t", "b"), "y") is True
    assert await run_keys(ConfirmScreen("t", "b"), "enter") is True


async def test_confirm_n_and_escape_false():
    assert await run_keys(ConfirmScreen("t", "b"), "n") is False
    assert await run_keys(ConfirmScreen("t", "b"), "escape") is False


async def test_confirm_enter_cancels_when_not_enter_confirms():
    assert await run_keys(ConfirmScreen("t", "b", enter_confirms=False), "enter") is False
    assert await run_keys(ConfirmScreen("t", "b", enter_confirms=False), "y") is True


async def test_confirm_body_is_not_markup():
    app = Host(ConfirmScreen("title", "[bold]x[/bold]"))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "[bold]x[/bold]" in shown_text(app)


@pytest.mark.parametrize(
    ("key", "expected"),
    [("c", "carry"), ("s", "stash"), ("x", "reset"), ("n", "cancel"), ("escape", "cancel"), ("enter", "cancel")],
)
async def test_dirty_choice_keys(key, expected):
    assert await run_keys(DirtyChoiceScreen("repo-a", ["a.txt"], "main"), key) == expected


async def test_dirty_choice_shows_commands():
    app = Host(DirtyChoiceScreen("repo-a", ["a.txt"], "main"))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = shown_text(app)
    assert "1 uncommitted changes in repo-a" in text
    assert '[s] stash — git stash push -m "glance: before switching to main"' in text
    assert "[x] reset --hard — git reset --hard, then git switch (asks again)" in text
    assert "[c] carry over — git switch" in text


async def test_dirty_choice_truncates_file_list():
    files = [f"file{i}.txt" for i in range(13)]
    app = Host(DirtyChoiceScreen("repo-a", files, "main"))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = shown_text(app)
    assert "13 uncommitted changes in repo-a" in text
    assert "file9.txt" in text
    assert "file10.txt" not in text
    assert "… and 3 more" in text


async def test_error_screen_cleans_control_chars():
    app = Host(ErrorScreen("push failed", "\x1b[31mfatal\x07\nsecond line"))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = shown_text(app)
        assert "fatal" in text
        assert "\x1b" not in text and "\x07" not in text
        assert "second line" in text
        await pilot.press("escape")
        await pilot.pause()
    assert app.result is None


async def test_confirm_names_its_keys():
    app = Host(ConfirmScreen("t", "body"))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert shown_text(app).split("\n")[-1] == "y/enter yes · n/esc no"
    app = Host(ConfirmScreen("t", "body", enter_confirms=False))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert shown_text(app).split("\n")[-1] == "y yes · n/esc no"


async def test_error_screen_keeps_indentation_and_spacing():
    text = "error: cannot switch\nhint:   indented  hint\n\tsrc/a.py\n    src/b.py\x07"
    app = Host(ErrorScreen("checkout failed", text))
    async with app.run_test() as pilot:
        await pilot.pause()
        lines = shown_text(app).split("\n")
    assert lines[2:] == ["error: cannot switch", "hint:   indented  hint", "\tsrc/a.py", "    src/b.py"]
