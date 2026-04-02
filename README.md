# 🎬 Video Generation Backend

A FastAPI backend that accepts a list of scenes, builds an execution plan, generates video clips in parallel via **KIE.AI** (Grok / Veo) and **APIFREE** (lipsync), merges audio tracks, concatenates all clips, and uploads the final video to **Directus**.

---

## Directory Structure

```
video_backend/
├── main.py                        # Entry point — FastAPI app + ngrok tunnel lifespan
├── requirements.txt
├── .env.example                   # Environment variable template
├── log/
│   └── jobs.log                   # Execution plan + API call log (auto-created)
└── app/
    ├── config.py                  # Settings loaded from .env (cached)
    ├── schemas.py                 # Pydantic request / response models
    ├── job_store.py               # In-memory job registry using asyncio.Event
    ├── tunnel.py                  # Ngrok tunnel manager (start / stop)
    ├── api/
    │   ├── generate.py            # POST /generate  +  GET /generate/stream/{job_id}
    │   └── callback.py            # POST /callback — receives results from KIE.AI
    └── services/
        ├── scheduler.py           # Scene grouping + execution plan builder
        ├── executor.py            # Concurrent plan runner with retry logic
        ├── video_service.py       # KIE.AI API calls (Grok / Veo / upscale / extend)
        ├── audio_service.py       # ffmpeg audio merge + video normalize + concat
        ├── directus_service.py    # Upload final video to Directus
        ├── mongo_service.py       # Persist job state to MongoDB
        └── job_logger.py          # Write execution plan and results to log/jobs.log
```

---

## Installation & Running

```bash
pip install -r requirements.txt
apt install ffmpeg          # required for audio merge and video concat

cp .env.example .env
# Fill in .env (see Environment Variables below)

python main.py
```

After startup you will see:

```
🎬 Local    : http://localhost:8006
🌐 Public   : https://your-domain.ngrok-free.app
📬 Callback : https://your-domain.ngrok-free.app/callback
📖 Docs     : http://localhost:8006/docs
```

---

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `NGROK_DOMAIN` | ✓ | Static ngrok domain, e.g. `abc.ngrok-free.app` |
| `NGROK_AUTH_TOKEN` | | Ngrok auth token (skip if already authenticated) |
| `KIE_API_KEY` | ✓ | Bearer token from [kie.ai](https://kie.ai/api-key) |
| `APIFREE_API_KEY` | ✓ | Bearer token from apifree.ai (for lipsync) |
| `DIRECTUS_URL` | ✓ | Directus instance URL |
| `DIRECTUS_ACCESS_TOKEN` | ✓ | Directus bearer token |
| `DIRECTUS_FOLDER_ID` | | Directus folder to upload videos into |
| `MONGODB_URI` | | MongoDB connection string (leave empty to disable) |
| `MONGODB_DB_NAME` | | MongoDB database name |
| `MONGODB_JOBS_COLLECTION` | | MongoDB collection name |
| `APP_PORT` | | Server port, default `8006` |
| `MAX_RETRIES` | | Retry count per failed request, default `2` |
| `RETRY_DELAY_SECONDS` | | Delay between retries, default `5` |
| `TASK_TIMEOUT_SECONDS` | | Max wait time for KIE.AI callback, default `600` |
| `TASK_MAX_CONCURRENT` | | Max concurrent jobs, default `20` |
| `SSE_KEEPALIVE_SECONDS` | | SSE ping interval, default `15` |
| `LIPSYNC_POLL_INTERVAL_SECONDS` | | Lipsync status poll interval, default `10` |
| `CORS_ORIGINS` | | Allowed CORS origins, default `*` |

---

## API

### `POST /generate`

Submit a video generation job. Returns `job_id` immediately without waiting for videos to finish.

**Request body:**

```json
{
  "ratio":                   "9:16",
  "resolution":              "720p",
  "model":                   "grok",
  "veo_model":               "veo3_fast",
  "avatar_url":              "https://cdn.example.com/avatar.jpg",
  "product_url":             "https://cdn.example.com/product.jpg",
  "avatar_with_product_url": "https://cdn.example.com/awp.jpg",
  "scenes": [
    {
      "scene_id":         "sc_001",
      "scene_type":       "intro",
      "duration":         5,
      "image_input_type": "avatar",
      "prompt":           "Creator slow cinematic unboxing reveal...",
      "audio_url":        "https://cdn.example.com/voiceover.wav"
    },
    {
      "scene_id":         "sc_002",
      "scene_type":       "lipsync",
      "duration":         8,
      "image_input_type": "avatar",
      "prompt":           "Talking head UGC style...",
      "audio_url":        "https://cdn.example.com/speech.wav"
    }
  ]
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `ratio` | string | | Aspect ratio: `1:1` / `9:16` / `16:9` / `3:4` / `4:3`. Default `9:16` |
| `resolution` | string | | `480p` / `720p` / `1080p` / `4k`. Default `720p` |
| `model` | string | | `grok` or `veo`. Auto-selected if omitted (480p/720p → Grok, 720p/1080p/4k → Veo forced) |
| `veo_model` | string | | `veo3_fast`,`veo3_lite` or `veo3`. Only applies when `model = "veo"` |
| `avatar_url` | string | | URL of the avatar image |
| `product_url` | string | | URL of the product image |
| `avatar_with_product_url` | string | | URL of avatar + product combined image |
| `scenes[].scene_id` | string | ✓ | Unique scene identifier |
| `scenes[].scene_type` | string | ✓ | Scene type: `intro` / `usage` / `lipsync` / `product_showcase` / etc. |
| `scenes[].duration` | float | ✓ | Scene duration in seconds |
| `scenes[].image_input_type` | string | ✓ | `avatar` / `avatar_with_product` / `product` / `none` |
| `scenes[].prompt` | string | ✓ | Scene prompt |
| `scenes[].audio_url` | string | | Voiceover audio URL. Lipsync scenes use this for the APIFREE API; other scenes will have audio merged into the final clip after generation |

**Response:**

```json
{
  "job_id":            "be1654e0-8a7c-4b1c-b65e-e38782fd4ecd",
  "total_requests":    3,
  "estimated_seconds": 360,
  "plan": [
    {
      "request_id":   "req_001",
      "request_type": "generate",
      "scene_ids":    ["sc_001", "sc_002"],
      "duration":     10,
      "is_extend":    false,
      "extend_from":  null,
      "images":       ["https://cdn.example.com/avatar.jpg"]
    }
  ],
  "cost_usd":     0.0333,
  "cost_credits": 20
}
```

---

### `GET /generate/stream/{job_id}`

SSE stream — connect after submitting a job to receive real-time updates.

> **Note:** Use `fetch` + `ReadableStream` instead of `EventSource` because `EventSource` does not support custom headers needed to bypass ngrok browser warning.

**SSE Events:**

| Event | Data | Description |
|-------|------|-------------|
| `ping` | `{"elapsed": 15}` | Keepalive, sent every `SSE_KEEPALIVE_SECONDS` |
| `progress` | `{"job_id", "progress": 0-100, "status", "requests": [...]}` | Progress update whenever a request status changes |
| `video` | `{"request_id", "scene_ids", "video_url", "task_id"}` | A single clip is ready |
| `error` | `{"request_id", "detail"}` or `{"detail"}` | Clip error (job continues) or fatal job error |
| `done` | `{"job_id", "video_urls": ["https://..."], "task_ids": {...}, "total": 1}` | All done — `video_urls[0]` is the final merged Directus URL |

**Client example (JavaScript):**

```js
const { job_id } = await fetch('/generate', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(payload),
}).then(r => r.json());

const ctrl = new AbortController();
const resp = await fetch(`/generate/stream/${job_id}`, {
  headers: { 'Accept': 'text/event-stream', 'ngrok-skip-browser-warning': '1' },
  signal: ctrl.signal,
});

const reader = resp.body.getReader();
const decoder = new TextDecoder();
let buf = '';
while (true) {
  const { done, value } = await reader.read();
  if (done) break;
  buf += decoder.decode(value, { stream: true });
  const parts = buf.split('\n\n');
  buf = parts.pop();
  for (const block of parts) {
    let event = 'message', data = '';
    for (const line of block.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) data = line.slice(5).trim();
    }
    const d = JSON.parse(data);
    if (event === 'done') {
      console.log('Final video:', d.video_urls[0]);
      ctrl.abort();
    }
  }
}
```

---

### `POST /callback`

Internal endpoint — KIE.AI POSTs here when a task completes. Do not call directly.

Supports multiple KIE.AI response formats:
- `data.info.resultUrls[0]` — Veo format
- `data.outputUrl` / `data.data.outputUrl`
- `data.data.resultJson` — Grok legacy format

---

### `GET /`

Health check.

```json
{
  "status":       "running",
  "public_url":   "https://abc.ngrok-free.app",
  "callback_url": "https://abc.ngrok-free.app/callback"
}
```

---

## Scene Types & Image Input

The scheduler automatically selects which image to use based on `image_input_type`:

| `image_input_type` | Image used |
|--------------------|------------|
| `avatar` | `avatar_url` |
| `avatar_with_product` | `avatar_with_product_url` |
| `product` | `product_url` |
| `none` | No image (text-to-video) |

---

## Request Types

The scheduler groups adjacent compatible scenes into a single API call when possible:

| Type | Resolution | Model | Description |
|------|-----------|-------|-------------|
| `lipsync` | any | APIFREE SkyReels V3 | Always standalone. Submit → poll until done |
| `generate` | 480p / 720p | Grok or Veo | Multiple adjacent scenes can be grouped |
| `generate+upscale` | 1080p / 4k | Veo (forced) | Generate at 720p first, then upscale via Grok |

---

## Full Processing Flow

```
POST /generate
      │
      ├─ Strip audio_url from non-lipsync scenes
      ├─ Schedule: group adjacent scenes → execution plan
      ├─ Save job to MongoDB
      ├─ Write plan to log/jobs.log
      └─ Return job_id immediately

      ┌── Executor (concurrent) ──────────────────────────────────────┐
      │                                                                │
      │  Independent requests → submit all in parallel               │
      │  is_extend requests → wait for parent to finish first        │
      │                                                                │
      │  Per request:                                                  │
      │    generate / generate+upscale → submit → wait for callback  │
      │    lipsync → submit → poll APIFREE status until done         │
      │                                                                │
      │  On video ready:                                               │
      │    if non-lipsync + has audio_url → merge audio with ffmpeg  │
      │      (trim video/audio to match, respect offset for groups)  │
      │                                                                │
      └────────────────────────────────────────────────────────────────┘
      │
      ├─ Normalize all clips to same resolution/fps/codec if needed
      ├─ Concat all clips in scene order
      ├─ Upload final video to Directus
      └─ Push SSE event "done" with Directus URL
```

---

## Audio Merge Rules (non-lipsync scenes)

- **Audio longer than video** → trim audio
- **Video longer than audio:**
  1. Cut first 3 frames (≈ 0.1s) from video
  2. If video is still more than `audio + 1s` → trim video to `audio + 1s`
- **Grouped scenes** (multiple scenes in one clip): audio tracks are placed at correct offsets
  ```
  sc_001 duration=4s → audio starts at 0s
  sc_002 duration=5s → audio starts at 4s
  Combined audio = 9s, merged into the 9s clip
  ```

---

## Video Normalization (before concat)

Before concatenating clips, the system detects format mismatches:

- Different resolution, fps, or codec → re-encode all clips to a common format
- Uses `scale + pad` to preserve aspect ratio (black bars if needed)
- Target: resolution from first valid clip, 30fps, h264/aac
- If all clips already match → skip re-encoding (fast copy concat)

This is especially important when mixing Grok clips with APIFREE lipsync clips, which may have different resolutions.

---

## Retry Logic

- Each individual request retries up to `MAX_RETRIES` times (default 2)
- Delay between retries: `RETRY_DELAY_SECONDS` (default 5s)
- Failed requests are marked `failed` and skipped; other requests continue
- If a parent request fails, its `is_extend` child is automatically skipped
- If concat/upload fails, falls back to returning individual clip URLs

---

## Logging

All execution details are written to `log/jobs.log`:

```
================================================================
[2026-04-01 10:23:41 UTC]  JOB CREATED  be1654e0-...
================================================================
  ratio      : 9:16
  resolution : 720p

  EXECUTION PLAN  (3 requests)
  [req_001] GENERATE  model=grok  dur=10s  ...
    scenes  : ['sc_001', 'sc_002']
    prompt  : Scene 1 (0-5s)\nCreator slow...

[10:23:45]  SUBMIT  job=be1654e0  req=req_001  attempt=0
  api     : KIE /api/v1/jobs/createTask (grok)

[10:24:58]  DONE    job=be1654e0  req=req_001
  task_id   : task_grok_abc123
  video_url : https://tempfile.aiquickdraw.com/v/...
```

---

## Production Notes

| Topic | Details |
|-------|---------|
| `workers=1` required | Job store uses in-memory asyncio.Event — cannot be shared across processes. For horizontal scaling, replace with Redis pub/sub |
| Ngrok free tier | Supports 1 static domain. Use a real domain in production to remove `ngrok-skip-browser-warning` header |
| ffmpeg required | Must be installed on the server: `apt install ffmpeg` |
| MongoDB optional | Leave `MONGODB_URI` empty to disable persistence |
| CORS | Set `CORS_ORIGINS` to a specific domain in production |
| Veo upscale delay | A 10s delay is added between generate 720p and upscale to allow KIE.AI to finalize the video |