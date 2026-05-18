"""
Spotify Track Downloader Pipeline
Downloads MP3, thumbnail, and LRC lyrics from a Spotify track link.
"""

import os
import re
import sys
import json
import argparse
import base64
import shutil

# ── Fix broken TLS CA bundle (e.g. from PostgreSQL overriding the env var) ──
import certifi
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()
os.environ.pop("SSL_CERT_FILE", None)
os.environ.pop("CURL_CA_BUNDLE", None)

import requests
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
from pathlib import Path
from dotenv import load_dotenv

# ── Mutagen for embedding metadata ──────────────────────────────────────────
from mutagen.mp3 import MP3
from mutagen.id3 import (
    ID3, TIT2, TPE1, TALB, TDRC, APIC, TRCK, USLT, ID3NoHeaderError,
)

# ── yt-dlp for audio download ───────────────────────────────────────────────
import yt_dlp

# ── syncedlyrics for .lrc fetch ─────────────────────────────────────────────
try:
    import syncedlyrics
    HAS_SYNCEDLYRICS = True
except ImportError:
    HAS_SYNCEDLYRICS = False


# ════════════════════════════════════════════════════════════════════════════
# Helpers
# ════════════════════════════════════════════════════════════════════════════

def extract_track_id(url: str) -> str:
    """Extract the Spotify track ID from various URL formats."""
    patterns = [
        r"spotify\.com/track/([a-zA-Z0-9]{22})",
        r"spotify:track:([a-zA-Z0-9]{22})",
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    raise ValueError(f"Could not extract track ID from: {url}")


def sanitize_filename(name: str) -> str:
    """Remove characters that are invalid in file names."""
    return re.sub(r'[\\/*?:"<>|]', "_", name).strip()


DEFAULT_PNG_PATH = Path(__file__).resolve().parent / "default.png"
DEFAULT_PNG_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO7+"
    "7fQAAAAASUVORK5CYII="
)


def ensure_default_cover() -> Path:
    """Ensure default.png exists and return its path."""
    if not DEFAULT_PNG_PATH.exists():
        DEFAULT_PNG_PATH.write_bytes(base64.b64decode(DEFAULT_PNG_BASE64))
    return DEFAULT_PNG_PATH


def _first_env(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return None


def ytdlp_opts(overrides: dict | None = None, **extra) -> dict:
    """Return shared yt-dlp options, including optional server-side auth."""
    opts = {
        "quiet": True,
        "no_warnings": True,
    }

    cookies_file = _first_env("YTDLP_COOKIES_FILE", "YOUTUBE_COOKIES_FILE")
    if cookies_file:
        opts["cookiefile"] = cookies_file

    proxy = _first_env("YTDLP_PROXY")
    if proxy:
        opts["proxy"] = proxy

    if overrides:
        opts.update(overrides)
    opts.update(extra)
    return opts


def format_ytdlp_error(exc: Exception) -> str:
    """Add deployment hints to common yt-dlp failures."""
    message = str(exc)
    lower_message = message.lower()
    if "not a bot" in lower_message or "sign in to confirm" in lower_message:
        cookies_file = _first_env("YTDLP_COOKIES_FILE", "YOUTUBE_COOKIES_FILE")
        if cookies_file:
            return (
                f"{message} yt-dlp is using cookies from {cookies_file}; "
                "refresh that file or set YTDLP_PROXY if the EC2 IP is still challenged."
            )
        return (
            f"{message} Configure YTDLP_COOKIES_FILE with a mounted Netscape cookies.txt "
            "inside the container. If YouTube still challenges the EC2 IP, also set YTDLP_PROXY."
        )
    return message


# ════════════════════════════════════════════════════════════════════════════
# 1. Fetch Spotify metadata
# ════════════════════════════════════════════════════════════════════════════

def get_track_metadata(sp: spotipy.Spotify, track_id: str) -> dict:
    """Return a clean dict of metadata for the given Spotify track."""
    track = sp.track(track_id)
    album = track["album"]

    # Prefer the largest available image
    images = sorted(album["images"], key=lambda i: i["width"], reverse=True)
    cover_url = images[0]["url"] if images else None

    artists = ", ".join(a["name"] for a in track["artists"])

    return {
        "id": track_id,
        "title": track["name"],
        "artists": artists,
        "album": album["name"],
        "release_date": album["release_date"],
        "track_number": track["track_number"],
        "cover_url": cover_url,
        "duration_ms": track["duration_ms"],
    }


# ════════════════════════════════════════════════════════════════════════════
# 2. Download the thumbnail
# ════════════════════════════════════════════════════════════════════════════

def download_thumbnail(url: str | None, dest: Path) -> Path:
    """Download cover art, or fall back to local default.png when unavailable."""
    default_cover = ensure_default_cover()

    if not url:
        fallback_dest = dest.with_suffix(".png")
        shutil.copyfile(default_cover, fallback_dest)
        print(f"  [thumbnail] No cover URL – using fallback → {fallback_dest}")
        return fallback_dest

    print("  [thumbnail] Downloading cover art …")
    try:
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        dest.write_bytes(resp.content)
        print(f"  [thumbnail] Saved → {dest}")
        return dest
    except Exception as exc:
        fallback_dest = dest.with_suffix(".png")
        shutil.copyfile(default_cover, fallback_dest)
        print(f"  [thumbnail] Warning: {exc} – using fallback → {fallback_dest}")
        return fallback_dest


# ════════════════════════════════════════════════════════════════════════════
# 3. Download the MP3 via yt-dlp (YouTube search)
# ════════════════════════════════════════════════════════════════════════════

def download_mp3(query: str, dest: Path) -> Path:
    """Search YouTube for the track and download as MP3."""
    print(f"  [mp3] Searching & downloading: {query} …")
    opts = ytdlp_opts({
        "format": "bestaudio/best",
        "outtmpl": str(dest.with_suffix(".%(ext)s")),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }
        ],
        "noplaylist": True,
        "default_search": "ytsearch1",  # first result
    })

    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([query])

    mp3_path = dest.with_suffix(".mp3")
    if mp3_path.exists():
        print(f"  [mp3] Saved → {mp3_path}")
        return mp3_path

    raise FileNotFoundError(f"MP3 not found at expected path: {mp3_path}")


def download_from_youtube(youtube_url: str, output_dir: str = "downloads") -> dict:
    """
    Download MP3 + thumbnail from a direct YouTube URL.
    Extracts metadata from the video itself, fetches lyrics if possible.
    """
    print(f"\n▶ YouTube URL: {youtube_url}")

    # 1. Extract video info first
    print("  [yt] Extracting video info …")
    with yt_dlp.YoutubeDL(ytdlp_opts()) as ydl:
        info = ydl.extract_info(youtube_url, download=False)

    title = info.get("track") or info.get("title", "Unknown")
    artist = info.get("artist") or info.get("uploader", "Unknown")
    album = info.get("album", "")
    duration_ms = int(info.get("duration", 0)) * 1000

    # Best thumbnail
    thumbnails = info.get("thumbnails", [])
    cover_url = thumbnails[-1]["url"] if thumbnails else None

    meta = {
        "id": info.get("id", ""),
        "title": title,
        "artists": artist,
        "album": album,
        "release_date": info.get("upload_date", "")[:10] if info.get("upload_date") else "",
        "track_number": 0,
        "cover_url": cover_url,
        "duration_ms": duration_ms,
    }

    print(f"  Title   : {meta['title']}")
    print(f"  Artist  : {meta['artists']}")

    # 2. Prepare output folder
    safe_name = sanitize_filename(f"{meta['artists']} - {meta['title']}")
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    cover_dest = out / f"{safe_name}.jpg"
    mp3_dest   = out / safe_name
    lrc_dest   = out / f"{safe_name}.lrc"

    # 3. Download MP3 (direct URL, no search)
    print(f"  [mp3] Downloading …")
    opts = ytdlp_opts({
        "format": "bestaudio/best",
        "outtmpl": str(mp3_dest.with_suffix(".%(ext)s")),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }
        ],
        "noplaylist": True,
    })
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([youtube_url])

    mp3_path = mp3_dest.with_suffix(".mp3")
    if not mp3_path.exists():
        raise FileNotFoundError(f"MP3 not found at expected path: {mp3_path}")
    print(f"  [mp3] Saved → {mp3_path}")

    # 4. Thumbnail
    cover_path = download_thumbnail(cover_url, cover_dest)

    # 5. Lyrics
    first_artist = meta["artists"].split(",")[0].strip()
    lrc_path = fetch_lyrics(meta["title"], first_artist, lrc_dest)

    # 6. Embed tags
    embed_metadata(mp3_path, meta, cover_path, lrc_path)

    print("\n✅ YouTube download complete!")
    print(f"   MP3       : {mp3_path}")
    print(f"   Thumbnail : {cover_path}")
    if lrc_path:
        print(f"   Lyrics    : {lrc_path}")

    return {
        "mp3": str(mp3_path),
        "thumbnail": str(cover_path),
        "lrc": str(lrc_path) if lrc_path else None,
        "metadata": meta,
    }


def _find_downloaded_media(dest_stem: Path) -> Path:
    """Find downloaded media file for a given destination stem."""
    preferred_exts = (".mp4", ".mkv", ".webm", ".mov")

    for ext in preferred_exts:
        candidate = dest_stem.with_suffix(ext)
        if candidate.exists():
            return candidate

    # Fallback: pick first file with matching stem
    matches = sorted(dest_stem.parent.glob(f"{dest_stem.name}.*"))
    if matches:
        return matches[0]

    raise FileNotFoundError(f"Media not found for destination stem: {dest_stem}")


def download_from_instagram(instagram_url: str, output_dir: str = "downloads") -> dict:
    """
    Download an Instagram reel video + thumbnail from a direct Instagram URL.
    """
    print(f"\n▶ Instagram URL: {instagram_url}")

    # 1. Extract reel info first
    print("  [ig] Extracting reel info …")
    with yt_dlp.YoutubeDL(ytdlp_opts()) as ydl:
        info = ydl.extract_info(instagram_url, download=False)

    title = info.get("title") or f"reel_{info.get('id', 'unknown')}"
    creator = (
        info.get("uploader")
        or info.get("channel")
        or info.get("creator")
        or "instagram"
    )
    duration_ms = int(info.get("duration", 0) or 0) * 1000
    thumbnails = info.get("thumbnails", [])
    cover_url = thumbnails[-1]["url"] if thumbnails else None

    meta = {
        "id": info.get("id", ""),
        "title": title,
        "artists": creator,
        "album": "Instagram Reel",
        "release_date": "",
        "track_number": 0,
        "cover_url": cover_url,
        "duration_ms": duration_ms,
    }

    print(f"  Title   : {meta['title']}")
    print(f"  Creator : {meta['artists']}")

    # 2. Prepare output folder
    safe_name = sanitize_filename(f"{meta['artists']} - {meta['title']}")
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    video_dest = out / safe_name
    mp3_dest = out / safe_name
    cover_dest = out / f"{safe_name}.jpg"
    lrc_dest = out / f"{safe_name}.lrc"

    # 3. Download reel video
    print("  [video] Downloading reel …")
    opts = ytdlp_opts({
        "format": "bestvideo*+bestaudio/best",
        "merge_output_format": "mp4",
        "outtmpl": str(video_dest.with_suffix(".%(ext)s")),
        "noplaylist": True,
    })
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([instagram_url])

    video_path = _find_downloaded_media(video_dest)
    print(f"  [video] Saved → {video_path}")

    # 4. Download MP3 audio
    print("  [mp3] Extracting audio …")
    audio_opts = ytdlp_opts({
        "format": "bestaudio/best",
        "outtmpl": str(mp3_dest.with_suffix(".%(ext)s")),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }
        ],
        "noplaylist": True,
    })
    with yt_dlp.YoutubeDL(audio_opts) as ydl:
        ydl.download([instagram_url])

    mp3_path = mp3_dest.with_suffix(".mp3")
    if not mp3_path.exists():
        raise FileNotFoundError(f"MP3 not found at expected path: {mp3_path}")
    print(f"  [mp3] Saved → {mp3_path}")

    # 5. Thumbnail (with fallback)
    cover_path = download_thumbnail(cover_url, cover_dest)

    # 6. Lyrics (with fallback)
    first_artist = meta["artists"].split(",")[0].strip()
    lrc_path = fetch_lyrics(meta["title"], first_artist, lrc_dest)

    # 7. Embed tags in MP3
    embed_metadata(mp3_path, meta, cover_path, lrc_path)

    print("\n✅ Instagram reel download complete!")
    print(f"   Video     : {video_path}")
    print(f"   MP3       : {mp3_path}")
    print(f"   Thumbnail : {cover_path}")
    if lrc_path:
        print(f"   Lyrics    : {lrc_path}")

    return {
        "video": str(video_path),
        "mp3": str(mp3_path),
        "thumbnail": str(cover_path),
        "lrc": str(lrc_path) if lrc_path else None,
        "metadata": meta,
    }


# ════════════════════════════════════════════════════════════════════════════
# 4. Fetch synced lyrics (.lrc)
# ════════════════════════════════════════════════════════════════════════════

def _lyrics_look_valid(lrc_text: str, title: str, artist: str) -> bool:
    """Heuristic check: reject lyrics that are obviously for a different song."""
    # Grab the first ~500 chars (title/header area)
    header = lrc_text[:500].lower()

    # Some providers prepend "SongTitle Lyrics\n" – check it matches
    # e.g. "Fate of Man Lyrics" when we wanted "Pyro"
    title_lower = title.lower()
    artist_lower = artist.lower()

    # Look for a "XXX Lyrics" header that does NOT contain our title
    header_match = re.search(r"^(.+?)\s+lyrics\b", header, re.MULTILINE)
    if header_match:
        found_title = header_match.group(1).strip()
        # If the header title doesn't overlap with our expected title → wrong song
        if title_lower not in found_title and found_title not in title_lower:
            print(f"  [lrc] ✗ Lyrics header says \"{header_match.group(0)}\" — wrong song, skipping.")
            return False

    # If the lyrics are extremely short, they might be garbage
    stripped = re.sub(r"\[.*?\]", "", lrc_text).strip()
    if len(stripped) < 20:
        print("  [lrc] ✗ Lyrics too short, skipping.")
        return False

    return True


def fetch_lyrics(title: str, artist: str, dest: Path) -> Path | None:
    """Try to fetch synced (LRC) lyrics. Falls back to unsynced if needed."""
    if not HAS_SYNCEDLYRICS:
        print("  [lrc] 'syncedlyrics' package not installed – skipping.")
        return None

    # Try multiple search queries, most specific first
    # Avoid title-only searches – they match wrong songs for common names
    search_queries = [
        f"{artist} - {title}",
        f"{artist} {title}",
        f"{title} {artist}",
    ]

    for query in search_queries:
        print(f"  [lrc] Trying: \"{query}\" …")
        for synced in (True, False):
            label = "synced" if synced else "plain"
            try:
                lrc = syncedlyrics.search(query, synced_only=synced)
                if lrc and _lyrics_look_valid(lrc, title, artist):
                    dest.write_text(lrc, encoding="utf-8")
                    print(f"  [lrc] Saved ({label}) → {dest}")
                    return dest
            except Exception as exc:
                print(f"  [lrc] Warning ({label}): {exc}")

    # Fallback: write a placeholder LRC so the file always exists
    FALLBACK_LRC = (
        "[00:00.01] ReWar\n"
        "[00:01.00] ReWaR\n"
        "[00:02.00] Rewar\n"
    )
    dest.write_text(FALLBACK_LRC, encoding="utf-8")
    print(f"  [lrc] No matching lyrics found — saved fallback → {dest}")
    return dest


# ════════════════════════════════════════════════════════════════════════════
# 5. Embed metadata + cover art into the MP3
# ════════════════════════════════════════════════════════════════════════════

def embed_metadata(mp3_path: Path, meta: dict, cover_path: Path | None,
                   lrc_path: Path | None):
    """Write ID3 tags (title, artist, album, cover, lyrics) into the MP3."""
    print("  [tag] Embedding ID3 metadata …")
    try:
        tags = ID3(str(mp3_path))
    except ID3NoHeaderError:
        tags = ID3()

    tags.add(TIT2(encoding=3, text=meta["title"]))
    tags.add(TPE1(encoding=3, text=meta["artists"]))
    tags.add(TALB(encoding=3, text=meta["album"]))
    tags.add(TDRC(encoding=3, text=meta["release_date"]))
    tags.add(TRCK(encoding=3, text=str(meta["track_number"])))

    if cover_path and cover_path.exists():
        cover_mime = "image/png" if cover_path.suffix.lower() == ".png" else "image/jpeg"
        tags.add(APIC(
            encoding=3,
            mime=cover_mime,
            type=3,  # front cover
            desc="Cover",
            data=cover_path.read_bytes(),
        ))

    if lrc_path and lrc_path.exists():
        lyrics_text = lrc_path.read_text(encoding="utf-8")
        tags.add(USLT(encoding=3, lang="eng", desc="Lyrics", text=lyrics_text))

    tags.save(str(mp3_path))
    print("  [tag] Done.")


# ════════════════════════════════════════════════════════════════════════════
# Main pipeline
# ════════════════════════════════════════════════════════════════════════════

def run_pipeline(spotify_url: str, output_dir: str = "downloads"):
    """Run the full download pipeline for a single Spotify track URL."""

    # ── Load env & authenticate ──────────────────────────────────────────
    load_dotenv()
    client_id = os.getenv("SPOTIPY_CLIENT_ID")
    client_secret = os.getenv("SPOTIPY_CLIENT_SECRET")
    if not client_id or not client_secret:
        print("ERROR: Set SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET in .env")
        sys.exit(1)

    sp = spotipy.Spotify(auth_manager=SpotifyClientCredentials(
        client_id=client_id,
        client_secret=client_secret,
    ))

    # ── Extract track ID ─────────────────────────────────────────────────
    track_id = extract_track_id(spotify_url)
    print(f"\n▶ Track ID: {track_id}")

    # ── 1. Metadata ──────────────────────────────────────────────────────
    meta = get_track_metadata(sp, track_id)
    print(f"  Title   : {meta['title']}")
    print(f"  Artist  : {meta['artists']}")
    print(f"  Album   : {meta['album']}")
    print(f"  Released: {meta['release_date']}")

    # ── Prepare output folder ────────────────────────────────────────────
    safe_name = sanitize_filename(f"{meta['artists']} - {meta['title']}")
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    cover_dest = out / f"{safe_name}.jpg"
    mp3_dest   = out / safe_name          # yt-dlp appends .mp3
    lrc_dest   = out / f"{safe_name}.lrc"

    # ── 2. Thumbnail ─────────────────────────────────────────────────────
    cover_path = download_thumbnail(meta.get("cover_url"), cover_dest)

    # ── 3. MP3 ───────────────────────────────────────────────────────────
    search_query = f"{meta['artists']} - {meta['title']} audio"
    mp3_path = download_mp3(search_query, mp3_dest)

    # ── 4. Lyrics (.lrc) ─────────────────────────────────────────────────
    first_artist = meta["artists"].split(",")[0].strip()
    lrc_path = fetch_lyrics(meta["title"], first_artist, lrc_dest)

    # ── 5. Embed tags ────────────────────────────────────────────────────
    embed_metadata(mp3_path, meta, cover_path, lrc_path)

    # ── Summary ──────────────────────────────────────────────────────────
    print("\n✅ Pipeline complete!")
    print(f"   MP3       : {mp3_path}")
    print(f"   Thumbnail : {cover_path}")
    if lrc_path:
        print(f"   Lyrics    : {lrc_path}")
    else:
        print("   Lyrics    : not available")

    return {
        "mp3": str(mp3_path),
        "thumbnail": str(cover_path),
        "lrc": str(lrc_path) if lrc_path else None,
        "metadata": meta,
    }


# ════════════════════════════════════════════════════════════════════════════
# CLI entry point
# ════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="Download MP3, thumbnail & LRC from a Spotify track link."
    )
    parser.add_argument("url", help="Spotify track URL or URI")
    parser.add_argument(
        "-o", "--output",
        default="downloads",
        help="Output directory (default: ./downloads)",
    )
    args = parser.parse_args()
    run_pipeline(args.url, args.output)


if __name__ == "__main__":
    main()
