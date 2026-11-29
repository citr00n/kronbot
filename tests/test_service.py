import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from kronbot.service import BackgroundRunner
from kronbot.sport import SportClient
from kronbot.state import StateStore


def session(now):
    return {"sub": "owner", "access_token": "access", "access_expires_at": int(now + 10000),
            "refresh_token": None, "refresh_expires_at": None}


def lesson(ident, stamp, available):
    return {"id": ident, "date": stamp, "section_name": "Секция", "room_name": "Зал", "section_level": 1,
            "type_id": 2, "available": available, "limit": 1, "signed": False, "can_sign_in": {"can_sign_in": True}}


async def test_service_releases_lock_and_books_new_queue_items(tmp_path):
    clock = {"wall": 1900000000, "mono": 100, "places": 0}
    stamp = datetime.fromtimestamp(clock["wall"] + 86400, timezone.utc).isoformat()
    posts, calls = [], []
    def handler(request):
        calls.append(request.url.path)
        if request.method == "POST":
            posts.append(request.content)
            return httpx.Response(200, json={"error_code": 0, "result": [1]})
        if request.url.path.endswith("/sign/schedule"):
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [lesson(1, stamp, clock["places"])]}]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        return httpx.Response(200, json={"error_code": 0, "result": {"free_attempts": 1, "can_sign_in": True}})
    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["session"] = session(clock["wall"])
        from kronbot.agent import MSK
        store.data["opening_window"] = {
            "day": datetime.fromtimestamp(clock["wall"], MSK).date().isoformat(),
            "until": clock["wall"] - 1,
        }
        store.save()
    runner = BackgroundRunner(directory, now=lambda: clock["wall"], monotonic=lambda: clock["mono"],
                              client_factory=lambda store, now: SportClient(store, now=now, transport=httpx.MockTransport(handler)))
    await runner.cycle()
    assert not calls
    with StateStore(directory) as store:
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция", "starts_at": stamp, "status": "waiting", "refusal_code": None}]
        store.save()
    await runner.cycle()
    assert not posts and len(calls) == 1
    clock["places"] = 1
    await runner.cycle()
    assert len(calls) == 1
    clock["wall"] += 121
    clock["mono"] += 121
    await runner.cycle()
    assert posts == [b"[1]"]
    with StateStore(directory) as store:
        assert store.data["queues"]["owner"] == []
    clock["wall"] += 121
    clock["mono"] += 121
    before = len(calls)
    await runner.cycle()
    assert len(calls) == before


async def test_write_limit_does_not_stop_schedule_refresh(tmp_path):
    clock = {"wall": 1900000000, "mono": 100.0}
    stamp = datetime.fromtimestamp(clock["wall"] + 86400, timezone.utc).isoformat()
    calls = []

    def handler(request):
        calls.append((clock["wall"], request.method, request.url.path))
        if request.url.path.endswith("/sign/schedule"):
            return httpx.Response(200, json={"error_code": 0, "result": [
                {"lessons": [lesson(1, stamp, 1)]}
            ]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        return httpx.Response(200, json={"error_code": 0, "result": {
            "free_attempts": 1, "can_sign_in": True
        }})

    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["session"] = session(clock["wall"])
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция",
                                          "starts_at": stamp, "status": "waiting",
                                          "refusal_code": None}]
        store.data["sport_write_times"] = [clock["wall"]] * 60
        store.save()
    runner = BackgroundRunner(directory, now=lambda: clock["wall"],
                              monotonic=lambda: clock["mono"],
                              client_factory=lambda store, now: SportClient(
                                  store, now=now, transport=httpx.MockTransport(handler)))
    await runner.cycle()
    assert runner.next_check == clock["mono"] + 20
    clock["wall"] += 20
    clock["mono"] += 20
    await runner.cycle()
    assert [method for _, method, path in calls if path.endswith("/sign/schedule")] == ["GET", "GET"]
    assert all(method != "POST" for _, method, _ in calls)
    with StateStore(directory) as store:
        assert store.data["queues"]["owner"][0]["status"] == "waiting"


async def test_restriction_pauses_across_service_restart(tmp_path):
    now = 1900000000
    stamp = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "300"})
    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["session"] = session(now)
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция", "starts_at": stamp, "status": "waiting", "refusal_code": None}]
        store.save()
    def make(current):
        return BackgroundRunner(directory, now=lambda: current, client_factory=lambda store, now: SportClient(store, now=now, transport=httpx.MockTransport(handler)))
    await make(now).cycle()
    with StateStore(directory) as store:
        assert store.data["background_paused"] is True
        assert store.data["blocked_until"]["my.itmo.ru"] == now + 300
    await make(now + 301).cycle()
    assert len(calls) == 1


async def test_stop_before_post_prevents_booking(tmp_path):
    now = 1900000000
    stamp = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    reached, release = asyncio.Event(), asyncio.Event()
    posts = []
    async def handler(request):
        if request.method == "POST":
            posts.append(request)
            return httpx.Response(200, json={"error_code": 0, "result": [1]})
        if request.url.path.endswith("/sign/schedule"):
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [lesson(1, stamp, 1)]}]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        reached.set()
        await release.wait()
        return httpx.Response(200, json={"error_code": 0, "result": {"free_attempts": 1, "can_sign_in": True}})
    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["session"] = session(now)
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция", "starts_at": stamp, "status": "waiting", "refusal_code": None}]
        store.save()
    runner = BackgroundRunner(directory, now=lambda: now, client_factory=lambda store, now: SportClient(store, now=now, transport=httpx.MockTransport(handler)))
    task = asyncio.create_task(runner.cycle())
    await reached.wait()
    runner.stop()
    release.set()
    await task
    with StateStore(directory) as store:
        assert store.data["queues"]["owner"][0]["status"] == "waiting"
    assert not posts


async def test_rotated_tokens_are_kept_until_saved(tmp_path, monkeypatch):
    from kronbot.state import StateError
    now = 1900000000
    stamp = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["session"] = {"sub": "owner", "access_token": "old", "access_expires_at": now + 1,
                                 "refresh_token": "old-refresh", "refresh_expires_at": now + 10000}
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция", "starts_at": stamp, "status": "waiting", "refusal_code": None}]
        store.save()
    refreshes, requests = [], []
    def auth_handler(request):
        refreshes.append(request)
        return httpx.Response(200, json={"access_token": "new", "refresh_token": "new-refresh", "expires_in": 1800, "refresh_expires_in": 3600})
    def sport_handler(request):
        requests.append(request)
        return httpx.Response(200, json={"error_code": 0, "result": []})
    real_save = StateStore.save
    failures = []
    def flaky_save(store):
        if store.data["session"] and store.data["session"]["access_token"] == "new" and not failures:
            failures.append(True)
            raise StateError("synthetic save failure")
        return real_save(store)
    monkeypatch.setattr(StateStore, "save", flaky_save)
    runner = BackgroundRunner(directory, now=lambda: now, save_retry_delay=0.01,
                              client_factory=lambda store, now: SportClient(store, now=now,
                                  transport=httpx.MockTransport(sport_handler),
                                  auth_transport=httpx.MockTransport(auth_handler)))
    await runner.cycle()
    assert len(refreshes) == 1 and not requests
    with StateStore(directory) as store:
        assert store.data["session"]["refresh_token"] == "new-refresh"


@pytest.mark.parametrize("remaining,expected", [(50, 20), (30, 30), (20, 20), (19, 20)])
async def test_service_reserves_midnight_without_shortening_interval(tmp_path, remaining, expected):
    from kronbot.agent import MSK

    midnight = datetime(2030, 1, 16, tzinfo=MSK).timestamp()
    clock = {"wall": midnight - remaining, "mono": 1000.0}
    start = datetime.fromtimestamp(midnight + 86400, timezone.utc).isoformat()
    calls = []

    def handler(request):
        calls.append((clock["wall"], request))
        return httpx.Response(200, json={"error_code": 0, "result": []})

    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["session"] = session(clock["wall"])
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция",
                                          "starts_at": start, "status": "waiting",
                                          "refusal_code": None}]
        store.data["opening_window"] = {
            "day": datetime.fromtimestamp(clock["wall"], MSK).date().isoformat(),
            "until": int(clock["wall"] - 1),
        }
        store.save()
    runner = BackgroundRunner(directory, now=lambda: clock["wall"], monotonic=lambda: clock["mono"],
                              client_factory=lambda store, now: SportClient(
                                  store, now=now, transport=httpx.MockTransport(handler)))
    runner.next_check = 1  # Предыдущий автоцикл уже завершён.
    await runner.cycle()
    assert len(calls) == 1
    assert runner.next_check == 1000 + expected
    elapsed = expected
    clock["wall"] += elapsed - 1
    clock["mono"] += elapsed - 1
    await runner.cycle()
    assert len(calls) == 1
    clock["wall"] += 1
    clock["mono"] += 1
    await runner.cycle()
    assert len(calls) == 2


def test_midnight_reservation_respects_local_limit():
    from kronbot.agent import MSK, auto_delay

    midnight = datetime(2030, 1, 16, tzinfo=MSK).timestamp()
    assert auto_delay(midnight - 150, 300) == 300
    assert auto_delay(midnight - 350, 300) == 300
    assert auto_delay(midnight - 30) == 30
    assert auto_delay(midnight - 19) == 20


async def test_first_cycle_with_new_queue_waits_for_opening(tmp_path):
    from kronbot.agent import MSK

    midnight = datetime(2030, 1, 16, tzinfo=MSK).timestamp()
    clock = {"wall": midnight - 5, "mono": 1000.0}
    start = datetime.fromtimestamp(midnight + 14 * 86400, timezone.utc).isoformat()
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"error_code": 0, "result": []})

    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["session"] = session(clock["wall"])
        store.save()
    runner = BackgroundRunner(directory, now=lambda: clock["wall"], monotonic=lambda: clock["mono"],
                              client_factory=lambda store, now: SportClient(
                                  store, now=now, transport=httpx.MockTransport(handler)))
    await runner.cycle()
    with StateStore(directory) as store:
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция",
                                          "starts_at": start, "status": "waiting",
                                          "refusal_code": None}]
        store.save()
    assert await runner.cycle() == 5
    assert not calls
    clock["wall"] += 5
    clock["mono"] += 5
    await runner.cycle()
    assert len(calls) == 1


def test_snapshot_notices_missing_and_replaced_executable(tmp_path):
    from kronbot.service import installed_service_version

    executable = tmp_path / "kronbot"
    assert installed_service_version(executable) is None
    executable.write_bytes(b"first")
    original = installed_service_version(executable)
    assert original is not None
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"second")
    replacement.replace(executable)
    assert installed_service_version(executable) != original
    executable.unlink()
    assert installed_service_version(executable) is None


def test_update_waits_for_stable_installation_and_retries(tmp_path, monkeypatch):
    from kronbot import service

    current = [b"old"]
    attempts = []
    monkeypatch.setattr(service, "_installation_snapshot", lambda _: current[0])
    monkeypatch.setattr(service.sys, "platform", "linux")

    def execute(path, args):
        attempts.append((path, args))
        raise OSError("synthetic failure")

    monkeypatch.setattr(service.os, "execv", execute)
    executable = tmp_path / "kronbot"
    monitor = service._InstallationMonitor(executable, tmp_path)
    assert not monitor.poll()
    current[0] = None
    assert monitor.poll()
    current[0] = b"new"
    assert monitor.poll()
    assert not attempts
    assert monitor.poll()
    assert attempts == [(str(executable), [str(executable), "service", "run", "--state-dir", str(tmp_path)])]
    assert monitor.poll()
    assert len(attempts) == 2


def test_windows_update_queues_through_scheduler(tmp_path, monkeypatch):
    from kronbot import service, _service_windows

    current = [b"old"]
    monkeypatch.setattr(service, "_installation_snapshot", lambda _: current[0])
    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(service.os, "execv", lambda *args: pytest.fail("unmanaged process"))
    queued = []
    monkeypatch.setattr(_service_windows, "queue_restart", lambda *args: queued.append(args))
    monitor = service._InstallationMonitor(tmp_path / "kronbot.exe", tmp_path)
    current[0] = b"new"
    assert monitor.poll()
    assert monitor.poll()
    assert monitor.restart_queued
    assert queued == [(tmp_path / "kronbot.exe", tmp_path)]


def test_windows_update_retries_failed_queue(tmp_path, monkeypatch):
    from kronbot import service, _service_windows

    current = [b"old"]
    attempts = []
    monkeypatch.setattr(service, "_installation_snapshot", lambda _: current[0])
    monkeypatch.setattr(service.sys, "platform", "win32")

    def queue(*args):
        attempts.append(args)
        if len(attempts) == 1:
            raise RuntimeError("temporary")

    monkeypatch.setattr(_service_windows, "queue_restart", queue)
    monitor = service._InstallationMonitor(tmp_path / "kronbot.exe", tmp_path)
    current[0] = b"new"
    assert monitor.poll()
    assert monitor.poll()
    assert not monitor.restart_queued
    assert monitor.poll()
    assert monitor.restart_queued
    assert len(attempts) == 2


def test_version_marker_is_valid_only_while_locked(tmp_path):
    from kronbot.service import _published_version, running_service_version

    directory = tmp_path / "state"
    version = "a" * 64
    assert running_service_version(directory) is None
    with _published_version(directory, version):
        assert running_service_version(directory) == version
    assert running_service_version(directory) is None
    (directory / "service-version").write_text(version, encoding="ascii")
    (directory / "service-version").chmod(0o600)
    assert running_service_version(directory) is None


async def test_update_handoff_waits_for_post_client_close_and_lock(tmp_path, monkeypatch):
    from kronbot import service

    now = 1900000000
    stamp = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
    directory = tmp_path / "state"
    with StateStore(directory) as store:
        store.data["session"] = session(now)
        store.data["force_limits"] = True
        store.data["queues"]["owner"] = [{"lesson_id": 1, "section_name": "Секция", "starts_at": stamp,
                                            "status": "waiting", "refusal_code": None}]
        store.save()
    reached, release = asyncio.Event(), asyncio.Event()
    closed = []
    current = [b"old"]

    async def handler(request):
        if request.method == "POST":
            reached.set()
            await release.wait()
            return httpx.Response(200, json={"error_code": 0, "result": [1]})
        if request.url.path.endswith("/sign/schedule"):
            return httpx.Response(200, json={"error_code": 0, "result": [{"lessons": [lesson(1, stamp, 1)]}]})
        if request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": []})
        return httpx.Response(200, json={"error_code": 0, "result": {"free_attempts": 1, "can_sign_in": True}})

    class Client(SportClient):
        async def close(self):
            await super().close()
            closed.append(True)

    class Replaced(Exception):
        pass

    def execute(path, args):
        assert closed == [True]
        with StateStore(directory) as store:
            assert store.data["queues"]["owner"] == []
        raise Replaced()

    monkeypatch.setattr(service, "_installation_snapshot", lambda _: current[0])
    monkeypatch.setattr(service, "_UPDATE_INTERVAL", 0.001)
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.os, "execv", execute)
    monitor = service._InstallationMonitor(tmp_path / "kronbot", directory)
    runner = BackgroundRunner(directory, now=lambda: now, installation_monitor=monitor,
                              client_factory=lambda store, now: Client(store, now=now, transport=httpx.MockTransport(handler)))
    task = asyncio.create_task(runner.run())
    await reached.wait()
    current[0] = b"new"
    assert not task.done()
    release.set()
    with pytest.raises(Replaced):
        await asyncio.wait_for(task, timeout=2)
