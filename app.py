import os
import re
import time
import uuid
import base64
import shutil
import threading
import tempfile
from typing import Optional

import yt_dlp
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse

APP_DIR = os.path.dirname(os.path.abspath(__file__))
TMP = os.path.join(tempfile.gettempdir(), "vidgrab")
os.makedirs(TMP, exist_ok=True)

MAX_PARALLEL = 2
JOB_TTL = 20 * 60

QUALITIES = {
    "best": "bv*[height<=1080]+ba/b[height<=1080]/b",
    "720": "bv*[height<=720]+ba/b[height<=720]/b",
    "480": "bv*[height<=480]+ba/b[height<=480]/b",
    "audio": "ba/b",
}

COOKIES_FILE = None
_raw = os.environ.get("COOKIES_B64") or os.environ.get("YT_COOKIES_B64")
if _raw:
    try:
        _p = os.path.join(TMP, "cookies.txt")
        with open(_p, "wb") as f:
            f.write(base64.b64decode(_raw))
        COOKIES_FILE = _p
    except Exception:
        COOKIES_FILE = None

JOBS = {}
LOCK = threading.Lock()
ACTIVE = {"n": 0}

app = FastAPI(title="VidGrab")


def base_opts():
    o = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "socket_timeout": 25,
        "retries": 2,
        "fragment_retries": 2,
        "concurrent_fragment_downloads": 5,
        "prefer_ffmpeg": True,
        "merge_output_format": "mp4",
        "cachedir": False,
        "outtmpl": os.path.join(TMP, "%(id)s.%(ext)s"),
        "restrictfilenames": False,
    }
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        o["cookiefile"] = COOKIES_FILE
    return o


def ar_error(msg: str) -> str:
    m = (msg or "").lower()
    if "sign in to confirm" in m or "not a bot" in m:
        return "يوتيوب رافض التحميل من السيرفر (بيطلب تسجيل دخول). جرب لينك تاني أو موقع تاني."
    if "empty media response" in m or "login required" in m or "checkpoint" in m or "rate-limit" in m:
        return "إنستجرام/فيسبوك محتاجين تسجيل دخول للفيديو ده. جرب لينك عام (Public) أو موقع تاني."
    if "unsupported url" in m:
        return "الموقع ده مش مدعوم. جرب لينك من تيك توك أو إنستجرام أو يوتيوب أو تويتر أو فيسبوك أو بنترست."
    if "private" in m or "not available" in m or "removed" in m or "404" in m:
        return "الفيديو مش موجود أو خاص. اتأكد من اللينك وجرب تاني."
    if "timed out" in m or "timeout" in m:
        return "التحميل خد وقت أطول من المسموح. جرب تاني أو جودة أقل."
    if "no video" in m or "no formats" in m:
        return "مفيش فيديو في اللينك ده."
    return "حصلت مشكلة في التحميل. جرب لينك تاني."


def purge_old():
    now = time.time()
    with LOCK:
        for jid, job in list(JOBS.items()):
            if now - job["created"] > JOB_TTL and job["status"] != "downloading":
                p = job.get("path")
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
                JOBS.pop(jid, None)


def run_job(job_id: str, url: str, quality: str):
    job = JOBS[job_id]
    finished_ok = False
    try:
        opts = base_opts()
        opts["format"] = QUALITIES.get(quality, QUALITIES["best"])

        def hook(d):
            try:
                if d.get("status") == "downloading":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    got = d.get("downloaded_bytes") or 0
                    pct = (got / total * 100) if total else 0
                    job["percent"] = round(min(pct, 99.0), 1)
                    job["speed"] = d.get("speed") or 0
                    job["eta"] = d.get("eta") or 0
                elif d.get("status") == "finished":
                    job["percent"] = 99.0
                    job["stage"] = "processing"
            except Exception:
                pass

        opts["progress_hooks"] = [hook]

        if quality == "audio":
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            path = None
            rd = (info or {}).get("requested_downloads") or []
            if rd and rd[0].get("filepath"):
                path = rd[0]["filepath"]
            if not path or not os.path.exists(path):
                base = ydl.prepare_filename(info)
                cand = base
                if quality == "audio":
                    cand = os.path.splitext(base)[0] + ".mp3"
                if os.path.exists(cand):
                    path = cand
            if not path or not os.path.exists(path):
                vid = str((info or {}).get("id") or "")
                for f in os.listdir(TMP):
                    if vid and f.startswith(vid):
                        path = os.path.join(TMP, f)
                        break
            if not path or not os.path.exists(path):
                raise RuntimeError("الملف مش اتكوّن")

        title = (info.get("title") or "video").strip()
        title = re.sub(r"[\\/:*?\"<>|]+", " ", title).strip()[:80] or "video"
        ext = os.path.splitext(path)[1] or ".mp4"
        job["path"] = path
        job["filename"] = f"{title}{ext}"
        job["size"] = os.path.getsize(path)
        job["title"] = info.get("title")
        job["percent"] = 100.0
        job["status"] = "ready"
        finished_ok = True
    except Exception as e:
        msg = str(e)
        import traceback
        traceback.print_exc()
        job["status"] = "error"
        job["error"] = ar_error(msg)
        job["raw"] = msg[:300]
    finally:
        with LOCK:
            ACTIVE["n"] = max(0, ACTIVE["n"] - 1)


@app.get("/", response_class=HTMLResponse)
def index():
    p = os.path.join(APP_DIR, "index.html")
    with open(p, "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/health")
def health():
    return {"ok": True, "busy": ACTIVE["n"], "cookies": bool(COOKIES_FILE)}


@app.get("/api/info")
def api_info(url: str):
    url = (url or "").strip()
    if not url.startswith("http"):
        raise HTTPException(status_code=400, detail="اللينك مش صح")
    try:
        opts = base_opts()
        opts["skip_download"] = True
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        heights = sorted({f.get("height") for f in (info.get("formats") or []) if f.get("height")}, reverse=True)
        return {
            "title": info.get("title"),
            "thumbnail": info.get("thumbnail"),
            "duration": info.get("duration"),
            "uploader": info.get("uploader"),
            "extractor": info.get("extractor_key"),
            "heights": heights[:8],
            "has_audio": True,
        }
    except Exception as e:
        raise HTTPException(status_code=422, detail=ar_error(str(e)))


@app.post("/api/prepare")
def api_prepare(payload: dict):
    url = (str(payload.get("url") or "")).strip()
    quality = str(payload.get("quality") or "best")
    if not url.startswith("http"):
        raise HTTPException(status_code=400, detail="اللينك مش صح")
    if quality not in QUALITIES:
        quality = "best"
    purge_old()
    with LOCK:
        if ACTIVE["n"] >= MAX_PARALLEL:
            raise HTTPException(status_code=429, detail="السيرفر مشغول في تحميلين دلوقتي. جرب بعد ثانيتين.")
        jid = uuid.uuid4().hex[:12]
        JOBS[jid] = {
            "id": jid, "url": url, "quality": quality, "status": "downloading",
            "percent": 0.0, "speed": 0, "eta": 0, "created": time.time(), "stage": "downloading",
        }
        ACTIVE["n"] += 1
    threading.Thread(target=run_job, args=(jid, url, quality), daemon=True).start()
    return {"job": jid}


@app.get("/api/progress/{job_id}")
def api_progress(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="الطلب مش موجود")
    return {
        "status": job["status"],
        "percent": job.get("percent", 0),
        "speed": job.get("speed", 0),
        "eta": job.get("eta", 0),
        "stage": job.get("stage", ""),
        "error": job.get("error"),
        "title": job.get("title"),
        "size": job.get("size"),
        "raw": job.get("raw"),
    }


@app.get("/api/file/{job_id}")
def api_file(job_id: str, background: BackgroundTasks):
    job = JOBS.get(job_id)
    if not job or job["status"] != "ready":
        raise HTTPException(status_code=404, detail="الملف مش جاهز")
    path = job["path"]
    if not os.path.exists(path):
        raise HTTPException(status_code=410, detail="الملف اتمسح، جرب تاني")

    def cleanup():
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass
        JOBS.pop(job_id, None)

    background.add_task(cleanup)
    mt = "audio/mpeg" if job["filename"].lower().endswith(".mp3") else "video/mp4"
    return FileResponse(path, media_type=mt, filename=job["filename"])
