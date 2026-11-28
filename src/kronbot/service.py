"""Фоновая обработка локальной очереди с коротким удержанием блокировки."""

import asyncio
import hashlib
import os
import signal
import tempfile
from contextlib import contextmanager
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
import portalocker


from .agent import MSK, Agent, auto_delay, opening_wait, opening_window
from .auth import AuthError, LoginRequired, Restricted
from .sport import LocalLimit, NetworkBlocked, SportClient, SportError
from .state import StateError, StateLocked, StateStore, _check_path

_UPDATE_INTERVAL = 5.0


def _installation_snapshot(executable: Path) -> bytes | None:
    """Fingerprint the executable and installed Python sources, or an incomplete install."""
    try:
        package = Path(__file__).parent
        sources = sorted(package.rglob("*.py"))
        if not sources or not executable.is_file():
            return None
        digest = hashlib.sha256()
        for path in [executable, *sources]:
            digest.update(os.fsencode(str(path.relative_to(package)) if path != executable else "<executable>"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        return digest.digest()
    except (OSError, ValueError):
        return None


def installed_service_version(executable: Path) -> str | None:
    """Identify this process's installed sources and the service executable."""
    snapshot = _installation_snapshot(executable)
    return snapshot.hex() if snapshot is not None else None


def running_service_version(directory: Path) -> str | None:
    """Return a published version only while its publisher holds the marker lock."""
    lock_path = directory / "service-version.lock"
    marker = directory / "service-version"
    try:
        _check_path(directory, True)
        _check_path(lock_path, False)
        with lock_path.open("r+b") as lock:
            try:
                portalocker.lock(lock, portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING)
            except portalocker.exceptions.LockException:
                _check_path(marker, False)
                version = marker.read_text(encoding="ascii")
                return version if len(version) == 64 and all(c in "0123456789abcdef" for c in version) else None
            else:
                portalocker.unlock(lock)
    except (OSError, ValueError, UnicodeError):
        pass
    return None


@contextmanager
def _published_version(directory: Path, version: str | None):
    """Publish without touching state.json; the separate lock identifies a live publisher."""
    if version is None:
        yield
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_path(directory, True)
    lock_path = directory / "service-version.lock"
    if lock_path.exists() or lock_path.is_symlink():
        _check_path(lock_path, False)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a+b") as lock:
        _check_path(lock_path, False)
        portalocker.lock(lock, portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING)
        marker = directory / "service-version"
        temp = None
        try:
            fd, temp = tempfile.mkstemp(prefix=".service-version-", dir=directory)
            with os.fdopen(fd, "w", encoding="ascii") as file:
                file.write(version)
            os.replace(temp, marker)
            temp = None
            yield
        finally:
            if temp is not None:
                os.unlink(temp)
            try:
                marker.unlink()
            except FileNotFoundError:
                pass
            portalocker.unlock(lock)


class _InstallationMonitor:
    """Wait for a complete, stable replacement before handing control to it."""

    def __init__(self, executable: Path, directory: Path):
        self.executable = executable
        self.directory = directory
        self.original = _installation_snapshot(executable)
        self.pending = None
        self.reported_error = False
        self.restart_queued = False
        self.should_stop = lambda: False

    def poll(self) -> bool:
        current = _installation_snapshot(self.executable)
        if current is None:
            self.pending = None
            if not self.reported_error:
                print("Файлы службы временно недоступны; ожидаем завершения обновления.",
                      file=sys.stderr, flush=True)
                self.reported_error = True
            return True
        if self.original is not None and current == self.original:
            self.pending = None
            return False
        if current != self.pending:
            self.pending = current
            return True
        if self.should_stop():
            return True
        if sys.platform == "win32":
            from . import _service_windows
            try:
                _service_windows.queue_restart(self.executable, self.directory)
            except RuntimeError:
                if not self.reported_error:
                    print("Не удалось запланировать перезапуск службы; повторяем попытку.",
                          file=sys.stderr, flush=True)
                    self.reported_error = True
            else:
                self.restart_queued = True
            return True
        try:
            os.execv(str(self.executable), [
                str(self.executable), "service", "run", "--state-dir", str(self.directory)
            ])
        except OSError:
            if not self.reported_error:
                print("Не удалось перезапустить обновлённую службу; повторяем попытку.",
                      file=sys.stderr, flush=True)
                self.reported_error = True
        return True


class BackgroundRunner:
    """Одна проверка за раз; между проверками хранилище доступно CLI и TUI."""

    def __init__(self, directory: Path, *, now=time.time, monotonic=time.monotonic,
                 client_factory: Callable = SportClient, save_retry_delay: float = 5.0,
                 installation_monitor: _InstallationMonitor | None = None):
        self.directory = directory
        self.now = now
        self.monotonic = monotonic
        self.client_factory = client_factory
        self.save_retry_delay = save_retry_delay
        self.installation_monitor = installation_monitor
        self.cancel = asyncio.Event()
        if installation_monitor is not None:
            installation_monitor.should_stop = self.cancel.is_set
        self.active_client = None
        self.active_agent = None
        self.next_check = 0.0
        self.last_finished = None
        self.last_finished_wall = None
        self.scheduled_forced = None
        self.seen_uncertain: set[tuple[str, int]] = set()

    def stop(self):
        self.cancel.set()
        if self.active_agent is not None:
            self.active_agent.booking_enabled = False
        if self.active_client is not None:
            self.active_client.stopped = True

    async def cycle(self) -> float:
        """Вернуть задержку до следующей локальной проверки, не удерживая lock."""
        if self.cancel.is_set():
            return 0
        # Read settings under the short-lived lock on every cycle.
        try:
            with StateStore(self.directory) as store:
                now = self.now()
                forced = store.data["force_limits"]
                session = store.data["session"]
                if store.data["background_paused"] or session is None:
                    return 5.0
                sub = session["sub"]
                queue = store.data["queues"].get(sub, [])
                waiting = [item for item in queue if item["status"] == "waiting"]
                for item in waiting:
                    self.seen_uncertain.discard((sub, item["lesson_id"]))
                today = datetime.fromtimestamp(self.now(), MSK).date()
                uncertain = [item for item in queue if item["status"] == "uncertain"
                             and (today - datetime.fromisoformat(item["starts_at"]).astimezone(MSK).date()).days <= 7
                             and (sub, item["lesson_id"]) not in self.seen_uncertain]
                if not waiting and not uncertain:
                    return 5.0
                blocked_until = max(store.data["blocked_until"].values(), default=0)
                if blocked_until > now:
                    store.data["background_paused"] = True
                    store.save()
                    print(f"Фоновая запись приостановлена: {NetworkBlocked(blocked_until)}",
                          file=sys.stderr, flush=True)
                    return 5.0
                if waiting and self.next_check == 0 and not forced:
                    delay = opening_wait(now)
                    if delay:
                        return min(5.0, delay)
                opening = opening_window(store, now) if waiting else False
                if self.last_finished is not None and forced != self.scheduled_forced:
                    minimum = 10.0 if forced else 20.0
                    interval = auto_delay(self.last_finished_wall, minimum, forced=forced)
                    self.next_check = self.last_finished + interval
                    self.scheduled_forced = forced
                remaining = self.next_check - self.monotonic()
                if remaining > 0:
                    # Просыпаемся регулярно для смены настроек и обновления службы,
                    # но полночь не отменяет уже назначенный интервал или лимит.
                    return min(5.0, remaining)
                if self.cancel.is_set():
                    return 0
                client = self.client_factory(store, now=self.now)
                client.opening_window_active = opening
                agent = Agent(store, client, now=self.now, monotonic=self.monotonic)
                self.active_client, self.active_agent = client, agent
                delay = 10.0 if forced else 20.0
                try:
                    await agent.check(allow_booking=True)
                except StateError:
                    if client.pending_session is None:
                        raise
                    # A successful refresh invalidated the old token. Keep the new
                    # pair under lock and retry only persistence, never the exchange.
                    while not self.cancel.is_set():
                        try:
                            await asyncio.wait_for(self.cancel.wait(), timeout=self.save_retry_delay)
                        except TimeoutError:
                            pass
                        if self.cancel.is_set():
                            raise
                        try:
                            store.save()
                        except StateError:
                            continue
                        client.pending_session = None
                        break
                    else:
                        raise
                except (Restricted, NetworkBlocked) as exc:
                    store.data["background_paused"] = True
                    store.save()
                    print(f"Фоновая запись приостановлена: {exc}", file=sys.stderr, flush=True)
                except LocalLimit as exc:
                    print(str(exc), file=sys.stderr, flush=True)
                except LoginRequired:
                    print("Фоновая запись ожидает нового входа.", file=sys.stderr, flush=True)
                except (SportError, AuthError) as exc:
                    if not self.cancel.is_set():
                        print(str(exc), file=sys.stderr, flush=True)
                finally:
                    self.seen_uncertain.update((sub, item["lesson_id"]) for item in queue if item["status"] == "uncertain")
                    await client.close()
                    self.last_finished_wall = self.now()
                    self.last_finished = self.monotonic()
                    self.scheduled_forced = forced
                    delay = auto_delay(self.last_finished_wall, delay, forced=forced)
                    self.next_check = self.last_finished + delay
                    self.active_agent = None
                    self.active_client = None
                return min(5.0, delay)
        except StateLocked:
            return 2.0

    async def run(self) -> int:
        while not self.cancel.is_set():
            if self.installation_monitor is not None and self.installation_monitor.poll():
                if self.installation_monitor.restart_queued:
                    return 0
                try:
                    await asyncio.wait_for(self.cancel.wait(), timeout=_UPDATE_INTERVAL)
                except TimeoutError:
                    pass
                continue
            try:
                delay = await self.cycle()
            except StateError as exc:
                # Retrying with an old rotated refresh token would be unsafe.
                print(str(exc), file=sys.stderr, flush=True)
                return 1
            if self.cancel.is_set():
                break
            try:
                await asyncio.wait_for(self.cancel.wait(), timeout=min(delay, _UPDATE_INTERVAL))
            except TimeoutError:
                pass
        return 0


async def run_service(directory: Path) -> int:
    invoked = Path(sys.argv[0]).absolute()
    if invoked.name.lower() in ("kronbot", "kronbot.exe"):
        monitor = _InstallationMonitor(invoked, directory)
    else:
        monitor = None
        print("Автообновление службы недоступно: не найден исполняемый файл kronbot; "
              "после обновления перезапустите службу вручную.", file=sys.stderr, flush=True)
    runner = BackgroundRunner(directory, installation_monitor=monitor)
    previous = {}

    def handle(signum, frame):
        runner.stop()

    signals = [signal.SIGINT]
    if hasattr(signal, "SIGTERM"):
        signals.append(signal.SIGTERM)
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    try:
        for sig in signals:
            previous[sig] = signal.signal(sig, handle)
        version = monitor.original.hex() if monitor is not None and monitor.original is not None else None
        with _published_version(directory, version):
            return await runner.run()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
