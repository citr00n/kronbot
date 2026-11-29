import os
import asyncio
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from kronbot.cli import execute, parser
from kronbot.sport import SportClient
from kronbot.state import StateStore


def invoke(*args, input=None, env=None):
    return subprocess.run([sys.executable, "-m", "kronbot", *args], input=input, text=True, capture_output=True, env=env)


def test_help_and_commands_without_tty(tmp_path):
    env = {**os.environ, "KRONBOT_STATE_DIR": str(tmp_path / "state")}
    help_result = invoke("--help", env=env)
    assert help_result.returncode == 0 and "schedule" in help_result.stdout
    assert not (tmp_path / "state").exists()
    booking = invoke("book", "500001", env=env)
    assert booking.returncode == 3 and "Нужен новый вход" in booking.stderr
    password = invoke("login", "password", input="user\nsecret\n", env=env)
    assert password.returncode == 2 and "терминал" in password.stderr
    assert "secret" not in password.stdout + password.stderr


async def test_queue_and_single_booking(tmp_path, capsys):
    now = 1900000000
    stamp = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    posts = []
    def handler(request):
        if request.method == "POST":
            posts.append(request.content)
            return httpx.Response(200, json={"error_code": 0, "result": json.loads(request.content)})
        if request.url.path.endswith("/sign/schedule"):
            lessons = [{"id": ident, "date": stamp, "section_name": "Секция", "room_name": "Зал", "section_level": 1, "type_id": 2, "limit": 1, "available": 1, "signed": False, "can_sign_in": {"can_sign_in": True}} for ident in (500001, 500002, 500003)]
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": lessons}]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        return httpx.Response(200, json={"error_code": 0, "result": {"free_attempts": 1, "can_sign_in": True}})
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.save()
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: now)
        async def run(*argv):
            return await execute(parser().parse_args(list(argv)), store, client, now=lambda: now)
        assert await run("schedule") == 0
        assert "500001" in capsys.readouterr().out
        assert await run("queue", "add", "500002") == 0
        assert not posts
        assert await run("book", "500001") == 0
        assert posts == [b"[500001]"]
        now += 60
        assert await run("book", "500002") == 0
        assert posts == [b"[500001]", b"[500002]"]
        assert await run("queue", "add", "500003") == 0
        capsys.readouterr()
        assert await run("queue", "list") == 0
        output = capsys.readouterr().out
        assert "500003" in output and "500001" not in output and "500002" not in output
        assert await run("queue", "remove", "500003") == 0
        assert len(posts) == 2
        await client.close()


async def test_schedule_seats_and_bookability(tmp_path, capsys):
    now = 1900000000
    stamp = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    base = {
        "date": stamp, "section_name": "Секция", "room_name": "Зал",
        "section_level": 1, "type_id": 2, "signed": False,
        "can_sign_in": {"can_sign_in": True},
    }
    lessons = [
        {**base, "id": 1, "limit": 15, "available": 0},
        {**base, "id": 2, "limit": 15, "available": 15},
        {**base, "id": 3, "available": 0},
        {**base, "id": 4, "limit": 12},
        {**base, "id": 5, "limit": 12, "available": 13},
        {**base, "id": 6, "limit": 12, "available": 12, "signed": True},
        {**base, "id": 7, "limit": 12, "available": 12, "type_id": 1},
        {**base, "id": 8, "limit": 12, "available": 12, "can_sign_in": {"can_sign_in": False}},
        {**base, "id": 9, "limit": 15, "available": 6},
    ]
    def handler(request):
        assert request.method == "GET" and request.url.path.endswith("/sign/schedule")
        return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": lessons}]})
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: now)
        assert await execute(parser().parse_args(["schedule"]), store, client, now=lambda: now) == 0
        await client.close()
    lines = {int(line.split()[0]): line for line in capsys.readouterr().out.splitlines()}
    for ident, seats, allowed in (
        (1, "15/15", "нет"), (2, "0/15", "да"), (3, "—/—", "нет"),
        (4, "—/12", "нет"), (5, "—/12", "нет"), (6, "0/12", "нет"),
        (7, "0/12", "нет"), (8, "0/12", "нет"), (9, "9/15", "да"),
    ):
        assert f"  Занято: {seats}  Запись: {allowed}" in lines[ident]


async def test_only_schedule_reserves_manual_refresh(tmp_path, monkeypatch):
    from kronbot.sport import LocalLimit
    from kronbot.state import StateError
    clock = [1900000000.25]
    calls = []
    stamp = datetime.fromtimestamp(clock[0] + 86400, timezone.utc).isoformat()
    def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [{
            "id": 1, "date": stamp, "section_name": "Секция", "section_level": 1,
            "type_id": 2, "limit": 1, "available": 0, "signed": False,
            "can_sign_in": {"can_sign_in": True},
        }]}]})
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access",
                                 "access_expires_at": 1900010000,
                                 "refresh_token": None, "refresh_expires_at": None}
        store.save()
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: clock[0])
        async def run(*argv):
            return await execute(parser().parse_args(list(argv)), store, client, now=lambda: clock[0])
        assert await run("schedule") == 0
        with pytest.raises(LocalLimit) as error:
            await run("schedule")
        assert error.value.scope == "manual" and error.value.until == clock[0] + 2
        assert len(calls) == 1
        assert await run("queue", "add", "1") == 0
        assert len(calls) == 2
        clock[0] += 2
        assert await run("schedule") == 0
        assert len(calls) == 3
        clock[0] += 2
        def fail_save():
            raise StateError("synthetic")
        monkeypatch.setattr(store, "save", fail_save)
        with pytest.raises(StateError):
            await run("schedule")
        assert store.data["manual_refresh_at"] == 1900000002.25
        assert len(calls) == 3
        await client.close()


@pytest.mark.parametrize("stop_at_post", [False, True])
async def test_watch_stop_never_cancels_started_post(tmp_path, stop_at_post):
    now = 1900000000
    stamp = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    reached, release, cancel = asyncio.Event(), asyncio.Event(), asyncio.Event()
    posts = []
    async def handler(request):
        if request.method == "POST":
            posts.append(request.content)
            reached.set()
            await release.wait()
            return httpx.Response(200, json={"error_code": 0, "result": [1]})
        if request.url.path.endswith("/sign/schedule"):
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [{"id": 1, "date": stamp, "section_level": 1, "type_id": 2, "limit": 1, "available": 1, "signed": False, "can_sign_in": {"can_sign_in": True}}]}]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        if not stop_at_post:
            reached.set()
            await release.wait()
        return httpx.Response(200, json={"error_code": 0, "result": {"free_attempts": 1, "can_sign_in": True}})
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция", "starts_at": stamp, "status": "waiting", "refusal_code": None}]
        store.save()
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: now)
        task = asyncio.create_task(execute(parser().parse_args(["watch"]), store, client, cancel=cancel, now=lambda: now))
        await reached.wait()
        cancel.set()
        client.stopped = True
        release.set()
        assert await task == 0
        queue = store.data["queues"]["owner"]
        assert queue == [] if stop_at_post else queue[0]["status"] == "waiting"
        assert bool(posts) is stop_at_post
        await client.close()


async def test_book_reports_uncertain_post(tmp_path, capsys):
    now = 1900000000
    stamp = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    def handler(request):
        if request.method == "POST":
            raise httpx.ReadError("private response")
        if request.url.path.endswith("/sign/schedule"):
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [{"id": 1, "date": stamp, "section_level": 1, "type_id": 2, "limit": 1, "available": 1, "signed": False, "can_sign_in": {"can_sign_in": True}}]}]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        return httpx.Response(200, json={"error_code": 0, "result": {"free_attempts": 1, "can_sign_in": True}})
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        store.save()
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: now)
        result = await execute(parser().parse_args(["book", "1"]), store, client, now=lambda: now)
        assert result == 4
        output = capsys.readouterr().out
        assert "Проверьте в My ITMO" in output and "private response" not in output
        assert store.data["queues"]["owner"][0]["status"] == "uncertain"
        await client.close()


def test_guided_login_selection(monkeypatch, capsys):
    from kronbot import cli
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "3")
    assert cli._choose_login() == "refresh-token"
    output = capsys.readouterr().out
    assert "инвалидирован" in output and "не продлевается" in output


@pytest.mark.parametrize(
    ("method", "cookie"),
    [("refresh-token", "auth.refresh_token.itmoId"), ("access-token", "auth._token.itmoId")],
)
def test_token_login_guidance_before_hidden_input(monkeypatch, capsys, method, cookie):
    from kronbot import cli

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    def secret(prompt):
        guide = capsys.readouterr().err
        assert cookie in guide and "F12" in guide and "Application" in guide
        assert "Cookies" in guide and "https://my.itmo.ru" in guide
        assert "секрет" in guide and "Если cookie нет" in guide
        if method == "refresh-token":
            assert "ротирует" in guide and "сессию" in guide
        else:
            assert "Bearer%20" in guide and "KEYCLOAK_IDENTITY" in guide
        return "synthetic-secret"
    monkeypatch.setattr(cli, "_secret", secret)
    assert cli._text_login(method) == ("", "synthetic-secret")
    captured = capsys.readouterr()
    assert "synthetic-secret" not in captured.out + captured.err


def test_browser_install_uses_current_environment(monkeypatch):
    from types import SimpleNamespace
    from kronbot import cli
    calls = []
    monkeypatch.setattr(sys, "argv", ["kronbot", "browser", "install"])
    monkeypatch.setattr(cli.subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)) or SimpleNamespace(returncode=0))
    assert cli.main() == 0
    assert calls == [([sys.executable, "-m", "playwright", "install", "chromium"], {"shell": False, "check": False})]


def test_service_install_and_resume(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace
    from kronbot import cli
    directory = tmp_path / "state with spaces"
    calls = []

    def install(exe, path):
        assert "Установка фоновой службы" in capsys.readouterr().err
        calls.append(("install", exe, path))

    manager = SimpleNamespace(install=install, start=lambda: calls.append(("start",)),
                              configured_state_dir=lambda: directory.absolute())
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    monkeypatch.setattr(cli, "_service_executable", lambda: "/fake/kronbot")
    monkeypatch.setattr(cli, "state_directory", lambda: directory)
    assert cli._service_command(parser().parse_args(["service", "install"])) == 0
    assert calls == [("install", "/fake/kronbot", directory.absolute())]
    with StateStore(directory) as store:
        store.data["background_paused"] = True
        store.save()
    assert cli._service_command(parser().parse_args(["service", "start"])) == 0
    with StateStore(directory) as store:
        assert not store.data["background_paused"]
    assert calls[-1] == ("start",)


def test_failed_service_start_keeps_restriction_pause(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from kronbot import cli
    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["background_paused"] = True
        store.save()
    def fail():
        raise RuntimeError("Не удалось запустить службу.")
    monkeypatch.setattr(cli, "_service_manager", lambda: SimpleNamespace(start=fail, configured_state_dir=lambda: directory.absolute()))
    monkeypatch.setattr(cli, "state_directory", lambda: directory)
    with pytest.raises(RuntimeError):
        cli._service_command(parser().parse_args(["service", "start"]))
    with StateStore(directory) as store:
        assert store.data["background_paused"] is True


@pytest.mark.parametrize(("status", "target", "expected"), [
    ("not installed", None, "не установлена"),
    ("stopped", "current", "остановлена"),
    ("running", "other", "другого каталога"),
    ("running", "current", ""),
])
def test_service_notice(monkeypatch, tmp_path, status, target, expected):
    from types import SimpleNamespace
    from kronbot import cli
    current = tmp_path / "state"
    path = current if target == "current" else tmp_path / "other" if target == "other" else None
    manager = SimpleNamespace(status=lambda: status, configured_state_dir=lambda: path)
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    notice = cli._service_notice(current)
    assert expected in notice if expected else notice == ""


@pytest.mark.parametrize("running", ["old", None])
def test_service_version_restart_waits_for_state_lock(monkeypatch, tmp_path, running):
    from types import SimpleNamespace
    from kronbot import cli, service
    from kronbot.state import StateLocked

    directory = tmp_path / "state"
    executable = tmp_path / "kronbot"
    executable.touch()
    calls = []

    def stop():
        with pytest.raises(StateLocked):
            with StateStore(directory):
                pass
        calls.append("stop")

    manager = SimpleNamespace(
        status=lambda: "running", configured_state_dir=lambda: directory,
        configured_executable=lambda: executable, stop=stop,
        start=lambda: calls.append("start"),
    )
    monkeypatch.setattr(sys, "argv", [str(executable)])
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    monkeypatch.setattr(service, "installed_service_version", lambda _: "new")
    monkeypatch.setattr(service, "running_service_version", lambda _: running)
    assert cli._service_notice(directory) == ""
    assert calls == ["stop", "start"]


def test_service_version_skips_busy_and_foreign_installation(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from kronbot import cli, service

    directory = tmp_path / "state"
    executable = tmp_path / "kronbot"
    executable.touch()
    calls = []
    manager = SimpleNamespace(
        status=lambda: "running", configured_state_dir=lambda: directory,
        configured_executable=lambda: executable, stop=lambda: calls.append("stop"),
        start=lambda: calls.append("start"),
    )
    monkeypatch.setattr(sys, "argv", [str(executable)])
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    monkeypatch.setattr(service, "installed_service_version", lambda _: "new")
    monkeypatch.setattr(service, "running_service_version", lambda _: "old")
    with StateStore(directory):
        assert "занято" in cli._service_notice(directory)
    assert calls == []
    manager.configured_executable = lambda: tmp_path / "other" / "kronbot"
    assert cli._service_notice(directory) == ""
    assert calls == []


def test_service_version_does_not_restart_up_to_date_or_incomplete(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from kronbot import cli, service

    directory = tmp_path / "state"
    executable = tmp_path / "kronbot"
    executable.touch()
    calls = []
    manager = SimpleNamespace(
        status=lambda: "running", configured_state_dir=lambda: directory,
        configured_executable=lambda: executable, stop=lambda: calls.append("stop"),
        start=lambda: calls.append("start"),
    )
    monkeypatch.setattr(sys, "argv", [str(executable)])
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    monkeypatch.setattr(service, "installed_service_version", lambda _: "new")
    monkeypatch.setattr(service, "running_service_version", lambda _: "new")
    assert cli._service_notice(directory) == ""
    monkeypatch.setattr(service, "installed_service_version", lambda _: None)
    assert "не завершено" in cli._service_notice(directory)
    snapshots = iter(("new", "newer"))
    monkeypatch.setattr(service, "installed_service_version", lambda _: next(snapshots))
    monkeypatch.setattr(service, "running_service_version", lambda _: "old")
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    assert "не завершено" in cli._service_notice(directory)
    assert calls == []


def test_tui_auto_installs_missing_service_once(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from kronbot import cli
    current = tmp_path / "state"
    calls = []
    manager = SimpleNamespace(status=lambda: "not installed", install=lambda exe, path: calls.append((exe, path)))
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    monkeypatch.setattr(cli, "_service_executable", lambda: "/fake/kronbot")
    assert cli._service_notice(current, install=True) == ""
    assert calls == [("/fake/kronbot", current)]


def test_service_start_never_resumes_another_state(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from kronbot import cli
    current = tmp_path / "current"
    calls = []
    manager = SimpleNamespace(configured_state_dir=lambda: tmp_path / "other", start=lambda: calls.append(True))
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    monkeypatch.setattr(cli, "state_directory", lambda: current)
    with pytest.raises(RuntimeError, match="другого каталога"):
        cli._service_command(parser().parse_args(["service", "start"]))
    assert not calls


def test_cli_warns_when_background_service_is_missing(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace
    from kronbot import cli
    monkeypatch.setenv("KRONBOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(sys, "argv", ["kronbot", "queue", "list"])
    monkeypatch.setattr(cli, "_service_manager", lambda: SimpleNamespace(status=lambda: "not installed"))
    assert cli.main() == 3
    assert "Фоновая служба не установлена" in capsys.readouterr().err


async def test_queue_forecast_and_disambiguated_removal(tmp_path, capsys):
    from datetime import timedelta
    from kronbot.agent import QueueError

    now = 1900000000
    start = datetime.fromtimestamp(now + 86400, timezone.utc)
    lesson = {
        "id": 10, "date": start.isoformat(),
        "date_end": (start + timedelta(hours=1)).isoformat(),
        "section_name": "Бег", "room_name": "Зал", "section_level": 1,
        "type_id": 2, "limit": 10, "available": 1, "signed": False,
        "can_sign_in": {"can_sign_in": True}, "section_id": 1,
        "lesson_level": 1, "building_id": 2, "room_id": 3,
        "time_slot_id": 4, "teacher_isu": 5,
    }
    lessons = [lesson]
    def handler(request):
        assert request.method == "GET"
        if request.url.path.endswith("/sign/schedule"):
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": lessons}]})
        return httpx.Response(200, json={"error_code": 0, "result": []})
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: now)
        async def run(*argv):
            return await execute(parser().parse_args(list(argv)), store, client, now=lambda: now)
        assert await run("schedule") == 0
        output = capsys.readouterr().out.splitlines()
        assert len(output) == 2
        assert output[0].startswith("10  ") and output[1].startswith("~ 10  ")
        assert (start + timedelta(days=14)).astimezone(
            timezone(timedelta(hours=3))
        ).strftime("%d.%m.%Y %H:%M") in output[1]
        assert "Занято: 9/10  Запись: да" in output[0]
        assert "—/—  прогноз" in output[1] and "ID прототипа" in output[1]
        assert not store.data["queues"].get("owner")
        target = {
            **lesson,
            "id": 11,
            "type_id": 6,
            "date": (start + timedelta(days=14)).isoformat(),
            "date_end": (start + timedelta(days=14, hours=1)).isoformat(),
        }
        lessons.append(target)
        now += 2
        assert await run("schedule") == 0
        output = capsys.readouterr().out.splitlines()
        assert any(line.startswith("11  ") for line in output)
        assert not any(line.startswith("~ 10  ") for line in output)
        lessons.pop()
        assert await run("queue", "add", "10") == 0
        assert await run("queue", "forecast", "10") == 0
        queue = store.data["queues"]["owner"]
        assert len(queue) == 2
        assert datetime.fromisoformat(queue[1]["starts_at"]) == start + timedelta(days=14)
        capsys.readouterr()
        assert await run("queue", "list") == 0
        output = capsys.readouterr().out
        assert "прогноз" in output and "[--forecast]" in output and "[--lesson]" in output
        with pytest.raises(QueueError):
            await run("queue", "remove", "10")
        assert await run("queue", "remove", "10", "--lesson") == 0
        assert len(queue) == 1 and queue[0]["forecast"]["bound"] is False
        assert await run("queue", "remove", "10", "--forecast") == 0
        assert not queue
        lesson.pop("teacher_isu")
        assert await run("queue", "forecast", "10") == 0
        assert queue[0]["forecast"]["teacher_isu"] is None
        await client.close()


@pytest.mark.parametrize(("status", "message"), [
    ("not_checked", "Ещё не проверен"),
    ("not_open", "Запись ещё не открыта"),
    ("no_match", "Подходящее занятие не найдено"),
    ("ambiguous", "сопоставление неоднозначно"),
    ("incomplete", "Недостаточно данных"),
    ("matched", "Занятие сопоставлено"),
])
async def test_queue_diagnose_local_reports(monkeypatch, tmp_path, capsys, status, message):
    from kronbot import cli

    now = 1900000000
    reports = [{
        "prototype_id": 10, "starts_at": "2030-12-11T05:10:00+00:00",
        "status": status, "checked_at": None if status == "not_checked" else now,
        "real_id": 11 if status == "matched" else None,
        "differences": ["Зал изменился", "Преподаватель изменился"],
    }]
    monkeypatch.setattr(cli.Agent, "forecast_diagnostics", lambda self: reports)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        def no_network(request):
            pytest.fail("Диагностика не должна обращаться к сети")
        client = SportClient(store, transport=httpx.MockTransport(no_network), now=lambda: now)
        assert await execute(parser().parse_args(["queue", "diagnose", "10"]), store, client, now=lambda: now) == 0
        output = capsys.readouterr().out
        assert "Прототип: 10" in output and "11.12.2030 08:10 МСК" in output
        assert message in output and "kronbot schedule" in output
        if status == "not_checked":
            assert "ещё не проверялся" in output
        else:
            assert datetime.fromtimestamp(now, timezone(timedelta(hours=3))).strftime(
                "%d.%m.%Y %H:%M:%S МСК"
            ) in output
        if status == "matched":
            assert "ID реального занятия: 11" in output
            assert "Отличие: Зал изменился" in output and "Преподаватель изменился" in output
        else:
            assert "ID реального занятия: не определён" in output
            assert "Отличие:" not in output
        await client.close()


async def test_queue_diagnose_empty_and_missing_id(monkeypatch, tmp_path, capsys):
    from kronbot import cli
    from kronbot.agent import QueueError

    monkeypatch.setattr(cli.Agent, "forecast_diagnostics", lambda self: [])
    now = 1900000000
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now + 10000, "refresh_token": None, "refresh_expires_at": None}
        client = SportClient(store, transport=httpx.MockTransport(lambda request: pytest.fail("network")), now=lambda: now)
        assert await execute(parser().parse_args(["queue", "diagnose"]), store, client, now=lambda: now) == 0
        assert "Нет прогнозов" in capsys.readouterr().out
        with pytest.raises(QueueError, match="не найден"):
            await execute(parser().parse_args(["queue", "diagnose", "10"]), store, client, now=lambda: now)
        await client.close()


async def test_queue_diagnose_survives_booking_and_restart(tmp_path, capsys):
    from kronbot.agent import Agent

    now = [1900000000]
    start = datetime.fromtimestamp(now[0] + 86400, timezone.utc)
    prototype = {
        "id": 10, "date": start.isoformat(),
        "date_end": (start + timedelta(hours=1)).isoformat(),
        "section_name": "Бег", "room_name": "Зал", "section_level": 1,
        "type_id": 2, "limit": 1, "available": 1, "signed": False,
        "can_sign_in": {"can_sign_in": True}, "section_id": 1,
        "lesson_level": 1, "building_id": 2, "room_id": 3,
        "time_slot_id": 4, "teacher_isu": 5,
    }
    lessons = [prototype]
    requests = []
    def handler(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"error_code": 0, "result": [11]})
        if request.url.path.endswith("/sign/schedule"):
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": lessons}]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        return httpx.Response(200, json={"error_code": 0, "result": {"free_attempts": 1, "can_sign_in": True}})
    path = tmp_path / "state"
    with StateStore(path) as store:
        store.data["session"] = {"sub": "owner", "access_token": "access", "access_expires_at": now[0] + 30 * 86400, "refresh_token": None, "refresh_expires_at": None}
        client = SportClient(store, transport=httpx.MockTransport(handler), now=lambda: now[0])
        assert await execute(parser().parse_args(["queue", "forecast", "10"]), store, client, now=lambda: now[0]) == 0
        now[0] += 8 * 86400
        lessons[:] = [{**prototype, "id": 11, "room_id": 8, "room_name": "Другой зал",
                       "date": (start + timedelta(days=14)).isoformat(),
                       "date_end": (start + timedelta(days=14, hours=1)).isoformat()}]
        await Agent(store, client, now=lambda: now[0]).check(allow_booking=True)
        assert not store.data["queues"]["owner"]
        assert any(request.method == "POST" for request in requests)
        await client.close()
    capsys.readouterr()
    with StateStore(path) as store:
        client = SportClient(store, transport=httpx.MockTransport(lambda request: pytest.fail("network")), now=lambda: now[0])
        assert await execute(parser().parse_args(["queue", "diagnose"]), store, client, now=lambda: now[0]) == 0
        output = capsys.readouterr().out
        assert "Прототип: 10" in output and "ID реального занятия: 11" in output
        assert "Занятие сопоставлено" in output and "Отличие:" in output
        store.data["session"]["sub"] = "other"
        assert await execute(parser().parse_args(["queue", "diagnose"]), store, client, now=lambda: now[0]) == 0
        assert "Нет прогнозов" in capsys.readouterr().out
        await client.close()


@pytest.mark.parametrize(("status", "target", "expected"), [
    ("running", "current", True),
    ("running", "other", False),
    ("stopped", "current", False),
    ("not installed", None, False),
])
def test_running_service_requires_running_and_matching_directory(monkeypatch, tmp_path, status, target, expected):
    from types import SimpleNamespace
    from kronbot import cli
    current = tmp_path / "state"
    path = current if target == "current" else tmp_path / "other" if target else None
    monkeypatch.setattr(cli, "_service_manager", lambda: SimpleNamespace(
        status=lambda: status, configured_state_dir=lambda: path))
    assert cli._service_running(current) is expected


@pytest.mark.parametrize(("initial", "target", "paused", "blocked", "after", "code", "starts"), [
    ("not installed", "current", False, False, "running", 1, 0),
    ("stopped", "other", False, False, "running", 1, 0),
    ("running", "current", False, False, "running", 0, 0),
    ("stopped", "current", True, False, "running", 3, 0),
    ("stopped", "current", False, True, "running", 3, 0),
    ("stopped", "current", False, False, "running", 0, 1),
    ("stopped", "current", False, False, "stopped", 1, 1),
])
def test_doctor_service_safety(monkeypatch, tmp_path, capsys, initial, target, paused, blocked, after, code, starts):
    from types import SimpleNamespace
    from kronbot import cli

    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["background_paused"] = paused
        if blocked:
            store.data["blocked_until"]["my.itmo.ru"] = int(time.time()) + 3600
        store.save()
    calls = []
    manager = SimpleNamespace(
        status=lambda: after if calls else initial,
        configured_state_dir=lambda: directory if target == "current" else tmp_path / "other",
        start=lambda: calls.append("start"),
    )
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    monkeypatch.setattr(cli, "state_directory", lambda: directory)
    clock = iter((0, 3))
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(clock, 3))
    assert cli._doctor() == code
    assert len(calls) == starts
    output = capsys.readouterr()
    if initial == "not installed":
        assert "kronbot service install" in output.out
    if starts and after == "stopped":
        assert "не запустилась" in output.err
        assert "служба запущена" not in output.out.lower()
    with StateStore(directory) as store:
        assert store.data["background_paused"] == paused
        assert bool(store.data["blocked_until"]) == blocked


def test_doctor_locked_state_never_starts(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace
    from kronbot import cli

    directory = tmp_path / "state"
    calls = []
    manager = SimpleNamespace(status=lambda: "stopped", configured_state_dir=lambda: directory,
                              start=lambda: calls.append(True))
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    monkeypatch.setattr(cli, "state_directory", lambda: directory)
    with StateStore(directory):
        assert cli._doctor() == 1
    assert not calls
    assert "занято" in capsys.readouterr().err


def test_doctor_start_failure_never_reports_success(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace
    from kronbot import cli

    directory = tmp_path / "state"
    def fail():
        raise RuntimeError("secret")
    manager = SimpleNamespace(status=lambda: "stopped", configured_state_dir=lambda: directory, start=fail)
    monkeypatch.setattr(cli, "_service_manager", lambda: manager)
    monkeypatch.setattr(cli, "state_directory", lambda: directory)
    assert cli._doctor() == 1
    output = capsys.readouterr()
    assert "secret" not in output.err
    assert "служба запущена" not in output.out.lower()
    assert "kronbot service install" in output.err


@pytest.mark.parametrize(("argv", "tty", "expected"), [
    (["doctor"], True, True),
    (["doctor"], False, False),
    (["browser", "install"], True, False),
    (["service", "run", "--state-dir", "/tmp/state"], True, False),
    (["book", "1"], True, False),
    (["watch"], True, False),
    (["--help"], True, False),
])
def test_update_check_only_interactive_cli(monkeypatch, capsys, argv, tty, expected):
    from types import SimpleNamespace
    from kronbot import cli

    calls = []
    monkeypatch.setattr(sys, "argv", ["kronbot", *argv])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty)
    monkeypatch.setattr(cli, "check_update", lambda: calls.append(True) or "Доступно обновление")
    monkeypatch.setattr(cli, "_doctor", lambda: 0)
    monkeypatch.setattr(cli, "_service_command", lambda args: 0)
    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(cli, "_service_notice", lambda *args, **kwargs: "")
    class Store:
        data = {"background_paused": False, "force_limits": False}
        def __init__(self, directory=None):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
    monkeypatch.setattr(cli, "StateStore", Store)
    async def run(*args):
        return 0
    monkeypatch.setattr(cli, "_run", run)
    if argv == ["--help"]:
        with pytest.raises(SystemExit):
            cli.main()
    else:
        assert cli.main() == 0
    assert bool(calls) is expected
    assert ("Доступно обновление" in capsys.readouterr().err) is expected


def test_update_checker_failure_is_silent(monkeypatch, capsys):
    from kronbot import cli
    def fail():
        raise OSError("secret")
    monkeypatch.setattr(cli, "check_update", fail)
    cli._interactive_update_notice()
    assert not capsys.readouterr().err


def test_ntfy_set_status_disable_without_itmo_login(monkeypatch, tmp_path, capsys):
    from kronbot import cli

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "https://example.com/private-topic")
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "synthetic-bearer")
    with StateStore(tmp_path / "state") as store:
        assert cli._ntfy_command(parser().parse_args(["ntfy", "set"]), store) == 0
        assert store.data["ntfy"] == {
            "url": "https://example.com/private-topic", "token": "synthetic-bearer",
            "last_error": None,
        }
    with StateStore(tmp_path / "state") as store:
        store.data["ntfy"]["last_error"] = "private-topic synthetic-bearer"
        store.save()
        assert cli._ntfy_command(parser().parse_args(["ntfy", "status"]), store) == 0
        assert cli._ntfy_command(parser().parse_args(["ntfy", "disable"]), store) == 0
    with StateStore(tmp_path / "state") as store:
        assert store.data["ntfy"] is None
        assert cli._ntfy_command(parser().parse_args(["ntfy", "status"]), store) == 0
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "включены" in output and "ошибка" in output and "отключены" in output
    assert "private-topic" not in output and "synthetic-bearer" not in output


def test_ntfy_set_empty_token_and_invalid_url(monkeypatch, tmp_path, capsys):
    from kronbot import cli

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "")
    monkeypatch.setattr("builtins.input", lambda prompt: "https://example.com/topic")
    args = parser().parse_args(["ntfy", "set"])
    with StateStore(tmp_path / "state") as store:
        assert cli._ntfy_command(args, store) == 0
        previous = store.data["ntfy"]
        assert previous["token"] is None
        monkeypatch.setattr("builtins.input", lambda prompt: "http://example.com/private-topic")
        with pytest.raises(ValueError) as error:
            cli._ntfy_command(args, store)
        assert "private-topic" not in str(error.value)
        assert store.data["ntfy"] == previous
    assert "private-topic" not in capsys.readouterr().out


def test_ntfy_set_requires_tty_and_rejects_getpass_fallback(monkeypatch, tmp_path):
    import warnings
    from kronbot import cli

    args = parser().parse_args(["ntfy", "set"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    with StateStore(tmp_path / "state") as store:
        with pytest.raises(ValueError, match="терминал"):
            cli._ntfy_command(args, store)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr("builtins.input", lambda prompt: "https://example.com/topic")
        def insecure_getpass(prompt):
            warnings.warn("echo fallback", cli.getpass.GetPassWarning)
            return "secret"
        monkeypatch.setattr(cli.getpass, "getpass", insecure_getpass)
        with pytest.raises(ValueError, match="эхо"):
            cli._ntfy_command(args, store)
        assert store.data["ntfy"] is None


@pytest.mark.parametrize("action", ["set", "disable"])
def test_ntfy_save_failure_restores_previous_settings(monkeypatch, tmp_path, action):
    from kronbot import cli
    from kronbot.state import StateError

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "https://example.com/new-topic")
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "new-token")
    with StateStore(tmp_path / "state") as store:
        previous = {"url": "https://example.com/old-topic", "token": "old-token", "last_error": None}
        store.data["ntfy"] = previous
        store.save()
        def fail_save():
            raise StateError("Ошибка сохранения")
        monkeypatch.setattr(store, "save", fail_save)
        with pytest.raises(StateError):
            cli._ntfy_command(parser().parse_args(["ntfy", action]), store)
        assert store.data["ntfy"] == previous
    with StateStore(tmp_path / "state") as store:
        assert store.data["ntfy"] == previous


def test_ntfy_cli_never_accepts_secrets_as_arguments_or_pipe(tmp_path):
    env = {**os.environ, "KRONBOT_STATE_DIR": str(tmp_path / "state")}
    result = invoke("ntfy", "set", "https://example.com/private-topic", "synthetic-bearer", env=env)
    assert result.returncode == 2
    assert "private-topic" not in result.stdout + result.stderr
    assert "synthetic-bearer" not in result.stdout + result.stderr
    result = invoke("ntfy", "set", input="https://example.com/private-topic\nsynthetic-bearer\n", env=env)
    assert result.returncode == 2
    assert "private-topic" not in result.stdout + result.stderr
    assert "synthetic-bearer" not in result.stdout + result.stderr


def test_limits_cli_persists_without_login_or_network(tmp_path):
    env = {**os.environ, "KRONBOT_STATE_DIR": str(tmp_path / "state")}
    result = invoke("limits", "force", input="yes\n", env=env)
    assert result.returncode == 2
    assert "3 обновления расписания" not in result.stderr
    assert "60 изменяющих запросов в час" in result.stderr and "10 секунд" in result.stderr
    assert "\x1b" not in result.stderr
    assert "включён" not in result.stdout
    result = invoke("limits", "force", "--confirm-risk", env=env)
    assert result.returncode == 0
    assert "403/429" in result.stderr and "\x1b" not in result.stderr
    result = invoke("limits", "status", env=env)
    assert result.returncode == 0 and "включён" in result.stdout
    assert "60 изменяющих запросов в час" in result.stderr
    result = invoke("logout", env=env)
    assert result.returncode == 0 and "60 изменяющих запросов в час" in result.stderr
    result = invoke("limits", "normal", env=env)
    assert result.returncode == 0 and "60 изменяющих запросов в час" in result.stderr
    result = invoke("limits", "status", env=env)
    assert result.returncode == 0 and "Обычные" in result.stdout
    assert not result.stderr


@pytest.mark.parametrize(("answer", "expected"), [("", False), ("n", False), ("да", True)])
def test_limits_interactive_confirmation(monkeypatch, tmp_path, capsys, answer, expected):
    from kronbot import cli

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda: answer)
    with StateStore(tmp_path / "state") as store:
        assert cli._limits_command(parser().parse_args(["limits", "force"]), store) == 0
        assert store.data["force_limits"] is expected
    output = capsys.readouterr()
    assert "\x1b[31m" in output.err and "10 секунд" in output.err
    assert "Включить форсированный режим?" not in output.out


@pytest.mark.parametrize(("action", "initial"), [("force", False), ("normal", True)])
def test_limits_save_failure_restores_previous_value(monkeypatch, tmp_path, action, initial):
    from kronbot import cli
    from kronbot.state import StateError

    with StateStore(tmp_path / "state") as store:
        store.data["force_limits"] = initial
        store.save()
        def fail_save():
            raise StateError("Ошибка сохранения")
        monkeypatch.setattr(store, "save", fail_save)
        argv = ["limits", action] + (["--confirm-risk"] if action == "force" else [])
        with pytest.raises(StateError):
            cli._limits_command(parser().parse_args(argv), store)
        assert store.data["force_limits"] is initial
    with StateStore(tmp_path / "state") as store:
        assert store.data["force_limits"] is initial


@pytest.mark.parametrize(("forced", "limited", "opening", "expected"), [
    (False, False, False, 20.0), (False, False, True, 20.0),
    (False, True, True, 20.0), (True, False, False, 10.0),
    (True, True, True, 10.0),
])
async def test_watch_uses_selected_interval(monkeypatch, tmp_path, forced, limited, opening, expected):
    from kronbot import cli
    from kronbot.sport import LocalLimit
    from types import SimpleNamespace

    calls = []
    cancel = asyncio.Event()
    class FakeAgent:
        def __init__(self, *args, **kwargs):
            self.confirmed_ids = set()

        def queue(self):
            return [{"lesson_id": 1, "status": "waiting"}]

        async def check(self, **kwargs):
            if limited:
                raise LocalLimit(1900000300, scope="write")

    async def wait_for(awaitable, timeout):
        awaitable.close()
        calls.append(("wait", timeout))
        cancel.set()

    monkeypatch.setattr(cli, "Agent", FakeAgent)
    monkeypatch.setattr(cli, "opening_window", lambda store, now: opening)
    monkeypatch.setattr(cli.asyncio, "wait_for", wait_for)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access",
                                 "access_expires_at": 2000000000, "refresh_token": None,
                                 "refresh_expires_at": None}
        store.data["force_limits"] = forced
        sport = SimpleNamespace(opening_window_active=False)
        assert await execute(parser().parse_args(["watch"]), store, sport, cancel=cancel,
                             now=lambda: 1900000000) == 0
    assert calls == [("wait", expected)]
    assert not sport.opening_window_active


async def test_watch_continues_reading_with_write_limit(monkeypatch, tmp_path):
    clock = [1900000000]
    stamp = datetime.fromtimestamp(clock[0] + 86400, timezone.utc).isoformat()
    cancel = asyncio.Event()
    calls, waits = [], []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/sign/schedule"):
            if sum(path.endswith("/sign/schedule") for _, path in calls) == 2:
                cancel.set()
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [{
                "id": 1, "date": stamp, "section_name": "Секция", "room_name": "Зал",
                "section_level": 1, "type_id": 2, "limit": 1, "available": 1, "signed": False,
                "can_sign_in": {"can_sign_in": True},
            }]}]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        return httpx.Response(200, json={"error_code": 0, "result": {
            "free_attempts": 1, "can_sign_in": True
        }})

    async def wait_for(awaitable, timeout):
        awaitable.close()
        waits.append(timeout)
        clock[0] += timeout

    monkeypatch.setattr("kronbot.cli.asyncio.wait_for", wait_for)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access",
                                 "access_expires_at": clock[0] + 10000, "refresh_token": None,
                                 "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция",
                                          "starts_at": stamp, "status": "waiting",
                                          "refusal_code": None}]
        store.data["sport_write_times"] = [clock[0]] * 60
        store.save()
        client = SportClient(store, now=lambda: clock[0], transport=httpx.MockTransport(handler))
        assert await execute(parser().parse_args(["watch"]), store, client, cancel=cancel,
                             now=lambda: clock[0]) == 0
        await client.close()
        assert store.data["queues"]["owner"][0]["status"] == "waiting"
    assert waits == [20]
    assert sum(path.endswith("/sign/schedule") for _, path in calls) == 2
    assert all(method != "POST" for method, _ in calls)


@pytest.mark.parametrize("start_before_midnight", [True, False])
async def test_watch_opening_window_and_midnight_wakeup(monkeypatch, tmp_path, capsys, start_before_midnight):
    from types import SimpleNamespace
    from kronbot import cli

    midnight = datetime(2030, 12, 11, tzinfo=timezone(timedelta(hours=3))).timestamp()
    clock = [midnight - 30 if start_before_midnight else midnight + 3600]
    cancel = asyncio.Event()
    cycles, waits = [], []
    sport = SimpleNamespace(opening_window_active=False)
    class FakeAgent:
        def __init__(self, *args, **kwargs):
            self.confirmed_ids = set()
        def queue(self):
            return [{"lesson_id": 1, "status": "waiting"}]
        async def check(self, **kwargs):
            cycles.append((clock[0], sport.opening_window_active))
            if len(cycles) == 3:
                cancel.set()
    async def wait_for(awaitable, timeout):
        awaitable.close()
        waits.append(timeout)
        clock[0] += timeout
    def window(store, now):
        return now >= midnight
    monkeypatch.setattr(cli, "Agent", FakeAgent)
    monkeypatch.setattr(cli, "opening_window", window)
    monkeypatch.setattr(cli.asyncio, "wait_for", wait_for)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access",
                                 "access_expires_at": midnight + 10000, "refresh_token": None,
                                 "refresh_expires_at": None}
        assert await execute(parser().parse_args(["watch"]), store, sport, cancel=cancel,
                             now=lambda: clock[0]) == 0
    if start_before_midnight:
        assert cycles == [(midnight - 30, False), (midnight, True), (midnight + 20, True)]
        assert waits == [30, 20]
    else:
        assert [active for _, active in cycles] == [True, True, True]
        assert waits == [20, 20]
    assert not sport.opening_window_active
    assert "локальный лимит" not in capsys.readouterr().err


async def test_watch_opening_window_expires_and_is_not_reopened(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from kronbot import cli

    clock = [1900000000]
    cancel = asyncio.Event()
    sport = SimpleNamespace(opening_window_active=False)
    cycles, waits = [], []
    class FakeAgent:
        def __init__(self, *args, **kwargs):
            self.confirmed_ids = set()
        def queue(self):
            return store.data["queues"]["owner"]
        async def check(self, **kwargs):
            cycles.append(sport.opening_window_active)
            if len(cycles) == 17:
                cancel.set()
    async def wait_for(awaitable, timeout):
        awaitable.close()
        waits.append(timeout)
        clock[0] += timeout
    monkeypatch.setattr(cli, "Agent", FakeAgent)
    monkeypatch.setattr(cli.asyncio, "wait_for", wait_for)
    with StateStore(tmp_path / "state") as store:
        store.data["session"] = {"sub": "owner", "access_token": "access",
                                 "access_expires_at": 2000000000, "refresh_token": None,
                                 "refresh_expires_at": None}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "status": "waiting",
                                          "section_name": "Бег", "starts_at": "2031-01-01T00:00:00+03:00",
                                          "refusal_code": None}]
        assert await execute(parser().parse_args(["watch"]), store, sport, cancel=cancel,
                             now=lambda: clock[0]) == 0
    assert cycles == [True] * 15 + [False, False]
    assert waits == [20] * 16
