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
from fastapi.responses import FileResponse, HTMLResponse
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
        "console": "/console",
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
    sources = ["soundcloud", "youtube"] if source == "auto" else [source]
    errors = []
    entries = []
    seen_urls = set()
    successful_sources = []

    # Query providers concurrently to reduce total search latency. Gather
    # preserves the requested provider order (SoundCloud before YouTube).
    async def search_provider(candidate):
        prefix = "ytsearch" if candidate == "youtube" else "scsearch"
        try:
            info = await asyncio.wait_for(
                asyncio.to_thread(_extract_search, options, f"{prefix}{limit}:{query}"),
                timeout=35,
            )
            return candidate, (info or {}).get("entries", []), None
        except Exception as exc:
            return candidate, [], str(exc)[:160]

    provider_results = await asyncio.gather(
        *(search_provider(candidate) for candidate in sources)
    )
    for candidate, provider_entries, error in provider_results:
        if error:
            errors.append(f"{candidate}: {error}")
            continue
        if provider_entries:
            successful_sources.append(candidate)
        for item in provider_entries:
            if not item:
                continue
            item_url = item.get("webpage_url") or item.get("original_url") or item.get("url")
            if not item_url or item_url in seen_urls:
                continue
            seen_urls.add(item_url)
            entries.append({
                "id": item.get("id"),
                "title": item.get("title"),
                "url": item_url,
                "duration": item.get("duration"),
                "uploader": item.get("uploader") or item.get("channel"),
                "thumbnail": item.get("thumbnail"),
                "source": item.get("extractor_key") or candidate,
            })

    if not entries and errors:
        raise HTTPException(
            status_code=502,
            detail="All search providers failed. " + " | ".join(errors),
        )

    return {
        "query": query,
        "requested_source": source,
        "source": source if source != "auto" else successful_sources,
        "count": len(entries),
        "results": entries,
        "provider_warnings": errors,
    }

def _song_text(value: str) -> str:
    """Normalize titles and artist names for conservative song matching."""
    return " ".join(re.findall(r"[a-z0-9]+", (value or "").casefold()))


def _song_match_score(query: str, item: dict) -> tuple[float, bool]:
    """Score a candidate against a title [by artist] query."""
    requested_title, requested_artist = query, ""
    match = re.match(r"^\s*(.+?)\s+by\s+(.+?)\s*$", query, flags=re.IGNORECASE)
    if match:
        requested_title, requested_artist = match.group(1), match.group(2)

    title = _song_text(item.get("title") or "")
    uploader = _song_text(item.get("uploader") or item.get("channel") or item.get("artist") or "")
    artist = _song_text(requested_artist)
    wanted = _song_text(requested_title)
    if not title or not wanted:
        return 0.0, False

    wanted_tokens = set(wanted.split())
    title_tokens = set(title.split())
    overlap = len(wanted_tokens & title_tokens) / max(1, len(wanted_tokens))
    title_exact = title == wanted
    title_score = 1.0 if title_exact else overlap

    artist_match = False
    if artist:
        artist_tokens = set(artist.split())
        combined = f"{title} {uploader}"
        artist_match = artist in combined or artist_tokens.issubset(set(combined.split()))
        # A title that contains both requested title and artist is useful when
        # SoundCloud's uploader field is a label or distributor.
        if not artist_match:
            artist_overlap = len(artist_tokens & set(title.split())) / max(1, len(artist_tokens))
            artist_match = artist_overlap >= 0.8
        return (title_score * 0.65 + (0.35 if artist_match else 0.0)), artist_match

    return title_score, True


@app.get("/v1/song")
async def search_and_download_song(
    q: str = Query(..., min_length=2, max_length=160),
    x_api_key: str | None = Header(default=None),
):
    """Find a confident title/artist match before attempting an MP3 download."""
    require_api_key(x_api_key)
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Song search query cannot be empty.")

    async with download_slots:
        search_options = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "ignoreerrors": True,
            "noplaylist": True,
            "socket_timeout": 15,
        }
        try:
            search_info = await asyncio.wait_for(
                asyncio.to_thread(_extract_search, search_options, f"scsearch10:{query}"),
                timeout=35,
            )
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="SoundCloud song search timed out.")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"SoundCloud search failed: {str(exc)[:220]}")

        candidates = []
        for item in (search_info or {}).get("entries", []):
            if not item:
                continue
            media_url = item.get("webpage_url") or item.get("original_url") or item.get("url")
            if not media_url:
                continue
            score, artist_match = _song_match_score(query, item)
            candidates.append((score, artist_match, item, media_url))

        # For explicit "title by artist" searches, require evidence for BOTH.
        # For title-only searches, require a strong title match. Never silently
        # substitute a merely downloadable but unrelated result.
        explicit_artist = bool(re.match(r"^\s*.+?\s+by\s+.+?\s*$", query, flags=re.IGNORECASE))
        minimum_score = 0.78 if explicit_artist else 0.65
        candidates = [
            row for row in candidates
            if row[0] >= minimum_score and (not explicit_artist or row[1])
        ]
        candidates.sort(key=lambda row: row[0], reverse=True)

        if not candidates:
            raise HTTPException(
                status_code=404,
                detail="No confident SoundCloud match found for this song. Try the exact title and artist, or use /v1/search to review results.",
            )

        failures = []
        for index, (score, artist_match, item, media_url) in enumerate(candidates[:3], start=1):
            temp_dir = tempfile.mkdtemp(prefix="toluwalase-song-")
            output_template = str(Path(temp_dir) / "%(title).80s-%(id)s.%(ext)s")
            options = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "restrictfilenames": True,
                "outtmpl": output_template,
                "socket_timeout": 20,
                "retries": 2,
                "extractor_retries": 2,
                "fragment_retries": 3,
                "file_access_retries": 2,
                "concurrent_fragment_downloads": 2,
                "continuedl": True,
                "overwrites": True,
                "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }],
            }
            try:
                info = await asyncio.wait_for(
                    asyncio.to_thread(_download_media, options, media_url),
                    timeout=max(30, DOWNLOAD_TIMEOUT // 3),
                )
                duration = (info or {}).get("duration")
                if duration and duration > MAX_DURATION_SECONDS:
                    raise RuntimeError(f"Track exceeds the {MAX_DURATION_SECONDS}-second duration limit.")

                # Re-check the metadata returned by the actual download extractor,
                # not only the flat search listing, before returning the file.
                verified_score, verified_artist = _song_match_score(query, info or item)
                if verified_score < minimum_score or (explicit_artist and not verified_artist):
                    raise RuntimeError("Downloaded track metadata did not match the requested title and artist.")

                files = [
                    p for p in Path(temp_dir).rglob("*")
                    if p.is_file() and p.suffix.lower() in {".mp3", ".m4a", ".webm"}
                    and not p.name.endswith((".part", ".ytdl", ".temp"))
                ]
                if not files:
                    raise RuntimeError("No processed audio file was created.")
                result = max(files, key=lambda p: p.stat().st_size)
                size = result.stat().st_size
                if size <= 0:
                    raise RuntimeError("The audio file is empty.")
                if size > MAX_FILE_MB * 1024 * 1024:
                    raise RuntimeError(f"Track exceeds the {MAX_FILE_MB} MB file-size limit.")
                filename = safe_filename(result.stem, f"toluwalase-song-{uuid4().hex[:8]}")
                return FileResponse(
                    path=str(result),
                    media_type="audio/mpeg" if result.suffix.lower() == ".mp3" else "application/octet-stream",
                    filename=f"{filename}{result.suffix.lower()}",
                    background=BackgroundTask(cleanup, temp_dir),
                    headers={
                        "Cache-Control": "no-store",
                        "X-Media-Title": safe_filename(info.get("title") or item.get("title") or "Audio", "Audio"),
                        "X-Media-Artist": safe_filename(info.get("uploader") or item.get("uploader") or "", "Unknown"),
                        "X-Media-Source": "SoundCloud",
                    },
                )
            except Exception as exc:
                cleanup(temp_dir)
                failures.append(f"match {index}: {str(exc)[:140]}")

        raise HTTPException(
            status_code=502,
            detail="Confident matches were found, but none could be processed or verified. " + " | ".join(failures),
        )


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
            "retries": 3,
            "extractor_retries": 3,
            "fragment_retries": 5,
            "file_access_retries": 3,
            "concurrent_fragment_downloads": 2,
            "continuedl": True,
            # Enforce duration and final file size after metadata/download.
            # yt-dlp's max_filesize and match_filter can silently skip a
            # format and leave an apparently successful extraction with no file.
            "overwrites": True,
        }
        if format == "mp3":
            options.update({
                # Prefer widely compatible audio containers before FFmpeg converts to MP3.
                "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }],
            })
        else:
            options.update({
                # Try a ready-to-play MP4 first, then let FFmpeg merge the best
                # available video/audio streams within the service's size cap.
                "format": "best[ext=mp4][height<=720]/best[height<=720]/best[ext=mp4]/best",
                "merge_output_format": "mp4",
                "prefer_ffmpeg": True,
            })

        try:
            info = await asyncio.wait_for(
                asyncio.to_thread(_download_media, options, media_url),
                timeout=DOWNLOAD_TIMEOUT,
            )
            duration = (info or {}).get("duration")
            if duration and duration > MAX_DURATION_SECONDS:
                raise RuntimeError(
                    f"Media is {int(duration)} seconds long; the service limit is "
                    f"{MAX_DURATION_SECONDS} seconds."
                )
            # yt-dlp may place the final post-processed file in a nested
            # directory (or change its extension after FFmpeg processing).
            # Search the complete temporary workspace instead of only its root.
            supported_extensions = {".mp3", ".mp4", ".m4a", ".webm", ".mkv"}
            files = [
                p for p in Path(temp_dir).rglob("*")
                if p.is_file() and p.suffix.lower() in supported_extensions
                and not p.name.endswith((".part", ".ytdl", ".temp"))
            ]
            if not files:
                raise RuntimeError(
                    "yt-dlp completed without creating an MP3/MP4 media file. "
                    "The extractor may have returned metadata only, rejected the "
                    "requested format, or the source may require access the service "
                    "does not have. Check /v1/info for this URL."
                )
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


class _DownloadLogger:
    """Capture yt-dlp's real extractor errors instead of hiding them behind an empty-file error."""
    def __init__(self):
        self.errors = []
        self.warnings = []

    def debug(self, message):
        pass

    def warning(self, message):
        self.warnings.append(str(message))

    def error(self, message):
        self.errors.append(str(message))


def _download_media(options, url):
    logger = _DownloadLogger()
    options = {**options, "logger": logger, "ignoreerrors": False}

    with yt_dlp.YoutubeDL(options) as ydl:
        # Separate extraction from download so the service can validate the
        # actual media metadata before requesting the selected format.
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("The source returned no media metadata.")

        duration = info.get("duration")
        if duration and duration > MAX_DURATION_SECONDS:
            raise RuntimeError(
                f"Media is {int(duration)} seconds long; the service limit is "
                f"{MAX_DURATION_SECONDS} seconds."
            )

        # Explicitly process the extracted result with downloading enabled.
        # This avoids treating a metadata-only extraction as a completed job.
        processed = ydl.process_ie_result(info, download=True)

    if not processed:
        detail = logger.errors[-1] if logger.errors else (
            "The extractor returned no processed media result."
        )
        if logger.warnings:
            detail += " Latest warning: " + logger.warnings[-1]
        raise RuntimeError(detail[:500])

    return processed


@app.get("/console", response_class=HTMLResponse)
async def api_console():
    """A small browser-based tester for the API's authenticated endpoints."""
    return HTMLResponse(r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#087f3d">
<title>Toluwalase API Console</title>
<style>
:root{color-scheme:light;--green:#087f3d;--deep:#05652f;--ink:#14251b;--muted:#718078;--line:#dce8df;--bg:#f5faf6}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 system-ui,-apple-system,Segoe UI,sans-serif}
header{background:linear-gradient(120deg,#087f3d,#05652f);color:#fff;padding:28px 18px}
header .inner,main{max-width:900px;margin:auto}h1{margin:0 0 5px;font-size:26px}header p{margin:0;opacity:.9}
main{padding:20px 16px 48px}.panel{background:#fff;border:1px solid var(--line);border-radius:15px;padding:18px;margin:0 0 15px;box-shadow:0 3px 12px #163b2110}
h2{font-size:18px;margin:0 0 12px}label{display:block;font-weight:650;margin:10px 0 5px}
input,select{width:100%;padding:12px;border:1px solid #cbd9cf;border-radius:9px;background:#fff;color:var(--ink);font:inherit}
button{border:0;border-radius:9px;background:var(--green);color:#fff;padding:11px 15px;font:inherit;font-weight:650;margin:10px 6px 0 0;cursor:pointer}
button.secondary{background:#eaf5ed;color:var(--deep)}button:disabled{opacity:.55;cursor:wait}
.actions{display:flex;flex-wrap:wrap;gap:5px}.status{font-weight:700;margin-left:8px}.ok{color:#087f3d}.bad{color:#b42318}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#101b14;color:#e5f4e9;padding:14px;border-radius:10px;min-height:60px;max-height:360px;overflow:auto}
.small{font-size:13px;color:var(--muted)}.chips{display:flex;gap:7px;flex-wrap:wrap}.chip{background:#eaf5ed;color:#075d2d;padding:5px 9px;border-radius:99px;font-size:13px}
a{color:var(--deep)}.warning{border-left:4px solid #d89b24;padding:8px 12px;background:#fff9e9;border-radius:5px}
</style>
</head>
<body>
<header><div class="inner"><h1>Toluwalase API Console</h1><p>Test the API directly from your browser.</p></div></header>
<main>
<section class="panel">
<h2>Connection and API key</h2>
<div class="small">Your key is used only in requests from this page. It is not saved or sent anywhere except this API.</div>
<label for="key">Private API key</label><input id="key" type="password" autocomplete="off" placeholder="Enter the same value configured as API_KEY on Render">
<div class="actions"><button id="health">Check API health</button><a href="/docs"><button class="secondary" type="button">Open API documentation</button></a><span id="healthStatus" class="status"></span></div>
</section>
<section class="panel">
<h2>Search media</h2>
<label for="query">Song title, artist or search phrase</label><input id="query" placeholder="e.g. song title and artist">
<label for="source">Search source</label><select id="source"><option value="auto">Automatic (SoundCloud first, then YouTube)</option><option value="youtube">YouTube</option><option value="soundcloud">SoundCloud</option></select>
<div class="actions"><button id="search">Search</button></div>
</section>
<section class="panel">
<h2>Inspect a media link</h2>
<label for="url">Public media URL</label><input id="url" type="url" placeholder="https://www.facebook.com/...">
<div class="actions"><button id="info">Get media information</button></div>
</section>
<section class="panel">
<h2>Download a media link</h2>
<label for="format">Output format</label><select id="format"><option value="mp4">MP4 video</option><option value="mp3">MP3 audio</option></select>
<div class="actions"><button id="download">Download media file</button></div>
<p class="small">The service's file-size, duration, source and platform restrictions still apply.</p>
</section>
<section class="panel">
<h2>API response</h2><div id="message" class="small">Results and errors will appear here.</div><pre id="output">Ready.</pre>
</section>
<section class="panel">
<h2>Sources currently allowed by the API</h2>
<div class="chips">
<span class="chip">YouTube</span><span class="chip">SoundCloud</span><span class="chip">Facebook</span><span class="chip">Instagram</span><span class="chip">TikTok</span><span class="chip">X / Twitter</span><span class="chip">Audiomack</span><span class="chip">Vimeo</span>
</div>
<p class="small">An allowed domain does not guarantee every post will work. Private, login-protected, DRM-protected and restricted content is not supported.</p>
</section>
</main>
<script>
const $=id=>document.getElementById(id);
function show(value,message){$("output").textContent=typeof value==="string"?value:JSON.stringify(value,null,2);$("message").textContent=message||"";}
function keyHeaders(){const key=$("key").value.trim();if(!key)throw new Error("Enter your private API key first.");return {"x-api-key":key};}
async function callJson(path){const res=await fetch(path,{headers:keyHeaders()});let data;try{data=await res.json()}catch{data={detail:await res.text()}}if(!res.ok)throw new Error(data.detail||("HTTP "+res.status));return data;}
$("health").addEventListener("click",async()=>{const b=$("health");b.disabled=true;try{const r=await fetch("/health");const data=await r.json();show(data,"Health check completed.");$("healthStatus").textContent="Online";$("healthStatus").className="status ok";}catch(e){show(String(e),"Health check failed.");$("healthStatus").textContent="Unavailable";$("healthStatus").className="status bad";}finally{b.disabled=false;}});
$("search").addEventListener("click",async()=>{const q=$("query").value.trim();if(!q)return show("Enter a search phrase.","Search not started.");const p=new URLSearchParams({q,source:$("source").value,limit:"8"});try{show(await callJson("/v1/search?"+p),"Search completed.");}catch(e){show(String(e),"Search failed.");}});
$("info").addEventListener("click",async()=>{const url=$("url").value.trim();if(!url)return show("Enter a media URL.","Info request not started.");const p=new URLSearchParams({url});try{show(await callJson("/v1/info?"+p),"Metadata request completed.");}catch(e){show(String(e),"Metadata request failed.");}});
$("download").addEventListener("click",async()=>{const url=$("url").value.trim();if(!url)return show("Enter a media URL.","Download not started.");const b=$("download");b.disabled=true;try{const p=new URLSearchParams({url,format:$("format").value});const res=await fetch("/v1/download?"+p,{headers:keyHeaders()});if(!res.ok){let d;try{d=await res.json()}catch{d={detail:await res.text()}}throw new Error(d.detail||("HTTP "+res.status));}const blob=await res.blob();const disposition=res.headers.get("content-disposition")||"";const match=disposition.match(/filename="?([^";]+)"?/i);const name=match?match[1]:( $("format").value==="mp3"?"toluwalase-audio.mp3":"toluwalase-video.mp4");const objectUrl=URL.createObjectURL(blob);const a=document.createElement("a");a.href=objectUrl;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(objectUrl),30000);show({status:"downloaded",filename:name,size_bytes:blob.size,content_type:blob.type},"Download completed in your browser.");}catch(e){show(String(e),"Download failed.");}finally{b.disabled=false;}});
</script>
</body>
</html>""")
