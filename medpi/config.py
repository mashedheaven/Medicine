"""Deployment configuration.

Everything here comes from environment variables (prefix ``MEDPI_``), optionally
loaded from a ``.env`` file. Household preferences that people change from the
web UI (warning window, digest schedule, ...) live in the database instead — see
``medpi.services.prefs``.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def load_dotenv(path: Path) -> None:
    """Load ``KEY=VALUE`` lines from *path* without overriding real env vars."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _get(name: str, default: str = "") -> str:
    return os.environ.get(f"MEDPI_{name}", default).strip()


def _get_int(name: str, default: int) -> int:
    raw = _get(name)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _get_bool(name: str, default: bool) -> bool:
    raw = _get(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path("data"))
    host: str = "0.0.0.0"
    port: int = 8000
    base_url: str = "http://medpi.local"

    # Optional household access code. Empty = open to everyone on the LAN.
    access_code: str = ""
    secret_key: str = ""

    # OCR
    ocr_engine: str = "auto"  # auto | rapidocr | tesseract | none
    ocr_try_rotations: bool = True
    ocr_workers: int = 1
    tesseract_cmd: str = "tesseract"
    tesseract_lang: str = "eng"
    max_upload_mb: int = 20
    # Blur patient names / NRIC numbers found on dispensing labels in stored photos.
    redact: bool = True

    # Optional vision-language model on another machine (e.g. Ollama on a Mac), used only
    # when someone taps "Ask the Mac" for a hard photo. Transcribes text; never decides dates.
    vlm_url: str = ""
    vlm_model: str = "qwen2.5vl:7b"
    vlm_timeout: int = 25

    # Background jobs
    scheduler: bool = True
    backup_time: str = "03:30"
    backup_keep: int = 14

    # Notification channels (all optional, all opt-in)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    ntfy_url: str = ""
    ntfy_token: str = ""
    webhook_url: str = ""
    apprise_urls: str = ""  # space/comma separated Apprise URLs (tgram://, mailto://, ntfy://, ...)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_to: str = ""
    smtp_security: str = "starttls"  # starttls | ssl | none

    @property
    def db_path(self) -> Path:
        return self.data_dir / "medpi.db"

    @property
    def photos_dir(self) -> Path:
        return self.data_dir / "photos"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.photos_dir, self.backups_dir):
            d.mkdir(parents=True, exist_ok=True)

    def resolve_secret_key(self) -> str:
        """Use MEDPI_SECRET_KEY, else a random key persisted in the data dir."""
        if self.secret_key:
            return self.secret_key
        key_file = self.data_dir / ".secret_key"
        if key_file.is_file():
            self.secret_key = key_file.read_text().strip()
        if not self.secret_key:
            self.ensure_dirs()
            self.secret_key = secrets.token_urlsafe(48)
            key_file.write_text(self.secret_key)
            try:
                key_file.chmod(0o600)
            except OSError:
                pass
        return self.secret_key

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "Settings":
        if env_file is not None:
            load_dotenv(env_file)
        else:
            load_dotenv(Path(".env"))
        data_dir = Path(_get("DATA_DIR", "data")).expanduser()
        load_dotenv(data_dir / "medpi.env")
        return cls(
            data_dir=data_dir,
            host=_get("HOST", "0.0.0.0"),
            port=_get_int("PORT", 8000),
            base_url=_get("BASE_URL", "http://medpi.local").rstrip("/"),
            access_code=_get("ACCESS_CODE"),
            secret_key=_get("SECRET_KEY"),
            ocr_engine=_get("OCR_ENGINE", "auto").lower(),
            ocr_try_rotations=_get_bool("OCR_TRY_ROTATIONS", True),
            ocr_workers=max(1, _get_int("OCR_WORKERS", 1)),
            tesseract_cmd=_get("TESSERACT_CMD", "tesseract"),
            tesseract_lang=_get("TESSERACT_LANG", "eng"),
            max_upload_mb=_get_int("MAX_UPLOAD_MB", 20),
            redact=_get_bool("REDACT", True),
            vlm_url=_get("VLM_URL").rstrip("/"),
            vlm_model=_get("VLM_MODEL", "qwen2.5vl:7b"),
            vlm_timeout=_get_int("VLM_TIMEOUT", 25),
            scheduler=_get_bool("SCHEDULER", True),
            backup_time=_get("BACKUP_TIME", "03:30"),
            backup_keep=_get_int("BACKUP_KEEP", 14),
            telegram_bot_token=_get("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_get("TELEGRAM_CHAT_ID"),
            ntfy_url=_get("NTFY_URL"),
            ntfy_token=_get("NTFY_TOKEN"),
            webhook_url=_get("WEBHOOK_URL"),
            apprise_urls=_get("APPRISE_URLS"),
            smtp_host=_get("SMTP_HOST"),
            smtp_port=_get_int("SMTP_PORT", 587),
            smtp_user=_get("SMTP_USER"),
            smtp_password=_get("SMTP_PASSWORD"),
            smtp_from=_get("SMTP_FROM"),
            smtp_to=_get("SMTP_TO"),
            smtp_security=_get("SMTP_SECURITY", "starttls").lower(),
        )
