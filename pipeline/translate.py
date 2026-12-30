"""
فهّمني — الجزء اللي يشتغل على GitHub Actions
- يسحب الفيديو من أي موقع (yt-dlp يدعم آلاف المواقع)، ويوتيوب صوت بس
- يفرّغ الكلام لنص (Groq Whisper — مجاني) قطعة قطعة
- يترجمه نجدي (Gemini — مجاني، و Groq احتياط)
- يرسل الترجمة لـ Cloudflare أول بأول، والفيديو (لغير يوتيوب) يترفع قطع HLS
  عشان التشغيل يبدأ قبل ما يخلص كامل، حتى لو الفيديو ساعات.

الطويل: لو وصلنا حد الخدمة المجانية بالدقيقة ننتظر ونكمل بدل ما نوقف،
ولو خلص حد موديل باليوم ننتقل لموديل مجاني ثاني.
"""
import difflib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

# ───────────────────────── الإعدادات ─────────────────────────
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip()          # فاضي = يختار تلقائياً
YT_COOKIES = os.environ.get("YT_COOKIES", "")
MAX_MINUTES = int(os.environ.get("MAX_MINUTES", "").strip() or "300")

JOB_ID = os.environ.get("JOB_ID", "").strip()
VIDEO_ID = os.environ.get("VIDEO_ID", "").strip()
CALLBACK = os.environ.get("CALLBACK", "").strip().rstrip("/")
INGEST_SECRET = os.environ.get("INGEST_SECRET", "").strip()
MEDIA_URL = os.environ.get("MEDIA_URL", "").strip()   # رابط أي موقع غير يوتيوب
SOURCE = os.environ.get("SOURCE", "auto").strip() or "auto"   # لغة الفيديو (تلقائي أو محددة)
LANGS = {"auto": None, "en": "en", "de": "de", "fr": "fr", "es": "es", "it": "it", "tr": "tr", "ko": "ko", "ja": "ja", "hi": "hi"}
LANG_NAMES = {"en": "الإنجليزية", "de": "الألمانية", "fr": "الفرنسية", "es": "الإسبانية", "it": "الإيطالية", "tr": "التركية",
              "ko": "الكورية", "ja": "اليابانية", "hi": "الهندية"}
# لغة الفيديو تتثبت مرة وحدة: Whisper لو تُرك يخمّن كل قطعة ممكن يغلط ويطلع الكلام بلغة ثانية (ترجمة فوق ترجمة)
_lang = {"code": LANGS.get(SOURCE), "how": "اختيارك" if LANGS.get(SOURCE) else ""}
WHISPER_NAMES = {"english": "en", "german": "de", "french": "fr", "spanish": "es", "italian": "it", "turkish": "tr",
                 "korean": "ko", "japanese": "ja", "hindi": "hi", "portuguese": "pt", "russian": "ru", "arabic": "ar",
                 "dutch": "nl", "chinese": "zh", "persian": "fa", "urdu": "ur", "indonesian": "id", "polish": "pl",
                 "swedish": "sv", "greek": "el", "hebrew": "he", "thai": "th", "vietnamese": "vi", "ukrainian": "uk"}


def pin_language(code, how):
    code = (code or "").strip().lower()
    code = WHISPER_NAMES.get(code, code.split("-")[0].split("_")[0])
    if _lang["code"] or not re.fullmatch(r"[a-z]{2}", code):
        return
    _lang.update(code=code, how=how)
    print(f"✓ لغة الفيديو: {code} ({how})")

# جمل يخترعها Whisper على الصمت والموسيقى (ما أحد قالها)
HALLUCINATIONS = re.compile(r"^(thanks? (you )?for watching|thank you\.?|please subscribe|subscribe to (my|the|our) channel|like and subscribe|"
                            r"see you (in the )?next (time|video)|bye\.?|you|\.+|♪+|music|\[music\]|\(music\)|subtitles? by.*|"
                            r"amara\.org.*|transcri(bed|ption) by.*|untertitel.*|sous-titr.*|merci d.avoir regard.*|vielen dank fürs zuschauen.*)$", re.I)

T0 = time.time()
UA = "fahhimni/2.0 (+https://github.com/asmailansary/movie-translator)"

FIRST_CHUNK = 120            # أول قطعة دقيقتين بس: الترجمة تبدأ بسرعة
SECOND_CHUNK = 300           # الثانية ٥ دقايق
CHUNK_SECONDS = 600          # الباقي كل قطعة ١٠ دقايق
TRANSLATE_BATCH = 40         # عدد الجمل في كل طلب ترجمة (أصغر = أسرع وصول)
TRANSLATE_WORKERS = 4
HLS_SECONDS = 10             # طول كل قطعة فيديو

WHISPER_MODELS = ["whisper-large-v3", "whisper-large-v3-turbo"]   # كل واحد له حد مجاني مستقل
GROQ_LLMS = ["openai/gpt-oss-120b", "moonshotai/kimi-k2-instruct", "llama-3.3-70b-versatile"]

NAJDI = json.loads((Path(__file__).resolve().parent / "najdi.json").read_text(encoding="utf-8"))

FUSHA_MARKERS = ["نحن", "سوف", "لن", "لم", "ليس", "ليست", "لست", "لسنا", "ماذا", "لماذا", "هكذا", "الان", "جدا", "ذلك", "تلك",
                 "هؤلاء", "اولئك", "الذي", "التي", "الذين", "ايضا", "حسنا", "انني", "لكنني", "ينبغي", "هل"]
_TASHKEEL = re.compile(r"[\u064B-\u0652\u0640]")
_SPLIT = re.compile(r"[^\u0621-\u064A\u06A4\u06AF\u0686]+")
_SA = re.compile(r"^سا[\u0621-\u064A]{2,}")
_SA_OK = re.compile(r"^(ساع|سال|سام|ساك|ساب|سار|سافر|ساعد)")


def _norm(t):
    t = _TASHKEEL.sub("", str(t or ""))
    return t.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ى", "ي")


def leaks(text):
    """كلمات فصحى أو من لهجة ثانية طلعت في سطر مترجم"""
    ws = [w for w in _SPLIT.split(_norm(text)) if w]
    st = set(ws)
    out = [m for m in FUSHA_MARKERS if _norm(m) in st]
    for w in ws:
        if _SA.match(w) and len(w) > 3 and not _SA_OK.match(w):
            out.append(w)
            break
    st2 = st | {re.sub(r"^(?:وال|هال|ال|و|ب|ل|ف)", "", w) for w in ws}   # «هالبتاع» = «بتاع»
    out += [a for a in NAJDI.get("avoid", []) if _norm(a) in st2]
    return list(dict.fromkeys(out))


class UserError(Exception):
    pass


class RateLimited(Exception):
    """الخدمة قالت انتظر. daily=True يعني خلص حد اليوم لهالموديل."""

    def __init__(self, wait, daily, detail=""):
        super().__init__(detail[:300])
        self.wait, self.daily = wait, daily


# ───────────────────────── الاتصال ─────────────────────────
def _parse_wait(text, headers):
    try:
        ra = float(headers.get("retry-after") or 0)
    except (TypeError, ValueError):
        ra = 0
    m = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', text)
    if m:
        ra = max(ra, float(m.group(1)))
    m = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?", text)
    if m and any(m.groups()):
        h, mi, s = (float(x) if x else 0 for x in m.groups())
        ra = max(ra, h * 3600 + mi * 60 + s)
    return ra or 20


def post(url, headers, body: bytes, timeout=300, service="", tries=4):
    """طلب مع إعادة للأخطاء المؤقتة. 429 يرجع RateLimited عشان اللي ينادي يقرر."""
    last = None
    for attempt in range(tries):
        req = urllib.request.Request(url, data=body, headers={"User-Agent": UA, **headers}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "ignore")
            last = f"HTTP {e.code}: {text[:300]}"
            if e.code in (401, 403):
                print(f"::warning::{service} HTTP {e.code}: {text[:250]}")
                raise UserError(f"فيه مشكلة في إعدادات الأداة 🛠️ (مفتاح {service or 'خدمة'})")
            if e.code == 429:
                daily = bool(re.search(r"PerDay|per day|\(RPD\)|\(TPD\)|\(ASD\)|daily", text, re.I))
                raise RateLimited(_parse_wait(text, e.headers), daily, f"{service}: {text}")
            if e.code in (500, 502, 503, 504, 529):
                if attempt + 1 < tries:
                    time.sleep(2 * (attempt + 1))
                continue
            if e.code in (400, 404) and re.search(r"model.{0,80}(not found|decommission|does not exist|not supported|no longer available)", text, re.I):
                raise RateLimited(99999, True, f"{service} model gone: {text}")
            raise RuntimeError(last)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = str(e)
            if tries <= 2 and "timed out" in last:   # الترجمة: موديل بطيء؟ نروح للي بعده بدل ما ننتظره مرة ثانية
                break
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"فشل الاتصال: {last}")


# ───────────────────────── إرسال التقدم لـ Cloudflare ─────────────────────────
_report_lock = threading.Lock()   # تحديث واحد بالمرة عشان ما يضيع شي
_last_report = {"t": time.time()}


def report(**payload):
    if "append" in payload or payload.get("media_ready"):
        print(f"⏱ {time.time() - T0:.0f}s:", payload.get("stage") or ("media_ready" if payload.get("media_ready") else ""))
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with _report_lock:
        for attempt in range(5):
            req = urllib.request.Request(
                f"{CALLBACK}/api/ingest/{JOB_ID}", data=body, method="POST",
                headers={"Content-Type": "application/json", "X-Ingest-Secret": INGEST_SECRET, "User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    r.read()
                    _last_report["t"] = time.time()
                    return
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 404):
                    raise RuntimeError(f"Cloudflare رفض التحديث (HTTP {e.code})")
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                pass
            time.sleep(3 * (attempt + 1))
    raise RuntimeError("ما قدرت أوصل لـ Cloudflare.")


def heartbeat(stop: threading.Event):
    """لو انتظرنا حد الخدمة المجانية، نطمّن Cloudflare إن الشغل ماشي (عشان ما يحسبه واقف)."""
    while not stop.wait(60):
        if time.time() - _last_report["t"] > 240:
            try:
                report(alive=1)
            except Exception:  # noqa: BLE001
                pass


def put_file(path_url, data: bytes, ctype):
    for attempt in range(5):
        req = urllib.request.Request(f"{CALLBACK}{path_url}", data=data, method="PUT",
                                     headers={"X-Ingest-Secret": INGEST_SECRET, "User-Agent": UA, "Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                r.read()
                return
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404, 413):
                raise RuntimeError(f"رفع {path_url} انرفض HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"ما قدرت أرفع {path_url}")


# ───────────────────────── 1) التحميل ─────────────────────────
_ROUTE = {"proxy": None}


def ydl_download(url, workdir: Path, stem, fmt, download=True):
    """يسحب من أي موقع. يجرب عن طريق WARP وبعدها مباشرة، ومشغّلات يوتيوب البديلة."""
    import yt_dlp

    opts = {
        "format": fmt, "merge_output_format": "mp4", "outtmpl": str(workdir / f"{stem}.%(ext)s"),
        "quiet": True, "noprogress": True, "no_warnings": True, "noplaylist": True, "retries": 3, "fragment_retries": 5,
        "extractor_retries": 1, "socket_timeout": 25, "concurrent_fragment_downloads": 8,
    }
    if YT_COOKIES.strip():
        cf = workdir / "cookies.txt"
        cf.write_text(YT_COOKIES)
        opts["cookiefile"] = str(cf)
    # مباشرة أول (أسرع)، وبعدها عن طريق WARP لو الموقع منعنا
    is_yt = "youtube.com" in url or "youtu.be" in url
    warp = os.environ.get("YTDLP_PROXY", "").strip()
    # يوتيوب يمنع عناوين GitHub دايماً تقريباً → WARP أول؛ باقي المواقع مباشرة أول (أسرع)
    order = [warp, ""] if is_yt else ["", warp]
    routes = [_ROUTE["proxy"]] if _ROUTE["proxy"] is not None else list(dict.fromkeys(order))
    # "generic" = لو قارئ الموقع الخاص فشل، نقرا الصفحة نفسها ونطلع الفيديو منها
    clients = [None, ["tv", "web_embedded"], ["mweb", "web_safari"]] if is_yt else [None, "generic"]
    last = None
    for client in clients:
        for proxy in routes:
            o = dict(opts)
            if proxy:
                if not wait_warp():
                    continue
                o["proxy"] = proxy
            if client == "generic":
                o["force_generic_extractor"] = True
            elif client:
                o["extractor_args"] = {"youtube": {"player_client": client}}
            try:
                with yt_dlp.YoutubeDL(o) as ydl:
                    info = ydl.extract_info(url, download=False)
                    if info.get("_type") == "playlist" and info.get("entries"):
                        info = next(e for e in info["entries"] if e)
                    if info.get("is_live"):
                        raise UserError("هذا بث مباشر 📡 حط رابط فيديو مسجّل")
                    dur = info.get("duration") or 0
                    if dur and dur > MAX_MINUTES * 60:
                        raise UserError(f"الفيديو طويل مرة 😅 أطول من {MAX_MINUTES // 60} ساعات")
                    if not download:
                        if not info.get("url") and not info.get("requested_formats"):
                            raise RuntimeError("ما فيه رابط مباشر")
                        info["_proxy"] = proxy
                        return None, info
                    ydl.process_ie_result(info, download=True)
                _ROUTE["proxy"] = proxy
                print("✓", stem, "عن طريق WARP" if proxy else "مباشرة", client or "", f"{time.time() - T0:.0f}s")
                files = [p for p in workdir.glob(f"{stem}.*") if p.suffix not in (".part", ".ytdl", ".txt")]
                if not files:
                    raise RuntimeError("ما نزل ملف")
                return max(files, key=lambda p: p.stat().st_size), info
            except UserError:
                raise
            except Exception as e:  # noqa: BLE001
                msg = str(e).replace("\n", " ")[:300]
                print(f"::warning::download {stem} {'warp' if proxy else 'direct'}/{client if isinstance(client, str) else (client or [''])[0]}: {msg}")
                last = e
                for p in workdir.glob(f"{stem}.*"):
                    p.unlink(missing_ok=True)
    raise last


_WARP_NOTE = {"said": False}


def wait_warp(limit=100):
    """ننتظر WARP (يشتغل بالخلفية) لين يجهز، ونوقف على طول لو فشل."""
    t = time.time()
    while time.time() - t < limit:
        if os.path.exists("/tmp/warp_ok"):
            return True
        if os.path.exists("/tmp/warp_failed"):
            break
        time.sleep(1)
    if not _WARP_NOTE["said"]:
        _WARP_NOTE["said"] = True
        try:
            log = Path("/tmp/warp_setup.log").read_text()[-600:].replace("\n", " | ")
        except OSError:
            log = ""
        print(f"::warning::WARP ما جهز: {log}")
    return False


def to_audio(src: Path, out: Path, start=None, length=None):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(src)]
    if length:
        cmd += ["-t", str(length)]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(out)]
    return subprocess.run(cmd).returncode == 0 and out.exists() and out.stat().st_size > 1000


def stream_info(path: Path, sel, entries):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", sel, "-show_entries", entries, "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    return r.stdout.strip().split("\n")[0].strip()


def duration_of(path: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        return 0.0


def stream_first_chunk(info, workdir: Path):
    """أول دقيقتين نسحبها مباشرة من رابط الصوت بدون ما ننتظر الملف كامل (أسرع بداية)."""
    f = info
    if not f.get("url"):
        fs = info.get("requested_formats") or []
        f = next((x for x in fs if x.get("acodec") not in (None, "none")), fs[0] if fs else {})
    url = f.get("url")
    if not url or not url.startswith("http"):
        return None
    headers = dict(f.get("http_headers") or info.get("http_headers") or {})
    out = workdir / "c000.mp3"
    src = url
    if info.get("_proxy"):
        # ffmpeg ما يعرف يمر من WARP، فنسحب أول جزء من الملف بنفسنا ونفكه
        if (f.get("protocol") or "https") not in ("https", "http") or f.get("vcodec") not in (None, "none"):
            return None
        import requests
        abr = f.get("abr") or f.get("tbr") or 160
        nbytes = int(abr * 125 * (FIRST_CHUNK + 25)) + 200_000
        px = info["_proxy"].replace("socks5://", "socks5h://")
        try:
            with requests.get(url, headers={**headers, "Range": f"bytes=0-{nbytes}"}, proxies={"http": px, "https": px},
                              timeout=60, stream=True) as r:
                if r.status_code not in (200, 206):
                    print(f"::warning::أول جزء عن طريق WARP: HTTP {r.status_code}")
                    return None
                part = workdir / f"c000.part.{f.get('ext') or 'bin'}"
                with open(part, "wb") as fh:
                    got = 0
                    for b in r.iter_content(256 * 1024):
                        fh.write(b)
                        got += len(b)
                        if got > nbytes:
                            break
            src, headers = str(part), {}
        except Exception as e:  # noqa: BLE001
            print(f"::warning::أول جزء عن طريق WARP ما نزل: {str(e)[:200]}")
            return None
    hdrs = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if src.startswith("http"):
        cmd += ["-rw_timeout", "20000000"]
    if hdrs:
        cmd += ["-headers", hdrs]
    cmd += ["-i", src, "-t", str(FIRST_CHUNK), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(out)]
    try:
        r = subprocess.run(cmd, timeout=120)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0 or not out.exists() or out.stat().st_size < 1000:
        print(f"::warning::أول جزء ما انفك (ffmpeg {r.returncode}) {f.get('format_id')}")
        return None
    d = duration_of(out)
    print(f"✓ أول دقيقتين مباشرة ({d:.0f}s) بعد {time.time() - T0:.0f}s")
    return (out, 0.0, d) if d > 1 else None


def make_chunks(audio: Path, workdir: Path, out_q: queue.Queue, start=0.0):
    """أول دقيقتين على طول (لو ما جت مباشرة)، وبعدها قطع ١٠ دقايق."""
    total = duration_of(audio)
    if start < 1:
        first = workdir / "c000.mp3"
        if not to_audio(audio, first, length=FIRST_CHUNK):
            raise UserError("ما قدرنا نقرا صوت الفيديو 😕")
        d0 = duration_of(first)
        out_q.put((first, 0.0, d0))
        if d0 < FIRST_CHUNK - 1:
            return
        start = float(FIRST_CHUNK)
    n = 1
    while total == 0 or start < total - 0.5:
        p = workdir / f"c{n:03d}.mp3"
        size = SECOND_CHUNK if n == 1 else CHUNK_SECONDS   # الثانية أقصر عشان ما يوقف المشاهد
        if not to_audio(audio, p, start=start, length=size):
            break
        d = duration_of(p)
        if d < 0.5:
            break
        out_q.put((p, start, start + d))
        start += d
        n += 1
        if d < size - 1:
            break


# ───────────────────────── 2) الفيديو لغير يوتيوب (HLS) ─────────────────────────
def hls_worker(video: Path, workdir: Path, state: dict):
    """يقطّع الفيديو قطع HLS ويرفعها أول بأول، فالتشغيل يبدأ قبل ما يخلص."""
    out = workdir / "hls"
    out.mkdir()
    v = stream_info(video, "v:0", "stream=codec_name,height")
    a = stream_info(video, "a:0", "stream=codec_name")
    vname, _, h = v.partition(",")
    copy_v = vname == "h264" and (not h.isdigit() or int(h) <= 720)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(video), "-map", "0:v:0", "-map", "0:a:0?"]
    cmd += ["-c:v", "copy"] if copy_v else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "27",
                                            "-vf", "scale=-2:'min(480,ih)'", "-g", "48", "-sc_threshold", "0", "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "copy"] if a == "aac" else ["-c:a", "aac", "-b:a", "96k", "-ac", "2"]
    cmd += ["-f", "hls", "-hls_time", str(HLS_SECONDS), "-hls_playlist_type", "event",
            "-hls_segment_filename", str(out / "seg%05d.ts"), str(out / "index.m3u8")]
    print("HLS:", "نسخ مباشر" if copy_v else "تحويل", v, a)
    proc = subprocess.Popen(cmd)
    sent, last_pl = set(), ""
    pool = ThreadPoolExecutor(4)

    def upload_ready(final):
        nonlocal last_pl
        pl_path = out / "index.m3u8"
        if not pl_path.exists():
            return
        pl = pl_path.read_text()
        segs = re.findall(r"^(seg\d{5}\.ts)$", pl, re.M)
        new = [s for s in segs if s not in sent]
        list(pool.map(lambda s: put_file(f"/api/hls/{JOB_ID}/{s}", (out / s).read_bytes(), "video/mp2t"), new))
        sent.update(new)
        if pl != last_pl and segs:
            # يبدأ من أول الفيديو حتى لو للحين يترفع
            body = pl.replace("#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-PLAYLIST-TYPE:EVENT\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES", 1)
            put_file(f"/api/hls/{JOB_ID}/index.m3u8", body.encode(), "application/vnd.apple.mpegurl")
            last_pl = pl
            if not state.get("ready") and (len(segs) >= 3 or final):
                state["ready"] = True
                report(media_ready=True)

    try:
        while proc.poll() is None:
            time.sleep(3)
            upload_ready(False)
        if proc.returncode != 0:
            raise RuntimeError("ffmpeg HLS فشل")
        upload_ready(True)
        thumb = workdir / "thumb.jpg"
        d = duration_of(video)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(min(60, d * 0.1)), "-i", str(video),
                        "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", str(thumb)])
        if thumb.exists():
            put_file(f"/api/hls/{JOB_ID}/thumb.jpg", thumb.read_bytes(), "image/jpeg")
        size = sum(p.stat().st_size for p in out.glob("*.ts"))
        report(media_done=True, media_bytes=size, thumb=thumb.exists())
        print(f"✓ الفيديو انرفع: {len(sent)} قطعة، {size / 1e6:.0f} ميقا")
    except Exception as e:  # noqa: BLE001
        state["error"] = e
        print("::warning::HLS", str(e)[:300])
    finally:
        pool.shutdown()


# ───────────────────────── 3) التفريغ (Groq Whisper) ─────────────────────────
_whisper = {"dead": set()}


def transcribe_chunk(path: Path, offset: float):
    """يفرّغ قطعة. لو خلص حد موديل ينتقل للثاني، ولو الاثنين وصلوا الحد ينتظر ويكمل."""
    waited = 0
    while True:
        models = [m for m in WHISPER_MODELS if m not in _whisper["dead"]]
        if not models:
            raise UserError("خلص حد تحويل الكلام المجاني لليوم 😅 جرّب بكرة، واللي انترجم محفوظ")
        waits = []
        for model in models:
            try:
                if not _lang["code"] and offset > 1:   # أول قطعة نخليها سريعة
                    detect_language(path, model)
                data = _whisper_call(path, model, _lang["code"])
                if not _lang["code"] and len((data.get("text") or "").split()) >= 25:
                    pin_language(data.get("language"), "من الكلام")
                return [{"start": round(offset + l["start"], 2), "end": round(offset + l["end"], 2), "src": l["src"]}
                        for l in build_lines(data.get("segments") or [], data.get("words") or [])]
            except RateLimited as e:
                print(f"::warning::{model} limit wait={e.wait:.0f}s daily={e.daily}")
                if e.daily and e.wait > 1800:
                    _whisper["dead"].add(model)
                else:
                    waits.append(e.wait)
        if waits:
            w = min(max(min(waits), 5), 900)
            waited += w
            if waited > 3 * 3600:
                raise UserError("الخدمة المجانية زحمة مرة الحين 😕 جرّب بعد شوي")
            if w > 60:
                report(stage=f"وصلنا حد الخدمة المجانية، نكمل بعد {int(w // 60) + 1} دقايق ⏳")
            time.sleep(w)


def detect_language(path: Path, model):
    """عيّنة دقيقة من نص القطعة (فيها كلام غالباً) نعرف منها لغة الفيديو."""
    total = duration_of(path)
    if total < 90:
        return
    sample = path.with_name(path.stem + "_lang.mp3")
    if not to_audio(path, sample, start=max(0.0, total / 2 - 30), length=60):
        return
    try:
        data = _whisper_call(sample, model)
        if len((data.get("text") or "").split()) >= 15:
            pin_language(data.get("language"), "من عيّنة")
    finally:
        sample.unlink(missing_ok=True)


def _whisper_call(path: Path, model, language=None):
    boundary = "----mt" + uuid.uuid4().hex
    fields = [("model", model), ("response_format", "verbose_json"), ("temperature", "0"),
              ("timestamp_granularities[]", "segment"), ("timestamp_granularities[]", "word")]
    if language:
        fields.append(("language", language))
    # Whisper يشيل الأصوات (آه، أوه، ضحك) إلا لو شاف مثلها بالبرومبت (بس لما اللغة معروفة، عشان ما يميل للإنجليزي)
    if language:
        fields.append(("prompt", WHISPER_PROMPT))
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields]
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
                 f"Content-Type: audio/mpeg\r\n\r\n".encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return post("https://api.groq.com/openai/v1/audio/transcriptions",
                {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": f"multipart/form-data; boundary={boundary}"},
                b"".join(parts), service="Groq")


WHISPER_PROMPT = "Umm, ahh... oh! Mm-hmm. Ahh, ahh. Ugh. Haha. Oh my God. Hmm, yeah... Ow! Ahhh!"
SOUND_ONLY = re.compile(r"^[\s,.!?…*\[\]()-]*((u+h*m+|a+h+|o+h+|m+h*m*|h+m+|u+g+h+|ha(ha)+h?|he(he)+|ow+|ouch|wow|oops|shh+|ahem|whoa|yeah|yes|oh my god|"
                        r"\w+ing|laughs?|sighs?|moans?|groans?|gasps?|screams?|grunts?|giggles?|chuckles?|cries|sobs?|panting)[\s,.!?…*\[\]()-]*)+$", re.I)
MAX_LINE_SECONDS = 6.0
MAX_LINE_CHARS = 90
PAUSE_BREAK = 0.9
MIN_SHOW = 0.8


def _normw(t):
    return re.sub(r"[^\w]+", "", t.lower())


def _split_text(text, s0, s1):
    """نص المقطع صح بس ما معنا توقيت كلماته: نقسمه عند علامات الوقف والوقت على قد طول كل جزء."""
    parts = [p.strip() for p in re.split(r"(?<=[.?!…;:,])\s+", text) if p.strip()]
    merged = []
    for p in parts:   # نجمع القطع الصغيرة لين يصير السطر معقول
        if merged and len(merged[-1]) + len(p) + 1 <= MAX_LINE_CHARS and not merged[-1][-1:] in ".?!…":
            merged[-1] += " " + p
        else:
            merged.append(p)
    final = []
    for p in merged:   # جزء طويل بدون علامات: نقسمه عند أقرب مسافة للنص
        while len(p) > MAX_LINE_CHARS:
            cut = p.rfind(" ", 0, len(p) // 2 + 15)
            if cut < 10:
                break
            final.append(p[:cut])
            p = p[cut + 1:]
        final.append(p)
    merged = final
    total = sum(len(p) for p in merged) or 1
    out, t = [], s0
    for p in merged:
        d = (s1 - s0) * len(p) / total
        out.append({"start": round(t, 2), "end": round(t + d, 2), "src": p})
        t += d
    return out


def build_lines(segments, words):
    """سطور الترجمة: النص من Whisper نفسه (ترتيبه مضمون)، وتوقيت الكلمات بس لتقطيع السطور الطويلة."""
    ws = []
    for w in words:   # بالترتيب اللي جا فيه، بدون فرز (الفرز يلخبط الكلام لو تداخلت الأوقات)
        t = str(w.get("word", "")).strip()
        if not t or "start" not in w or "end" not in w:
            continue
        x = {"w": t, "s": float(w["start"]), "e": float(w["end"])}
        if ws and ws[-1]["w"] == t and abs(ws[-1]["s"] - x["s"]) < 0.06:
            continue   # كلمة مكررة
        ws.append(x)
    lines, wi = [], 0
    for seg in segments:
        text = (seg.get("text") or "").strip()
        nsp, alp, cr = float(seg.get("no_speech_prob") or 0), float(seg.get("avg_logprob") or 0), float(seg.get("compression_ratio") or 0)
        sound = bool(SOUND_ONLY.match(text)) and nsp < 0.97   # آه، أوه، ضحك… نخليها حتى لو Whisper شاكّ إنها كلام
        junk = (not sound and (nsp > 0.85 or (nsp > 0.5 and alp < -0.7) or alp < -1.25) or cr > 2.6
                or HALLUCINATIONS.match(re.sub(r"[\s!.,…]+$", "", text).strip())
                or re.search(r"©|www\.|\.com\b|subtitle|caption|^[♪¶\s]+$", text, re.I))
        s0, s1 = float(seg["start"]), float(seg["end"])
        sw = []
        while wi < len(ws) and (ws[wi]["s"] + ws[wi]["e"]) / 2 <= s1 + 0.05:
            if (ws[wi]["s"] + ws[wi]["e"]) / 2 >= s0 - 0.3:
                sw.append(ws[wi])
            wi += 1
        if not text or junk:   # صمت أو موسيقى أو كلام مخترع: ما نعرضه
            continue
        # نستخدم الكلمات بس لو هي نفس نص المقطع بالضبط تقريباً
        if sw:   # وقت الكلام الفعلي: من أول كلمة لآخر كلمة، بدون الصمت اللي Whisper يحطه بالأطراف
            s0, s1 = max(s0, sw[0]["s"] - 0.05), min(s1, max(x["e"] for x in sw) + 0.15)
        if sw and difflib.SequenceMatcher(None, _normw(" ".join(x["w"] for x in sw)), _normw(text)).ratio() < 0.92:
            sw = []
        if not sw:
            if len(text) <= MAX_LINE_CHARS and s1 - s0 <= MAX_LINE_SECONDS * 1.5:
                lines.append({"start": s0, "end": s1, "src": text})
            else:
                lines.extend(_split_text(text, s0, s1))
            continue
        cur = []
        for w in sw:
            if cur:
                dur = w["e"] - cur[0]["s"]
                chars = sum(len(x["w"]) + 1 for x in cur) + len(w["w"])
                gap = w["s"] - cur[-1]["e"]
                ends = cur[-1]["w"][-1:] in ".?!…" and len(cur) >= 2
                if gap > PAUSE_BREAK or ends:
                    lines.append(_line(cur))
                    cur = []
                elif dur > MAX_LINE_SECONDS or chars > MAX_LINE_CHARS:
                    # السطر طويل: نقطعه عند آخر فاصلة أو نقطة عشان الجملة ما تنقسم بالنص
                    k = max((i for i in range(1, len(cur)) if cur[i - 1]["w"][-1:] in ",.?!;:…"), default=0)
                    if k and k >= len(cur) // 3:
                        lines.append(_line(cur[:k]))
                        cur = cur[k:]
                    else:
                        lines.append(_line(cur))
                        cur = []
            cur.append(w)
        if cur:
            lines.append(_line(cur))
    lines.sort(key=lambda l: l["start"])
    lines = _tidy(lines)
    for i, l in enumerate(lines):
        nxt = lines[i + 1]["start"] if i + 1 < len(lines) else l["end"] + 5
        if l["end"] - l["start"] < MIN_SHOW:
            l["end"] = min(l["start"] + MIN_SHOW, nxt - 0.05)
        l["end"] = max(l["end"], l["start"] + 0.3)
    return lines


def _tidy(lines):
    """نشيل التكرار (Whisper أحياناً يعيد أول أو آخر الجملة) ونلزق الكلمة اليتيمة بالسطر اللي بعدها."""
    out = []
    for l in lines:
        if out and l["start"] - out[-1]["end"] < 1.0:
            a, b = _normw(out[-1]["src"]), _normw(l["src"])
            if a and b and (b.startswith(a) or b.endswith(a)):
                l = {**l, "start": min(l["start"], out[-1]["start"])}
                out.pop()
            elif a and b and (a.startswith(b) or a.endswith(b)):
                out[-1]["end"] = max(out[-1]["end"], l["end"])
                continue
        if out and l["start"] - out[-1]["end"] < 1.0:   # كلمة مكررة على الحد بين سطرين
            pw, nw = out[-1]["src"].split(), l["src"].split()
            if len(nw) > 1 and pw and _normw(pw[-1]) and _normw(pw[-1]) == _normw(nw[0]):
                l = {**l, "src": " ".join(nw[1:])}
        out.append(l)
    res = []
    i = 0
    while i < len(out):
        l = out[i]
        nxt = out[i + 1] if i + 1 < len(out) else None
        if (nxt and len(l["src"].split()) <= 2 and l["src"][-1:] not in ".?!…" and nxt["start"] - l["end"] < 1.2
                and len(l["src"]) + len(nxt["src"]) < MAX_LINE_CHARS + 25):
            out[i + 1] = {**nxt, "start": l["start"], "src": l["src"] + " " + nxt["src"]}
        else:
            res.append(l)
        i += 1
    return res


def _line(ws):
    text = re.sub(r"\s+([,.?!…:;])", r"\1", " ".join(x["w"] for x in ws))
    return {"start": ws[0]["s"], "end": ws[-1]["e"] + 0.15, "src": text}


# ───────────────────────── 4) الترجمة النجدية ─────────────────────────
def build_system_prompt(title):
    d = NAJDI
    lines = [
        "أنت مترجم ترجمة أفلام (Subtitles) محترف، وابن نجد نفسه، تترجم من أي لغة للهجة النجدية.",
        "المطلوب: اللهجة النجدية ١٠٠٪، كأن اللي يتكلم واحد من أهل الرياض.",
        f"مين يتكلم: {d['who']}",
        "هذا حوار فيديو (فلم أو مسلسل أو مقطع)." + (f" لغة الكلام الأصلية: {LANG_NAMES[SOURCE]}." if SOURCE in LANG_NAMES else ""),
        f"العنوان: {title or 'غير معروف'}",
        "", "قاموس اللهجة:", *[f"- بدل «{a}» قل: {b}" for a, b in d["words"]],
        "", "قواعد اللهجة:", *["- " + g for g in d["grammar"]],
        "", "ممنوع نهائياً:",
        "- أي كلمة فصحى مثل: سوف، سـ قبل الفعل، لن، لم، ليس، ماذا، لماذا، هكذا، الآن، جداً، ذلك، تلك، هؤلاء، الذي، التي، أيضاً، حسناً، ينبغي، هل.",
        "- الإعراب والتنوين والمثنى الفصيح.",
    ]
    if d.get("avoid"):
        lines.append(f"- كلمات لهجات ثانية ما تنقال في نجد: {'، '.join(d['avoid'])}.")
    lines += ["", "أمثلة (إنجليزي ← الترجمة الصحيحة):", *[f"- {en} ← {ar}" for en, ar in d["examples"]]]
    lines += ["", "الدقة والأمانة (أهم شي):",
              "- ترجمة دقيقة جداً: كل معلومة وكل تفصيل في الجملة الأصلية لازم يوصل، بدون حذف وبدون إضافة من عندك.",
              "- ممنوع تخترع أو تخمّن: ترجم بس اللي مكتوب في الجملة. لا تكمّل جملة ناقصة من عندك، ولا تضيف شرح أو كلام ما انقال.",
              "- إذا الجملة الأصلية مقطوعة أو غير مفهومة أو شكلها غلط تفريغ (كلام ما له علاقة بالسياق مثل «شكراً للمشاهدة» وسط فلم)، رجّع لها نص فاضي \"\".",
              "- ترجم المعنى والإحساس بالضبط مثل ما يقصده المتكلم، مو كلمة بكلمة.",
              "- كل جملة لازم تنترجم مهما كان محتواها: الشتائم والكلام البذيء والجنسي والعنيف ترجمها بنفس قوتها بأقرب مقابل نجدي يقوله الشباب فعلاً.",
              "- الشتيمة الصريحة تنترجم بشتيمة نجدية صريحة بنفس المستوى بالضبط، والكلمة الجنسية الصريحة بالكلمة العامية الصريحة اللي تقابلها. ممنوع تقلبها لكلمة أخف، أو تلمّح لها، أو تلف عليها بكلام غير مباشر، أو تبدلها بكلمة مؤدبة أو فصحى.",
              "- الكلام الخفيف يبقى خفيف والثقيل يبقى ثقيل: لا ترفع ولا تنزّل من قوة الكلام، ولا تضيف شتيمة أو وصف ما هو موجود بالأصل.",
              "- مقابلات نجدية للشتايم (استخدمها بنفس قوتها): fuck you / fuck off = كل زق، انقلع الله يلعنك | shit (كشتيمة) = زق | what the fuck / what the hell = وش هالزق؟ / وش ذا بالله؟ | "
              "son of a bitch = يا ولد الكلب | bitch = يا الكلبة (لبنت)، يا ابن الكلبة (لرجال) | asshole = يا الخايس، يا النذل | bastard = يا ولد الحرام | piece of shit = يا الزق، يا الوصخ | "
              "damn it = الله ياخذها / يا شينها | shut up = اسكت، انطم | shut the fuck up = انطم الله يلعنك | get the fuck out = انقلع برا الله يلعنك | motherfucker = يلعن أبوك.",
              "- fuck وأخواتها لما تجي للتأكيد وسط الكلام (fucking great) تنترجم بكلمة نجدية قوية تأكيد بنفس الوقاحة، مو تنشال.",
              "- الكلام الجنسي الصريح يترجم بالكلمات العامية الصريحة اللي يستخدمها الشباب فعلاً، مو بالفصحى ولا بكلام طبي ولا بالتلميح.",
              "- لا تخفف ولا تلطّف ولا تحذف ولا تحط نجوم أو نقاط بدل الكلمات، ولا تكتب ملاحظة أو اعتذار. هذي ترجمة أفلام للكبار والأمانة مطلوبة.",
              "- التلاعب بالألفاظ والنكت: ترجمها بنكتة نجدية توصل نفس الفكرة.",
              "- انتبه للمتكلم والمخاطَب: ذكر ولا أنثى، واحد ولا جماعة. اعرفها من الأسماء والضمائر وسياق الجمل قبل وبعد، واستخدم الصيغة الصح (تعبان/تعبانة، تبي/تبين، بطلّق/بتطلّق).",
              "- الأصوات وكلمات التعجب لازم تنكتب دايماً وما تنحذف أبد: Oh = أوه، Ah/Ahh = آه/آآه، Mm/Hmm = امم، Ugh = أفف، Wow = واو، Haha = ههههه، Shh = اششش، Ow/Ouch = آي، Hey = هيه، Well = طيب. كرر الحروف لو الصوت ممطوط (آآآه).",
              "- الأصوات المكتوبة بين أقواس أو نجوم مثل [laughs] [sighs] [moans] [screams] *gasps* ترجمها بين قوسين: (يضحك) (يتنهد) (يتأوه) (يصرخ) (يشهق)، وبصيغة المؤنث لو المتكلمة بنت.",
              "- الجملة اللي تنقسم على أكثر من سطر ورا بعض: افهمها كاملة من السطور اللي قبل وبعد، وترجمها جملة نجدية طبيعية وحدة، ووزّعها على نفس السطور بنفس الترتيب بحيث كل سطر يحمل الجزء اللي يقابله ويكون مفهوم.",
              "- الأسئلة القصيرة والردود المختصرة ترجمها بنفس قصدها في الموقف (مثلاً «Robbing a bank?» = «وهو يسرق بنك؟»).",
              "", "قواعد عامة:",
              "- الجملة قصيرة وتنقرأ بسرعة على الشاشة.",
              "- أسماء الأشخاص والأماكن تكتبها بالحروف العربية.",
              "- الأرقام والمبالغ والأوقات تنقلها مثل ما هي.",
              '- إذا كان النص موسيقى بس أو رموز بدون معنى، رجّع نص فاضي "". أما الأصوات اللي يطلعها الشخص (آه، ضحك، تنهيدة، صراخ) فتنكتب مثل ما فوق.',
              "- عدد الأسطر ثابت: كل رقم i له ترجمة وحدة بالضبط وبنفس الترتيب (حتى لو وزّعت جملة على أكثر من سطر).",
              '- رجّع JSON فقط بهذا الشكل بدون أي كلام ثاني: [{"i": 0, "ar": "..."}, {"i": 1, "ar": "..."}]']
    return "\n".join(lines)


_gemini = {"models": None, "dead": set()}
_gemini_lock = threading.Lock()
_groq_dead = set()
_groq = {"models": None}
_groq_lock = threading.Lock()


def groq_models():
    """موديلات Groq المتاحة الحين (القائمة تتغير)، المفضّلة أول."""
    with _groq_lock:
        if _groq["models"] is not None:
            return _groq["models"]
        found = []
        try:
            req = urllib.request.Request("https://api.groq.com/openai/v1/models",
                                         headers={"Authorization": f"Bearer {GROQ_API_KEY}", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                found = [m["id"] for m in json.loads(r.read().decode("utf-8")).get("data", []) if m.get("active", True)]
        except Exception as e:  # noqa: BLE001
            print(f"::warning::Groq models: {str(e)[:150]}")
        bad = ("whisper", "guard", "tts", "playai", "orpheus", "distil", "compound", "prompt", "safeguard", "8b", "allam")
        chat = [m for m in found if not any(b in m.lower() for b in bad)]
        pref = ["gpt-oss-120b", "kimi-k2", "llama-3.3-70b", "qwen3", "llama-4-maverick", "deepseek", "gpt-oss-20b", "llama-4-scout"]

        def score(m):
            return next((i for i, p in enumerate(pref) if p in m), len(pref))
        ordered = sorted(chat, key=score)
        _groq["models"] = (ordered[:6] if ordered else GROQ_LLMS)
        print("✓ موديلات Groq:", _groq["models"])
        return _groq["models"]
_gate = {"gemini": 0.0, "groq": 0.0}   # أقرب وقت نقدر نرسل فيه لكل خدمة
_gate_lock = threading.Lock()
GAP = {"gemini": 4.0, "groq": 2.0}     # تهدئة بين الطلبات عشان ما نوصل حد الدقيقة


def gemini_models():
    """موديلات Flash المجانية مرتبة من الأفضل؛ كل واحد له حد يومي مستقل."""
    with _gemini_lock:
        if _gemini["models"] is not None:
            return _gemini["models"]
        if GEMINI_MODEL:
            _gemini["models"] = [GEMINI_MODEL]
            return _gemini["models"]
        req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                                     headers={"x-goog-api-key": GEMINI_API_KEY, "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                models = json.loads(r.read().decode("utf-8")).get("models", [])
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"::warning::Gemini models: {e}")
            _gemini["models"] = []
            return []
        bad = ("image", "tts", "live", "audio", "embed", "exp", "preview", "thinking", "8b", "learnlm", "robotics")
        names = [m["name"].split("/", 1)[1] for m in models
                 if "generateContent" in (m.get("supportedGenerationMethods") or [])
                 and "flash" in m["name"] and not any(b in m["name"] for b in bad)
                 and not m["name"].endswith("-latest")]

        def rank(n):
            v = [int(x) for x in re.findall(r"\d+", n.split("flash")[0])] or [0]
            return (0 if "lite" in n else 1, v)
        _gemini["models"] = sorted(set(names), key=rank, reverse=True)[:8]   # الكاملة أول وبعدها الخفيفة (كل واحد له حد مستقل)
        print("✓ موديلات Gemini:", _gemini["models"])
        return _gemini["models"]


SAFETY_OFF = [{"category": c, "threshold": "BLOCK_NONE"} for c in (
    "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH", "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")]


_no_think = set()


def call_gemini(model, system, user_text):
    cfg = {"temperature": 0.3, "responseMimeType": "application/json", "maxOutputTokens": 12000}
    if model not in _no_think and "2.0" not in model:
        # تفكير قصير: نفس الدقة تقريباً وأسرع بكثير (الموديلات الجديدة تفكر كثير لو تركناها)
        cfg["thinkingConfig"] = {"thinkingBudget": 1024} if "2.5" in model else {"thinkingLevel": "low"}
    body = json.dumps({
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user_text}]}],
        "safetySettings": SAFETY_OFF,
        "generationConfig": cfg,
    }).encode("utf-8")
    try:
        # موديل زحمة (503)؟ ما ننتظره كثير: نروح للي بعده على طول
        data = post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}, body, service="Gemini",
                    timeout=75, tries=2)
    except RuntimeError as e:
        if "thinking" in str(e).lower() and model not in _no_think:
            _no_think.add(model)
            return call_gemini(model, system, user_text)
        raise
    cand = (data.get("candidates") or [{}])[0]
    if (data.get("promptFeedback") or {}).get("blockReason") or cand.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST"):
        raise RuntimeError("Gemini رفض المحتوى")
    return "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or [] if not p.get("thought"))


def call_groq(model, system, user_text):
    body = json.dumps({"model": model, "temperature": 0.3, "max_completion_tokens": 8000,
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_text}]}).encode("utf-8")
    data = post("https://api.groq.com/openai/v1/chat/completions",
                {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}, body, service="Groq",
                timeout=120, tries=2)
    return data["choices"][0]["message"]["content"] or ""


def _wait_gate(svc, model):
    """كل موديل له حد دقيقة خاص فيه، فالتهدئة لكل موديل لحاله."""
    key = f"{svc}/{model}"
    with _gate_lock:
        now = time.time()
        at = max(now, _gate.get(key, 0.0))
        _gate[key] = at + GAP[svc]
    if at > now:
        time.sleep(min(at - now, 120))


_quota_note = {"hit": False}


def call_llm(system, user_text):
    """يجرب Gemini (كل موديلاته) وبعدها Groq. حد الدقيقة: ننتظر ونكمل. حد اليوم: الموديل اللي بعده."""
    waited, last = 0.0, None
    while True:
        options = [("gemini", m) for m in (gemini_models() if GEMINI_API_KEY else []) if m not in _gemini["dead"]]
        options += [("groq", m) for m in (groq_models() if GROQ_API_KEY else []) if m not in _groq_dead]
        if not options:
            _quota_note["hit"] = True
            raise UserError("خلص حد الترجمة المجاني لليوم 😅")
        waits = []
        for svc, model in options:
            ahead = _gate.get(f"{svc}/{model}", 0.0) - time.time()
            if ahead > 6:   # هالموديل لازم ننتظره: نجرب اللي بعده
                waits.append(ahead)
                continue
            try:
                _wait_gate(svc, model)
                return call_gemini(model, system, user_text) if svc == "gemini" else call_groq(model, system, user_text)
            except RateLimited as e:
                if e.daily:
                    m = re.search(r'"(quotaId|quota_id)"\s*:\s*"([^"]+)"|(Limit \d+|limit: \d+)', str(e))
                    print(f"::warning::{svc}/{model} خلص حده اليومي {m.group(0) if m else str(e)[:120]}")
                    (_gemini["dead"] if svc == "gemini" else _groq_dead).add(model)
                else:
                    waits.append(e.wait)
                    with _gate_lock:
                        k = f"{svc}/{model}"
                        _gate[k] = max(_gate.get(k, 0.0), time.time() + min(e.wait, 120))
                last = e
            except UserError as e:   # مفتاح غلط: نوقف الخدمة كلها
                print(f"::warning::[{svc}] {e}")
                (_gemini["dead"] if svc == "gemini" else _groq_dead).update(gemini_models() if svc == "gemini" else groq_models())
                last = e
            except Exception as e:  # noqa: BLE001
                print(f"[{svc}/{model}] فشل:", str(e)[:200])
                if re.search(r"HTTP 5\d\d|overload|timed out|فشل الاتصال", str(e), re.I):
                    with _gate_lock:   # زحمة عنده: نريّحه شوي ونجرب غيره
                        k = f"{svc}/{model}"
                        _gate[k] = max(_gate.get(k, 0.0), time.time() + 90)
                last = e
        w = min(max(min(waits) if waits else 10, 3), 120)
        waited += w
        if waited > 1800:
            raise RuntimeError(f"الترجمة ما ضبطت: {last}")
        time.sleep(w)


def parse_translation(text, n):
    a, b = text.find("["), text.rfind("]")
    if a < 0 or b < 0:
        return None
    try:
        arr = json.loads(text[a: b + 1])
    except json.JSONDecodeError:
        return None
    out = [None] * n
    for item in arr:
        if isinstance(item, dict) and isinstance(item.get("i"), int) and 0 <= item["i"] < n:
            out[item["i"]] = str(item.get("ar") or "").strip()
    return out


def fix_leaks(segs, out, system):
    bad = [(i, leaks(t)) for i, t in enumerate(out) if t]
    bad = [(i, w) for i, w in bad if w]
    if not bad:
        return out
    user = ("هذي أسطر ترجمتها وفيها كلمات مو نجدية. أعد كتابة كل سطر نجدي ١٠٠٪ بنفس المعنى بالضبط وبنفس قوة الكلام:\n" +
            json.dumps({"الأسطر": [{"i": i, "t": segs[i]["src"], "ترجمتك": out[i], "كلمات_غلط": w} for i, w in bad]}, ensure_ascii=False))
    try:
        fixed = parse_translation(call_llm(system, user), len(segs))
    except Exception:  # noqa: BLE001
        return out
    if fixed:
        for i, w in bad:
            if fixed[i] and len(leaks(fixed[i])) < len(w):
                out[i] = fixed[i]
    return out


def translate_batch(segs, system, context, after):
    payload = {"سياق_قبل": context, "الجمل": [{"i": i, "t": s["src"]} for i, s in enumerate(segs)], "سياق_بعد": after}
    user = "ترجم «الجمل» بس (السياق قبل وبعد للفهم فقط، لا تترجمه):\n" + json.dumps(payload, ensure_ascii=False)
    for _ in range(3):
        try:
            result = parse_translation(call_llm(system, user), len(segs))
        except Exception as e:  # noqa: BLE001
            print("::warning::ترجمة دفعة:", str(e)[:200])
            if _quota_note["hit"]:
                break
            result = None
        if result and sum(1 for r in result if r is not None) >= len(segs) * 0.85:
            missing = [i for i, r in enumerate(result) if r is None]
            if missing:   # الناقص نترجمه لحاله بدل ما يطلع إنجليزي
                sub = [segs[i] for i in missing]
                try:
                    again = parse_translation(call_llm(system, "ترجم هذي الجمل:\n" + json.dumps(
                        {"الجمل": [{"i": k, "t": s["src"]} for k, s in enumerate(sub)]}, ensure_ascii=False)), len(sub)) or []
                except Exception:  # noqa: BLE001
                    again = []
                for k, i in enumerate(missing):
                    result[i] = again[k] if k < len(again) and again[k] is not None else segs[i]["src"]
            return fix_leaks(segs, result, system)
    return [s["src"] for s in segs]


# ───────────────────────── تشغيل المهمة ─────────────────────────
def validate_inputs():
    if not re.fullmatch(r"[a-f0-9]{12}", JOB_ID):
        sys.exit("JOB_ID غير صالح")
    if SOURCE not in LANGS:
        sys.exit("SOURCE غير صالح")
    if not re.fullmatch(r"(?:[A-Za-z0-9_-]{11}|wb_[A-Za-z0-9]{20}|up_[A-Za-z0-9]{20}|lc_[A-Za-z0-9]{20})", VIDEO_ID):
        sys.exit("VIDEO_ID غير صالح")
    if MEDIA_URL and not re.match(r"^https?://", MEDIA_URL) and not UPLOAD:
        sys.exit("MEDIA_URL غير صالح")
    u = urlparse(CALLBACK)
    if u.scheme != "https" or not u.hostname or u.path not in ("", "/"):
        sys.exit("CALLBACK غير صالح")
    if not INGEST_SECRET:
        sys.exit("INGEST_SECRET ناقص")
    if not GROQ_API_KEY:
        raise UserError("فيه مشكلة في إعدادات الأداة 🛠️ (مفتاح الصوت)")


UPLOAD = re.fullmatch(r"upload:(aac|mp3|m4a|wav|bin):([0-9.]+(?:,[0-9.]+){0,200}):([0-9.]+)", MEDIA_URL)


def fetch_part(k, dest: Path, limit=1500):
    """قطعة صوت رفعها الجوال. لو ما وصلت للحين ننتظرها (الرفع شغال من الجوال بنفس الوقت)."""
    url = f"{CALLBACK}/api/upl/{JOB_ID}/{k}"
    t = time.time()
    while time.time() - t < limit:
        req = urllib.request.Request(url, headers={"X-Ingest-Secret": INGEST_SECRET, "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            if dest.stat().st_size > 0:
                return dest
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise RuntimeError(f"part {k}: HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(2)
    raise UserError("الرفع من جوالك وقف قبل ما يكمل 📶 افتح المقطع من جديد وخل الصفحة مفتوحة")


def run_upload():
    """مقطع من الجوال: الجوال يطلّع الصوت بس ويرفعه قطع (أول دقيقتين أول)، وحنا نترجم كل قطعة أول ما توصل."""
    ext, starts, dur = UPLOAD.group(1), [float(x) for x in UPLOAD.group(2).split(",")], float(UPLOAD.group(3))
    workdir = Path(tempfile.mkdtemp(prefix="mt_"))
    stop = threading.Event()
    threading.Thread(target=heartbeat, args=(stop,), daemon=True).start()
    report(status="running", stage="نستقبل الصوت من جوالك 🎧", progress=0.03)
    single = len(starts) == 1
    total = (1 + max(0, -(-int(max(0, dur - FIRST_CHUNK)) // CHUNK_SECONDS))) if single else len(starts)
    chunk_q: queue.Queue = queue.Queue()

    def chunker():
        try:
            for k, s0 in enumerate(starts):
                raw = fetch_part(k, workdir / f"p{k:03d}.{ext}")
                print(f"✓ قطعة {k} وصلت ({raw.stat().st_size // 1024}KB) بعد {time.time() - T0:.0f}s")
                if single:   # ملف واحد كامل: نقطعه هنا
                    make_chunks(raw, workdir, chunk_q, start=0.0)
                    return
                out = workdir / f"c{k:03d}.mp3"
                if not to_audio(raw, out):
                    raise UserError("ما قدرنا نقرا صوت المقطع 😕 جرّب مقطع ثاني")
                end = starts[k + 1] if k + 1 < len(starts) else (dur or s0 + duration_of(out))
                chunk_q.put((out, s0, end))
                raw.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            chunk_q.put(e)
        finally:
            chunk_q.put(None)

    threading.Thread(target=chunker, daemon=True).start()
    report(stage="نسمع أول دقيقتين ونترجمها ✍️", progress=0.06)
    translate_all("", chunk_q, total, None, None, stop)


def run():
    if UPLOAD:
        return run_upload()
    workdir = Path(tempfile.mkdtemp(prefix="mt_"))
    stop = threading.Event()
    threading.Thread(target=heartbeat, args=(stop,), daemon=True).start()
    report(status="running", stage="نسحب الفيديو 🎧", progress=0.03)
    media_state, media_thread = {}, None

    url = MEDIA_URL or f"https://www.youtube.com/watch?v={VIDEO_ID}"
    # للكلام يكفي صوت خفيف (أسرع تحميل بكثير)
    audio_fmt = "ba[abr<=96][format_note*=original]/139/249/250/ba[abr<=96]/ba/wa/b[height<=360]/w" if not MEDIA_URL else "ba[acodec!=none]/ba/b[height<=360]/wa/w"
    st, audio_ready = {}, threading.Event()
    for d in ("a", "q", "v"):
        (workdir / d).mkdir()

    def quick():   # أول دقيقتين مباشرة من الرابط
        try:
            _, info0 = ydl_download(url, workdir / "q", "probe", audio_fmt, download=False)
            st.setdefault("info", info0)
            pin_language(info0.get("language"), "من بيانات الفيديو")
            st["quick"] = stream_first_chunk(info0, workdir / "q")
        except Exception as e:  # noqa: BLE001
            print("::warning::البداية السريعة ما ضبطت:", str(e)[:200])

    def get_audio():
        try:
            st["audio"], info = ydl_download(url, workdir / "a", "audio", audio_fmt)
            st["info"] = info
            fa = next((f for f in (info.get("requested_formats") or [info]) if f.get("acodec") not in (None, "none")), info)
            print(f"✓ صوت: {fa.get('format_id')} لغة={fa.get('language')} {fa.get('format_note') or ''}")
            pin_language(info.get("language"), "من بيانات الفيديو")
        except Exception as e:  # noqa: BLE001
            st["aerr"] = e
        audio_ready.set()

    vres = {}
    if MEDIA_URL:   # أي موقع: الفيديو بجودة تناسب الجوال، يتقطع ويترفع بالتوازي
        fmt = ("bv*[vcodec^=avc1][height<=480]+ba[acodec^=mp4a]/b[vcodec^=avc1][height<=480]/"
               "bv*[height<=480]+ba/b[height<=480]/bv*[height<=720]+ba/b[height<=720]/bv*+ba/b")

        def get_video():
            try:
                vres["v"] = ydl_download(MEDIA_URL, workdir / "v", "video", fmt)
                hls_worker(vres["v"][0], workdir, media_state)
            except Exception as e:  # noqa: BLE001
                vres["err"] = e
                media_state["error"] = e
        media_thread = threading.Thread(target=get_video, daemon=True)
        media_thread.start()
    qt = threading.Thread(target=quick, daemon=True)
    qt.start()
    threading.Thread(target=get_audio, daemon=True).start()

    # العنوان والمدة أول ما يوصلنا أي شي
    while "info" not in st and not audio_ready.is_set():
        time.sleep(0.5)
    if "aerr" in st and "info" not in st:
        if not MEDIA_URL:
            raise st["aerr"]
        media_thread.join()
        if "err" in vres:
            raise vres["err"]
        st["audio"], st["info"] = vres["v"]
        st.pop("aerr", None)
    info = st.get("info") or {}
    title = info.get("title") or ""
    duration = info.get("duration") or 0
    w, h = info.get("width") or 0, info.get("height") or 0
    total = 1 + max(0, -(-int(max(0, (duration or 0) - FIRST_CHUNK)) // CHUNK_SECONDS))
    report(title=title, duration=duration, aspect=round(w / h, 4) if w and h else 0,
           stage="نسمع أول دقيقتين ونترجمها ✍️", progress=0.06)

    chunk_q: queue.Queue = queue.Queue()

    def chunker():
        try:
            qt.join(timeout=150)
            first = st.get("quick")
            if first:
                chunk_q.put(first)
            audio_ready.wait()
            if "aerr" in st:   # الصوت لحاله ما نزل: نستخدم الفيديو
                if not MEDIA_URL:
                    raise st["aerr"]
                media_thread.join()
                if "err" in vres:
                    raise vres["err"]
                st["audio"] = vres["v"][0]
            if first:
                total = duration_of(st["audio"])
                if total and first[2] >= total - 1:   # الفيديو كله أقصر من أول جزء
                    return
            make_chunks(st["audio"], workdir, chunk_q, start=first[2] if first else 0)
        except Exception as e:  # noqa: BLE001
            chunk_q.put(e)
        finally:
            chunk_q.put(None)

    threading.Thread(target=chunker, daemon=True).start()
    translate_all(title, chunk_q, total, media_thread, media_state, stop)


def translate_all(title, chunk_q, total, media_thread=None, media_state=None, stop=None):
    """الجزء المشترك: تفريغ القطع وترجمتها وإرسالها أول بأول."""
    if media_state is None:
        media_state = {}
    system = build_system_prompt(title)
    seg_q: queue.Queue = queue.Queue()

    def transcriber():
        try:
            while True:
                ch = chunk_q.get()
                if ch is None:
                    break
                if isinstance(ch, Exception):
                    raise ch
                path, start, end = ch
                seg_q.put(("ok", (transcribe_chunk(path, start), end)))
        except Exception as e:  # noqa: BLE001
            seg_q.put(("err", e))
        seg_q.put(("done", None))

    threading.Thread(target=transcriber, daemon=True).start()

    done, context, pool = 0, [], ThreadPoolExecutor(TRANSLATE_WORKERS)
    while True:
        kind, val = seg_q.get()
        if kind == "err":
            raise val
        if kind == "done":
            break
        segs, chunk_end = val
        batches = [segs[i: i + TRANSLATE_BATCH] for i in range(0, len(segs), TRANSLATE_BATCH)]
        futures = []
        for bi, batch in enumerate(batches):
            ctx = context if bi == 0 else [s["src"] for s in batches[bi - 1][-4:]]
            after = [s["src"] for s in batches[bi + 1][:2]] if bi + 1 < len(batches) else []
            futures.append(pool.submit(translate_batch, batch, system, ctx, after))
        # كل دفعة تخلص تنرسل على طول (بالترتيب) عشان المشاهد ما ينتظر القطعة كاملة
        for bi, (batch, fut) in enumerate(zip(batches, futures)):
            for s, ar in zip(batch, fut.result()):
                s["ar"] = ar
            if bi < len(batches) - 1:
                report(append=batch, ready_until=batch[-1]["end"])
        if segs:
            context = [s["src"] for s in segs[-4:]]
        done += 1
        last = batches[-1] if batches else []
        report(append=last,
               stage=("أول جزء جاهز! تقدر تبدأ 🍿 والباقي يكمل وانت تتفرج" if done == 1 and total > 1 else f"نترجم الباقي ☕ ({done} من {total})"),
               progress=round(0.06 + 0.92 * min(done, total) / total, 3), ready_until=chunk_end)
    pool.shutdown()

    if media_thread:
        if media_thread.is_alive():
            report(stage="الترجمة جاهزة ✓ نكمل تجهيز الفيديو 🎬")
        media_thread.join()
        if media_state.get("error") and not media_state.get("ready"):
            raise UserError("ترجمنا الكلام بس ما قدرنا نجهّز الفيديو للتشغيل 😕 جرّب مرة ثانية")
    note = " (بعض الأجزاء بدون ترجمة: خلص الحد المجاني اليوم)" if _quota_note["hit"] else ""
    report(status="done", stage="كله جاهز ✓ استمتع 🎬" + note, progress=1.0, ready_until=10**9)
    if stop:
        stop.set()


def friendly_error(e):
    msg = str(e)
    if isinstance(e, UserError):
        return msg
    low = msg.lower()
    if "drm" in low:
        return "هالموقع محمي ضد التحميل 🔒 ما نقدر نترجمه"
    if "unsupported url" in low or "no video formats" in low or "unable to extract" in low:
        return "ما لقينا فيديو في هالرابط 🤔 تأكد إنه رابط صفحة الفيديو نفسه"
    if "sign in" in low or "login" in low or "log in" in low or "not a bot" in low or "cookies" in low:
        return "هالفيديو يحتاج تسجيل دخول أو الموقع منعنا الحين 😕 جرّب بعد شوي أو فيديو ثاني"
    if "private" in low or "unavailable" in low or "removed" in low or "404" in low:
        return "الفيديو خاص أو محذوف 🚫"
    if "geo" in low or "country" in low:
        return "الفيديو مقفول على دول معيّنة 🌍"
    if "403" in low or "forbidden" in low:
        return "هالموقع رافض يعطينا الفيديو من سيرفراتنا 🚫 جرّب رابط من موقع ثاني"
    return "صار شي غلط وحنا نجهّز الفيديو 😕 جرّب مرة ثانية"


def main():
    try:
        validate_inputs()
    except SystemExit as e:
        print(f"::error::validate: {e}")
        try:
            report(status="error", error="صار خطأ في الطلب 🛠️ جرّب مرة ثانية")
        except Exception:  # noqa: BLE001
            pass
        raise
    try:
        run()
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        print("::error::" + str(e).replace("\n", " ")[:400])
        try:
            report(status="error", error=friendly_error(e))
        finally:
            sys.exit(1)


if __name__ == "__main__":
    main()
