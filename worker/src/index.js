/**
 * فهّمني — Worker على Cloudflare (نسخة خاصة لصاحبها بس)
 * - تلصق رابط أي فيديو من أي موقع → يشغّل GitHub Actions يسحبه ويترجمه نجدي
 * - يستقبل الترجمة والفيديو (قطع HLS) من GitHub أول بأول ويحفظها في R2
 * - المحفوظة ❤️ تبقى مترجمة وجاهزة
 *
 * الأسرار (Settings → Variables and Secrets):
 *   GH_TOKEN       يشغّل Actions في مستودع الأداة
 *   INGEST_SECRET  كلمة سر بين GitHub و Cloudflare (نفسها في الجهتين)
 *   APP_PASSWORD   كلمة مرور الدخول (لصاحب الأداة بس)
 */

const SESSION_DAYS = 400;
const START_TIMEOUT = 10 * 60 * 1000;
const STALL_TIMEOUT = 25 * 60 * 1000;
const MEDIA_KEEP_DAYS = 10;            // الفيديو اللي مو محفوظ ينمسح بعدها (يرجع ينسحب لو فتحته)
const MEDIA_MAX_BYTES = 7e9;           // حد المساحة المجانية (R2 = ١٠ قيقا)
const DAILY_MAX = 30;                  // حماية للحدود المجانية

const SEC = { "x-content-type-options": "nosniff", "referrer-policy": "same-origin", "x-frame-options": "DENY", "cache-control": "no-store" };
const json = (obj, status = 200, extra = {}) =>
  new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json; charset=utf-8", ...SEC, ...extra } });

const enc = new TextEncoder();
const hex = (buf) => [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
const sha = async (s) => hex(await crypto.subtle.digest("SHA-256", enc.encode(s)));
async function safeEqual(a, b) {
  if (!a || !b) return false;
  const [x, y] = await Promise.all([crypto.subtle.digest("SHA-256", enc.encode(a)), crypto.subtle.digest("SHA-256", enc.encode(b))]);
  return crypto.subtle.timingSafeEqual(x, y);
}
async function getJSON(env, key) { const o = await env.BUCKET.get(key); return o ? o.json() : null; }
const putJSON = (env, key, v) => env.BUCKET.put(key, JSON.stringify(v), { httpMetadata: { contentType: "application/json" } });
const newId = () => hex(crypto.getRandomValues(new Uint8Array(6)));
const B62 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";

// ───────── الدخول: كلمة مرور، وبعدها كوكي آمن طويل ─────────
const COOKIE = "fh_s";
function cookieOf(request) {
  const m = (request.headers.get("cookie") || "").match(/(?:^|;\s*)fh_s=([A-Za-z0-9_-]{40,})/);
  return m ? m[1] : null;
}
async function authed(request, env) {
  const t = cookieOf(request);
  if (!t) return false;
  const s = await env.BUCKET.head(`sessions/${await sha(t)}`);
  return Boolean(s && Date.now() - s.uploaded.getTime() < SESSION_DAYS * 864e5);
}
async function login(request, env) {
  const ip = request.headers.get("cf-connecting-ip") || "x";
  const failKey = `loginfail/${await sha(ip)}/${new Date().toISOString().slice(0, 13)}`;
  const fails = parseInt((await (await env.BUCKET.get(failKey))?.text()) || "0", 10);
  if (fails >= 8) return json({ error: "محاولات كثيرة 😅 جرّب بعد ساعة" }, 429);
  let b = {};
  try { b = JSON.parse((await request.text()).slice(0, 2000) || "{}"); } catch {}
  const pw = String(b.password || "");
  const ok = (env.APP_PASSWORD && (await safeEqual(pw, env.APP_PASSWORD))) || (env.ADMIN_KEY && (await safeEqual(pw, env.ADMIN_KEY)));
  if (!ok) {
    await env.BUCKET.put(failKey, String(fails + 1));
    await new Promise((r) => setTimeout(r, 800));
    return json({ error: "كلمة المرور غلط 🔒" }, 401);
  }
  const raw = crypto.getRandomValues(new Uint8Array(32));
  const token = [...raw].map((x) => B62[x % 62]).join("") + [...crypto.getRandomValues(new Uint8Array(16))].map((x) => B62[x % 62]).join("");
  await env.BUCKET.put(`sessions/${await sha(token)}`, String(Date.now()));
  return json({ ok: true }, 200, {
    "set-cookie": `${COOKIE}=${token}; Path=/; Max-Age=${SESSION_DAYS * 86400}; HttpOnly; Secure; SameSite=Lax`,
  });
}
async function logout(request, env) {
  const t = cookieOf(request);
  if (t) await env.BUCKET.delete(`sessions/${await sha(t)}`);
  return json({ ok: true }, 200, { "set-cookie": `${COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax` });
}

// رابط مؤقت موقّع للفيديو (مشغّل الآيفون أحياناً ما يرسل الكوكي مع قطع الفيديو)
async function mediaSig(env, vid, exp) {
  const k = await crypto.subtle.importKey("raw", enc.encode(env.INGEST_SECRET || "x"), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return hex(await crypto.subtle.sign("HMAC", k, enc.encode(`media.${vid}.${exp}`))).slice(0, 32);
}
async function mediaPath(env, vid) {
  const exp = Math.floor(Date.now() / 1000) + 3 * 86400;
  return `/m/${exp}.${await mediaSig(env, vid, exp)}/${vid}/index.m3u8`;
}
async function mediaTokenOk(env, vid, tok) {
  const [exp, sig] = tok.split(".");
  if (!/^\d{10}$/.test(exp) || +exp < Date.now() / 1000) return false;
  return safeEqual(sig, await mediaSig(env, vid, exp));
}

// ───────── الروابط: يوتيوب، أو أي موقع ثاني ─────────
const YT_ID = /^[A-Za-z0-9_-]{11}$/;
function youtubeId(u) {
  const host = u.hostname.toLowerCase().replace(/^(www|m)\./, "");
  let vid = null;
  if (host === "youtu.be") vid = u.pathname.split("/").filter(Boolean)[0];
  else if (["youtube.com", "music.youtube.com", "youtube-nocookie.com"].includes(host)) {
    if (u.pathname === "/watch") vid = u.searchParams.get("v");
    else {
      const p = u.pathname.split("/").filter(Boolean);
      if (p.length >= 2 && ["shorts", "embed", "live", "v"].includes(p[0])) vid = p[1];
    }
  }
  return vid && YT_ID.test(vid) ? vid : null;
}
function privateHost(h) {
  h = h.toLowerCase();
  if (h === "localhost" || h.endsWith(".localhost") || h.endsWith(".local") || h.endsWith(".internal") || !h.includes(".")) return true;
  if (/^\[|:/.test(h)) return true;   // عناوين IPv6 الخام
  const m = h.match(/^(\d+)\.(\d+)\.(\d+)\.(\d+)$/);
  if (m) {
    const [a, b] = [+m[1], +m[2]];
    return a === 10 || a === 127 || a === 0 || (a === 169 && b === 254) || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) || a >= 224 || (a === 100 && b >= 64 && b <= 127);
  }
  return false;
}
async function parseMedia(raw) {
  const s = String(raw || "").trim().slice(0, 2000);
  const found = s.match(/https?:\/\/[^\s<>"']+/i);   // لو نسخ النص كامل مع الرابط
  const str = found ? found[0] : s;
  if (YT_ID.test(str)) return { vid: str, platform: "youtube", url: `https://www.youtube.com/watch?v=${str}` };
  let u;
  try { u = new URL(/^https?:\/\//i.test(str) ? str : "https://" + str); } catch { return null; }
  if (!/^https?:$/.test(u.protocol) || u.username || u.password || privateHost(u.hostname) || (u.port && !["80", "443"].includes(u.port))) return null;
  const yt = youtubeId(u);
  if (yt) return { vid: yt, platform: "youtube", url: `https://www.youtube.com/watch?v=${yt}` };
  u.hash = "";
  for (const k of [...u.searchParams.keys()]) if (/^(utm_|fbclid|gclid|igsh|igshid|si$|feature$|ref$|is_from_webapp|sender_device)/i.test(k)) u.searchParams.delete(k);
  u.hostname = u.hostname.toLowerCase();
  const norm = u.href.replace(/^http:/, "https:").replace("://www.", "://");
  const h = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(norm)));
  return { vid: "wb_" + [...h.slice(0, 20)].map((x) => B62[x % 62]).join(""), platform: "web", url: u.href };
}

const VID = "(?:[A-Za-z0-9_-]{11}|wb_[A-Za-z0-9]{20}|lc_[A-Za-z0-9]{20})";
const VID_RE = new RegExp(`^${VID}$`);
const jobKey = (id) => `jobs/${id}.json`;
const LANGS = ["auto", "en", "de", "fr", "es", "it", "tr", "ko", "ja", "hi"];
const subsKey = (vid, src = "auto") => `subs/v2/${vid}__${src}__najdi.json`;
const activeKey = (vid, src = "auto") => `active/${vid}__${src}__najdi`;
const FAVS = "owner/favorites.json";

async function findSubs(env, vid, src) {
  if (await env.BUCKET.head(subsKey(vid, src))) return subsKey(vid, src);
  if (src !== "auto") return null;   // لغة محددة: ما نستخدم ترجمة «تلقائي» القديمة
  const list = await env.BUCKET.list({ prefix: `subs/v2/${vid}__`, limit: 30 });
  return (list.objects || []).map((o) => o.key).find((k) => k.endsWith("__najdi.json")) || null;
}

function checkTimeouts(job) {
  const now = Date.now();
  if (job.status === "queued" && now - job.created > START_TIMEOUT) {
    job.status = "error"; job.error = "الفيديو ما بدأ يتجهز 😕 جرّب مرة ثانية";
  } else if (job.status === "running" && now - (job.updated || job.created) > STALL_TIMEOUT) {
    job.status = "error"; job.error = "الترجمة وقفت بالنص 😕 جرّب مرة ثانية";
  }
  return job;
}

async function dispatch(env, job, origin) {
  const r = await fetch(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/translate.yml/dispatches`, {
    method: "POST",
    headers: { authorization: `Bearer ${env.GH_TOKEN}`, accept: "application/vnd.github+json", "x-github-api-version": "2022-11-28",
      "user-agent": "fahhimni-worker", "content-type": "application/json" },
    body: JSON.stringify({ ref: env.GH_BRANCH || "main", inputs: {
      job_id: job.id, video_id: job.video_id, callback: origin, source: job.source || "auto",
      media_url: job.platform === "youtube" ? "" : job.media_url } }),
  });
  if (r.status !== 204) {
    console.log("dispatch failed", r.status, (await r.text()).slice(0, 200));
    if (r.status === 401 || r.status === 403) return "فيه مشكلة في إعدادات الأداة 🛠️ (مفتاح التشغيل)";
    return `ما قدرنا نبدأ 😕 (${r.status}) جرّب بعد شوي`;
  }
  return null;
}

async function createJob(request, env) {
  if (!env.GH_TOKEN || !env.INGEST_SECRET) return json({ error: "الأداة ناقصها إعدادات 🛠️" }, 503);
  let b = {};
  try { b = JSON.parse((await request.text()).slice(0, 5000) || "{}"); } catch { return json({ error: "طلب غير صالح" }, 400); }
  const media = await parseMedia(b.url);
  if (!media) return json({ error: "هذا مو رابط فيديو 🤔 انسخ رابط صفحة الفيديو والصقه" }, 400);
  const { vid } = media;
  const src = LANGS.includes(b.source) ? b.source : "auto";
  const meta = { video_id: vid, source: src, platform: media.platform, media_url: media.url };

  // مترجم من قبل؟ (ولغير يوتيوب لازم الفيديو نفسه موجود)
  const have = await findSubs(env, vid, src);
  const mediaOk = media.platform === "youtube" || (await env.BUCKET.head(`hls/${vid}/index.m3u8`));
  if (have && mediaOk) {
    const id = newId();
    await putJSON(env, jobKey(id), { id, ...meta, status: "done", cached: have, stage: "جاهز ✓", progress: 1, ready_until: 1e9,
      media_ready: true, created: Date.now(), updated: Date.now() });
    return json({ job_id: id, video_id: vid, platform: media.platform });
  }
  // نفس الفيديو يتجهز الحين؟
  const activeObj = await env.BUCKET.get(activeKey(vid, src));
  if (activeObj) {
    const existing = await getJSON(env, jobKey(await activeObj.text()));
    if (existing && ["queued", "running"].includes(checkTimeouts(existing).status))
      return json({ job_id: existing.id, video_id: vid, platform: media.platform });
  }
  const day = `limits/${new Date().toISOString().slice(0, 10)}.json`;
  const lim = (await getJSON(env, day)) || { total: 0 };
  if (lim.total >= DAILY_MAX) return json({ error: `وصلت حد اليوم (${DAILY_MAX} فيديو) 😅 ارجع بكرة، والمحفوظ يفتح عادي` }, 429);
  lim.total++;
  await putJSON(env, day, lim);

  const id = newId();
  const job = { id, ...meta, status: "queued", stage: "نجهّز لك الفيديو… 🍿", progress: 0.01, title: "", duration: 0,
    aspect: 0, ready_until: 0, error: null, segments: [], media_ready: false, created: Date.now(), updated: Date.now() };
  await putJSON(env, jobKey(id), job);
  const err = await dispatch(env, job, new URL(request.url).origin);
  if (err) { job.status = "error"; job.error = err; await putJSON(env, jobKey(id), job); return json({ error: err }, 502); }
  await env.BUCKET.put(activeKey(vid, src), id);
  return json({ job_id: id, video_id: vid, platform: media.platform });
}

async function loadJob(env, id) {
  const job = await getJSON(env, jobKey(id));
  if (!job) return null;
  if (job.cached) {
    const s = await getJSON(env, job.cached);
    Object.assign(job, { segments: s?.segments || [], title: s?.title || "", duration: s?.duration || 0, aspect: s?.aspect || 0 });
  }
  return checkTimeouts(job);
}

async function getJob(request, env, id, srt) {
  const job = await loadJob(env, id);
  if (!job) return json({ error: "غير موجود" }, 404);
  if (srt) return new Response(toSrt(job.segments || []), { headers: { "content-type": "application/x-subrip; charset=utf-8",
    "content-disposition": `attachment; filename="${job.video_id}.ar.srt"`, ...SEC } });
  const since = Math.max(0, parseInt(new URL(request.url).searchParams.get("since") || "0", 10) || 0);
  const segs = job.segments || [];
  return json({ video_id: job.video_id, platform: job.platform, url: job.media_url, status: job.status,
    stage: job.status === "error" ? job.error : job.stage, error: job.error || null, progress: job.progress || 0,
    title: job.title || "", duration: job.duration || 0, aspect: job.aspect || 0, ready_until: job.ready_until || 0,
    media_ready: Boolean(job.media_ready), media_path: job.platform === "web" ? await mediaPath(env, job.video_id) : "",
    total: segs.length, since, segments: segs.slice(since) });
}

// ───────── مقطع من الجوال: الجوال يطلّع الصوت بس ويرفعه قطع ─────────
const UP_EXT = ["aac", "mp3", "m4a", "wav", "bin"];
const UP_PART_MAX = 95 * 1024 * 1024;
async function createUpload(request, env) {
  if (!env.GH_TOKEN || !env.INGEST_SECRET) return json({ error: "الأداة ناقصها إعدادات 🛠️" }, 503);
  let b = {};
  try { b = JSON.parse((await request.text()).slice(0, 20000) || "{}"); } catch { return json({ error: "طلب غير صالح" }, 400); }
  const src0 = LANGS.includes(b.source) ? b.source : "auto";
  const hint0 = /^lc_[A-Za-z0-9]{20}$/.test(String(b.vid || "")) ? String(b.vid) : null;
  // فتح مقطع محفوظ: ما نحتاج نطلّع الصوت من جديد، نرجّع الترجمة المحفوظة أو المهمة الشغالة على طول
  if (b.reopen) {
    if (!hint0) return json({ need: true });
    const r = await reopenLocal(env, hint0, src0);
    return json(r || { need: true });
  }
  const ext = UP_EXT.includes(b.ext) ? b.ext : null;
  const starts = Array.isArray(b.starts) ? b.starts.map(Number) : [];
  const dur = Number(b.duration) || 0;
  const fp = String(b.fp || "").slice(0, 4000);
  const okStarts = starts.length >= 1 && starts.length <= 200 && starts[0] === 0 &&
    starts.every((x, i) => Number.isFinite(x) && x >= 0 && (i === 0 || x > starts[i - 1]));
  if (!ext || !okStarts || !fp || dur < 0 || dur > 6 * 3600) return json({ error: "بيانات المقطع غير صحيحة" }, 400);
  const src = LANGS.includes(b.source) ? b.source : "auto";
  const h = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode("local|" + fp)));
  let vid = "lc_" + [...h.slice(0, 20)].map((x) => B62[x % 62]).join("");
  // فتحه من المحفوظة: الجوال ممكن يعطي نفس المقطع بشكل مختلف كل مرة، فنستخدم ترجمته المحفوظة على طول
  const hint = /^lc_[A-Za-z0-9]{20}$/.test(String(b.vid || "")) ? String(b.vid) : null;
  if (hint && hint !== vid && (b.force || (await findSubs(env, hint, src)) || (await env.BUCKET.head(activeKey(hint, src))))) vid = hint;
  const title = String(b.title || "").replace(/\.[A-Za-z0-9]{2,4}$/, "").slice(0, 200);
  const meta = { video_id: vid, source: src, platform: "local", title, duration: dur };
  // نفس المقطع مترجم من قبل؟ ما يحتاج رفع (إلا لو طلب يكمّل الناقص: force)
  const have = b.force ? null : await findSubs(env, vid, src);
  if (have) {
    const id = newId();
    await putJSON(env, jobKey(id), { id, ...meta, media_url: "", status: "done", cached: have, stage: "جاهز ✓", progress: 1,
      ready_until: 1e9, media_ready: true, created: Date.now(), updated: Date.now() });
    return json({ job_id: id, video_id: vid, platform: "local", cached: true });
  }
  // نفس المقطع يتترجم الحين؟ نرجّع نفس المهمة، ونقول للجوال وش القطع اللي ما وصلت (لو الرفع وقف)
  const act = await activeLocal(env, vid, src);
  if (act) return json(act);
  const day = `limits/${new Date().toISOString().slice(0, 10)}.json`;
  const lim = (await getJSON(env, day)) || { total: 0 };
  if (lim.total >= DAILY_MAX) return json({ error: `وصلت حد اليوم (${DAILY_MAX} فيديو) 😅 ارجع بكرة، والمحفوظ يفتح عادي` }, 429);
  lim.total++;
  await putJSON(env, day, lim);
  const id = newId();
  const media_url = `upload:${ext}:${starts.map((x) => +x.toFixed(3)).join(",")}:${dur.toFixed(3)}`;
  await putJSON(env, jobKey(id), { id, ...meta, media_url, parts: starts.length, dispatched: false, status: "queued",
    stage: "نرفع الصوت من جوالك 📤", progress: 0.01, aspect: 0, ready_until: 0, error: null, segments: [], media_ready: true,
    created: Date.now(), updated: Date.now() });
  return json({ job_id: id, video_id: vid, platform: "local", cached: false });
}

async function activeLocal(env, vid, src) {
  const activeObj = await env.BUCKET.get(activeKey(vid, src));
  if (!activeObj) return null;
  const existing = await getJSON(env, jobKey(await activeObj.text()));
  if (!existing || existing.platform !== "local" || !["queued", "running"].includes(checkTimeouts(existing).status)) return null;
  const m = String(existing.media_url || "").match(/^upload:[a-z0-9]+:([0-9.,]+):/);
  const starts = m ? m[1].split(",").map(Number) : [];
  const missing = [];
  for (let n = 0; n < (existing.parts || 0); n++) if (!(await env.BUCKET.head(`upl/${existing.id}/${n}`))) missing.push(n);
  return { job_id: existing.id, video_id: vid, platform: "local", cached: false, active: true, starts, missing, duration: existing.duration || 0 };
}

async function reopenLocal(env, vid, src) {
  const act = await activeLocal(env, vid, src);
  if (act) return act;
  const have = await findSubs(env, vid, src);
  if (!have) return null;
  const s = await getJSON(env, have);
  const id = newId();
  await putJSON(env, jobKey(id), { id, video_id: vid, source: src, platform: "local", title: s?.title || "", duration: s?.duration || 0,
    media_url: "", status: "done", cached: have, stage: "جاهز ✓", progress: 1, ready_until: 1e9, media_ready: true, created: Date.now(), updated: Date.now() });
  return { job_id: id, video_id: vid, platform: "local", cached: true, cover: s?.duration || 0 };
}

async function putUploadPart(request, env, id, n) {
  const job = await getJSON(env, jobKey(id));
  if (!job || job.platform !== "local" || !job.parts) return json({ error: "غير موجود" }, 404);
  if (n >= job.parts) return json({ error: "قطعة غير صحيحة" }, 400);
  if (["done", "error"].includes(job.status)) return json({ error: "المهمة خلصت" }, 409);
  const len = +request.headers.get("content-length") || 0;
  if (!len || len > UP_PART_MAX) return json({ error: "القطعة كبيرة مرة" }, 413);
  await env.BUCKET.put(`upl/${id}/${n}`, request.body, { httpMetadata: { contentType: "application/octet-stream" } });
  if (n === 0 && !job.dispatched) {
    job.dispatched = true; job.created = Date.now(); job.updated = Date.now();
    await putJSON(env, jobKey(id), job);
    const err = await dispatch(env, job, new URL(request.url).origin);
    if (err) { job.status = "error"; job.error = err; await putJSON(env, jobKey(id), job); return json({ error: err }, 502); }
    await env.BUCKET.put(activeKey(job.video_id, job.source), id);
  }
  return json({ ok: true });
}

async function getUploadPart(request, env, id, n) {
  if (!(await pipelineOk(request, env))) return json({ error: "unauthorized" }, 401);
  const obj = await env.BUCKET.get(`upl/${id}/${n}`);
  if (!obj) return new Response("", { status: 404 });
  return new Response(obj.body, { headers: { "content-type": "application/octet-stream", "content-length": String(obj.size) } });
}

async function cleanupUpload(env, id) {
  const list = await env.BUCKET.list({ prefix: `upl/${id}/`, limit: 500 });
  const keys = (list.objects || []).map((o) => o.key);
  if (keys.length) await env.BUCKET.delete(keys);
}

// ───────── من GitHub (بكلمة السر الخاصة) ─────────
async function pipelineOk(request, env) { return safeEqual(request.headers.get("x-ingest-secret") || "", env.INGEST_SECRET); }

async function ingest(request, env, id, ctx) {
  if (!(await pipelineOk(request, env))) return json({ error: "unauthorized" }, 401);
  const job = await getJSON(env, jobKey(id));
  if (!job) return json({ error: "not found" }, 404);
  const p = await request.json();
  for (const k of ["status", "stage", "progress", "title", "duration", "ready_until", "error", "aspect", "media_ready", "media_done", "thumb"])
    if (p[k] !== undefined && !(k === "title" && !p[k] && job.title)) job[k] = p[k];
  if (Array.isArray(p.append))
    for (const s of p.append)
      if (typeof s.start === "number" && typeof s.end === "number")
        (job.segments ||= []).push({ start: s.start, end: s.end, src: String(s.src || ""), ar: String(s.ar || "") });
  job.updated = Date.now();
  await putJSON(env, jobKey(id), job);
  if (p.media_done) {
    await putJSON(env, `hlsmeta/${job.video_id}.json`, { bytes: +p.media_bytes || 0, created: Date.now() });
    ctx.waitUntil(cleanupMedia(env, job.video_id).catch((e) => console.log("cleanup", e)));
  }
  if (job.status === "done" || job.status === "error") {
    await env.BUCKET.delete(activeKey(job.video_id, job.source));
    if (job.platform === "local") ctx.waitUntil(cleanupUpload(env, id).catch((e) => console.log("upl cleanup", e)));
  }
  if (job.status === "done")
    await env.BUCKET.put(subsKey(job.video_id, job.source), JSON.stringify({ video_id: job.video_id, title: job.title, duration: job.duration,
      aspect: job.aspect || 0, platform: job.platform, media_url: job.media_url, segments: job.segments }),
      { httpMetadata: { contentType: "application/json" }, customMetadata: { title: (job.title || "").slice(0, 200) } });
  return json({ ok: true });
}

const HLS_NAME = /^(index\.m3u8|seg\d{5}\.ts|thumb\.jpg)$/;
const HLS_TYPE = { m3u8: "application/vnd.apple.mpegurl", ts: "video/mp2t", jpg: "image/jpeg" };
async function ingestHls(request, env, id, name) {
  if (!(await pipelineOk(request, env))) return json({ error: "unauthorized" }, 401);
  if (!HLS_NAME.test(name)) return json({ error: "bad name" }, 400);
  const job = await getJSON(env, jobKey(id));
  if (!job || job.platform !== "web") return json({ error: "not found" }, 404);
  await env.BUCKET.put(`hls/${job.video_id}/${name}`, request.body, { httpMetadata: { contentType: HLS_TYPE[name.split(".").pop()] } });
  return json({ ok: true });
}

async function serveHls(request, env, vid, name) {
  if (!HLS_NAME.test(name)) return new Response("", { status: 404 });
  const range = request.headers.get("range"), m = range && range.match(/bytes=(\d*)-(\d*)/);
  let opts = {};
  if (m) {
    const s = m[1] ? +m[1] : undefined, e = m[2] ? +m[2] : undefined;
    opts.range = s === undefined ? { suffix: e } : e === undefined ? { offset: s } : { offset: s, length: e - s + 1 };
  }
  const obj = await env.BUCKET.get(`hls/${vid}/${name}`, opts);
  if (!obj) return new Response("", { status: 404 });
  const h = new Headers({ "content-type": HLS_TYPE[name.split(".").pop()], "accept-ranges": "bytes", "x-content-type-options": "nosniff",
    "cache-control": name.endsWith(".m3u8") ? "no-cache" : "private, max-age=604800, immutable" });
  if (m && obj.range) {
    const off = obj.range.offset ?? obj.size - obj.range.suffix, len = obj.range.length ?? obj.size - off;
    h.set("content-range", `bytes ${off}-${off + len - 1}/${obj.size}`); h.set("content-length", String(len));
    return new Response(obj.body, { status: 206, headers: h });
  }
  h.set("content-length", String(obj.size));
  return new Response(obj.body, { headers: h });
}

// تنظيف: الفيديو اللي مو بالمحفوظة وأقدم من ١٠ أيام ينمسح، وإذا قربت المساحة تخلص نمسح الأقدم
async function cleanupMedia(env, keepVid) {
  const favs = (await getJSON(env, FAVS)) || {};
  const keep = new Set([keepVid, ...Object.values(favs).map((f) => f.video_id)]);
  const metas = [];
  let cursor;
  do {
    const l = await env.BUCKET.list({ prefix: "hlsmeta/", cursor, limit: 1000 });
    for (const o of l.objects || []) metas.push({ vid: o.key.slice(8, -5), uploaded: o.uploaded.getTime(), key: o.key });
    cursor = l.truncated ? l.cursor : undefined;
  } while (cursor);
  const sizes = await Promise.all(metas.map((m) => getJSON(env, m.key).then((x) => x?.bytes || 0)));
  metas.forEach((m, i) => (m.bytes = sizes[i]));
  let total = metas.reduce((a, m) => a + m.bytes, 0);
  const old = Date.now() - MEDIA_KEEP_DAYS * 864e5;
  for (const m of metas.sort((a, b) => a.uploaded - b.uploaded)) {
    if (keep.has(m.vid)) continue;
    if (m.uploaded < old || total > MEDIA_MAX_BYTES) { await deleteMedia(env, m.vid); await env.BUCKET.delete(m.key); total -= m.bytes; }
  }
}
async function deleteMedia(env, vid) {
  let cursor;
  do {
    const l = await env.BUCKET.list({ prefix: `hls/${vid}/`, cursor, limit: 1000 });
    const keys = (l.objects || []).map((o) => o.key);
    if (keys.length) await env.BUCKET.delete(keys);
    cursor = l.truncated ? l.cursor : undefined;
  } while (cursor);
}

// ───────── المحفوظة ❤️ ─────────
async function favorites(request, env, key) {
  const favs = (await getJSON(env, FAVS)) || {};
  if (request.method === "GET")
    return json({ favorites: Object.values(favs).sort((a, b) => (b.updated || 0) - (a.updated || 0)) });
  if (request.method === "DELETE") {
    if (!key || !favs[key]) return json({ error: "غير موجود" }, 404);
    delete favs[key];
    await putJSON(env, FAVS, favs);
    return json({ ok: true });
  }
  if (request.method === "POST") {
    let b = {};
    try { b = JSON.parse((await request.text()).slice(0, 5000) || "{}"); } catch { return json({ error: "طلب غير صالح" }, 400); }
    const vid = String(b.video_id || "");
    if (!VID_RE.test(vid)) return json({ error: "بيانات غير صحيحة" }, 400);
    const old = favs[vid];
    if (b.position_only && !old) return json({ ok: true, saved: false });
    const num = (x, d) => (Number.isFinite(+x) && +x >= 0 ? Math.min(+x, 86400) : d);
    const url = /^https?:\/\//.test(String(b.url || "")) ? String(b.url).slice(0, 1000) : old?.url || "";
    favs[vid] = { key: vid, video_id: vid, platform: vid.startsWith("wb_") ? "web" : vid.startsWith("lc_") ? "local" : "youtube", url,
      source: LANGS.includes(b.source) ? b.source : old?.source || "auto",
      title: String(b.title ?? old?.title ?? "").slice(0, 200), position: num(b.position, old?.position || 0),
      duration: num(b.duration, old?.duration || 0), added: old?.added || Date.now(), updated: Date.now() };
    if (Object.keys(favs).length > 500) return json({ error: "وصلت الحد (500 فيديو محفوظ)" }, 400);
    await putJSON(env, FAVS, favs);
    return json({ ok: true, saved: true });
  }
  return json({ error: "غير مدعوم" }, 405);
}

// ───────── الغلاف ─────────
async function ytThumb(request, ctx, vid) {
  const cache = caches.default, ck = new Request(new URL(`/thumb/${vid}.jpg`, request.url).toString());
  const hit = await cache.match(ck).catch(() => null);
  if (hit) return hit;
  for (const q of ["maxresdefault", "sddefault", "hqdefault"]) {
    try {
      const x = await fetch(`https://i.ytimg.com/vi/${vid}/${q}.jpg`, { cf: { cacheTtl: 604800 } });
      if (x.ok && +(x.headers.get("content-length") || 9999) > 2000) {
        const res = new Response(x.body, { headers: { "content-type": "image/jpeg", "cache-control": "private, max-age=604800" } });
        ctx.waitUntil(cache.put(ck, res.clone()).catch(() => {}));
        return res;
      }
    } catch {}
  }
  return new Response("", { status: 404 });
}

async function serveIcon(request, env, size) {
  const obj = await env.BUCKET.get(`config/icon-${size}.png`);
  if (obj) return new Response(obj.body, { headers: { "content-type": "image/png", "cache-control": "public, max-age=3600" } });
  return env.ASSETS.fetch(new Request(new URL(size === "180" ? "/apple-touch-icon.png" : `/icon-${size}.png`, request.url)));
}

export function toSrt(segments) {
  const ts = (t) => {
    let ms = Math.round(t * 1000);
    const h = Math.floor(ms / 3600000); ms -= h * 3600000;
    const m = Math.floor(ms / 60000); ms -= m * 60000;
    const s = Math.floor(ms / 1000); ms -= s * 1000;
    const p = (n, w = 2) => String(n).padStart(w, "0");
    return `${p(h)}:${p(m)}:${p(s)},${p(ms, 3)}`;
  };
  let n = 0;
  const out = [];
  for (const s of segments) if (s.ar) out.push(String(++n), `${ts(s.start)} --> ${ts(s.end)}`, "‫" + s.ar + "‬", "");
  return out.join("\n");
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url), path = url.pathname, method = request.method;
    try {
      // مفتوحة للكل: الصفحة نفسها (فاضية بدون دخول)، الأيقونة، والدخول
      if (path === "/api/login" && method === "POST") return login(request, env);
      if (path === "/api/logout" && method === "POST") return logout(request, env);
      let m = path.match(/^\/brand\/icon-(180|192|512)\.png$/);
      if (m) return serveIcon(request, env, m[1]);
      // GitHub (بكلمة السر الخاصة)
      m = path.match(/^\/api\/ingest\/([a-f0-9]{12})$/);
      if (m && method === "POST") return ingest(request, env, m[1], ctx);
      // GitHub يجهّز ملفات النسخة الجديدة هنا، والنشر نفسه يصير من حساب Cloudflare
      m = path.match(/^\/api\/stage\/(index\.js|index\.html|sw\.js|manifest\.webmanifest|_headers|apple-touch-icon\.png|icon-192\.png|icon-512\.png)$/);
      if (m && method === "PUT") {
        if (!(await pipelineOk(request, env))) return json({ error: "unauthorized" }, 401);
        await env.BUCKET.put(`deploy/${m[1]}`, request.body);
        return json({ ok: true });
      }
      m = path.match(/^\/api\/upl\/([a-f0-9]{12})\/(\d{1,3})$/);
      if (m && method === "GET") return getUploadPart(request, env, m[1], +m[2]);
      if (m && method === "PUT") {   // تجربة آلية من GitHub (بكلمة السر الخاصة)
        if (!(await pipelineOk(request, env))) return json({ error: "unauthorized" }, 401);
        const len = +request.headers.get("content-length") || 0;
        if (!len || len > UP_PART_MAX) return json({ error: "too big" }, 413);
        await env.BUCKET.put(`upl/${m[1]}/${+m[2]}`, request.body, { httpMetadata: { contentType: "application/octet-stream" } });
        return json({ ok: true });
      }
      m = path.match(/^\/api\/hls\/([a-f0-9]{12})\/([a-z0-9.]+)$/);
      if (m && method === "PUT") return ingestHls(request, env, m[1], m[2]);

      m = path.match(new RegExp(`^/m/(\\d{10}\\.[a-f0-9]{32})/(${VID})/([a-z0-9.]+)$`));
      if (m && (method === "GET" || method === "HEAD")) {
        if (!(await mediaTokenOk(env, m[2], m[1]))) return new Response("", { status: 403 });
        return serveHls(request, env, m[2], m[3]);
      }
      const isApi = path.startsWith("/api/") || path.startsWith("/media/") || path.startsWith("/thumb/");
      if (!isApi) return env.ASSETS.fetch(request);
      // كل شي ثاني لصاحب الأداة بس
      if (!(await authed(request, env))) return json({ error: "سجّل دخول 🔒", login: true }, 401);
      if (path === "/api/me") return json({ ok: true });
      if (path === "/api/jobs" && method === "POST") return createJob(request, env);
      if (path === "/api/uploads" && method === "POST") return createUpload(request, env);
      if (path === "/api/plog" && method === "POST") {   // سجل خفيف لأحداث المشغل (للتشخيص)
        const t = (await request.text()).slice(0, 8000);
        await env.BUCKET.put(`plog/${new Date().toISOString().slice(0, 10)}/${Date.now()}-${Math.random().toString(36).slice(2, 6)}.json`, t);
        return json({ ok: true });
      }
      m = path.match(/^\/api\/uploads\/([a-f0-9]{12})\/(\d{1,3})$/);
      if (m && method === "PUT") return putUploadPart(request, env, m[1], +m[2]);
      m = path.match(/^\/api\/jobs\/([a-f0-9]{12})(\/srt)?$/);
      if (m && method === "GET") return getJob(request, env, m[1], Boolean(m[2]));
      m = path.match(new RegExp(`^/api/favorites(?:/(${VID}))?$`));
      if (m) return favorites(request, env, m[1]);
      m = path.match(new RegExp(`^/media/(${VID})/([a-z0-9.]+)$`));
      if (m && (method === "GET" || method === "HEAD")) return serveHls(request, env, m[1], m[2]);
      m = path.match(/^\/thumb\/([A-Za-z0-9_-]{11})\.jpg$/);
      if (m && method === "GET") return ytThumb(request, ctx, m[1]);
      return json({ error: "غير موجود" }, 404);
    } catch (e) {
      console.log("error", e && e.stack);
      return json({ error: "صار خطأ في الخادم" }, 500);
    }
  },
};
