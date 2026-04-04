import json
import requests

BACKEND = "https://nonbinding-alyssa-nonfreezing.ngrok-free.dev"

PAYLOAD = {
    "ratio":      "9:16",
    "resolution": "4k",
    "model":      "veo",
    "veo_model":  "veo3_lite",

    "avatar_url":              "https://cms.anymateme.shop/assets/c86e204e-6e10-411d-8882-d73be0ee523f",
    "product_url":             "https://cms.anymateme.shop/assets/7bb81607-0bcf-4069-94ed-78f8f64c939b",
    "avatar_with_product_url": "https://cms.anymateme.shop/assets/027350b2-5ae7-4a6f-a265-cd4b3abb39dd",

    "scenes": [
        {
            "scene_id": "sc_001",
            "scene_type": "intro",
            "duration": 3,
            "image_input_type": "avatar",
            "prompt": "No audio, Professional UGC intro, female creator looking at camera with a thoughtful and slightly unsure expression, natural candid behavior, subtle head tilt and light hand gesture as if considering a skincare product off-camera, mouth closed, no speaking, no dialogue, silent video, no voice over, no talking, no lipsync, soft natural indoor lighting, shallow depth of field, cozy bedroom or vanity background, vertical 9:16 framing, handheld smartphone camera feel, authentic lifestyle UGC style.",
            "audio_url": "https://pub-1407f82391df4ab1951418d04be76914.r2.dev/uploads/d9b41cdf-ea9c-41ee-8811-64f6c99d087f.wav"
        },
        {
            "scene_id":         "sc_002",
            "scene_type":       "usage",
            "duration":         3,
            "image_input_type": "avatar",
            "prompt":           "No audio, Professional UGC transition, female creator reacting with a gentle smile and more confident expression, natural hand movement as if presenting or introducing a skincare product just out of frame, relaxed body language, soft daylight lighting, shallow depth of field, clean indoor background, vertical 9:16 framing, handheld smartphone camera motion, authentic lifestyle UGC style, no lipsync.",
            "audio_url":        "https://pub-1407f82391df4ab1951418d04be76914.r2.dev/uploads/d9b41cdf-ea9c-41ee-8811-64f6c99d087f.wav",
        },
        # {
        #     "scene_id":         "sc_003",
        #     "scene_type":       "lipsync",
        #     "duration":         5,
        #     "image_input_type": "avatar_with_product",
        #     "prompt":           "UGC testimonial shot...",
        #     "audio_url":        "https://pub-1407f82391df4ab1951418d04be76914.r2.dev/uploads/d9b41cdf-ea9c-41ee-8811-64f6c99d087f.wav",
        # },
    ],
}


def main():
    # ── Step 1: POST /generate ────────────────────────────────────────────────
    print("=" * 60)
    print("POST /generate")
    print("=" * 60)

    resp = requests.post(f"{BACKEND}/generate", json=PAYLOAD, timeout=30)
    print(f"Status: {resp.status_code}")

    if resp.status_code != 200:
        print("Error:", resp.text)
        return

    data = resp.json()
    print(json.dumps(data, indent=2, ensure_ascii=False))

    job_id = data["job_id"]
    print(f"\njob_id           : {job_id}")
    print(f"estimated        : {data['estimated_seconds']:.0f}s")
    print(f"requests in plan : {len(data['plan'])}")
    print(f"est. cost        : ${data.get('cost_usd', 0):.4f}")

    # ── Step 2: SSE stream — chờ event done với video final ──────────────────
    print("\n" + "=" * 60)
    print(f"SSE /generate/stream/{job_id}")
    print("=" * 60)

    with requests.get(
        f"{BACKEND}/generate/stream/{job_id}",
        stream=True,
        timeout=700,
        headers={"Accept": "text/event-stream"},
    ) as stream:
        buf = ""
        for chunk in stream.iter_content(chunk_size=None, decode_unicode=True):
            buf += chunk
            while "\n\n" in buf:
                block, buf = buf.split("\n\n", 1)
                if not block.strip():
                    continue

                event    = "message"
                raw_data = ""
                for line in block.split("\n"):
                    if line.startswith("event:"):
                        event    = line[6:].strip()
                    elif line.startswith("data:"):
                        raw_data = line[5:].strip()

                try:
                    d = json.loads(raw_data)
                except Exception:
                    continue

                if event == "ping":
                    print(f"  · ping {d.get('elapsed')}s — still processing...")

                elif event == "progress":
                    reqs     = d.get("requests", [])
                    statuses = " | ".join(
                        f"{r['request_id']} [{r['status']}]" for r in reqs
                    )
                    print(f"  ▸ {d['progress']}%  {statuses}")

                elif event == "video":
                    # Clip lẻ xong — log nhẹ, không cần xử lý
                    print(
                        f"  ✓ clip ready  req={d['request_id']}"
                        f"  scenes={d['scene_ids']}"
                    )

                elif event == "error":
                    detail = d.get("detail", "")
                    req_id = d.get("request_id", "")
                    if req_id:
                        # Lỗi 1 clip — vẫn tiếp tục chờ done
                        print(f"  ✗ clip error  req={req_id}: {detail}")
                    else:
                        # Lỗi toàn job
                        print(f"\n  ✗ JOB ERROR: {detail}")
                        return

                elif event == "done":
                    print(f"\n{'=' * 60}")
                    print(f"  DONE")
                    print(f"{'=' * 60}")

                    video_urls = d.get("video_urls", [])
                    if not video_urls:
                        print("  ⚠ No video URL returned")
                        return

                    # Video cuối đã ghép + upload Directus
                    print(f"\n  🎬 Final video:")
                    print(f"     {video_urls[0]}")

                    # Nếu concat/upload lỗi → fallback trả nhiều clip lẻ
                    if len(video_urls) > 1:
                        print(f"\n  ⚠ Fallback — {len(video_urls)} clips (concat failed):")
                        for i, url in enumerate(video_urls, 1):
                            print(f"     [{i}] {url}")

                    print(f"\n  task_ids:")
                    for req_id, tid in d.get("task_ids", {}).items():
                        print(f"    {req_id} → {tid}")
                    return


if __name__ == "__main__":
    main()