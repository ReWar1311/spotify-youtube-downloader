"""
Spotify Track Downloader – FastAPI Server
Exposes the download pipeline as a REST API.
"""

import os
import re
import uuid
import shutil
import base64
import tempfile
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, BackgroundTasks, Query
from fastapi.responses import JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# ── Import the core pipeline functions ──────────────────────────────────────
from downloader import (
    extract_track_id,
    get_track_metadata,
    download_thumbnail,
    download_mp3,
    download_from_youtube,
    fetch_lyrics,
    embed_metadata,
    sanitize_filename,
)
import yt_dlp

import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
from dotenv import load_dotenv

# ════════════════════════════════════════════════════════════════════════════
# Config
# ════════════════════════════════════════════════════════════════════════════

load_dotenv()

DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/tmp/spoti_downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# In-memory job store  (swap for Redis/DB in production)
jobs: dict[str, dict] = {}


def get_spotify_client() -> spotipy.Spotify:
    client_id = os.getenv("SPOTIPY_CLIENT_ID")
    client_secret = os.getenv("SPOTIPY_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise HTTPException(
            status_code=500,
            detail="SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET must be set.",
        )
    return spotipy.Spotify(auth_manager=SpotifyClientCredentials(
        client_id=client_id,
        client_secret=client_secret,
    ))


# ════════════════════════════════════════════════════════════════════════════
# Lifespan – cleanup old downloads on startup
# ════════════════════════════════════════════════════════════════════════════

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: ensure download dir exists
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    yield
    # Shutdown: nothing to clean


# ════════════════════════════════════════════════════════════════════════════
# App
# ════════════════════════════════════════════════════════════════════════════

app = FastAPI(
    title="Spoti Downloader API",
    description="Download MP3, thumbnail & LRC from a Spotify track link.",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ════════════════════════════════════════════════════════════════════════════
# Schemas
# ════════════════════════════════════════════════════════════════════════════

class DownloadRequest(BaseModel):
    url: str  # Spotify track URL or URI

class YouTubeDownloadRequest(BaseModel):
    url: str  # YouTube video URL

class MetadataResponse(BaseModel):
    id: str
    title: str
    artists: str
    album: str
    release_date: str
    track_number: int
    cover_url: str | None
    duration_ms: int

class JobResponse(BaseModel):
    job_id: str
    status: str          # queued | processing | completed | failed
    metadata: MetadataResponse | None = None
    files: dict | None = None
    error: str | None = None


# ════════════════════════════════════════════════════════════════════════════
# Background worker
# ════════════════════════════════════════════════════════════════════════════

def _run_download(job_id: str, spotify_url: str):
    """Execute the full pipeline in the background."""
    try:
        jobs[job_id]["status"] = "processing"
        sp = get_spotify_client()

        # 1. Extract & fetch metadata
        track_id = extract_track_id(spotify_url)
        meta = get_track_metadata(sp, track_id)
        jobs[job_id]["metadata"] = meta

        # 2. Prepare job folder
        safe_name = sanitize_filename(f"{meta['artists']} - {meta['title']}")
        job_dir = DOWNLOAD_DIR / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        cover_dest = job_dir / f"{safe_name}.jpg"
        mp3_dest   = job_dir / safe_name
        lrc_dest   = job_dir / f"{safe_name}.lrc"

        # 3. Thumbnail
        cover_path = None
        if meta["cover_url"]:
            cover_path = download_thumbnail(meta["cover_url"], cover_dest)

        # 4. MP3
        search_query = f"{meta['artists']} - {meta['title']} audio"
        mp3_path = download_mp3(search_query, mp3_dest)

        # 5. Lyrics
        first_artist = meta["artists"].split(",")[0].strip()
        lrc_path = fetch_lyrics(meta["title"], first_artist, lrc_dest)

        # 6. Embed tags
        embed_metadata(mp3_path, meta, cover_path, lrc_path)

        # 7. Store results
        jobs[job_id]["status"] = "completed"
        jobs[job_id]["files"] = {
            "mp3": str(mp3_path),
            "thumbnail": str(cover_path) if cover_path else None,
            "lrc": str(lrc_path) if lrc_path else None,
        }

    except Exception as exc:
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["error"] = str(exc)


def _run_youtube_download(job_id: str, youtube_url: str):
    """Execute YouTube download pipeline in the background."""
    try:
        jobs[job_id]["status"] = "processing"

        job_dir = DOWNLOAD_DIR / job_id
        result = download_from_youtube(youtube_url, str(job_dir))

        jobs[job_id]["status"] = "completed"
        jobs[job_id]["metadata"] = result["metadata"]
        jobs[job_id]["files"] = {
            "mp3": result["mp3"],
            "thumbnail": result["thumbnail"],
            "lrc": result["lrc"],
        }

    except Exception as exc:
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["error"] = str(exc)


# ════════════════════════════════════════════════════════════════════════════
# Routes
# ════════════════════════════════════════════════════════════════════════════

@app.get("/", tags=["Health"])
def health():
    return {"status": "ok", "service": "spoti-downloader"}


# ── GET /metadata?url=... ────────────────────────────────────────────────
@app.get("/metadata", response_model=MetadataResponse, tags=["Metadata"])
def metadata(url: str = Query(..., description="Spotify track URL or URI")):
    """Fetch track metadata without downloading anything."""
    sp = get_spotify_client()
    track_id = extract_track_id(url)
    meta = get_track_metadata(sp, track_id)
    return meta


# ── GET /metadata/youtube?url=... ────────────────────────────────────────
@app.get("/metadata/youtube", tags=["Metadata"])
def youtube_metadata(url: str = Query(..., description="YouTube video URL")):
    """Fetch video metadata from YouTube without downloading anything."""
    if not re.search(r"(youtube\.com|youtu\.be)", url):
        raise HTTPException(status_code=400, detail="Not a valid YouTube URL")

    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
        info = ydl.extract_info(url, download=False)

    thumbnails = info.get("thumbnails", [])
    return {
        "id": info.get("id", ""),
        "title": info.get("track") or info.get("title", "Unknown"),
        "artists": info.get("artist") or info.get("uploader", "Unknown"),
        "album": info.get("album", ""),
        "release_date": (info.get("upload_date", "") or "")[:10],
        "duration_ms": int(info.get("duration", 0)) * 1000,
        "cover_url": thumbnails[-1]["url"] if thumbnails else None,
        "view_count": info.get("view_count"),
        "channel": info.get("channel", ""),
        "webpage_url": info.get("webpage_url", url),
    }


# ── POST /download  (async job) ─────────────────────────────────────────
@app.post("/download", response_model=JobResponse, tags=["Download"])
def start_download(req: DownloadRequest, bg: BackgroundTasks):
    """
    Start an async download job.
    Returns a job_id – poll GET /download/{job_id} for status.
    """
    # Validate URL early
    extract_track_id(req.url)

    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {"status": "queued", "metadata": None, "files": None, "error": None}
    bg.add_task(_run_download, job_id, req.url)

    return JobResponse(job_id=job_id, status="queued")


# ── POST /download/youtube  (async job from YouTube link) ────────────────
@app.post("/download/youtube", response_model=JobResponse, tags=["Download"])
def start_youtube_download(req: YouTubeDownloadRequest, bg: BackgroundTasks):
    """
    Start an async download job from a YouTube URL.
    Returns a job_id – poll GET /download/{job_id} for status.
    """
    # Basic URL validation
    if not re.search(r"(youtube\.com|youtu\.be)", req.url):
        raise HTTPException(status_code=400, detail="Not a valid YouTube URL")

    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {"status": "queued", "metadata": None, "files": None, "error": None}
    bg.add_task(_run_youtube_download, job_id, req.url)

    return JobResponse(job_id=job_id, status="queued")


# ── GET /download/{job_id}  (poll status) ────────────────────────────────
@app.get("/download/{job_id}", response_model=JobResponse, tags=["Download"])
def get_job(job_id: str):
    """Check the status of a download job."""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    j = jobs[job_id]
    return JobResponse(
        job_id=job_id,
        status=j["status"],
        metadata=j.get("metadata"),
        files=j.get("files"),
        error=j.get("error"),
    )


# ── GET /download/{job_id}/mp3 ──────────────────────────────────────────
@app.get("/download/{job_id}/mp3", tags=["Files"])
def get_mp3(job_id: str):
    """Download the MP3 file for a completed job."""
    _assert_completed(job_id)
    mp3_path = Path(jobs[job_id]["files"]["mp3"])
    return FileResponse(
        mp3_path,
        media_type="audio/mpeg",
        filename=mp3_path.name,
    )


# ── GET /download/{job_id}/thumbnail ─────────────────────────────────────
@app.get("/download/{job_id}/thumbnail", tags=["Files"])
def get_thumbnail(job_id: str):
    """Download the album art for a completed job."""
    _assert_completed(job_id)
    thumb = jobs[job_id]["files"].get("thumbnail")
    if not thumb:
        raise HTTPException(status_code=404, detail="No thumbnail available")
    return FileResponse(
        Path(thumb),
        media_type="image/jpeg",
        filename=Path(thumb).name,
    )


# ── GET /download/{job_id}/lrc ───────────────────────────────────────────
@app.get("/download/{job_id}/lrc", tags=["Files"])
def get_lrc(job_id: str):
    """Download the LRC lyrics file for a completed job."""
    _assert_completed(job_id)
    lrc = jobs[job_id]["files"].get("lrc")
    if not lrc:
        raise HTTPException(status_code=404, detail="No lyrics available")
    return FileResponse(
        Path(lrc),
        media_type="text/plain",
        filename=Path(lrc).name,
    )


# ── DELETE /download/{job_id} ────────────────────────────────────────────
@app.delete("/download/{job_id}", tags=["Download"])
def delete_job(job_id: str):
    """Delete a job and its downloaded files."""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    # Remove files
    job_dir = DOWNLOAD_DIR / job_id
    if job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)

    del jobs[job_id]
    return {"status": "deleted", "job_id": job_id}


# ════════════════════════════════════════════════════════════════════════════
# Helpers
# ════════════════════════════════════════════════════════════════════════════

def _assert_completed(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    if jobs[job_id]["status"] != "completed":
        raise HTTPException(
            status_code=409,
            detail=f"Job is {jobs[job_id]['status']}, not completed yet.",
        )
