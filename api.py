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
import webbrowser
from pathlib import Path
from contextlib import asynccontextmanager
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, BackgroundTasks, Query
from fastapi.responses import JSONResponse, FileResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# ── Import the core pipeline functions ──────────────────────────────────────
from downloader import (
    extract_track_id,
    get_track_metadata,
    download_thumbnail,
    download_mp3,
    download_from_youtube,
    download_from_instagram,
    fetch_lyrics,
    embed_metadata,
    sanitize_filename,
    ensure_default_cover,
    ytdlp_opts,
    format_ytdlp_error,
)
import yt_dlp
from yt_dlp.utils import DownloadError
import requests

import spotipy
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyClientCredentials, SpotifyOAuth
from dotenv import load_dotenv

# ════════════════════════════════════════════════════════════════════════════
# Config
# ════════════════════════════════════════════════════════════════════════════

load_dotenv()

DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/tmp/spoti_downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# In-memory job store  (swap for Redis/DB in production)
jobs: dict[str, dict] = {}
spotify_oauth_states: set[str] = set()
DEFAULT_COVER_URL_PATH = "/default.png"
SPOTIFY_PLAYLIST_SCOPES = "playlist-read-private playlist-read-collaborative"
SPOTIPY_REDIRECT_URI = os.getenv("SPOTIPY_REDIRECT_URI", "http://localhost:8000/auth/spotify/callback")
SPOTIPY_OAUTH_CACHE_PATH = Path(os.getenv("SPOTIPY_OAUTH_CACHE_PATH", ".cache-spotify-user"))
SPOTIPY_AUTO_AUTH_ON_STARTUP = os.getenv("SPOTIPY_AUTO_AUTH_ON_STARTUP", "1") == "1"


def _with_default_cover(cover_url: str | None) -> str:
    """Return fallback default.png route when cover URL is missing."""
    return cover_url or DEFAULT_COVER_URL_PATH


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


def get_spotify_oauth() -> SpotifyOAuth:
    """Create Spotify OAuth manager for user token retrieval and refresh."""
    client_id = os.getenv("SPOTIPY_CLIENT_ID")
    client_secret = os.getenv("SPOTIPY_CLIENT_SECRET")

    if not client_id or not client_secret:
        raise HTTPException(
            status_code=500,
            detail="SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET must be set.",
        )

    SPOTIPY_OAUTH_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)

    return SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=SPOTIPY_REDIRECT_URI,
        scope=SPOTIFY_PLAYLIST_SCOPES,
        cache_path=str(SPOTIPY_OAUTH_CACHE_PATH),
        open_browser=False,
        show_dialog=False,
    )


def get_spotify_access_token() -> tuple[str, str]:
    """Return an access token and its source for Spotify Web API calls."""
    try:
        oauth = get_spotify_oauth()
        token_info = _get_cached_or_refreshed_user_token(oauth)
        if token_info and token_info.get("access_token"):
            return token_info["access_token"], "oauth-cache"
    except Exception:
        pass

    user_token = os.getenv("SPOTIPY_USER_ACCESS_TOKEN") or os.getenv("SPOTIFY_USER_ACCESS_TOKEN")
    if user_token:
        return user_token, "user-token-env"

    client_id = os.getenv("SPOTIPY_CLIENT_ID")
    client_secret = os.getenv("SPOTIPY_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise HTTPException(
            status_code=500,
            detail="SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET must be set.",
        )

    auth_manager = SpotifyClientCredentials(
        client_id=client_id,
        client_secret=client_secret,
    )
    token_info = auth_manager.get_access_token()
    token = token_info.get("access_token") if isinstance(token_info, dict) else token_info
    if not token:
        raise HTTPException(status_code=500, detail="Failed to obtain Spotify access token.")
    return token, "client-credentials"


def _raise_ytdlp_http_error(exc: Exception):
    message = format_ytdlp_error(exc)
    lower_message = message.lower()
    status_code = 403 if "not a bot" in lower_message or "sign in to confirm" in lower_message else 502
    raise HTTPException(status_code=status_code, detail=message) from exc


def _get_cached_or_refreshed_user_token(oauth: SpotifyOAuth) -> dict | None:
    """Return a valid cached user token, refreshing it if needed."""
    token_info = oauth.get_cached_token()
    if not token_info:
        return None

    if oauth.is_token_expired(token_info):
        refresh_token = token_info.get("refresh_token")
        if not refresh_token:
            return None
        token_info = oauth.refresh_access_token(refresh_token)

    if not token_info or not token_info.get("access_token"):
        return None

    return token_info


def get_spotify_playlist_client() -> tuple[spotipy.Spotify, str]:
    """
    Return a Spotify client for playlist routes.
    Prefer a user access token (env or OAuth cache) so private/restricted playlists can be read.
    """
    token, auth_mode = get_spotify_access_token()
    return spotipy.Spotify(auth=token), auth_mode


def extract_spotify_playlist_id(url: str) -> str:
    """Extract Spotify playlist ID from URL or URI."""
    patterns = [
        r"spotify\.com/playlist/([a-zA-Z0-9]{22})",
        r"spotify:playlist:([a-zA-Z0-9]{22})",
    ]
    for pat in patterns:
        match = re.search(pat, url)
        if match:
            return match.group(1)
    raise HTTPException(status_code=400, detail="Invalid Spotify playlist URL or URI")


def _clean_playlist_url(url: str, playlist_id: str) -> str:
    """Return canonical open.spotify.com playlist URL without query params."""
    if url.startswith("spotify:playlist:"):
        return f"https://open.spotify.com/playlist/{playlist_id}"

    parts = urlsplit(url)
    # Drop query/fragment to avoid noisy tracking params.
    return urlunsplit((parts.scheme or "https", parts.netloc or "open.spotify.com", parts.path, "", ""))


def _scrape_public_playlist_track_ids(playlist_url: str) -> list[str]:
    """Extract track IDs from a public Spotify playlist page HTML."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/123.0 Safari/537.36"
        )
    }

    def extract_ids(text: str) -> list[str]:
        ids = re.findall(r"open\.spotify\.com/track/([A-Za-z0-9]{22})", text)
        ids.extend(re.findall(r"spotify:track:([A-Za-z0-9]{22})", text))

        # Deduplicate while preserving order
        seen = set()
        ordered = []
        for track_id in ids:
            if track_id not in seen:
                seen.add(track_id)
                ordered.append(track_id)
        return ordered

    # Try direct playlist HTML first.
    urls_to_try = [playlist_url]

    # Fallback mirror: converts dynamic pages to markdown with links.
    no_scheme = re.sub(r"^https?://", "", playlist_url)
    urls_to_try.append(f"https://r.jina.ai/http://{no_scheme}")

    for candidate_url in urls_to_try:
        try:
            response = requests.get(candidate_url, headers=headers, timeout=60)
            response.raise_for_status()
            ids = extract_ids(response.text)
            if ids:
                return ids
        except Exception:
            continue

    return []


def _fetch_tracks_by_ids(sp: spotipy.Spotify, track_ids: list[str]) -> list[dict]:
    """Fetch track metadata in batches and normalize to playlist song schema."""
    songs = []
    for i in range(0, len(track_ids), 50):
        chunk = track_ids[i : i + 50]
        tracks_payload = None
        try:
            tracks_payload = (sp.tracks(chunk) or {}).get("tracks", [])
        except SpotifyException as exc:
            # Some app credentials can read /track/{id} but are forbidden on /tracks?ids=...
            if (exc.http_status or 0) in (401, 403):
                tracks_payload = []
                for track_id in chunk:
                    try:
                        tracks_payload.append(sp.track(track_id))
                    except Exception:
                        tracks_payload.append(None)
            else:
                raise

        for track in tracks_payload or []:
            if not track:
                continue

            album = track.get("album") or {}
            album_images = album.get("images") or []
            cover_url = album_images[0].get("url") if album_images else None

            songs.append({
                "id": track.get("id"),
                "title": track.get("name"),
                "artists": ", ".join(artist.get("name", "") for artist in track.get("artists", [])),
                "album": album.get("name", ""),
                "cover_url": _with_default_cover(cover_url),
                "duration_ms": track.get("duration_ms", 0),
                "explicit": bool(track.get("explicit", False)),
                "spotify_url": (track.get("external_urls") or {}).get("spotify"),
                "added_at": None,
            })

    return songs


def get_spotify_playlist_songs(url: str, allow_partial: bool = False) -> dict:
    """Fetch complete song list from a Spotify playlist."""
    token, auth_mode = get_spotify_access_token()
    sp = spotipy.Spotify(auth=token)
    playlist_id = extract_spotify_playlist_id(url)
    playlist_meta = None

    try:
        # Fetch playlist metadata
        response = requests.get(
            f"https://api.spotify.com/v1/playlists/{playlist_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )

        if response.status_code == 404:
            raise HTTPException(status_code=404, detail="Spotify playlist not found.")

        if response.status_code in (401, 403):
            raise SpotifyException(response.status_code, -1, response.text)

        response.raise_for_status()
        playlist_meta = response.json()

        songs = []

        # Fetch playlist entries from /items endpoint
        items_url = f"https://api.spotify.com/v1/playlists/{playlist_id}/items"

        first_page = True
        while items_url:
            items_response = requests.get(
                items_url,
                headers={"Authorization": f"Bearer {token}"},
                params={"limit": 100, "additional_types": "track"} if first_page else None,
                timeout=60,
            )

            if items_response.status_code in (401, 403):
                raise SpotifyException(items_response.status_code, -1, items_response.text)

            items_response.raise_for_status()
            items_data = items_response.json()

            # Process tracks from this page
            for item in items_data.get("items", []):
                # Spotify may return track payload under either "track" or "item"
                # depending on endpoint/shape.
                track = item.get("track") or item.get("item")
                if not track or (track.get("type") and track.get("type") != "track"):
                    continue

                album_images = (track.get("album") or {}).get("images", [])
                cover_url = album_images[0].get("url") if album_images else None

                songs.append({
                    "id": track.get("id"),
                    "title": track.get("name"),
                    "artists": ", ".join(artist.get("name", "") for artist in track.get("artists", [])),
                    "album": (track.get("album") or {}).get("name", ""),
                    "cover_url": _with_default_cover(cover_url),
                    "duration_ms": track.get("duration_ms", 0),
                    "explicit": bool(track.get("explicit", False)),
                    "spotify_url": (track.get("external_urls") or {}).get("spotify"),
                    "added_at": item.get("added_at"),
                })

            # Follow pagination
            items_url = items_data.get("next")
            first_page = False

        return {
            "platform": "spotify",
            "playlist": {
                "id": playlist_meta.get("id"),
                "name": playlist_meta.get("name"),
                "description": playlist_meta.get("description", ""),
                "owner": (playlist_meta.get("owner") or {}).get("display_name") or (playlist_meta.get("owner") or {}).get("id"),
                "total_tracks": (playlist_meta.get("tracks") or {}).get("total", len(songs)),
                "spotify_url": (playlist_meta.get("external_urls") or {}).get("spotify"),
                "cover_url": _with_default_cover((playlist_meta.get("images") or [{}])[0].get("url") if playlist_meta.get("images") else None),
            },
            "count": len(songs),
            "songs": songs,
        }
    except SpotifyException as exc:
        status = exc.http_status or 502

        if status == 404:
            raise HTTPException(status_code=404, detail="Spotify playlist not found.") from exc

        if status in (401, 403):
            if auth_mode == "client-credentials":
                # Fallback for public playlists when playlist endpoints are forbidden for app credentials.
                try:
                    public_url = _clean_playlist_url(url, playlist_id)
                    scraped_track_ids = _scrape_public_playlist_track_ids(public_url)
                    if scraped_track_ids:
                        songs = _fetch_tracks_by_ids(sp, scraped_track_ids)
                        if songs:
                            if not playlist_meta:
                                playlist_meta = sp.playlist(
                                    playlist_id,
                                    fields="id,name,description,owner(display_name,id),tracks(total),external_urls(spotify),images(url)",
                                )

                            total_tracks = (playlist_meta.get("tracks") or {}).get("total") if playlist_meta else None
                            total_tracks = total_tracks if isinstance(total_tracks, int) else None
                            partial = True if total_tracks is None else (len(songs) < total_tracks)

                            if partial and not allow_partial:
                                raise HTTPException(
                                    status_code=403,
                                    detail={
                                        "message": (
                                            "Only a partial public preview of this playlist is accessible "
                                            f"without Spotify user authorization ({len(songs)}/"
                                            f"{total_tracks if total_tracks is not None else '?'} tracks). "
                                            "Authorize once using /auth/spotify/login to retrieve the full playlist."
                                        ),
                                        "preview_count": len(songs),
                                        "total_tracks": total_tracks,
                                        "auth_login_url": "/auth/spotify/login",
                                        "auth_status_url": "/auth/spotify/status",
                                        "required_scopes": SPOTIFY_PLAYLIST_SCOPES,
                                    },
                                )

                            return {
                                "platform": "spotify",
                                "source": "public-web-fallback",
                                "partial": partial,
                                "playlist": {
                                    "id": (playlist_meta or {}).get("id", playlist_id),
                                    "name": (playlist_meta or {}).get("name", "Spotify Playlist"),
                                    "description": (playlist_meta or {}).get("description", ""),
                                    "owner": ((playlist_meta or {}).get("owner") or {}).get("display_name") or ((playlist_meta or {}).get("owner") or {}).get("id"),
                                    "total_tracks": total_tracks,
                                    "spotify_url": ((playlist_meta or {}).get("external_urls") or {}).get("spotify") or public_url,
                                    "cover_url": _with_default_cover((((playlist_meta or {}).get("images") or [{}])[0].get("url") if (playlist_meta or {}).get("images") else None)),
                                },
                                "count": len(songs),
                                "songs": songs,
                            }
                except HTTPException:
                    raise
                except Exception:
                    # If fallback fails, return auth guidance below.
                    pass

                raise HTTPException(
                    status_code=403,
                    detail={
                        "message": (
                            "Spotify denied access to playlist tracks with app credentials. "
                            "Authorize once using /auth/spotify/login, "
                            "then retry /playlist/spotify."
                        ),
                        "auth_login_url": "/auth/spotify/login",
                        "auth_status_url": "/auth/spotify/status",
                        "required_scopes": SPOTIFY_PLAYLIST_SCOPES,
                    },
                ) from exc

            raise HTTPException(
                status_code=status,
                detail={
                    "message": (
                        "Spotify user access token cannot read this playlist. "
                        "Ensure token is valid, not expired, and includes required scopes."
                    ),
                    "required_scopes": SPOTIFY_PLAYLIST_SCOPES,
                    "auth_status_url": "/auth/spotify/status",
                },
            ) from exc

        raise HTTPException(
            status_code=502,
            detail=f"Spotify API error while fetching playlist tracks (HTTP {status}).",
        ) from exc


def get_youtube_playlist_songs(url: str) -> dict:
    """Fetch complete song/video list from a YouTube playlist."""
    if not re.search(r"(youtube\.com|youtu\.be)", url):
        raise HTTPException(status_code=400, detail="Not a valid YouTube URL")

    opts = ytdlp_opts({
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
    })
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except DownloadError as exc:
        _raise_ytdlp_http_error(exc)

    entries = info.get("entries") or []
    if not entries:
        raise HTTPException(status_code=400, detail="No playlist entries found. Provide a YouTube playlist URL.")

    songs = []
    for index, entry in enumerate(entries, start=1):
        if not entry:
            continue

        video_id = entry.get("id")
        entry_thumbnails = entry.get("thumbnails") or []
        entry_cover_url = entry_thumbnails[-1].get("url") if entry_thumbnails else None
        songs.append({
            "position": index,
            "id": video_id,
            "title": entry.get("title"),
            "channel": entry.get("channel") or entry.get("uploader"),
            "cover_url": _with_default_cover(entry_cover_url),
            "duration_seconds": entry.get("duration"),
            "youtube_url": entry.get("url") if str(entry.get("url", "")).startswith("http") else (
                f"https://www.youtube.com/watch?v={video_id}" if video_id else None
            ),
        })

    playlist_thumbnails = info.get("thumbnails") or []
    playlist_cover_url = playlist_thumbnails[-1].get("url") if playlist_thumbnails else None

    return {
        "platform": "youtube",
        "playlist": {
            "id": info.get("id"),
            "name": info.get("title"),
            "channel": info.get("channel") or info.get("uploader"),
            "youtube_url": info.get("webpage_url") or url,
            "cover_url": _with_default_cover(playlist_cover_url),
        },
        "count": len(songs),
        "songs": songs,
    }


# ════════════════════════════════════════════════════════════════════════════
# Lifespan – cleanup old downloads on startup
# ════════════════════════════════════════════════════════════════════════════

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: ensure download dir exists
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    ensure_default_cover()
    # Auto-open Spotify OAuth login if no user token is available
    if SPOTIPY_AUTO_AUTH_ON_STARTUP:
        try:
            oauth = get_spotify_oauth()
            token_info = _get_cached_or_refreshed_user_token(oauth)
            env_user_token = os.getenv("SPOTIPY_USER_ACCESS_TOKEN") or os.getenv("SPOTIFY_USER_ACCESS_TOKEN")
            if not token_info and not env_user_token:
                webbrowser.open(oauth.get_authorize_url())
        except Exception:
            pass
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


class InstagramDownloadRequest(BaseModel):
    url: str  # Instagram reel URL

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
        source_cover_url = meta.get("cover_url")
        meta["cover_url"] = _with_default_cover(source_cover_url)
        jobs[job_id]["metadata"] = meta

        # 2. Prepare job folder
        safe_name = sanitize_filename(f"{meta['artists']} - {meta['title']}")
        job_dir = DOWNLOAD_DIR / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        cover_dest = job_dir / f"{safe_name}.jpg"
        mp3_dest   = job_dir / safe_name
        lrc_dest   = job_dir / f"{safe_name}.lrc"

        # 3. Thumbnail
        cover_path = download_thumbnail(source_cover_url, cover_dest)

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
            "thumbnail": str(cover_path),
            "lrc": str(lrc_path) if lrc_path else None,
        }

    except Exception as exc:
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["error"] = format_ytdlp_error(exc)


def _run_youtube_download(job_id: str, youtube_url: str):
    """Execute YouTube download pipeline in the background."""
    try:
        jobs[job_id]["status"] = "processing"

        job_dir = DOWNLOAD_DIR / job_id
        result = download_from_youtube(youtube_url, str(job_dir))
        result["metadata"]["cover_url"] = _with_default_cover(result["metadata"].get("cover_url"))

        jobs[job_id]["status"] = "completed"
        jobs[job_id]["metadata"] = result["metadata"]
        jobs[job_id]["files"] = {
            "mp3": result["mp3"],
            "thumbnail": result["thumbnail"],
            "lrc": result["lrc"],
        }

    except Exception as exc:
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["error"] = format_ytdlp_error(exc)


def _run_instagram_download(job_id: str, instagram_url: str):
    """Execute Instagram reel download pipeline in the background."""
    try:
        jobs[job_id]["status"] = "processing"

        job_dir = DOWNLOAD_DIR / job_id
        result = download_from_instagram(instagram_url, str(job_dir))
        result["metadata"]["cover_url"] = _with_default_cover(result["metadata"].get("cover_url"))

        jobs[job_id]["status"] = "completed"
        jobs[job_id]["metadata"] = result["metadata"]
        jobs[job_id]["files"] = {
            "video": result["video"],
            "thumbnail": result["thumbnail"],
            "mp3": result.get("mp3"),
            "lrc": result.get("lrc"),
        }

    except Exception as exc:
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["error"] = format_ytdlp_error(exc)


# ════════════════════════════════════════════════════════════════════════════
# Routes
# ════════════════════════════════════════════════════════════════════════════

@app.get("/", tags=["Health"])
def health():
    return {"status": "ok", "service": "spoti-downloader"}


# ── GET /default.png ─────────────────────────────────────────────────────
@app.get("/default.png", tags=["Assets"])
def default_cover():
    """Serve fallback cover image."""
    fallback = ensure_default_cover()
    return FileResponse(
        fallback,
        media_type="image/png",
        filename="default.png",
    )


# ── GET /auth/spotify/status ─────────────────────────────────────────────
@app.get("/auth/spotify/status", tags=["Auth"])
def spotify_auth_status():
    """Check whether Spotify user auth is ready for playlist endpoints."""
    env_user_token = os.getenv("SPOTIPY_USER_ACCESS_TOKEN") or os.getenv("SPOTIFY_USER_ACCESS_TOKEN")
    if env_user_token:
        return {
            "authenticated": True,
            "source": "env-token",
            "required_scopes": SPOTIFY_PLAYLIST_SCOPES,
        }

    oauth = get_spotify_oauth()
    token_info = _get_cached_or_refreshed_user_token(oauth)
    if token_info:
        return {
            "authenticated": True,
            "source": "oauth-cache",
            "expires_at": token_info.get("expires_at"),
            "scope": token_info.get("scope"),
            "required_scopes": SPOTIFY_PLAYLIST_SCOPES,
        }

    return {
        "authenticated": False,
        "source": "none",
        "required_scopes": SPOTIFY_PLAYLIST_SCOPES,
        "auth_login_url": "/auth/spotify/login",
        "callback_url": SPOTIPY_REDIRECT_URI,
    }


# ── GET /auth/spotify/login ──────────────────────────────────────────────
@app.get("/auth/spotify/login", tags=["Auth"])
def spotify_auth_login():
    """Start Spotify OAuth flow and redirect to Spotify consent page."""
    oauth = get_spotify_oauth()
    state = uuid.uuid4().hex
    spotify_oauth_states.add(state)
    return RedirectResponse(oauth.get_authorize_url(state=state))


# ── GET /auth/spotify/callback ───────────────────────────────────────────
@app.get("/auth/spotify/callback", tags=["Auth"])
def spotify_auth_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
):
    """Spotify OAuth callback: exchange code and persist user token in cache."""
    if error:
        raise HTTPException(status_code=400, detail=f"Spotify authorization failed: {error}")
    if not code:
        raise HTTPException(status_code=400, detail="Missing 'code' query parameter.")
    if not state or state not in spotify_oauth_states:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state.")

    spotify_oauth_states.discard(state)

    oauth = get_spotify_oauth()
    try:
        token_info = oauth.get_access_token(code=code, as_dict=True, check_cache=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to exchange Spotify auth code: {exc}") from exc

    if not token_info or not token_info.get("access_token"):
        raise HTTPException(status_code=400, detail="Spotify token exchange returned no access token.")

    return {
        "status": "authenticated",
        "source": "oauth-cache",
        "scope": token_info.get("scope"),
        "expires_at": token_info.get("expires_at"),
        "message": "Spotify user access token stored. You can now retry /playlist/spotify.",
    }


# ── GET /metadata?url=... ────────────────────────────────────────────────
@app.get("/metadata", response_model=MetadataResponse, tags=["Metadata"])
def metadata(url: str = Query(..., description="Spotify track URL or URI")):
    """Fetch track metadata without downloading anything."""
    sp = get_spotify_client()
    track_id = extract_track_id(url)
    meta = get_track_metadata(sp, track_id)
    meta["cover_url"] = _with_default_cover(meta.get("cover_url"))
    return meta


# ── GET /metadata/youtube?url=... ────────────────────────────────────────
@app.get("/api/metadata/youtube", tags=["Metadata"], include_in_schema=False)
@app.get("/metadata/youtube", tags=["Metadata"])
def youtube_metadata(url: str = Query(..., description="YouTube video URL")):
    """Fetch video metadata from YouTube without downloading anything."""
    if not re.search(r"(youtube\.com|youtu\.be)", url):
        raise HTTPException(status_code=400, detail="Not a valid YouTube URL")

    try:
        with yt_dlp.YoutubeDL(ytdlp_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
    except DownloadError as exc:
        _raise_ytdlp_http_error(exc)

    thumbnails = info.get("thumbnails", [])
    return {
        "id": info.get("id", ""),
        "title": info.get("track") or info.get("title", "Unknown"),
        "artists": info.get("artist") or info.get("uploader", "Unknown"),
        "album": info.get("album", ""),
        "release_date": (info.get("upload_date", "") or "")[:10],
        "duration_ms": int(info.get("duration", 0)) * 1000,
        "cover_url": _with_default_cover(thumbnails[-1]["url"] if thumbnails else None),
        "view_count": info.get("view_count"),
        "channel": info.get("channel", ""),
        "webpage_url": info.get("webpage_url", url),
    }


# ── GET /playlist/spotify?url=... ─────────────────────────────────────────
@app.get("/playlist/spotify", tags=["Playlist"])
def spotify_playlist_songs(
    url: str = Query(..., description="Spotify playlist URL or URI"),
    allow_partial: bool = Query(default=False, description="Return partial fallback list when full access is blocked"),
):
    """Return full song list for a Spotify playlist."""
    return get_spotify_playlist_songs(url, allow_partial=allow_partial)


# ── GET /playlist/youtube?url=... ─────────────────────────────────────────
@app.get("/playlist/youtube", tags=["Playlist"])
def youtube_playlist_songs(url: str = Query(..., description="YouTube playlist URL")):
    """Return full song/video list for a YouTube playlist."""
    return get_youtube_playlist_songs(url)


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


# ── POST /download/instagram  (async job from Instagram reel link) ───────
@app.post("/download/instagram", response_model=JobResponse, tags=["Download"])
def start_instagram_download(req: InstagramDownloadRequest, bg: BackgroundTasks):
    """
    Start an async download job from an Instagram reel URL.
    Returns a job_id – poll GET /download/{job_id} for status.
    """
    if not re.search(r"(?:https?://)?(?:www\.)?instagram\.com/(?:reel|reels|p)/", req.url):
        raise HTTPException(status_code=400, detail="Not a valid Instagram reel URL")

    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {"status": "queued", "metadata": None, "files": None, "error": None}
    bg.add_task(_run_instagram_download, job_id, req.url)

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
    mp3 = jobs[job_id]["files"].get("mp3")
    if not mp3:
        raise HTTPException(status_code=404, detail="No MP3 available for this job")

    mp3_path = Path(mp3)
    if not mp3_path.exists():
        raise HTTPException(status_code=404, detail="MP3 file not found")

    return FileResponse(
        mp3_path,
        media_type="audio/mpeg",
        filename=mp3_path.name,
    )


# ── GET /download/{job_id}/video ────────────────────────────────────────
@app.get("/download/{job_id}/video", tags=["Files"])
def get_video(job_id: str):
    """Download the video file for a completed job (e.g., Instagram reel)."""
    _assert_completed(job_id)
    video = jobs[job_id]["files"].get("video")
    if not video:
        raise HTTPException(status_code=404, detail="No video available for this job")

    video_path = Path(video)
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="Video file not found")

    return FileResponse(
        video_path,
        media_type="video/mp4",
        filename=video_path.name,
    )


# ── GET /download/{job_id}/thumbnail ─────────────────────────────────────
@app.get("/download/{job_id}/thumbnail", tags=["Files"])
def get_thumbnail(job_id: str):
    """Download the album art for a completed job."""
    _assert_completed(job_id)
    thumb = jobs[job_id]["files"].get("thumbnail")

    if not thumb or not Path(thumb).exists():
        fallback = ensure_default_cover()
        return FileResponse(
            fallback,
            media_type="image/png",
            filename="default.png",
        )

    thumb_path = Path(thumb)
    return FileResponse(
        thumb_path,
        media_type=_image_media_type(thumb_path),
        filename=thumb_path.name,
    )


# ── GET /download/{job_id}/lrc ───────────────────────────────────────────
@app.get("/download/{job_id}/lrc", tags=["Files"])
def get_lrc(job_id: str):
    """Download the LRC lyrics file for a completed job."""
    _assert_completed(job_id)
    lrc = jobs[job_id]["files"].get("lrc")
    if not lrc:
        raise HTTPException(status_code=404, detail="No lyrics available for this job")

    lrc_path = Path(lrc)
    if not lrc_path.exists():
        raise HTTPException(status_code=404, detail="Lyrics file not found")

    return FileResponse(
        lrc_path,
        media_type="text/plain",
        filename=lrc_path.name,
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


def _image_media_type(image_path: Path) -> str:
    suffix = image_path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if suffix == ".png":
        return "image/png"
    if suffix == ".webp":
        return "image/webp"
    return "application/octet-stream"
