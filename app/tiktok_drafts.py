"""Borradores de carruseles en TikTok.

El bot entrega sus historias como un album en Telegram. Este modulo permite,
ademas, dejar una historia como **borrador** en la bandeja de una cuenta de
TikTok con la API oficial (Content Posting API, modo "Upload"):

- TikTok solo acepta fotos por direccion (``PULL_FROM_URL``), en JPEG o WebP y
  desde una direccion verificada como propia en el portal de desarrolladores.
  Por eso las fotos se copian a ``DATA_DIR/tiktok_media/<carpeta al azar>/`` y
  la web del bot las sirve en ``/tiktok/media/...`` (ver ``app/upload_site.py``).
- Nunca publica: ``post_mode`` es siempre ``MEDIA_UPLOAD``. La persona termina
  y publica el borrador desde la aplicacion de TikTok.
- El permiso de la cuenta se guarda en ``state/tiktok_drafts.json`` y se
  renueva solo. Ese archivo es un secreto: no se muestra ni se copia.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Iterator
from urllib.parse import urlencode, urlsplit

import requests
from PIL import Image, ImageOps

from app.config import Settings
from app.publication_limits import limit_publication_title

try:
    from filelock import FileLock
except ImportError:  # pragma: no cover - filelock figura en requirements.txt
    FileLock = None  # type: ignore[assignment]


LOGGER = logging.getLogger(__name__)

AUTHORIZE_URL = "https://www.tiktok.com/v2/auth/authorize/"
API_BASE_URL = "https://open.tiktokapis.com"
TOKEN_PATH = "/v2/oauth/token/"
USER_INFO_PATH = "/v2/user/info/"
PHOTO_INIT_PATH = "/v2/post/publish/content/init/"
STATUS_PATH = "/v2/post/publish/status/fetch/"
SCOPES = "user.info.basic,video.upload"

CALLBACK_PATH = "/tiktok/callback"
MEDIA_PATH = "/tiktok/media"

MAX_PHOTOS = 35
MAX_TITLE_UTF16 = 90
MAX_DESCRIPTION_UTF16 = 4000
MAX_PHOTO_WIDTH = 1080
MAX_PHOTO_HEIGHT = 1920
JPEG_QUALITY = 92

OAUTH_STATE_TTL_SECONDS = 15 * 60
ACCESS_TOKEN_MARGIN_SECONDS = 5 * 60
REQUEST_TIMEOUT_SECONDS = 30
STATUS_POLL_SECONDS = 5.0
STATUS_TIMEOUT_SECONDS = 150.0
MAX_REMEMBERED_SLOTS = 60

STATUS_IN_INBOX = "SEND_TO_USER_INBOX"
STATUS_PUBLISHED = "PUBLISH_COMPLETE"
STATUS_FAILED = "FAILED"
DELIVERED_STATUSES = {STATUS_IN_INBOX, STATUS_PUBLISHED}

_FOLDER_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_PHOTO_PATTERN = re.compile(r"^\d{2}\.jpg$")
_SIGNATURE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_PROCESS_LOCKS: dict[str, RLock] = {}

_ERROR_MESSAGES = {
    "spam_risk_too_many_pending_share": (
        "esa cuenta ya tiene el maximo de borradores sin publicar que TikTok "
        "admite en 24 horas (5). Publica o borra alguno"
    ),
    "url_ownership_unverified": (
        "TikTok no reconoce como tuya la direccion de las fotos. Hay que "
        "verificarla en \"URL properties\" del portal de desarrolladores"
    ),
    "access_token_invalid": (
        "el permiso de la cuenta ya no vale. Vuelve a conectarla con /tiktok"
    ),
    "scope_not_authorized": (
        "la cuenta se conecto sin el permiso para subir borradores. Vuelve a "
        "conectarla con /tiktok"
    ),
    "app_version_check_failed": (
        "la aplicacion de TikTok de esa cuenta es demasiado antigua para "
        "recibir carruseles. Actualizala"
    ),
    "spam_risk_user_banned_from_posting": (
        "TikTok tiene bloqueada la publicacion en esa cuenta"
    ),
    "spam_risk_too_many_posts": (
        "esa cuenta ha llegado al tope diario de envios que admite TikTok"
    ),
    "reached_active_user_cap": (
        "la aplicacion de TikTok ha llegado a su tope de cuentas activas por hoy"
    ),
    "rate_limit_exceeded": "TikTok pide esperar un momento antes de repetir",
    "photo_pull_failed": (
        "TikTok no pudo descargar las fotos desde la direccion publica del bot"
    ),
    "picture_size_check_failed": "TikTok rechazo el tamano de alguna foto",
    "file_format_check_failed": "TikTok rechazo el formato de alguna foto",
    "auth_removed": (
        "la cuenta retiro el permiso a la aplicacion. Vuelve a conectarla con /tiktok"
    ),
}


class TikTokDraftError(RuntimeError):
    """Un fallo explicable a la persona, con el codigo de TikTok si lo hay."""

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class DraftResult:
    publish_id: str
    status: str
    photos: int
    folder: str

    @property
    def delivered(self) -> bool:
        return self.status in DELIVERED_STATUSES

    @property
    def still_processing(self) -> bool:
        return self.status not in DELIVERED_STATUSES and self.status != STATUS_FAILED


def clip_utf16(text: str, limit: int) -> str:
    """TikTok cuenta los limites en unidades UTF-16 (un emoji cuenta dos)."""
    text = str(text or "").strip()
    used = 0
    kept: list[str] = []
    for character in text:
        units = 2 if ord(character) > 0xFFFF else 1
        if used + units > limit:
            break
        kept.append(character)
        used += units
    return "".join(kept).rstrip()


def _error_text(code: str, message: str = "") -> str:
    known = _ERROR_MESSAGES.get(code)
    if known:
        return known
    detail = f": {message}" if message else ""
    return f"TikTok respondio {code or 'un error'}{detail}"


def _process_lock(path: Path) -> RLock:
    return _PROCESS_LOCKS.setdefault(str(path), RLock())


class TikTokDraftStore:
    """Permiso de la cuenta y registro de envios, en un JSON con candado."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.path = state_dir / "tiktok_drafts.json"
        self._lock_path = state_dir / ".tiktok_drafts.lock"

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with _process_lock(self.path):
            if FileLock is None:
                yield
                return
            with FileLock(str(self._lock_path), timeout=30):
                yield

    def _read_unlocked(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        fd, tmp_name = tempfile.mkstemp(
            prefix=self.path.name + ".",
            dir=str(self.state_dir),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def read(self) -> dict[str, Any]:
        with self._exclusive():
            return self._read_unlocked()

    def update(self, mutate: Callable[[dict[str, Any]], Any]) -> Any:
        with self._exclusive():
            data = self._read_unlocked()
            outcome = mutate(data)
            self._write_unlocked(data)
            return outcome


class TikTokDrafts:
    def __init__(
        self,
        settings: Settings,
        *,
        http: Any = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.store = TikTokDraftStore(settings.state_dir)
        self.media_dir = settings.data_dir / "tiktok_media"
        self._http = http or requests
        self._clock = clock
        self._sleep = sleep

    # ------------------------------------------------------------------
    # Configuracion
    # ------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.settings.tiktok_drafts_enabled)

    @property
    def account_label(self) -> str:
        return self.settings.tiktok_account_label

    @property
    def public_base_url(self) -> str:
        return self.settings.tiktok_public_base_url.rstrip("/")

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_base_url}{CALLBACK_PATH}"

    @property
    def media_base_url(self) -> str:
        return f"{self.public_base_url}{MEDIA_PATH}/"

    def missing_configuration(self) -> list[str]:
        missing: list[str] = []
        if not self.enabled:
            missing.append("TIKTOK_DRAFTS_ENABLED=true")
        if not self.settings.tiktok_client_key:
            missing.append("TIKTOK_CLIENT_KEY")
        if not self.settings.tiktok_client_secret:
            missing.append("TIKTOK_CLIENT_SECRET")
        problem = self._public_base_url_problem()
        if problem:
            missing.append(problem)
        return missing

    def _public_base_url_problem(self) -> str:
        raw = self.public_base_url
        if not raw:
            return "TIKTOK_PUBLIC_BASE_URL (direccion https publica del bot)"
        parts = urlsplit(raw)
        host = parts.hostname or ""
        if parts.scheme != "https" or not host:
            return "TIKTOK_PUBLIC_BASE_URL debe empezar por https://"
        if parts.query or parts.fragment:
            return "TIKTOK_PUBLIC_BASE_URL no puede llevar ? ni #"
        if host.replace(".", "").isdigit() or ":" in host or "." not in host:
            return "TIKTOK_PUBLIC_BASE_URL debe usar un dominio, no una IP"
        return ""

    def signature_file(self) -> tuple[str, str] | None:
        """Archivo con el que TikTok verifica el prefijo ``/tiktok/media/``."""
        name = self.settings.tiktok_signature_file_name
        content = self.settings.tiktok_signature_file_content
        if not name or not content or not _SIGNATURE_NAME_PATTERN.match(name):
            return None
        return name, content

    # ------------------------------------------------------------------
    # Conexion de la cuenta (OAuth, aplicacion web)
    # ------------------------------------------------------------------
    def connect_url(self) -> str:
        missing = self.missing_configuration()
        if missing:
            raise TikTokDraftError("Falta configurar: " + ", ".join(missing))
        state = secrets.token_urlsafe(24)
        now = self._clock()

        def remember(data: dict[str, Any]) -> None:
            states = {
                key: expires
                for key, expires in dict(data.get("oauth_states") or {}).items()
                if isinstance(expires, (int, float)) and expires > now
            }
            states[state] = now + OAUTH_STATE_TTL_SECONDS
            data["oauth_states"] = states

        self.store.update(remember)
        query = urlencode(
            {
                "client_key": self.settings.tiktok_client_key,
                "scope": SCOPES,
                "response_type": "code",
                "redirect_uri": self.redirect_uri,
                "state": state,
            }
        )
        return f"{AUTHORIZE_URL}?{query}"

    def complete_connection(self, state: str, code: str) -> dict[str, Any]:
        """Canjea el codigo que TikTok entrega en ``/tiktok/callback``."""
        if self.missing_configuration():
            raise TikTokDraftError("Los borradores de TikTok no estan configurados.")
        state = str(state or "")
        code = str(code or "")
        now = self._clock()

        def consume(data: dict[str, Any]) -> bool:
            states = dict(data.get("oauth_states") or {})
            expires = states.pop(state, None)
            data["oauth_states"] = states
            return isinstance(expires, (int, float)) and expires > now

        if not state or not self.store.update(consume):
            raise TikTokDraftError(
                "El enlace de conexion ha caducado o ya se uso. Pide otro con /tiktok."
            )
        if not code:
            raise TikTokDraftError("TikTok no devolvio el codigo de autorizacion.")

        tokens = self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
            }
        )
        account = self._account_from_tokens(tokens, now=now)
        if "video.upload" not in account["scope"]:
            raise TikTokDraftError(
                "La cuenta se autorizo sin el permiso para subir borradores. "
                "Repite la conexion y deja marcadas las dos casillas."
            )
        account["display_name"] = self._display_name(account["access_token"])
        account["connected_at"] = _iso(now)
        self.store.update(lambda data: data.__setitem__("account", account))
        return self.account_summary() or {}

    def disconnect(self) -> bool:
        def forget(data: dict[str, Any]) -> bool:
            return data.pop("account", None) is not None

        return bool(self.store.update(forget))

    def is_connected(self) -> bool:
        return self.account_summary() is not None

    def account_summary(self) -> dict[str, Any] | None:
        """Datos de la cuenta conectada, sin ningun secreto."""
        account = self.store.read().get("account")
        if not isinstance(account, dict) or not account.get("refresh_token"):
            return None
        refresh_expires_at = float(account.get("refresh_expires_at") or 0)
        if refresh_expires_at and refresh_expires_at <= self._clock():
            return None
        return {
            "display_name": str(account.get("display_name") or ""),
            "scope": str(account.get("scope") or ""),
            "connected_at": str(account.get("connected_at") or ""),
            "valid_until": _iso_day(refresh_expires_at) if refresh_expires_at else "",
        }

    def _account_from_tokens(
        self,
        tokens: dict[str, Any],
        *,
        now: float,
        previous: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        previous = previous or {}
        access_token = str(tokens.get("access_token") or "")
        if not access_token:
            raise TikTokDraftError("TikTok no devolvio un permiso de acceso.")
        refresh_token = str(
            tokens.get("refresh_token") or previous.get("refresh_token") or ""
        )
        refresh_expires_in = float(tokens.get("refresh_expires_in") or 0)
        return {
            **{
                key: previous[key]
                for key in ("display_name", "connected_at")
                if key in previous
            },
            "open_id": str(tokens.get("open_id") or previous.get("open_id") or ""),
            "scope": str(tokens.get("scope") or previous.get("scope") or ""),
            "access_token": access_token,
            "access_expires_at": now + float(tokens.get("expires_in") or 0),
            "refresh_token": refresh_token,
            "refresh_expires_at": (
                now + refresh_expires_in
                if refresh_expires_in
                else float(previous.get("refresh_expires_at") or 0)
            ),
        }

    def _access_token(self) -> str:
        """Permiso vigente; lo renueva (y guarda el nuevo) cuando hace falta."""
        with self.store._exclusive():
            data = self.store._read_unlocked()
            account = data.get("account")
            if not isinstance(account, dict) or not account.get("refresh_token"):
                raise TikTokDraftError(
                    "No hay ninguna cuenta de TikTok conectada. Usa /tiktok.",
                    code="not_connected",
                )
            now = self._clock()
            if (
                account.get("access_token")
                and float(account.get("access_expires_at") or 0)
                > now + ACCESS_TOKEN_MARGIN_SECONDS
            ):
                return str(account["access_token"])
            # TikTok invalida el permiso de renovacion anterior al dar uno
            # nuevo: se guarda antes de soltar el candado.
            tokens = self._token_request(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": str(account["refresh_token"]),
                }
            )
            data["account"] = self._account_from_tokens(
                tokens,
                now=now,
                previous=account,
            )
            self.store._write_unlocked(data)
            return str(data["account"]["access_token"])

    def _token_request(self, fields: dict[str, str]) -> dict[str, Any]:
        payload = self._send(
            "post",
            TOKEN_PATH,
            data={
                "client_key": self.settings.tiktok_client_key,
                "client_secret": self.settings.tiktok_client_secret,
                **fields,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        error = payload.get("error")
        if isinstance(error, str) and error:
            code = error
            if code in {"invalid_grant", "invalid_request"} and fields.get(
                "grant_type"
            ) == "refresh_token":
                code = "access_token_invalid"
            raise TikTokDraftError(
                _error_text(code, str(payload.get("error_description") or "")),
                code=code,
            )
        return payload

    def _display_name(self, access_token: str) -> str:
        try:
            data = self._api("get", USER_INFO_PATH, access_token, params={
                "fields": "open_id,display_name",
            })
        except TikTokDraftError:
            return ""
        user = data.get("user") if isinstance(data, dict) else None
        return str((user or {}).get("display_name") or "")

    # ------------------------------------------------------------------
    # Envio del carrusel
    # ------------------------------------------------------------------
    def publish_slides(
        self,
        image_paths: list[Path],
        *,
        title: str = "",
        description: str = "",
    ) -> DraftResult:
        missing = self.missing_configuration()
        if missing:
            raise TikTokDraftError("Falta configurar: " + ", ".join(missing))
        paths = [Path(path) for path in image_paths if Path(path).exists()]
        if not paths:
            raise TikTokDraftError("La historia no tiene imagenes que enviar.")
        if len(paths) > MAX_PHOTOS:
            raise TikTokDraftError(
                f"TikTok admite como maximo {MAX_PHOTOS} fotos por carrusel."
            )
        access_token = self._access_token()
        self.cleanup_media()
        folder, urls = self._export_photos(paths)
        post_info: dict[str, str] = {}
        clean_title = clip_utf16(limit_publication_title(title), MAX_TITLE_UTF16)
        clean_description = clip_utf16(description, MAX_DESCRIPTION_UTF16)
        if clean_title:
            post_info["title"] = clean_title
        if clean_description:
            post_info["description"] = clean_description
        try:
            data = self._api(
                "post",
                PHOTO_INIT_PATH,
                access_token,
                json={
                    "media_type": "PHOTO",
                    "post_mode": "MEDIA_UPLOAD",  # borrador; nunca DIRECT_POST
                    "post_info": post_info,
                    "source_info": {
                        "source": "PULL_FROM_URL",
                        "photo_cover_index": 0,
                        "photo_images": urls,
                    },
                },
            )
        except TikTokDraftError:
            shutil.rmtree(self.media_dir / folder, ignore_errors=True)
            raise
        publish_id = str(data.get("publish_id") or "")
        if not publish_id:
            raise TikTokDraftError("TikTok no devolvio el identificador del envio.")
        status = self._wait_for_status(access_token, publish_id)
        return DraftResult(
            publish_id=publish_id,
            status=status,
            photos=len(urls),
            folder=folder,
        )

    def _export_photos(self, paths: list[Path]) -> tuple[str, list[str]]:
        folder = secrets.token_urlsafe(18)
        target_dir = self.media_dir / folder
        target_dir.mkdir(parents=True, exist_ok=False)
        urls: list[str] = []
        try:
            for index, source in enumerate(paths, start=1):
                name = f"{index:02d}.jpg"
                with Image.open(source) as opened:
                    image = ImageOps.exif_transpose(opened).convert("RGB")
                image.thumbnail((MAX_PHOTO_WIDTH, MAX_PHOTO_HEIGHT), Image.LANCZOS)
                image.save(
                    target_dir / name,
                    format="JPEG",
                    quality=JPEG_QUALITY,
                    optimize=True,
                )
                urls.append(f"{self.media_base_url}{folder}/{name}")
        except Exception as error:
            shutil.rmtree(target_dir, ignore_errors=True)
            raise TikTokDraftError(
                f"No pude preparar las fotos para TikTok: {error}"
            ) from error
        return folder, urls

    def _wait_for_status(self, access_token: str, publish_id: str) -> str:
        deadline = self._clock() + STATUS_TIMEOUT_SECONDS
        status = "PROCESSING_DOWNLOAD"
        while True:
            try:
                data = self._api(
                    "post",
                    STATUS_PATH,
                    access_token,
                    json={"publish_id": publish_id},
                )
            except TikTokDraftError as error:
                # El envio ya esta aceptado: un fallo al consultar no lo anula.
                LOGGER.warning("Could not read TikTok draft status: %s", error)
                return status
            status = str(data.get("status") or status)
            if status in DELIVERED_STATUSES:
                return status
            if status == STATUS_FAILED:
                reason = str(data.get("fail_reason") or "")
                raise TikTokDraftError(_error_text(reason), code=reason or "failed")
            if self._clock() >= deadline:
                return status
            self._sleep(STATUS_POLL_SECONDS)

    # ------------------------------------------------------------------
    # Fotos publicas
    # ------------------------------------------------------------------
    def resolve_media_file(self, folder: str, filename: str) -> Path | None:
        if not _FOLDER_PATTERN.match(str(folder or "")):
            return None
        if not _PHOTO_PATTERN.match(str(filename or "")):
            return None
        path = self.media_dir / folder / filename
        return path if path.is_file() else None

    def cleanup_media(self) -> int:
        """Borra las carpetas de fotos que TikTok ya tuvo tiempo de descargar."""
        if not self.media_dir.is_dir():
            return 0
        limit = self._clock() - self.settings.tiktok_media_retention_days * 86400
        removed = 0
        for entry in self.media_dir.iterdir():
            try:
                if entry.is_dir() and entry.stat().st_mtime < limit:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        return removed

    # ------------------------------------------------------------------
    # Registro de envios automaticos
    # ------------------------------------------------------------------
    def claim_slot(self, slot: str, *, day: str) -> tuple[bool, str]:
        """Reserva el envio de una tanda. Una tanda solo se atiende una vez."""
        limit = self.settings.tiktok_drafts_per_day
        now = self._clock()

        def claim(data: dict[str, Any]) -> tuple[bool, str]:
            slots = dict(data.get("slots") or {})
            if slot in slots:
                return False, "esa tanda ya se atendio"
            sent_today = sum(
                1
                for entry in slots.values()
                if isinstance(entry, dict)
                and entry.get("day") == day
                and entry.get("status") != "failed"
            )
            if sent_today >= limit:
                return False, f"ya hay {sent_today} envios hoy (tope {limit})"
            slots[slot] = {"day": day, "status": "running", "claimed_at": _iso(now)}
            for stale in sorted(slots, key=lambda key: str(slots[key].get("claimed_at")))[
                : max(0, len(slots) - MAX_REMEMBERED_SLOTS)
            ]:
                slots.pop(stale, None)
            data["slots"] = slots
            return True, ""

        return self.store.update(claim)

    def finish_slot(
        self,
        slot: str | None,
        *,
        status: str,
        publish_id: str = "",
        detail: str = "",
    ) -> None:
        now = self._clock()

        def finish(data: dict[str, Any]) -> None:
            record = {
                "status": status,
                "publish_id": publish_id,
                "detail": detail[:300],
                "finished_at": _iso(now),
            }
            if slot:
                slots = dict(data.get("slots") or {})
                slots[slot] = {**dict(slots.get(slot) or {}), **record}
                data["slots"] = slots
            data["last"] = {**record, "slot": slot or "prueba"}

        self.store.update(finish)

    def remember_chat(self, chat_id: int, user_id: int) -> None:
        """Guarda el chat del propietario: ahi llegan los avisos y el gancho."""
        wanted = {"chat_id": int(chat_id), "user_id": int(user_id)}
        if self.store.read().get("notify") == wanted:
            return

        def remember(data: dict[str, Any]) -> None:
            data["notify"] = wanted

        self.store.update(remember)

    def notify_chat(self) -> tuple[int, int] | None:
        notify = self.store.read().get("notify")
        if not isinstance(notify, dict):
            return None
        try:
            return int(notify["chat_id"]), int(notify["user_id"])
        except (KeyError, TypeError, ValueError):
            return None

    def sent_on(self, day: str) -> int:
        slots = self.store.read().get("slots") or {}
        return sum(
            1
            for entry in slots.values()
            if isinstance(entry, dict)
            and entry.get("day") == day
            and entry.get("status") not in {"failed", "running"}
        )

    def last_result(self) -> dict[str, Any]:
        last = self.store.read().get("last")
        return dict(last) if isinstance(last, dict) else {}

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------
    def _api(
        self,
        method: str,
        path: str,
        access_token: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {access_token}"}
        if "json" in kwargs:
            headers["Content-Type"] = "application/json; charset=UTF-8"
        payload = self._send(method, path, headers=headers, **kwargs)
        error = payload.get("error")
        code = str((error or {}).get("code") or "") if isinstance(error, dict) else ""
        if code and code != "ok":
            raise TikTokDraftError(
                _error_text(code, str(error.get("message") or "")),
                code=code,
            )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def _send(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = getattr(self._http, method)(
                f"{API_BASE_URL}{path}",
                timeout=REQUEST_TIMEOUT_SECONDS,
                **kwargs,
            )
        except requests.RequestException as error:
            raise TikTokDraftError(
                f"No pude hablar con TikTok: {type(error).__name__}",
                code="network",
            ) from error
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise TikTokDraftError(
                f"TikTok respondio algo que no entiendo (HTTP {response.status_code}).",
                code="bad_response",
            )
        return payload


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(
        timespec="seconds"
    )


def _iso_day(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).date().isoformat()
