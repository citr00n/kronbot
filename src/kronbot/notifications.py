"""Безопасная доставка коротких уведомлений ntfy."""

import asyncio
import hashlib
import json
from urllib.parse import urlsplit

import httpx


def validate_url(url: str) -> str:
    """Проверить HTTPS-адрес топика, не раскрывая его при ошибке."""
    try:
        if not isinstance(url, str) or not url or url != url.strip():
            raise ValueError()
        if any(ord(char) <= 32 or ord(char) == 127 for char in url) or "?" in url or "#" in url:
            raise ValueError()
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or not parsed.path.strip("/")
                or "\\" in url or parsed.port == 0):
            raise ValueError()
        # HTTPX applies the same host/port parsing before opening a connection.
        httpx.URL(url)
    except (ValueError, TypeError, httpx.InvalidURL):
        raise ValueError("Нужен корректный HTTPS URL топика ntfy.") from None
    return url


async def send(store, message: str, *, transport=None) -> None:
    """Уведомления не должны менять исход записи или раскрывать ошибки HTTP."""
    config = store.data.get("ntfy")
    if not config:
        return
    try:
        url = validate_url(config["url"])
        headers = {"Authorization": "Bearer " + config["token"]} if config.get("token") else {}
        async with asyncio.timeout(5):
            async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                         timeout=5.0) as client:
                await client.post(url, content=message.encode("utf-8"), headers=headers)
    except Exception:
        # Исключения HTTPX могут содержать секретный URL и никогда не выводятся.
        pass


async def error(store, events, *, transport=None) -> None:
    """Сохранить набор ошибок до отправки и снять дедупликацию при восстановлении."""
    config = store.data.get("ntfy")
    if not config:
        return
    previous = config.get("last_error")
    try:
        old = set(json.loads(previous)) if previous and previous.startswith("[") else ({previous} if previous else set())
    except (ValueError, TypeError):
        old = set()
    keyed = {}
    for kind, section in events:
        key = kind if section is None else kind + ":" + hashlib.sha256(section.encode("utf-8")).hexdigest()
        keyed[key] = (kind, section)
    current = sorted(keyed)
    value = json.dumps(current, ensure_ascii=True) if current else None
    if previous == value:
        return
    config["last_error"] = value
    try:
        store.save()
    except Exception:
        config["last_error"] = previous
        return
    for key, (kind, section) in keyed.items():
        if key not in old:
            if kind in {"forecast_ambiguous", "forecast_incomplete"}:
                message = f"kronbot: прогноз секции «{section}» неоднозначен или неполон"
            elif section is not None:
                message = f"kronbot: ошибка или неопределённый результат записи секции «{section}»"
            else:
                message = "kronbot: ошибка проверки или записи"
            await send(store, message + ". Проверьте состояние приложения.", transport=transport)
