from __future__ import annotations

import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Lock
from uuid import uuid4

from PIL import Image, ImageChops
import pytest

from app import service as service_module
from app.advice_cards import ADVICE_ROTATION_CYCLE_LENGTH, AdviceBackground
from app.car_tools import CAR_TOOLS_HOOK
from app.car_tools_social import (
    CAR_TOOLS_SOCIAL_COPY_IDS,
    car_tools_social_copies,
)
from app.config import get_settings
from app.models import (
    CAR_TOOLS_ROLES,
    Language,
    MediaCandidate,
    SlidePlan,
    SlideRole,
    VideoGender,
    VideoPlan,
    VideoRequest,
    VideoType,
)
from app.r2_storage import R2Object
from app.parkez_mode3 import build_parkez_mode3_script
from app.publication_copy import publication_context
from app.render import VideoRenderer
from app.service import TYPE_5_DROPRADAR_FIXED_IMAGE_NAME, VideoCreationService
from app.state import StateStore
from app.texts import ScriptGenerator
from app.type_5 import type_5_slide_texts, type_5_social_copies


class FakeRenderer:
    def __init__(self) -> None:
        self.render_called = False
        self.write_script_called = False
        self.template_input_video: Path | None = None
        self.template_language = None
        self.render_slide_still_calls: list[VideoType] = []
        self.render_slide_still_sources: list[Path] = []
        self.render_slide_still_texts: list[str] = []
        self.advice_card_calls: list[tuple[Language, AdviceBackground]] = []
        self.advice_card_rotation_indices: list[int] = []
        self.written_plan: VideoPlan | None = None

    def render(self, plan: VideoPlan, job_dir: Path):
        self.render_called = True
        raise AssertionError("tipo3 should not render a full MP4")

    def write_script(self, plan: VideoPlan, job_dir: Path) -> Path:
        self.write_script_called = True
        self.written_plan = plan
        job_dir.mkdir(parents=True, exist_ok=True)
        script_path = job_dir / "script.txt"
        script_path.write_text("script", encoding="utf-8")
        return script_path

    def render_slide_still(self, slide: SlidePlan, video_type: VideoType) -> Image.Image:
        self.render_slide_still_calls.append(video_type)
        self.render_slide_still_sources.append(slide.media.local_path)
        self.render_slide_still_texts.append(slide.text)
        return Image.new("RGB", (72, 128), (40, 80, 120))

    def render_advice_card(
        self,
        tips,
        language,
        background,
        *,
        rotation_index=0,
    ) -> Image.Image:
        self.advice_card_calls.append((language, background))
        self.advice_card_rotation_indices.append(rotation_index)
        return Image.new("RGB", (72, 128), (20, 30, 40))

    def render_template_video(self, input_video: Path, job_dir: Path, language=None) -> Path:
        self.template_input_video = input_video
        self.template_language = language
        job_dir.mkdir(parents=True, exist_ok=True)
        output_path = job_dir / "template_video.mp4"
        output_path.write_bytes(b"video")
        return output_path


class FakeCollector:
    def __init__(self) -> None:
        self.seen: list[str] = []
        self.max_posts_seen: list[int | None] = []

    def collect_one(self, username: str, *, max_posts: int | None = None) -> list[str]:
        self.seen.append(username)
        self.max_posts_seen.append(max_posts)
        return [username]


class PlanWhenGoodSelector:
    def create_plan(self, catalog, video_type, language):
        if "good" not in catalog:
            raise ValueError("no viable account yet")
        return VideoPlan(
            chosen_account="good",
            video_type=video_type,
            language=language,
            slides=[],
            used_media_ids=["good:1"],
        )


class ExtraImageSelector:
    def pick_extra_image(
        self,
        candidates,
        video_type,
        *,
        allow_plan_compatible_fallback=False,
    ):
        return candidates[0]

    def reservation_keys_for(self, media_items):
        return [media.source_id for media in media_items]


class ExtraImageCollector:
    def __init__(self, media: MediaCandidate) -> None:
        self.media = media
        self.seen: list[str] = []

    def collect_one(self, username: str) -> list[MediaCandidate]:
        self.seen.append(username)
        return [self.media]


class ExtraImageCollectorNoCache(ExtraImageCollector):
    def collect_one(
        self,
        username: str,
        use_cache: bool = True,
    ) -> list[MediaCandidate]:
        self.seen.append(f"{username}:{use_cache}")
        return [self.media]


class EmptyExtraPool:
    def pick_extra_image(self, account: str, video_type: VideoType):
        raise ValueError("No quedan fotos disponibles")


class EmptyPlanPool:
    def __init__(self) -> None:
        self.noted: list[tuple[str, VideoType]] = []

    def select_plan(self, usernames, video_type, language, *, skip_accounts=None):
        raise ValueError("pool empty")

    def note_account_used(self, account: str, video_type: VideoType) -> None:
        self.noted.append((account, video_type))


class PhotoResetPool:
    def __init__(self, state: StateStore, lock: Lock) -> None:
        self.state = state
        self.lock = lock
        self.usernames: list[str] = []
        self.lock_was_held = False
        self.usage_was_still_present = False

    def restore_cached_candidates(self, usernames: list[str]) -> dict[str, object]:
        self.usernames = list(usernames)
        self.lock_was_held = self.lock.locked()
        self.usage_was_still_present = self.state.is_media_used("photo:1")
        return {
            "restored_count": 4,
            "cached_candidates": 10,
            "accounts_with_cache": 2,
        }


class FakeR2Storage:
    is_configured = True

    def __init__(self) -> None:
        self.listed_prefix: str | None = None
        self.listed_image_prefix: str | None = None
        self.downloaded_key: str | None = None
        self.download_count = 0

    def list_videos(self, prefix: str):
        self.listed_prefix = prefix
        return [R2Object(key="videos/source.mp4", size=123)]

    def list_images(self, prefix: str):
        self.listed_image_prefix = prefix
        return [R2Object(key="videos/imagenes/reference.jpg", size=123)]

    def download(self, key: str, destination: Path) -> Path:
        self.downloaded_key = key
        self.download_count += 1
        destination.parent.mkdir(parents=True, exist_ok=True)
        if Path(key).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
            Image.new("RGB", (90, 120), (20, 40, 60)).save(destination)
        else:
            destination.write_bytes(b"r2-video")
        return destination


class PrefixFallbackR2Storage(FakeR2Storage):
    def __init__(self) -> None:
        super().__init__()
        self.listed_image_prefixes: list[str] = []

    def list_images(self, prefix: str):
        self.listed_image_prefixes.append(prefix)
        if prefix == "videos/imagenes":
            return []
        if prefix == "":
            return [R2Object(key="otra/carpeta/reference.jpg", size=123)]
        return []


class Type5R2Storage(FakeR2Storage):
    def __init__(self, count: int = 6) -> None:
        super().__init__()
        self.count = count
        self.listed_image_prefixes: list[str] = []
        self.downloaded_keys: list[str] = []

    def list_images(self, prefix: str):
        self.listed_image_prefixes.append(prefix)
        return [
            R2Object(
                key=f"tipo4/imagenstipo4/{index:02d}.jpg",
                size=123,
            )
            for index in range(1, self.count + 1)
        ]

    def download(self, key: str, destination: Path) -> Path:
        self.downloaded_keys.append(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (90, 160), (20, 40, 60)).save(destination)
        return destination


class Type4AdviceR2Storage(FakeR2Storage):
    def __init__(self, objects: list[R2Object]) -> None:
        super().__init__()
        self.objects = list(objects)
        self.listed_image_prefixes: list[str] = []
        self.downloaded_keys: list[str] = []

    def list_images(self, prefix: str):
        self.listed_image_prefixes.append(prefix)
        # Return the complete fixture catalog so service-level exact-prefix
        # filtering is exercised as well as the storage call itself.
        return list(self.objects)

    def download(self, key: str, destination: Path) -> Path:
        self.downloaded_keys.append(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        color = (20 + len(self.downloaded_keys) * 20, 40, 60)
        Image.new("RGB", (90, 160), color).save(destination)
        return destination


class DuplicateType5R2Storage(Type5R2Storage):
    def list_images(self, prefix: str):
        self.listed_image_prefixes.append(prefix)
        return [
            R2Object(key="tipo4/imagenstipo4/a.jpg", size=100, etag="same"),
            R2Object(key="tipo4/imagenstipo4/a (1).jpg", size=100, etag="same"),
            R2Object(key="tipo4/imagenstipo4/b.jpg", size=110, etag="b"),
            R2Object(key="tipo4/imagenstipo4/c.jpg", size=120, etag="c"),
            R2Object(key="tipo4/imagenstipo4/d.jpg", size=130, etag="d"),
        ]


class CartoolsR2Storage(FakeR2Storage):
    def __init__(self, objects: list[R2Object]) -> None:
        super().__init__()
        self.objects = list(objects)
        self.listed_image_prefixes: list[str] = []
        self.downloaded_keys: list[str] = []

    def list_images(self, prefix: str):
        self.listed_image_prefixes.append(prefix)
        return [item for item in self.objects if item.key.startswith(prefix)]

    def download(self, key: str, destination: Path) -> Path:
        self.downloaded_keys.append(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (90, 160), (20, 40, 60)).save(destination)
        return destination


class DuplicateTemplateR2Storage(FakeR2Storage):
    def list_videos(self, prefix: str):
        self.listed_prefix = prefix
        return [
            R2Object(key="videos/copy-a.mp4", size=10, etag="same-etag"),
            R2Object(key="videos/copy-b.mp4", size=10, etag="same-etag"),
            R2Object(key="videos/different.mp4", size=20, etag="different-etag"),
        ]

    def download(self, key: str, destination: Path) -> Path:
        self.downloaded_key = key
        self.download_count += 1
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(
            b"same-video" if "copy-" in key else b"different-video"
        )
        return destination


class FakeStoryImageGenerator:
    def __init__(self) -> None:
        self.reference_image_path: Path | None = None
        self.job_dir: Path | None = None

    def generate_slides(
        self,
        reference_image_path: Path,
        job_dir: Path,
    ) -> list[MediaCandidate]:
        self.reference_image_path = reference_image_path
        self.job_dir = job_dir
        generated_dir = job_dir / "generated"
        generated_dir.mkdir(parents=True, exist_ok=True)
        media: list[MediaCandidate] = []
        roles = [
            SlideRole.STORY_MCDONALD,
            SlideRole.STORY_BUILDING_STORE,
            SlideRole.STORY_FIRST_FAILURE,
            SlideRole.STORY_DEEP_FAILURE,
            SlideRole.STORY_DROPRADAR,
            SlideRole.STORY_SUCCESS_COMIC,
        ]
        for index, role in enumerate(roles, start=1):
            path = generated_dir / f"generated_{index}.png"
            Image.new("RGB", (72, 128), (index * 20, 80, 120)).save(path)
            media.append(
                MediaCandidate(
                    source_account="ai_story",
                    source_id=f"ai:{index}",
                    local_path=path,
                    permalink="",
                    caption=role.value,
                    width=72,
                    height=128,
                    created_at="generated",
                )
            )
        return media


def test_type_3_outputs_skip_full_video_render():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            width=72,
            height=128,
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = FakeRenderer()

        source_hook = root / "source_hook.jpg"
        source_tool = root / "source_tool.jpg"
        Image.new("RGB", (72, 128), (120, 120, 120)).save(source_hook)
        Image.new("RGB", (72, 128), (80, 120, 160)).save(source_tool)
        hook_media = MediaCandidate(
            source_account="alpha",
            source_id="alpha:1",
            local_path=source_hook,
            permalink="",
            caption="",
            width=72,
            height=128,
            created_at="",
        )
        tool_media = MediaCandidate(
            source_account="tipo3_fondo",
            source_id="tipo3_fondo:1",
            local_path=source_tool,
            permalink="",
            caption="",
            width=72,
            height=128,
            created_at="",
        )
        plan = VideoPlan(
            chosen_account="alpha",
            video_type=VideoType.TYPE_3,
            language=Language.ES,
            slides=[
                SlidePlan(index=1, role=SlideRole.HOOK, text="Hook", media=hook_media),
                SlidePlan(
                    index=2,
                    role=SlideRole.TOOL_STORE,
                    text="Tool",
                    media=tool_media,
                    fixed_asset=True,
                ),
            ],
            used_media_ids=[hook_media.source_id],
        )

        video_path, script_path = service._render_outputs(plan, root / "outputs" / "job")

        assert video_path is None
        assert script_path.exists()
        assert service.renderer.write_script_called is True
        assert service.renderer.render_called is False
        assert service.renderer.render_slide_still_calls == [
            VideoType.TYPE_3,
            VideoType.TYPE_3,
        ]
        assert plan.slides[0].media.local_path.name == "slide_01.png"
        assert plan.slides[1].media.local_path.name == "slide_02.png"
        assert plan.slides[0].media.local_path.exists()
        assert plan.slides[1].media.local_path.exists()
        with Image.open(plan.slides[0].media.local_path) as rendered:
            assert rendered.format == "PNG"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_slide_normalization_does_not_mutate_shared_media_candidate():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            width=72,
            height=128,
        )
        renderer = FakeRenderer()
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = renderer

        source_path = root / "fixed_tip.jpg"
        Image.new("RGB", (72, 128), (120, 120, 120)).save(source_path)
        shared_media = MediaCandidate(
            source_account="fixed",
            source_id="fixed:tip3",
            local_path=source_path,
            permalink="",
            caption="",
            width=72,
            height=128,
            created_at="",
        )

        first_plan = VideoPlan(
            chosen_account="fixed",
            video_type=VideoType.TYPE_2,
            language=Language.EN,
            slides=[
                SlidePlan(
                    index=1,
                    role=SlideRole.TOOL_STORE,
                    text="First",
                    media=shared_media,
                    fixed_asset=True,
                )
            ],
            used_media_ids=[],
        )
        second_plan = VideoPlan(
            chosen_account="fixed",
            video_type=VideoType.TYPE_2,
            language=Language.EN,
            slides=[
                SlidePlan(
                    index=1,
                    role=SlideRole.TOOL_STORE,
                    text="Second",
                    media=shared_media,
                    fixed_asset=True,
                )
            ],
            used_media_ids=[],
        )

        service._render_outputs(first_plan, root / "outputs" / "job-a")
        service._render_outputs(second_plan, root / "outputs" / "job-b")

        assert renderer.render_slide_still_sources == [source_path, source_path]
        assert shared_media.local_path == source_path
        assert first_plan.slides[0].media.local_path.name == "slide_01.png"
        assert second_plan.slides[0].media.local_path.name == "slide_01.png"
        assert first_plan.slides[0].media.local_path.parent.name == "slides"
        assert second_plan.slides[0].media.local_path.parent.name == "slides"
        assert first_plan.slides[0].media.local_path != second_plan.slides[0].media.local_path
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_render_outputs_can_keep_slide_text_out_of_images():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        source_path = root / "source.jpg"
        Image.new("RGB", (72, 128), (10, 20, 30)).save(source_path)
        renderer = FakeRenderer()
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = replace(get_settings(), width=72, height=128)
        service.renderer = renderer
        plan = VideoPlan(
            chosen_account="alpha",
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            slides=[
                SlidePlan(
                    index=1,
                    role=SlideRole.HOOK,
                    text="Hook text",
                    media=MediaCandidate(
                        source_account="alpha",
                        source_id="one",
                        local_path=source_path,
                        permalink="",
                        caption="",
                        width=72,
                        height=128,
                        created_at="",
                    ),
                ),
            ],
        )

        service._render_outputs(
            plan,
            root / "outputs" / "job",
            embed_slide_text=False,
        )

        assert renderer.written_plan is plan
        assert renderer.render_slide_still_texts == [""]
        assert plan.slides[0].text == "Hook text"
        assert plan.slides[0].media.local_path.name == "slide_01.png"
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.parametrize("video_type", [VideoType.TYPE_1, VideoType.TYPE_2])
@pytest.mark.parametrize("embed_slide_text", [True, False])
def test_photo_hook_is_clean_but_text_is_preserved_for_delivery(
    tmp_path, video_type, embed_slide_text
):
    settings = replace(get_settings(), width=360, height=640)
    source_path = tmp_path / "source.png"
    source = Image.new("RGB", (360, 640), (25, 30, 35))
    source.save(source_path)
    media = MediaCandidate(
        source_account="alpha",
        source_id="source",
        local_path=source_path,
        permalink="",
        caption="",
        width=360,
        height=640,
        created_at="",
    )
    caption_text = "Octubre\nAprende a vender con tu tienda"
    hook_text = "Cómo empecé mi negocio\nsin tenerlo todo perfecto"
    plan = VideoPlan(
        chosen_account="alpha",
        video_type=video_type,
        language=Language.ES,
        # Deliberately put the hook second: its role determines what stays clean.
        slides=[
            SlidePlan(1, SlideRole.TIP1, caption_text, media),
            SlidePlan(2, SlideRole.HOOK, hook_text, media),
        ],
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.renderer = VideoRenderer(settings)

    _video, script_path = service._render_outputs(
        plan, tmp_path / "job", embed_slide_text=embed_slide_text,
    )

    with Image.open(plan.slides[1].media.local_path) as hook_image:
        assert ImageChops.difference(hook_image.convert("RGB"), source).getbbox() is None
    with Image.open(plan.slides[0].media.local_path) as caption_image:
        has_text = ImageChops.difference(caption_image.convert("RGB"), source).getbbox() is not None
        assert has_text is embed_slide_text
    assert plan.slides[1].text == hook_text
    assert plan.slides[0].text == caption_text
    assert hook_text in script_path.read_text(encoding="utf-8")
    assert media.local_path == source_path


def test_type_1_outputs_skip_full_video_render():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            width=72,
            height=128,
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = FakeRenderer()

        source_path = root / "source.jpg"
        Image.new("RGB", (72, 128), (120, 120, 120)).save(source_path)
        media = MediaCandidate(
            source_account="alpha",
            source_id="alpha:1",
            local_path=source_path,
            permalink="",
            caption="",
            width=72,
            height=128,
            created_at="",
        )
        plan = VideoPlan(
            chosen_account="alpha",
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            slides=[SlidePlan(index=1, role=SlideRole.HOOK, text="Hook", media=media)],
            used_media_ids=[media.source_id],
        )

        video_path, script_path = service._render_outputs(plan, root / "outputs" / "job")

        assert video_path is None
        assert script_path.exists()
        assert service.renderer.render_called is False
        assert service.renderer.write_script_called is True
        assert service.renderer.render_slide_still_calls == [VideoType.TYPE_1]
        assert plan.slides[0].media.local_path.name == "slide_01.png"
        assert plan.slides[0].media.local_path.exists()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_advice_type_4_needs_no_accounts_and_rotates_background_and_copy():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            r2_type_4_image_prefix="4",
            width=72,
            height=128,
        )
        r2_storage = Type4AdviceR2Storage(
            [
                R2Object(key="4/a.jpg", size=100, etag="a"),
                R2Object(key="4/b.jpg", size=110, etag="b"),
            ]
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.renderer = FakeRenderer()
        service.r2_storage = r2_storage

        spanish = service._create_video_locked(
            VideoRequest(
                chat_id=1,
                user_id=10,
                video_type=VideoType.ADVICE,
                language=Language.ES,
                account_inputs=[],
            )
        )
        english = service._create_video_locked(
            VideoRequest(
                chat_id=1,
                user_id=10,
                video_type=VideoType.ADVICE,
                language=Language.EN,
                account_inputs=[],
            )
        )

        assert service.renderer.advice_card_calls == [
            (Language.ES, AdviceBackground.BLACK),
            (Language.EN, AdviceBackground.WHITE),
        ]
        assert service.renderer.advice_card_rotation_indices == [0, 1]
        assert spanish.video_type == VideoType.ADVICE
        assert spanish.slides[0].media.local_path.exists()
        assert [slide.role for slide in spanish.slides] == [
            SlideRole.ADVICE_CARD,
            SlideRole.ADVICE_R2_CLEAN,
        ]
        assert spanish.slides[1].text == ""
        assert spanish.slides[1].media.source_id == "r2-type4:4/a.jpg"
        assert spanish.slides[1].media.local_path.name == "slide_02.png"
        with Image.open(spanish.slides[1].media.local_path) as clean_image:
            assert clean_image.format == "PNG"
            assert clean_image.size == (72, 128)
        assert english.slides[1].media.source_id == "r2-type4:4/b.jpg"
        assert r2_storage.listed_image_prefixes == ["4/", "4/"]
        assert r2_storage.downloaded_keys == ["4/a.jpg", "4/b.jpg"]
        assert spanish.social_copy.title == "la regla #1 no es perseguir visitas"
        assert english.social_copy.title == "before launching, separate signal from noise"
        assert spanish.social_copy.hook == (
            "un dropshipper millonario me contó la regla número #1 para vender fácilmente"
        )
        assert english.social_copy.hook == (
            "A millionaire dropshipper told me rule №1 for making over 30k a month"
        )
        assert spanish.social_copy.description
        assert len(spanish.social_copy.description) >= 1500
        assert "hook" in spanish.social_copy.description.lower()
        assert "Dropradar" in spanish.social_copy.description
        assert spanish.social_copy.hashtags == [
            "#dropshipping",
            "#productosganadores",
            "#ecommerce",
            "#shopify",
            "#dropradar",
        ]
        assert "Dropradar" in english.preview_text
        assert service.state.get_type_4_advice_phase(cycle_length=12) == 2
        assert service.state.peek_next_type_4_image_id(
            ["etag:a:100", "etag:b:110"]
        ) == ("etag:a:100", True)
        # The hook alternation survives a new StateStore and crosses languages.
        service.state = StateStore(settings.state_dir)
        for expected_hook in (
            "un dropshipper millonario me contó la regla número #1 para vender fácilmente",
            "un dropshipper millonario me contó la regla numero #1 para hacer más de 30k al mes",
        ):
            result = service._create_video_locked(
                VideoRequest(
                    chat_id=1,
                    user_id=10,
                    video_type=VideoType.ADVICE,
                    language=Language.ES,
                    account_inputs=[],
                )
            )
            assert result.social_copy.hook == expected_hook
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_type_4_r2_image_queue_uses_exact_prefix_dedup_and_bucket_fallback(
    tmp_path,
):
    storage = Type4AdviceR2Storage(
        [
            R2Object(key="40/outside.jpg", size=90, etag="outside"),
            R2Object(key="4-old/outside.jpg", size=90, etag="old"),
            R2Object(key="4/a.jpg", size=100, etag="shared"),
            R2Object(key="4/z-copy.jpg", size=100, etag="shared"),
            R2Object(key="4/b.jpg", size=110, etag="b"),
        ]
    )
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        r2_bucket="videos",
        r2_type_4_image_prefix="videos/4",
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.r2_storage = storage

    first = service._download_next_type_4_image_from_r2(tmp_path / "first")

    assert storage.listed_image_prefixes == ["videos/4/", "4/"]
    assert first.prefix == "4"
    assert first.media.source_id == "r2-type4:4/a.jpg"
    assert first.queue_ids == ("etag:shared:100", "etag:b:110")
    assert service.state.remember_type_4_image_choice(
        first.queue_id,
        list(first.queue_ids),
    ) is True

    second = service._download_next_type_4_image_from_r2(tmp_path / "second")

    assert second.media.source_id == "r2-type4:4/b.jpg"
    assert storage.downloaded_keys == ["4/a.jpg", "4/b.jpg"]


def test_type_4_exclusions_skip_saved_and_new_photos(tmp_path, monkeypatch):
    monkeypatch.setattr(
        service_module, "TYPE_4_EXCLUDED_R2_IMAGE_IDS",
        frozenset({"etag:excluded:100"}),
    )
    storage = Type4AdviceR2Storage([
        R2Object("4/a-excluded.jpg", 100, "excluded"),
        R2Object("4/b-pending.jpg", 110, "pending"),
        R2Object("4/priority/excluded-copy.jpg", 100, "excluded"),
        R2Object("4/priority/new.jpg", 120, "new"),
    ])
    settings = replace(get_settings(), state_dir=tmp_path / "state", r2_type_4_image_prefix="4")
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.r2_storage = storage
    saved_ids = ["etag:excluded:100", "etag:pending:110"]
    service.state.peek_next_type_4_image_id(saved_ids)

    first = service._download_next_type_4_image_from_r2(tmp_path / "first")
    assert service.state.remember_type_4_image_choice(first.queue_id, list(first.queue_ids))
    service._download_next_type_4_image_from_r2(tmp_path / "second")

    assert "etag:excluded:100" not in first.queue_ids
    assert storage.downloaded_keys == ["4/priority/new.jpg", "4/b-pending.jpg"]


@pytest.mark.parametrize(
    "queue_mode", ["empty", "existing", "legacy", "marked", "marked-without-date", "completed"],
)
def test_type_4_new_uploads_go_first_and_preserve_pending_photos(
    tmp_path,
    queue_mode,
):
    old_upload = datetime(2026, 9, 7, 12, tzinfo=timezone.utc)
    new_upload = datetime(2026, 9, 16, 15, tzinfo=timezone.utc)
    new_prefix = "4/priority" if queue_mode.startswith("marked") else "4"
    storage = Type4AdviceR2Storage(
        [
            R2Object("4/a-old.jpg", 100, "old-a", old_upload),
            R2Object(
                "4/b-old.jpg", 110, "old-b", old_upload + timedelta(seconds=1)
            ),
        ]
    )
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        state_dir=tmp_path / "state",
        r2_type_4_image_prefix="4",
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.r2_storage = storage
    if queue_mode != "empty":
        initial = service._download_next_type_4_image_from_r2(tmp_path / "initial")
        assert initial.media.source_id == "r2-type4:4/b-old.jpg"
        assert service.state.remember_type_4_image_choice(
            initial.queue_id,
            list(initial.queue_ids),
        )
    if queue_mode == "completed":
        last = service._download_next_type_4_image_from_r2(tmp_path / "last")
        assert last.media.source_id == "r2-type4:4/a-old.jpg"
        assert service.state.remember_type_4_image_choice(last.queue_id, list(last.queue_ids))

    first_uploaded_at = new_upload
    second_uploaded_at = new_upload + timedelta(seconds=1)
    if queue_mode == "marked-without-date":
        first_uploaded_at = second_uploaded_at = None
    storage.objects.extend(
        [
            R2Object(f"{new_prefix}/z-new-a.jpg", 120, "new-a", first_uploaded_at),
            R2Object(
                f"{new_prefix}/z-new-b.jpg", 130, "new-b", second_uploaded_at
            ),
            # A duplicate from the same upload must not consume a second turn.
            R2Object(
                f"{new_prefix}/z-new-copy.jpg", 130, "new-b", second_uploaded_at
            ),
        ]
    )
    if queue_mode == "legacy":
        # The previous version may already have appended today's batch.
        service.state._write_json(
            service.state._type_4_image_queue_path,
            {
                "order": [
                    "etag:old-a:100", "etag:old-b:110",
                    "etag:new-a:120", "etag:new-b:130",
                ],
                "remaining": ["etag:old-a:100", "etag:new-a:120", "etag:new-b:130"],
                "last_selected": "etag:old-b:110",
                "started": True,
            },
        )

    expected_keys = [f"{new_prefix}/z-new-b.jpg", f"{new_prefix}/z-new-a.jpg"]
    if queue_mode == "marked-without-date":
        expected_keys.reverse()
    if queue_mode in {"empty", "completed"}:
        expected_keys.append("4/b-old.jpg")
    expected_keys.append("4/a-old.jpg")
    for index, expected_key in enumerate(expected_keys):
        service.state = StateStore(settings.state_dir)
        selection = service._download_next_type_4_image_from_r2(
            tmp_path / f"job-{index}"
        )
        assert selection.media.source_id == f"r2-type4:{expected_key}"
        assert selection.queue_restarted is False
        # A failed or abandoned generation must leave the same photo next.
        retry = service._download_next_type_4_image_from_r2(
            tmp_path / f"retry-{index}"
        )
        assert retry.queue_id == selection.queue_id
        assert service.state.remember_type_4_image_choice(
            selection.queue_id,
            list(selection.queue_ids),
        )

    wrapped = service._download_next_type_4_image_from_r2(tmp_path / "wrapped")
    wrapped_key = "4/b-old.jpg" if queue_mode == "marked-without-date" else expected_keys[0]
    assert wrapped.media.source_id == f"r2-type4:{wrapped_key}"
    assert wrapped.queue_restarted is True


def test_type_4_r2_queue_and_advice_phase_do_not_advance_when_rendering_fails(
    tmp_path,
):
    class FailingAdviceRenderer(FakeRenderer):
        def render_advice_card(self, *args, **kwargs):
            raise RuntimeError("render failed")

    storage = Type4AdviceR2Storage(
        [R2Object(key="4/a.jpg", size=100, etag="a")]
    )
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        r2_type_4_image_prefix="4",
        width=72,
        height=128,
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.renderer = FailingAdviceRenderer()
    service.r2_storage = storage

    with pytest.raises(RuntimeError, match="render failed"):
        service._create_advice_card_locked(
            VideoRequest(
                chat_id=1,
                user_id=10,
                video_type=VideoType.ADVICE,
                language=Language.ES,
                account_inputs=[],
            )
        )

    assert service.state.get_type_4_advice_phase(
        cycle_length=ADVICE_ROTATION_CYCLE_LENGTH
    ) == 0
    assert service.state.peek_next_type_4_image_id(["etag:a:100"]) == (
        "etag:a:100",
        False,
    )


def test_type_4_generates_six_ai_slides_and_normalizes_original_reference():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            width=72,
            height=128,
        )
        reference = root / "reference.jpg"
        Image.new("RGB", (90, 120), (20, 40, 60)).save(reference)
        renderer = FakeRenderer()
        story_generator = FakeStoryImageGenerator()
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.script_generator = ScriptGenerator(service.state)
        service.renderer = renderer
        service.story_image_generator = story_generator
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_4,
            language=Language.ES,
            account_inputs=[],
            reference_image_path=reference,
        )

        result = service._create_story_carousel_locked(request)

        assert result.video_path is None
        assert result.video_type == VideoType.TYPE_4
        assert len(result.slides) == 7
        assert story_generator.reference_image_path == reference
        assert renderer.render_slide_still_calls == [VideoType.TYPE_4] * 7
        assert result.slides[-1].role == SlideRole.STORY_ORIGINAL_REFERENCE
        assert result.slides[-1].media.local_path.name == "slide_07.png"
        assert root / "outputs" / "users" / "1" in result.slides[-1].media.local_path.parents
        assert Image.open(result.slides[-1].media.local_path).size == (72, 128)
        assert result.slides[-1].media.local_path.read_bytes() != reference.read_bytes()
        assert service.state.get_last_social_choice(
            VideoType.TYPE_4,
            Language.ES,
        ) == "es_story_1"
        assert renderer.written_plan is not None
        assert renderer.written_plan.slides[0].text.startswith("Así pasé")
        assert renderer.written_plan.slides[4].text.startswith("Entonces encontré")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_type_4_renders_complete_english_story():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            width=72,
            height=128,
        )
        reference = root / "reference.jpg"
        Image.new("RGB", (90, 120), (20, 40, 60)).save(reference)
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.script_generator = ScriptGenerator(service.state)
        service.renderer = FakeRenderer()
        service.story_image_generator = FakeStoryImageGenerator()

        result = service._create_story_carousel_locked(
            VideoRequest(
                chat_id=1,
                user_id=1,
                video_type=VideoType.TYPE_4,
                language=Language.EN,
                account_inputs=[],
                reference_image_path=reference,
            )
        )

        assert result.language == Language.EN
        assert result.slides[0].text.startswith("This is how I went")
        assert result.slides[4].text.startswith("Then I found Dropradar")
        assert service.state.get_last_social_choice(
            VideoType.TYPE_4,
            Language.EN,
        ) == "en_story_1"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_type_4_downloads_reference_from_r2_when_no_photo_is_passed():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            r2_image_prefix="videos/imagenes",
            width=72,
            height=128,
        )
        renderer = FakeRenderer()
        story_generator = FakeStoryImageGenerator()
        r2_storage = FakeR2Storage()
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.script_generator = ScriptGenerator(service.state)
        service.renderer = renderer
        service.story_image_generator = story_generator
        service.r2_storage = r2_storage
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_4,
            language=Language.ES,
            account_inputs=[],
        )

        result = service._create_story_carousel_locked(request)

        assert result.video_type == VideoType.TYPE_4
        assert r2_storage.listed_image_prefix == "videos/imagenes"
        assert r2_storage.downloaded_key == "videos/imagenes/reference.jpg"
        assert story_generator.reference_image_path is not None
        assert story_generator.reference_image_path.name == "source.jpg"
        assert story_generator.reference_image_path.exists()
        assert result.chosen_account == "r2:videos/imagenes/reference.jpg"
        assert result.slides[-1].media.local_path.name == "slide_07.png"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_type_4_r2_reference_is_globally_consumed_across_users():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            r2_image_prefix="videos/imagenes",
            width=72,
            height=128,
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.script_generator = ScriptGenerator(service.state)
        service.renderer = FakeRenderer()
        service.story_image_generator = FakeStoryImageGenerator()
        service.r2_storage = FakeR2Storage()

        first_request = VideoRequest(
            chat_id=101,
            user_id=1,
            video_type=VideoType.TYPE_4,
            language=Language.ES,
            account_inputs=[],
        )
        second_request = VideoRequest(
            chat_id=202,
            user_id=2,
            video_type=VideoType.TYPE_4,
            language=Language.ES,
            account_inputs=[],
        )

        service._create_story_carousel_locked(first_request)
        with pytest.raises(ValueError, match="No quedan imagenes de referencia sin usar"):
            service._create_story_carousel_locked(second_request)

        used = service.state.read_used_media()
        assert "r2-story:videos/imagenes/reference.jpg" in used
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_type_4_falls_back_to_any_r2_image_when_configured_prefix_is_empty():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            r2_image_prefix="videos/imagenes",
            width=72,
            height=128,
        )
        renderer = FakeRenderer()
        story_generator = FakeStoryImageGenerator()
        r2_storage = PrefixFallbackR2Storage()
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.script_generator = ScriptGenerator(service.state)
        service.renderer = renderer
        service.story_image_generator = story_generator
        service.r2_storage = r2_storage
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_4,
            language=Language.ES,
            account_inputs=[],
        )

        result = service._create_story_carousel_locked(request)

        assert result.video_type == VideoType.TYPE_4
        assert r2_storage.listed_image_prefixes == ["videos/imagenes", ""]
        assert r2_storage.downloaded_key == "otra/carpeta/reference.jpg"
        assert result.chosen_account == "r2:otra/carpeta/reference.jpg"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_cartools_r2_image_queue_uses_exact_prefix_fifo_cycle_and_etag_dedup(
    tmp_path,
):
    storage = CartoolsR2Storage(
        [
            R2Object(key="videos/cartools-old/outside.jpg", size=90, etag="outside"),
            R2Object(key="videos/cartools/c.jpg", size=120, etag="c"),
            R2Object(key="videos/cartools/z-copy.jpg", size=100, etag="shared"),
            R2Object(key="videos/cartools/b.jpg", size=110, etag="b"),
            R2Object(key="videos/cartools/a.jpg", size=100, etag="shared"),
        ]
    )
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        r2_cartools_image_prefix="/videos/cartools/",
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.r2_storage = storage

    selected: list[str] = []
    restarted: list[bool] = []
    for index in range(4):
        selection = service._download_next_cartools_image_from_r2(
            tmp_path / f"job-{index}"
        )
        selected.append(selection.media.source_id)
        restarted.append(selection.queue_restarted)
        assert service.state.remember_cartools_image_choice(
            selection.queue_id,
            list(selection.queue_ids),
        )

    assert storage.listed_image_prefixes == ["videos/cartools/"] * 4
    assert storage.downloaded_keys == [
        "videos/cartools/a.jpg",
        "videos/cartools/b.jpg",
        "videos/cartools/c.jpg",
        "videos/cartools/a.jpg",
    ]
    assert "videos/cartools/z-copy.jpg" not in storage.downloaded_keys
    assert "videos/cartools-old/outside.jpg" not in storage.downloaded_keys
    assert selected == [
        "r2-cartools:videos/cartools/a.jpg",
        "r2-cartools:videos/cartools/b.jpg",
        "r2-cartools:videos/cartools/c.jpg",
        "r2-cartools:videos/cartools/a.jpg",
    ]
    assert restarted == [False, False, False, True]


@pytest.mark.parametrize("marked", [True, False])
def test_cartools_r2_prioritizes_new_upload_batch_then_resumes_pending_images(
    tmp_path, marked,
):
    old_upload = datetime(2026, 8, 30, 9, 32, tzinfo=timezone.utc)
    new_upload = datetime(2026, 9, 10, 8, 22, tzinfo=timezone.utc)
    new_prefix = "cartools/priority" if marked else "cartools"
    storage = CartoolsR2Storage(
        [
            R2Object(
                key="cartools/old-a.jpg",
                size=100,
                etag="old-a",
                last_modified=old_upload,
            ),
            R2Object(
                key="cartools/old-b.jpg",
                size=110,
                etag="old-b",
                last_modified=old_upload + timedelta(seconds=1),
            ),
        ]
    )
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        r2_cartools_image_prefix="cartools",
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.r2_storage = storage

    initial = service._download_next_cartools_image_from_r2(tmp_path / "initial")
    assert initial.media.source_id == "r2-cartools:cartools/old-a.jpg"
    assert service.state.remember_cartools_image_choice(
        initial.queue_id,
        list(initial.queue_ids),
    )

    storage.objects.extend(
        [
            R2Object(
                key=f"{new_prefix}/new-a.jpg",
                size=120,
                etag="new-a",
                last_modified=None if marked else new_upload,
            ),
            R2Object(
                key=f"{new_prefix}/new-b.jpg",
                size=130,
                etag="new-b",
                last_modified=None if marked else new_upload + timedelta(seconds=1),
            ),
        ]
    )
    # Simulate a deployed queue that has already listed the new objects using
    # the previous append-at-the-end behavior. Upload timestamps still let the
    # new implementation recover the batch and move it to the front once.
    service.state._write_json(
        service.state._cartools_image_queue_path,
        {
            "order": [
                "etag:old-a:100",
                "etag:old-b:110",
                "etag:new-a:120",
                "etag:new-b:130",
            ],
            "remaining": [
                "etag:old-b:110",
                "etag:new-a:120",
                "etag:new-b:130",
            ],
            "last_selected": "etag:old-a:100",
            "started": True,
        },
    )
    selected: list[str] = []
    restarted: list[bool] = []
    for index in range(4):
        selection = service._download_next_cartools_image_from_r2(
            tmp_path / f"after-upload-{index}"
        )
        selected.append(selection.media.source_id)
        restarted.append(selection.queue_restarted)
        assert service.state.remember_cartools_image_choice(
            selection.queue_id,
            list(selection.queue_ids),
        )

    assert selected == [
        f"r2-cartools:{new_prefix}/new-a.jpg",
        f"r2-cartools:{new_prefix}/new-b.jpg",
        "r2-cartools:cartools/old-b.jpg",
        "r2-cartools:cartools/old-a.jpg",
    ]
    assert restarted == [False, False, False, True]


def test_cartools_r2_falls_back_when_prefix_repeats_bucket_name(tmp_path):
    storage = CartoolsR2Storage(
        [R2Object(key="cartools/911.jpeg", size=123, etag="911")]
    )
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        r2_bucket="videos",
        r2_cartools_image_prefix="videos/cartools",
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.r2_storage = storage

    selection = service._download_next_cartools_image_from_r2(tmp_path / "job")

    assert storage.listed_image_prefixes == ["videos/cartools/", "cartools/"]
    assert storage.downloaded_keys == ["cartools/911.jpeg"]
    assert selection.prefix == "cartools"
    assert selection.media.source_id == "r2-cartools:cartools/911.jpeg"


def test_r2_quality_exclusions_skip_copies_and_keep_pending_queue_order(tmp_path, monkeypatch):
    excluded = frozenset({"etag:weak:100", "etag:weak-priority:100"})
    monkeypatch.setattr(service_module, "CARTOOLS_EXCLUDED_R2_IMAGE_IDS", excluded)
    monkeypatch.setattr(service_module, "TYPE_5_EXCLUDED_R2_IMAGE_IDS", excluded)
    monkeypatch.setattr(service_module.random, "sample", lambda images, *, k: images[:k])

    old_upload = datetime(2026, 11, 1, tzinfo=timezone.utc)
    type_5_prefix = "tipo4/imagenstipo4"
    type_5_catalog = [f"{type_5_prefix}/catalog-{index}.jpg" for index in range(3)]
    type_5_priority = f"{type_5_prefix}/priority/approved.jpg"
    storage = CartoolsR2Storage([
        R2Object("cartools/a-consumed.jpg", 100, "consumed", old_upload),
        R2Object("cartools/b-excluded.jpg", 100, "weak", old_upload),
        R2Object("cartools/c-pending.jpg", 100, "pending", old_upload),
        R2Object(
            "cartools/d-pending.jpg", 100, "later", old_upload + timedelta(days=1),
        ),
        R2Object("cartools/priority/excluded-copy.jpg", 100, "weak", old_upload),
        R2Object(
            "cartools/priority/excluded.jpg", 100, "weak-priority", old_upload + timedelta(days=2),
        ),
        *(R2Object(key, 100, f"catalog-{index}") for index, key in enumerate(type_5_catalog)),
        R2Object(f"{type_5_prefix}/excluded.jpg", 100, "weak"),
        R2Object(f"{type_5_prefix}/priority/excluded-copy.jpg", 100, "weak"),
        R2Object(f"{type_5_prefix}/priority/excluded.jpg", 100, "weak-priority"),
        R2Object(type_5_priority, 100, "approved"),
    ])
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = replace(
        get_settings(),
        state_dir=tmp_path / "state",
        r2_cartools_image_prefix="cartools",
        r2_type_5_image_prefix=type_5_prefix,
    )
    service.state = StateStore(service.settings.state_dir)
    service.r2_storage = storage
    saved_ids = ["etag:consumed:100", "etag:weak:100", "etag:pending:100", "etag:later:100"]
    assert service.state.peek_next_cartools_image_id(saved_ids) == (saved_ids[0], False)
    assert service.state.remember_cartools_image_choice(saved_ids[0], saved_ids)

    tools = service._download_next_cartools_image_from_r2(tmp_path / "tools-first")
    assert service.state.remember_cartools_image_choice(tools.queue_id, list(tools.queue_ids))
    service._download_next_cartools_image_from_r2(tmp_path / "tools-second")
    assert tools.queue_ids == ("etag:consumed:100", "etag:pending:100", "etag:later:100")

    type_5 = service._download_type_5_images_from_r2(tmp_path / "type-5-first")
    assert type_5.priority_ids == ["etag:approved:100"]
    service.state.remember_type_5_priority_image_choices(type_5.priority_ids)
    service._download_type_5_images_from_r2(tmp_path / "type-5-second")

    assert storage.downloaded_keys == [
        "cartools/c-pending.jpg", "cartools/d-pending.jpg",
        type_5_priority, *type_5_catalog[:2], *type_5_catalog,
    ]


def test_cartools_queues_do_not_advance_when_rendering_fails(
    tmp_path,
    monkeypatch,
):
    backgrounds: list[MediaCandidate] = []
    for index in range(4):
        path = tmp_path / f"failed-background-{index}.jpg"
        Image.new("RGB", (90, 160), (index * 20, 40, 60)).save(path)
        backgrounds.append(
            MediaCandidate(
                source_account="tipo3_fondo",
                source_id=f"tipo3_fondo:{index}",
                local_path=path,
                permalink=f"asset://{path.name}",
                caption=path.stem,
                width=90,
                height=160,
                created_at="fixed",
            )
        )

    class CartoolsSelector:
        def type_3_backgrounds(self):
            return tuple(backgrounds)

    class FailingRenderer(FakeRenderer):
        def render_slide_still(self, slide, video_type):
            raise RuntimeError("render failed")

    allowed_background_names = tuple(
        background.local_path.name for background in backgrounds[:2]
    )
    monkeypatch.setattr(
        "app.service.CAR_TOOLS_BACKGROUND_FILES",
        allowed_background_names,
    )

    storage = CartoolsR2Storage(
        [
            R2Object(key="videos/cartools/a.jpg", size=100, etag="a"),
            R2Object(key="videos/cartools/b.jpg", size=110, etag="b"),
        ]
    )
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        r2_cartools_image_prefix="videos/cartools",
        width=72,
        height=128,
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.selector = CartoolsSelector()
    service.renderer = FailingRenderer()
    service.r2_storage = storage
    request = VideoRequest(
        chat_id=1,
        user_id=2,
        video_type=VideoType.TOOLS,
        language=Language.ES,
        account_inputs=[],
    )

    with pytest.raises(RuntimeError, match="render failed"):
        service._create_video_locked(request)

    selection = service._download_next_cartools_image_from_r2(tmp_path / "retry")
    assert selection.media.source_id == "r2-cartools:videos/cartools/a.jpg"
    assert selection.queue_restarted is False
    assert service.state.peek_next_cartools_background_id(
        list(allowed_background_names)
    ) == (allowed_background_names[0], False)
    assert not (settings.state_dir / "cartools_social_copy_queue.json").exists()


def test_car_tools_plan_uses_only_allowlist_and_its_own_rotation(
    tmp_path,
    monkeypatch,
):
    backgrounds: list[MediaCandidate] = []
    for index in range(5):
        path = tmp_path / f"background-{index}.jpg"
        Image.new("RGB", (90, 160), (index * 20, 40, 60)).save(path)
        backgrounds.append(
            MediaCandidate(
                source_account="tipo3_fondo",
                source_id=f"tipo3_fondo:{index}",
                local_path=path,
                permalink=f"asset://{path.name}",
                caption=path.stem,
                width=90,
                height=160,
                created_at="fixed",
            )
        )

    class CartoolsSelector:
        def type_3_backgrounds(self):
            return tuple(backgrounds)

    allowed_background_names = (
        backgrounds[1].local_path.name,
        backgrounds[3].local_path.name,
    )
    monkeypatch.setattr(
        "app.service.CAR_TOOLS_BACKGROUND_FILES",
        allowed_background_names,
    )

    storage = CartoolsR2Storage(
        [R2Object(key="videos/cartools/closing.jpg", size=123, etag="closing")]
    )
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        r2_cartools_image_prefix="videos/cartools",
        width=72,
        height=128,
    )
    renderer = FakeRenderer()
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.selector = CartoolsSelector()
    service.renderer = renderer
    service.r2_storage = storage

    result = service._create_video_locked(
        VideoRequest(
            chat_id=1,
            user_id=2,
            video_type=VideoType.TOOLS,
            language=Language.ES,
            account_inputs=[],
        )
    )

    assert result.video_type == VideoType.TOOLS
    expected_social_copies = car_tools_social_copies()
    assert result.social_copy == expected_social_copies[0]
    assert result.social_copy.messages == expected_social_copies[0].messages
    assert result.social_copy.messages[0] == CAR_TOOLS_HOOK
    assert len(result.social_copy.messages) == 3
    assert [slide.role for slide in result.slides] == list(CAR_TOOLS_ROLES)
    assert renderer.render_slide_still_sources[:5] == [backgrounds[1].local_path] * 5
    assert renderer.render_slide_still_calls == [VideoType.TOOLS] * 6
    assert all(renderer.render_slide_still_texts[:5])
    assert renderer.render_slide_still_texts[-1] == ""
    assert all(slide.fixed_asset for slide in result.slides[:5])
    assert result.slides[4].role == SlideRole.CAR_TOOL_MIDGT
    assert result.slides[4].text == "5. miDGT\nLleva tu carnet en el móvil y consulta tus puntos"
    assert "miDGT" in result.preview_text
    assert "miDGT" in result.social_copy.description
    assert "miDGT" in publication_context(result)["entities"]
    assert result.slides[-1].fixed_asset is False
    assert result.slides[-1].role == SlideRole.CAR_TOOL_R2
    assert result.slides[-1].text == ""
    assert result.slides[-1].media.source_account == "r2_cartools"
    assert result.slides[-1].media.source_id == (
        "r2-cartools:videos/cartools/closing.jpg"
    )
    assert result.slides[-1].media.local_path.name == "slide_06.png"
    assert storage.listed_image_prefixes == ["videos/cartools/"]
    assert service.state.peek_next_cartools_background_id(
        list(allowed_background_names)
    ) == (allowed_background_names[1], False)
    assert not (settings.state_dir / "type3_background_queue.json").exists()
    assert service.state.get_next_type_3_background_ids(
        [background.source_id for background in backgrounds],
        count=4,
    ) == [
        "tipo3_fondo:0",
        "tipo3_fondo:1",
        "tipo3_fondo:2",
        "tipo3_fondo:3",
    ]
    assert service.state.peek_next_cartools_image_id(
        ["etag:closing:123"]
    ) == ("etag:closing:123", True)

    second_result = service._create_video_locked(
        VideoRequest(
            chat_id=1,
            user_id=2,
            video_type=VideoType.TOOLS,
            language=Language.ES,
            account_inputs=[],
        )
    )

    assert second_result.social_copy == expected_social_copies[1]
    assert second_result.social_copy.title != result.social_copy.title
    assert second_result.social_copy.description != result.social_copy.description
    assert service.state.peek_next_cartools_social_copy_id(
        list(CAR_TOOLS_SOCIAL_COPY_IDS)
    ) == (CAR_TOOLS_SOCIAL_COPY_IDS[2], False)
    assert renderer.render_slide_still_sources[6:11] == [
        backgrounds[3].local_path
    ] * 5
    assert all(
        source not in {backgrounds[0].local_path, backgrounds[2].local_path}
        for source in renderer.render_slide_still_sources[:5]
        + renderer.render_slide_still_sources[6:11]
    )
    assert service.state.peek_next_cartools_background_id(
        list(allowed_background_names)
    ) == (allowed_background_names[0], True)


def test_car_tools_rejects_an_incomplete_selected_background_catalog(
    tmp_path,
    monkeypatch,
):
    available_path = tmp_path / "available.jpg"
    Image.new("RGB", (90, 160), (20, 40, 60)).save(available_path)
    available = MediaCandidate(
        source_account="tipo3_fondo",
        source_id="tipo3_fondo:0",
        local_path=available_path,
        permalink="asset://available.jpg",
        caption="available",
        width=90,
        height=160,
        created_at="fixed",
    )

    class CartoolsSelector:
        def type_3_backgrounds(self):
            return (available,)

    class UntouchedStorage:
        is_configured = True

        def list_images(self, prefix):
            raise AssertionError("R2 must not be queried when a background is missing")

    monkeypatch.setattr(
        "app.service.CAR_TOOLS_BACKGROUND_FILES",
        ("available.jpg", "missing.jpg"),
    )
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.selector = CartoolsSelector()
    service.renderer = FakeRenderer()
    service.r2_storage = UntouchedStorage()

    with pytest.raises(ValueError, match=r"missing\.jpg"):
        service._create_video_locked(
            VideoRequest(
                chat_id=1,
                user_id=2,
                video_type=VideoType.TOOLS,
                language=Language.ES,
                account_inputs=[],
            )
        )

    assert not (settings.state_dir / "cartools_background_queue.json").exists()


def test_type_5_uses_three_random_clean_photos_and_rotates_social_copy(monkeypatch):
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            r2_type_5_image_prefix="tipo4/imagenstipo4",
            width=72,
            height=128,
        )
        r2_storage = Type5R2Storage()
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        renderer = FakeRenderer()
        service.renderer = renderer
        service.r2_storage = r2_storage
        fixed_media = service._build_type_5_dropradar_media()
        sampled_batches: list[tuple[list[str], int]] = []

        def choose_last_three(images, *, k):
            sampled_batches.append(([image.key for image in images], k))
            return list(images[-k:])

        monkeypatch.setattr("app.service.random.sample", choose_last_three)

        assert fixed_media.width == 1344
        assert fixed_media.height == 2390

        result = service._create_type_5_carousel_locked(
            VideoRequest(
                chat_id=1,
                user_id=1,
                video_type=VideoType.TYPE_5,
                language=Language.ES,
                account_inputs=[],
            )
        )

        assert result.video_type == VideoType.TYPE_5
        assert r2_storage.listed_image_prefixes == ["tipo4/imagenstipo4/"]
        assert r2_storage.downloaded_keys == [
            f"tipo4/imagenstipo4/{index:02d}.jpg"
            for index in range(4, 7)
        ]
        assert sampled_batches[0][1] == 3
        assert len(sampled_batches[0][0]) == 6
        assert len(result.slides) == 4
        assert [slide.media.source_account for slide in result.slides] == [
            "r2_type_5",
            "r2_type_5",
            "r2_type_5",
            "fixed",
        ]
        assert result.slides[3].media.source_id == "fixed:imagen6"
        assert result.slides[3].media.caption == TYPE_5_DROPRADAR_FIXED_IMAGE_NAME
        assert result.slides[3].media.width == 72
        assert result.slides[3].media.height == 128
        assert result.slides[0].text == "Top negocios para jubilar a tus padres 🫡"
        assert result.slides[1].text.startswith("Traiding 2/10 ❌")
        assert result.slides[2].text.startswith("Clipping 4/10 ❌")
        assert result.slides[3].text.startswith("AI + Dropshipping 10/10 ✅")
        assert all(slide.media.local_path.exists() for slide in result.slides)
        assert result.separate_slide_text is True
        assert renderer.render_slide_still_texts == ["", "", "", ""]

        second = service._create_type_5_carousel_locked(
            VideoRequest(
                chat_id=1,
                user_id=1,
                video_type=VideoType.TYPE_5,
                language=Language.ES,
                account_inputs=[],
            )
        )

        assert second.social_copy.title != result.social_copy.title
        assert second.social_copy.description != result.social_copy.description
        assert second.slides[1].text.startswith("Amazon FBA 3/10 ❌")
        assert second.slides[2].text.startswith("Print on demand 2/10 ❌")
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.parametrize("video_type,render_error", [
    (VideoType.PARKEZ, None),
    (VideoType.PARKEZ_MODE3, None),
    (VideoType.PARKEZ_MODE3, RuntimeError),
    (VideoType.PARKEZ_MODE3, OSError),
])
def test_parkez_binds_four_texts_but_renders_every_image_clean(video_type, render_error):
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            width=72,
            height=128,
        )
        source_media = []
        for index in range(1, 4):
            path = root / f"source_{index}.jpg"
            Image.new("RGB", (90, 160), (index * 20, 40, 60)).save(path)
            source_media.append(
                MediaCandidate(
                    source_account="alpha",
                    source_id=f"alpha:{index}",
                    local_path=path,
                    permalink="",
                    caption="",
                    width=90,
                    height=160,
                    created_at="",
                )
            )
        expected_gender = (
            VideoGender.MALE if video_type == VideoType.PARKEZ_MODE3 else VideoGender.FEMALE
        )
        fixed_id = f"fixed:parkez:{expected_gender.value}"
        fixed_path = root / f"parkez_{expected_gender.value}.png"
        Image.new("RGB", (90, 120), (180, 80, 140)).save(fixed_path)
        fixed_media = MediaCandidate(
            source_account="fixed",
            source_id=fixed_id,
            local_path=fixed_path,
            permalink="",
            caption=fixed_path.name,
            width=90,
            height=120,
            created_at="fixed",
        )

        class ParkEzCollector:
            def collect_one(self, username, *, max_posts=None):
                assert username == "alpha"
                return list(source_media)

        class ParkEzSelector:
            def __init__(self):
                self.genders = []

            def create_plan(self, catalog, video_type, language, *, gender):
                self.genders.append(gender)
                roles = (
                    SlideRole.HOOK,
                    SlideRole.TIP1,
                    SlideRole.TIP2,
                    SlideRole.PARKEZ_PROMO,
                )
                media = [*source_media, fixed_media]
                return VideoPlan(
                    chosen_account="alpha",
                    video_type=video_type,
                    language=language,
                    slides=[
                        SlidePlan(
                            index=index,
                            role=role,
                            text="",
                            media=item,
                            fixed_asset=index == 4,
                        )
                        for index, (role, item) in enumerate(
                            zip(roles, media, strict=True),
                            start=1,
                        )
                    ],
                    used_media_ids=[item.source_id for item in source_media],
                )

        selector = ParkEzSelector()
        renderer = FakeRenderer()
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.collector = ParkEzCollector()
        service.selector = selector
        service.renderer = renderer

        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=video_type,
            language=Language.EN if video_type == VideoType.PARKEZ_MODE3 else Language.ES,
            account_inputs=["alpha"],
            gender=VideoGender.FEMALE,
            separate_slide_text=False,
        )
        package = build_parkez_mode3_script(service.state)
        if render_error:
            render = renderer.render_slide_still

            def fail_render(*args, **kwargs):
                raise render_error("render failed")

            renderer.render_slide_still = fail_render
            with pytest.raises(render_error, match="render failed"):
                service._create_video_locked(request)
            assert not service.state.any_media_used([item.source_id for item in source_media])
            assert build_parkez_mode3_script(service.state) == package
            renderer.render_slide_still = render

        result = service._create_video_locked(request)

        assert selector.genders == [expected_gender] * (2 if render_error else 1)
        assert result.video_type == video_type
        assert result.language == Language.ES
        assert len(result.slides) == 4
        assert result.slides[-1].media.source_id == fixed_id
        assert all(slide.text for slide in result.slides)
        assert "ParkEz" in result.slides[-1].text
        if video_type == VideoType.PARKEZ_MODE3:
            assert [slide.text for slide in result.slides] == package.ordered_slides
            assert result.social_copy == package.social_copy
            next_package = build_parkez_mode3_script(service.state)
            assert next_package.social_copy.title != result.social_copy.title
            assert next_package.social_copy.description != result.social_copy.description
        else:
            assert result.social_copy.messages == []
        assert result.separate_slide_text is True
        assert renderer.render_slide_still_texts == ["", "", ""]
        assert result.slides[-1].media.local_path == fixed_path
        assert result.slides[-1].media.width == 90
        assert result.slides[-1].media.height == 120
        assert service.state.any_media_used(
            [item.source_id for item in source_media]
        )
        assert not service.state.is_media_used(fixed_id)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_type_5_generates_english_chat_text_and_social_copy():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            r2_type_5_image_prefix="tipo4/imagenstipo4",
            width=72,
            height=128,
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.renderer = FakeRenderer()
        service.r2_storage = Type5R2Storage()

        result = service._create_type_5_carousel_locked(
            VideoRequest(
                chat_id=1,
                user_id=1,
                video_type=VideoType.TYPE_5,
                language=Language.EN,
                account_inputs=[],
            )
        )

        assert result.language == Language.EN
        assert result.slides[0].text == "Top businesses to retire your parents 🫡"
        assert result.slides[1].text.startswith("Trading 2/10 ❌")
        assert result.slides[2].text.startswith("Clipping 4/10 ❌")
        assert result.slides[3].text.startswith("AI + Dropshipping 10/10 ✅")
        assert result.social_copy.title == "Three online businesses compared honestly"
        assert "#onlinebusiness" in result.social_copy.hashtags
        assert result.separate_slide_text is True
        assert service.renderer.render_slide_still_texts == ["", "", "", ""]
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.parametrize("languages", [
    (Language.ES,) * 6,
    (Language.EN,) * 6,
    (Language.ES, Language.EN) * 3,
])
def test_type_5_rotates_five_businesses_across_restarts_and_languages(tmp_path, languages):
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        width=72,
        height=128,
    )
    expected_pairs = [
        (SlideRole.TYPE_5_TRADING, SlideRole.TYPE_5_CLIPPING),
        (SlideRole.TYPE_5_AMAZON_FBA, SlideRole.TYPE_5_PRINT_ON_DEMAND),
        (SlideRole.TYPE_5_AFFILIATE_MARKETING, SlideRole.TYPE_5_TRADING),
        (SlideRole.TYPE_5_CLIPPING, SlideRole.TYPE_5_AMAZON_FBA),
        (SlideRole.TYPE_5_PRINT_ON_DEMAND, SlideRole.TYPE_5_AFFILIATE_MARKETING),
    ]
    seen_roles = []
    for index, language in enumerate(languages):
        # Recreate the service to verify that the next pair survives restarts.
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.renderer = FakeRenderer()
        service.r2_storage = Type5R2Storage()
        result = service._create_video_locked(VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_5,
            language=language,
            account_inputs=[],
        ))

        pair = expected_pairs[index % len(expected_pairs)]
        roles = [SlideRole.HOOK, *pair, SlideRole.TYPE_5_AI_DROPSHIPPING]
        assert [slide.role for slide in result.slides] == roles
        assert len(set(pair)) == 2
        texts = type_5_slide_texts(language)
        assert [slide.text for slide in result.slides] == [texts[role] for role in roles]
        assert result.preview_text == "\n\n".join(texts[role] for role in roles)
        assert result.social_copy == type_5_social_copies(language, pair)[index]
        assert result.slides[-1].media.source_id == "fixed:imagen6"
        assert result.separate_slide_text is True
        assert service.renderer.render_slide_still_texts == ["", "", "", ""]
        assert service.renderer.written_plan is not None
        assert [slide.role for slide in service.renderer.written_plan.slides] == roles
        if index < len(expected_pairs):
            seen_roles.extend(pair)

    assert len(set(seen_roles)) == 5
    assert all(seen_roles.count(role) == 2 for role in set(seen_roles))


@pytest.mark.parametrize("failure_stage", ["download", "render"])
def test_type_5_failure_does_not_consume_business_pair(tmp_path, monkeypatch, failure_stage):
    settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        width=72,
        height=128,
    )
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = settings
    service.state = StateStore(settings.state_dir)
    service.renderer = FakeRenderer()
    service.r2_storage = Type5R2Storage()
    request = VideoRequest(
        chat_id=1,
        user_id=1,
        video_type=VideoType.TYPE_5,
        language=Language.EN,
        account_inputs=[],
    )

    def fail(*args, **kwargs):
        raise RuntimeError("generation failed")

    with monkeypatch.context() as failure_patch:
        if failure_stage == "download":
            failure_patch.setattr(service.r2_storage, "download", fail)
        else:
            failure_patch.setattr(service.renderer, "render_slide_still", fail)
        with pytest.raises(RuntimeError, match="generation failed"):
            service._create_video_locked(request)

    service.state = StateStore(settings.state_dir)
    result = service._create_video_locked(replace(request, language=Language.ES))
    assert [slide.role for slide in result.slides[1:3]] == [
        SlideRole.TYPE_5_TRADING, SlideRole.TYPE_5_CLIPPING,
    ]
    assert result.social_copy == type_5_social_copies(Language.ES)[0]


@pytest.mark.parametrize("failure_stage", ["render", "log"])
def test_type_5_prioritizes_each_new_photo_once_before_resuming_random_selection(
    tmp_path, monkeypatch, failure_stage,
):
    prefix = "tipo4/imagenstipo4"
    old = [f"{prefix}/catalog-{index}.jpg" for index in range(3)]
    new = [f"{prefix}/priority/new-{index}.jpg" for index in range(4)]
    storage = CartoolsR2Storage([
        *(R2Object(key, 100, f"image-{index}") for index, key in enumerate([*old, *new])),
        R2Object(f"{prefix}/priority/duplicate.jpg", 100, "image-0"),
        R2Object(f"{prefix}-old/outside.jpg", 100, "outside"),
    ])
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = replace(
        get_settings(),
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        outputs_dir=tmp_path / "outputs",
        state_dir=tmp_path / "state",
        r2_type_5_image_prefix=prefix,
        width=72,
        height=128,
    )
    service.state = StateStore(service.settings.state_dir)
    service.renderer = FakeRenderer()
    service.r2_storage = storage
    service._job_lock = Lock()
    request = VideoRequest(
        chat_id=1,
        user_id=1,
        video_type=VideoType.TYPE_5,
        language=Language.ES,
        account_inputs=[],
    )
    sampled_batches = []

    def sample(images, *, k):
        sampled_batches.append(([image.key for image in images], k))
        return images[:k]

    def fail(*args, **kwargs):
        raise RuntimeError("generation failed")

    monkeypatch.setattr("app.service.random.sample", sample)
    with monkeypatch.context() as failure_patch:
        if failure_stage == "render":
            failure_patch.setattr(service.renderer, "render_slide_still", fail)
        else:
            failure_patch.setattr(service.state, "log_job", fail)
        with pytest.raises(RuntimeError, match="generation failed"):
            service.create_video(request)
    assert storage.downloaded_keys == new[:3]

    started = Barrier(2)

    def make_concurrent_request():
        started.wait(timeout=5)
        return service.create_video(request)

    service.state = StateStore(service.settings.state_dir)
    with ThreadPoolExecutor(max_workers=2) as executor:
        requests = [executor.submit(make_concurrent_request) for _ in range(2)]
        for pending in requests:
            pending.result(timeout=10)
    assert storage.downloaded_keys[3:] == [*new, *old[:2]]

    service.state = StateStore(service.settings.state_dir)
    service.create_video(request)
    assert storage.downloaded_keys[-3:] == old

    assert sampled_batches == [(old, 2), ([*old, *new], 3)]


def test_type_5_requires_three_images_in_its_own_prefix():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            r2_type_5_image_prefix="tipo4/imagenstipo4",
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.r2_storage = Type5R2Storage(count=2)

        with pytest.raises(ValueError, match="al menos tres imagenes diferentes"):
            service._download_type_5_images_from_r2(root / "job")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_type_5_deduplicates_identical_r2_copies_by_etag():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            state_dir=root / "state",
            r2_type_5_image_prefix="tipo4/imagenstipo4",
        )
        storage = DuplicateType5R2Storage()
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(settings.state_dir)
        service.r2_storage = storage

        media = service._download_type_5_images_from_r2(root / "job").media

        assert len(media) == 3
        assert "tipo4/imagenstipo4/a (1).jpg" not in storage.downloaded_keys
        assert len(storage.downloaded_keys) == 3
        assert len(set(storage.downloaded_keys)) == 3
        assert set(storage.downloaded_keys) <= {
            "tipo4/imagenstipo4/a.jpg",
            "tipo4/imagenstipo4/b.jpg",
            "tipo4/imagenstipo4/c.jpg",
            "tipo4/imagenstipo4/d.jpg",
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_create_template_video_picks_video_from_configured_folder():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        source_dir = root / "template_videos"
        source_dir.mkdir()
        chosen = source_dir / "source.mp4"
        chosen.write_bytes(b"fake")
        (source_dir / "notes.txt").write_text("ignored", encoding="utf-8")
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            template_videos_dir=source_dir,
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = FakeRenderer()
        service.state = StateStore(root / "state")
        service._job_lock = Lock()

        result = service.create_template_video()

        assert result.video_path.exists()
        assert result.social_copy.title
        assert 4 <= len(result.social_copy.hashtags) <= 6
        assert "#dropshipping" in result.social_copy.hashtags
        assert result.social_copy.hashtag_line.startswith("#")
        assert service.renderer.template_input_video == chosen
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_create_template_video_can_render_english_version(monkeypatch):
    monkeypatch.setattr("app.service.random.choice", lambda values: values[0])
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        source_dir = root / "template_videos"
        source_dir.mkdir()
        (source_dir / "source.mp4").write_bytes(b"fake")
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            template_videos_dir=source_dir,
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = FakeRenderer()
        service.state = StateStore(root / "state")
        service._job_lock = Lock()

        result = service.create_template_video(language=Language.EN)

        assert result.video_path.exists()
        assert service.renderer.template_language == Language.EN
        assert result.social_copy.title
        assert 4 <= len(result.social_copy.hashtags) <= 6
        assert "#dropshipping" in result.social_copy.hashtags
        assert "herramientas" not in result.social_copy.title.lower()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_create_template_video_downloads_from_r2_when_configured(monkeypatch):
    monkeypatch.setattr("app.service.random.choice", lambda values: values[0])
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            r2_input_prefix="fallback-prefix",
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = FakeRenderer()
        service.r2_storage = FakeR2Storage()
        service.state = StateStore(root / "state")
        service._job_lock = Lock()

        result = service.create_template_video("campaign-a")

        assert result.video_path.exists()
        assert result.social_copy.hashtag_line.startswith("#")
        assert service.r2_storage.listed_prefix == "campaign-a"
        assert service.r2_storage.downloaded_key == "videos/source.mp4"
        assert service.renderer.template_input_video is not None
        assert service.renderer.template_input_video.read_bytes() == b"r2-video"

        service.create_template_video("campaign-a")
        assert service.r2_storage.download_count == 1
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_r2_template_queue_deduplicates_objects_with_same_content_etag():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            r2_input_prefix="videos",
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = FakeRenderer()
        service.r2_storage = DuplicateTemplateR2Storage()
        service.state = StateStore(root / "state")
        service._job_lock = Lock()

        first = service.create_template_video()
        first_bytes = service.renderer.template_input_video.read_bytes()
        second = service.create_template_video()
        second_bytes = service.renderer.template_input_video.read_bytes()
        third = service.create_template_video()
        third_bytes = service.renderer.template_input_video.read_bytes()

        assert first.queue_restarted is False
        assert second.queue_restarted is False
        assert first_bytes != second_bytes
        assert third.queue_restarted is True
        assert third_bytes == first_bytes
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_r2_template_cache_is_bounded_and_prunes_stale_partials(
    tmp_path,
    monkeypatch,
):
    cache_dir = tmp_path / "template_cache"
    cache_dir.mkdir()
    files = []
    now = time.time()
    for index in range(4):
        path = cache_dir / f"template-{index}.mp4"
        path.write_bytes(b"x" * 10)
        os.utime(path, (now - (40 - index), now - (40 - index)))
        files.append(path)
    stale_partial = cache_dir / "old.mp4.part"
    stale_partial.write_bytes(b"partial")
    stale_time = now - (7 * 60 * 60)
    os.utime(stale_partial, (stale_time, stale_time))
    monkeypatch.setattr("app.service.R2_TEMPLATE_CACHE_MAX_ITEMS", 2)
    monkeypatch.setattr("app.service.R2_TEMPLATE_CACHE_MAX_BYTES", 25)

    VideoCreationService._prune_r2_template_cache(
        cache_dir,
        keep_path=files[-1],
    )

    remaining = sorted(cache_dir.glob("*.mp4"))
    assert remaining == files[-2:]
    assert not stale_partial.exists()


def test_template_video_queue_cycles_and_reports_restart():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        source_dir = root / "template_videos"
        source_dir.mkdir()
        first = source_dir / "a.mp4"
        second = source_dir / "b.mp4"
        first.write_bytes(b"a")
        second.write_bytes(b"b")
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            template_videos_dir=source_dir,
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = FakeRenderer()
        service.state = StateStore(root / "state")
        service._job_lock = Lock()

        result_a = service.create_template_video()
        picked_a = service.renderer.template_input_video
        result_b = service.create_template_video()
        picked_b = service.renderer.template_input_video
        result_restart = service.create_template_video()
        picked_restart = service.renderer.template_input_video

        assert picked_a == first
        assert result_a.queue_restarted is False
        assert picked_b == second
        assert result_b.queue_restarted is False
        assert picked_restart == first
        assert result_restart.queue_restarted is True
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_template_video_queue_appends_new_videos_to_end():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        source_dir = root / "template_videos"
        source_dir.mkdir()
        first = source_dir / "a.mp4"
        second = source_dir / "b.mp4"
        third = source_dir / "c.mp4"
        first.write_bytes(b"a")
        second.write_bytes(b"b")
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            template_videos_dir=source_dir,
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = FakeRenderer()
        service.state = StateStore(root / "state")
        service._job_lock = Lock()

        service.create_template_video()
        third.write_bytes(b"c")
        service.create_template_video()
        picked_second = service.renderer.template_input_video
        service.create_template_video()
        picked_third = service.renderer.template_input_video
        result_restart = service.create_template_video()
        picked_restart = service.renderer.template_input_video

        assert picked_second == second
        assert picked_third == third
        assert picked_restart == first
        assert result_restart.queue_restarted is True
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_template_video_queue_deduplicates_identical_file_copies():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"service-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        source_dir = root / "template_videos"
        source_dir.mkdir()
        (source_dir / "copy-a.mp4").write_bytes(b"same-video")
        (source_dir / "copy-b.mp4").write_bytes(b"same-video")
        (source_dir / "different.mp4").write_bytes(b"different-video")
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            template_videos_dir=source_dir,
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.renderer = FakeRenderer()
        service.state = StateStore(root / "state")
        service._job_lock = Lock()

        first = service.create_template_video()
        first_bytes = service.renderer.template_input_video.read_bytes()
        second = service.create_template_video()
        second_bytes = service.renderer.template_input_video.read_bytes()
        third = service.create_template_video()
        third_bytes = service.renderer.template_input_video.read_bytes()

        assert first.queue_restarted is False
        assert second.queue_restarted is False
        assert first_bytes != second_bytes
        assert third.queue_restarted is True
        assert third_bytes == first_bytes
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_service_rejects_plan_that_mixes_source_accounts():
    service = VideoCreationService.__new__(VideoCreationService)
    first = MediaCandidate(
        source_account="alpha",
        source_id="alpha:1",
        local_path=Path("alpha.jpg"),
        permalink="",
        caption="",
        width=1,
        height=1,
        created_at="",
    )
    second = MediaCandidate(
        source_account="beta",
        source_id="beta:1",
        local_path=Path("beta.jpg"),
        permalink="",
        caption="",
        width=1,
        height=1,
        created_at="",
    )
    plan = VideoPlan(
        chosen_account="alpha",
        video_type=VideoType.TYPE_1,
        language=Language.ES,
        slides=[
            SlidePlan(index=1, role=SlideRole.HOOK, text="", media=first),
            SlidePlan(index=2, role=SlideRole.OCTOBER, text="", media=second),
        ],
        used_media_ids=["alpha:1", "beta:1"],
    )

    try:
        service._assert_single_source_account(plan)
    except RuntimeError as error:
        assert "@alpha" in str(error)
        assert "@beta" in str(error)
    else:  # pragma: no cover - defensive assertion for readability
        raise AssertionError("mixed-account plans must be rejected")


def test_create_extra_image_returns_one_normalized_photo():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"extra-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            width=72,
            height=128,
        )
        source_path = root / "source.jpg"
        Image.new("RGB", (200, 100), (120, 80, 40)).save(source_path)
        media = MediaCandidate(
            source_account="alpha",
            source_id="alpha:extra:1",
            local_path=source_path,
            permalink="",
            caption="",
            width=200,
            height=100,
            created_at="",
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(root / "state")
        service.collector = ExtraImageCollector(media)
        service.selector = ExtraImageSelector()
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            account_inputs=["alpha"],
        )

        result = service._create_extra_image_locked(request)

        assert result.local_path.name == "extra_01.png"
        assert result.local_path.exists()
        with Image.open(result.local_path) as rendered:
            assert rendered.format == "PNG"
        assert result.width == 72
        assert result.height == 128
        assert service.collector.seen == ["alpha"]
        assert service.state.any_media_used(["alpha:extra:1"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_create_extra_image_falls_back_to_same_account_fetch_when_pool_has_none():
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"extra-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        settings = replace(
            get_settings(),
            root_dir=root,
            data_dir=root,
            outputs_dir=root / "outputs",
            width=72,
            height=128,
        )
        source_path = root / "source.jpg"
        Image.new("RGB", (200, 100), (120, 80, 40)).save(source_path)
        media = MediaCandidate(
            source_account="alpha",
            source_id="alpha:fresh:1",
            local_path=source_path,
            permalink="",
            caption="",
            width=200,
            height=100,
            created_at="",
        )
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = settings
        service.state = StateStore(root / "state")
        service.pool = EmptyExtraPool()
        service.collector = ExtraImageCollectorNoCache(media)
        service.selector = ExtraImageSelector()
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            account_inputs=["alpha"],
        )

        result = service._create_extra_image_locked(request)

        assert result.source_id == "alpha:fresh:1"
        assert service.collector.seen == ["alpha:False"]
        assert service.state.any_media_used(["alpha:fresh:1"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_picker_keeps_searching_beyond_first_failed_accounts(monkeypatch):
    monkeypatch.setattr("app.service.random.shuffle", lambda values: None)
    monkeypatch.setattr("app.service.random.random", lambda: 0.0)
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"picker-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = replace(get_settings(), account_pick_attempts=0)
        service.state = StateStore(root / "state")
        service.collector = FakeCollector()
        service.selector = PlanWhenGoodSelector()
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            account_inputs=[],
        )

        plan, tried = service._pick_account_with_plan(
            ["bad1", "bad2", "bad3", "good"],
            request,
        )

        assert plan.chosen_account == "good"
        assert tried == ["bad1", "bad2", "bad3", "good"]
        assert service.collector.seen == tried
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_plan_picker_falls_back_to_dynamic_when_pool_has_no_plan(monkeypatch):
    monkeypatch.setattr("app.service.random.shuffle", lambda values: None)
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"picker-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = replace(get_settings(), account_pick_attempts=0)
        service.state = StateStore(root / "state")
        service.pool = EmptyPlanPool()
        service.collector = FakeCollector()
        service.selector = PlanWhenGoodSelector()
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            account_inputs=[],
        )

        plan, tried = service._pick_and_reserve_plan(
            ["bad", "good"],
            request,
            "job-1",
        )

        assert plan.chosen_account == "good"
        assert tried == ["bad", "good"]
        assert service.collector.seen == ["bad", "good"]
        assert service.pool.noted == [("good", VideoType.TYPE_1)]
        assert service.state.any_media_used(["good:1"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_dynamic_picker_limits_posts_per_account(monkeypatch):
    monkeypatch.setattr("app.service.random.shuffle", lambda values: None)
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"picker-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = replace(
            get_settings(),
            account_pick_attempts=0,
            dynamic_pick_max_posts_per_account=12,
            max_posts_per_account=100,
        )
        service.state = StateStore(root / "state")
        service.collector = FakeCollector()
        service.selector = PlanWhenGoodSelector()
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            account_inputs=[],
        )

        plan, tried = service._pick_account_with_plan(
            ["bad", "good"],
            request,
        )

        assert plan.chosen_account == "good"
        assert tried == ["bad", "good"]
        assert service.collector.max_posts_seen == [12, 12]
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_dynamic_picker_respects_skipped_accounts(monkeypatch):
    monkeypatch.setattr("app.service.random.shuffle", lambda values: None)
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"picker-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = replace(get_settings(), account_pick_attempts=0)
        service.state = StateStore(root / "state")
        service.collector = FakeCollector()
        service.selector = PlanWhenGoodSelector()
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            account_inputs=[],
            skip_accounts=["bad"],
        )

        plan, tried = service._pick_account_with_plan(
            ["bad", "good"],
            request,
        )

        assert plan.chosen_account == "good"
        assert tried == ["good"]
        assert service.collector.seen == ["good"]
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_picker_respects_account_attempt_limit(monkeypatch):
    monkeypatch.setattr("app.service.random.shuffle", lambda values: None)
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"picker-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = replace(get_settings(), account_pick_attempts=2)
        service.state = StateStore(root / "state")
        service.collector = FakeCollector()
        service.selector = PlanWhenGoodSelector()
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            account_inputs=[],
        )

        try:
            service._pick_account_with_plan(["bad1", "bad2", "good"], request)
        except Exception as error:  # noqa: BLE001
            assert "Ninguna de las 2 cuentas probadas" in str(error)
        else:  # pragma: no cover - defensive assertion for readability
            raise AssertionError("picker should stop at the configured limit")
        assert service.collector.seen == ["bad1", "bad2"]
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_picker_uses_pure_random_account_order(monkeypatch):
    def reverse_shuffle(values):
        values.reverse()

    monkeypatch.setattr("app.service.random.shuffle", reverse_shuffle)
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"picker-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = replace(get_settings(), account_pick_attempts=0)
        service.state = StateStore(root / "state")

        ordered = service._ordered_accounts_for_pick(
            ["one", "two", "three"],
            VideoType.TYPE_1,
        )

        assert ordered == ["three", "two", "one"]
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_picker_tries_next_random_account_when_video_cannot_be_made(monkeypatch):
    monkeypatch.setattr("app.service.random.shuffle", lambda values: None)
    root = Path(__file__).resolve().parents[1] / "data" / "_test_tmp" / f"picker-{uuid4().hex}"
    root.mkdir(parents=True)
    try:
        service = VideoCreationService.__new__(VideoCreationService)
        service.settings = replace(get_settings(), account_pick_attempts=0)
        service.state = StateStore(root / "state")
        service.collector = FakeCollector()
        service.selector = PlanWhenGoodSelector()
        request = VideoRequest(
            chat_id=1,
            user_id=1,
            video_type=VideoType.TYPE_1,
            language=Language.ES,
            account_inputs=[],
        )

        plan, tried = service._pick_account_with_plan(
            ["bad", "good"],
            request,
        )

        assert plan.chosen_account == "good"
        assert tried == ["bad", "good"]
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_photo_reset_restores_pool_before_clearing_usage_under_job_lock(tmp_path):
    service = VideoCreationService.__new__(VideoCreationService)
    service.state = StateStore(tmp_path / "state")
    service.state.reserve_media(["photo:1"], "job-old")
    service._job_lock = Lock()
    service.pool = PhotoResetPool(service.state, service._job_lock)

    summary = service.reset_photo_usage(["@Alpha", "alpha", "@beta"])

    assert service.pool.usernames == ["alpha", "beta"]
    assert service.pool.lock_was_held
    assert service.pool.usage_was_still_present
    assert summary["reset_count"] == 1
    assert summary["restored_count"] == 4
    assert service.state.read_used_media() == {}


def test_persistence_status_warns_when_container_data_dir_is_not_app_data(monkeypatch):
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = replace(
        get_settings(),
        data_dir=Path("/tmp/bot-data"),
        state_dir=Path("/tmp/bot-data/state"),
    )
    monkeypatch.setattr("app.service._running_in_container", lambda: True)

    status = service.persistence_status()

    assert status["in_container"] is True
    assert status["is_expected_path"] is False
    assert "DATA_DIR=" in status["warning"]


def test_persistence_status_warns_when_app_data_is_not_mounted(monkeypatch):
    service = VideoCreationService.__new__(VideoCreationService)
    service.settings = replace(
        get_settings(),
        data_dir=Path("/app/data"),
        state_dir=Path("/app/data/state"),
    )
    monkeypatch.setattr("app.service._running_in_container", lambda: True)

    status = service.persistence_status()

    assert status["in_container"] is True
    assert status["is_expected_path"] is True
    assert status["is_mount"] is False
    assert "Persistent Storage" in status["warning"]
