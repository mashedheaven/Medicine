"""Notification channels. All are opt-in and configured with environment variables.

* ntfy      — push to phones; self-host ntfy on the Pi to keep everything local.
* webhook   — JSON POST, e.g. a Home Assistant webhook automation (local).
* telegram  — Telegram bot (uses the internet).
* email     — SMTP (uses your mail provider).
"""

from __future__ import annotations

import re
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import urlsplit

import httpx

from ..config import Settings


def configured_channels(settings: Settings) -> list[str]:
    channels = []
    if settings.ntfy_url:
        channels.append("ntfy")
    if settings.webhook_url:
        channels.append("webhook")
    if settings.telegram_bot_token and settings.telegram_chat_id:
        channels.append("telegram")
    if settings.smtp_host and settings.smtp_to:
        channels.append("email")
    if settings.apprise_urls and _have_apprise():
        channels.append("apprise")
    return channels


def _have_apprise() -> bool:
    try:
        import apprise  # noqa: F401
    except Exception:
        return False
    return True


def _apprise_urls(settings: Settings) -> list[str]:
    return [u for u in re.split(r"[\s,]+", settings.apprise_urls.strip()) if u]


def _apprise(settings: Settings, subject: str, text: str, payload: dict) -> None:
    import apprise

    notifier = apprise.Apprise()
    for url in _apprise_urls(settings):
        notifier.add(url)
    if not notifier.notify(title=subject, body=text):
        raise RuntimeError("Apprise couldn't deliver to one or more of the configured services")


def _ntfy(settings: Settings, subject: str, text: str, payload: dict) -> None:
    parts = urlsplit(settings.ntfy_url)
    topic = parts.path.rstrip("/").rsplit("/", 1)[-1]
    prefix = parts.path.rstrip("/")[: -len(topic)].rstrip("/")
    server = f"{parts.scheme}://{parts.netloc}{prefix}"
    headers = {"Authorization": f"Bearer {settings.ntfy_token}"} if settings.ntfy_token else {}
    body = {"topic": topic, "title": subject, "message": text, "tags": ["pill"], "click": settings.base_url}
    httpx.post(server, json=body, headers=headers, timeout=15).raise_for_status()


def _webhook(settings: Settings, subject: str, text: str, payload: dict) -> None:
    httpx.post(settings.webhook_url, json={"title": subject, "message": text, **payload}, timeout=15).raise_for_status()


def _telegram(settings: Settings, subject: str, text: str, payload: dict) -> None:
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    message = f"{subject}\n\n{text}"[:4000]
    resp = httpx.post(url, json={"chat_id": settings.telegram_chat_id, "text": message,
                                 "disable_web_page_preview": True}, timeout=15)
    resp.raise_for_status()


def _email(settings: Settings, subject: str, text: str, payload: dict) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from or settings.smtp_user
    msg["To"] = settings.smtp_to
    msg.set_content(text)
    context = ssl.create_default_context()
    if settings.smtp_security == "ssl":
        smtp = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port or 465, timeout=20, context=context)
    else:
        smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port or 587, timeout=20)
        if settings.smtp_security == "starttls":
            smtp.starttls(context=context)
    try:
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)
    finally:
        smtp.quit()


SENDERS = {"ntfy": _ntfy, "webhook": _webhook, "telegram": _telegram, "email": _email, "apprise": _apprise}


def send_all(settings: Settings, subject: str, text: str, payload: dict | None = None) -> dict[str, str]:
    results: dict[str, str] = {}
    for channel in configured_channels(settings):
        try:
            SENDERS[channel](settings, subject, text, payload or {})
            results[channel] = "ok"
        except Exception as exc:  # report per channel; one failure shouldn't block others
            message = str(exc)
            # Error messages can echo request URLs (the Telegram URL contains the bot token).
            for secret in (settings.telegram_bot_token, settings.ntfy_token, settings.smtp_password,
                           *_apprise_urls(settings)):
                if secret:
                    message = message.replace(secret, "***")
            results[channel] = f"error: {message[:300]}"
    return results
