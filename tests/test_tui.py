from datetime import datetime, timezone
import asyncio

import httpx
import pytest
from textual.widgets import DataTable

from kronbot.state import StateStore
from kronbot.sport import SportClient
from kronbot.tui import KronbotApp


@pytest.fixture(autouse=True)
def no_account_network(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(SportClient, "account_isu", AsyncMock(return_value=None), raising=False)
    monkeypatch.setattr(SportClient, "sport_types", AsyncMock(return_value=[]), raising=False)
    monkeypatch.setattr("kronbot.tui.check_update", lambda: None)


async def test_startup_read_only_refresh(tmp_path):
    now = 1900000000
    calls = []
    start = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    def handler(request):
        if request.url.path.endswith("/personal/calendar"):
            calls.append(request)
            return httpx.Response(200, json={"error_code": 0, "result": []})
        calls.append(request)
        return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [{"id": 500001, "date": start, "section_name": "Секция", "room_name": "Зал", "section_level": 1, "type_id": 2, "available": 0, "limit": 1, "signed": False, "can_sign_in": {"can_sign_in": True}}]}]})
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.save()
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: now)
        app = KronbotApp(store, sport=client, now=lambda: now)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert len(calls) == 2 and all(call.method == "GET" for call in calls)
            assert app.query_one("#schedule", DataTable).row_count == 1
            assert not app.auto
        await client.close()

async def test_header_title_and_manual_refresh_cooldown(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from textual.widgets import Header
    from kronbot.state import StateError

    clock = {"now": 1900000000}
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": clock["now"] + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: clock["now"])
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            header = app.query_one(Header)
            assert header.display and header.region.height > 0 and header.screen_title == "kronbot"
            assert store.data["manual_refresh_at"] is None
            table = app.query_one("#schedule", DataTable)
            table.focus()
            await pilot.press("r")
            await pilot.pause()
            assert app.agent.check.await_count == 2
            assert store.data["manual_refresh_at"] == clock["now"]
            await pilot.press("r")
            await pilot.pause()
            assert app.agent.check.await_count == 2
            assert "ограничение" in app.error and str(datetime.fromtimestamp(clock["now"] + 2).astimezone().year) in app.error
            app.auto = True
            app._start(True)
            await app.busy
            assert app.agent.check.await_count == 3
            assert store.data["manual_refresh_at"] == clock["now"]
            clock["now"] += 2
            await pilot.press("r")
            await pilot.pause()
            assert app.agent.check.await_count == 4
            assert store.data["manual_refresh_at"] == clock["now"]
            clock["now"] += 2
            def fail_save():
                raise StateError("Ошибка сохранения")
            with monkeypatch.context() as patch:
                patch.setattr(store, "save", fail_save)
                await pilot.press("r")
                await pilot.pause()
            assert app.agent.check.await_count == 4
            assert store.data["manual_refresh_at"] == clock["now"] - 2
            assert "Ошибка сохранения" in app.error
        await app.sport.close()


async def test_manual_refresh_while_busy_does_not_reserve(tmp_path):
    from unittest.mock import AsyncMock

    now = 1900000000
    entered, release = asyncio.Event(), asyncio.Event()
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        async def pending(*, allow_booking):
            entered.set()
            await release.wait()
        app.agent.check = AsyncMock(side_effect=pending)
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await entered.wait()
            app.query_one("#schedule", DataTable).focus()
            await pilot.press("r", "r")
            assert store.data["manual_refresh_at"] is None
            assert app.agent.check.await_count == 1
            release.set()
            await app.busy
        await app.sport.close()


async def test_queue_and_auto_booking(tmp_path):
    from textual.widgets import Select

    clock = {"wall": 1900000000, "mono": 0, "available": 0}
    start = datetime.fromtimestamp(clock["wall"] + 86400, timezone.utc).isoformat()
    posts = []
    def handler(request):
        if request.method == "POST":
            posts.append(request.content)
            return httpx.Response(200, json={"error_code": 0, "result": [500001]})
        if request.url.path.endswith("/sign/schedule"):
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [{"id": 500001, "date": start, "section_name": "Секция", "room_name": "Зал", "section_level": 1, "type_id": 2, "available": clock["available"], "limit": 15, "signed": False, "can_sign_in": {"can_sign_in": True}}]}]})
        if request.url.path.endswith("/personal/calendar"):
            lessons = [{"id": 500001, "date": start, "section_name": "Секция", "room_name": "Зал", "section_level": 1}] if posts else []
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": lessons}]})
        return httpx.Response(200, json={"error_code": 0, "result": {"free_attempts": 1, "can_sign_in": True}})
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": clock["wall"] + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.save()
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: clock["wall"])
        app = KronbotApp(store, sport=client, now=lambda: clock["wall"], monotonic=lambda: clock["mono"])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            table = app.query_one("#schedule", DataTable)
            status = app.query_one("#filter-status", Select)
            assert str(table.get_row("500001")[6]) == "15/15"
            assert table.get_row("500001")[1].style == "red"
            assert "●" in str(table.get_row("500001")[1])
            status.value = "unavailable"
            await pilot.pause()
            assert str(table.get_row("500001")[6]) == "15/15"
            status.value = "bookable"
            await pilot.pause()
            assert str(table.get_row_at(0)[1]) == "Нет занятий по фильтрам"
            status.value = "all"
            await pilot.pause()
            table.focus()
            await pilot.press("enter")
            assert app.agent.queue()[0]["status"] == "waiting"
            await pilot.press("r", "p")
            await pilot.pause()
            assert not posts and app.agent.queue()[0]["status"] == "waiting"
            clock["available"] = 15
            clock["wall"] += 2
            await pilot.press("r")
            await pilot.pause()
            assert not posts
            assert str(table.get_row("500001")[6]) == "0/15"
            assert table.get_row("500001")[1].style == "green"
            assert "●" not in str(table.get_row("500001")[1])
            status.value = "bookable"
            await pilot.pause()
            assert str(table.get_row("500001")[6]) == "0/15"
            status.value = "unavailable"
            await pilot.pause()
            assert str(table.get_row_at(0)[1]) == "Нет занятий по фильтрам"
            status.value = "all"
            await pilot.pause()
            clock["wall"] += 121
            clock["mono"] += 121
            app._tick()
            await pilot.pause()
            assert posts == [b"[500001]"]
            assert app.agent.queue() == []
            assert [booking.id for booking in app.bookings_snapshot] == [500001]
            assert app.query_one("#bookings", DataTable).row_count == 1
        await client.close()


async def test_login_password_is_masked_and_escape_returns(tmp_path):
    from textual.widgets import Input, Select
    from kronbot.tui import LoginScreen
    with StateStore(tmp_path / "state") as store:
        app = KronbotApp(store)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, LoginScreen)
            app.screen.query_one("#method", Select).value = "password"
            await pilot.pause()
            secret = app.screen.query_one("#secret", Input)
            assert secret.password
            secret.value = "synthetic-password"
            await pilot.press("escape")
            await pilot.pause()
            assert secret.value == ""


@pytest.mark.parametrize(
    ("method", "phrases", "username_visible", "secret_visible"),
    [
        ("browser", ("kronbot browser install", "графическая сессия", "sandbox", "отдельном"), False, False),
        ("password", ("логин", "Пароль скрыт", "веб-вход"), True, True),
        ("refresh", ("auth.refresh_token.itmoId", "скрытое", "ротирует", "сесси"), False, True),
        ("access", ("auth._token.itmoId", "скрытое", "не продлевается"), False, True),
    ],
)
async def test_login_guide_methods_fit_terminal(method, phrases, username_visible, secret_visible):
    from textual.app import App
    from textual.widgets import Button, Input, Select, Static
    from kronbot.tui import LoginScreen

    class GuideApp(App):
        CSS = KronbotApp.CSS

        def on_mount(self):
            self.push_screen(LoginScreen())

    app = GuideApp()
    async with app.run_test(size=(80, 24)) as pilot:
        screen = app.screen
        screen.query_one("#method", Select).value = method
        await pilot.pause()
        guide = screen.query_one("#login-guide", Static)
        for phrase in phrases:
            assert phrase in guide.content
        assert screen.query_one("#username", Input).display == username_visible
        secret = screen.query_one("#secret", Input)
        assert secret.display == secret_visible
        assert secret.password
        for widget in (guide, screen.query_one("#submit", Button), screen.query_one("#back", Button)):
            assert widget.region.bottom <= 24
            assert widget.region.height > 0
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, LoginScreen)


async def test_login_guide_secret_input_and_single_attempt(monkeypatch):
    from textual.app import App
    from textual.widgets import Input, Select
    from kronbot.tui import LoginScreen

    started = asyncio.Event()
    finish = asyncio.Event()
    calls = []

    async def login(self, method, username, secret):
        calls.append((method, username, secret))
        started.set()
        await finish.wait()

    monkeypatch.setattr(LoginScreen, "_login", login)

    class GuideApp(App):
        CSS = KronbotApp.CSS

        def on_mount(self):
            self.push_screen(LoginScreen())

    app = GuideApp()
    async with app.run_test(size=(80, 24)) as pilot:
        screen = app.screen
        screen.query_one("#method", Select).value = "access"
        await pilot.pause()
        secret = screen.query_one("#secret", Input)
        secret.focus()
        await pilot.press("q", "r", "p", "l")
        assert secret.value == "qrpl"
        await pilot.press("enter")
        await asyncio.wait_for(started.wait(), timeout=1)
        assert calls == [("access", "", "qrpl")]
        assert secret.value == ""
        await pilot.press("enter")
        assert len(calls) == 1
        await pilot.press("escape")
        assert screen.cancel.is_set()
        finish.set()
        await pilot.pause()
        assert not isinstance(app.screen, LoginScreen)


async def test_bookings_confirmation_and_account_isolation(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import Static, TabbedContent
    from kronbot.sport import Booking
    from kronbot.tui import ConfirmScreen

    now = 1900000000
    booking = Booking(42, datetime.fromtimestamp(now + 86400, timezone.utc), "Секция", "Зал", 1, None)
    group = Booking(43, datetime.fromtimestamp(now + 172800, timezone.utc), "Группа", "Зал", 2, 77)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner\n[red]", "isu": "123456", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[booking, group])
        app.agent.cancel_booking = AsyncMock(return_value=[booking])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            status = str(app.query_one("#status", Static).render())
            assert "owner" not in status
            account = str(app.query_one("#account", Static).render())
            assert "123456" in account and "owner" not in account
            app.query_one(TabbedContent).active = "bookings-tab"
            await pilot.pause()
            table = app.query_one("#bookings", DataTable)
            assert table.row_count == 2
            table.focus()
            await pilot.press("enter")
            assert isinstance(app.screen, ConfirmScreen)
            app.agent.cancel_booking.assert_not_awaited()
            await pilot.press("escape")
            await pilot.pause()
            app.agent.cancel_booking.assert_not_awaited()
            table.move_cursor(row=1)
            await pilot.press("x")
            assert isinstance(app.screen, ConfirmScreen)
            assert "всю группу" in app.screen.message
            await pilot.click("#yes")
            await pilot.pause()
            app.agent.cancel_booking.assert_awaited_once_with(group)
            assert app._selected(table) == "42"
            assert table.row_count == 1 and [item.id for item in app.bookings_snapshot] == [42]
            store.data["session"]["sub"] = "another"
            app._render()
            assert app.bookings_snapshot == []
            assert table.row_count == 1
            assert "another" not in str(app.query_one("#status", Static).render())
            assert "another" not in str(app.query_one("#account", Static).render())
        await app.sport.close()


async def test_bookings_stale_and_missing_group_block_cancellation(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import TabbedContent
    from kronbot.sport import Booking

    now = 1900000000
    booking = Booking(42, datetime.fromtimestamp(now + 86400, timezone.utc), "Группа", "Зал", 2, None)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[booking])
        app.agent.cancel_booking = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one(TabbedContent).active = "bookings-tab"
            app.query_one("#bookings", DataTable).focus()
            await pilot.press("enter")
            assert "идентификатор группы" in app.error
            app.bookings_stale = True
            await pilot.press("x")
            assert "устарели" in app.error
            app.agent.cancel_booking.assert_not_awaited()
        await app.sport.close()


async def test_bookings_refresh_when_schedule_fails(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import TabbedContent
    from kronbot.sport import Booking, SportError

    now = 1900000000
    booking = Booking(42, datetime.fromtimestamp(now + 86400, timezone.utc), "Секция", "Зал", 1, None)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock(side_effect=SportError("Расписание недоступно"))
        app.agent.bookings = AsyncMock(return_value=[booking])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert app.bookings_stale
            app.query_one(TabbedContent).active = "bookings-tab"
            await pilot.press("r")
            await pilot.pause()
            app.agent.check.assert_awaited_once()
            app.agent.bookings.assert_awaited_once()
            assert app.bookings_snapshot == [booking]
            assert not app.bookings_stale
        await app.sport.close()


async def test_service_warning_visible_on_login_screen(tmp_path):
    from textual.widgets import Button, Static
    from kronbot.tui import LoginScreen
    with StateStore(tmp_path / "state") as store:
        app = KronbotApp(store, service_notice="Фоновая служба не установлена.")
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, LoginScreen)
            notice = app.screen.query_one("#service-notice", Static)
            assert "не установлена" in str(notice.render())
            assert app.screen.query_one("#submit", Button).region.bottom <= 24
            await pilot.press("escape")
        await app.sport.close()


def test_tui_run_installs_service_before_opening_app(monkeypatch, tmp_path):
    from kronbot import cli, tui
    calls = []
    monkeypatch.setenv("KRONBOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(cli, "_service_notice", lambda path, *, install=False, state_locked=False: calls.append((path, install)) or "Служба недоступна")
    monkeypatch.setattr(cli, "_service_running", lambda path: False)
    class FakeApp:
        def __init__(self, store, *, service_notice, service_active, service_probe):
            assert service_notice == "Служба недоступна"
            assert not service_active and not service_probe()
        def run(self):
            calls.append("ui")
    monkeypatch.setattr(tui, "KronbotApp", FakeApp)
    assert tui.run() == 0
    assert calls == [((tmp_path / "state").absolute(), True), "ui"]


async def test_schedule_filters_selection_and_account(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import Input, Select, Static, TabbedContent
    from kronbot.sport import Lesson

    now = 1900000000
    morning = datetime(2030, 3, 19, 7, tzinfo=timezone.utc)
    evening = datetime(2030, 3, 19, 16, tzinfo=timezone.utc)
    lessons = [
        Lesson(1, "Бассейн", "Зал Север", morning, 1, 2, 0, False, False, False),
        Lesson(2, "Бег", "Арена Юг", evening, 1, 5, 3, False, False, True),
    ]
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "secret-owner", "isu": None, "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        app.sport.sport_types = AsyncMock(return_value=[(77, "Лёгкая атлетика")])
        app.sport.schedule = AsyncMock(return_value=[lessons[1]])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = lessons
            app._render()
            table = app.query_one("#schedule", DataTable)
            table.move_cursor(row=1)
            search = app.query_one("#filter-search", Input)
            search.focus()
            await pilot.press("q", "r", "p", "l")
            assert search.value == "qrpl" and not app.auto
            search.value = "север"
            await pilot.pause()
            assert table.row_count == 1 and app._selected(table) == "1"
            search.value = ""
            await pilot.pause()
            assert app._selected(table) == "2"
            app.query_one("#filter-type", Select).value = 77
            await pilot.pause()
            assert app.sport.schedule.await_count == 1
            assert app.sport.schedule.await_args.kwargs == {"sport_type_id": 77}
            start, end = app.sport.schedule.await_args.args
            from kronbot.agent import MSK
            assert start == datetime.fromtimestamp(now, MSK).date()
            assert (end - start).days == 14
            app.query_one("#filter-status", Select).value = "bookable"
            app.query_one("#filter-time", Select).value = "evening"
            await pilot.pause()
            assert table.row_count == 1 and app._selected(table) == "2"
            app.query_one("#filter-time", Select).value = "morning"
            await pilot.pause()
            assert app._selected(table) != "2"
            await pilot.click("#filter-clear")
            await pilot.pause()
            assert table.row_count == 2 and app._selected(table) == "2"
            assert table.region.height > 0 and table.region.bottom <= 24
            app.query_one(TabbedContent).active = "account-tab"
            await pilot.pause()
            account = str(app.query_one("#account", Static).render())
            assert "не указан" in account and "secret-owner" not in account
            app.query_one(TabbedContent).active = "schedule-tab"
            search.focus()
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.stopping
        await app.sport.close()


async def test_auto_cycle_reserves_midnight(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from kronbot.agent import MSK

    midnight = datetime(2030, 3, 20, 0, 0, tzinfo=MSK).timestamp()
    monkeypatch.setattr("kronbot.tui.opening_window", lambda store, now: now >= midnight)
    clock = {"wall": midnight - 180, "mono": 0}
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": midnight + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Бег", "starts_at": datetime.fromtimestamp(midnight + 86400, timezone.utc).isoformat(), "status": "waiting", "refusal_code": None}]
        app = KronbotApp(store, now=lambda: clock["wall"], monotonic=lambda: clock["mono"])
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            assert app.auto_interval == 20
            assert app.agent.check.await_count == 2
            clock["mono"] = 19
            clock["wall"] = midnight - 161
            app._tick()
            await pilot.pause()
            assert app.agent.check.await_count == 2
            clock["mono"] = 20
            clock["wall"] = midnight - 160
            app._tick()
            await pilot.pause()
            assert app.agent.check.await_count == 3
        await app.sport.close()


async def test_first_auto_cycle_waits_for_midnight_but_manual_refresh_does_not(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from kronbot.agent import MSK

    midnight = int(datetime(2030, 3, 20, 0, 0, tzinfo=MSK).timestamp())
    monkeypatch.setattr("kronbot.tui.opening_window", lambda store, now: now >= midnight)
    clock = {"wall": midnight - 5, "mono": 0}
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": midnight + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Бег", "starts_at": datetime.fromtimestamp(midnight + 86400, timezone.utc).isoformat(), "status": "waiting", "refusal_code": None}]
        app = KronbotApp(store, now=lambda: clock["wall"], monotonic=lambda: clock["mono"])
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await app.busy
            await pilot.press("p")
            await pilot.pause()
            assert app.agent.check.await_count == 1
            app.action_refresh()
            await app.busy
            await pilot.pause()
            assert app.agent.check.await_count == 2
            assert store.data["manual_refresh_at"] == clock["wall"]
            clock["wall"] = midnight
            clock["mono"] = 5
            app._tick()
            await pilot.pause()
            assert app.agent.check.await_count == 3
            assert app.agent.check.await_args.kwargs == {"allow_booking": True}
        await app.sport.close()


async def test_automatic_forecast_rows_and_selection(tmp_path):
    from dataclasses import replace
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from textual.widgets import Select
    from kronbot.agent import MSK
    from kronbot.sport import Lesson, forecast_prototypes

    now = 1900000000
    start = datetime.fromtimestamp(now + 86400, timezone.utc)
    prototype = Lesson(
        42, "Плавание", "Бассейн", start, 1, 2, 3, False, False, True,
        section_id=10, lesson_level=1, building_id=2, room_id=3,
        time_slot_id=4, teacher_isu=5, ends_at=start + timedelta(hours=1),
    )
    duplicate = replace(prototype, id=43)
    incomplete = replace(prototype, id=44, teacher_isu=None)
    target = replace(prototype, id=45, type_id=6, starts_at=start + timedelta(days=14),
                     ends_at=prototype.ends_at + timedelta(days=14))
    assert forecast_prototypes([duplicate, prototype, incomplete], now) == [prototype]
    assert forecast_prototypes([incomplete], now) == [incomplete]
    assert forecast_prototypes([prototype, target], now) == [target]
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = [prototype, incomplete]
            app.stale = False
            app._render()
            table = app.query_one("#schedule", DataTable)
            assert table.row_count == 3
            assert [table.coordinate_to_cell_key((row, 0)).row_key.value for row in range(3)] == ["42", "44", "forecast:42"]
            row = table.get_row("forecast:42")
            assert str(row[0]) == str(prototype.id) and str(row[1]) == f"~ {prototype.section_name}"
            assert str(row[2]) == (start + timedelta(days=14)).astimezone(MSK).strftime("%d.%m %H:%M")
            assert str(row[3]) == "Свободное посещение"
            assert str(row[6]) == "—/—"
            table.focus()
            table.move_cursor(row=2)
            await pilot.press("enter")
            assert app.agent.queue()[0]["forecast"]["prototype_lesson_id"] == 42
            assert not app.agent.queue()[0]["forecast"]["bound"]
            assert "Ожидает" in str(table.get_row("forecast:42")[7])
            app.query_one("#filter-status", Select).value = "bookable"
            await pilot.pause()
            assert table.row_count == 2
            app.query_one("#filter-status", Select).value = "unavailable"
            await pilot.pause()
            assert table.row_count == 1  # сообщение о пустом результате
            app.query_one("#filter-status", Select).value = "all"
            await pilot.pause()
            assert app._selected(table) == "forecast:42"
            app._render()
            await pilot.pause()
            assert app._selected(table) == "forecast:42"
            app.stale = True
            await pilot.press("enter")
            assert "устарело" in app.error and len(app.agent.queue()) == 1
        await app.sport.close()


async def test_forecast_scroll_refresh_and_disappearing_selection(tmp_path):
    from dataclasses import replace
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from kronbot.sport import Lesson

    now = 1900000000
    start = datetime.fromtimestamp(now + 86400, timezone.utc)
    prototype = Lesson(
        100, "Секция", "Зал", start, 1, 2, 1, False, False, True,
        section_id=1, lesson_level=1, building_id=2, room_id=3,
        time_slot_id=4, teacher_isu=5, ends_at=start + timedelta(hours=1),
    )
    lessons = [replace(prototype, id=100 + i, section_id=100 + i) for i in range(20)]
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = lessons
            app.stale = False
            app._render()
            table = app.query_one("#schedule", DataTable)
            table.focus()
            table.move_cursor(row=table.get_row_index("forecast:119"))
            await pilot.pause()
            scroll = table.scroll_y
            assert scroll > 0
            app._render()
            await pilot.pause()
            assert app._selected(table) == "forecast:119"
            assert table.scroll_y == scroll
            app.agent.snapshot = lessons[:-1]
            await pilot.press("enter")
            assert not app.agent.queue()
            assert "не найдено" in app.error
        await app.sport.close()


async def test_isu_lookup_once_and_after_login(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import Static

    now = 1900000000
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "not-isu", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])

        async def lookup():
            store.data["session"]["isu"] = "123456"
            return "123456"

        app.sport.account_isu = AsyncMock(side_effect=lookup)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.sport.account_isu.assert_awaited_once()
            assert "123456" in str(app.query_one("#account", Static).render())
            app.action_refresh()
            await pilot.pause()
            assert app.sport.account_isu.await_count == 1
            store.data["session"].pop("isu")
            app._login_result(True)
            await pilot.pause()
            assert app.sport.account_isu.await_count == 2
        await app.sport.close()


async def test_sport_filter_ignores_outdated_response(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import Select
    from kronbot.sport import Lesson

    now = 1900000000
    starts = datetime.fromtimestamp(now + 86400, timezone.utc)
    first = Lesson(1, "Секция А", "Зал", starts, 1, 2, 1, False, False, True)
    second = Lesson(2, "Секция Б", "Зал", starts, 1, 2, 1, False, False, True)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def filtered(start, end, *, sport_type_id):
        calls.append(sport_type_id)
        if sport_type_id == 10:
            started.set()
            await release.wait()
            return [first]
        return [second]

    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        app.sport.sport_types = AsyncMock(return_value=[(10, "Плавание"), (20, "Бег")])
        app.sport.schedule = AsyncMock(side_effect=filtered)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = [first, second]
            select = app.query_one("#filter-type", Select)
            select.value = 10
            await asyncio.wait_for(started.wait(), timeout=1)
            select.value = 20
            await pilot.pause()
            assert app.filter_stale
            release.set()
            await pilot.pause()
            assert calls == [10, 20]
            assert app.agent.snapshot == [first, second]
            assert app.filter_ids == {2}
            assert app._selected(app.query_one("#schedule", DataTable)) == "2"
        await app.sport.close()


async def test_forecast_row_adds_future_lesson(tmp_path):
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from kronbot.sport import Lesson

    now = 1900000000
    starts = datetime.fromtimestamp(now + 86400, timezone.utc)
    lesson = Lesson(10, "Бег", "Зал", starts, 1, 2, 1, False, False, True,
                    section_id=1, lesson_level=1, building_id=1, room_id=2,
                    time_slot_id=3, teacher_isu=4, ends_at=starts + timedelta(hours=1))
    invalid = Lesson(11, "Плавание", "Зал", starts, 1, 2, 1, False, False, True)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.sport.sport_types = AsyncMock(return_value=[])
        app.sport.account_isu = AsyncMock(return_value=None)
        async def refresh(*, allow_booking):
            app.agent.snapshot = [lesson, invalid]
        app.agent.check = AsyncMock(side_effect=refresh)
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            table = app.query_one("#schedule", DataTable)
            table.focus()
            await pilot.press("f", "u", "l")
            assert not app.agent.queue() and store.data["session"] is not None
            table.move_cursor(row=table.get_row_index("forecast:10"))
            await pilot.press("enter")
            item = app.agent.queue()[0]
            assert item["forecast"]["bound"] is False
            assert datetime.fromisoformat(item["starts_at"]) == starts + timedelta(days=14)
            assert "прогноз" in str(app.query_one("#queue", DataTable).get_row("10:forecast")[-1]).lower()
            report = app.query_one("#forecasts", DataTable).get_row(f"10:{item['starts_at']}")
            assert "не проверен" in str(report[2]) and str(report[3]) == "—"
            assert "Ожидает" in str(table.get_row("forecast:10")[-1])
            table.move_cursor(row=table.get_row_index("10"))
            await pilot.press("enter")
            queue = app.query_one("#queue", DataTable)
            assert queue.row_count == 2
            assert queue.get_row("10:lesson") and queue.get_row("10:forecast")
            from textual.widgets import TabbedContent
            tabs = app.query_one(TabbedContent)
            tabs.active = "queue-tab"
            await pilot.pause()
            queue.move_cursor(row=queue.get_row_index("10:lesson"))
            app.action_remove()
            assert len(app.agent.queue()) == 1 and app.agent.queue()[0].get("forecast")
            app._remove("10:forecast", True)
            assert not str(table.get_row("forecast:10")[-1])
            assert not app.agent.queue()
        await app.sport.close()


async def test_running_service_handoff_pause_and_stopping(tmp_path):
    from unittest.mock import AsyncMock
    from kronbot.agent import MSK

    now = int(datetime(2030, 3, 20, 12, tzinfo=MSK).timestamp())
    clock = {"wall": now, "mono": 0}
    running = {"value": True}
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Бег", "starts_at": datetime.fromtimestamp(now + 86400, timezone.utc).isoformat(), "status": "waiting", "refusal_code": None}]
        app = KronbotApp(store, now=lambda: clock["wall"], monotonic=lambda: clock["mono"],
                         service_active=True, service_probe=lambda: running["value"])
        app.sport.sport_types = AsyncMock(return_value=[])
        app.sport.account_isu = AsyncMock(return_value=None)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause(0.7)
            assert app.auto
            assert any(call.kwargs["allow_booking"] for call in app.agent.check.await_args_list)
            app.action_pause()
            assert not app.auto and store.data["background_paused"]
            app.action_pause()
            assert app.auto and not store.data["background_paused"]
            running["value"] = False
            clock["mono"] += 1
            app._tick()
            await app.service_probe_task
            assert not app.auto and not app.agent.booking_enabled
            assert "остановлена" in app.service_notice
        await app.sport.close()


async def test_service_pause_survives_login_and_requires_explicit_resume(tmp_path):
    from unittest.mock import AsyncMock
    from kronbot.sport import NetworkBlocked

    now = 1900000000
    clock = {"wall": now}
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: clock["wall"], service_active=True)
        app.sport.sport_types = AsyncMock(return_value=[])
        app.sport.account_isu = AsyncMock(return_value=None)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            store.data["blocked_until"]["my.itmo.ru"] = now + 120
            app._stop_for_error(NetworkBlocked(now + 120))
            assert store.data["background_paused"] and not app.auto
            app.action_login()
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert not app.auto and store.data["background_paused"]
            app.action_pause()
            assert not app.auto and store.data["background_paused"]
            clock["wall"] += 121
            await pilot.pause()
            assert not app.auto
            app.action_pause()
            assert app.auto and not store.data["background_paused"]
        await app.sport.close()


async def test_service_pause_during_refresh_prevents_post(tmp_path):
    from unittest.mock import AsyncMock
    from kronbot.agent import MSK

    now = int(datetime(2030, 3, 20, 12, tzinfo=MSK).timestamp())
    starts = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    reached, release = asyncio.Event(), asyncio.Event()
    calls = {"schedule": 0, "posts": 0}
    async def handler(request):
        if request.method == "POST":
            calls["posts"] += 1
            return httpx.Response(200, json={"error_code": 0, "result": [1]})
        if request.url.path.endswith("/sign/schedule"):
            calls["schedule"] += 1
            if calls["schedule"] == 2:
                reached.set()
                await release.wait()
            lesson = {"id": 1, "date": starts, "section_name": "Бег", "room_name": "Зал",
                      "section_level": 1, "type_id": 2, "available": 1, "limit": 1, "signed": False,
                      "can_sign_in": {"can_sign_in": True}}
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [lesson]}]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        return httpx.Response(200, json={"error_code": 0, "result": {"free_attempts": 1, "can_sign_in": True}})
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Бег", "starts_at": starts, "status": "waiting", "refusal_code": None}]
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: now)
        app = KronbotApp(store, sport=client, now=lambda: now, service_active=True)
        app.sport.sport_types = AsyncMock(return_value=[])
        app.sport.account_isu = AsyncMock(return_value=None)
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await asyncio.wait_for(reached.wait(), timeout=3)
            app.action_pause()
            assert store.data["background_paused"]
            release.set()
            await app.busy
            assert calls["posts"] == 0
            assert app.agent.queue()[0]["status"] == "waiting"
        await client.close()


async def test_running_service_respects_persisted_pause_on_open(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import Static

    now = 1900000000
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["background_paused"] = True
        app = KronbotApp(store, now=lambda: now, service_active=True)
        app.sport.sport_types = AsyncMock(return_value=[])
        app.sport.account_isu = AsyncMock(return_value=None)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert not app.auto and not app.agent.booking_enabled
            assert "на паузе" in str(app.query_one("#error", Static).render())
            assert all(not call.kwargs["allow_booking"] for call in app.agent.check.await_args_list)
        await app.sport.close()


async def test_schedule_scroll_survives_service_probe_and_refresh(tmp_path):
    from unittest.mock import AsyncMock
    from kronbot.sport import Lesson

    now = 1900000000
    starts = datetime.fromtimestamp(now + 86400, timezone.utc)
    lessons = [
        Lesson(i, f"Секция {i}", "Зал", starts, 1, 2, 1, False, False, True)
        for i in range(1, 41)
    ]
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now, service_active=True, service_probe=lambda: True)

        async def refresh(*, allow_booking):
            app.agent.snapshot = lessons

        app.agent.check = AsyncMock(side_effect=refresh)
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            table = app.query_one("#schedule", DataTable)
            table.focus()
            await pilot.press(*(["down"] * 25))
            await pilot.pause()
            selected = app._selected(table)
            assert selected == "26"
            table.scroll_to(y=12, animate=False, immediate=True)
            await pilot.pause()
            position = table.scroll_y
            assert position > 0
            await app._probe_service()
            await pilot.pause()
            assert table.scroll_y == position
            assert app._selected(table) == selected
            app._render()
            await pilot.pause()
            assert table.scroll_y == position
            assert app._selected(table) == selected
        await app.sport.close()


@pytest.mark.parametrize("notice", ["Доступна новая версия kronbot 2.0. Обновите: uv tool upgrade kronbot или pipx upgrade kronbot.", None])
async def test_update_notice_on_login_without_service_interference(tmp_path, monkeypatch, notice):
    from textual.widgets import Static
    from kronbot.tui import LoginScreen

    monkeypatch.setattr("kronbot.tui.check_update", lambda: notice)
    with StateStore(tmp_path / "state") as store:
        app = KronbotApp(store, service_notice="Служба недоступна")
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await app.update_task
            await pilot.pause()
            assert isinstance(app.screen, LoginScreen)
            update = app.screen.query_one("#login-update", Static)
            assert update.display is bool(notice)
            if notice:
                assert notice in str(update.render())
            assert "Служба недоступна" in str(app.screen.query_one("#service-notice", Static).render())
            assert store.data["session"] is None
            assert not app.auto
        await app.sport.close()


async def test_calendar_navigation_forecast_and_reset(tmp_path):
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from textual.widgets import TabbedContent
    from kronbot.sport import Booking, Lesson

    now = int(datetime(2030, 12, 20, tzinfo=timezone.utc).timestamp())
    start = datetime(2030, 12, 31, 22, tzinfo=timezone.utc)
    lesson = Lesson(
        42, "Плавание", "Бассейн", start, 1, 2, 0, False, False, True,
        section_id=10, lesson_level=1, building_id=2, room_id=3,
        time_slot_id=4, teacher_isu=5, ends_at=start + timedelta(hours=1),
    )
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = [lesson]
            app.stale = False
            app.agent.add_forecast(lesson)
            app.bookings_snapshot = [Booking(99, start, "Другое", "Зал", 1, 1)]
            app._render()
            tabs = app.query_one(TabbedContent)
            from textual.widgets import TabPane
            assert [pane.id for pane in tabs.query(TabPane)][:2] == ["schedule-tab", "calendar-tab"]
            tabs.active = "calendar-tab"
            await pilot.pause()
            await pilot.click("#calendar-next")
            await pilot.pause()
            assert (app.calendar_month.year, app.calendar_month.month) == (2031, 1)
            table = app.query_one("#calendar", DataTable)

            def coordinate(day):
                return next((r, week.index(day)) for r, week in enumerate(app.calendar_days) if day in week)

            actual = coordinate(1)
            forecast = coordinate(15)
            assert "А" in str(table.get_cell_at(actual))
            assert str(table.get_cell_at(actual).style) == "green"
            assert "П" in str(table.get_cell_at(forecast))
            assert "О" in str(table.get_cell_at(forecast))
            assert "А" not in str(table.get_cell_at(forecast))
            assert str(table.get_cell_at(forecast).style) == "yellow"
            from dataclasses import replace
            app.agent.snapshot.append(replace(
                lesson, id=44, starts_at=start + timedelta(days=2),
                ends_at=lesson.ends_at + timedelta(days=2), available=1,
            ))
            app._render()
            assert str(table.get_cell_at(coordinate(3)).style) == "bright_blue"
            assert str(table.get_cell_at(coordinate(17)).style) == "magenta"
            app.agent.snapshot.pop()
            app._render()
            table.focus()
            table.move_cursor(row=forecast[0], column=forecast[1])
            app._render()
            assert table.cursor_coordinate == forecast
            await pilot.press("enter")
            await pilot.pause()
            schedule = app.query_one("#schedule", DataTable)
            assert tabs.active == "schedule-tab"
            assert app.selected_date.isoformat() == "2031-01-15"
            assert app._selected(schedule) == "forecast:42"
            assert schedule.region.height > 0 and schedule.region.bottom <= 24
            await pilot.click("#filter-clear")
            await pilot.pause()
            assert app.selected_date is None and schedule.row_count == 2

            tabs.active = "calendar-tab"
            await pilot.pause()
            empty = coordinate(2)
            table.move_cursor(row=empty[0], column=empty[1])
            table.focus()
            await pilot.press("enter")
            await pilot.pause()
            assert app.selected_date.isoformat() == "2031-01-02"
            assert "Нет занятий по фильтрам" in str(schedule.get_row_at(0)[1])
            tabs.active = "calendar-tab"
            await pilot.pause()
            await pilot.click("#calendar-clear")
            await pilot.pause()
            assert app.selected_date is None and tabs.active == "schedule-tab"
        await app.sport.close()


async def test_ntfy_settings_in_account(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import Input, Static, TabbedContent
    from kronbot.tui import NtfyScreen

    now = 1900000000
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one(TabbedContent).active = "account-tab"
            await pilot.pause()
            await pilot.click("#account-ntfy")
            assert isinstance(app.screen, NtfyScreen)
            url = app.screen.query_one("#ntfy-url", Input)
            token = app.screen.query_one("#ntfy-token", Input)
            assert url.password and token.password
            for widget in (url, token, app.screen.query_one("#ntfy-save"), app.screen.query_one("#ntfy-disable")):
                assert widget.region.height > 0 and widget.region.bottom <= 24
            url.value = "http://invalid.example/topic"
            await pilot.click("#ntfy-save")
            assert "HTTPS" in str(app.screen.query_one("#ntfy-error", Static).render())
            assert store.data["ntfy"] is None
            url.value = "https://ntfy.example/private-topic"
            token.value = "secret-token"
            token.focus()
            await pilot.press("enter")
            await pilot.pause()
            assert store.data["ntfy"]["token"] == "secret-token"
            assert "включены" in str(app.query_one("#account", Static).render())
            await pilot.click("#account-ntfy")
            await pilot.press("escape")
            assert store.data["ntfy"]["token"] == "secret-token"
            await pilot.click("#account-ntfy")
            await pilot.click("#ntfy-disable")
            await pilot.pause()
            assert store.data["ntfy"] is None
            assert "отключены" in str(app.query_one("#account", Static).render())
        await app.sport.close()


async def test_force_limits_confirmation_persistence_and_visibility(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import Button, Static, TabbedContent
    from kronbot.tui import ForceLimitsScreen

    now = 1900000000
    path = tmp_path / "state"
    with StateStore(path) as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one(TabbedContent).active = "account-tab"
            await pilot.pause()
            await pilot.click("#account-force")
            assert isinstance(app.screen, ForceLimitsScreen)
            assert app.screen.focused == app.screen.query_one("#no", Button)
            disclaimer = str(app.screen.query_one("#force-disclaimer", Static).render())
            for phrase in ("повышенная частота", "последствиям для аккаунта", "Квоты на GET расписания нет", "60 изменяющих", "POST/DELETE", "10 секунд", "20", "фоновую службу", "403/429", "защита неопределённого исхода"):
                assert phrase in disclaimer
            assert app.screen.query_one("#no").region.bottom <= 24
            await pilot.press("escape")
            await pilot.pause()
            assert not store.data["force_limits"]
            await pilot.click("#account-force")
            await pilot.press("enter")
            await pilot.pause()
            assert not store.data["force_limits"]
            app.limit_until = now + 3600
            store.data["blocked_until"]["my.itmo.ru"] = now + 300
            app.error = "Серверная блокировка"
            await pilot.click("#account-force")
            await pilot.click("#yes")
            await pilot.pause()
            assert store.data["force_limits"]
            assert app.limit_until == now + 3600
            assert store.data["blocked_until"]["my.itmo.ru"] == now + 300
            assert app.error == "Серверная блокировка"
            app.action_pause()
            assert not app.auto
            warning = app.query_one("#force-warning", Static)
            assert warning.display and warning.region.height == 1 and warning.region.bottom <= 24
            assert "10 с" in str(warning.render())
            app.query_one(TabbedContent).active = "calendar-tab"
            await pilot.pause()
            assert warning.display and app.query_one("#calendar", DataTable).region.height > 0
            app.query_one(TabbedContent).active = "account-tab"
            await pilot.pause()
            await pilot.click("#account-force")
            await pilot.pause()
            assert not store.data["force_limits"]
            assert not warning.display
        await app.sport.close()
    with StateStore(path) as store:
        assert store.data["force_limits"] is False


async def test_force_limits_save_failure_rolls_back(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from textual.widgets import Static, TabbedContent
    from kronbot.state import StateError

    now = 1900000000
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one(TabbedContent).active = "account-tab"
            await pilot.pause()
            def fail_save():
                raise StateError("failure")
            monkeypatch.setattr(store, "save", fail_save)
            await pilot.click("#account-force")
            await pilot.click("#yes")
            await pilot.pause()
            assert store.data["force_limits"] is False
            assert not app.query_one("#force-warning", Static).display
            assert "Не удалось сохранить" in str(app.query_one("#error", Static).render())
            store.data["force_limits"] = True
            app._render()
            await pilot.click("#account-force")
            await pilot.pause()
            assert store.data["force_limits"] is True
            assert app.query_one("#force-warning", Static).display
        await app.sport.close()


async def test_force_auto_skips_opening_wait_and_uses_ten_second_interval(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from kronbot.agent import MSK

    midnight = datetime(2030, 3, 20, 0, 0, tzinfo=MSK).timestamp()
    monkeypatch.setattr("kronbot.tui.opening_window", lambda store, now: False)
    clock = {"wall": midnight - 5, "mono": 0}
    with StateStore(tmp_path / "state") as store:
        store.data["force_limits"] = True
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": midnight + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Бег", "starts_at": datetime.fromtimestamp(midnight + 86400, timezone.utc).isoformat(), "status": "waiting", "refusal_code": None}]
        app = KronbotApp(store, now=lambda: clock["wall"], monotonic=lambda: clock["mono"])
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            assert app.agent.check.await_count == 2
            assert app.auto_interval == 10
            clock["mono"] = 9
            app._tick()
            await pilot.pause()
            assert app.agent.check.await_count == 2
            clock["mono"] = 10
            app._tick()
            await pilot.pause()
            assert app.agent.check.await_count == 3
        await app.sport.close()


async def test_forecast_diagnostics_tab_refresh_and_account_isolation(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import TabbedContent
    from kronbot.agent import MSK

    now = 1900000000
    starts = "2030-03-20T08:10:00+03:00"
    reports = [
        {"prototype_id": 42, "starts_at": starts, "status": "not_checked",
         "checked_at": None, "real_id": None, "differences": []},
        {"prototype_id": 43, "starts_at": starts, "status": "ambiguous",
         "checked_at": now, "real_id": None, "differences": ["неподтверждённое отличие"]},
        {"prototype_id": 44, "starts_at": starts, "status": "matched",
         "checked_at": now, "real_id": 144, "differences": ["Зал изменился", "Преподаватель изменился"]},
    ]
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.forecast_diagnostics = lambda: reports if store.data["session"]["sub"] == "owner" else []
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one(TabbedContent).active = "forecasts-tab"
            table = app.query_one("#forecasts", DataTable)
            table.focus()
            await pilot.pause()
            pending, ambiguous, matched = (table.get_row(f"{ident}:{starts}") for ident in (42, 43, 44))
            assert "не проверен" in str(pending[2]) and str(pending[4]) == "—"
            assert "Несколько совпадений" in str(ambiguous[2])
            assert str(ambiguous[3]) == str(ambiguous[5]) == "—"
            assert str(matched[1]) == "20.03.2030 08:10"
            assert str(matched[3]) == "144"
            assert str(matched[4]) == datetime.fromtimestamp(now, MSK).strftime("%d.%m.%Y %H:%M")
            assert "Зал изменился" in str(matched[5]) and "Преподаватель изменился" in str(matched[5])
            assert not app.agent.queue()  # отчёт остаётся видимым после удаления записи из очереди
            reports[0].update(status="no_match", checked_at=now)
            await pilot.press("r")
            await pilot.pause()
            app.agent.check.assert_awaited_with(allow_booking=False)
            assert "не найдено" in str(table.get_row(f"42:{starts}")[2])
            assert app.focused is table
            store.data["session"]["sub"] = "other"
            app._render()
            assert "Нет прогнозов" in str(table.get_row_at(0)[1])
        await app.sport.close()


async def test_forecast_diagnostics_scroll_and_focus_at_80x24(tmp_path):
    from unittest.mock import AsyncMock
    from textual.widgets import TabbedContent

    now = 1900000000
    starts = "2030-03-20T08:10:00+03:00"
    reports = [
        {"prototype_id": ident, "starts_at": starts, "status": "not_open",
         "checked_at": now, "real_id": None, "differences": []}
        for ident in range(30)
    ]
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.forecast_diagnostics = lambda: reports
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one(TabbedContent).active = "forecasts-tab"
            table = app.query_one("#forecasts", DataTable)
            table.focus()
            table.move_cursor(row=25)
            await pilot.pause()
            scroll = table.scroll_y
            assert scroll > 0
            await pilot.press("r")
            await pilot.pause()
            assert app.focused is table
            assert app._selected(table) == f"25:{starts}"
            assert table.scroll_y == scroll
            await pilot.press("down")
            assert app._selected(table) == f"26:{starts}"
        await app.sport.close()


async def test_opening_window_respects_limit_and_twenty_second_interval(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from textual.widgets import Static
    from kronbot.agent import MSK

    midnight = int(datetime(2030, 3, 20, tzinfo=MSK).timestamp())
    clock = {"wall": midnight - 60, "mono": 60}
    monkeypatch.setattr("kronbot.tui.opening_window", lambda store, now: midnight <= now < midnight + 300)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": midnight + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Бег", "starts_at": datetime.fromtimestamp(midnight + 86400, timezone.utc).isoformat(), "status": "waiting", "refusal_code": None}]
        app = KronbotApp(store, now=lambda: clock["wall"], monotonic=lambda: clock["mono"])
        flags = []
        async def check(*, allow_booking):
            flags.append((allow_booking, app.sport.opening_window_active))
        app.agent.check = AsyncMock(side_effect=check)
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            count = len(flags)
            app.limit_until = midnight + 1
            clock.update(wall=midnight, mono=120)
            app._tick()
            await pilot.pause()
            assert len(flags) == count
            assert app.query_one("#opening-warning", Static).display
            clock.update(wall=midnight + 1, mono=121)
            app._tick()
            await pilot.pause()
            assert len(flags) == count + 1 and flags[-1] == (True, True)
            assert not app.sport.opening_window_active
            clock.update(wall=midnight + 20, mono=140)
            app._tick()
            await pilot.pause()
            assert len(flags) == count + 1
            clock.update(wall=midnight + 21, mono=141)
            app._tick()
            await pilot.pause()
            assert len(flags) == count + 2
            clock.update(wall=midnight + 300, mono=420)
            app._tick()
            await pilot.pause()
            await app.busy
            assert not app.query_one("#opening-warning", Static).display
            await pilot.press("r")
            await pilot.pause()
            assert store.data["manual_refresh_at"] == clock["wall"]
            assert flags[-1] == (False, False)
        await app.sport.close()


async def test_opening_window_save_failure_prevents_automatic_network(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from kronbot.state import StateError

    now = 1900000000
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Бег", "starts_at": datetime.fromtimestamp(now + 86400, timezone.utc).isoformat(), "status": "waiting", "refusal_code": None}]
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.check.reset_mock()
            def fail(store, now):
                raise StateError("Не удалось сохранить окно")
            monkeypatch.setattr("kronbot.tui.opening_window", fail)
            await pilot.press("p")
            await pilot.pause()
            app.agent.check.assert_not_awaited()
            assert "Не удалось сохранить окно" in app.error
            assert not app.sport.opening_window_active
        await app.sport.close()


async def test_opening_window_stops_on_server_block(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from kronbot.sport import NetworkBlocked

    now = 1900000000
    clock = {"wall": now, "mono": 0}
    monkeypatch.setattr("kronbot.tui.opening_window", lambda store, current: True)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Бег", "starts_at": datetime.fromtimestamp(now + 86400, timezone.utc).isoformat(), "status": "waiting", "refusal_code": None}]
        app = KronbotApp(store, now=lambda: clock["wall"], monotonic=lambda: clock["mono"])
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.check.reset_mock()
            async def blocked(*, allow_booking):
                assert allow_booking and app.sport.opening_window_active
                store.data["blocked_until"]["my.itmo.ru"] = now + 300
                raise NetworkBlocked(now + 300)
            app.agent.check.side_effect = blocked
            await pilot.press("p")
            await pilot.pause()
            assert app.agent.check.await_count == 1
            assert not app.auto and not app.sport.opening_window_active
            assert store.data["background_paused"]
            clock.update(wall=now + 10, mono=10)
            app._tick()
            await pilot.press("p")
            await pilot.pause()
            assert not app.auto and app.agent.check.await_count == 1
        await app.sport.close()


async def test_confirmed_projection_appears_before_bookings_response_and_survives_error(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock
    from textual.widgets import TabbedContent
    from kronbot.sport import Lesson, SportError

    now = 1900000000
    lesson = Lesson(42, "Бег", "Зал", datetime.fromtimestamp(now + 86400, timezone.utc),
                    1, 2, 1, False, False, True)
    entered, release = asyncio.Event(), asyncio.Event()
    notification_entered, notification_release = asyncio.Event(), asyncio.Event()
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = [lesson]
            app.agent.add(lesson)
            app._render()
            async def confirmed(*, allow_booking):
                app.agent._confirm(app.agent.queue(), {42})
                notification_entered.set()
                await notification_release.wait()
            async def pending():
                entered.set()
                await release.wait()
                raise SportError("Календарь недоступен")
            app.agent.check.side_effect = confirmed
            app.agent.bookings.side_effect = pending
            app._start()
            await notification_entered.wait()
            assert app.agent.queue() == []
            assert "✓" in str(app.query_one("#schedule", DataTable).get_row("42")[1])
            row = app.query_one("#bookings", DataTable).get_row("42")
            assert "Подтверждено" in str(row[4])
            assert app.bookings_stale
            assert not app.busy.done()
            notification_release.set()
            await entered.wait()
            release.set()
            await app.busy
            assert app.bookings_stale and "Календарь недоступен" in app.error
            app.query_one(TabbedContent).active = "bookings-tab"
            assert app.query_one("#bookings", DataTable).get_row("42")
            app.agent.bookings.side_effect = None
            app.agent.bookings.return_value = []
            app.action_refresh()
            await app.busy
            assert app.bookings_snapshot == [] and not app.bookings_stale
        await app.sport.close()


async def test_cancel_waits_for_confirmation_and_uses_returned_snapshot(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock
    from textual.widgets import Static, TabbedContent
    from kronbot.sport import Booking, Lesson, SportError

    now = 1900000000
    start = datetime.fromtimestamp(now + 86400, timezone.utc)
    booking = Booking(42, start, "Бег", "Зал", 1, None, type_id=2)
    lesson = Lesson(42, "Бег", "Зал", start, 1, 2, 1, True, False, False)
    entered, release = asyncio.Event(), asyncio.Event()
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[booking])
        app.agent.cancel_booking = AsyncMock(side_effect=SportError("Исход неизвестен"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = [lesson]
            app.query_one(TabbedContent).active = "bookings-tab"
            app.query_one("#bookings", DataTable).focus()
            await pilot.press("x")
            await pilot.click("#yes")
            await app.busy
            assert app.bookings_snapshot == [booking] and app.bookings_stale
            assert app.query_one("#bookings", DataTable).get_row("42")
            assert "Исход неизвестен" in str(app.query_one("#error", Static).render())
            assert app.agent.snapshot[0].signed

            app.action_refresh()
            await app.busy
            app.agent.bookings.reset_mock()

            async def pending(_booking):
                entered.set()
                await release.wait()
                return []

            app.agent.cancel_booking.side_effect = pending
            await pilot.press("x")
            await pilot.click("#yes")
            await entered.wait()
            assert app.query_one("#bookings", DataTable).get_row("42")
            assert "Проверяем отписку…" in str(app.query_one("#error", Static).render())
            assert app.agent.snapshot[0].signed and app.bookings_stale
            release.set()
            await app.busy
            assert app.bookings_snapshot == [] and not app.bookings_stale
            assert "Нет активных записей" in str(app.query_one("#bookings", DataTable).get_row_at(0))
            assert not app.agent.snapshot[0].signed and app.stale
            assert "Проверяем отписку" not in str(app.query_one("#error", Static).render())
            app.agent.bookings.assert_not_awaited()
        await app.sport.close()


async def test_schedule_colors_and_six_character_ids(tmp_path):
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from textual.widgets import Static
    from kronbot.sport import Lesson

    now = 1900000000
    start = datetime.fromtimestamp(now + 86400, timezone.utc)
    available = Lesson(123456, "Бег", "Зал", start, 1, 2, 3, False, False, True,
                       section_id=1)
    lessons = [
        available,
        replace(available, id=123457, section_id=2, available=0),
        replace(available, id=123458, section_id=3, can_sign_in=False),
        replace(available, id=123459, section_id=4, signed=True),
        replace(available, id=123460, section_id=5, intersection=True),
    ]
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = lessons
            app._render()
            table = app.query_one("#schedule", DataTable)
            assert list(table.columns.values())[0].width == 6
            assert str(table.get_row("123456")[0]) == "123456"
            assert table.get_row("123456")[1].style == "green"
            assert table.get_row("123457")[1].style == "red"
            assert table.get_row("123458")[1].style == "red"
            assert table.get_row("123459")[1].style == "red"
            assert "✓" in str(table.get_row("123459")[1])
            assert "!" in str(table.get_row("123460")[1])
            forecast = table.get_row("forecast:123456")
            assert str(forecast[0]) == "123456"
            assert str(forecast[1]) == "~ Бег" and forecast[1].style == "yellow"
            legend = str(app.query_one("#schedule-legend", Static).render())
            assert all(word in legend for word in ("Зелёный", "жёлтый", "красный", "●", "✓", "~", "!"))
        await app.sport.close()


async def test_schedule_category_column_and_filter(tmp_path, monkeypatch):
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from textual.widgets import Select
    from kronbot.sport import Lesson

    now = 1900000000
    start = datetime.fromtimestamp(now + 86400, timezone.utc)
    base = Lesson(1, "Фитнес", "Зал", start, 1, 6, 0, False, False, True,
                  section_id=1, capacity=20)
    lessons = [
        base,
        replace(base, id=2, type_id=2, section_level=2, available=3),
        replace(base, id=3, type_id=7, available=3),
        replace(base, id=4, type_id=5, available=3),
        replace(base, id=5, type_id=8, available=3),
        replace(base, id=6, type_id=99, section_level=9, available=3),
    ]
    monkeypatch.setattr("kronbot.tui.forecast_prototypes", lambda snapshot, now: [base])
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = lessons
            app._render()
            table = app.query_one("#schedule", DataTable)
            assert [str(table.get_row(str(i))[4]) for i in range(1, 7)] == [
                "Свободное посещение", "Секции", "Экстернат",
                "Специальные занятия", "Специальные занятия", "Неизвестно",
            ]
            full_label = table.get_row("1")[1]
            assert "●" in str(full_label) and full_label.spans[-1].style == "red"
            assert "●" not in str(table.get_row("forecast:1")[1])
            category = app.query_one("#filter-category", Select)
            for value, expected in (
                ("Свободное посещение", {"1", "forecast:1"}),
                ("Секции", {"2"}),
                ("Экстернат", {"3"}),
                ("Специальные занятия", {"4", "5"}),
                ("Неизвестно", {"6"}),
            ):
                category.value = value
                await pilot.pause()
                assert {table.coordinate_to_cell_key((i, 0)).row_key.value for i in range(table.row_count)} == expected
            await pilot.click("#filter-clear")
            await pilot.pause()
            assert category.value == "all" and table.row_count == 7
        await app.sport.close()


async def test_schedule_type_filter_names_reset_and_scroll(tmp_path):
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from textual.widgets import Input, Select
    from kronbot.sport import Lesson

    now = 1900000000
    start = datetime.fromtimestamp(now + 86400, timezone.utc)
    types = [1, 2, 5, 6, 7, 8, None, 99]
    lessons = [
        Lesson(i + 1, f"Секция {i}", "Зал", start, 1, types[i % len(types)],
               1, False, False, True, section_id=i + 1, lesson_level=1,
               building_id=2, room_id=3, time_slot_id=4, teacher_isu=5,
               ends_at=start + timedelta(hours=1))
        for i in range(32)
    ]
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = lessons
            app._render()
            table = app.query_one("#schedule", DataTable)
            await pilot.pause()
            assert [str(table.get_row(str(i + 1))[3]) for i in range(8)] == [
                "Открытое занятие", "Свободное посещение", "Отработка",
                "Сдача нормативов", "Экстернат", "Дополнительное занятие",
                "Неизвестный тип", "Неизвестный тип",
            ]
            assert [str(column.label) for column in table.columns.values()] == [
                "ID", "Секция", "МСК", "Тип занятия", "Категория", "Зал", "Занято/всего", "Очередь"
            ]
            assert list(table.columns.values())[0].width == 6
            assert list(table.columns.values())[2].width == 11
            assert list(table.columns.values())[1].width == len("~ Секция 31")
            assert str(table.get_row("forecast:2")[3]) == "Свободное посещение"
            assert len(str(table.get_row("forecast:2")[2])) == 11
            table.focus()
            table.move_cursor(row=table.get_row_index("forecast:26"))
            await pilot.pause()
            scroll = table.scroll_y
            assert scroll > 0
            app._render()
            await pilot.pause()
            assert app.focused is table and app._selected(table) == "forecast:26" and table.scroll_y == scroll
            select = app.query_one("#lesson-type", Select)
            select.value = "unknown"
            await pilot.pause()
            assert table.row_count == 8
            assert all(str(table.get_row_at(i)[3]) == "Неизвестный тип" for i in range(8))
            select.value = "6"
            await pilot.pause()
            assert table.row_count == 8 and str(table.get_row("forecast:4")[3]) == "Сдача нормативов"
            app.query_one("#filter-search", Input).value = "Секция 3"
            await pilot.pause()
            assert {table.coordinate_to_cell_key((i, 0)).row_key.value for i in range(table.row_count)} == {"4", "forecast:4"}
            assert list(table.columns.values())[1].width == len("~ Секция 3")
            await pilot.click("#filter-clear")
            await pilot.pause()
            assert select.value == "all" and table.row_count == 40
            assert app._selected(table) == "forecast:26" and table.scroll_y == scroll
        await app.sport.close()


async def test_in_flight_and_uncertain_result_render_before_notification(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from kronbot.sport import Enrollment, Lesson

    now = 1900000000
    lesson = Lesson(42, "Бег", "Зал", datetime.fromtimestamp(now + 86400, timezone.utc),
                    1, 2, 1, False, False, True)
    entered, release = asyncio.Event(), asyncio.Event()
    notifying, finish = asyncio.Event(), asyncio.Event()
    async def delayed_notification(*args):
        notifying.set()
        await finish.wait()
    monkeypatch.setattr("kronbot.agent.notifications.error", delayed_notification)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.sport.schedule = AsyncMock(return_value=[lesson])
        app.sport.calendar_ids = AsyncMock(return_value=set())
        app.sport.can_spend_attempt = AsyncMock(return_value=True)
        app.agent.bookings = AsyncMock(return_value=[])
        async def enroll(ident, item, before_post):
            item["status"] = "uncertain"
            store.save()
            entered.set()
            await release.wait()
            return Enrollment("uncertain")
        app.sport.enroll = AsyncMock(side_effect=enroll)
        async with app.run_test(size=(80, 24)) as pilot:
            await notifying.wait()
            finish.set()
            await pilot.pause()
            notifying.clear()
            finish.clear()
            app.agent.add(lesson)
            app.auto = True
            app.agent.booking_enabled = True
            app._start(auto=True)
            await entered.wait()
            row = app.query_one("#queue", DataTable).get_row("42:lesson")
            assert "Обрабатывается" in str(row[3])
            assert not app.bookings_snapshot
            release.set()
            await notifying.wait()
            row = app.query_one("#queue", DataTable).get_row("42:lesson")
            assert "Проверьте в My ITMO" in str(row[3])
            assert not app.bookings_snapshot and not app.busy.done()
            finish.set()
            await app.busy
        await app.sport.close()


async def test_write_limit_keeps_schedule_fresh_and_allows_next_auto_read(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from kronbot.sport import Lesson, LocalLimit

    now = 1900000000
    clock = {"wall": now, "mono": 0}
    lesson = Lesson(42, "Бег", "Зал", datetime.fromtimestamp(now + 86400, timezone.utc),
                    1, 2, 1, False, False, True)
    monkeypatch.setattr("kronbot.tui.opening_window", lambda store, now: False)
    monkeypatch.setattr("kronbot.tui.opening_wait", lambda now: 0)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: clock["wall"], monotonic=lambda: clock["mono"])
        app.agent.bookings = AsyncMock(return_value=[])
        async def check(*, allow_booking):
            app.agent.snapshot = [lesson]
            if allow_booking:
                raise LocalLimit(now + 3600, scope="write")
        app.agent.check = AsyncMock(side_effect=check)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.add(lesson)
            app.auto = True
            app.agent.booking_enabled = True
            app._start(auto=True)
            await app.busy
            assert not app.stale
            assert app.limit_until == 0
            assert str(LocalLimit(now + 3600, scope="write")) == app.error
            assert app.query_one("#schedule", DataTable).get_row("42")
            count = app.agent.check.await_count
            clock.update(wall=now + 19, mono=19)
            app._tick()
            assert app.agent.check.await_count == count
            clock.update(wall=now + 20, mono=20)
            app._tick()
            await app.busy
            assert app.agent.check.await_count == count + 1
            assert not app.stale and app.limit_until == 0
        await app.sport.close()


async def test_seat_status_filters_and_calendar(tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from textual.widgets import Input, Select
    from kronbot.agent import MSK
    from kronbot.sport import Lesson

    now = 1900000000
    start = datetime.fromtimestamp(now, MSK).replace(hour=19, minute=0, second=0, microsecond=0) + timedelta(days=1)
    base = Lesson(1, "Бег", "Арена", start, 1, 2, 3, False, False, True, capacity=20)
    lessons = [
        base,
        replace(base, id=2, available=0),
        replace(base, id=3, available=None),
        replace(base, id=4, capacity=None),
        replace(base, id=5, can_sign_in=False),
        replace(base, id=6, signed=True),
        replace(base, id=7, type_id=1),
        replace(base, id=8, starts_at=start - timedelta(days=2)),
    ]
    monkeypatch.setattr("kronbot.tui.forecast_prototypes", lambda snapshot, now: [base])
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        app = KronbotApp(store, now=lambda: now)
        app.agent.check = AsyncMock()
        app.agent.bookings = AsyncMock(return_value=[])
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.agent.snapshot = lessons
            app._render()
            table = app.query_one("#schedule", DataTable)
            assert [str(table.get_row(str(i))[6]) for i in (1, 2, 3, 4)] == [
                "17/20", "20/20", "—/20", "—/—"
            ]
            assert str(table.get_row("forecast:1")[6]) == "—/—"
            assert table.get_row("2")[1].style == "red"
            assert "●" in str(table.get_row("2")[1])
            assert "●" not in str(table.get_row("3")[1])
            assert "●" not in str(table.get_row("forecast:1")[1])
            assert table.get_row("3")[1].style == "red"
            assert table.get_row("5")[1].style == "red"
            assert table.get_row("6")[1].style == "red"
            assert "✓" in str(table.get_row("6")[1])
            table.move_cursor(row=table.get_row_index("6"))
            status = app.query_one("#filter-status", Select)
            status.value = "places"
            await pilot.pause()
            assert {table.coordinate_to_cell_key((i, 0)).row_key.value for i in range(table.row_count)} == {"1", "4", "5", "6", "7", "8"}
            status.value = "bookable"
            await pilot.pause()
            assert {table.coordinate_to_cell_key((i, 0)).row_key.value for i in range(table.row_count)} == {"1", "4"}
            status.value = "unavailable"
            await pilot.pause()
            assert {table.coordinate_to_cell_key((i, 0)).row_key.value for i in range(table.row_count)} == {"2", "3", "5", "6", "7", "8"}
            assert app._selected(table) == "6"
            status.value = "forecast"
            await pilot.pause()
            assert app._selected(table) == "forecast:1"
            app.query_one("#filter-search", Input).value = "арена"
            app.query_one("#lesson-type", Select).value = "2"
            app.query_one("#filter-time", Select).value = "evening"
            await pilot.pause()
            assert app._selected(table) == "forecast:1"
            app.query_one("#filter-time", Select).value = "morning"
            await pilot.pause()
            assert str(table.get_row_at(0)[1]) == "Нет занятий по фильтрам"
            await pilot.click("#filter-clear")
            await pilot.pause()
            assert app._selected(table) == "6"
            app.agent.snapshot = [lessons[1], lessons[4]]
            app.calendar_month = start.date().replace(day=1)
            app._render()
            calendar_table = app.query_one("#calendar", DataTable)
            cells = [str(cell) for row in range(calendar_table.row_count) for cell in calendar_table.get_row_at(row)]
            assert f"{start.day:02d} " in cells
            assert f"{start.day:02d} М" not in cells
        await app.sport.close()
