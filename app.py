import os
import re
import time
import uuid
import base64
import threading
import tempfile
import traceback

import secrets

import yt_dlp
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.responses import HTMLResponse, FileResponse, Response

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

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")

COOKIES_FILE = None


def _load_cookies():
    """Optional: COOKIES_B64 (base64 of a Netscape cookies.txt) or COOKIES_TXT (the text itself).
    Unset means exactly the old behaviour: no cookies, no account needed."""
    b64 = os.environ.get("COOKIES_B64") or os.environ.get("YT_COOKIES_B64") or ""
    txt = os.environ.get("COOKIES_TXT") or ""
    data = b""
    try:
        if b64.strip():
            data = base64.b64decode(b64.strip(), validate=False)
        elif txt.strip():
            data = txt.encode("utf-8")
    except Exception:
        traceback.print_exc()
        return None
    if not data:
        return None
    body = data.decode("utf-8", "ignore")
    if "Netscape HTTP Cookie File" not in body and "\t" not in body:
        print("COOKIES env var is not in Netscape cookies.txt format; ignoring it")
        return None
    path = os.path.join(TMP, "cookies.txt")
    try:
        with open(path, "wb") as f:
            f.write(data)
        os.chmod(path, 0o600)
        print(f"cookies loaded: {sum(1 for ln in body.splitlines() if ln and not ln.startswith('#'))} entries")
        return path
    except Exception:
        traceback.print_exc()
        return None


COOKIES_FILE = _load_cookies()

JOBS = {}
LOCK = threading.Lock()
ACTIVE = {"n": 0}

app = FastAPI(title="VidGrab")

APP_PASSWORD = os.environ.get("APP_PASSWORD", "").strip()


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    """Password-only HTTP Basic Auth, same scheme as reel-montage: any username, only the password is compared."""
    if not APP_PASSWORD:
        return await call_next(request)
    ok = False
    header = request.headers.get("authorization", "")
    if header.lower().startswith("basic "):
        try:
            raw = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8", "ignore")
            supplied = raw.split(":", 1)[1] if ":" in raw else ""
            ok = secrets.compare_digest(supplied, APP_PASSWORD)
        except Exception:
            ok = False
    if not ok:
        return Response(
            content="Unauthorized",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="vidgrab", charset="UTF-8"'},
        )
    return await call_next(request)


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
        "http_headers": {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
        },
        "extractor_args": {"generic": {"impersonate": ""}},
        "outtmpl": os.path.join(TMP, "%(id)s.%(ext)s"),
        "restrictfilenames": False,
    }
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        o["cookiefile"] = COOKIES_FILE
    return o


def impersonate_opts():
    """Options with full browser impersonation, for Cloudflare / bot-check pages."""
    o = base_opts()
    o["extractor_args"] = {"generic": {"impersonate": ""}}
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        o["impersonate"] = ImpersonateTarget("chrome")
    except Exception:
        o["impersonate"] = "chrome"
    return o


def build_opts(quality, hooks=None):
    o = base_opts()
    o["format"] = QUALITIES.get(quality, QUALITIES["best"])
    if hooks:
        o["progress_hooks"] = hooks
    if quality == "audio":
        o["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    return o


def is_block(msg: str) -> bool:
    m = (msg or "").lower()
    keys = ("403", "cloudflare", "anti-bot", "challenge", "captcha",
            "just a moment", "access denied", "forbidden", "bot check",
            "unable to download webpage")
    return any(k in m for k in keys)


def ar_error(msg: str) -> str:
    m = (msg or "").lower()
    if "sign in to confirm" in m or "not a bot" in m:
        return "يوتيوب مش راضي يسلّم الفيديو للسيرفر (بيطلب تسجيل دخول). جرّب لينك من موقع تاني أو لينك مباشر للفيديو."
    if "player response" in m or ("youtube" in m and "extract" in m):
        return "يوتيوب مش راضي يسلّم الفيديو للسيرفر. جرّب لينك من موقع تاني أو لينك مباشر للفيديو (.mp4)."
    if "empty media response" in m or "login required" in m or "checkpoint" in m:
        return "إنستجرام/فيسبوك محتاجين تسجيل دخول للفيديو ده. جرّب لينك عام (Public) أو موقع تاني."
    if is_block(m):
        return ("الموقع ده بيحجب السيرفر (حماية Cloudflare ضد البوت). "
                "جرّب تلصق اللينك المباشر للفيديو (اللي بيبدأ بـ .mp4 أو .m3u8) أو لينك من موقع تاني.")
    if "unsupported url" in m:
        return ("الموقع ده مش مدعوم. جرّب لينك من تيك توك أو إنستجرام أو يوتيوب أو تويتر أو فيسبوك أو بنترست، "
                "أو اللينك المباشر للفيديو.")
    if "private" in m or "not available" in m or "removed" in m or "404" in m:
        return "الفيديو مش موجود أو خاص. اتأكد من اللينك وجرب تاني."
    if "timed out" in m or "timeout" in m:
        return "التحميل خد وقت أطول من المسموح. جرب تاني أو جودة أقل."
    if "no video" in m or "no formats" in m:
        return "مفيش فيديو في اللينك ده. جرّب لينك تاني."
    if "drm" in m:
        return "الفيديو محمي بـ DRM ومش ممكن يتحمّل."
    return "حصلت مشكلة في التحميل. جرب لينك تاني."


def extract_with_fallback(url, opts, download):
    """Run yt-dlp, and if the site blocks the server, retry with browser impersonation."""
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=download), False
    except Exception as e:
        if not is_block(str(e)):
            raise
        retry = impersonate_opts()
        for k in ("format", "progress_hooks", "postprocessors"):
            if k in opts:
                retry[k] = opts[k]
        with yt_dlp.YoutubeDL(retry) as ydl:
            return ydl.extract_info(url, download=download), True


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
    try:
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

        opts = build_opts(quality, [hook])
        info, used_imp = extract_with_fallback(url, opts, True)
        job["impersonated"] = used_imp

        path = None
        rd = (info or {}).get("requested_downloads") or []
        if rd and rd[0].get("filepath"):
            path = rd[0]["filepath"]
        if not path or not os.path.exists(path):
            with yt_dlp.YoutubeDL(base_opts()) as ydl:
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
    except Exception as e:
        msg = str(e)
        traceback.print_exc()
        job["status"] = "error"
        job["error"] = ar_error(msg)
        job["raw"] = msg[:300]
    finally:
        with LOCK:
            ACTIVE["n"] = max(0, ACTIVE["n"] - 1)


@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(APP_DIR, "index.html"), "r", encoding="utf-8") as f:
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
        info, _ = extract_with_fallback(url, opts, False)
        heights = sorted({f.get("height") for f in (info.get("formats") or []) if f.get("height")}, reverse=True)
        return {
            "title": info.get("title"),
            "thumbnail": info.get("thumbnail"),
            "duration": info.get("duration"),
            "uploader": info.get("uploader"),
            "extractor": info.get("extractor_key"),
            "heights": heights[:8],
        }
    except Exception as e:
        raise HTTPException(status_code=422, detail=ar_error(str(e)))


@app.get("/api/probe")
def api_probe(url: str, clients: str = "", skip: str = ""):
    """Diagnostic: try one YouTube player-client combination and report the raw outcome."""
    opts = base_opts()
    opts["skip_download"] = True
    ea = {}
    if clients:
        ea["player_client"] = [c.strip() for c in clients.split(",") if c.strip()]
    if skip:
        ea["player_skip"] = [c.strip() for c in skip.split(",") if c.strip()]
    if ea:
        opts["extractor_args"] = {"youtube": ea}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        fmts = info.get("formats") or []
        return {
            "ok": True,
            "title": info.get("title"),
            "formats": len(fmts),
            "has_video": any(f.get("vcodec") not in (None, "none") for f in fmts),
            "extractor": info.get("extractor_key"),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)[:220]}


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
            "percent": 0.0, "speed": 0, "eta": 0, "created": time.time(),
            "stage": "downloading",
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
        "impersonated": job.get("impersonated", False),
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
