"""Historias tipo 1 hechas con el generador de Videosaut.

El generador y sus fotos estan en un repositorio privado y no se copian aqui.
Llegan al servidor como un paquete ``.zip`` que el propietario envia al bot por
Telegram. Solo se instala el paquete cuya huella SHA-256 figura en
``APPROVED_PACKS``: lo que se ejecuta es, byte a byte, lo que se reviso antes
de publicar esta version del bot. Cambiar guiones o fotos supone crear otro
paquete y anadir aqui su huella.

El generador se ejecuta como un proceso aparte, sin las claves del bot en su
entorno, y guarda su propio historial (``layout.json`` de cada carrusel) para
rotar series, guiones y fotos de apoyo.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Mapping
from uuid import uuid4


LOGGER = logging.getLogger(__name__)

# huella SHA-256 del .zip -> de donde sale
APPROVED_PACKS: dict[str, str] = {
    "3213053bb13f00e9838ad5e405b76f84ee05ce9c246c9a6cbb83c283139d55b1": (
        "videosaut-tipo1-claude 11dc6e9 (1 ene 2027)"
    ),
}

# Telegram no deja que un bot descargue archivos mayores.
MAX_PACK_BYTES = 20 * 1024 * 1024
MAX_UNPACKED_BYTES = 200 * 1024 * 1024
MAX_PACK_FILES = 2000
GENERATOR = PurePosixPath("videosaut/generar.py")
GENERATION_TIMEOUT_SECONDS = 180
SLIDE_COUNT = 7
LANGUAGES = ("es", "en")
# Carruseles recientes que conservan sus imagenes por si hay que reenviarlos.
KEPT_IMAGE_JOBS = 4
# El generador se detiene cuando ha usado todas sus combinaciones.
EXHAUSTED_MARKERS = ("Sin serie utilizable", "No queda una combinación inédita")
# Lo unico del entorno del bot que ve el generador: ninguna clave.
_PASSED_ENVIRONMENT = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "LD_LIBRARY_PATH")


class Tipo1PackError(RuntimeError):
    """Fallo explicable al propietario."""


@dataclass(frozen=True)
class Tipo1Story:
    slides: list[Path]
    title: str
    description: str
    series: str
    variant: str
    job: str
    round_number: int
    new_round: bool


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_member(name: str) -> PurePosixPath:
    if "\\" in name or "\x00" in name:
        raise Tipo1PackError("El paquete contiene una ruta no valida.")
    member = PurePosixPath(name)
    if member.is_absolute() or not member.parts or ".." in member.parts:
        raise Tipo1PackError("El paquete contiene una ruta no valida.")
    if ":" in member.parts[0]:
        raise Tipo1PackError("El paquete contiene una ruta no valida.")
    return member


class Tipo1Pack:
    def __init__(
        self,
        data_dir: Path,
        *,
        approved: Mapping[str, str] | None = None,
        python: str | None = None,
    ) -> None:
        self.root = Path(data_dir) / "tipo1_pack"
        self.current = self.root / "current"
        self.runs = self.root / "runs"
        self.manifest_path = self.root / "installed.json"
        self._approved = dict(APPROVED_PACKS if approved is None else approved)
        self._python = python or sys.executable

    # ------------------------------------------------------------ instalar

    def installed(self) -> bool:
        return self.manifest_path.is_file() and (
            self.current / GENERATOR
        ).is_file()

    def upload_path(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root / f"upload-{uuid4().hex}.zip"

    def _manifest(self) -> dict[str, Any]:
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise Tipo1PackError(
                "No hay un paquete tipo 1 instalado en el servidor."
            ) from error
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            raise Tipo1PackError("El registro del paquete tipo 1 esta danado.")
        return data

    def install(self, archive: Path) -> dict[str, Any]:
        """Instala el ``.zip`` si es exactamente uno de los autorizados."""
        archive = Path(archive)
        try:
            size = archive.stat().st_size
        except OSError as error:
            raise Tipo1PackError("No pude leer el archivo recibido.") from error
        if size > MAX_PACK_BYTES:
            raise Tipo1PackError("El paquete supera los 20 MB que admite Telegram.")
        digest = _sha256(archive)
        label = self._approved.get(digest)
        if label is None:
            raise Tipo1PackError(
                "este archivo no es el paquete autorizado "
                f"(huella {digest[:12]}). No se ha instalado nada"
            )

        self.root.mkdir(parents=True, exist_ok=True)
        staging = self.root / f"incoming-{uuid4().hex}"
        files: dict[str, str] = {}
        try:
            try:
                with zipfile.ZipFile(archive) as bundle:
                    members = [m for m in bundle.infolist() if not m.is_dir()]
                    if len(members) > MAX_PACK_FILES:
                        raise Tipo1PackError("El paquete tiene demasiados archivos.")
                    if sum(m.file_size for m in members) > MAX_UNPACKED_BYTES:
                        raise Tipo1PackError("El paquete es demasiado grande.")
                    written = 0
                    for member in members:
                        relative = _safe_member(member.filename)
                        if stat.S_ISLNK(member.external_attr >> 16):
                            raise Tipo1PackError("El paquete contiene un enlace.")
                        target = staging.joinpath(*relative.parts)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with bundle.open(member) as source, target.open("wb") as out:
                            while True:
                                chunk = source.read(1024 * 1024)
                                if not chunk:
                                    break
                                written += len(chunk)
                                if written > MAX_UNPACKED_BYTES:
                                    raise Tipo1PackError(
                                        "El paquete es demasiado grande."
                                    )
                                out.write(chunk)
                        files[relative.as_posix()] = _sha256(target)
            except zipfile.BadZipFile as error:
                raise Tipo1PackError("El archivo no es un .zip valido.") from error
            if GENERATOR.as_posix() not in files:
                raise Tipo1PackError("El paquete no trae el generador tipo 1.")

            retired = self.root / f"old-{uuid4().hex}"
            had_previous = self.current.exists()
            if had_previous:
                self.current.rename(retired)
            staging.rename(self.current)
            if had_previous:
                shutil.rmtree(retired, ignore_errors=True)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        manifest = {
            "sha256": digest,
            "label": label,
            "installed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "files": files,
        }
        temporary = self.manifest_path.with_name(f"installed-{uuid4().hex}.tmp")
        temporary.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.manifest_path)
        return self.summary() or {}

    def verify(self) -> dict[str, Any]:
        """El paquete instalado sigue autorizado y nadie lo ha tocado."""
        manifest = self._manifest()
        if manifest.get("sha256") not in self._approved:
            raise Tipo1PackError(
                "El paquete tipo 1 instalado ya no esta autorizado por esta "
                "version del bot. Envia el paquete nuevo."
            )
        expected: dict[str, str] = manifest["files"]
        if not self.current.is_dir():
            raise Tipo1PackError("Falta la carpeta del paquete tipo 1.")
        found = {
            path.relative_to(self.current).as_posix()
            for path in self.current.rglob("*")
            if path.is_file() or path.is_symlink()
        }
        if found != set(expected):
            raise Tipo1PackError(
                "El paquete tipo 1 del servidor ha cambiado desde que se instalo. "
                "Envialo de nuevo."
            )
        for name, digest in expected.items():
            path = self.current.joinpath(*PurePosixPath(name).parts)
            if path.is_symlink() or _sha256(path) != digest:
                raise Tipo1PackError(
                    "El paquete tipo 1 del servidor ha cambiado desde que se "
                    "instalo. Envialo de nuevo."
                )
        return manifest

    def summary(self) -> dict[str, Any] | None:
        if not self.installed():
            return None
        try:
            manifest = self._manifest()
        except Tipo1PackError:
            return None
        round_number, round_dir = self._current_round()
        return {
            "label": str(manifest.get("label") or ""),
            "sha256": str(manifest.get("sha256") or ""),
            "installed_at": str(manifest.get("installed_at") or ""),
            "authorized": manifest.get("sha256") in self._approved,
            "round": round_number,
            "stories_in_round": len(self._jobs(round_dir)),
        }

    # ------------------------------------------------------------- generar

    def _round_dir(self, number: int) -> Path:
        return self.runs / f"vuelta-{number:03d}"

    def _current_round(self) -> tuple[int, Path]:
        numbers = []
        if self.runs.is_dir():
            for path in self.runs.iterdir():
                prefix, _, digits = path.name.partition("-")
                if path.is_dir() and prefix == "vuelta" and digits.isdigit():
                    numbers.append(int(digits))
        number = max(numbers, default=1)
        return number, self._round_dir(number)

    @staticmethod
    def _jobs(round_dir: Path) -> list[Path]:
        if not round_dir.is_dir():
            return []
        return sorted(
            (p for p in round_dir.iterdir() if p.is_dir() and p.name.isdigit()),
            key=lambda p: int(p.name),
        )

    def _run(self, language: str, round_dir: Path) -> subprocess.CompletedProcess:
        round_dir.mkdir(parents=True, exist_ok=True)
        environment = {
            name: os.environ[name] for name in _PASSED_ENVIRONMENT if name in os.environ
        }
        environment.update(
            PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8"
        )
        try:
            return subprocess.run(
                [
                    self._python,
                    str(self.current.joinpath(*GENERATOR.parts)),
                    "--idioma",
                    language,
                    "--salida",
                    str(round_dir),
                ],
                cwd=self.current,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=GENERATION_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise Tipo1PackError(
                "El generador tipo 1 ha tardado demasiado y lo he parado."
            ) from error
        except OSError as error:
            raise Tipo1PackError(
                f"No pude ejecutar el generador tipo 1: {error}"
            ) from error

    @staticmethod
    def _failure_text(process: subprocess.CompletedProcess) -> str:
        lines = [line.strip() for line in (process.stderr or "").splitlines()]
        lines = [line for line in lines if line]
        if not lines:
            return f"el generador tipo 1 termino con el codigo {process.returncode}"
        last = lines[-1]
        _, marker, detail = last.partition("error: ")
        return (detail if marker else last)[:400]

    def generate(self, language: str) -> Tipo1Story:
        if language not in LANGUAGES:
            raise Tipo1PackError(f"El generador tipo 1 no tiene el idioma {language}.")
        self.verify()
        round_number, round_dir = self._current_round()
        process = self._run(language, round_dir)
        new_round = False
        if process.returncode != 0 and any(
            marker in (process.stderr or "") for marker in EXHAUSTED_MARKERS
        ):
            # Todas las combinaciones de esta vuelta estan usadas: se empieza otra.
            if not self._jobs(round_dir):
                raise Tipo1PackError(self._failure_text(process))
            round_number += 1
            round_dir = self._round_dir(round_number)
            process = self._run(language, round_dir)
            new_round = True
        if process.returncode != 0:
            raise Tipo1PackError(self._failure_text(process))

        printed = [line.strip() for line in process.stdout.splitlines() if line.strip()]
        job = Path(printed[-1]) if printed else None
        if job is None or job.resolve().parent != round_dir.resolve() or not job.is_dir():
            raise Tipo1PackError("El generador tipo 1 no dijo donde dejo el carrusel.")
        try:
            post = json.loads((job / "post.json").read_text(encoding="utf-8"))
            layout = json.loads((job / "layout.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise Tipo1PackError(
                "El carrusel tipo 1 no trae su titulo o su composicion."
            ) from error
        slides = [job / f"slide-{index:02d}.png" for index in range(1, SLIDE_COUNT + 1)]
        if not all(slide.is_file() for slide in slides):
            raise Tipo1PackError("El carrusel tipo 1 no tiene sus siete fotos.")
        title = str(post.get("title") or "").strip()
        description = str(post.get("description") or "").strip()
        if not title or not description:
            raise Tipo1PackError("El carrusel tipo 1 no trae titulo o descripcion.")
        return Tipo1Story(
            slides=slides,
            title=title,
            description=description,
            series=str(layout.get("series") or ""),
            variant=str(layout.get("variant") or ""),
            job=job.name,
            round_number=round_number,
            new_round=new_round,
        )

    def prune_images(self, keep: int = KEPT_IMAGE_JOBS) -> int:
        """Borra las imagenes antiguas; el historial (layout.json) se queda."""
        jobs: list[Path] = []
        if self.runs.is_dir():
            for round_dir in sorted(self.runs.iterdir()):
                jobs.extend(self._jobs(round_dir))
        removed = 0
        for job in jobs[: max(0, len(jobs) - max(0, keep))]:
            for image in job.glob("slide-*.png"):
                try:
                    image.unlink()
                    removed += 1
                except OSError:
                    LOGGER.warning("Could not remove %s", image)
        return removed
