# TubeTapper 🎵🎬🤖

> **Fast, high-concurrency media & music downloader bot for Telegram.**  
> Paste links from YouTube, TikTok, Instagram, Facebook, X/Twitter, Reddit, or SoundCloud (or type a song name to search) to get MP3 audio with cover art, HD MP4 videos, or photo carousels.

[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![Telegram Bot API](https://img.shields.io/badge/Telegram_Bot_API-v21+-0088cc.svg)](https://core.telegram.org/bots/api)
[![Redis](https://img.shields.io/badge/cache-Redis_7-red.svg)](https://redis.io/)
[![Docker](https://img.shields.io/badge/Docker-compose_ready-2496ed.svg)](https://www.docker.com/)
[![Tests Passing](https://img.shields.io/badge/tests-158_passed-success.svg)](./tests)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

---

## ⚡ What is TubeTapper?

TubeTapper is a high-throughput Telegram bot built to make downloading music, videos, reels, and carousels effortless:

* **Multi-Platform Videos, Reels & Carousels**: Supports **YouTube, TikTok, Instagram, Facebook, X/Twitter, Reddit, Threads, Twitch, Vimeo, Pinterest, SoundCloud**, and more (`yt-dlp` + `curl_cffi` + `gallery-dl` fallback).
* **Audio & Video in One Place**: Get crystal-clear MP3 audio (with clean title, artist, and high-res square album art) or MP4 video (from data-saver 480p up to 1080p Full HD).
* **Instant Delivery from Cache**: If media was downloaded before, the bot delivers it in **under a second** using Telegram's built-in file storage. No re-downloading, no server strain, zero wait time.
* **Stream Playlists as You Go**: When downloading a playlist, the bot sends each track one by one as soon as it's ready. You can start listening to the first song immediately without waiting for the whole playlist to finish.
* **Search Without Leaving Telegram**: Don't have a link? Just type the name of the song in chat. The bot searches YouTube and gives you a 1-tap download menu.
* **Protected Against Blocks & Spikes**: Built with `AIORateLimiter`, zero-SQLite Redis hot paths, atomic Lua stampede locks with Pub/Sub wakeup, `curl_cffi` TLS impersonation, Node.js challenge solving, and rotating cookie & proxy pools.

---

## ✨ Features

### 🎧 High-Quality Audio & Album Art
* **Universal MP3 (192k or 320k HQ)**: Converts audio to high-bitrate MP3 with ID3 tags so your music player shows the correct song title and artist.
* **Native M4A**: Extracts the raw audio stream in 0.05 seconds with zero conversion and 100% original quality.
* **Automatic Cover Art**: Searches Apple Music (iTunes) and Deezer for official high-resolution square album art (600x600). If not found, it neatly crops the YouTube thumbnail into a centered 1:1 square.
* **Clean Titles**: Automatically removes clutter from titles like `[Official Music Video]`, `(Lyrics)`, or `[4K HD]` to keep your music library neat.

### 🎬 Video & YouTube Shorts
* **Vertical Shorts & Widescreen**: Intelligently handles both regular 16:9 widescreen videos and 9:16 vertical Shorts without black bars or distorted aspect ratios.
* **Multiple Resolutions**: Choose between **480p Fast** (smaller file), **720p HD** (default), or **1080p FHD** (highest quality).

### 🤖 Smart & User-Friendly Bot Controls
* **4 Download Modes (`/settings`)**:
  * 🤖 **Smart Auto**: Automatically downloads Shorts as video and standard videos/music as audio.
  * ⚡ **Ask Every Time**: Shows an interactive 6-button menu to choose your format and quality every time you send a link.
  * 🎵 **Always Audio**: Always extracts audio.
  * 🎬 **Always Video**: Always downloads video.
* **1-Tap Quick Switch**: Every delivered file includes an action button. If you downloaded audio, tap `🎬 Get Video (720p HD)` to quickly get the video version (or vice versa).
* **Playlist Controls**: Shows a real-time progress bar (`[████████░░] [4/10]`) and a `❌ Cancel` button if you change your mind mid-download.

---

## 🏛️ How It Works (Architecture)

```
                            User in Telegram
                                   │  (Sends YouTube link or song name)
                                   ▼
                       TubeTapper Bot (bot.py)
            (Receives update via Long-Polling or Webhook)
                                   │
                   Rate Limiter & Access Whitelist
                                   │
                       Check Cache for File ID
                        │                    │
                  [Found in Cache]     [Not in Cache]
                        │                    │
                Instant Re-Send              ▼
                  (~0.2s speed)      Acquire Distributed Lock
                                     (Prevents duplicate downloads)
                                             │
                                ┌────────────┴────────────┐
                                ▼                         ▼
                        ARQ Background Worker     In-Process Queue
                         (Scalable worker pool)   (Built-in semaphore)
                                │                         │
                                └────────────┬────────────┘
                                             ▼
                                  yt-dlp Engine + Proxies
                                (Mobile clients & Node.js)
                                             │
                                 FFmpeg Transcode & Tags
                                 (iTunes / Deezer artwork)
                                             │
                                             ▼
                                    Telegram API Gateway
                             (Upload file & cache file_id)
```

---

## 🚀 Quickstart

### Prerequisites
* **Python 3.12+** and **FFmpeg 6.1+**
* **Telegram Bot Token** (get one free from [@BotFather](https://t.me/BotFather) on Telegram)

---

### Method 1: Docker Compose (Easiest & Recommended)

This sets up the bot, Redis cache, and background workers in one command:

```bash
# 1. Clone the repository
git clone https://github.com/YourUsername/TubeTapper.git
cd TubeTapper

# 2. Create your environment file from the template
cp .env.example .env

# 3. Edit .env and paste your Telegram bot token
nano .env

# 4. Start the stack
docker compose up -d
```

View live logs:
```bash
docker compose logs -f bot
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
| `/start` | Open the welcome screen and see what the bot can do. |
| `/search <query>` | Search YouTube for songs and pick from the top 5 results. |
| `/settings` | Customize your download mode (Auto, Ask, Audio, Video) and preferred quality. |
| `/status` | Check if the bot is online, active download counts, and queue depth. |
| `/help` | View tips, usage guidelines, and limits. |

*You can also just send a song name directly in chat (e.g. `Billie Eilish Birds of a Feather`) to search immediately!*

---

## 📈 Scaling for Heavy Traffic

TubeTapper is built to easily handle high traffic:

* **Redis Caching**: Cached files send in ~0.2s without downloading or using server bandwidth.
* **Cache Stampede Protection**: If hundreds of people request the same viral song at once, only 1 download runs while everyone else waits for the instant cached copy.
* **Distributed Workers**: Scale background download workers across multiple containers:
  ```bash
  docker compose up -d --scale worker=5
  ```
* **Local Bot API Server (2GB Uploads)**: By default, Telegram limits bot uploads to 50MB. Connecting TubeTapper to a local Bot API server increases this limit to **2,000MB (2GB)** with zero-copy local file transfers.
* **Hot-Track Cache Pre-Warming**: Pre-cache trending Billboard and YouTube hits so popular music is already cached when users ask for it:
  ```bash
  python3 scripts/prewarm_cache.py --max-per-query 10
  ```
* **Monitoring**: Prometheus metrics are available at `:9090` to track downloads, cache hit rates, and queue levels.

---

## 📁 Project Structure

```
TubeTapper/
├── bot.py                  # Main Telegram bot handlers, commands & menus
├── downloader.py           # yt-dlp & FFmpeg media extraction engine
├── worker.py               # Distributed background worker for task queues
├── config.py               # Application configuration and settings loader
├── helpers/
│   ├── antibot.py          # Cookie pool rotation, TLS impersonation & distributed cooldowns
│   ├── artwork.py          # iTunes / Deezer artwork search, 1:1 cropping & in-place ID3 tagging
│   ├── cache.py            # Dual-layer Redis + SQLite cache, Lua stampede locks & Pub/Sub wakeup
│   ├── delivery.py         # Shared Telegram media/carousel delivery, retry & caching helper
│   ├── gallery.py          # gallery-dl photo post & carousel extraction fallback
│   ├── platforms.py        # Multi-platform URL parser, normalization & redirect SSRF guard
│   ├── title_cleaner.py    # Strips YouTube junk tags & parses Artist - Title
│   ├── queue_manager.py    # Download concurrency limiter & live throttled queue position updates
│   ├── telegram_retry.py   # Automatic retries with backoff & global flood freeze gate
│   ├── proxy_manager.py    # Rotating proxy pool with automatic cooldowns
│   ├── rate_limiter.py     # Redis sliding-window + bounded RAM per-user rate limiter
│   ├── cleanup.py          # Recursive orphaned file pruner across worker directories
│   ├── metrics.py          # Prometheus metrics collection & /metrics HTTP server
│   └── logger.py           # Colored console & JSON structured logger
├── scripts/
│   └── prewarm_cache.py    # Script to discover and pre-cache trending hits
├── tests/                  # 158 automated unit and integration tests
├── deploy/
│   └── youtube-bot.service # Ready-to-use Linux systemd service template
├── docker-compose.yml      # Docker Compose setup (Bot, Worker, Redis, Nginx)
├── Dockerfile              # Production Docker image with FFmpeg & Node.js
└── .env.example            # Professional configuration template
```

---

## 🧪 Automated Tests

The project includes **158 unit and integration tests** testing multi-platform downloads, 10k-scale resilience, cache operations, format selectors, error recovery, and safeguards:

```bash
source .venv/bin/activate
pytest tests/ -v
```

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).
