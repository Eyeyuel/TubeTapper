# TubeTapper 🎵🎬🤖

> **Fast, high-concurrency media & music downloader bot for Telegram.**  
> Send a link from YouTube, TikTok, Instagram, Facebook, X/Twitter, Reddit, SoundCloud, or other supported platforms — or simply type a song name — to get MP3/M4A audio with cover art, HD MP4 videos, or photo carousels.

[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![Telegram Bot API](https://img.shields.io/badge/Telegram_Bot_API-v21+-0088cc.svg)](https://core.telegram.org/bots/api)
[![Redis](https://img.shields.io/badge/cache-Redis_7-red.svg)](https://redis.io/)
[![Docker](https://img.shields.io/badge/Docker-compose_ready-2496ed.svg)](https://www.docker.com/)
[![Tests Passing](https://img.shields.io/badge/tests-171_passed-success.svg)](./tests)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

---

## ⚡ What is TubeTapper?

TubeTapper is a Telegram bot designed to make downloading music, videos, reels, and photo albums effortless — while staying fast and stable even under heavy traffic:

* **Multi-Platform Support**: Works with **YouTube, Instagram, TikTok, Facebook, X/Twitter, Reddit, Threads, Twitch, Vimeo, SoundCloud, Bandcamp, Pinterest, Snapchat, Dailymotion**, and **Bilibili** (`yt-dlp` + `curl_cffi` TLS impersonation + `gallery-dl` + custom social fallbacks).
* **Smart Defaults From Your First Message**: New users don't have to configure anything. Short clips, reels, and social videos start downloading right away in HD, music links save directly as studio audio, and regular YouTube links give you a clean 2-button **Audio vs. Video** choice.
* **Photos & Large Carousels**: Downloads single photos and mixed photo/video albums (up to **20 slides**, delivered neatly in Telegram groups of 10).
* **Mobile Share Link Expansion**: Automatically follows share redirects such as `instagram.com/share/`, `tiktok.com/t/`, `vm.tiktok.com`, `facebook.com/share/`, `fb.watch`, `reddit.com/r/.../s/`, `redd.it`, `t.co`, and `pin.it`.
* **Instant Cached Re-Delivery**: Previously downloaded files are re-sent in **under a second** via Telegram's cached `file_id`, saving server bandwidth and CPU.
* **Live Playlist Streaming & In-Chat Search**: Stream YouTube, SoundCloud (`/sets/`), and Bandcamp (`/album/`) playlists track by track as they finish, or type any song title directly in chat to search.

---

## 🌐 Supported Platforms & Media Types

| Platform | Video | Audio (MP3 / M4A) | Photos & Carousels | Playlists & Notes |
| :--- | :---: | :---: | :---: | :--- |
| **YouTube & YT Music** | 480p / 720p / 1080p | ✅ + Cover Art | — | `/playlist`, Radio Mixes, Shorts, & Search |
| **Instagram** | Original HD (`mp4_hd`) | ✅ + Cover Frame | ✅ Up to 20 slides | `/reel/`, `/p/`, & `/share/` links *(public posts; private accounts need cookies)* |
| **TikTok** | Original HD (`mp4_hd`) | ✅ + Cover Frame | ✅ `/photo/` slideshows | Standard clips, `vm.tiktok.com`, & `/t/` share links |
| **Facebook** | 480p / 720p / 1080p | ✅ | ✅ Public posts & groups | Reels, Watch, Posts, `/share/` *(24h `/stories/` & private/friends-only posts are politely declined)* |
| **X / Twitter** | 480p / 720p / 1080p | ✅ | ✅ Photo & multi-photo tweets | Supports `x.com`, `twitter.com`, & `t.co` links |
| **Reddit** | 480p / 720p / 1080p | ✅ | ✅ Images & `/gallery/` | Includes `/s/` share expansion & `old.reddit.com` fallback *(blocked server IPs need proxy/cookies)* |
| **SoundCloud & Bandcamp** | — | ✅ Music-first Studio Audio | — | Supports `/sets/` (SoundCloud) & `/album/` (Bandcamp) playlists |
| **Threads & Pinterest** | Original HD (`mp4_hd`) | ✅ | ✅ Image posts | Mobile share links (`pin.it`) supported |
| **Twitch, Vimeo, Snapchat, Dailymotion, Bilibili** | ✅ (VODs & Clips) | ✅ | — | Live streams are skipped cleanly with a friendly notice |

---

## ✨ Features

### 🎧 High-Quality Audio & Album Art
* **MP3 (192k or 320k HQ) & Native M4A**: Choose universal MP3 with embedded ID3 tags or zero-loss native M4A (`mutagen.mp4` tagging & artwork).
* **Smart Cover Art**: Automatically searches Apple Music (iTunes) and Deezer for official square album covers on music tracks and music platforms — while cleanly cropping the post thumbnail for non-music social clips so viral videos never receive mismatched album covers.
* **Clean Titles**: Automatically removes clutter like `[Official Music Video]`, `(Lyrics)`, or `[4K HD]`.

### 🎬 Video, Reels & Carousels
* **Platform-Aware Video Quality**:
  * Platforms that only provide one stream (`Instagram`, `TikTok`, `Threads`, `Pinterest`, `Snapchat`) deliver **`Original HD`** immediately without confusing resolution prompts.
  * Multi-resolution platforms (`YouTube`, `Facebook`, `X/Twitter`, `Reddit`, `Twitch`, `Vimeo`) support **480p Fast**, **720p HD** (default), and **1080p FHD**, remuxed via `FFmpegVideoRemuxer` into streamable MP4 (`supports_streaming=True`) for both 16:9 widescreen and 9:16 vertical videos.
* **Automatic Duration Recovery**: When social extractors omit metadata duration, `ffprobe` reads the exact runtime from the media stream/file so Telegram displays accurate durations.
* **Resilient Mixed Carousels**: Combines `gallery-dl`, `yt-dlp` graph extraction (`ignore_no_formats_error`), and WebP/PNG→JPEG conversion so mixed photo + video posts up to 20 items upload cleanly.

### 🤖 Easy Modes & Controls (`/settings`)
* **4 Download Modes**:
  * 🤖 **Smart Auto** *(Default)*: Immediately downloads HD video for Reels, Shorts, and social links; immediately downloads audio for YouTube Music, SoundCloud, Bandcamp, playlists, and search selections; prompts with a simple 2-button **Audio vs. Video** choice (using your saved defaults) on regular YouTube watch videos.
  * ⚡ **Ask Every Time**: Shows all available bitrate and video resolution buttons before downloading (photo posts and carousels still deliver right away).
  * 🎵 **Always Audio**: Directly extracts audio for every video/music link.
  * 🎬 **Always Video**: Directly downloads video for every link.
* **1-Tap Quick Switch**: Delivered videos include an **`🎧 Extract MP3`** button underneath, and delivered audio includes a **`🎬 Get Video`** button underneath.
* **In-Place Clean Menus & Live Playlist Controls**: `/start`, `/settings`, `/help`, and `/status` navigate cleanly inside one active menu, and playlists show live progress bars (`[████████░░] [4/10]`) with a `❌ Cancel` button.

---

## 🏛️ How It Works (Architecture)

```
                              User in Telegram
                          (Sends URL or song name)
                                     │
                                     ▼
                         TubeTapper Bot (bot.py)
            (Long-Polling or Webhook + AIORateLimiter)
                                     │
         Whitelist, SSRF / Redirect Guard, & Redis Rate Limiter
                                     │
                     Check Redis / SQLite Cache (file_id)
                      │                                │
                [Cache Hit]                      [Cache Miss]
                      │                                │
              Instant Re-Send                          ▼
                (~0.2s speed)             Queue Admission Check +
                                     Atomic Lua Stampede Lock (Pub/Sub)
                                                       │
                                      ┌────────────────┴────────────────┐
                                      ▼                                 ▼
                              ARQ Worker Pool                    In-Process Queue
                             (Scalable workers)                  (Bounded semaphore)
                                      │                                 │
                                      └────────────────┬────────────────┘
                                                       ▼
                          Multi-Engine Extraction + Anti-Bot Guard
                       (yt-dlp + curl_cffi TLS + Node.js + gallery-dl)
                               (Rotating Proxies & Cookie Pools)
                                                       │
                                                       ▼
                           FFmpeg / ffprobe Processing & Tagging
                       (MP4 Remux, MP3/M4A Audio, Artwork & Duration)
                                                       │
                                                       ▼
                                    Telegram API Gateway
                         (Flood-Aware Retries, Upload & Cache file_id)
```

---

## 🚀 Quickstart

### Prerequisites
* **Python 3.12+**
* **FFmpeg & ffprobe** (FFmpeg 6.1+ recommended)
* **Node.js 18+** (used by `yt-dlp` JS challenge solving)
* **Telegram Bot Token** (free from [@BotFather](https://t.me/BotFather))

---

### Method 1: Docker Compose (Easiest & Recommended)

Starts the bot, Redis 7 cache, and background worker containers together:

```bash
# 1. Clone the repository
git clone https://github.com/Eyeyuel/TubeTapper.git
cd TubeTapper

# 2. Create your environment file from the template
cp .env.example .env

# 3. Edit .env and paste your TELEGRAM_BOT_TOKEN
nano .env

# 4. Build and start the stack
docker compose up -d --build
```

View live logs:
```bash
docker compose logs -f bot worker
```

---

### Method 2: Run Locally (Without Docker)

```bash
# 1. Create and activate a Python virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Set up your environment file
cp .env.example .env
# Open .env and add your TELEGRAM_BOT_TOKEN

# 4. Run the bot
python3 bot.py
```

---

## 💬 Bot Commands

| Command | Description |
| :--- | :--- |
| `/start` | Open the welcome panel explaining instant downloads and quick shortcuts. |
| `/search <query>` | Search YouTube for songs and pick from the top 5 results. |
| `/settings` | Switch download mode (`Smart Auto`, `Ask Every Time`, `Always Audio`, `Always Video`) and default quality. |
| `/status` | View bot status and queue stats (plus engine/cache/proxy diagnostics for `ADMIN_USERS`). |
| `/help` | View quick instructions, supported platforms, and file limits. |

*You can also type any song name directly in chat (e.g., `Billie Eilish Birds of a Feather`) to search immediately.*

---

## 📈 Scaling, Anti-Bot & Security

TubeTapper is engineered for high concurrency and hostile network edges:

* **Zero-SQLite Redis Hot Paths**: User settings are stored in Redis Hashes (`tubetapper:user:<id>:prefs`) with negative-cached defaults and bounded RAM LRU fallback so high bursts never open SQLite on every request.
* **Stampede Locks & Pub/Sub Wakeup**: Atomic Lua token locks ensure only 1 worker downloads a viral link concurrently while waiting requests wake immediately via Redis Pub/Sub (`tubetapper:ready:*`).
* **Backpressure & Telegram Rate-Limit Protection**: Bounded metadata/search semaphores, Redis metadata & search caches, `MAX_QUEUE_DEPTH` admission control (cached requests still bypass immediately), `AIORateLimiter`, global `RetryAfter` flood-freeze synchronization across workers, and Redis Lua sliding-window per-user rate limiting.
* **Non-Blocking Anti-Bot Resilience**: `DomainAntiBotGuard` coordinates per-platform pacing and distributed cooldowns (`arq.Retry(defer=...)`), paired with `curl_cffi` TLS impersonation rotation, `YOUTUBE_PO_TOKEN`, rotating proxy pools (`YOUTUBE_PROXY_POOL`), and per-platform cookie pools (`YOUTUBE_COOKIES_FILES`, `INSTAGRAM_COOKIES_FILES`, `TIKTOK_COOKIES_FILES`, `FACEBOOK_COOKIES_FILES`, `TWITTER_COOKIES_FILES`, plus auto-discovered `cookies_<platform>.txt` / `cookies_<platform>_*.txt` files).
* **Security Hardening**:
  * Domain allowlisting (`is_supported_platform_url`) plus hop-by-hop SSRF IP checks (`is_safe_public_url` blocking loopback, private, link-local metadata `169.254.169.254`, and unsafe redirects across shortlinks, CDN assets, `ffprobe`, and thumbnails).
  * CRLF header sanitization on `ffprobe`, strict callback payload allowlists (`fmt:`, `plfmt:`, `set_mode:`, `set_aud:`, `set_vid:`, `set_fmt:`), cross-chat cancellation guards (`cancel_pl:`), and isolated per-job temp folders (`worker_{pid}/job_{uuid}`).
  * User-friendly error messages that never leak server file paths, tokens, or internal config.
* **Distributed Workers & Local Bot API (2GB Uploads)**:
  ```bash
  docker compose up -d --scale worker=5
  ```
  Connecting a self-hosted Telegram Bot API server (`TELEGRAM_API_SERVER_URL`) raises Telegram's upload cap from **50MB to 2GB**.
* **Hot-Track Cache Pre-Warming & Monitoring**:
  ```bash
  python3 scripts/prewarm_cache.py --max-per-query 10
  ```
  Prometheus metrics are served on `:9090`.

See [.env.example](./.env.example) for all configuration options. *(Note: On production servers where platforms such as Reddit, Instagram, or Facebook restrict anonymous datacenter IPs, configuring rotating residential proxies and aged service cookies unlocks consistent high-volume extraction.)*

---

## 📁 Project Structure

```
TubeTapper/
├── bot.py                  # Telegram handlers, Smart Auto/Ask UX, menus & rate-limited routing
├── downloader.py           # yt-dlp, FFmpeg/ffprobe, Reddit/social fallbacks & clean error formatting
├── worker.py               # Distributed ARQ worker with stampede locks & non-blocking retries
├── config.py               # Environment configuration loader
├── helpers/
│   ├── antibot.py          # Cookie pool rotation, TLS impersonation & distributed cooldowns
│   ├── artwork.py          # iTunes / Deezer lookup, SSRF-safe 1:1 cropping & MP3/M4A tagging
│   ├── cache.py            # Redis + SQLite cache, Redis Hash prefs, Lua locks & Pub/Sub wakeup
│   ├── cleanup.py          # Recursive orphaned file pruner across worker job directories
│   ├── delivery.py         # Single/album Telegram delivery (chunked up to 20 items) & caching
│   ├── gallery.py          # gallery-dl, yt-dlp carousel & old.reddit.com JSON fallbacks
│   ├── logger.py           # Colored console & JSON structured logger
│   ├── metrics.py          # Prometheus metrics collection & /metrics HTTP server
│   ├── platforms.py        # Domain allowlist, canonical URL keys & hop-by-hop redirect SSRF guards
│   ├── progress.py         # Throttled in-place status messages & progress bar rendering
│   ├── proxy_manager.py    # Rotating proxy pool with automatic cooldowns
│   ├── queue_manager.py    # Concurrency limiter & live queue position updates
│   ├── rate_limiter.py     # Redis atomic Lua sliding-window + bounded RAM per-user rate limiter
│   ├── telegram_retry.py   # Retries with exponential backoff & global RetryAfter freeze gate
│   └── title_cleaner.py    # Strips YouTube junk tags & parses Artist - Title
├── scripts/
│   └── prewarm_cache.py    # Script to pre-cache trending hits into Telegram file_id storage
├── tests/                  # 171 automated unit and integration tests
├── deploy/
│   └── youtube-bot.service # Linux systemd service template
├── docker-compose.yml      # Docker Compose setup (Bot, Worker, Redis, Nginx)
├── Dockerfile              # Production Docker image with FFmpeg & Node.js
└── .env.example            # Configuration template with full documentation
```

---

## 🧪 Automated Tests

The project includes **171 automated unit and integration tests** covering multi-platform URL parsing, redirect SSRF guards, Smart Auto / Ask UX flows, Instagram/TikTok/Facebook/Reddit fallbacks, callback validation, cache stampede resistance, rate limiting, and error formatting:

```bash
source .venv/bin/activate
pytest tests/ -v
```

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).
