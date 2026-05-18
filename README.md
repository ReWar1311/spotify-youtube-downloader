# Spotify Track Downloader

Downloads **MP3**, **album art thumbnail**, and **synced LRC lyrics** (when available) from a Spotify track link.

## Prerequisites

- **Python 3.10+**
- **FFmpeg** – required by yt-dlp for audio conversion  
  Install via: `winget install FFmpeg` or download from [ffmpeg.org](https://ffmpeg.org/download.html) and add to PATH.

## Setup

1. **Install dependencies**

   ```bash
   pip install -r requirements.txt
   ```

2. **Create a Spotify App** (free)

   - Go to <https://developer.spotify.com/dashboard>
   - Click **Create App** → fill in any name/description
   - Copy the **Client ID** and **Client Secret**

3. **Configure credentials**

   ```bash
   copy .env.example .env
   ```

   Edit `.env` and paste in your Client ID and Client Secret.

  Optional (recommended for Spotify playlist routes):

   - Set `SPOTIPY_REDIRECT_URI=http://localhost:8000/auth/spotify/callback`
  - Add the same Redirect URI in your Spotify app dashboard settings
  - Then you can authenticate automatically via API routes (see below)
  - By default, the server will auto-open the Spotify login page on startup if no user token is cached.
     Set `SPOTIPY_AUTO_AUTH_ON_STARTUP=0` to disable this.

### YouTube cookies on EC2 / Docker

Cloud hosts such as EC2 can trigger YouTube bot checks even when the same URL works locally. Export cookies from a browser where YouTube works, keep the file private, and mount it into the container:

```bash
yt-dlp --cookies-from-browser chrome --cookies youtube-cookies.txt

docker run -p 8000:8000 \
  -e SPOTIPY_CLIENT_ID=your_id \
  -e SPOTIPY_CLIENT_SECRET=your_secret \
  -e YTDLP_COOKIES_FILE=/run/secrets/youtube-cookies.txt \
  -v "$PWD/youtube-cookies.txt:/run/secrets/youtube-cookies.txt:ro" \
  spoti-downloader
```

The cookies file must be in Netscape/Mozilla cookies.txt format. If YouTube still challenges the EC2 IP after cookies, set `YTDLP_PROXY` to a proxy URL.

## Usage

```bash
python downloader.py "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
```

With a custom output directory:

```bash
python downloader.py "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT" -o my_music
```

## Output

Files are saved to the `downloads/` folder (or your custom `-o` path):

| File | Description |
|------|-------------|
| `Artist - Title.mp3` | 320kbps MP3 with embedded ID3 tags (title, artist, album, cover art, lyrics) |
| `Artist - Title.jpg` | Album cover art (highest resolution available) |
| `Artist - Title.lrc` | Synced lyrics in LRC format (if found) |

## How It Works

1. **Spotify API** → fetches track metadata (title, artist, album, cover URL)
2. **yt-dlp** → searches YouTube for the track and downloads as 320kbps MP3
3. **syncedlyrics** → searches multiple providers for time-synced `.lrc` lyrics
4. **mutagen** → embeds all metadata, cover art, and lyrics into the MP3's ID3 tags

---

## API Server

The project also includes a **FastAPI** REST API for programmatic access.

### Run locally

```bash
pip install -r requirements.txt
uvicorn api:app --reload
```

Server starts at `http://localhost:8000`. Interactive docs at `http://localhost:8000/docs`.

### API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/` | Health check |
| `GET` | `/auth/spotify/status` | Check Spotify user auth status |
| `GET` | `/auth/spotify/login` | Start Spotify OAuth login (redirect) |
| `GET` | `/auth/spotify/callback` | OAuth callback (stores user token cache) |
| `GET` | `/metadata?url=...` | Fetch track metadata (no download) |
| `POST` | `/download` | Start a download job (async) |
| `GET` | `/download/{job_id}` | Poll job status |
| `GET` | `/download/{job_id}/mp3` | Download the MP3 file |
| `GET` | `/download/{job_id}/thumbnail` | Download the album art |
| `GET` | `/download/{job_id}/lrc` | Download the LRC lyrics |
| `DELETE` | `/download/{job_id}` | Delete job and files |

### Example workflow

```bash
# 1. Start a download
curl -X POST http://localhost:8000/download \
  -H "Content-Type: application/json" \
  -d '{"url": "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"}'
# → {"job_id": "a1b2c3d4e5f6", "status": "queued"}

# 2. Poll until completed
curl http://localhost:8000/download/a1b2c3d4e5f6
# → {"job_id": "...", "status": "completed", "metadata": {...}, "files": {...}}

# 3. Download the MP3
curl -O http://localhost:8000/download/a1b2c3d4e5f6/mp3
```

### Spotify playlist auth (automatic user token retrieval)

If `/playlist/spotify` returns 403 with app credentials:

1. Open `http://localhost:8000/auth/spotify/login` in your browser and approve access.
2. Spotify redirects to `/auth/spotify/callback` and token is stored automatically.
3. Verify with `GET /auth/spotify/status`.
4. Retry `GET /playlist/spotify?url=...`.

---

## Deploy with Docker (Railway / Render / Fly.io)

> **Vercel won't work** — it has a 10s timeout, no FFmpeg, and a read-only filesystem.

### Docker (local)

```bash
docker build -t spoti-downloader .
docker run -p 8000:8000 \
  -e SPOTIPY_CLIENT_ID=your_id \
  -e SPOTIPY_CLIENT_SECRET=your_secret \
  spoti-downloader
```

### Railway (recommended, free tier available)

1. Push to GitHub
2. Go to [railway.app](https://railway.app) → **New Project** → **Deploy from GitHub repo**
3. Add environment variables: `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`
4. Railway auto-detects the Dockerfile and deploys

### Render

1. Push to GitHub
2. Go to [render.com](https://render.com) → **New Web Service** → connect your repo
3. Set **Environment** = Docker, add env vars
4. Deploy

### Fly.io

```bash
fly launch        # follow prompts
fly secrets set SPOTIPY_CLIENT_ID=your_id SPOTIPY_CLIENT_SECRET=your_secret
fly deploy
```
