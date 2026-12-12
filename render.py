"""
GitHub Actions version of the n8n YouTube renderer (same logic as app.py).

Usage:  python render.py request.json JOB_ID out/
Reads the same request body that n8n used to POST to /render:
    {title, scenes:[{narration, visual_query}], short_scenes:[a,b],
     voice, thumbnail_text, thumbnail_query}
Writes to out/:  long.mp4, short.mp4, thumb.jpg, result.json
result.json has the same shape as the old /render response, with paths like
"/JOB_ID/long.mp4", so n8n's Parse SEO keeps working with
renderer_url = https://github.com/<user>/<repo>/releases/download
"""
import asyncio
import json
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path

import edge_tts
import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

PEXELS_KEY = os.getenv("PEXELS_API_KEY", "")
FONT = os.getenv("FONT_PATH", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
PAD = 0.3  # seconds of silence after each scene

# Visual style: "cartoon" = free AI cartoon images (Pollinations), "stock" = Pexels clips
STYLE = os.getenv("VIDEO_STYLE", "cartoon").lower()
POLL_TOKEN = os.getenv("POLLINATIONS_TOKEN", "")  # optional free key: faster, no watermark
POLL_GAP = 6 if POLL_TOKEN else 16  # seconds between requests (anonymous limit ~1 per 15 s)
MASCOT = os.getenv(
    "CARTOON_MASCOT",
    "a friendly young Indian web developer cartoon character with short black hair, "
    "round glasses, a bright blue hoodie with a small AGN logo, big expressive eyes",
)
CARTOON_STYLE = (
    "2D flat vector cartoon illustration, explainer video style, bold clean outlines, "
    "bright cheerful colors, simple modern background, soft shadows, high quality, "
    "no text, no letters, no words, no watermark"
)
_last_poll = [0.0]


def cartoon_image(scene_desc: str, dest: Path, w: int, h: int, seed: int):
    """Generate one cartoon image with Pollinations (free). Returns path or None."""
    prompt = f"{MASCOT}. Scene: {scene_desc}. {CARTOON_STYLE}"[:900]
    url = "https://image.pollinations.ai/prompt/" + requests.utils.quote(prompt, safe="")
    params = {"width": w, "height": h, "seed": seed, "model": "flux",
              "nologo": "true", "private": "true", "enhance": "false"}
    headers = {"Authorization": f"Bearer {POLL_TOKEN}"} if POLL_TOKEN else {}
    for attempt in range(5):
        wait = POLL_GAP - (time.time() - _last_poll[0])
        if wait > 0:
            time.sleep(wait)
        _last_poll[0] = time.time()
        try:
            r = requests.get(url, params=params, headers=headers, timeout=180)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
                dest.write_bytes(r.content)
                Image.open(dest).convert("RGB").save(dest, "JPEG", quality=92)
                return dest
            print(f"pollinations {r.status_code} (try {attempt + 1})", flush=True)
            if r.status_code == 429:
                time.sleep(20 * (attempt + 1))
        except Exception as e:
            print("pollinations error:", e, flush=True)
            time.sleep(10)
    return None


def image_segment(img: Path, audio: Path, length: float, w: int, h: int, out: Path, zoom_in=True):
    """Still cartoon image with a slow Ken Burns zoom, plus narration audio."""
    frames = max(1, int(length * 30) + 1)
    z = "min(zoom+0.0007,1.18)" if zoom_in else "if(lte(on,1),1.18,max(zoom-0.0007,1.0))"
    vf = (f"scale={w * 2}:{h * 2}:force_original_aspect_ratio=increase,crop={w * 2}:{h * 2},"
          f"zoompan=z='{z}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps=30,"
          f"setsar=1")
    run(["ffmpeg", "-y", "-loop", "1", "-i", str(img), "-i", str(audio), "-t", f"{length:.3f}",
         "-vf", vf, "-af", f"apad=pad_dur={PAD}",
         "-map", "0:v", "-map", "1:a",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-shortest", str(out)])


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {p.stderr[-800:]}")
    return p.stdout


def duration(path: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "csv=p=0", str(path)])
    return float(out.strip())


def tts(text: str, voice: str, path: Path):
    last = None
    for _ in range(3):
        try:
            asyncio.run(edge_tts.Communicate(text, voice).save(str(path)))
            if path.exists() and path.stat().st_size > 1000:
                return
        except Exception as e:  # network hiccup, retry
            last = e
            time.sleep(2)
    raise RuntimeError(f"TTS failed: {last}")


def pexels_clip(query: str, dest: Path, used: set):
    if not PEXELS_KEY:
        return None
    try:
        r = requests.get("https://api.pexels.com/videos/search",
                         headers={"Authorization": PEXELS_KEY},
                         params={"query": query, "orientation": "landscape", "per_page": 10},
                         timeout=30)
        r.raise_for_status()
        vids = [v for v in r.json().get("videos", []) if v["id"] not in used]
        random.shuffle(vids)
        for v in vids:
            files = [f for f in v["video_files"]
                     if f.get("file_type") == "video/mp4" and (f.get("width") or 0) >= 1280]
            if not files:
                continue
            f = min(files, key=lambda x: abs(x["width"] - 1920))
            with requests.get(f["link"], stream=True, timeout=120) as resp:
                resp.raise_for_status()
                with open(dest, "wb") as fh:
                    for chunk in resp.iter_content(1 << 20):
                        fh.write(chunk)
            used.add(v["id"])
            return dest
    except Exception as e:
        print("pexels clip error:", query, e)
    return None


def segment(clip, audio: Path, length: float, w: int, h: int, out: Path):
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=increase,"
          f"crop={w}:{h},fps=30,setsar=1")
    if clip:
        src = ["-stream_loop", "-1", "-i", str(clip)]
    else:  # fallback background if no stock clip found
        src = ["-f", "lavfi", "-i", f"color=c=0x0f172a:s={w}x{h}:r=30"]
    run(["ffmpeg", "-y", *src, "-i", str(audio), "-t", f"{length:.3f}",
         "-vf", vf, "-af", f"apad=pad_dur={PAD}",
         "-map", "0:v", "-map", "1:a",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-shortest", str(out)])


def concat(files, out: Path, max_seconds=None):
    lst = out.with_suffix(".txt")
    lst.write_text("".join(f"file '{f}'\n" for f in files))
    cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst)]
    if max_seconds:
        cmd += ["-t", str(max_seconds)]
    cmd += ["-c", "copy", "-movflags", "+faststart", str(out)]
    run(cmd)
    lst.unlink(missing_ok=True)


def thumbnail(text: str, query: str, out: Path, bg: Path = None):
    W, H = 1280, 720
    img = None
    if bg and bg.exists():
        img = ImageOps.fit(Image.open(bg).convert("RGB"), (W, H))
    if img is None and PEXELS_KEY:
        try:
            r = requests.get("https://api.pexels.com/v1/search",
                             headers={"Authorization": PEXELS_KEY},
                             params={"query": query, "orientation": "landscape", "per_page": 10},
                             timeout=30)
            r.raise_for_status()
            photos = r.json().get("photos", [])
            if photos:
                url = random.choice(photos)["src"]["large2x"]
                tmp = out.with_suffix(".src.jpg")
                tmp.write_bytes(requests.get(url, timeout=60).content)
                img = ImageOps.fit(Image.open(tmp).convert("RGB"), (W, H))
                tmp.unlink(missing_ok=True)
        except Exception as e:
            print("pexels photo error:", e)
    if img is None:
        img = Image.new("RGB", (W, H), (15, 23, 42))

    # dark gradient for text readability
    shade = Image.new("RGBA", (W, H))
    sd = ImageDraw.Draw(shade)
    for x in range(W):
        sd.line([(x, 0), (x, H)], fill=(0, 0, 0, int(190 * (1 - x / W) + 40)))
    img = Image.alpha_composite(img.convert("RGBA"), shade).convert("RGB")

    words = (text or "").upper().split()
    lines = [" ".join(words[i:i + 2]) for i in range(0, len(words), 2)] or [""]
    d = ImageDraw.Draw(img)
    size = 180
    while size > 50:
        font = ImageFont.truetype(FONT, size)
        boxes = [d.textbbox((0, 0), ln, font=font, stroke_width=8) for ln in lines]
        tw = max(b[2] - b[0] for b in boxes)
        th = sum(b[3] - b[1] for b in boxes) + 20 * (len(lines) - 1)
        if tw <= W - 140 and th <= H - 160:
            break
        size -= 10
    y = (H - th) // 2
    for ln, b in zip(lines, boxes):
        d.text((70, y - b[1]), ln, font=font, fill=(255, 221, 0),
               stroke_width=8, stroke_fill=(0, 0, 0))
        y += (b[3] - b[1]) + 20
    img.save(out, "JPEG", quality=88)  # YouTube limit: 2 MB


def render(req: dict, job: str, out_dir: Path):
    scenes = req.get("scenes") or []
    if not scenes:
        raise RuntimeError("no scenes")
    voice = req.get("voice") or "hi-IN-MadhurNeural"
    short_scenes = req.get("short_scenes") or [0, 2]
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path("work")
    work.mkdir(exist_ok=True)
    try:
        n = len(scenes)
        a = max(0, min(short_scenes[0] if short_scenes else 0, n - 1))
        b = max(a, min(short_scenes[1] if len(short_scenes) > 1 else a + 2, n - 1))

        base_seed = random.randint(1, 10_000_000)
        used, lengths, long_segs, short_segs = set(), [], [], []
        first_img = last_img = None
        print(f"style: {STYLE}", flush=True)
        for i, sc in enumerate(scenes):
            print(f"scene {i + 1}/{n}", flush=True)
            audio = work / f"a{i}.mp3"
            tts(sc["narration"], voice, audio)
            length = duration(audio) + PAD
            lengths.append(length)
            desc = sc.get("visual_query") or "explaining website, SEO and automation services"

            img_l = img_s = clip = None
            if STYLE == "cartoon":
                img_l = cartoon_image(desc, work / f"i{i}.jpg", 1344, 768, base_seed + i)
                if a <= i <= b:
                    img_s = cartoon_image(desc, work / f"v{i}.jpg", 768, 1344, base_seed + i)
                if img_l is None and last_img is not None:
                    print(f"scene {i + 1}: cartoon failed, reusing previous cartoon", flush=True)
                    img_l = last_img
                if img_l is not None:
                    last_img = img_l
                first_img = first_img or img_l
            if img_l is None:  # cartoon failed or stock style: fall back to Pexels clip
                clip = pexels_clip(desc, work / f"c{i}.mp4", used)

            ls = work / f"l{i}.mp4"
            if img_l:
                image_segment(img_l, audio, length, 1920, 1080, ls, zoom_in=(i % 2 == 0))
            else:
                segment(clip, audio, length, 1920, 1080, ls)
            long_segs.append(ls.resolve())
            if a <= i <= b:
                ss = work / f"s{i}.mp4"
                if img_s or img_l:
                    image_segment(img_s or img_l, audio, length, 1080, 1920, ss, zoom_in=(i % 2 == 0))
                else:
                    segment(clip, audio, length, 1080, 1920, ss)
                short_segs.append(ss.resolve())

        starts, t = [], 0.0
        for length in lengths:
            starts.append(round(t, 2))
            t += length

        concat(long_segs, out_dir / "long.mp4")
        concat(short_segs, out_dir / "short.mp4", max_seconds=59)
        thumbnail(req.get("thumbnail_text") or req.get("title", ""),
                  req.get("thumbnail_query") or "technology", out_dir / "thumb.jpg",
                  bg=first_img)

        result = {
            "job_id": job,
            "long_path": f"/{job}/long.mp4",
            "short_path": f"/{job}/short.mp4",
            "thumb_path": f"/{job}/thumb.jpg",
            "scene_starts": starts,
            "duration": round(t, 1),
        }
        (out_dir / "result.json").write_text(json.dumps(result))
        print(json.dumps(result), flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    req_path, job_id, out = sys.argv[1], sys.argv[2], sys.argv[3]
    data = json.loads(Path(req_path).read_text(encoding="utf-8"))
    if isinstance(data, str):  # payload may arrive double-encoded
        data = json.loads(data)
    render(data, job_id, Path(out))
