from contextlib import nullcontext
from io import BytesIO
from pathlib import Path

import pytest
import requests
from PIL import Image, UnidentifiedImageError

from thumbnail_studio.services.image_tools import (
    MAX_YOUTUBE_THUMBNAIL_BYTES,
    YOUTUBE_UPLOAD_SIZE,
    download_image,
    pick_best_thumbnail_url,
    prepare_youtube_thumbnail,
)


def test_pick_best_thumbnail_url_prefers_highest_available():
    thumbnails = {
        "default": {"url": "https://example.com/default.jpg"},
        "high": {"url": "https://example.com/high.jpg"},
        "maxres": {"url": "https://example.com/maxres.jpg"},
    }

    assert pick_best_thumbnail_url(thumbnails) == "https://example.com/maxres.jpg"


def test_prepare_youtube_thumbnail_resizes_and_compresses(tmp_path: Path):
    source = tmp_path / "source.png"
    output = tmp_path / "thumb.jpg"

    Image.new("RGB", (5000, 3000), color=(27, 98, 177)).save(source)

    prepare_youtube_thumbnail(source, output)

    with Image.open(output) as generated:
        assert generated.size == YOUTUBE_UPLOAD_SIZE

    assert output.stat().st_size <= MAX_YOUTUBE_THUMBNAIL_BYTES


@pytest.mark.parametrize("url", [
    "https://example.test/thumbnail.jpg",
    "http://i.ytimg.com/image.jpg",
    "https://i.ytimg.com.example.test/a.jpg",
    "https://i.ytimg.com:8000/image.jpg",
    "https://someone@i.ytimg.com/image.jpg",
])
def test_untrusted_sources_are_rejected_before_download(tmp_path, monkeypatch, url):
    def unexpected_request(*args, **kwargs):
        pytest.fail("Only a YouTube image host should be contacted")

    monkeypatch.setattr(requests, "get", unexpected_request)
    with pytest.raises(ValueError):
        download_image(url, tmp_path / "source.jpg")
    assert not list(tmp_path.iterdir())


def fake_response(monkeypatch, status, content):
    def get(_url, **kwargs):
        assert kwargs["allow_redirects"] is False
        assert kwargs["stream"] is True
        response = requests.Response()
        response.status_code = status
        response._content = content
        response._content_consumed = True
        return nullcontext(response)

    monkeypatch.setattr(requests, "get", get)


@pytest.mark.parametrize("status, content", [(302, b""), (200, b"invalid"), (200, b"x" * 17)])
def test_bad_download_preserves_existing_thumbnail(tmp_path, monkeypatch, status, content):
    monkeypatch.setattr("thumbnail_studio.services.image_tools.MAX_YOUTUBE_THUMBNAIL_BYTES", 16)
    fake_response(monkeypatch, status, content)
    output = tmp_path / "source.jpg"
    output.write_bytes(b"existing")
    with pytest.raises((ValueError, UnidentifiedImageError)):
        download_image("https://i.ytimg.com/vi/abcdefghijk/default.jpg", output)
    assert output.read_bytes() == b"existing"
    assert list(tmp_path.iterdir()) == [output]


def test_valid_download_replaces_thumbnail_after_decoding(tmp_path, monkeypatch):
    buffer = BytesIO()
    Image.new("RGB", (64, 36)).save(buffer, "JPEG")
    fake_response(monkeypatch, 200, buffer.getvalue())
    output = tmp_path / "source.jpg"
    download_image("https://i.ytimg.com/vi/abcdefghijk/default.jpg", output)
    assert output.read_bytes() == buffer.getvalue()
