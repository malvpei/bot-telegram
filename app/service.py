from __future__ import annotations

import hashlib
import logging
import os
import random
import re
import shutil
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from uuid import uuid4

from PIL import Image, ImageOps

from app.advice_cards import (
    ADVICE_EXTERNAL_HOOKS,
    ADVICE_ROTATION_CYCLE_LENGTH,
    AdviceBackground,
    advice_social_copy,
    advice_selection,
    format_advice_script,
)
from app.car_tools import (
    CAR_TOOLS_BACKGROUND_FILES,
    CAR_TOOLS_ICON_FILES,
    car_tools_slide_texts,
)
from app.car_tools_social import (
    CAR_TOOLS_SOCIAL_COPY_IDS,
    car_tools_social_copies,
)
from app.config import (
    DEFAULT_ACCOUNT_PICK_ATTEMPTS,
    DEFAULT_R2_CARTOOLS_IMAGE_PREFIX,
    DEFAULT_R2_GOGRADUATE_IMAGE_PREFIX,
    DEFAULT_R2_PARKEZ_APPS_IMAGE_PREFIX,
    DEFAULT_R2_TYPE_4_IMAGE_PREFIX,
    get_settings,
)
from app.gograduate import (
    GOGRADUATE_DESIGN_IDS,
    GOGRADUATE_HOOK_IDS,
    GOGRADUATE_PACK_IDS,
    GOGRADUATE_SOCIAL_COPY_IDS,
    gograduate_social_copy,
    gograduate_tips,
)
from app.instagram import InstagramCollector, InstagramCollectorError, extract_usernames
from app.media_pool import MediaPoolService
from app.models import (
    GenerationResult,
    Language,
    MediaCandidate,
    SocialCopy,
    TemplateVideoResult,
    CAR_TOOLS_ROLES,
    TYPE_4_ROLES,
    TYPE_5_ROLES,
    VideoGender,
    VideoPlan,
    VideoRequest,
    VideoType,
    SlidePlan,
    SlideRole,
)
from app.parkez import build_parkez_script, parkez_fixed_image_name
from app.parkez_advice import (
    PARKEZ_ADVICE_DESIGN_IDS,
    PARKEZ_ADVICE_HOOK_IDS,
    PARKEZ_ADVICE_PACK_IDS,
    PARKEZ_ADVICE_SOCIAL_COPY_IDS,
    parkez_advice_social_copy,
    parkez_advice_tips,
)
from app.parkez_mode3 import PARKEZ_MODE3_SOCIAL_COPY_IDS, build_parkez_mode3_script
from app.parkez_apps import (
    APP_BY_KEY, PARKEZ_APP, PARKEZ_APPS_HOOKS, PARKEZ_APPS_SOCIAL_COPY_IDS, ROTATING_APPS,
    build_parkez_apps_social_copy,
)
from app.publication_copy import PublicationComposer
from app.publication_writer import PublicationWriter
from app.r2_image_exclusions import (
    CARTOOLS_EXCLUDED_R2_IMAGE_IDS,
    TYPE_4_EXCLUDED_R2_IMAGE_IDS,
    TYPE_5_EXCLUDED_R2_IMAGE_IDS,
)
from app.r2_storage import R2_IMAGE_EXTENSIONS, R2Object, R2StorageClient
from app.render import VideoRenderer
from app.selector import ImageSelector, TYPE_2_TIP3_FIXED_IMAGE_NAME
from app.state import StateStore
from app.story_images import StoryCarouselImageGenerator
from app.texts import ScriptGenerator
from app.type_5 import TYPE_5_BUSINESS_PAIRS, type_5_slide_texts, type_5_social_copies


LOGGER = logging.getLogger(__name__)
TYPE_5_DROPRADAR_FIXED_IMAGE_NAME = "imagen6.png"
VIDEO_TEMPLATE_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm"}
R2_TEMPLATE_CACHE_MAX_ITEMS = 8
R2_TEMPLATE_CACHE_MAX_BYTES = 512 * 1024 * 1024
R2_TEMPLATE_PARTIAL_MAX_AGE_SECONDS = 6 * 60 * 60
CARTOOLS_UPLOAD_BATCH_GAP_SECONDS = 30 * 60
R2_PRIORITY_IMAGE_FOLDER = "priority/"


@dataclass(frozen=True)
class _CarToolsR2Selection:
    media: MediaCandidate
    prefix: str
    queue_id: str
    queue_ids: tuple[str, ...]
    queue_restarted: bool


@dataclass(frozen=True)
class _AdviceR2Selection:
    media: MediaCandidate
    prefix: str
    queue_id: str
    queue_ids: tuple[str, ...]
    queue_restarted: bool


@dataclass(frozen=True)
class _Type5R2Selection:
    media: list[MediaCandidate]
    priority_ids: list[str]


TEMPLATE_VIDEO_SOCIAL_COPIES: dict[Language, tuple[SocialCopy, ...]] = {
    Language.ES: (
        SocialCopy(
            title="Herramientas para empezar dropshipping sin complicarte",
            description=(
                "Si quieres lanzar una tienda online, no necesitas mil apps: necesitas "
                "un stack claro. Investiga productos, monta la tienda, prepara anuncios, "
                "cobra bien y edita contenido que se pueda publicar rapido."
            ),
            hashtags=[
                "#dropshipping",
                "#ecommerce",
                "#shopify",
                "#herramientas",
                "#dropradar",
                "#metaads",
                "#tiktokmarketing",
                "#capcut",
            ],
        ),
        SocialCopy(
            title="El stack basico para lanzar una tienda online",
            description=(
                "Estas herramientas cubren lo esencial: encontrar productos con demanda, "
                "crear la tienda, aceptar pagos, grabar contenido y testear anuncios. "
                "Menos ruido, mas ejecucion."
            ),
            hashtags=[
                "#tiendaonline",
                "#dropshippingespana",
                "#shopify",
                "#stripe",
                "#chatgpt",
                "#ecommerce",
                "#negocioonline",
            ],
        ),
        SocialCopy(
            title="Tu flujo de trabajo para vender online",
            description=(
                "Empieza por validar producto, escribe angulos de venta, prepara creativos "
                "cortos y mide resultados. Con las herramientas correctas, el proceso se "
                "vuelve mucho mas facil de repetir."
            ),
            hashtags=[
                "#dropshipping",
                "#marketingdigital",
                "#metaads",
                "#tiktokads",
                "#capcut",
                "#emprenderonline",
                "#ecommerce",
            ],
        ),
        SocialCopy(
            title="Herramientas que aceleran tu primer lanzamiento",
            description=(
                "No se trata de usar mas plataformas, sino de usar las correctas para cada "
                "parte del lanzamiento: producto, tienda, pagos, creatividad y trafico. "
                "Asi evitas improvisar cuando toca publicar."
            ),
            hashtags=[
                "#dropshippingtips",
                "#shopifyespana",
                "#dropradar",
                "#stripe",
                "#chatgpt",
                "#negociosonline",
                "#ventas",
            ],
        ),
        SocialCopy(
            title="La base para crear contenido y vender con dropshipping",
            description=(
                "Una buena idea necesita sistema: analiza productos, estructura la oferta, "
                "edita videos verticales y prueba anuncios con datos. Este stack te da una "
                "base sencilla para empezar."
            ),
            hashtags=[
                "#dropshipping",
                "#contenidovertical",
                "#capcut",
                "#tiktokmarketing",
                "#metaads",
                "#shopify",
                "#ecommercebusiness",
            ],
        ),
    ),
    Language.EN: (
        SocialCopy(
            title="Tools to start dropshipping without overcomplicating it",
            description=(
                "If you want to launch an online store, you do not need dozens of apps. "
                "You need a clear stack: research products, build the store, prepare ads, "
                "set up payments and edit content you can publish fast."
            ),
            hashtags=[
                "#dropshipping",
                "#ecommerce",
                "#shopify",
                "#businesstools",
                "#dropradar",
                "#metaads",
                "#tiktokmarketing",
                "#capcut",
            ],
        ),
        SocialCopy(
            title="The basic stack to launch your online store",
            description=(
                "These tools cover the essentials: finding products with demand, creating "
                "the store, accepting payments, producing content and testing ads. Less "
                "noise, more execution."
            ),
            hashtags=[
                "#onlinestore",
                "#dropshippingtips",
                "#shopify",
                "#stripe",
                "#chatgpt",
                "#ecommerce",
                "#onlinebusiness",
            ],
        ),
        SocialCopy(
            title="Your workflow for selling online",
            description=(
                "Start by validating the product, write strong selling angles, prepare "
                "short creatives and measure the results. With the right tools, the "
                "process becomes much easier to repeat."
            ),
            hashtags=[
                "#dropshipping",
                "#digitalmarketing",
                "#metaads",
                "#tiktokads",
                "#capcut",
                "#onlinebusiness",
                "#ecommerce",
            ],
        ),
        SocialCopy(
            title="Tools that speed up your first launch",
            description=(
                "It is not about using more platforms. It is about using the right ones "
                "for each step: product research, store, payments, creative production "
                "and traffic. That way you are not improvising when it is time to post."
            ),
            hashtags=[
                "#dropshippingtips",
                "#shopifystore",
                "#dropradar",
                "#stripe",
                "#chatgpt",
                "#onlinebusiness",
                "#sales",
            ],
        ),
        SocialCopy(
            title="The base for creating content and selling with dropshipping",
            description=(
                "A good idea needs a system: analyze products, structure the offer, edit "
                "vertical videos and test ads with data. This stack gives you a simple "
                "foundation to start."
            ),
            hashtags=[
                "#dropshipping",
                "#shortformcontent",
                "#capcut",
                "#tiktokmarketing",
                "#metaads",
                "#shopify",
                "#ecommercebusiness",
            ],
        ),
    ),
}


def _merge_preserving_order(existing: list[str], new_items: list[str]) -> list[str]:
    merged = list(existing)
    seen = set(existing)
    for item in new_items:
        if item in seen:
            continue
        seen.add(item)
        merged.append(item)
    return merged


def _prepare_template_video_social_copy(social_copy: SocialCopy) -> SocialCopy:
    return SocialCopy(
        title="",
        description=social_copy.description,
        hashtags=list(social_copy.hashtags[:5]),
        hook=social_copy.hook,
    )


def _cover_resize(image: Image.Image, target_width: int, target_height: int) -> Image.Image:
    scale = max(target_width / image.width, target_height / image.height)
    new_width = max(1, int(round(image.width * scale)))
    new_height = max(1, int(round(image.height * scale)))
    resized = image.resize((new_width, new_height), Image.Resampling.LANCZOS)
    offset_x = (resized.width - target_width) // 2
    offset_y = (resized.height - target_height) // 2
    return resized.crop(
        (offset_x, offset_y, offset_x + target_width, offset_y + target_height)
    )


class VideoCreationService:
    def __init__(self) -> None:
        self.settings = get_settings()
        self._ensure_directories()
        self.state = StateStore(
            self.settings.state_dir,
            history_max_per_bucket=self.settings.history_max_per_bucket,
        )
        self.collector = InstagramCollector(self.settings)
        self.selector = ImageSelector(self.settings, self.state)
        self.pool = MediaPoolService(
            self.settings,
            self.state,
            self.collector,
            self.selector,
        )
        self.script_generator = ScriptGenerator(self.state)
        self.publication_writer = PublicationWriter(self.settings)
        self.renderer = VideoRenderer(self.settings)
        self.r2_storage = R2StorageClient(self.settings)
        self.story_image_generator = StoryCarouselImageGenerator(
            self.settings,
            state=self.state,
        )
        # instaloader holds session/cookies that aren't safe to share across
        # concurrent threads, so we serialize the whole pipeline. Telegram
        # video generation is a single-tenant workflow anyway.
        self._job_lock = Lock()

    def preflight(self) -> list[str]:
        # Returns a list of human-readable warnings; empty list means OK.
        warnings: list[str] = []
        marker = self.state.ensure_persistence_marker()
        memory = self.state.memory_snapshot(recent_limit=8)
        LOGGER.info(
            "State memory at %s: %d used media keys, %d jobs, %d unique chosen accounts, marker=%s",
            memory["state_dir"],
            memory["used_media_count"],
            memory["jobs_count"],
            memory["unique_chosen_accounts"],
            marker.get("install_id", "-"),
        )
        LOGGER.info(
            "Instagram collection settings: max_posts_per_account=%d, account_cache_ttl_hours=%d",
            self.settings.max_posts_per_account,
            self.settings.account_cache_ttl_hours,
        )
        if self.settings.story_review_enabled:
            if self.settings.openai_api_key:
                reviewer = f"openai:{self.settings.story_review_model}"
            elif self.settings.fal_key:
                reviewer = f"fal:{self.settings.story_review_fal_model}"
            else:
                reviewer = "unavailable:no-key"
        else:
            reviewer = "disabled"
        LOGGER.info(
            "Story AI settings: provider=%s, model=%s, size=%s, quality=%s, reviewer=%s, max_attempts=%d",
            self.settings.image_provider,
            self.story_image_generator.effective_image_model(),
            (
                self.settings.fal_image_size
                if self.settings.image_provider.lower() == "fal"
                else self.settings.openai_image_size
            ),
            (
                self.settings.fal_image_quality
                if self.settings.image_provider.lower() == "fal"
                else self.settings.openai_image_quality
            ),
            reviewer,
            self.settings.story_image_max_attempts,
        )
        if marker.get("created_now"):
            warnings.append(
                "Se ha creado un marker nuevo de memoria persistente en "
                f"{self.settings.state_dir}. Si este aviso aparece despues de cada "
                "redeploy, Coolify no esta preservando /app/data."
            )
        persistence = self.persistence_status()
        if persistence["warning"]:
            warnings.append(str(persistence["warning"]))
        if not self.settings.fixed_image_path.exists():
            warnings.append(
                "Falta la imagen fija obligatoria: "
                f"{self.settings.fixed_image_path}"
            )
        type_2_tip3_fixed_path = (
            self.settings.fixed_assets_dir / TYPE_2_TIP3_FIXED_IMAGE_NAME
        )
        if not type_2_tip3_fixed_path.exists():
            warnings.append(
                "Falta la imagen fija obligatoria para el consejo 3 del tipo 2: "
                f"{type_2_tip3_fixed_path}"
            )
        for gender in VideoGender:
            parkez_fixed_path = (
                self.settings.fixed_assets_dir / parkez_fixed_image_name(gender)
            )
            if not parkez_fixed_path.exists():
                warnings.append(
                    "Falta la imagen fija obligatoria de ParkEz para "
                    f"{gender.value}: {parkez_fixed_path}"
                )
        car_tools_icons_dir = self.settings.root_dir / "cartools" / "iconos"
        for icon_name in CAR_TOOLS_ICON_FILES.values():
            icon_path = car_tools_icons_dir / icon_name
            if not icon_path.exists():
                warnings.append(
                    "Falta el icono obligatorio del carrusel Tools: "
                    f"{icon_path}"
                )
        car_tools_backgrounds_dir = (
            self.settings.root_dir / "tipo3" / "fondocolores"
        )
        if not car_tools_backgrounds_dir.exists():
            car_tools_backgrounds_dir = self.settings.root_dir / "tipo3" / "colores"
        for background_name in CAR_TOOLS_BACKGROUND_FILES:
            background_path = car_tools_backgrounds_dir / background_name
            if not background_path.is_file():
                warnings.append(
                    "Falta el fondo seleccionado del carrusel Tools: "
                    f"{background_path}"
                )
        if not self.settings.fonts_dir.exists():
            LOGGER.info(
                "No fonts directory at %s; will fall back to system fonts.",
                self.settings.fonts_dir,
            )
        if self.settings.image_provider == "fal" and not self.settings.fal_key:
            warnings.append(
                "Falta FAL_KEY; la Historia IA no podra generar imagenes con fal.ai."
            )
        if self.settings.image_provider == "openai" and not self.settings.openai_api_key:
            warnings.append(
                "Falta OPENAI_API_KEY; la Historia IA no podra generar imagenes con OpenAI."
            )
        if (
            self.settings.story_review_enabled
            and not self.settings.openai_api_key
            and not self.settings.fal_key
        ):
            warnings.append(
                "Faltan OPENAI_API_KEY y FAL_KEY; el carrusel IA funcionara, "
                "pero sin revision semantica automatica de cada escena."
            )
        return warnings

    def create_video(self, request: VideoRequest) -> GenerationResult:
        with self._job_lock:
            result = self._create_video_locked(request)
            social_copy = PublicationComposer(
                self.state,
                writer=getattr(self, "publication_writer", None),
            ).compose(
                result,
                lowercase=request.lowercase_text and result.video_type != VideoType.TYPE_4,
            )
            return replace(result, social_copy=social_copy)

    def create_extra_image(self, request: VideoRequest) -> MediaCandidate:
        with self._job_lock:
            return self._create_extra_image_locked(request)

    def exclude_account(self, account: str) -> int:
        with self._job_lock:
            return self.pool.exclude_account(account)

    def reset_photo_usage(self, account_inputs: list[str]) -> dict[str, object]:
        """Restore the local pool and reset reservations as one serialized action."""
        with self._job_lock:
            usernames = extract_usernames(account_inputs, len(account_inputs) or 1)
            summary = self.pool.restore_cached_candidates(usernames)
            summary["reset_count"] = self.state.reset_used_media()
            return summary

    def sync_accounts(self, account_inputs: list[str]) -> dict[str, object]:
        with self._job_lock:
            usernames = extract_usernames(account_inputs, len(account_inputs) or 1)
            if not usernames:
                raise ValueError("No se detectaron cuentas de Instagram válidas.")

            downloaded: dict[str, int] = {}
            errors: dict[str, str] = {}
            for username in usernames:
                try:
                    downloaded[username] = len(self.collector.collect_one(username))
                except Exception as error:  # noqa: BLE001
                    LOGGER.warning("@%s no se pudo sincronizar: %s", username, error)
                    errors[username] = str(error)
            return {
                "requested": len(usernames),
                "downloaded": downloaded,
                "errors": errors,
            }

    def refill_pool(self, account_inputs: list[str]) -> dict[str, object]:
        with self._job_lock:
            usernames = extract_usernames(account_inputs, len(account_inputs) or 1)
            usernames = self._without_excluded_accounts(usernames)
            if not usernames:
                raise ValueError("No se detectaron cuentas de Instagram válidas.")
            return self.pool.refill(usernames)

    def pool_status(self) -> dict[str, object]:
        return self.pool.stock_counts()

    def account_audit(self, account_inputs: list[str]) -> dict[str, object]:
        usernames = extract_usernames(account_inputs, len(account_inputs) or 1)
        if not usernames:
            raise ValueError("No se detectaron cuentas de Instagram validas.")
        return self.pool.account_audit(usernames)

    def create_template_video(
        self,
        source: str | None = None,
        language: Language = Language.ES,
        user_id: int | None = None,
        chat_id: int | None = None,
    ) -> TemplateVideoResult:
        with self._job_lock:
            template_language = self._template_video_language(language)
            job_id = self._build_job_id()
            job_dir = self._job_output_dir(job_id, user_id)
            if getattr(self, "r2_storage", None) is not None and self.r2_storage.is_configured:
                source_video, queue_restarted = self._download_template_video_from_r2(
                    source,
                    job_dir,
                )
            else:
                source_dir = self._resolve_template_video_dir(source)
                source_video, queue_restarted = self._pick_template_video(source_dir)
            output_path = self.renderer.render_template_video(
                source_video,
                job_dir,
                template_language,
            )
            self._cleanup_old_outputs()
            social_copy = PublicationComposer(
                self.state,
                writer=getattr(self, "publication_writer", None),
            ).compose_template(
                _prepare_template_video_social_copy(
                    random.choice(TEMPLATE_VIDEO_SOCIAL_COPIES[template_language])
                ),
                template_language,
            )
            return TemplateVideoResult(
                video_path=output_path,
                social_copy=social_copy,
                queue_restarted=queue_restarted,
            )

    def persistence_status(self) -> dict[str, object]:
        data_dir = self.settings.data_dir
        state_dir = self.settings.state_dir
        in_container = _running_in_container()
        expected_data_dir = Path("/app/data")
        is_expected_path = data_dir == expected_data_dir
        is_mount = False
        mount_check = "not_checked"
        warning = ""

        if in_container:
            try:
                is_mount = data_dir.exists() and data_dir.is_mount()
                mount_check = "ok"
            except OSError as error:
                mount_check = f"error: {error}"

            if not is_expected_path:
                warning = (
                    f"DATA_DIR={data_dir} pero en Coolify debe ser /app/data "
                    "para coincidir con el Persistent Storage."
                )
            elif not is_mount:
                warning = (
                    "No detecto /app/data como mount del contenedor. En Coolify "
                    "crea un Persistent Storage en la app con Mount path /app/data."
                )

        return {
            "data_dir": str(data_dir),
            "state_dir": str(state_dir),
            "in_container": in_container,
            "expected_data_dir": str(expected_data_dir),
            "is_expected_path": is_expected_path,
            "is_mount": is_mount,
            "mount_check": mount_check,
            "warning": warning,
        }

    def _create_video_locked(self, request: VideoRequest) -> GenerationResult:
        if request.video_type == VideoType.PARKEZ_APPS:
            return self._create_parkez_apps_locked(request)
        if request.video_type == VideoType.GOGRADUATE_TYPE_1:
            return self._create_gograduate_type_1_locked(request)
        if request.video_type == VideoType.PARKEZ_ADVICE:
            return self._create_parkez_advice_locked(request)
        if request.video_type == VideoType.PARKEZ_MODE3:
            request = replace(
                request,
                gender=VideoGender.MALE,
                language=Language.ES,
                separate_slide_text=True,
                lowercase_text=False,
            )
        if request.video_type == VideoType.ADVICE:
            return self._create_advice_card_locked(request)
        if request.video_type == VideoType.TOOLS:
            return self._create_car_tools_carousel_locked(request)
        if request.video_type == VideoType.TYPE_4:
            return self._create_story_carousel_locked(request)
        if request.video_type == VideoType.TYPE_5:
            return self._create_type_5_carousel_locked(request)

        usernames = extract_usernames(
            request.account_inputs, len(request.account_inputs) or 1
        )
        usernames = self._without_excluded_accounts(usernames)
        if not usernames:
            raise ValueError("No se detectaron cuentas de Instagram vÃ¡lidas.")

        job_id = self._build_job_id()
        plan, tried = self._pick_and_reserve_plan(usernames, request, job_id)
        LOGGER.info(
            "Picked @%s after trying %d account(s) of %d available",
            plan.chosen_account,
            len(tried),
            len(usernames),
        )
        self._assert_single_source_account(plan)

        try:
            if request.video_type == VideoType.PARKEZ_MODE3:
                script_package = build_parkez_mode3_script(self.state)
            elif request.video_type == VideoType.PARKEZ:
                script_package = build_parkez_script(self.state, request.gender)
            else:
                script_package = self.script_generator.generate(
                    request.video_type,
                    request.language,
                    gender=request.gender,
                    lowercase_text=request.lowercase_text,
                )

            # Bind text to slides by role so order changes never desync them.
            for slide in plan.slides:
                slide.text = script_package.slides_by_role[slide.role]

            job_dir = self._job_output_dir(job_id, request.user_id)
            separate_slide_text = (
                request.separate_slide_text
                or request.video_type in {VideoType.PARKEZ, VideoType.PARKEZ_MODE3}
            )
            video_path, script_path = self._render_outputs(
                plan,
                job_dir,
                embed_slide_text=not separate_slide_text,
            )

            self.state.set_last_signature(
                request.video_type, request.language, script_package.signature
            )
            if script_package.choice_key:
                self.state.set_last_text_choice(
                    request.video_type,
                    request.language,
                    script_package.choice_key,
                    profile=(
                        request.gender.value
                        if request.video_type == VideoType.PARKEZ
                        else None
                    ),
                )
            if script_package.social_choice_key:
                self.state.set_last_social_choice(
                    request.video_type,
                    request.language,
                    script_package.social_choice_key,
                )
            self.state.remember_signature(
                request.video_type,
                request.language,
                script_package.signature,
            )
            self.state.log_job(
                self.state.build_job_record(
                    job_id=job_id,
                    chosen_account=plan.chosen_account,
                    requested_accounts=usernames,
                    fallback_accounts=plan.fallback_accounts,
                    video_type=request.video_type,
                    language=request.language,
                    video_path=str(video_path) if video_path is not None else None,
                    script_path=str(script_path),
                    gender=request.gender.value,
                    user_id=request.user_id,
                    chat_id=request.chat_id,
                )
            )
            if plan.type_3_background_id and plan.type_3_background_candidates:
                self.state.remember_type_3_background_choice(
                    plan.type_3_background_id,
                    plan.type_3_background_candidates,
                )
            if request.video_type == VideoType.PARKEZ_MODE3:
                self.state.remember_parkez_mode3_social_copy_choice(
                    script_package.social_choice_key,
                    PARKEZ_MODE3_SOCIAL_COPY_IDS,
                )
        except Exception:
            # If anything blew up after reservation, release the IDs so they
            # remain available for future runs.
            self.state.release_media(plan.used_media_ids, job_id)
            raise

        self._cleanup_old_outputs()

        if hasattr(self, "pool"):
            pool_counts = self.pool.stock_counts(usernames)
            pool_remaining = int(
                pool_counts.get("by_type", {}).get(request.video_type.value, 0)
            )
            pool_low_stock = pool_remaining <= max(
                1,
                self.settings.pool_low_stock_threshold,
            )
        else:
            pool_remaining = 0
            pool_low_stock = False

        return GenerationResult(
            video_path=video_path,
            script_path=script_path,
            preview_text=script_package.plain_text,
            social_copy=script_package.social_copy,
            chosen_account=plan.chosen_account,
            video_type=request.video_type,
            language=request.language,
            fallback_accounts=plan.fallback_accounts,
            slides=list(plan.slides),
            pool_remaining=pool_remaining,
            pool_low_stock=pool_low_stock,
            separate_slide_text=separate_slide_text,
        )

    def _create_gograduate_type_1_locked(self, request: VideoRequest) -> GenerationResult:
        pack_id, _ = self.state.peek_next_gograduate_type_1_pack_id(GOGRADUATE_PACK_IDS)
        if pack_id is None:
            raise ValueError("No hay consejos de GoGraduate disponibles.")
        design_id, _ = self.state.peek_next_gograduate_type_1_design_id(GOGRADUATE_DESIGN_IDS)
        if design_id is None:
            raise ValueError("No hay diseños de GoGraduate disponibles.")
        background = AdviceBackground(design_id)
        tips = gograduate_tips(pack_id, background)
        hook_id, _ = self.state.peek_next_gograduate_hook_id(GOGRADUATE_HOOK_IDS)
        copy_id, _ = self.state.peek_next_gograduate_social_copy_id(
            pack_id, GOGRADUATE_SOCIAL_COPY_IDS,
        )
        if hook_id is None or copy_id is None:
            raise ValueError("No hay textos de GoGraduate disponibles.")
        social_copy = gograduate_social_copy(pack_id, background, copy_id=copy_id, hook_id=hook_id)
        job_id = self._build_job_id()
        job_dir = self._job_output_dir(job_id, request.user_id)
        r2_selection = self._download_next_gograduate_image_from_r2(job_dir)
        slides_dir = job_dir / "slides"
        slides_dir.mkdir(parents=True, exist_ok=True)
        output_path = slides_dir / "slide_01.png"
        script_text = format_advice_script(tips)
        self.renderer.render_gograduate_card(tips, Language.ES, background).convert("RGB").save(
            output_path, format="PNG", optimize=True,
        )
        media = MediaCandidate(
            source_account="gograduate",
            source_id=f"gograduate:tipo1:{design_id}:{pack_id}",
            local_path=output_path,
            permalink="",
            caption="",
            width=self.settings.width,
            height=self.settings.height,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        r2_media = self._normalize_advice_image(r2_selection.media, job_dir, label="GoGraduate")
        plan = VideoPlan(
            chosen_account=f"gograduate:tipo1:{design_id}:{pack_id}",
            video_type=VideoType.GOGRADUATE_TYPE_1,
            language=Language.ES,
            slides=[
                SlidePlan(
                    index=1, role=SlideRole.ADVICE_CARD, text=script_text,
                    media=media, fixed_asset=True,
                ),
                SlidePlan(
                    index=2, role=SlideRole.ADVICE_R2_CLEAN, text="",
                    media=r2_media, fixed_asset=False,
                ),
            ],
        )
        script_path = self.renderer.write_script(plan, job_dir)
        self.state.log_job(self.state.build_job_record(
            job_id=job_id,
            chosen_account=plan.chosen_account,
            requested_accounts=[r2_media.source_id],
            fallback_accounts=[],
            video_type=plan.video_type,
            language=Language.ES,
            video_path=None,
            script_path=str(script_path),
            gender=request.gender.value,
            user_id=request.user_id,
            chat_id=request.chat_id,
        ))
        self.state.remember_gograduate_type_1_pack_choice(pack_id, GOGRADUATE_PACK_IDS)
        self.state.remember_gograduate_type_1_design_choice(design_id, GOGRADUATE_DESIGN_IDS)
        self.state.remember_gograduate_image_choice(r2_selection.queue_id, list(r2_selection.queue_ids))
        self.state.remember_gograduate_hook_choice(hook_id, GOGRADUATE_HOOK_IDS)
        self.state.remember_gograduate_social_copy_choice(pack_id, copy_id, GOGRADUATE_SOCIAL_COPY_IDS)
        self._cleanup_old_outputs()
        return GenerationResult(
            video_path=None,
            script_path=script_path,
            preview_text=script_text,
            social_copy=social_copy,
            chosen_account=plan.chosen_account,
            video_type=plan.video_type,
            language=Language.ES,
            fallback_accounts=[],
            slides=plan.slides,
            separate_slide_text=False,
        )

    def _create_parkez_apps_locked(self, request: VideoRequest) -> GenerationResult:
        prefix = self.settings.r2_parkez_apps_image_prefix.strip().strip("/") or DEFAULT_R2_PARKEZ_APPS_IMAGE_PREFIX
        bucket = self.settings.r2_bucket.strip().strip("/")
        # Accept a pasted bucket/folder route without ever searching other folders.
        if bucket and prefix.startswith(f"{bucket}/"):
            prefix = prefix[len(bucket) + 1:]
        if getattr(self, "r2_storage", None) is None or not self.r2_storage.is_configured:
            raise ValueError(f"Apps iPhone necesita Cloudflare R2 configurado y al menos cinco fotos distintas en {bucket or 'videos'}/{prefix}/.")
        images: dict[str, R2Object] = {}
        for image in self._list_advice_images(f"{prefix}/"):
            identity = f"{bucket}:{prefix}:{self._r2_template_content_identity(image)}"
            images.setdefault(identity, image)
        if len(images) < 5:
            raise ValueError(
                f"Apps iPhone necesita al menos cinco fotos distintas en {bucket}/{prefix}/; "
                f"encontré {len(images)}. Sube los fondos a esa carpeta."
            )
        app_ids = [app.key for app in ROTATING_APPS]
        image_ids = list(images)
        hook_ids = [str(index) for index in range(len(PARKEZ_APPS_HOOKS))]
        copy_ids = list(PARKEZ_APPS_SOCIAL_COPY_IDS)
        choices = self.state.peek_parkez_apps_choices(app_ids, image_ids, hook_ids, copy_ids)
        selected_apps = [APP_BY_KEY[key] for key in choices["app_ids"]]
        hook = PARKEZ_APPS_HOOKS[int(choices["hook_id"])]
        social_copy = build_parkez_apps_social_copy(hook, selected_apps, int(choices["copy_id"]))
        job_id = self._build_job_id()
        job_dir = self._job_output_dir(job_id, request.user_id)
        slides_dir = job_dir / "slides"
        slides_dir.mkdir(parents=True, exist_ok=True)
        backgrounds: list[MediaCandidate] = []
        for index, identity in enumerate(choices["image_ids"], start=1):
            image = images[identity]
            suffix = Path(image.key).suffix.lower()
            local_path = job_dir / "parkez_apps_inputs" / f"source_{index:02d}{suffix}"
            downloaded = self.r2_storage.download(image.key, local_path)
            try:
                with Image.open(downloaded) as opened:
                    width, height = ImageOps.exif_transpose(opened).size
            except OSError as error:
                raise ValueError(f"El fondo {image.key!r} de Apps iPhone no se pudo abrir.") from error
            backgrounds.append(MediaCandidate(
                source_account="r2_parkez_apps", source_id=f"r2-parkez-apps:{image.key}",
                local_path=downloaded, permalink=f"r2:{image.key}", caption="Apps iPhone background",
                width=width, height=height, created_at="r2",
            ))
        # Four app cards: two rotating, the fixed ParkEz fourth slide, then the third rotating app.
        ordered_apps = [None, selected_apps[0], selected_apps[1], PARKEZ_APP, selected_apps[2]]
        slides: list[SlidePlan] = []
        for index, (background, app) in enumerate(zip(backgrounds, ordered_apps), start=1):
            output_path = slides_dir / f"slide_{index:02d}.png"
            if app is None:
                self.renderer.render_parkez_apps_hook(background, hook, output_path)
                text, role = hook, SlideRole.HOOK
            else:
                self.renderer.render_parkez_apps_slide(background, app, output_path)
                text = f"{app.title}\n{app.subtitle}\n{app.description}"
                role = SlideRole.PARKEZ_PROMO if app.key == PARKEZ_APP.key else SlideRole.APP_STORE
            slides.append(SlidePlan(
                index=index, role=role, text=text,
                media=replace(background, local_path=output_path, width=self.settings.width, height=self.settings.height),
                fixed_asset=app is PARKEZ_APP,
            ))
        plan = VideoPlan(
            chosen_account="parkez:apps:" + ",".join(choices["app_ids"]),
            video_type=VideoType.PARKEZ_APPS, language=Language.ES, slides=slides,
        )
        script_path = self.renderer.write_script(plan, job_dir)
        self.state.log_job(self.state.build_job_record(
            job_id=job_id, chosen_account=plan.chosen_account,
            requested_accounts=[media.source_id for media in backgrounds], fallback_accounts=[],
            video_type=plan.video_type, language=Language.ES, video_path=None,
            script_path=str(script_path), gender=request.gender.value,
            user_id=request.user_id, chat_id=request.chat_id,
        ))
        # No partial consumption: download/render/script failures leave every queue untouched.
        self.state.commit_parkez_apps_choices(choices, app_ids, image_ids, hook_ids, copy_ids)
        self._cleanup_old_outputs()
        return GenerationResult(
            video_path=None, script_path=script_path, preview_text="\n\n".join(slide.text for slide in slides),
            social_copy=social_copy, chosen_account=plan.chosen_account, video_type=plan.video_type,
            language=Language.ES, fallback_accounts=[], slides=slides, separate_slide_text=False,
        )

    def _create_parkez_advice_locked(self, request: VideoRequest) -> GenerationResult:
        pack_id, _ = self.state.peek_next_parkez_advice_pack_id(PARKEZ_ADVICE_PACK_IDS)
        if pack_id is None:
            raise ValueError("No hay consejos de ParkEz disponibles.")
        design_id, _ = self.state.peek_next_parkez_advice_design_id(pack_id, PARKEZ_ADVICE_DESIGN_IDS)
        if design_id is None:
            raise ValueError("No hay diseños de consejos de ParkEz disponibles.")
        background = AdviceBackground(design_id)
        tips = parkez_advice_tips(pack_id, background)
        hook_id, _ = self.state.peek_next_parkez_advice_hook_id(PARKEZ_ADVICE_HOOK_IDS)
        copy_id, _ = self.state.peek_next_parkez_advice_social_copy_id(
            pack_id, PARKEZ_ADVICE_SOCIAL_COPY_IDS,
        )
        if hook_id is None or copy_id is None:
            raise ValueError("No hay textos de consejos de ParkEz disponibles.")
        social_copy = parkez_advice_social_copy(pack_id, background, copy_id=copy_id, hook_id=hook_id)
        job_id = self._build_job_id()
        job_dir = self._job_output_dir(job_id, request.user_id)
        r2_selection = self._download_next_parkez_advice_image_from_r2(job_dir)
        slides_dir = job_dir / "slides"
        slides_dir.mkdir(parents=True, exist_ok=True)
        output_path = slides_dir / "slide_01.png"
        script_text = format_advice_script(tips)
        self.renderer.render_parkez_advice_card(tips, Language.ES, background).convert("RGB").save(
            output_path, format="PNG", optimize=True,
        )
        media = MediaCandidate(
            source_account="parkez_advice",
            source_id=f"parkez:consejos:{design_id}:{pack_id}",
            local_path=output_path,
            permalink="",
            caption="",
            width=self.settings.width,
            height=self.settings.height,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        r2_media = self._normalize_advice_image(r2_selection.media, job_dir, label="ParkEz")
        plan = VideoPlan(
            chosen_account=media.source_id,
            video_type=VideoType.PARKEZ_ADVICE,
            language=Language.ES,
            slides=[
                SlidePlan(index=1, role=SlideRole.ADVICE_CARD, text=script_text, media=media, fixed_asset=True),
                SlidePlan(index=2, role=SlideRole.ADVICE_R2_CLEAN, text="", media=r2_media, fixed_asset=False),
            ],
        )
        script_path = self.renderer.write_script(plan, job_dir)
        self.state.log_job(self.state.build_job_record(
            job_id=job_id,
            chosen_account=plan.chosen_account,
            requested_accounts=[r2_media.source_id],
            fallback_accounts=[],
            video_type=plan.video_type,
            language=Language.ES,
            video_path=None,
            script_path=str(script_path),
            gender=request.gender.value,
            user_id=request.user_id,
            chat_id=request.chat_id,
        ))
        # Consume choices only after both images and the job record are ready.
        self.state.remember_parkez_advice_pack_choice(pack_id, PARKEZ_ADVICE_PACK_IDS)
        self.state.remember_parkez_advice_design_choice(pack_id, design_id, PARKEZ_ADVICE_DESIGN_IDS)
        self.state.remember_parkez_advice_image_choice(r2_selection.queue_id, list(r2_selection.queue_ids))
        self.state.remember_parkez_advice_hook_choice(hook_id, PARKEZ_ADVICE_HOOK_IDS)
        self.state.remember_parkez_advice_social_copy_choice(pack_id, copy_id, PARKEZ_ADVICE_SOCIAL_COPY_IDS)
        self._cleanup_old_outputs()
        return GenerationResult(
            video_path=None,
            script_path=script_path,
            preview_text=script_text,
            social_copy=social_copy,
            chosen_account=plan.chosen_account,
            video_type=plan.video_type,
            language=Language.ES,
            fallback_accounts=[],
            slides=plan.slides,
            separate_slide_text=False,
        )

    def _create_advice_card_locked(self, request: VideoRequest) -> GenerationResult:
        try:
            language = Language(request.language)
        except (TypeError, ValueError):
            language = Language.ES
        phase = self.state.get_type_4_advice_phase(
            cycle_length=ADVICE_ROTATION_CYCLE_LENGTH
        )
        background, tips, pack_index = advice_selection(phase, language)
        job_id = self._build_job_id()
        job_dir = self._job_output_dir(job_id, request.user_id)
        r2_selection = self._download_next_type_4_image_from_r2(job_dir)
        slides_dir = job_dir / "slides"
        slides_dir.mkdir(parents=True, exist_ok=True)
        output_path = slides_dir / "slide_01.png"
        script_text = format_advice_script(tips)

        image = self.renderer.render_advice_card(
            tips,
            language,
            background,
            rotation_index=phase,
        )
        image.convert("RGB").save(
            output_path,
            format="PNG",
            optimize=True,
        )
        media = MediaCandidate(
            source_account="tipo4_consejos",
            source_id=f"advice:{phase}:{language.value}",
            local_path=output_path,
            permalink="",
            caption="",
            width=self.settings.width,
            height=self.settings.height,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        advice_slide = SlidePlan(
            index=1,
            role=SlideRole.ADVICE_CARD,
            text=script_text,
            media=media,
            fixed_asset=True,
        )
        r2_media = self._normalize_type_4_image(
            r2_selection.media,
            job_dir,
        )
        r2_slide = SlidePlan(
            index=2,
            role=SlideRole.ADVICE_R2_CLEAN,
            text="",
            media=r2_media,
            fixed_asset=False,
        )
        plan = VideoPlan(
            chosen_account=f"tipo4:{background.value}:guion-{pack_index + 1}",
            video_type=VideoType.ADVICE,
            language=language,
            slides=[advice_slide, r2_slide],
            used_media_ids=[],
            fallback_accounts=[],
        )
        script_path = self.renderer.write_script(plan, job_dir)
        social_title, social_description, social_hashtags = advice_social_copy(
            language,
            pack_index,
            rotation_index=phase,
        )
        social_copy = SocialCopy(
            title=social_title,
            description=social_description,
            hashtags=social_hashtags,
            hook=ADVICE_EXTERNAL_HOOKS[language][phase % len(ADVICE_EXTERNAL_HOOKS[language])],
        )
        self.state.log_job(
            self.state.build_job_record(
                job_id=job_id,
                chosen_account=plan.chosen_account,
                requested_accounts=[r2_media.source_id],
                fallback_accounts=[],
                video_type=VideoType.ADVICE,
                language=language,
                video_path=None,
                script_path=str(script_path),
                gender=request.gender.value,
                user_id=request.user_id,
                chat_id=request.chat_id,
            )
        )
        if not self.state.remember_type_4_image_choice(
            r2_selection.queue_id,
            list(r2_selection.queue_ids),
        ):
            LOGGER.warning(
                "Type 4 R2 image queue choice %s was already consumed",
                r2_selection.queue_id,
            )
        if r2_selection.queue_restarted:
            LOGGER.info("Type 4 R2 image queue restarted after completing a cycle")
        self.state.advance_type_4_advice_phase(
            cycle_length=ADVICE_ROTATION_CYCLE_LENGTH
        )
        self._cleanup_old_outputs()
        return GenerationResult(
            video_path=None,
            script_path=script_path,
            preview_text=script_text,
            social_copy=social_copy,
            chosen_account=plan.chosen_account,
            video_type=VideoType.ADVICE,
            language=language,
            fallback_accounts=[],
            slides=list(plan.slides),
            pool_remaining=0,
            pool_low_stock=False,
            separate_slide_text=False,
        )

    def _download_next_type_4_image_from_r2(
        self,
        job_dir: Path,
    ) -> _AdviceR2Selection:
        prefix = (
            self.settings.r2_type_4_image_prefix.strip().strip("/")
            or DEFAULT_R2_TYPE_4_IMAGE_PREFIX
        )
        return self._download_next_advice_image_from_r2(job_dir, prefix=prefix)

    def _download_next_gograduate_image_from_r2(self, job_dir: Path) -> _AdviceR2Selection:
        prefix = (
            self.settings.r2_gograduate_image_prefix.strip().strip("/")
            or DEFAULT_R2_GOGRADUATE_IMAGE_PREFIX
        )
        return self._download_next_advice_image_from_r2(
            job_dir, prefix=prefix, video_type=VideoType.GOGRADUATE_TYPE_1,
        )

    def _download_next_parkez_advice_image_from_r2(self, job_dir: Path) -> _AdviceR2Selection:
        prefix = (
            self.settings.r2_parkez_advice_image_prefix.strip().strip("/")
            or self.settings.r2_cartools_image_prefix.strip().strip("/")
            or DEFAULT_R2_CARTOOLS_IMAGE_PREFIX
        )
        return self._download_next_advice_image_from_r2(
            job_dir, prefix=prefix, video_type=VideoType.PARKEZ_ADVICE,
        )

    def _download_next_advice_image_from_r2(
        self, job_dir: Path, *, prefix: str, video_type: VideoType = VideoType.ADVICE,
    ) -> _AdviceR2Selection:
        if video_type == VideoType.GOGRADUATE_TYPE_1:
            label, origin, source_key, source_prefix = "GoGraduate", "de GoGraduate", "gograduate", "r2-gograduate"
            peek_choice = self.state.peek_next_gograduate_image_id
        elif video_type == VideoType.PARKEZ_ADVICE:
            label, origin, source_key, source_prefix = "ParkEz", "de ParkEz", "parkez_advice", "r2-parkez-advice"
            peek_choice = self.state.peek_next_parkez_advice_image_id
        elif video_type == VideoType.ADVICE:
            label, origin, source_key, source_prefix = "El Tipo 4", "del Tipo 4", "type_4", "r2-type4"
            peek_choice = None
        else:
            raise ValueError("Tipo de consejos no disponible para la cola R2.")
        if (
            getattr(self, "r2_storage", None) is None
            or not self.r2_storage.is_configured
        ):
            raise ValueError(
                f"{label} necesita Cloudflare R2 configurado. Sube al menos "
                f"una imagen al prefijo {prefix!r}."
            )

        attempted_prefixes = [prefix]
        listing_prefix = f"{prefix}/" if prefix else ""
        bucket_prefix = self.settings.r2_bucket.strip().strip("/")
        qualified_bucket_prefix = f"{bucket_prefix}/" if bucket_prefix else ""
        tools_prefix = (
            self.settings.r2_cartools_image_prefix.strip().strip("/")
            or DEFAULT_R2_CARTOOLS_IMAGE_PREFIX
        )
        exclude_tools_priority = (
            video_type == VideoType.PARKEZ_ADVICE
            and prefix.removeprefix(qualified_bucket_prefix)
            == tools_prefix.removeprefix(qualified_bucket_prefix)
        )
        listed_images = self._list_advice_images(
            listing_prefix, exclude_priority=exclude_tools_priority,
        )
        if (
            not listed_images
            and qualified_bucket_prefix
            and prefix.startswith(qualified_bucket_prefix)
        ):
            fallback_prefix = prefix[len(qualified_bucket_prefix) :].strip("/")
            if fallback_prefix:
                attempted_prefixes.append(fallback_prefix)
                fallback_listing_prefix = f"{fallback_prefix}/"
                fallback_images = self._list_advice_images(
                    fallback_listing_prefix, exclude_priority=exclude_tools_priority,
                )
                if fallback_images:
                    LOGGER.info(
                        "R2 advice prefix %s included bucket %s; using %s",
                        prefix,
                        bucket_prefix,
                        fallback_prefix,
                    )
                    prefix = fallback_prefix
                    listing_prefix = fallback_listing_prefix
                    listed_images = fallback_images

        priority_prefix = f"{listing_prefix}{R2_PRIORITY_IMAGE_FOLDER}"
        is_type_4 = video_type == VideoType.ADVICE
        images_by_identity = self._r2_images_by_identity(
            listed_images,
            priority_prefix if is_type_4 else None,
            excluded_ids=TYPE_4_EXCLUDED_R2_IMAGE_IDS if is_type_4 else frozenset(),
        )
        if not is_type_4:
            images_by_identity = {
                f"{self.settings.r2_bucket}:{prefix}:{identity}": image
                for identity, image in images_by_identity.items()
            }
        if not images_by_identity:
            attempted = " o ".join(repr(item) for item in attempted_prefixes)
            raise ValueError(
                f"{label} necesita al menos una imagen en R2 bajo el "
                f"prefijo {attempted}."
            )

        queue_ids = list(images_by_identity)
        if peek_choice is None:
            selected_identity, queue_restarted = self.state.peek_next_type_4_image_id(
                queue_ids,
                priority_ids=[
                    image_id for image_id, image in images_by_identity.items()
                    if image.key.startswith(priority_prefix)
                ],
            )
        else:
            selected_identity, queue_restarted = peek_choice(queue_ids)
        selected = images_by_identity.get(str(selected_identity or ""))
        if selected is None:
            raise RuntimeError(f"La cola R2 {origin} no devolvió una imagen válida.")

        suffix = Path(selected.key).suffix.lower()
        if suffix not in R2_IMAGE_EXTENSIONS:
            suffix = ".jpg"
        inputs_dir = f"{source_key}_inputs"
        local_path = job_dir / inputs_dir / f"source_02{suffix}"
        downloaded = self.r2_storage.download(selected.key, local_path)
        try:
            with Image.open(downloaded) as image:
                width, height = ImageOps.exif_transpose(image).size
        except OSError as error:
            raise ValueError(
                f"La imagen {selected.key!r} {origin} no se pudo abrir."
            ) from error

        return _AdviceR2Selection(
            media=MediaCandidate(
                source_account=f"r2_{source_key}",
                source_id=f"{source_prefix}:{selected.key}",
                local_path=downloaded,
                permalink=f"r2:{selected.key}",
                caption=f"clean {label if video_type != VideoType.ADVICE else 'Type 4'} R2 image",
                width=width,
                height=height,
                created_at="r2",
            ),
            prefix=prefix,
            queue_id=str(selected_identity),
            queue_ids=tuple(queue_ids),
            queue_restarted=queue_restarted,
        )

    def _list_advice_images(
        self, listing_prefix: str, *, exclude_priority: bool = False,
    ) -> list[R2Object]:
        """Put the newest R2 uploads first, with a stable key order for ties."""
        priority_prefix = f"{listing_prefix}{R2_PRIORITY_IMAGE_FOLDER}"
        return sorted(
            (
                image
                for image in self.r2_storage.list_images(listing_prefix)
                if image.key.startswith(listing_prefix)
                and (not exclude_priority or not image.key.startswith(priority_prefix))
            ),
            key=lambda item: (
                -item.last_modified.timestamp()
                if item.last_modified is not None
                else float("inf"),
                item.key,
            ),
        )

    def _normalize_type_4_image(
        self,
        media: MediaCandidate,
        job_dir: Path,
    ) -> MediaCandidate:
        return self._normalize_advice_image(media, job_dir, label="Tipo 4")

    def _normalize_advice_image(
        self, media: MediaCandidate, job_dir: Path, *, label: str,
    ) -> MediaCandidate:
        origin = "del Tipo 4" if label == "Tipo 4" else f"de {label}"
        output_path = job_dir / "slides" / "slide_02.png"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with Image.open(media.local_path) as image:
                source = ImageOps.exif_transpose(image).convert("RGB")
                normalized = _cover_resize(
                    source,
                    self.settings.width,
                    self.settings.height,
                )
        except OSError as error:
            raise ValueError(
                f"La imagen R2 {origin} {media.local_path} no se pudo normalizar."
            ) from error
        normalized.save(
            output_path,
            format="PNG",
            optimize=True,
        )
        return replace(
            media,
            local_path=output_path,
            width=self.settings.width,
            height=self.settings.height,
        )

    def _create_car_tools_carousel_locked(
        self,
        request: VideoRequest,
    ) -> GenerationResult:
        slide_texts = car_tools_slide_texts()
        available_backgrounds = {
            background.local_path.name: background
            for background in self.selector.type_3_backgrounds()
        }
        missing_backgrounds = [
            filename
            for filename in CAR_TOOLS_BACKGROUND_FILES
            if filename not in available_backgrounds
        ]
        if missing_backgrounds:
            missing = ", ".join(missing_backgrounds)
            raise ValueError(
                "Faltan fondos seleccionados para el carrusel Tools en "
                f"tipo3/fondocolores: {missing}."
            )
        background_ids = list(CAR_TOOLS_BACKGROUND_FILES)
        background_id, background_queue_restarted = (
            self.state.peek_next_cartools_background_id(background_ids)
        )
        if background_id is None:
            raise ValueError(
                "No pude seleccionar el siguiente fondo para el carrusel Tools."
            )

        job_id = self._build_job_id()
        job_dir = self._job_output_dir(job_id, request.user_id)
        r2_selection = self._download_next_cartools_image_from_r2(job_dir)
        r2_media = r2_selection.media

        slides: list[SlidePlan] = []
        background = available_backgrounds[background_id]
        for index, role in enumerate(CAR_TOOLS_ROLES[:-1], start=1):
            slides.append(
                SlidePlan(
                    index=index,
                    role=role,
                    text=slide_texts[role],
                    media=replace(
                        background,
                        source_id=f"{background.source_id}:cartools:{index}",
                    ),
                    fixed_asset=True,
                )
            )
        slides.append(
            SlidePlan(
                index=len(CAR_TOOLS_ROLES),
                role=SlideRole.CAR_TOOL_R2,
                text=slide_texts[SlideRole.CAR_TOOL_R2],
                media=r2_media,
                fixed_asset=False,
            )
        )

        plan = VideoPlan(
            chosen_account=f"r2:{r2_selection.prefix}",
            video_type=VideoType.TOOLS,
            language=Language.ES,
            slides=slides,
            used_media_ids=[],
            fallback_accounts=[],
        )
        video_path, script_path = self._render_outputs(
            plan,
            job_dir,
            embed_slide_text=True,
        )
        social_copy_ids = list(CAR_TOOLS_SOCIAL_COPY_IDS)
        social_copy_id, social_copy_queue_restarted = (
            self.state.peek_next_cartools_social_copy_id(social_copy_ids)
        )
        if social_copy_id is None:
            raise RuntimeError(
                "No pude seleccionar el título y la descripción del carrusel Tools."
            )
        try:
            social_copy_index = social_copy_ids.index(social_copy_id)
            social_copy = car_tools_social_copies()[social_copy_index]
        except (IndexError, ValueError) as exc:
            raise RuntimeError(
                "La cola de textos del carrusel Tools contiene una opción inválida."
            ) from exc
        self.state.log_job(
            self.state.build_job_record(
                job_id=job_id,
                chosen_account=plan.chosen_account,
                requested_accounts=[r2_media.source_id],
                fallback_accounts=[],
                video_type=VideoType.TOOLS,
                language=Language.ES,
                video_path=str(video_path) if video_path is not None else None,
                script_path=str(script_path),
                gender=request.gender.value,
                user_id=request.user_id,
                chat_id=request.chat_id,
            )
        )
        if not self.state.remember_cartools_background_choice(
            background_id,
            background_ids,
        ):
            LOGGER.warning(
                "Car-tools background queue choice %s was already consumed",
                background_id,
            )
        if not self.state.remember_cartools_image_choice(
            r2_selection.queue_id,
            list(r2_selection.queue_ids),
        ):
            LOGGER.warning(
                "Car-tools R2 queue choice %s was already consumed",
                r2_selection.queue_id,
            )
        if not self.state.remember_cartools_social_copy_choice(
            social_copy_id,
            social_copy_ids,
        ):
            LOGGER.warning(
                "Car-tools social copy queue choice %s was already consumed",
                social_copy_id,
            )
        if r2_selection.queue_restarted:
            LOGGER.info("Car-tools R2 image queue restarted after completing a cycle")
        if background_queue_restarted:
            LOGGER.info("Car-tools background queue restarted after completing a cycle")
        if social_copy_queue_restarted:
            LOGGER.info("Car-tools social copy queue restarted after completing a cycle")
        self._cleanup_old_outputs()
        return GenerationResult(
            video_path=video_path,
            script_path=script_path,
            preview_text="\n\n".join(
                slide_texts[role]
                for role in CAR_TOOLS_ROLES
                if slide_texts[role]
            ),
            social_copy=social_copy,
            chosen_account=plan.chosen_account,
            video_type=VideoType.TOOLS,
            language=Language.ES,
            fallback_accounts=[],
            slides=list(plan.slides),
            pool_remaining=0,
            pool_low_stock=False,
            separate_slide_text=False,
        )

    def _download_next_cartools_image_from_r2(
        self,
        job_dir: Path,
    ) -> _CarToolsR2Selection:
        prefix = (
            self.settings.r2_cartools_image_prefix.strip().strip("/")
            or DEFAULT_R2_CARTOOLS_IMAGE_PREFIX
        )
        if (
            getattr(self, "r2_storage", None) is None
            or not self.r2_storage.is_configured
        ):
            raise ValueError(
                "El carrusel Tools necesita Cloudflare R2 configurado. Sube una "
                f"imagen al prefijo {prefix!r}."
            )

        attempted_prefixes = [prefix]
        listing_prefix = f"{prefix}/" if prefix else ""
        listed_images = self._list_cartools_images(listing_prefix)
        bucket_prefix = self.settings.r2_bucket.strip().strip("/")
        qualified_bucket_prefix = f"{bucket_prefix}/" if bucket_prefix else ""
        if (
            not listed_images
            and qualified_bucket_prefix
            and prefix.startswith(qualified_bucket_prefix)
        ):
            fallback_prefix = prefix[len(qualified_bucket_prefix) :].strip("/")
            if fallback_prefix:
                attempted_prefixes.append(fallback_prefix)
                fallback_listing_prefix = f"{fallback_prefix}/"
                fallback_images = self._list_cartools_images(
                    fallback_listing_prefix
                )
                if fallback_images:
                    LOGGER.info(
                        "R2 Tools prefix %s included bucket %s; using %s",
                        prefix,
                        bucket_prefix,
                        fallback_prefix,
                    )
                    prefix = fallback_prefix
                    listing_prefix = fallback_listing_prefix
                    listed_images = fallback_images
        priority_prefix = f"{listing_prefix}{R2_PRIORITY_IMAGE_FOLDER}"
        images_by_identity = self._r2_images_by_identity(listed_images, priority_prefix)
        # Determine priority from the original batch to preserve the saved
        # order of pending photos if that batch is excluded.
        priority_ids = [
            image_id
            for image_id, image in images_by_identity.items()
            if image.key.startswith(priority_prefix)
        ] or self._latest_cartools_upload_batch_ids(images_by_identity)
        images_by_identity = {
            image_id: image
            for image_id, image in images_by_identity.items()
            if image_id not in CARTOOLS_EXCLUDED_R2_IMAGE_IDS
        }
        if not images_by_identity:
            attempted = " o ".join(repr(item) for item in attempted_prefixes)
            raise ValueError(
                "El carrusel Tools necesita al menos una imagen en R2 bajo "
                f"el prefijo {attempted}."
            )

        queue_ids = list(images_by_identity)
        selected_identity, queue_restarted = self.state.peek_next_cartools_image_id(
            queue_ids,
            priority_ids=[
                image_id for image_id in priority_ids if image_id in images_by_identity
            ],
        )
        selected = images_by_identity.get(str(selected_identity or ""))
        if selected is None:
            raise RuntimeError("La cola R2 de Tools no devolvió una imagen válida.")

        suffix = Path(selected.key).suffix.lower()
        if suffix not in R2_IMAGE_EXTENSIONS:
            suffix = ".jpg"
        local_path = job_dir / "cartools_inputs" / f"source_{len(CAR_TOOLS_ROLES):02d}{suffix}"
        downloaded = self.r2_storage.download(selected.key, local_path)
        try:
            with Image.open(downloaded) as image:
                width, height = ImageOps.exif_transpose(image).size
        except OSError as error:
            raise ValueError(
                f"La imagen {selected.key!r} no se pudo abrir como imagen compatible."
            ) from error

        return _CarToolsR2Selection(
            media=MediaCandidate(
                source_account="r2_cartools",
                source_id=f"r2-cartools:{selected.key}",
                local_path=downloaded,
                permalink=f"r2:{selected.key}",
                caption="car tools queue image",
                width=width,
                height=height,
                created_at="r2",
            ),
            prefix=prefix,
            queue_id=str(selected_identity),
            queue_ids=tuple(queue_ids),
            queue_restarted=queue_restarted,
        )

    def _list_cartools_images(self, listing_prefix: str) -> list[R2Object]:
        return sorted(
            (
                image
                for image in self.r2_storage.list_images(listing_prefix)
                if image.key.startswith(listing_prefix)
            ),
            key=lambda item: item.key,
        )

    @staticmethod
    def _latest_cartools_upload_batch_ids(
        images_by_identity: dict[str, R2Object],
    ) -> list[str]:
        """Return the most recent R2 upload cluster in chronological order."""
        dated = [
            (identity, image, image.last_modified.timestamp())
            for identity, image in images_by_identity.items()
            if image.last_modified is not None
        ]
        if not dated:
            return []
        dated.sort(
            key=lambda item: (
                item[2],
                item[1].key,
            )
        )
        batch_start = 0
        for index in range(1, len(dated)):
            previous = dated[index - 1][2]
            current = dated[index][2]
            if current - previous > CARTOOLS_UPLOAD_BATCH_GAP_SECONDS:
                batch_start = index
        return [identity for identity, _image, _timestamp in dated[batch_start:]]

    def _create_type_5_carousel_locked(self, request: VideoRequest) -> GenerationResult:
        language = Language(request.language)
        slide_texts = type_5_slide_texts(language)
        business_pairs = {
            "+".join(role.value for role in pair): pair
            for pair in TYPE_5_BUSINESS_PAIRS
        }
        business_pair_ids = list(business_pairs)
        selected_business_pair_id, business_queue_restarted = (
            self.state.peek_next_type_5_business_pair_id(business_pair_ids)
        )
        business_roles = business_pairs[str(selected_business_pair_id)]
        roles = (SlideRole.HOOK, *business_roles, SlideRole.TYPE_5_AI_DROPSHIPPING)

        job_id = self._build_job_id()
        job_dir = self._job_output_dir(job_id, request.user_id)
        r2_selection = self._download_type_5_images_from_r2(job_dir)
        r2_media = r2_selection.media
        media = [*r2_media, self._build_type_5_dropradar_media()]
        slides = [
            SlidePlan(
                index=index,
                role=role,
                text=slide_texts[role],
                media=slide_media,
                fixed_asset=False,
            )
            for index, (role, slide_media) in enumerate(
                zip(roles, media, strict=True),
                start=1,
            )
        ]
        plan = VideoPlan(
            chosen_account=f"r2:{self.settings.r2_type_5_image_prefix}",
            video_type=VideoType.TYPE_5,
            language=language,
            slides=slides,
            used_media_ids=[],
            fallback_accounts=[],
        )
        video_path, script_path = self._render_outputs(
            plan,
            job_dir,
            embed_slide_text=False,
        )
        self.state.log_job(
            self.state.build_job_record(
                job_id=job_id,
                chosen_account=plan.chosen_account,
                requested_accounts=[item.source_id for item in r2_media],
                fallback_accounts=[],
                video_type=VideoType.TYPE_5,
                language=language,
                video_path=str(video_path) if video_path is not None else None,
                script_path=str(script_path),
                gender=request.gender.value,
                user_id=request.user_id,
                chat_id=request.chat_id,
            )
        )
        self.state.remember_type_5_priority_image_choices(r2_selection.priority_ids)
        self.state.remember_type_5_business_pair_choice(
            str(selected_business_pair_id), business_pair_ids,
        )
        social_copies = type_5_social_copies(language, business_roles)
        social_copy_ids = [f"type5-{index:02d}" for index in range(len(social_copies))]
        selected_social_id, social_queue_restarted = (
            self.state.get_next_type_5_social_copy_id(social_copy_ids)
        )
        try:
            selected_social_index = social_copy_ids.index(str(selected_social_id))
        except ValueError:
            selected_social_index = 0
        social_copy = social_copies[selected_social_index]
        if business_queue_restarted:
            LOGGER.info("Type 5 business queue restarted after completing a cycle")
        if social_queue_restarted:
            LOGGER.info("Type 5 social copy queue restarted after completing a cycle")
        self._cleanup_old_outputs()
        return GenerationResult(
            video_path=video_path,
            script_path=script_path,
            preview_text="\n\n".join(slide_texts[role] for role in roles),
            social_copy=social_copy,
            chosen_account=plan.chosen_account,
            video_type=VideoType.TYPE_5,
            language=language,
            fallback_accounts=[],
            slides=list(plan.slides),
            pool_remaining=0,
            pool_low_stock=False,
            separate_slide_text=True,
        )

    def _download_type_5_images_from_r2(
        self,
        job_dir: Path,
    ) -> _Type5R2Selection:
        if getattr(self, "r2_storage", None) is None or not self.r2_storage.is_configured:
            raise ValueError(
                "El Tipo 5 necesita Cloudflare R2 configurado. Sube las imagenes al "
                f"prefijo {self.settings.r2_type_5_image_prefix!r}."
            )
        prefix = self.settings.r2_type_5_image_prefix.strip().strip("/")
        listing_prefix = f"{prefix}/" if prefix else ""
        priority_prefix = f"{listing_prefix}{R2_PRIORITY_IMAGE_FOLDER}"
        listed_images = sorted(
            (
                image for image in self.r2_storage.list_images(listing_prefix)
                if image.key.startswith(listing_prefix)
            ),
            key=lambda item: (
                bool(re.search(r"\s\(\d+\)$", Path(item.key).stem)),
                item.key,
            ),
        )
        images = self._r2_images_by_identity(
            listed_images, priority_prefix, excluded_ids=TYPE_5_EXCLUDED_R2_IMAGE_IDS,
        )
        r2_image_count = len(TYPE_5_ROLES) - 1
        if len(images) < r2_image_count:
            raise ValueError(
                "El Tipo 5 necesita al menos tres imagenes diferentes en R2 bajo "
                f"el prefijo {prefix!r}; encontre {len(images)} imagenes unicas."
            )

        priority_images = {
            image_id: image for image_id, image in images.items()
            if image.key.startswith(priority_prefix)
        }
        selected_priority_ids = self.state.pending_type_5_priority_image_ids(
            list(priority_images)
        )[:r2_image_count]
        selected_images = [
            priority_images[image_id] for image_id in selected_priority_ids
        ]
        remaining_count = r2_image_count - len(selected_images)
        if remaining_count:
            candidates = list(images.values())
            if selected_images:
                candidates = [
                    image for image_id, image in images.items()
                    if image_id not in priority_images
                ]
                if len(candidates) < remaining_count:
                    candidates = [
                        image for image in images.values() if image not in selected_images
                    ]
            selected_images.extend(random.sample(candidates, k=remaining_count))
        inputs_dir = job_dir / "type_5_inputs"
        media: list[MediaCandidate] = []
        for index, selected_image in enumerate(selected_images, start=1):
            key = selected_image.key
            suffix = Path(key).suffix.lower()
            if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".avif"}:
                suffix = ".jpg"
            local_path = inputs_dir / f"source_{index:02d}{suffix}"
            downloaded = self.r2_storage.download(key, local_path)
            try:
                with Image.open(downloaded) as image:
                    width, height = ImageOps.exif_transpose(image).size
            except OSError as error:
                raise ValueError(
                    f"La imagen {key!r} no se pudo abrir como imagen compatible."
                ) from error
            media.append(
                MediaCandidate(
                    source_account="r2_type_5",
                    source_id=f"r2-type5:{key}",
                    local_path=downloaded,
                    permalink=f"r2:{key}",
                    caption="type 5 source image",
                    width=width,
                    height=height,
                    created_at="r2",
                )
            )
        return _Type5R2Selection(media, selected_priority_ids)

    def _build_type_5_dropradar_media(self) -> MediaCandidate:
        fixed_path = (
            self.settings.fixed_assets_dir / TYPE_5_DROPRADAR_FIXED_IMAGE_NAME
        )
        if not fixed_path.exists():
            raise FileNotFoundError(
                "No encuentro la imagen fija de Dropradar para la cuarta imagen "
                f"del Tipo 5: {fixed_path}."
            )
        try:
            with Image.open(fixed_path) as image:
                width, height = ImageOps.exif_transpose(image).size
        except OSError as error:
            raise ValueError(
                f"La imagen fija de Dropradar {fixed_path} no se pudo abrir."
            ) from error
        return MediaCandidate(
            source_account="fixed",
            source_id="fixed:imagen6",
            local_path=fixed_path,
            permalink="fixed://imagen6",
            caption=TYPE_5_DROPRADAR_FIXED_IMAGE_NAME,
            width=width,
            height=height,
            created_at="fixed",
        )

    def _create_story_carousel_locked(self, request: VideoRequest) -> GenerationResult:
        try:
            story_language = Language(request.language)
        except (TypeError, ValueError):
            story_language = Language.ES
        job_id = self._build_job_id()
        job_dir = self._job_output_dir(job_id, request.user_id)
        reference_image_path = request.reference_image_path
        reference_source = "foto de referencia"
        reserved_media_ids: list[str] = []
        if reference_image_path is None:
            (
                reference_image_path,
                reference_source,
                queue_restarted,
                reserved_media_id,
            ) = (
                self._download_story_reference_from_r2(job_dir, job_id)
            )
            reserved_media_ids.append(reserved_media_id)
            if queue_restarted:
                LOGGER.info("R2 story reference image queue restarted for type 4")
        try:
            if not reference_image_path.exists():
                raise FileNotFoundError(
                    f"No encuentro la foto de referencia: {reference_image_path}"
                )

            script_package = self.script_generator.generate(
                VideoType.TYPE_4,
                story_language,
                gender=request.gender,
                lowercase_text=False,
            )
            generated_media = self.story_image_generator.generate_slides(
                reference_image_path,
                job_dir,
            )
            if len(generated_media) != len(TYPE_4_ROLES) - 1:
                raise RuntimeError(
                    "El generador no devolvio las 6 imagenes esperadas para la Historia IA."
                )

            reference_media = self._copy_story_reference_image(
                reference_image_path,
                job_dir,
            )
            media_by_role = {
                role: media
                for role, media in zip(TYPE_4_ROLES[:-1], generated_media, strict=True)
            }
            media_by_role[SlideRole.STORY_ORIGINAL_REFERENCE] = reference_media

            slides = [
                SlidePlan(
                    index=index,
                    role=role,
                    text=script_package.slides_by_role[role],
                    media=media_by_role[role],
                    fixed_asset=role == SlideRole.STORY_ORIGINAL_REFERENCE,
                )
                for index, role in enumerate(TYPE_4_ROLES, start=1)
            ]
            plan = VideoPlan(
                chosen_account=reference_source,
                video_type=VideoType.TYPE_4,
                language=story_language,
                slides=slides,
                used_media_ids=list(reserved_media_ids),
                fallback_accounts=[],
            )
            video_path, script_path = self._render_outputs(plan, job_dir)

            if script_package.social_choice_key:
                self.state.set_last_social_choice(
                    VideoType.TYPE_4,
                    story_language,
                    script_package.social_choice_key,
                )
            self.state.log_job(
                self.state.build_job_record(
                    job_id=job_id,
                    chosen_account=plan.chosen_account,
                    requested_accounts=[reference_source],
                    fallback_accounts=[],
                    video_type=VideoType.TYPE_4,
                    language=story_language,
                    video_path=str(video_path) if video_path is not None else None,
                    script_path=str(script_path),
                    gender=request.gender.value,
                    user_id=request.user_id,
                    chat_id=request.chat_id,
                )
            )
        except Exception:
            self.state.release_media(reserved_media_ids, job_id)
            raise
        self._cleanup_old_outputs()
        return GenerationResult(
            video_path=video_path,
            script_path=script_path,
            preview_text=script_package.plain_text,
            social_copy=script_package.social_copy,
            chosen_account=plan.chosen_account,
            video_type=VideoType.TYPE_4,
            language=story_language,
            fallback_accounts=[],
            slides=list(plan.slides),
            pool_remaining=0,
            pool_low_stock=False,
            separate_slide_text=False,
        )

    def _download_story_reference_from_r2(
        self,
        job_dir: Path,
        job_id: str,
    ) -> tuple[Path, str, bool, str]:
        if getattr(self, "r2_storage", None) is None or not self.r2_storage.is_configured:
            raise ValueError(
                "La Historia IA necesita una imagen en R2. Configura R2 y sube imagenes "
                f"al prefijo {self.settings.r2_image_prefix!r}."
            )
        prefix = self.settings.r2_image_prefix
        images = self.r2_storage.list_images(prefix)
        effective_prefix = prefix
        if not images and prefix:
            LOGGER.warning(
                "R2 story reference prefix %r has no compatible images; trying whole bucket",
                prefix,
            )
            images = self.r2_storage.list_images("")
            effective_prefix = ""
        if not images:
            visible_keys = self._list_r2_keys_for_error(prefix)
            if not visible_keys and prefix:
                visible_keys = self._list_r2_keys_for_error("")
            if visible_keys:
                visible_line = " Objetos vistos: " + ", ".join(visible_keys[:8])
            elif prefix:
                visible_line = (
                    " No vi ningun objeto bajo ese prefijo ni imagenes compatibles "
                    "en el bucket."
                )
            else:
                visible_line = " No vi ningun objeto en el bucket."
            raise ValueError(
                "No encontre imagenes compatibles en R2"
                + (f" bajo el prefijo {prefix!r}." if prefix else ".")
                + visible_line
            )
        ordered_images = sorted(images, key=lambda item: item.key)
        reservation_by_key = {
            image.key: f"r2-story:{image.key}" for image in ordered_images
        }
        migrated_count = self.state.backfill_story_reference_reservations()
        if migrated_count:
            LOGGER.info(
                "Migrated %d historical R2 story reference reservation(s)",
                migrated_count,
            )
        unused_reservations = set(
            self.state.filter_unused(list(reservation_by_key.values()))
        )
        available_images = [
            image
            for image in ordered_images
            if reservation_by_key[image.key] in unused_reservations
        ]
        if not available_images:
            raise ValueError(
                "No quedan imagenes de referencia sin usar en R2. "
                "Todas las fotos del pool global ya fueron consumidas por algun usuario."
            )

        queue_restarted = False
        selected = available_images[0]
        reservation_key = reservation_by_key[selected.key]
        while available_images:
            selected_key, restarted = self.state.get_next_story_reference_image_id(
                f"r2:{effective_prefix}" if effective_prefix else "r2:*",
                [image.key for image in available_images],
            )
            queue_restarted = queue_restarted or restarted
            selected = next(
                image for image in available_images if image.key == selected_key
            )
            reservation_key = reservation_by_key[selected.key]
            if not self.state.reserve_media([reservation_key], job_id):
                break
            available_images = [
                image for image in available_images if image.key != selected.key
            ]
        else:
            raise RuntimeError(
                "Otro proceso reservo las ultimas imagenes de referencia disponibles."
            )
        LOGGER.info(
            "Selected R2 story reference %r (configured_prefix=%r, effective_prefix=%r)",
            selected.key,
            prefix,
            effective_prefix,
        )
        suffix = Path(selected.key).suffix.lower() or ".jpg"
        local_input = job_dir / "story_reference_input" / f"source{suffix}"
        try:
            downloaded = self.r2_storage.download(selected.key, local_input)
        except Exception:
            self.state.release_media([reservation_key], job_id)
            raise
        return downloaded, f"r2:{selected.key}", queue_restarted, reservation_key

    def _list_r2_keys_for_error(self, prefix: str) -> list[str]:
        try:
            client = self.r2_storage._boto_client()
            paginator = client.get_paginator("list_objects_v2")
            keys: list[str] = []
            for page in paginator.paginate(
                Bucket=self.settings.r2_bucket,
                Prefix=prefix.strip().lstrip("/"),
            ):
                for item in page.get("Contents", []):
                    key = str(item.get("Key") or "")
                    if key and not key.endswith("/"):
                        keys.append(key)
                    if len(keys) >= 8:
                        return keys
            return keys
        except Exception as error:  # noqa: BLE001
            return [f"no pude listar objetos para diagnostico: {error}"]

    def _create_extra_image_locked(self, request: VideoRequest) -> MediaCandidate:
        usernames = extract_usernames(
            request.account_inputs, len(request.account_inputs) or 1
        )
        usernames = self._without_excluded_accounts(usernames)
        if not usernames:
            raise ValueError("No se detectó la cuenta de Instagram para repetir.")
        account = usernames[0]

        conflicts: list[str] = []
        media: MediaCandidate | None = None
        media_ids: list[str] = []
        job_id = self._build_job_id()
        for attempt in range(1, 4):
            media = self._pick_extra_image_candidate(account, request.video_type)
            media_ids = self.selector.reservation_keys_for([media])
            already_used = self.state.reserve_media(media_ids, job_id)
            if not already_used:
                break
            conflicts.extend(already_used)
            LOGGER.warning(
                "Extra image reservation conflict on attempt %d for @%s: %s",
                attempt,
                account,
                ", ".join(already_used),
            )
            media = None
        if media is None:
            raise RuntimeError(
                "Otro job acaba de reservar la imagen extra. Reintenté pero "
                "sigue chocando: "
                + ", ".join(dict.fromkeys(conflicts))
            )

        try:
            job_dir = self._job_output_dir(job_id, request.user_id)
            normalized = self._normalize_extra_image(media, job_dir)
            self.state.log_job(
                self.state.build_job_record(
                    job_id=job_id,
                    chosen_account=account,
                    requested_accounts=[account],
                    fallback_accounts=[],
                    video_type=request.video_type,
                    language=request.language,
                    video_path=None,
                    script_path=str(normalized.local_path),
                    gender=request.gender.value,
                    user_id=request.user_id,
                    chat_id=request.chat_id,
                )
            )
        except Exception:
            self.state.release_media(media_ids, job_id)
            raise

        self._cleanup_old_outputs()
        return normalized

    def _pick_extra_image_candidate(
        self,
        account: str,
        video_type: VideoType,
    ) -> MediaCandidate:
        if hasattr(self, "pool"):
            try:
                return self.pool.pick_extra_image(account, video_type)
            except ValueError as pool_error:
                LOGGER.info(
                    "No valid extra image for @%s in pool, checking account directly: %s",
                    account,
                    pool_error,
                )

        try:
            candidates = self.collector.collect_one(account, use_cache=False)
        except TypeError:
            candidates = self.collector.collect_one(account)
        return self.selector.pick_extra_image(
            candidates,
            video_type,
            allow_plan_compatible_fallback=True,
        )

    def _render_outputs(
        self,
        plan: VideoPlan,
        job_dir: Path,
        *,
        embed_slide_text: bool = True,
    ) -> tuple[Path | None, Path]:
        LOGGER.info(
            "Preparing slide images for type %s job %s",
            plan.video_type.value,
            job_dir.name,
        )
        script_path = self.renderer.write_script(plan, job_dir)
        self._normalize_slide_images(
            plan,
            job_dir,
            embed_slide_text=embed_slide_text,
        )
        return None, script_path

    def _assert_single_source_account(self, plan: VideoPlan) -> None:
        source_accounts = {
            slide.media.source_account
            for slide in plan.slides
            if not slide.fixed_asset
            and slide.media.source_account != "fixed"
        }
        if len(source_accounts) > 1:
            raise RuntimeError(
                "El plan mezcla fotos de varias cuentas: "
                + ", ".join(f"@{account}" for account in sorted(source_accounts))
            )

    def _pick_and_reserve_plan(
        self,
        usernames: list[str],
        request: VideoRequest,
        job_id: str,
    ) -> tuple[VideoPlan, list[str]]:
        conflicts: list[str] = []
        all_tried: list[str] = []
        for attempt in range(1, 4):
            collected_for_pool: dict[str, list[MediaCandidate]] = {}
            plan, tried, plan_source = self._pick_plan_prefer_pool(
                usernames,
                request,
                collected_for_pool=collected_for_pool,
            )
            all_tried = _merge_preserving_order(all_tried, tried)
            already_used = self.state.reserve_media(plan.used_media_ids, job_id)
            if not already_used:
                if hasattr(self, "pool"):
                    self.pool.note_account_used(plan.chosen_account, request.video_type)
                if plan_source == "dynamic":
                    self._warm_pool_from_dynamic_candidates(collected_for_pool, plan)
                return plan, all_tried
            conflicts.extend(already_used)
            LOGGER.warning(
                "Plan reservation conflict on attempt %d for @%s: %s",
                attempt,
                plan.chosen_account,
                ", ".join(already_used),
            )
        raise RuntimeError(
            "Otro job acaba de reservar estas imagenes. He reintentado con otros "
            "planes pero siguen chocando: "
            + ", ".join(dict.fromkeys(conflicts))
        )

    def _pick_plan_prefer_pool(
        self,
        usernames: list[str],
        request: VideoRequest,
        *,
        collected_for_pool: dict[str, list[MediaCandidate]],
    ) -> tuple[VideoPlan, list[str], str]:
        if hasattr(self, "pool"):
            try:
                if request.video_type in {VideoType.PARKEZ, VideoType.PARKEZ_MODE3}:
                    plan, tried = self.pool.select_plan(
                        usernames,
                        request.video_type,
                        request.language,
                        skip_accounts=request.skip_accounts,
                        gender=request.gender,
                    )
                else:
                    plan, tried = self.pool.select_plan(
                        usernames,
                        request.video_type,
                        request.language,
                        skip_accounts=request.skip_accounts,
                    )
                return plan, tried, "pool"
            except ValueError as error:
                LOGGER.info(
                    "Pool has no viable plan for type %s; falling back to dynamic fetch: %s",
                    request.video_type.value,
                    error,
                )

        plan, tried = self._pick_account_with_plan(
            usernames,
            request,
            collected_by_account=collected_for_pool,
        )
        return plan, tried, "dynamic"

    def _pick_account_with_plan(
        self,
        usernames: list[str],
        request: VideoRequest,
        *,
        collected_by_account: dict[str, list[MediaCandidate]] | None = None,
    ) -> tuple[VideoPlan, list[str]]:
        # Shuffle all accounts and try them one by one. The account choice is
        # intentionally pure random; if a picked account cannot produce the
        # requested video, the next random account gets a chance.
        skipped = {
            account.strip().lstrip("@").lower()
            for account in request.skip_accounts
            if account.strip().lstrip("@")
        }
        ordered = [
            username
            for username in self._ordered_accounts_for_pick(
                usernames, request.video_type
            )
            if username.lower() not in skipped
        ]
        if not ordered:
            raise InstagramCollectorError(
                "No quedan cuentas disponibles despues de aplicar los descartes."
            )
        max_attempts = self._max_account_attempts(len(ordered))
        tried: list[str] = []
        errors: list[str] = []
        last_plan_error: str | None = None
        max_posts = self._dynamic_pick_max_posts()
        for username in ordered[:max_attempts]:
            tried.append(username)
            try:
                candidates = self._collect_one_for_dynamic_pick(
                    username,
                    max_posts=max_posts,
                )
            except InstagramCollectorError as error:
                LOGGER.warning("@%s descartada (fetch): %s", username, error)
                errors.append(f"@{username}: {error}")
                continue
            if collected_by_account is not None:
                collected_by_account[username] = candidates

            try:
                if request.video_type in {VideoType.PARKEZ, VideoType.PARKEZ_MODE3}:
                    plan = self.selector.create_plan(
                        {username: candidates},
                        request.video_type,
                        request.language,
                        gender=request.gender,
                    )
                else:
                    plan = self.selector.create_plan(
                        {username: candidates},
                        request.video_type,
                        request.language,
                    )
                LOGGER.info(
                    "Selected random viable account @%s after %d attempt(s)",
                    plan.chosen_account,
                    len(tried),
                )
                return plan, tried
            except ValueError as error:
                last_plan_error = str(error)
                LOGGER.info(
                    "No viable plan after %d/%d tested account(s): %s",
                    len(tried),
                    max_attempts,
                    error,
                )
                continue
        if last_plan_error:
            errors.append(last_plan_error)
        raise InstagramCollectorError(
            f"Ninguna de las {len(tried)} cuentas probadas dio imagenes utilizables "
            f"(de {len(usernames)} disponibles).\n"
            + "\n".join(errors)
        )

    def _warm_pool_from_dynamic_candidates(
        self,
        collected_by_account: dict[str, list[MediaCandidate]],
        plan: VideoPlan,
    ) -> None:
        if not hasattr(self, "pool") or not hasattr(self.pool, "add_candidates"):
            return
        candidates = collected_by_account.get(plan.chosen_account, [])
        if not candidates:
            return
        try:
            added = self.pool.add_candidates(candidates)
        except Exception as error:  # noqa: BLE001
            LOGGER.info(
                "No pude calentar el pool con @%s tras fallback dinamico: %s",
                plan.chosen_account,
                error,
            )
            return
        if added:
            LOGGER.info(
                "Dynamic fallback warmed pool with %d extra item(s) from @%s",
                added,
                plan.chosen_account,
            )

    def _ordered_accounts_for_pick(
        self,
        usernames: list[str],
        video_type: VideoType,
    ) -> list[str]:
        shuffled = list(usernames)
        random.shuffle(shuffled)
        sample = ", ".join(f"@{username}" for username in shuffled[:12])
        LOGGER.info(
            "Account picker: pure random order over %d account(s); first candidates: %s",
            len(shuffled),
            sample,
        )
        return shuffled

    def _collect_one_for_dynamic_pick(
        self,
        username: str,
        *,
        max_posts: int | None,
    ) -> list[MediaCandidate]:
        if max_posts is None:
            return self.collector.collect_one(username)
        return self.collector.collect_one(username, max_posts=max_posts)

    def _dynamic_pick_max_posts(self) -> int | None:
        configured = int(
            getattr(self.settings, "dynamic_pick_max_posts_per_account", 0) or 0
        )
        if configured <= 0:
            return None
        account_limit = int(getattr(self.settings, "max_posts_per_account", 0) or 0)
        if account_limit <= 0:
            return max(1, configured)
        return min(account_limit, max(1, configured))

    def _without_excluded_accounts(self, usernames: list[str]) -> list[str]:
        excluded = self.state.read_excluded_accounts()
        return [username for username in usernames if username.lower() not in excluded]

    def _max_account_attempts(self, available_count: int) -> int:
        configured = self.settings.account_pick_attempts
        limit = configured if configured > 0 else DEFAULT_ACCOUNT_PICK_ATTEMPTS
        max_attempts = min(available_count, max(1, limit))
        if max_attempts < available_count:
            LOGGER.info(
                "Account picker will try %d/%d account(s). Set ACCOUNT_PICK_ATTEMPTS "
                "higher if you want a wider search.",
                max_attempts,
                available_count,
            )
        return max_attempts

    @staticmethod
    def _template_video_language(language: Language) -> Language:
        try:
            parsed = Language(language)
        except (TypeError, ValueError):
            return Language.ES
        return parsed if parsed in TEMPLATE_VIDEO_SOCIAL_COPIES else Language.ES

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _ensure_directories(self) -> None:
        for directory in (
            self.settings.data_dir,
            self.settings.downloads_dir,
            self.settings.outputs_dir,
            self.settings.state_dir,
            self.settings.template_videos_dir,
            self.settings.r2_downloads_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def _download_template_video_from_r2(
        self,
        prefix: str | None,
        _job_dir: Path,
    ) -> tuple[Path, bool]:
        r2_prefix = (
            prefix.strip().lstrip("/")
            if prefix and prefix.strip()
            else self.settings.r2_input_prefix
        )
        videos = self.r2_storage.list_videos(r2_prefix)
        if not videos:
            scope = f" bajo el prefijo {r2_prefix!r}" if r2_prefix else ""
            raise ValueError(f"No encontré videos en R2{scope}.")
        ordered_videos = sorted(videos, key=lambda item: item.key)
        videos_by_identity = {
            self._r2_template_content_identity(video): video
            for video in ordered_videos
        }
        selected_identity, queue_restarted = self.state.get_next_template_video_id(
            f"r2:{r2_prefix}",
            list(videos_by_identity),
            legacy_aliases={
                video.key: self._r2_template_content_identity(video)
                for video in ordered_videos
            },
        )
        selected = videos_by_identity.get(
            selected_identity,
            next(iter(videos_by_identity.values())),
        )
        suffix = Path(selected.key).suffix.lower() or ".mp4"
        object_identity = "|".join(
            (
                self.settings.r2_bucket,
                self.settings.r2_account_id or self.settings.r2_endpoint_url,
                selected.key,
                str(getattr(selected, "etag", "") or ""),
            )
        )
        cache_name = (
            hashlib.sha256(object_identity.encode("utf-8")).hexdigest()[:20]
            + f"-{selected.size}"
            + suffix
        )
        cache_dir = (
            self.settings.data_dir
            / "r2_downloads"
            / "template_cache"
        )
        local_input = cache_dir / cache_name
        if local_input.exists() and local_input.stat().st_size > 0:
            try:
                os.utime(local_input, None)
            except OSError:
                pass
            self._prune_r2_template_cache(cache_dir, keep_path=local_input)
            LOGGER.info("Using cached R2 template video %s", selected.key)
            return local_input, queue_restarted
        self._prune_r2_template_cache(cache_dir)
        partial_input = local_input.with_suffix(local_input.suffix + ".part")
        try:
            downloaded = self.r2_storage.download(selected.key, partial_input)
            if not downloaded.exists() or downloaded.stat().st_size <= 0:
                raise RuntimeError(
                    f"R2 devolvio un video vacio para {selected.key}."
                )
            local_input.parent.mkdir(parents=True, exist_ok=True)
            os.replace(downloaded, local_input)
        except Exception:
            try:
                partial_input.unlink()
            except OSError:
                pass
            raise
        self._prune_r2_template_cache(cache_dir, keep_path=local_input)
        return local_input, queue_restarted

    @staticmethod
    def _prune_r2_template_cache(
        cache_dir: Path,
        *,
        keep_path: Path | None = None,
    ) -> None:
        if not cache_dir.exists():
            return
        now = time.time()
        cached_files: list[tuple[Path, os.stat_result]] = []
        for path in cache_dir.iterdir():
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if path.suffix.lower() == ".part":
                if now - stat.st_mtime >= R2_TEMPLATE_PARTIAL_MAX_AGE_SECONDS:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                continue
            cached_files.append((path, stat))

        cached_files.sort(key=lambda item: item[1].st_mtime, reverse=True)
        retained_items = 0
        retained_bytes = 0
        for path, stat in cached_files:
            must_keep = keep_path is not None and path == keep_path
            within_limits = (
                retained_items < R2_TEMPLATE_CACHE_MAX_ITEMS
                and retained_bytes + stat.st_size <= R2_TEMPLATE_CACHE_MAX_BYTES
            )
            if must_keep or within_limits:
                retained_items += 1
                retained_bytes += stat.st_size
                continue
            try:
                path.unlink()
            except OSError:
                pass

    def _resolve_template_video_dir(self, folder: str | None) -> Path:
        if folder is None or not folder.strip():
            return self.settings.template_videos_dir
        path = Path(folder.strip().strip('"'))
        if path.is_absolute():
            return path
        return self.settings.root_dir / path

    def _pick_template_video(self, source_dir: Path) -> tuple[Path, bool]:
        if not source_dir.exists():
            raise ValueError(
                "No encuentro la carpeta de videos plantilla: "
                f"{source_dir}. Pon MP4 ahi o define TEMPLATE_VIDEOS_DIR."
            )
        if not source_dir.is_dir():
            raise ValueError(f"La ruta no es una carpeta: {source_dir}")
        candidates = [
            path
            for path in source_dir.iterdir()
            if path.is_file() and path.suffix.lower() in VIDEO_TEMPLATE_EXTENSIONS
        ]
        if not candidates:
            raise ValueError(
                "No encontré videos .mp4/.mov/.m4v/.webm en "
                f"{source_dir}."
            )
        ordered_candidates = sorted(candidates)
        identities_by_path = {
            path: self._local_template_content_identity(path)
            for path in ordered_candidates
        }
        candidates_by_identity = {
            identity: path for path, identity in identities_by_path.items()
        }
        selected_id, queue_restarted = self.state.get_next_template_video_id(
            f"local:{source_dir.resolve()}",
            list(candidates_by_identity),
            legacy_aliases={
                str(path.resolve()): identity
                for path, identity in identities_by_path.items()
            },
        )
        return (
            candidates_by_identity.get(
                selected_id,
                next(iter(candidates_by_identity.values())),
            ),
            queue_restarted,
        )

    @staticmethod
    def _local_template_content_identity(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return f"sha256:{digest.hexdigest()}"

    @staticmethod
    def _r2_template_content_identity(video) -> str:
        etag = str(getattr(video, "etag", "") or "").strip().strip('"').lower()
        if etag:
            return f"etag:{etag}:{int(getattr(video, 'size', 0) or 0)}"
        # Older/test R2 listings may not expose an ETag. The key is then the
        # strongest stable identity available without downloading every object.
        return f"key:{video.key}"

    def _r2_images_by_identity(
        self,
        images: list[R2Object],
        priority_prefix: str | None = None,
        *,
        excluded_ids: frozenset[str] = frozenset(),
    ) -> dict[str, R2Object]:
        identified_images = []
        for image in images:
            image_id = self._r2_template_content_identity(image)
            if image_id not in excluded_ids:
                identified_images.append((image_id, image))
        catalog_ids = {
            image_id for image_id, image in identified_images
            if priority_prefix and not image.key.startswith(priority_prefix)
        }
        images_by_identity: dict[str, R2Object] = {}
        for image_id, image in identified_images:
            if (
                priority_prefix and image_id in catalog_ids
                and image.key.startswith(priority_prefix)
            ):
                continue
            images_by_identity.setdefault(image_id, image)
        return images_by_identity

    def _normalize_slide_images(
        self,
        plan: VideoPlan,
        job_dir: Path,
        *,
        embed_slide_text: bool = True,
    ) -> None:
        # Telegram-bound images share the same vertical TikTok carousel format
        # (1080x1920 by default). Generated panels use cover; the fixed original
        # uses the renderer's blurred fit so the full photo remains visible.
        target_width = self.settings.width
        target_height = self.settings.height
        slides_dir = job_dir / "slides"
        slides_dir.mkdir(parents=True, exist_ok=True)
        for slide in plan.slides:
            source_path = slide.media.local_path
            if not source_path.exists():
                if plan.video_type == VideoType.PARKEZ_MODE3:
                    raise FileNotFoundError(f"Falta una imagen de mode3: {source_path}")
                continue
            if (
                plan.video_type in {VideoType.PARKEZ, VideoType.PARKEZ_MODE3}
                and slide.role == SlideRole.PARKEZ_PROMO
            ):
                # The user supplied these clean closing images explicitly and
                # expects that exact asset, not a resized or recompressed copy.
                continue
            out_path = slides_dir / f"slide_{slide.index:02d}.png"
            try:
                separate_hook = (
                    plan.video_type in {VideoType.TYPE_1, VideoType.TYPE_2}
                    and slide.role == SlideRole.HOOK
                )
                # Keep the original text for the script and Telegram message;
                # only the rendered hook image receives a clean copy.
                render_slide = (
                    slide
                    if embed_slide_text and not separate_hook
                    else replace(slide, text="")
                )
                normalized = self.renderer.render_slide_still(
                    render_slide, plan.video_type
                ).convert("RGB")
                normalized.save(
                    out_path,
                    format="PNG",
                    optimize=True,
                )
            except OSError as error:
                if plan.video_type == VideoType.PARKEZ_MODE3:
                    # Never consume photos/copy for an incomplete mode3 carousel.
                    raise
                LOGGER.warning(
                    "No pude normalizar %s: %s", source_path, error
                )
                continue
            slide.media = replace(
                slide.media,
                local_path=out_path,
                width=target_width,
                height=target_height,
            )

    def _copy_story_reference_image(
        self,
        reference_image_path: Path,
        job_dir: Path,
    ) -> MediaCandidate:
        reference_dir = job_dir / "story_reference"
        reference_dir.mkdir(parents=True, exist_ok=True)
        suffix = reference_image_path.suffix.lower() or ".jpg"
        output_path = reference_dir / f"original_reference{suffix}"
        shutil.copy2(reference_image_path, output_path)
        with Image.open(output_path) as image:
            width, height = image.size
        return MediaCandidate(
            source_account="story_reference",
            source_id=f"story_reference:{output_path.name}",
            local_path=output_path,
            permalink=f"file://{output_path.name}",
            caption="original reference image",
            width=width,
            height=height,
            created_at="reference",
        )

    def _normalize_extra_image(
        self,
        media: MediaCandidate,
        job_dir: Path,
    ) -> MediaCandidate:
        target_width = self.settings.width
        target_height = self.settings.height
        extra_dir = job_dir / "extra"
        extra_dir.mkdir(parents=True, exist_ok=True)
        out_path = extra_dir / "extra_01.png"
        with Image.open(media.local_path) as image:
            normalized = _cover_resize(
                image.convert("RGB"), target_width, target_height
            )
        normalized.save(
            out_path,
            format="PNG",
            optimize=True,
        )
        media.local_path = out_path
        media.width = target_width
        media.height = target_height
        return media

    def _build_job_id(self) -> str:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return f"{timestamp}-{uuid4().hex[:8]}"

    def _job_output_dir(self, job_id: str, user_id: int | None) -> Path:
        if user_id is None:
            return self.settings.outputs_dir / job_id
        return self.settings.outputs_dir / "users" / str(user_id) / job_id

    def _cleanup_old_outputs(self) -> None:
        retention_days = self.settings.output_retention_days
        if retention_days <= 0:
            return
        now_monotonic = time.monotonic()
        last_cleanup = getattr(self, "_last_output_cleanup_monotonic", None)
        if last_cleanup is not None and now_monotonic - last_cleanup < 3600:
            return
        self._last_output_cleanup_monotonic = now_monotonic
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        outputs_dir = self.settings.outputs_dir
        if not outputs_dir.exists():
            return
        candidates = [
            child
            for child in outputs_dir.iterdir()
            if child.is_dir() and child.name != "users"
        ]
        users_dir = outputs_dir / "users"
        if users_dir.is_dir():
            candidates.extend(
                job_dir
                for user_dir in users_dir.iterdir()
                if user_dir.is_dir()
                for job_dir in user_dir.iterdir()
                if job_dir.is_dir()
            )
        for child in candidates:
            try:
                mtime = datetime.fromtimestamp(child.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            if mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)


def _running_in_container() -> bool:
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    lowered = cgroup.lower()
    return any(token in lowered for token in ("docker", "kubepods", "containerd"))
