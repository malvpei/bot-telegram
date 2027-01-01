import asyncio
import json
import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from app import bot as bot_module
from app.config import get_settings, parse_tiktok_draft_times
from app.models import (
    GenerationResult,
    Language,
    MediaCandidate,
    SlidePlan,
    SlideRole,
    SocialCopy,
    VideoGender,
    VideoType,
)
from app.tiktok_drafts import (
    MAX_TITLE_UTF16,
    STATUS_IN_INBOX,
    DraftResult,
    TikTokDraftError,
    TikTokDrafts,
    clip_utf16,
)
from app.upload_site import create_upload_app


BASE_URL = "https://bot.example.com"


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeHttp:
    """Sustituye a requests: nunca sale a internet."""

    def __init__(self):
        self.calls = []
        self.token_responses = []
        self.init_response = {"data": {"publish_id": "p_inbox~1"}, "error": {"code": "ok"}}
        self.status_responses = [
            {"data": {"status": "PROCESSING_DOWNLOAD"}, "error": {"code": "ok"}},
            {"data": {"status": STATUS_IN_INBOX}, "error": {"code": "ok"}},
        ]

    def post(self, url, **kwargs):
        self.calls.append(("post", url, kwargs))
        if url.endswith("/v2/oauth/token/"):
            return FakeResponse(self.token_responses.pop(0))
        if url.endswith("/v2/post/publish/content/init/"):
            return FakeResponse(self.init_response)
        if url.endswith("/v2/post/publish/status/fetch/"):
            payload = (
                self.status_responses.pop(0)
                if len(self.status_responses) > 1
                else self.status_responses[0]
            )
            return FakeResponse(payload)
        raise AssertionError(f"unexpected POST {url}")

    def get(self, url, **kwargs):
        self.calls.append(("get", url, kwargs))
        if url.endswith("/v2/user/info/"):
            return FakeResponse(
                {"data": {"user": {"display_name": "Manuel"}}, "error": {"code": "ok"}}
            )
        raise AssertionError(f"unexpected GET {url}")

    def sent(self, suffix):
        return [call for call in self.calls if call[1].endswith(suffix)]


def _tokens(access="access-1", refresh="refresh-1"):
    return {
        "access_token": access,
        "expires_in": 7200,
        "refresh_token": refresh,
        "refresh_expires_in": 180 * 86400,
        "open_id": "open-123",
        "scope": "user.info.basic,video.upload",
        "token_type": "Bearer",
    }


def _settings(tmp_path, **overrides):
    values = {
        "data_dir": tmp_path,
        "state_dir": tmp_path / "state",
        "tiktok_drafts_enabled": True,
        "tiktok_client_key": "key-abc",
        "tiktok_client_secret": "secret-xyz",
        "tiktok_public_base_url": BASE_URL,
        "tiktok_account_label": "manuel.drop",
        "tiktok_drafts_per_day": 2,
        "tiktok_draft_times": ("08:00", "17:00"),
        "batch_timezone": "Europe/Madrid",
        "tiktok_media_retention_days": 3,
        "tiktok_signature_file_name": "",
        "tiktok_signature_file_content": "",
    }
    values.update(overrides)
    return replace(get_settings(), **values)


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def _drafts(tmp_path, **overrides):
    http = FakeHttp()
    clock = Clock()
    drafts = TikTokDrafts(
        _settings(tmp_path, **overrides),
        http=http,
        clock=clock,
        sleep=clock.sleep,
    )
    return drafts, http, clock


def _connect(drafts, http):
    http.token_responses.append(_tokens())
    state = drafts.connect_url().split("state=")[1]
    return drafts.complete_connection(state, "code-1")


def _png(path: Path, size=(1080, 1920)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (30, 90, 160)).save(path, format="PNG")
    return path


def test_clip_utf16_counts_an_emoji_as_two_units():
    assert clip_utf16("a" * 95, MAX_TITLE_UTF16) == "a" * 90
    assert clip_utf16("\U0001F680" * 50, MAX_TITLE_UTF16) == "\U0001F680" * 45
    assert clip_utf16("  hola  ", 90) == "hola"


def test_missing_configuration_names_what_the_server_lacks(tmp_path):
    drafts, _http, _clock = _drafts(
        tmp_path,
        tiktok_drafts_enabled=False,
        tiktok_client_secret="",
        tiktok_public_base_url="http://203.0.113.7:8000",
    )

    missing = drafts.missing_configuration()

    assert "TIKTOK_DRAFTS_ENABLED=true" in missing
    assert "TIKTOK_CLIENT_SECRET" in missing
    assert any("https://" in item for item in missing)
    with pytest.raises(TikTokDraftError):
        drafts.connect_url()

    ip_only, _http, _clock = _drafts(
        tmp_path, tiktok_public_base_url="https://203.0.113.7"
    )
    assert any("dominio" in item for item in ip_only.missing_configuration())


def test_connecting_stores_the_account_and_never_shows_secrets(tmp_path):
    drafts, http, _clock = _drafts(tmp_path)

    link = drafts.connect_url()
    assert link.startswith("https://www.tiktok.com/v2/auth/authorize/?")
    assert "client_key=key-abc" in link
    assert "scope=user.info.basic%2Cvideo.upload" in link
    assert "redirect_uri=https%3A%2F%2Fbot.example.com%2Ftiktok%2Fcallback" in link
    assert "secret-xyz" not in link

    http.token_responses.append(_tokens())
    summary = drafts.complete_connection(link.split("state=")[1], "code-1")

    assert summary["display_name"] == "Manuel"
    assert summary["valid_until"]
    assert "access-1" not in json.dumps(summary)
    assert "refresh-1" not in json.dumps(summary)
    token_call = http.sent("/v2/oauth/token/")[0][2]
    assert token_call["data"]["grant_type"] == "authorization_code"
    assert token_call["data"]["redirect_uri"] == f"{BASE_URL}/tiktok/callback"
    assert token_call["data"]["client_secret"] == "secret-xyz"
    stored = tmp_path / "state" / "tiktok_drafts.json"
    assert json.loads(stored.read_text())["account"]["refresh_token"] == "refresh-1"
    if os.name == "posix":
        assert stored.stat().st_mode & 0o777 == 0o600
    assert drafts.is_connected()


def test_a_connection_link_works_once_and_expires(tmp_path):
    drafts, http, clock = _drafts(tmp_path)
    state = drafts.connect_url().split("state=")[1]
    http.token_responses.append(_tokens())
    drafts.complete_connection(state, "code-1")

    with pytest.raises(TikTokDraftError):
        drafts.complete_connection(state, "code-2")
    with pytest.raises(TikTokDraftError):
        drafts.complete_connection("made-up", "code-3")

    late = drafts.connect_url().split("state=")[1]
    clock.now += 16 * 60
    with pytest.raises(TikTokDraftError):
        drafts.complete_connection(late, "code-4")
    assert len(http.sent("/v2/oauth/token/")) == 1


def test_a_connection_without_the_upload_permission_is_refused(tmp_path):
    drafts, http, _clock = _drafts(tmp_path)
    state = drafts.connect_url().split("state=")[1]
    http.token_responses.append({**_tokens(), "scope": "user.info.basic"})

    with pytest.raises(TikTokDraftError):
        drafts.complete_connection(state, "code-1")

    assert not drafts.is_connected()


def test_publish_sends_a_draft_never_a_public_post(tmp_path):
    drafts, http, clock = _drafts(tmp_path)
    _connect(drafts, http)
    slides = [
        _png(tmp_path / "job" / "slide_01.png"),
        _png(tmp_path / "job" / "slide_02.png", size=(2160, 3840)),
        tmp_path / "job" / "missing.png",
    ]

    result = drafts.publish_slides(
        slides,
        title="t" * 120,
        description="Texto del post #dropshipping",
    )

    assert result == DraftResult(
        publish_id="p_inbox~1",
        status=STATUS_IN_INBOX,
        photos=2,
        folder=result.folder,
    )
    assert result.delivered and not result.still_processing
    call = http.sent("/v2/post/publish/content/init/")[0][2]
    body = call["json"]
    assert call["headers"]["Authorization"] == "Bearer access-1"
    assert body["post_mode"] == "MEDIA_UPLOAD"
    assert body["media_type"] == "PHOTO"
    assert body["source_info"]["source"] == "PULL_FROM_URL"
    assert body["source_info"]["photo_cover_index"] == 0
    assert body["source_info"]["photo_images"] == [
        f"{BASE_URL}/tiktok/media/{result.folder}/01.jpg",
        f"{BASE_URL}/tiktok/media/{result.folder}/02.jpg",
    ]
    assert len(body["post_info"]["title"]) <= MAX_TITLE_UTF16
    assert body["post_info"]["description"] == "Texto del post #dropshipping"
    assert "privacy_level" not in body["post_info"]
    for name in ("01.jpg", "02.jpg"):
        path = drafts.resolve_media_file(result.folder, name)
        with Image.open(path) as image:
            assert image.format == "JPEG"
            assert image.width <= 1080 and image.height <= 1920
    assert clock.slept == [5.0]


def test_the_access_permission_is_renewed_and_the_new_one_kept(tmp_path):
    drafts, http, clock = _drafts(tmp_path)
    _connect(drafts, http)
    clock.now += 3 * 3600
    http.token_responses.append(_tokens(access="access-2", refresh="refresh-2"))

    drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])

    refresh_call = http.sent("/v2/oauth/token/")[1][2]["data"]
    assert refresh_call["grant_type"] == "refresh_token"
    assert refresh_call["refresh_token"] == "refresh-1"
    init_call = http.sent("/v2/post/publish/content/init/")[0][2]
    assert init_call["headers"]["Authorization"] == "Bearer access-2"
    stored = json.loads((tmp_path / "state" / "tiktok_drafts.json").read_text())
    assert stored["account"]["refresh_token"] == "refresh-2"
    assert stored["account"]["display_name"] == "Manuel"

    drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])
    assert len(http.sent("/v2/oauth/token/")) == 2


def test_a_revoked_permission_asks_to_connect_again(tmp_path):
    drafts, http, clock = _drafts(tmp_path)
    _connect(drafts, http)
    clock.now += 3 * 3600
    http.token_responses.append(
        {"error": "invalid_grant", "error_description": "Refresh token is invalid"}
    )

    with pytest.raises(TikTokDraftError) as caught:
        drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])

    assert caught.value.code == "access_token_invalid"
    assert "/tiktok" in str(caught.value)
    assert not http.sent("/v2/post/publish/content/init/")


def test_too_many_pending_drafts_is_explained_and_photos_removed(tmp_path):
    drafts, http, _clock = _drafts(tmp_path)
    _connect(drafts, http)
    http.init_response = {
        "data": {},
        "error": {"code": "spam_risk_too_many_pending_share", "message": "x"},
    }

    with pytest.raises(TikTokDraftError) as caught:
        drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])

    assert caught.value.code == "spam_risk_too_many_pending_share"
    assert "24 horas" in str(caught.value)
    assert list((tmp_path / "tiktok_media").iterdir()) == []


def test_a_failed_download_reports_the_reason(tmp_path):
    drafts, http, _clock = _drafts(tmp_path)
    _connect(drafts, http)
    http.status_responses = [
        {
            "data": {"status": "FAILED", "fail_reason": "photo_pull_failed"},
            "error": {"code": "ok"},
        }
    ]

    with pytest.raises(TikTokDraftError) as caught:
        drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])

    assert caught.value.code == "photo_pull_failed"


def test_a_slow_download_is_reported_as_still_processing(tmp_path):
    drafts, http, _clock = _drafts(tmp_path)
    _connect(drafts, http)
    http.status_responses = [
        {"data": {"status": "PROCESSING_DOWNLOAD"}, "error": {"code": "ok"}}
    ]

    result = drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])

    assert result.status == "PROCESSING_DOWNLOAD"
    assert result.still_processing and not result.delivered


def test_publishing_without_an_account_asks_to_connect(tmp_path):
    drafts, http, _clock = _drafts(tmp_path)

    with pytest.raises(TikTokDraftError) as caught:
        drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])

    assert caught.value.code == "not_connected"
    assert http.calls == []


def test_a_batch_is_served_once_and_the_daily_cap_holds(tmp_path):
    drafts, _http, _clock = _drafts(tmp_path)

    assert drafts.claim_slot("2027-01-02|08:00|Europe/Madrid|1", day="2027-01-02") == (True, "")
    claimed_again, reason = drafts.claim_slot(
        "2027-01-02|08:00|Europe/Madrid|1", day="2027-01-02"
    )
    assert not claimed_again and reason
    drafts.finish_slot(
        "2027-01-02|08:00|Europe/Madrid|1", status=STATUS_IN_INBOX, publish_id="p1"
    )
    assert drafts.claim_slot("2027-01-02|17:00|Europe/Madrid|1", day="2027-01-02")[0]
    drafts.finish_slot("2027-01-02|17:00|Europe/Madrid|1", status="failed", detail="x")
    # Un envio fallido no gasta el cupo del dia.
    assert drafts.claim_slot("2027-01-02|20:00|Europe/Madrid|1", day="2027-01-02")[0]
    drafts.finish_slot("2027-01-02|20:00|Europe/Madrid|1", status=STATUS_IN_INBOX)
    over, reason = drafts.claim_slot(
        "2027-01-02|22:00|Europe/Madrid|1", day="2027-01-02"
    )
    assert not over and "tope" in reason
    assert drafts.sent_on("2027-01-02") == 2
    assert drafts.claim_slot("2027-01-03|08:00|Europe/Madrid|1", day="2027-01-03")[0]
    assert drafts.last_result()["status"] == STATUS_IN_INBOX


def test_old_photo_folders_are_removed(tmp_path):
    drafts, http, clock = _drafts(tmp_path)
    _connect(drafts, http)
    first = drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])
    old_folder = tmp_path / "tiktok_media" / first.folder
    stale = clock.now - 4 * 86400
    os.utime(old_folder, (stale, stale))

    second = drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])

    assert not old_folder.exists()
    assert drafts.resolve_media_file(second.folder, "01.jpg") is not None


def _site(tmp_path, monkeypatch=None, **overrides):
    settings = _settings(
        tmp_path,
        upload_site_enabled=True,
        upload_site_username="admin",
        upload_site_password="clave-de-prueba",
        **overrides,
    )
    return settings, create_upload_app(settings, storage_client=object()).test_client()


def test_photos_are_public_but_the_upload_pages_keep_their_password(tmp_path):
    settings, client = _site(tmp_path)
    http = FakeHttp()
    drafts = TikTokDrafts(settings, http=http)
    _connect(drafts, http)
    result = drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])

    photo = client.get(f"/tiktok/media/{result.folder}/01.jpg")

    assert photo.status_code == 200
    assert photo.mimetype == "image/jpeg"
    assert client.get("/images").status_code == 401
    assert client.get(f"/tiktok/media/{result.folder}/02.jpg").status_code == 404
    assert client.get(f"/tiktok/media/{result.folder}/../../state/tiktok_drafts.json").status_code == 404
    assert client.get("/tiktok/media/short/01.jpg").status_code == 404
    assert client.get(f"/tiktok/media/{result.folder}/01.png").status_code == 404
    assert client.get("/tiktok/state/tiktok_drafts.json").status_code == 404


def test_tiktok_routes_do_not_exist_while_drafts_are_off(tmp_path):
    settings, _client = _site(tmp_path)
    http = FakeHttp()
    drafts = TikTokDrafts(settings, http=http)
    _connect(drafts, http)
    result = drafts.publish_slides([_png(tmp_path / "job" / "slide_01.png")])
    off = replace(settings, tiktok_drafts_enabled=False)
    client = create_upload_app(off, storage_client=object()).test_client()

    assert client.get(f"/tiktok/media/{result.folder}/01.jpg").status_code == 404
    assert client.get("/tiktok/callback?state=a&code=b").status_code == 404


def test_only_tiktok_routes_answer_when_the_upload_site_is_off(tmp_path):
    settings = _settings(tmp_path, upload_site_enabled=False, upload_site_password="")
    client = create_upload_app(
        settings, storage_client=object(), tiktok_only=True
    ).test_client()

    assert client.get("/images").status_code == 404
    assert client.get("/").status_code == 404
    assert client.get("/tiktok/callback?state=a&code=b").status_code == 400


def test_the_signature_file_is_served_at_the_verified_prefix(tmp_path):
    _settings_value, client = _site(
        tmp_path,
        tiktok_signature_file_name="tiktokAbC123.txt",
        tiktok_signature_file_content="tiktok-developers-site-verification=AbC123",
    )

    response = client.get("/tiktok/media/tiktokAbC123.txt")

    assert response.status_code == 200
    assert response.mimetype == "text/plain"
    assert response.get_data(as_text=True) == "tiktok-developers-site-verification=AbC123"
    assert client.get("/tiktok/media/otro.txt").status_code == 404


def test_the_callback_connects_the_account(tmp_path, monkeypatch):
    settings, client = _site(tmp_path)
    http = FakeHttp()
    http.token_responses.append(_tokens())
    monkeypatch.setattr("app.tiktok_drafts.requests.post", http.post)
    monkeypatch.setattr("app.tiktok_drafts.requests.get", http.get)
    state = TikTokDrafts(settings).connect_url().split("state=")[1]

    refused = client.get("/tiktok/callback?state=made-up&code=x")
    denied = client.get(f"/tiktok/callback?error=access_denied&state={state}")
    connected = client.get(f"/tiktok/callback/?state={state}&code=code-1")

    assert refused.status_code == 400
    assert denied.status_code == 400
    assert connected.status_code == 200
    assert "Manuel" in connected.get_data(as_text=True)
    assert "access-1" not in connected.get_data(as_text=True)
    assert TikTokDrafts(settings).is_connected()
    assert client.get(f"/tiktok/callback?state={state}&code=code-1").status_code == 400


# ----------------------------------------------------------------------
# Historia diaria con horario propio
# ----------------------------------------------------------------------
class FakeDrafts:
    account_label = "manuel.drop"

    def __init__(
        self, *, connected=True, missing=(), error=None, claim=True, notify=None
    ):
        self.notify = notify
        self.connected = connected
        self.missing = list(missing)
        self.error = error
        self.claim = claim
        self.published = []
        self.claimed = []
        self.finished = []

    def missing_configuration(self):
        return list(self.missing)

    def is_connected(self):
        return self.connected

    def notify_chat(self):
        return self.notify

    def claim_slot(self, slot, *, day):
        self.claimed.append((slot, day))
        return (True, "") if self.claim else (False, "esa tanda ya se atendio")

    def finish_slot(self, slot, **kwargs):
        self.finished.append((slot, kwargs))

    def publish_slides(self, paths, *, title="", description=""):
        self.published.append((list(paths), title, description))
        if self.error:
            raise self.error
        return DraftResult(
            publish_id="p1", status=STATUS_IN_INBOX, photos=len(paths), folder="f"
        )


class FakeService:
    def __init__(self, result):
        self.result = result
        self.requests = []

    def create_video(self, request):
        self.requests.append(request)
        return self.result


def _story(tmp_path):
    slides = []
    for index, (role, text) in enumerate(
        [(SlideRole.HOOK, "Gancho de la historia"), (SlideRole.OCTOBER, "Octubre")],
        start=1,
    ):
        path = _png(tmp_path / "job" / f"slide_{index:02d}.png", size=(108, 192))
        slides.append(
            SlidePlan(
                index=index,
                role=role,
                text=text,
                media=MediaCandidate(
                    source_account="cuenta",
                    source_id=f"id{index}",
                    local_path=path,
                    permalink="",
                    caption="",
                    width=108,
                    height=192,
                    created_at="",
                ),
            )
        )
    return GenerationResult(
        video_path=None,
        script_path=tmp_path / "script.txt",
        preview_text="",
        social_copy=SocialCopy(
            title="Titulo", description="Descripcion", hashtags=["#uno", "#dos"]
        ),
        chosen_account="cuenta",
        video_type=VideoType.TYPE_1,
        language=Language.ES,
        fallback_accounts=[],
        slides=slides,
    )


@pytest.fixture
def story_bot(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(bot_module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        bot_module,
        "_load_accounts_by_gender",
        lambda _settings: {VideoGender.MALE: ["cuenta"], VideoGender.FEMALE: []},
    )
    sent = {"messages": [], "albums": []}

    async def fake_send_message(_application, _chat_id, text, **_kwargs):
        sent["messages"].append(text)

    async def fake_send_slides(_application, _chat_id, slides, **_kwargs):
        sent["albums"].append(list(slides))

    monkeypatch.setattr(bot_module, "_send_message", fake_send_message)
    monkeypatch.setattr(bot_module, "_send_slides_text_then_image", fake_send_slides)
    service = FakeService(_story(tmp_path))
    application = SimpleNamespace(bot_data={"service": service})

    def use(drafts):
        monkeypatch.setattr(bot_module, "_tiktok_drafts", lambda: drafts)
        return drafts

    return SimpleNamespace(
        application=application, service=service, sent=sent, use=use
    )


SLOT = "2027-01-02|08:00|Europe/Madrid"


def _run_scheduled(story_bot):
    asyncio.run(
        bot_module._send_scheduled_tiktok_story(
            story_bot.application,
            chat_id=100,
            user_id=10,
            scheduled_slot=SLOT,
        )
    )


def test_a_scheduled_time_leaves_a_type_1_story_as_a_draft(story_bot):
    drafts = story_bot.use(FakeDrafts())

    _run_scheduled(story_bot)

    request = story_bot.service.requests[0]
    assert request.video_type == VideoType.TYPE_1
    assert request.language == Language.ES
    assert request.gender == VideoGender.MALE
    assert request.account_inputs == ["cuenta"]
    assert drafts.claimed == [(SLOT, "2027-01-02")]
    paths, title, description = drafts.published[0]
    assert [path.name for path in paths] == ["slide_01.png", "slide_02.png"]
    assert title == "Titulo"
    assert description == "Descripcion #uno #dos"
    assert drafts.finished == [
        (SLOT, {"status": STATUS_IN_INBOX, "publish_id": "p1", "detail": ""})
    ]
    messages = story_bot.sent["messages"]
    assert "manuel.drop" in messages[0]
    assert "Gancho de la historia" in messages
    assert any("Borrador en TikTok" in text for text in messages)
    # Las fotos ya estan en TikTok: no se repite el album en Telegram.
    assert story_bot.sent["albums"] == []


def test_a_time_already_served_does_not_create_another_story(story_bot):
    drafts = story_bot.use(FakeDrafts(claim=False))

    _run_scheduled(story_bot)

    assert story_bot.service.requests == []
    assert drafts.published == []
    assert story_bot.sent["messages"] == []


def test_when_tiktok_refuses_the_story_arrives_in_telegram(story_bot):
    drafts = story_bot.use(
        FakeDrafts(error=TikTokDraftError("no hay sitio", code="spam_risk_too_many_pending_share"))
    )

    _run_scheduled(story_bot)

    assert len(story_bot.sent["albums"]) == 1
    assert any("TikTok no acepto el borrador" in text for text in story_bot.sent["messages"])
    assert drafts.finished[0][1]["status"] == "failed"


def test_without_a_connected_account_nothing_is_generated(story_bot):
    drafts = story_bot.use(FakeDrafts(connected=False))

    _run_scheduled(story_bot)

    assert story_bot.service.requests == []
    assert drafts.claimed == []
    assert any("/tiktok" in text for text in story_bot.sent["messages"])


def test_with_drafts_off_nothing_is_sent(story_bot, tmp_path, monkeypatch):
    off = _settings(tmp_path, tiktok_drafts_enabled=False)
    monkeypatch.setattr(bot_module, "get_settings", lambda: off)
    drafts = story_bot.use(FakeDrafts())

    _run_scheduled(story_bot)

    assert story_bot.service.requests == []
    assert drafts.claimed == []
    assert story_bot.sent["messages"] == []


def test_a_story_that_cannot_be_created_is_reported_not_raised(story_bot):
    drafts = story_bot.use(FakeDrafts())

    def broken(_request):
        raise ValueError("sin fotos")

    story_bot.service.create_video = broken

    _run_scheduled(story_bot)

    assert drafts.finished == [(SLOT, {"status": "failed", "detail": "sin fotos"})]
    assert any("sin fotos" in text for text in story_bot.sent["messages"])


def test_batches_no_longer_send_anything_to_tiktok(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    calls = []

    async def fake_story(_application, **kwargs):
        calls.append(kwargs)

    async def fake_send_message(*_args, **_kwargs):
        return SimpleNamespace()

    async def fake_edit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(bot_module, "_send_scheduled_tiktok_story", fake_story)
    monkeypatch.setattr(bot_module, "_send_message", fake_send_message)
    monkeypatch.setattr(bot_module, "_edit_batch_status", fake_edit)
    monkeypatch.setattr(bot_module, "build_batch_plan", lambda _count, _phase: [])

    async def run():
        application = SimpleNamespace(
            bot_data={"service": SimpleNamespace(state=bot_module._batch_store())}
        )
        await bot_module._run_batch(
            application, chat_id=100, user_id=10, count=5, source="manual"
        )
        await bot_module._run_batch(
            application,
            chat_id=100,
            user_id=10,
            count=5,
            source="para las 08:00",
            scheduled_slot="2027-01-02|08:00|Europe/Madrid|100",
        )

    try:
        asyncio.run(run())
    finally:
        get_settings.cache_clear()

    assert calls == []


def test_draft_times_accept_a_list_and_ignore_what_is_not_a_time():
    assert parse_tiktok_draft_times("") == ("08:00", "17:00")
    assert parse_tiktok_draft_times("17:30, 9:05") == ("09:05", "17:30")
    assert parse_tiktok_draft_times("25:00; tarde; 8:5; 21:00") == ("21:00",)
    assert parse_tiktok_draft_times("mañana") == ("08:00", "17:00")


def test_the_owner_chat_is_remembered_for_the_notices(tmp_path):
    drafts, _http, _clock = _drafts(tmp_path)

    assert drafts.notify_chat() is None
    drafts.remember_chat(555, 10)
    drafts.remember_chat(555, 10)

    assert _drafts(tmp_path)[0].notify_chat() == (555, 10)


class FakeJobQueue:
    def __init__(self, names=()):
        self.removed = []
        self.added = []
        self._existing = [
            SimpleNamespace(
                name=name, schedule_removal=lambda name=name: self.removed.append(name)
            )
            for name in names
        ]

    def jobs(self, _pattern=None):
        return list(self._existing)

    def run_daily(self, callback, *, time, data, name, job_kwargs):
        self.added.append(
            SimpleNamespace(
                callback=callback, time=time, data=data, name=name, kwargs=job_kwargs
            )
        )


def test_the_story_has_its_own_daily_times_without_a_batch_schedule(
    tmp_path, monkeypatch
):
    settings = _settings(tmp_path)
    monkeypatch.setattr(bot_module, "get_settings", lambda: settings)
    queue = FakeJobQueue(names=[f"{bot_module.TIKTOK_JOB_NAME_PREFIX}08:00"])

    bot_module._replace_tiktok_story_jobs(SimpleNamespace(job_queue=queue))

    assert queue.removed == [f"{bot_module.TIKTOK_JOB_NAME_PREFIX}08:00"]
    assert [job.name for job in queue.added] == [
        f"{bot_module.TIKTOK_JOB_NAME_PREFIX}08:00",
        f"{bot_module.TIKTOK_JOB_NAME_PREFIX}17:00",
    ]
    assert [(job.time.hour, job.time.minute) for job in queue.added] == [(8, 0), (17, 0)]
    assert all(str(job.time.tzinfo) == "Europe/Madrid" for job in queue.added)
    assert all(
        job.callback is bot_module._tiktok_story_callback for job in queue.added
    )


def test_with_drafts_off_no_story_time_is_scheduled(tmp_path, monkeypatch):
    settings = _settings(tmp_path, tiktok_drafts_enabled=False)
    monkeypatch.setattr(bot_module, "get_settings", lambda: settings)
    queue = FakeJobQueue(names=[f"{bot_module.TIKTOK_JOB_NAME_PREFIX}08:00"])

    bot_module._replace_tiktok_story_jobs(SimpleNamespace(job_queue=queue))
    bot_module._replace_tiktok_story_jobs(SimpleNamespace(job_queue=None))

    assert queue.removed == [f"{bot_module.TIKTOK_JOB_NAME_PREFIX}08:00"]
    assert queue.added == []


def test_the_real_scheduler_accepts_the_story_times(tmp_path, monkeypatch):
    from telegram.ext import ApplicationBuilder

    settings = _settings(tmp_path)
    monkeypatch.setattr(bot_module, "get_settings", lambda: settings)
    application = ApplicationBuilder().token("123:ABC").build()

    bot_module._replace_tiktok_story_jobs(application)
    bot_module._replace_tiktok_story_jobs(application)

    jobs = application.job_queue.jobs(rf"^{bot_module.TIKTOK_JOB_NAME_PREFIX}")
    assert [job.name for job in jobs] == [
        f"{bot_module.TIKTOK_JOB_NAME_PREFIX}08:00",
        f"{bot_module.TIKTOK_JOB_NAME_PREFIX}17:00",
    ]
    triggers = [str(job.job.trigger) for job in jobs]
    assert "hour='8', minute='0'" in triggers[0]
    assert "hour='17', minute='0'" in triggers[1]
    assert all(str(job.job.trigger.timezone) == "Europe/Madrid" for job in jobs)


MADRID = ZoneInfo("Europe/Madrid")


def test_the_story_time_is_todays_or_last_nights():
    at = lambda *parts: datetime(*parts, tzinfo=MADRID)

    target = bot_module._tiktok_story_target("08:00", MADRID, now=at(2027, 1, 2, 8, 0, 3))
    assert bot_module._tiktok_story_slot(target, "Europe/Madrid") == SLOT
    # El planificador puede despertar un instante antes de la hora.
    early = bot_module._tiktok_story_target("08:00", MADRID, now=at(2027, 1, 2, 7, 59, 59))
    assert early == target
    late_night = bot_module._tiktok_story_target(
        "23:50", MADRID, now=at(2027, 1, 3, 0, 10)
    )
    assert late_night == at(2027, 1, 2, 23, 50)


def test_the_daily_job_sends_the_story_to_the_owner_chat(story_bot, monkeypatch):
    drafts = story_bot.use(FakeDrafts(notify=(555, 10)))
    story_bot.application.bot_data["batch_lock"] = asyncio.Lock()

    asyncio.run(bot_module._run_tiktok_story_slot(story_bot.application, SLOT))

    assert drafts.claimed == [(SLOT, "2027-01-02")]
    request = story_bot.service.requests[0]
    assert (request.chat_id, request.user_id) == (555, 10)
    assert drafts.finished[0][1]["status"] == STATUS_IN_INBOX


def test_without_a_remembered_chat_the_owner_receives_it(story_bot, monkeypatch):
    drafts = story_bot.use(FakeDrafts())
    monkeypatch.setattr(
        bot_module,
        "_telegram_state_store",
        lambda: SimpleNamespace(get_owner_user_id=lambda: 77),
    )

    asyncio.run(bot_module._run_tiktok_story_slot(story_bot.application, SLOT))

    request = story_bot.service.requests[0]
    assert (request.chat_id, request.user_id) == (77, 77)
    assert drafts.claimed == [(SLOT, "2027-01-02")]


def test_a_bot_without_owner_sends_nothing(story_bot, monkeypatch):
    drafts = story_bot.use(FakeDrafts())
    monkeypatch.setattr(
        bot_module,
        "_telegram_state_store",
        lambda: SimpleNamespace(get_owner_user_id=lambda: None),
    )

    asyncio.run(bot_module._run_tiktok_story_slot(story_bot.application, SLOT))

    assert story_bot.service.requests == []
    assert drafts.claimed == []


def test_the_story_waits_for_a_running_batch(story_bot):
    story_bot.use(FakeDrafts(notify=(555, 10)))
    order = []

    async def run():
        lock = asyncio.Lock()
        story_bot.application.bot_data["batch_lock"] = lock
        await lock.acquire()
        task = asyncio.ensure_future(
            bot_module._run_tiktok_story_slot(story_bot.application, SLOT)
        )
        await asyncio.sleep(0.05)
        order.append(len(story_bot.service.requests))
        lock.release()
        await task
        order.append(len(story_bot.service.requests))

    asyncio.run(run())

    assert order == [0, 1]


def test_a_restart_soon_after_the_time_still_sends_the_story(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(bot_module, "get_settings", lambda: settings)
    slots = []

    async def fake_run(_application, slot):
        slots.append(slot)

    monkeypatch.setattr(bot_module, "_run_tiktok_story_slot", fake_run)

    def queue_at(*parts):
        tasks = []

        def create_task(coroutine, name=None):
            tasks.append(name)
            asyncio.run(coroutine)

        queued = bot_module._queue_missed_tiktok_story(
            SimpleNamespace(create_task=create_task),
            now=datetime(*parts, tzinfo=MADRID),
        )
        return queued, tasks

    assert queue_at(2027, 1, 2, 8, 20) == (True, ["tiktok-catchup-20270102-0800"])
    assert slots == [SLOT]
    assert queue_at(2027, 1, 2, 7, 59) == (False, [])
    assert queue_at(2027, 1, 2, 10, 0) == (False, [])
    assert slots == [SLOT]
