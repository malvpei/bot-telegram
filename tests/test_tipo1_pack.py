"""Historias tipo 1 del generador de Videosaut: paquete, generacion y bot.

El generador real es privado y no esta en este repositorio: aqui se usa uno de
mentira con la misma interfaz (``--idioma``, ``--salida``, carpetas numeradas
con ``slide-NN.png``, ``post.json`` y ``layout.json``).
"""

import asyncio
import base64
import hashlib
import json
import shutil
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import bot as bot_module
from app.config import get_settings
from app.tiktok_drafts import STATUS_IN_INBOX, DraftResult, TikTokDraftError
from app.tipo1_pack import APPROVED_PACKS, Tipo1Pack, Tipo1PackError


PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg=="
)

FAKE_GENERATOR = f'''
import argparse, base64, json, os
from pathlib import Path

LIMIT = 3
PNG = base64.b64decode("{PNG_1X1}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--idioma", default="es")
    parser.add_argument("--salida", type=Path, default=Path("salida"))
    args = parser.parse_args()
    out = args.salida
    out.mkdir(parents=True, exist_ok=True)
    jobs = sorted(int(d.name) for d in out.iterdir() if d.is_dir() and d.name.isdigit())
    for number in jobs:  # el historial son los layout.json, como en el real
        json.loads((out / f"{{number:04d}}" / "layout.json").read_text(encoding="utf-8"))
    if args.idioma == "en":
        parser.error("No existe el guion ñ.")
    if len(jobs) >= LIMIT:
        parser.error(
            "Sin serie utilizable. D (No queda una combinación inédita para esta serie.)"
        )
    target = out / f"{{(jobs[-1] + 1) if jobs else 1:04d}}"
    target.mkdir()
    for index in range(1, 8):
        (target / f"slide-{{index:02d}}.png").write_bytes(PNG)
    (target / "post.json").write_text(
        json.dumps({{"title": f"Titulo {{target.name}}", "description": "Descripcion #dropshipping"}}),
        encoding="utf-8",
    )
    (target / "layout.json").write_text(
        json.dumps({{"series": "AB"[len(jobs) % 2], "variant": "a", "language": args.idioma}}),
        encoding="utf-8",
    )
    (target / "entorno.json").write_text(json.dumps(sorted(os.environ)), encoding="utf-8")
    print(target.resolve())


main()
'''


def _zip(path: Path, files: dict[str, bytes]) -> tuple[Path, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def _pack_files(marker: str = "uno") -> dict[str, bytes]:
    return {
        "videosaut/generar.py": FAKE_GENERATOR.encode("utf-8"),
        "videosaut/assets/tipo1/es.json": json.dumps({"version": marker}).encode(),
        "Dropradar-Carruseles/Tipo-1-Seleccion/Catalogo.json": b"{}",
    }


def _installed(tmp_path: Path, marker: str = "uno") -> Tipo1Pack:
    archive, digest = _zip(tmp_path / "envio" / "pack.zip", _pack_files(marker))
    pack = Tipo1Pack(tmp_path / "data", approved={digest: f"prueba {marker}"})
    pack.install(archive)
    return pack


# ------------------------------------------------------------------ paquete


def test_the_published_fingerprints_are_whole_sha256():
    assert APPROVED_PACKS
    for digest, label in APPROVED_PACKS.items():
        assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")
        assert label.strip()


def test_only_the_authorized_pack_is_installed(tmp_path):
    pack = _installed(tmp_path)
    assert pack.installed()
    assert pack.summary()["label"] == "prueba uno"

    other, _ = _zip(tmp_path / "envio" / "otro.zip", _pack_files("dos"))
    with pytest.raises(Tipo1PackError, match="no es el paquete autorizado"):
        pack.install(other)

    # El paquete bueno sigue instalado y entero.
    pack.verify()
    installed = pack.current / "videosaut" / "assets" / "tipo1" / "es.json"
    assert json.loads(installed.read_text())["version"] == "uno"


def test_without_a_pack_nothing_is_installed(tmp_path):
    pack = Tipo1Pack(tmp_path / "data", approved={})
    assert not pack.installed()
    assert pack.summary() is None
    with pytest.raises(Tipo1PackError, match="No hay un paquete"):
        pack.generate("es")


def test_a_pack_that_writes_outside_its_folder_is_refused(tmp_path):
    files = _pack_files()
    files["../fuera.py"] = b"print('no')"
    archive, digest = _zip(tmp_path / "envio" / "malo.zip", files)
    pack = Tipo1Pack(tmp_path / "data", approved={digest: "malo"})

    with pytest.raises(Tipo1PackError, match="ruta no valida"):
        pack.install(archive)

    assert not pack.installed()
    assert not list(tmp_path.rglob("fuera.py"))
    assert not list(pack.root.glob("incoming-*"))


def test_a_pack_without_the_generator_is_refused(tmp_path):
    archive, digest = _zip(tmp_path / "envio" / "vacio.zip", {"leeme.txt": b"hola"})
    pack = Tipo1Pack(tmp_path / "data", approved={digest: "vacio"})
    with pytest.raises(Tipo1PackError, match="no trae el generador"):
        pack.install(archive)
    assert not pack.installed()


def test_a_new_authorized_pack_replaces_the_old_and_keeps_the_history(tmp_path):
    pack = _installed(tmp_path)
    first = pack.generate("es")
    archive, digest = _zip(tmp_path / "envio" / "nuevo.zip", _pack_files("dos"))
    newer = Tipo1Pack(tmp_path / "data", approved={digest: "prueba dos"})

    newer.install(archive)

    second = newer.generate("es")
    assert (first.job, second.job) == ("0001", "0002")
    assert newer.summary()["label"] == "prueba dos"
    assert not list(newer.root.glob("old-*"))


# --------------------------------------------------------------- generacion


def test_the_generator_leaves_seven_photos_with_their_text(tmp_path):
    pack = _installed(tmp_path)

    story = pack.generate("es")

    assert [slide.name for slide in story.slides] == [
        f"slide-{index:02d}.png" for index in range(1, 8)
    ]
    assert all(slide.is_file() for slide in story.slides)
    assert story.title == "Titulo 0001"
    assert story.description == "Descripcion #dropshipping"
    assert (story.series, story.variant, story.job) == ("A", "a", "0001")
    assert (story.round_number, story.new_round) == (1, False)
    assert pack.generate("es").series == "B"
    assert pack.summary()["stories_in_round"] == 2


def test_the_generator_never_sees_the_bot_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "no-debe-verse")
    monkeypatch.setenv("TIKTOK_CLIENT_SECRET", "no-debe-verse")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    pack = _installed(tmp_path)

    story = pack.generate("es")

    seen = json.loads((story.slides[0].parent / "entorno.json").read_text())
    assert "PATH" in seen
    assert not {"TELEGRAM_BOT_TOKEN", "TIKTOK_CLIENT_SECRET", "PYTHONPATH"} & set(seen)
    # Y no deja restos dentro del paquete instalado.
    pack.verify()


def test_when_every_combination_is_used_a_new_round_starts(tmp_path):
    pack = _installed(tmp_path)
    for _ in range(3):
        assert not pack.generate("es").new_round

    story = pack.generate("es")

    assert story.new_round
    assert (story.round_number, story.job) == (2, "0001")
    assert pack.summary() == {
        **pack.summary(),
        "round": 2,
        "stories_in_round": 1,
    }
    assert not pack.generate("es").new_round


def test_a_generator_error_is_told_with_its_reason(tmp_path):
    pack = _installed(tmp_path)
    with pytest.raises(Tipo1PackError, match="No existe el guion ñ"):
        pack.generate("en")
    with pytest.raises(Tipo1PackError, match="no tiene el idioma"):
        pack.generate("fr")


def test_a_pack_changed_after_installing_is_not_run(tmp_path):
    pack = _installed(tmp_path)
    generator = pack.current / "videosaut" / "generar.py"
    original = generator.read_bytes()

    generator.write_bytes(original + b"\n# cambio\n")
    with pytest.raises(Tipo1PackError, match="ha cambiado"):
        pack.generate("es")

    generator.write_bytes(original)
    (pack.current / "videosaut" / "json.py").write_text("raise SystemExit")
    with pytest.raises(Tipo1PackError, match="ha cambiado"):
        pack.generate("es")
    assert not pack.runs.exists()


def test_a_pack_no_longer_authorized_is_not_run(tmp_path):
    _installed(tmp_path)
    later = Tipo1Pack(tmp_path / "data", approved={})

    assert later.summary()["authorized"] is False
    with pytest.raises(Tipo1PackError, match="ya no esta autorizado"):
        later.generate("es")


def test_old_photos_are_removed_but_the_history_stays(tmp_path):
    pack = _installed(tmp_path)
    stories = [pack.generate("es") for _ in range(3)]

    removed = pack.prune_images(keep=1)

    assert removed == 14
    for story in stories[:2]:
        job = story.slides[0].parent
        assert not list(job.glob("slide-*.png"))
        assert (job / "layout.json").is_file()
    assert all(slide.is_file() for slide in stories[2].slides)
    # El generador sigue leyendo su historial: la siguiente abre otra vuelta.
    assert pack.generate("es").new_round


# --------------------------------------------------------------------- bot


class FakeDrafts:
    account_label = "manuel.drop"

    def __init__(self, *, error=None):
        self.error = error
        self.published = []
        self.finished = []

    def missing_configuration(self):
        return []

    def is_connected(self):
        return True

    def claim_slot(self, slot, *, day):
        return True, ""

    def finish_slot(self, slot, **kwargs):
        self.finished.append((slot, kwargs))

    def last_result(self):
        return {}

    def account_summary(self):
        return None

    def sent_on(self, day):
        return 0

    def publish_slides(self, paths, *, title="", description=""):
        self.published.append((list(paths), title, description))
        if self.error:
            raise self.error
        return DraftResult(
            publish_id="p1", status=STATUS_IN_INBOX, photos=len(paths), folder="f"
        )


class ForbiddenService:
    def create_video(self, request):  # pragma: no cover - no debe llamarse
        raise AssertionError("no se debe crear la historia antigua del bot")


@pytest.fixture
def pack_bot(tmp_path, monkeypatch):
    settings = replace(
        get_settings(),
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "data" / "state",
        tiktok_drafts_enabled=True,
        tiktok_account_label="manuel.drop",
        tiktok_draft_language="es",
        tiktok_drafts_per_day=2,
        tiktok_draft_times=("08:00", "17:00"),
        batch_timezone="Europe/Madrid",
    )
    monkeypatch.setattr(bot_module, "get_settings", lambda: settings)
    pack = _installed(tmp_path)
    monkeypatch.setattr(bot_module, "_tipo1_pack", lambda: pack)
    sent = {"messages": [], "albums": []}

    async def fake_send_message(_application, _chat_id, text, **_kwargs):
        sent["messages"].append(text)

    async def fake_album(_application, _chat_id, paths):
        sent["albums"].append([Path(path) for path in paths])

    monkeypatch.setattr(bot_module, "_send_message", fake_send_message)
    monkeypatch.setattr(bot_module, "_send_image_document_album", fake_album)
    application = SimpleNamespace(bot_data={"service": ForbiddenService()})

    def use(drafts):
        monkeypatch.setattr(bot_module, "_tiktok_drafts", lambda: drafts)
        return drafts

    return SimpleNamespace(application=application, sent=sent, use=use, pack=pack)


SLOT = "2027-01-02|08:00|Europe/Madrid"


def _run_scheduled(pack_bot, slot=SLOT):
    asyncio.run(
        bot_module._send_scheduled_tiktok_story(
            pack_bot.application, chat_id=100, user_id=10, scheduled_slot=slot
        )
    )


def test_with_the_pack_the_daily_story_comes_from_videosaut(pack_bot):
    drafts = pack_bot.use(FakeDrafts())

    _run_scheduled(pack_bot)

    paths, title, description = drafts.published[0]
    assert [path.name for path in paths] == [
        f"slide-{index:02d}.png" for index in range(1, 8)
    ]
    assert (title, description) == ("Titulo 0001", "Descripcion #dropshipping")
    assert drafts.finished == [
        (SLOT, {"status": STATUS_IN_INBOX, "publish_id": "p1", "detail": ""})
    ]
    messages = pack_bot.sent["messages"]
    assert "serie A, guion a" in messages[0]
    assert "Titulo 0001" in messages and "Descripcion #dropshipping" in messages
    assert "Notificaciones del sistema" in messages[-1]
    assert "7 fotos con el texto ya puesto" in messages[-1]
    assert pack_bot.sent["albums"] == []


def test_when_tiktok_refuses_the_seven_photos_arrive_in_telegram(pack_bot):
    drafts = pack_bot.use(FakeDrafts(error=TikTokDraftError("no hay sitio")))

    _run_scheduled(pack_bot)

    assert len(pack_bot.sent["albums"]) == 1
    assert len(pack_bot.sent["albums"][0]) == 7
    assert any("TikTok no acepto" in text for text in pack_bot.sent["messages"])
    assert "Titulo 0001" in pack_bot.sent["messages"]
    assert drafts.finished[0][1]["status"] == "failed"


def test_a_generator_failure_is_reported_and_no_other_story_replaces_it(pack_bot):
    drafts = pack_bot.use(FakeDrafts())
    generator = pack_bot.pack.current / "videosaut" / "generar.py"
    generator.write_bytes(generator.read_bytes() + b"\n# tocado\n")

    _run_scheduled(pack_bot)  # ForbiddenService fallaria si se usara la antigua

    assert drafts.published == []
    assert drafts.finished[0][1]["status"] == "failed"
    assert any(
        "No pude preparar la historia para TikTok" in text and "ha cambiado" in text
        for text in pack_bot.sent["messages"]
    )


def test_the_owner_is_told_when_the_carousels_start_repeating(pack_bot):
    drafts = pack_bot.use(FakeDrafts())
    for number in range(4):
        _run_scheduled(pack_bot, slot=f"2027-01-0{number + 2}|08:00|Europe/Madrid")

    warnings = [text for text in pack_bot.sent["messages"] if "vuelta 2" in text]
    assert len(warnings) == 1
    assert len(drafts.published) == 4


def test_the_status_says_where_the_stories_come_from(pack_bot, tmp_path, monkeypatch):
    drafts = pack_bot.use(FakeDrafts())
    assert "generador tipo 1 de Videosaut (prueba uno)" in bot_module._format_tiktok_status(drafts)

    empty = Tipo1Pack(tmp_path / "sin-paquete", approved={})
    monkeypatch.setattr(bot_module, "_tipo1_pack", lambda: empty)
    assert "no esta instalado" in bot_module._format_tiktok_status(drafts)


class FakeTelegramFile:
    def __init__(self, source: Path):
        self.source = source

    async def download_to_drive(self, custom_path, **_kwargs):
        shutil.copyfile(self.source, custom_path)
        return Path(custom_path)


class FakeDocument:
    def __init__(self, source: Path, *, size=None):
        self.source = source
        self.file_size = source.stat().st_size if size is None else size

    async def get_file(self, **_kwargs):
        return FakeTelegramFile(self.source)


def _send_zip(monkeypatch, tmp_path, archive, *, admin=True, size=None):
    replies = []

    async def reply_text(text, **_kwargs):
        replies.append(text)

    async def ensure_admin(_update):
        return admin

    monkeypatch.setattr(bot_module, "_ensure_admin", ensure_admin)
    message = SimpleNamespace(
        document=FakeDocument(archive, size=size), reply_text=reply_text
    )
    update = SimpleNamespace(effective_message=message)
    context = SimpleNamespace(application=SimpleNamespace(bot_data={}))
    asyncio.run(bot_module.tiktok_pack_document(update, context))
    return replies


@pytest.fixture
def empty_pack(tmp_path, monkeypatch):
    archive, digest = _zip(tmp_path / "envio" / "pack.zip", _pack_files())
    pack = Tipo1Pack(tmp_path / "data", approved={digest: "prueba uno"})
    monkeypatch.setattr(bot_module, "_tipo1_pack", lambda: pack)
    monkeypatch.setattr(bot_module, "_tiktok_drafts", lambda: FakeDrafts())
    return SimpleNamespace(pack=pack, archive=archive)


def test_the_owner_installs_the_pack_by_sending_the_zip(empty_pack, tmp_path, monkeypatch):
    replies = _send_zip(monkeypatch, tmp_path, empty_pack.archive)

    assert empty_pack.pack.installed()
    assert "Paquete tipo 1 instalado: prueba uno" in replies[0]
    assert not list(empty_pack.pack.root.glob("upload-*"))


def test_nobody_else_can_install_a_pack(empty_pack, tmp_path, monkeypatch):
    replies = _send_zip(monkeypatch, tmp_path, empty_pack.archive, admin=False)

    assert not empty_pack.pack.installed()
    assert replies == []


def test_any_other_zip_is_refused_and_removed(empty_pack, tmp_path, monkeypatch):
    other, _ = _zip(tmp_path / "envio" / "otro.zip", {"videosaut/generar.py": b"print(1)"})

    replies = _send_zip(monkeypatch, tmp_path, other)

    assert not empty_pack.pack.installed()
    assert "No instalo el paquete" in replies[0]
    assert "no es el paquete autorizado" in replies[0]
    assert not list(empty_pack.pack.root.glob("upload-*"))


def test_a_zip_too_big_for_telegram_is_not_downloaded(empty_pack, tmp_path, monkeypatch):
    replies = _send_zip(
        monkeypatch, tmp_path, empty_pack.archive, size=21 * 1024 * 1024
    )

    assert not empty_pack.pack.installed()
    assert "20 MB" in replies[0]
