from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import requests
from PIL import Image, ImageOps

from thumbnail_studio.services.files import atomic_destination


THUMBNAIL_PRIORITY = ("maxres", "standard", "high", "medium", "default")
MAX_YOUTUBE_THUMBNAIL_BYTES = 50 * 1024 * 1024
THUMBNAIL_HOSTS = {"img.youtube.com", "i.ytimg.com", *(f"i{i}.ytimg.com" for i in range(10))}
MAX_SOURCE_PIXELS = 40_000_000
YOUTUBE_UPLOAD_SIZE = (3840, 2160)


def pick_best_thumbnail_url(thumbnails: dict | None) -> str | None:
    if not thumbnails:
        return None

    for key in THUMBNAIL_PRIORITY:
        payload = thumbnails.get(key)
        if payload and payload.get("url"):
            return payload["url"]
    return None


def download_image(url: str, destination: Path) -> Path:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in THUMBNAIL_HOSTS
        or parsed.port not in (443, None)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Only HTTPS YouTube thumbnail URLs are accepted.")

    with requests.get(url, timeout=(5, 30), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f"Thumbnail server returned HTTP {response.status_code}.")
        with atomic_destination(destination) as temporary:
            size = 0
            with temporary.open("wb") as stream:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    size += len(chunk)
                    if size > MAX_YOUTUBE_THUMBNAIL_BYTES:
                        raise ValueError("The source thumbnail is too large.")
                    stream.write(chunk)
            with Image.open(temporary, formats=("JPEG", "PNG", "WEBP")) as image:
                if image.width * image.height > MAX_SOURCE_PIXELS:
                    raise ValueError("The source thumbnail dimensions are too large.")
                image.load()
    return destination


def normalize_image(source_path: Path) -> Image.Image:
    with Image.open(source_path) as image:
        normalized = ImageOps.exif_transpose(image)
        return normalized.convert("RGB")


def save_jpeg(image: Image.Image, destination: Path, quality: int) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    image.save(
        destination,
        format="JPEG",
        quality=quality,
        optimize=True,
        progressive=True,
    )
    return destination


def prepare_youtube_thumbnail(source_path: Path, destination: Path) -> Path:
    image = normalize_image(source_path)
    fitted = ImageOps.fit(image, YOUTUBE_UPLOAD_SIZE, method=Image.Resampling.LANCZOS)

    with atomic_destination(destination) as temporary:
        for quality in (96, 92, 88, 84, 80):
            save_jpeg(fitted, temporary, quality=quality)
            if temporary.stat().st_size <= MAX_YOUTUBE_THUMBNAIL_BYTES:
                return destination
        raise ValueError("Unable to compress the generated thumbnail under YouTube's 50 MB limit.")
