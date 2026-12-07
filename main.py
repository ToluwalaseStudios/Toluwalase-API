import asyncio
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import yt_dlp
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

APP_NAME = "Toluwalase API"
API_KEY = os.getenv("API_KEY", "").strip()
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "100"))
MAX_DURATION_SECONDS = int(os.getenv("MAX_DURATION_SECONDS", "1200"))
DOWNLOAD_TIMEOUT = int(os.getenv("DOWNLOAD_TIMEOUT", "180"))
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))

app = FastAPI(
    title=APP_NAME,
    description="A lightweight media search and processing API for content users are authorized to download.",
    version="1.0.0",
)
download_slots = asyncio.Semaphore(max(1, MAX_CONCURRENT_DOWNLOADS))

ALLOWED_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com",
    "soundcloud.com", "www.soundcloud.com", "m.soundcloud.com",
    "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "instagram.com", "www.instagram.com", "instagr.am",
    "facebook.com", "www.facebook.com", "m.facebook.com", "fb.com", "www.fb.com", "fb.watch",
    "x.com", "www.x.com", "twitter.com", "www.twitter.com", "t.co",
    "audiomack.com", "www.audiomack.com",
    "vimeo.com", "www.vimeo.com", "player.vimeo.com",
}
SPOTIFY_HOSTS = {"spotify.com", "www.spotify.com", "open.spotify.com"}


def require_api_key(provided: str | None):
    if not API_KEY:
        raise HTTPException(status_code=503, detail="Service is not configured yet. Set API_KEY in the hosting environment.")
    if provided != API_KEY:
        raise HTTPException(status_code=401, detail="A valid x-api-key header is required.")


def validate_url(raw_url: str) -> str:
    url = raw_url.strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Only HTTPS media URLs are accepted.")
    host = parsed.hostname.lower().rstrip(".")
    if host in SPOTIFY_HOSTS or host.endswith(".spotify.com"):
        raise HTTPException(
            status_code=400,
            detail="Spotify links are supported for identification only. Spotify does not provide general MP3 downloads through this API."
        )
    if host not in ALLOWED_HOSTS:
        raise HTTPException(status_code=400, detail="This source is not supported.")
    return url


def safe_filename(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "", value or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:100]
    return cleaned or fallback


def cleanup(path: str):
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


@app.get("/")
async def root():
    return {
        "name": APP_NAME,
        "status": "online",
        "docs": "/docs",
        "health": "/health",
        "version": app.version,
    }


@app.get("/health")
async def health():
    return {"status": "ok", "service": APP_NAME, "version": app.version}


@app.get("/v1/search")
async def search(
    q: str = Query(..., min_length=2, max_length=160),
    source: str = Query("auto", pattern="^(auto|youtube|soundcloud)$"),
    limit: int = Query(5, ge=1, le=10),
    x_api_key: str | None = Header(default=None),
):
    require_api_key(x_api_key)
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Search query cannot be empty.")

    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        # Keep search listings flat: one DRM-protected result must not fail the whole search.
        "extract_flat": "in_playlist",
        "ignoreerrors": True,
        "noplaylist": True,
        "socket_timeout": 15,
    }
    sources = ["youtube", "soundcloud"] if source == "auto" else [source]
    errors = []
    info = None
    used_source = None

    for candidate in sources:
        prefix = "ytsearch" if candidate == "youtube" else "scsearch"
        try:
            info = await asyncio.wait_for(
                asyncio.to_thread(_extract_search, options, f"{prefix}{limit}:{query}"),
                timeout=35,
            )
            used_source = candidate
            if (info or {}).get("entries"):
                break
        except Exception as exc:
            errors.append(f"{candidate}: {str(exc)[:160]}")

    if info is None and errors:
        raise HTTPException(
            status_code=502,
            detail="All search providers failed. " + " | ".join(errors),
        )

    entries = []
    for item in (info or {}).get("entries", []):
        if not item:
            continue
        entries.append({
            "id": item.get("id"),
            "title": item.get("title"),
            "url": item.get("webpage_url") or item.get("original_url") or item.get("url"),
            "duration": item.get("duration"),
            "uploader": item.get("uploader") or item.get("channel"),
            "thumbnail": item.get("thumbnail"),
            "source": item.get("extractor_key") or used_source,
        })
    return {
        "query": query,
        "requested_source": source,
        "source": used_source,
        "count": len(entries),
        "results": entries,
        "provider_warnings": errors,
    }

@app.get("/v1/info")
async def media_info(
    url: str = Query(..., min_length=8, max_length=2000),
    x_api_key: str | None = Header(default=None),
):
    """Extract metadata from a supported public media URL without downloading it."""
    require_api_key(x_api_key)
    media_url = validate_url(url)
    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": False,
        "noplaylist": True,
        "socket_timeout": 15,
    }
    try:
        info = await asyncio.wait_for(
            asyncio.to_thread(_extract_search, options, media_url),
            timeout=30,
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Metadata extraction timed out.")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Metadata provider error: {str(exc)[:240]}")
    if not info:
        raise HTTPException(status_code=404, detail="No media metadata was returned for this URL.")
    return {
        "id": info.get("id"),
        "title": info.get("title"),
        "description": (info.get("description") or "")[:2000],
        "url": info.get("webpage_url") or media_url,
        "duration": info.get("duration"),
        "duration_string": info.get("duration_string"),
        "uploader": info.get("uploader") or info.get("channel"),
        "uploader_url": info.get("uploader_url") or info.get("channel_url"),
        "thumbnail": info.get("thumbnail"),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "upload_date": info.get("upload_date"),
        "source": info.get("extractor_key") or info.get("extractor"),
        "is_live": info.get("is_live"),
    }


def _extract_search(options, query):
    with yt_dlp.YoutubeDL(options) as ydl:
        return ydl.extract_info(query, download=False)


@app.get("/v1/download")
async def download(
    url: str = Query(..., min_length=8, max_length=2000),
    format: str = Query("mp3", pattern="^(mp3|mp4)$"),
    x_api_key: str | None = Header(default=None),
):
    require_api_key(x_api_key)
    media_url = validate_url(url)

    async with download_slots:
        temp_dir = tempfile.mkdtemp(prefix="toluwalase-api-")
        output_template = str(Path(temp_dir) / "%(title).80s-%(id)s.%(ext)s")
        options = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "restrictfilenames": True,
            "outtmpl": output_template,
            "socket_timeout": 20,
            "retries": 1,
            "fragment_retries": 1,
            "max_filesize": MAX_FILE_MB * 1024 * 1024,
            "match_filter": yt_dlp.utils.match_filter_func(
                f"duration > {MAX_DURATION_SECONDS}"
            ),
            "overwrites": True,
        }
        if format == "mp3":
            options.update({
                "format": "bestaudio/best",
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }],
            })
        else:
            options.update({
                "format": "best[ext=mp4][height<=720]/best[height<=720]/best",
                "merge_output_format": "mp4",
            })

        try:
            await asyncio.wait_for(
                asyncio.to_thread(_download_media, options, media_url),
                timeout=DOWNLOAD_TIMEOUT,
            )
            files = [
                p for p in Path(temp_dir).iterdir()
                if p.is_file() and p.suffix.lower() in {".mp3", ".mp4", ".m4a", ".webm", ".mkv"}
            ]
            if not files:
                raise RuntimeError("The source did not produce a supported media file.")
            result = max(files, key=lambda p: p.stat().st_size)
            size = result.stat().st_size
            if size > MAX_FILE_MB * 1024 * 1024:
                raise RuntimeError(f"File exceeds the {MAX_FILE_MB} MB service limit.")
            if size == 0:
                raise RuntimeError("The downloaded file is empty.")

            filename = safe_filename(result.stem, f"toluwalase-media-{uuid4().hex[:8]}")
            extension = result.suffix.lower()
            media_type = "audio/mpeg" if extension == ".mp3" else (
                "video/mp4" if extension == ".mp4" else "application/octet-stream"
            )
            return FileResponse(
                path=str(result),
                media_type=media_type,
                filename=f"{filename}{extension}",
                background=BackgroundTask(cleanup, temp_dir),
                headers={"Cache-Control": "no-store"},
            )
        except asyncio.TimeoutError:
            cleanup(temp_dir)
            raise HTTPException(status_code=504, detail="Download timed out. Try a shorter or smaller item.")
        except HTTPException:
            cleanup(temp_dir)
            raise
        except Exception as exc:
            cleanup(temp_dir)
            message = str(exc).replace("\n", " ")[:300]
            raise HTTPException(status_code=502, detail=f"Media processing failed: {message}")


def _download_media(options, url):
    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([url])
