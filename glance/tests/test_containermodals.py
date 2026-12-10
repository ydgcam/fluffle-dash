from dataclasses import dataclass

from textual.app import App
from textual.widgets import Log, Static

from glance.containermodals import (
    LEVEL_LINES,
    LOG_CAP,
    ActionLog,
    EnginePicker,
    LevelPicker,
    LogScreen,
    VolumeWarningScreen,
    display_line,
    status_text,
)
from glance.gitmodals import ConfirmScreen

SENTENCE = "these volumes will be deleted and their data cannot be recovered"


@dataclass(frozen=True)
class Vol:
    label: str
    size: int | None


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


class Clock:
    def __init__(self, now: float = 100.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


# --- ActionLog


def test_action_log_starts_running():
    log = ActionLog("docker compose build", clock=Clock(5.0))
    assert log.title == "docker compose build"
    assert log.state == "running"
    assert log.rc is None
    assert log.started == 5.0
    assert list(log.lines) == []


def test_action_log_caps_lines():
    log = ActionLog("t")
    for i in range(LOG_CAP + 10):
        log.append(f"line {i}")
    assert LOG_CAP == 5000
    assert len(log.lines) == 5000
    assert log.lines[0] == "line 10"
    assert log.lines[-1] == f"line {LOG_CAP + 9}"


def test_action_log_listeners_get_lines_and_state_changes():
    log = ActionLog("t")
    seen = []
    cb = seen.append
    log.add_listener(cb)
    log.append("a")
    log.finish("failed", 2)
    assert seen == ["a", None]
    assert log.state == "failed" and log.rc == 2
    log.remove_listener(cb)
    log.append("b")
    assert seen == ["a", None]


def test_action_log_elapsed_stops_at_finish():
    clock = Clock(100.0)
    log = ActionLog("t", clock=clock)
    clock.now = 130.0
    assert log.elapsed() == 30.0
    log.finish("done", 0)
    clock.now = 500.0
    assert log.elapsed() == 30.0


def test_status_text():
    clock = Clock(0.0)
    log = ActionLog("t", clock=clock)
    clock.now = 83.0
    assert status_text(log) == "running 1:23"
    log.finish("done", 0)
    assert status_text(log) == "done"
    log2 = ActionLog("t")
    log2.finish("failed", 3)
    assert status_text(log2) == "failed (exit 3)"
    log3 = ActionLog("t")
    log3.finish("cancelled")
    assert status_text(log3) == "cancelled"


def test_display_line_keeps_indentation_and_drops_controls():
    assert display_line("    step 1/4 : FROM shop") == "    step 1/4 : FROM shop"
    assert display_line("\x1b[31m  red\x1b[0m") == "  red"
    assert display_line("\tindented") == "    indented"
    assert display_line("50%\r100%\r") == "100%"
    assert display_line("a\x07b​c") == "abc"


# --- LogScreen


def _log_widget(app) -> Log:
    return app.screen.query_one(Log)


async def test_log_screen_shows_title_status_and_lines():
    log = ActionLog("docker compose -p shop build")
    log.append("  indented line")
    app = Host(LogScreen(log, lambda: None))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = shown_text(app)
        assert "docker compose -p shop build" in text
        assert "running" in text
        assert "esc hide" in text and "k cancel" in text
        assert _log_widget(app).lines == ["  indented line"]
        log.append("\x1b[1m    deeper\x1b[0m")
        await pilot.pause()
        assert _log_widget(app).lines[-1] == "    deeper"
        log.finish("failed", 1)
        await pilot.pause()
        assert "failed (exit 1)" in shown_text(app)
        assert "k cancel" not in shown_text(app)


async def test_log_screen_follows_then_stops_once_scrolled_up():
    log = ActionLog("t")
    for i in range(200):
        log.append(f"line {i}")
    app = Host(LogScreen(log, lambda: None))
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        widget = _log_widget(app)
        assert widget.max_scroll_y > 0
        assert widget.scroll_y == widget.max_scroll_y
        log.append("new 1")
        await pilot.pause()
        assert widget.scroll_y == widget.max_scroll_y
        widget.scroll_to(y=10, animate=False)
        await pilot.pause()
        log.append("new 2")
        await pilot.pause()
        assert widget.scroll_y == 10
        widget.scroll_end(animate=False)
        await pilot.pause()
        log.append("new 3")
        await pilot.pause()
        assert widget.scroll_y == widget.max_scroll_y


async def test_log_screen_unsubscribes_on_close():
    log = ActionLog("t")
    app = Host(LogScreen(log, lambda: None))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert len(log._listeners) == 1
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, LogScreen)
        assert log._listeners == []
    assert app.result is None


async def test_log_screen_k_needs_y_to_cancel():
    log = ActionLog("build shop")
    calls = []
    app = Host(LogScreen(log, lambda: calls.append(1)))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("k")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        assert "cancel build shop?" in shown_text(app)
        await pilot.press("enter")
        await pilot.pause()
        assert calls == []
        assert isinstance(app.screen, LogScreen)
        await pilot.press("k")
        await pilot.pause()
        await pilot.press("n")
        await pilot.pause()
        assert calls == []
        await pilot.press("k")
        await pilot.pause()
        await pilot.press("y")
        await pilot.pause()
        assert calls == [1]
        assert isinstance(app.screen, LogScreen)


async def test_log_screen_k_after_done_does_nothing():
    log = ActionLog("t")
    log.finish("done", 0)
    calls = []
    app = Host(LogScreen(log, lambda: calls.append(1)))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("k")
        await pilot.pause()
        assert isinstance(app.screen, LogScreen)
        await pilot.press("y")
        await pilot.pause()
        assert calls == []


# --- pickers


def test_level_lines_exact():
    assert LEVEL_LINES == {
        1: "1  stopped containers, dangling images, unused networks, build cache",
        2: "2  everything in 1, plus unused images",
        3: "3  everything in 2, plus unused volumes",
    }


async def test_level_picker_shows_lines():
    app = Host(LevelPicker())
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        options = app.screen.query_one("OptionList")
        shown = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
        assert shown == list(LEVEL_LINES.values())


async def test_level_picker_number_keys():
    assert await run_keys(LevelPicker(), "1") == 1
    assert await run_keys(LevelPicker(), "2") == 2
    assert await run_keys(LevelPicker(), "3") == 3


async def test_level_picker_arrows_and_enter():
    assert await run_keys(LevelPicker(), "enter") == 1
    assert await run_keys(LevelPicker(), "down", "down", "enter") == 3
    assert await run_keys(LevelPicker(), "down", "down", "up", "enter") == 2


async def test_level_picker_escape_none():
    assert await run_keys(LevelPicker(), "escape") is None


async def test_engine_picker():
    assert await run_keys(EnginePicker(["docker", "podman"]), "enter") == "docker"
    assert await run_keys(EnginePicker(["docker", "podman"]), "down", "enter") == "podman"
    assert await run_keys(EnginePicker(["docker", "podman"]), "escape") is None


# --- volume warning

VOLUMES = [Vol("shop_db", 3 * 1024**3), Vol("shop_cache", 2048), Vol("orphan", None)]


async def test_volume_warning_shows_sentence_every_volume_and_hint():
    app = Host(VolumeWarningScreen(VOLUMES))
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        text = shown_text(app)
        assert SENTENCE in text
        assert "shop_db" in text and "3.0 GiB" in text
        assert "shop_cache" in text and "2.0 KiB" in text
        assert "orphan" in text and "?" in text
        assert "y yes · n/esc no" in text


async def test_volume_warning_only_y_continues():
    assert await run_keys(VolumeWarningScreen(VOLUMES), "y") is True
    assert await run_keys(VolumeWarningScreen(VOLUMES), "enter") is False
    assert await run_keys(VolumeWarningScreen(VOLUMES), "n") is False
    assert await run_keys(VolumeWarningScreen(VOLUMES), "escape") is False


async def test_log_screen_timer_ticks_while_running_and_stops_after():
    clock = Clock(0.0)
    log = ActionLog("t", clock=clock)
    screen = LogScreen(log, lambda: None)
    app = Host(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert screen._timer is not None
        clock.now = 65.0
        screen._tick()
        await pilot.pause()
        assert "running 1:05" in shown_text(app)
        log.finish("cancelled")
        await pilot.pause()
        assert screen._timer is None
        assert "cancelled" in shown_text(app)


async def test_log_screen_done_has_no_timer():
    log = ActionLog("t")
    log.finish("done", 0)
    screen = LogScreen(log, lambda: None)
    app = Host(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert screen._timer is None
        assert "done" in shown_text(app)


# --- review hardening


def test_raising_listener_does_not_stop_others_or_break_append(monkeypatch):
    import glance.containermodals as cm

    logged = []
    monkeypatch.setattr(cm.debuglog, "log_exception", logged.append)
    log = ActionLog("t")
    seen = []

    def boom(line):
        raise RuntimeError("gone")

    log.add_listener(boom)
    log.add_listener(seen.append)
    log.append("a")
    log.finish("done", 0)
    assert seen == ["a", None]
    assert len(logged) == 2 and all(isinstance(e, RuntimeError) for e in logged)


async def test_log_screen_on_log_quiet_when_log_widget_gone():
    log = ActionLog("t")
    screen = LogScreen(log, lambda: None)
    app = Host(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        await screen.query_one(Log).remove()
        await pilot.pause()
        screen._on_log("late line")
    unmounted = LogScreen(ActionLog("t"), lambda: None)
    unmounted._on_log("never mounted")
    unmounted._on_log(None)


async def test_volume_warning_space_and_uppercase_y_do_not_confirm():
    assert await run_keys(VolumeWarningScreen(VOLUMES), "space") == "unset"
    assert await run_keys(VolumeWarningScreen(VOLUMES), "Y") == "unset"
    assert await run_keys(VolumeWarningScreen(VOLUMES), "space", "escape") is False


async def test_volume_warning_unknown_size_on_its_own_line():
    app = Host(VolumeWarningScreen(VOLUMES))
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        lines = shown_text(app).split("\n")
        orphan = [line for line in lines if "orphan" in line]
        assert len(orphan) == 1 and orphan[0].rstrip().endswith("?")
        assert not any("?" in line for line in lines if "shop_" in line)


# --- volumes of remembered down stacks, kept

from glance.containermodals import KEPT_HEADING, PruneConfirmScreen, kept_text  # noqa: E402

KEPT = [Vol("cart_db  (down stack cart)", 4096), Vol("blog_db  (down stack blog)", None)]


def test_kept_heading_exact():
    assert KEPT_HEADING == "kept (down stacks — forget the stack first to prune these):"


def test_kept_text_is_dim_and_lists_each_volume():
    text = kept_text(KEPT)
    assert KEPT_HEADING in text.plain
    assert "cart_db  (down stack cart)" in text.plain and "4.0 KiB" in text.plain
    assert "blog_db  (down stack blog)" in text.plain
    from rich.console import Console

    segments = [seg for seg in text.render(Console(width=200, color_system="truecolor")) if seg.text.strip()]
    assert segments and all(seg.style and seg.style.dim for seg in segments)
    assert kept_text([]).plain == ""


async def test_volume_warning_lists_kept_volumes_apart():
    app = Host(VolumeWarningScreen(VOLUMES, kept=KEPT))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        text = shown_text(app)
        assert SENTENCE in text and KEPT_HEADING in text
        # removals first, then the kept section, then the keys
        assert text.index("orphan") < text.index(KEPT_HEADING) < text.index("cart_db") < text.index("y yes")
    assert await run_keys(VolumeWarningScreen(VOLUMES, kept=KEPT), "y") is True


async def test_volume_warning_without_kept_has_no_kept_section():
    app = Host(VolumeWarningScreen(VOLUMES))
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        assert KEPT_HEADING not in shown_text(app)


async def test_prune_confirm_lists_kept_volumes_apart_and_is_y_only():
    screen = PruneConfirmScreen("prune docker: 3\n\nvolumes (1)\n  orphan_vol", KEPT)
    assert isinstance(screen, ConfirmScreen) and screen._title == "prune"
    app = Host(screen)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        text = shown_text(app)
        assert text.index("orphan_vol") < text.index(KEPT_HEADING) < text.index("cart_db") < text.index("y yes")
        assert "y yes · n/esc no" in text and "enter" not in text
    assert await run_keys(PruneConfirmScreen("b", KEPT), "enter") is False
    assert await run_keys(PruneConfirmScreen("b", KEPT), "y") is True
    assert await run_keys(PruneConfirmScreen("b", []), "n") is False
