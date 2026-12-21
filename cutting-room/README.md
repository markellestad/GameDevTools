# Cutting Room — Streamer Edition

Turn **Twitch Clips** and **OBS Stream VODs** into ready-to-upload **YouTube Shorts, Highlights, Weekly Clip Compilations, Thumbnails, and YouTube Titles** with one click — all running locally on your own PC with a browser UI.

Built for high-volume creators who want to ship a lot of content fast without spending hours in Premiere or DaVinci Resolve.

---

## What It Does Automatically

1. **Autopilot: Produce All (1-click volume factory):**
   - Scans your OBS recordings folder and your Twitch Clips folder.
   - **Twitch Clips (≤ 90 seconds):** Automatically crops to 9:16 vertical, burns **gold word-highlight karaoke captions**, levels audio to YouTube `-14 LUFS`, and writes punchy `#shorts` titles + tags.
   - **Weekly Clip Compilations:** Automatically stitches recent Twitch Clips into a single `1080p60` highlight compilation with YouTube chapters and a bold thumbnail.
   - **Stream VODs:** Transcribes locally with Whisper, lets Gemini watch & pick the best moments, cuts dead air & stumbles, renders **Stream Highlights** + **top 5 Vertical Shorts**, generates thumbnails, and polishes titles/descriptions/tags.
2. **Facecam + Gameplay 9:16 Split-Screen Shorts:**
   - Pick your webcam corner (`Bottom-Left`, `Bottom-Right`, `Top-Left`, `Top-Right`) and box size once in Settings.
   - Every vertical Short stacks your **facecam on top** and **centered gameplay on bottom**, with karaoke captions positioned right at the seam.
   - Also supports **AI Smart Framing**, **Zoom 1.35x**, **Fill 9:16**, and **Letterbox** (even per-Short!).
3. **AI Thumbnails & Streamer Copy Polish:**
   - Picks the sharpest, highest-action frame, optionally enhances lighting/contrast with **Nano Banana 3**, and composites bold beveled display text (no external design software needed).
   - Writes click-worthy YouTube titles, descriptions (preserving your Twitch/Discord links + chapters), and tags matched to your chosen tone (`Energetic Streamer`, `Chill Creator`, or `Factual`).
4. **1-Click Private Draft Staging on YouTube (Optional):**
   - Uploads finished videos directly to your YouTube channel as **private drafts** with title, description, tags, captions, and thumbnail already attached.
   - Cutting Room **never publishes publicly** — you do the final review & click Publish in YouTube Studio.

---

## 3-Step Quick Start (Windows)

### Step 1 — Run `setup.cmd`
1. Download or clone this repo and open the `cutting-room` folder.
2. Double-click **`setup.cmd`**.
   - Checks for **Python 3.11+** and **FFmpeg** (auto-installs FFmpeg via `winget` if missing).
   - Creates a local `.venv` and installs all Python libraries (`faster-whisper`, `google-genai`, `Pillow`, `numpy`).
   - Opens Cutting Room in your browser automatically at `http://127.0.0.1:8765/`.

### Step 2 — Paste Your Gemini Key & Folders in the Browser Wizard
On first launch, the **Quick Setup** modal pops up automatically:
1. **Gemini API Key:** Get one at [aistudio.google.com/apikey](https://aistudio.google.com/apikey) and paste it in. *(Saved locally to `secrets/gemini_key.txt`, never uploaded anywhere.)*
2. **Inbox Folders:** Paste the folder paths where OBS saves recordings and/or where you drop downloaded Twitch Clips (one per line).
3. **Channel & Facecam:** Enter your channel name, games/niche, social links, and pick your webcam corner (live visual preview included!).
4. Click **Save Settings**.

### Step 3 — Press **Autopilot: Produce All**
- Click the green **Autopilot: Produce All** button in the top bar.
- Watch live progress in the status pill at top-right.
- When it finishes, click **All Outbox** to preview your vertical Shorts, Highlights, Compilations, thumbnails, and titles — then either **Stage all ready** to YouTube as private drafts, or hit **Open folder** / **Copy title** to upload manually.

*(Next time you want to open the app, just double-click **`Cutting Room.cmd`**.)*

---

## Everyday Streamer Workflows

| What you want to do | How to do it |
|---|---|
| **Turn a pile of Twitch Clips into Shorts + a Weekly Compilation** | Drop clips into your Clips folder → click **Autopilot: Produce All** (or **Compile Clips** anytime). |
| **Make one quick Short from a single Twitch Clip** | Click the clip under **Twitch Clips** in the left sidebar → choose layout → click **Make Vertical Short**. |
| **Hand-pick highlights from a long VOD** | Click the VOD → toggle **Highlights**, **Topic**, or **Short** chips → drag to reorder → **Render marked cuts**. |
| **Fix a weird sentence or cough in a VOD** | Click a beat → double-click any sentence in the transcript to trim it out (turns red on the waveform). |
| **Upgrade a thumbnail with AI** | In **All Outbox**, click **AI Thumb** on any landscape video to enhance the hero frame with Nano Banana 3. |

---

## Command Line (Optional for Bots / Power Users)

If you want to trigger Cutting Room from a Streamer.bot action, Task Scheduler, or batch script:

```bat
cr factory                 :: Run full Autopilot (ingest -> Clip Shorts + VOD Highlights/Shorts + copy polish)
cr factory --compile       :: Run Autopilot and force a fresh Twitch Clip Compilation
cr compile --days 7        :: Stitch the last 7 days of Twitch Clips into a 1080p60 Compilation
cr clip latest             :: Turn the newest Twitch Clip into a vertical Short
cr stage --all             :: Upload every ready video in All Outbox as YouTube private drafts
```

---

## Requirements & Hardware Notes

- **OS:** Windows 10/11 (Mac/Linux also work via `python cr.py ui` with `ffmpeg` installed).
- **GPU:** An NVIDIA GPU makes Whisper transcription & NVENC video rendering super fast, but CPU fallback works automatically if you don't have one.
- **Audio:** Works with both **single-track Twitch VODs / clips** and **multi-track OBS recordings** (automatically detects and handles OBS mic/game track bleed!).
- **Privacy:** Everything stays on your machine (`library/`, `outbox/`, `secrets/`, and `user_settings.json` are all gitignored). Only compact low-res review clips and thumbnails are sent to your own Gemini API key when AI features run.
