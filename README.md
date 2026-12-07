# Toluwalase API

A lightweight FastAPI + Docker media search and processing service by **Toluwalase Studios**, designed for deployment on Render.

The Docker build installs stable FastAPI/Uvicorn requirements, then updates only yt-dlp to its latest pre-release/nightly with its default optional dependencies. This avoids unintentionally upgrading the whole application stack to pre-release packages.

## Features

- Browser-based API testing console at `/console`
- Interactive OpenAPI documentation at `/docs`
- Health check at `/health`
- Search endpoint at `/v1/search` (automatic combined YouTube + SoundCloud search, or either source directly)
- Metadata extraction at `/v1/info` for supported public media URLs, without downloading the media
- Audio extraction to MP3 and video processing to MP4 at `/v1/download`
- Song-name-to-MP3 endpoint at `/v1/song`, which searches SoundCloud and tries multiple matches
- Up to two downloads at a time by default, file-size and duration limits, request timeout, and automatic temporary-file cleanup
- Required API-key protection for search and download using the `x-api-key` header

## Responsible use

Only use this service for media you own or are authorized to download. Respect copyright and each platform's terms. This service does not bypass DRM, paywalls, private-content restrictions, login requirements, or other access controls. Platform extractors can change or stop working without notice.

Spotify links are not downloadable through this API. Spotify can be used for track identification in a future integration, but Spotify does not provide a general-purpose MP3 download endpoint.

## Deploy on Render

1. Open the Render Dashboard and choose **New → Web Service**.
2. Connect `ToluwalaseStudios/Toluwalase-API`.
3. Select **Docker** as the runtime.
4. Choose the Free instance if available for your account.
5. Add these environment variables:

| Key | Value |
|---|---|
| `API_KEY` | **Required:** set a long, private random value |
| `MAX_FILE_MB` | `100` |
| `MAX_DURATION_SECONDS` | `1200` |
| `DOWNLOAD_TIMEOUT` | `180` |
| `MAX_CONCURRENT_DOWNLOADS` | `2` |

6. Deploy. Render supplies the `PORT` environment variable automatically.
7. Test `https://YOUR-SERVICE.onrender.com/health`.

**Important:** Free instances have limited memory/CPU and may sleep when idle. Large media conversions can fail or time out. The service uses temporary local storage; files are deleted after the response and should not be treated as permanent storage. Free-tier availability and limits can change.

## Browser testing console

Open `https://YOUR-SERVICE.onrender.com/console` to test health, search, media information, and MP3/MP4 downloads directly in your browser. Enter the same private key configured as `API_KEY` in Render. The console sends it in the `x-api-key` request header and does not save it. The interactive endpoint reference is also available at `/docs`.

## API usage

Search and download require the `x-api-key` header. Set `API_KEY` in Render before using them; without it, those endpoints return HTTP 503. Keep the key private.

### Health

```http
GET /health
```

### Search

Automatic search (default; searches SoundCloud first, then YouTube, and combines the results):

```http
GET /v1/search?q=lofi%20study%20music&source=auto&limit=5
x-api-key: YOUR_API_KEY
```

SoundCloud:

```http
GET /v1/search?q=lofi%20study%20music&source=soundcloud&limit=5
x-api-key: YOUR_API_KEY
```

Returns titles, source URLs, duration, uploader, and thumbnail. Use `source=youtube` or `source=soundcloud` to select one provider. Automatic search gives results from both providers when available, so clients can choose a SoundCloud result if a YouTube result cannot be downloaded. Provider availability depends on current extractor support.

### Metadata extraction

```http
GET /v1/info?url=ENCODED_PUBLIC_MEDIA_URL
x-api-key: YOUR_API_KEY
```

Returns available title, description, duration, uploader, thumbnail, engagement counts, upload date, and source information without downloading the media. It works only where the source has a supported public extractor. Private, login-gated, or access-restricted content is not bypassed.

### Download audio

```http
GET /v1/download?url=ENCODED_MEDIA_URL&format=mp3
x-api-key: YOUR_API_KEY
```

### Search a song and return MP3

For bot commands where a user types a song title instead of supplying a link:

```http
GET /v1/song?q=SONG_TITLE_AND_ARTIST
x-api-key: YOUR_API_KEY
```

This endpoint searches SoundCloud and tries up to three matching tracks, returning the first audio file it can process as an MP3. It is an independent fallback for the song-name workflow; it does not convert a blocked YouTube URL or guarantee that every track is downloadable. Only use it for tracks you own or are authorized to download.

### Download video

```http
GET /v1/download?url=ENCODED_MEDIA_URL&format=mp4
x-api-key: YOUR_API_KEY
```

Supported source domains are explicitly allow-listed in `main.py`, including TikTok. TikTok public links may work when yt-dlp can extract them, but this is not guaranteed for every post. The allow-list does not guarantee that every URL on a platform is extractable; provider changes, regional restrictions, bot checks, and login requirements may affect availability. Unsupported sites return HTTP 400. A successful download is returned as a file response.

Interactive API documentation is available at `/docs`.

## Local development

Requires Python 3.11+ and FFmpeg installed on your machine.

```bash
pip install -r requirements.txt
uvicorn main:app --reload
```

## Configuration

- `API_KEY`: required shared secret for search and downloads
- `MAX_FILE_MB`: maximum output file size (default 100)
- `MAX_DURATION_SECONDS`: maximum source duration (default 1200)
- `DOWNLOAD_TIMEOUT`: maximum processing time in seconds (default 180)
- `MAX_CONCURRENT_DOWNLOADS`: concurrent downloads (default 2)

## Project

Built and maintained by **Toluwalase Studios**.
