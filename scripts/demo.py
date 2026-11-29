"""Локальный макет TUI для записи demo.tape; без учётной записи и сети."""

import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from textual.widgets import DataTable

import kronbot.tui as tui
from kronbot.agent import MSK
from kronbot.sport import Lesson, SportClient
from kronbot.state import StateStore


def main():
    now = datetime(2030, 3, 18, 12, tzinfo=MSK)
    lessons = []
    for index, (name, room, hour, places, kind) in enumerate((
        ("Плавание", "Бассейн", 18, 3, 2),
        ("Бадминтон", "Спортивный зал", 17, 2, 6),
        ("Йога", "Зал 2", 19, 0, 7),
    ), start=1):
        start = (now + timedelta(days=index)).replace(hour=hour, minute=0)
        lessons.append(Lesson(
            500000 + index, name, room, start, 1, kind, places, False, False, True,
            section_id=index, lesson_level=1, building_id=1, room_id=index,
            time_slot_id=index, teacher_isu=1000 + index,
            ends_at=start + timedelta(hours=1), capacity=20,
        ))

    booking_start = (now + timedelta(days=5)).replace(hour=18)
    booking = {
        "id": 500004, "date": booking_start.isoformat(),
        "section_name": "Волейбол", "room_name": "Зал 1", "section_level": 1,
    }
    booked = True

    def handle(request):
        nonlocal booked
        if request.method == "GET" and request.url.path.endswith("/personal/calendar"):
            return httpx.Response(200, json={"error_code": 0, "result": [
                {"lessons": [booking] if booked else []}
            ]})
        if request.method == "DELETE" and request.url.path.endswith("/sign/schedule/lessons"):
            booked = False
            return httpx.Response(200, json={"error_code": 0, "result": [booking["id"]]})
        return httpx.Response(503)

    with tempfile.TemporaryDirectory(prefix="kronbot-demo-") as directory:
        with StateStore(Path(directory) / "state") as store:
            store.data["session"] = {
                "sub": "demo", "isu": "123456", "access_token": "demo",
                "access_expires_at": int((now + timedelta(days=1)).timestamp()),
                "refresh_token": None, "refresh_expires_at": None,
            }
            transport = httpx.MockTransport(handle)
            sport = SportClient(store, now=now.timestamp, transport=transport)
            sport.sport_types = AsyncMock(return_value=[])
            sport.account_isu = AsyncMock(return_value=None)
            app = tui.KronbotApp(store, sport=sport, now=now.timestamp)

            async def refresh(*, allow_booking, only_lesson_id=None):
                app.agent.snapshot = lessons
                app.agent.last_check = now.timestamp()
                app.call_after_refresh(app.query_one("#schedule", DataTable).focus)

            async def no_update():
                return None

            app.agent.check = refresh
            app._check_update = no_update
            app.run()


if __name__ == "__main__":
    main()
