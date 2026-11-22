# CrowdSonic: Crowd Wisdom + LLM Music Recommendation & Multi-Streaming Platform Aggregation System

A production-ready full-stack **Music Recommendation & Multi-Streaming Platform Aggregation System** built with **FastAPI (Python)** and **Next.js 14 (TypeScript + Tailwind CSS)**.

---

## Core Architectural Pillars

### 1. Crowd Wisdom + LLM Hybrid Architecture
- Combines **community behavioral telemetry** (upvotes/downvotes on stream quality, 15-second chorus completion rate, playlist additions) with **LLM musicological synthesis** and **acoustic vibe similarity** (BPM, energy, valence, mood tags).
- Every recommended track includes an explainable **LLM + Crowd Rationale** detailing both listener trust metrics and sonic continuity.

### 2. Plan B: In-App Independent Platform OAuth Binding (Zero Developer-Key Friction)
- End users never have to visit developer portals or paste API keys.
- Users click **Connect Spotify** or **Connect YouTube Music (Google)** inside the application header to launch a centered **OAuth 2.0 Authorization Code popup**.
- The backend signs the OAuth `state` parameter with JWT (`user_id`, `platform`, `nonce`), exchanges the authorization code, encrypts `access_token` and `refresh_token` at rest using **Fernet (AES-128-CBC + HMAC-SHA256)** in `UserPlatformAuth`, and performs **automatic silent refresh** whenever a token is within 90 seconds of expiry.
- Includes a **zero-config sandbox OAuth mode** out of the box when `.env` credentials are left at default values, allowing immediate end-to-end testing of popup binding and 1-click playlist additions locally.

### 3. Hierarchical Closed Progressive Recommendation (`Same Album -> Same Artist -> Same Genre`)
- Strictly enforces a **Closed-World Boundary** around the seed track (`app/services/recommender.py`):
  - **Tier 1 (`same_album`)**: `candidate.album_id == seed.album_id` and `candidate.id != seed.id`
  - **Tier 2 (`same_artist`)**: `candidate.artist_id == seed.artist_id` and `candidate.album_id != seed.album_id`
  - **Tier 3 (`same_genre`)**: `candidate.genre == seed.genre` and `candidate.artist_id != seed.artist_id`
- Candidates outside `seed.genre` are **strictly excluded**, preventing cross-genre drift.

### 4. Audio Stream Disambiguation with Crowd Trust Metrics
- Distinguishes **Canonical Studio Masters** from noisy uploads (`TikTok Sped Up + Reverb`, `8-Bit AI Cover`, low-bitrate bootlegs) in `app/services/disambiguation.py`.
- Ranks candidate streams using the **Bayesian Wilson Score Lower Bound (95% confidence interval)** combined with **15s completion rate**, **duration fidelity**, **ISRC/official channel verification**, and **intent-aware keyword penalty filtering**.

### 5. Linkfire-Style Landing Card with 15-Second Chorus Preview & One-Click "Add to Playlist"
- Aggregates multi-platform deep links across **Spotify, YouTube Music, Apple Music, YouTube, and TIDAL** via **Odesli (Songlink)** integration (`app/services/aggregator.py`).
- Streams a **15-second chorus preview** (`GET /api/v1/tracks/{track_id}/preview`) locked to `chorus_start_sec` via Spotify CDN / `yt-dlp` / deterministic polyphonic BPM-synced WAV chorus synthesis (`app/services/preview_service.py`).
- Provides **One-Click "+ Add to Spotify Playlist"** and **"+ Add to YouTube Music"** buttons backed by the user's bound OAuth credentials (`POST /api/v1/playlists/add-track`).

---

## Project Structure

```text
├── app/
│   ├── api/
│   │   ├── v1/
│   │   │   ├── auth.py             # User JWT login & In-App Platform OAuth (Spotify & Google)
│   │   │   ├── recommendations.py  # Progressive recommendation endpoints
│   │   │   ├── search.py           # Disambiguation search endpoints
│   │   │   ├── tracks.py           # Linkfire aggregation & 15s preview stream
│   │   │   └── playlists.py        # Add to Spotify / YouTube Music playlists
│   ├── core/
│   │   ├── config.py               # Pydantic Settings (OAuth keys, Redis, DB)
│   │   └── security.py             # JWT & Fernet token encryption
│   ├── models/
│   │   ├── base.py                 # Async SQLAlchemy engine & session
│   │   ├── user.py                 # User & UserPlatformAuth models
│   │   ├── track.py                # Track, Artist, Album models
│   │   └── history.py              # UserInteraction & UserPreference models
│   ├── services/
│   │   ├── oauth_service.py        # Token exchange, silent refresh for Spotify/Google
│   │   ├── disambiguation.py       # Crowd wisdom Wilson lower bound heuristic & ranking
│   │   ├── recommender.py          # Hierarchical Album -> Artist -> Genre engine
│   │   ├── preview_service.py      # 15s audio chorus preview (Spotify / yt-dlp / WAV synth)
│   │   └── aggregator.py           # Odesli (Songlink) integration
│   └── main.py                     # FastAPI entry point & catalog seeding
├── frontend/                       # Next.js 14 + Tailwind CSS (Linkfire Card & Audio Player)
│   ├── app/
│   │   ├── globals.css
│   │   ├── layout.tsx
│   │   └── page.tsx
│   ├── components/
│   │   ├── LinkfireCard.tsx
│   │   ├── AudioPreviewPlayer.tsx
│   │   └── PlatformConnectButton.tsx
│   ├── package.json
│   └── tailwind.config.ts
├── tests/
│   └── test_api.py                 # Automated integration & invariant test suite
├── .env.example
├── requirements.txt
└── README.md
```

---

## Quick Start

### 1. Backend (FastAPI)

```bash
# Activate virtual environment
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# Linux / macOS:
# source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Copy environment configuration
cp .env.example .env

# Run the FastAPI server (auto-creates SQLite DB & seeds multi-album catalog on startup)
uvicorn app.main:app --reload --port 8000
```

- Interactive Swagger API Docs: `http://localhost:8000/docs`
- Health Check: `http://localhost:8000/health`

### 2. Frontend (Next.js 14)

```bash
cd frontend
npm install
npm run dev
```

- Open `http://localhost:3000` in your browser.
