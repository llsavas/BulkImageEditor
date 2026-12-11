#!/usr/bin/env python3
"""Listing Polisher: paste an Airbnb listing link, get back a cleaned-up, ordered ZIP of its photos.

Run:  pip install -r requirements.txt && python server.py     (then open http://localhost:8080)
"""
import io, json, math, os, re, secrets, shutil, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from PIL import Image, ImageFilter, ImageOps

PORT = int(os.environ.get("PORT", "8080"))
MAX_PHOTOS = int(os.environ.get("MAX_PHOTOS", "60"))
WORKERS = int(os.environ.get("WORKERS", "2"))                     # photos edited at once; use 1 on a 512 MB host
MAX_IMG_BYTES = 25 * 1024 * 1024
MAX_PAGE_BYTES = 8 * 1024 * 1024
JOB_TTL = 30 * 60
JOBS_PER_IP = int(os.environ.get("JOBS_PER_IP", "6"))          # per 10 minutes
TRUST_PROXY = os.environ.get("TRUST_PROXY") == "1"             # set behind a proxy to read X-Forwarded-For
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

JOBS, JOBS_LOCK = {}, threading.Lock()
HITS = {}                                                       # ip -> [timestamps]
SLOTS = threading.Semaphore(int(os.environ.get("MAX_CONCURRENT_JOBS", "2")))

# ---------------------------------------------------------------- fetching
HOST_RE = re.compile(r"^(www\.|[a-z]{2}\.)?airbnb\.[a-z]{2,3}(\.[a-z]{2})?$")
ROOM_RE = re.compile(r"^/rooms/(?:plus/)?(\d{6,20})/?$")


class UserError(Exception):
    pass


def parse_listing_url(raw):
    try:
        u = urllib.parse.urlparse(raw.strip())
    except Exception:
        raise UserError("That doesn't look like a link.")
    host = (u.hostname or "").lower()
    m = ROOM_RE.match(u.path or "")
    if u.scheme not in ("http", "https") or not HOST_RE.match(host) or not m:
        raise UserError("Paste a listing link that looks like airbnb.com/rooms/123456789.")
    return m.group(1), f"https://www.airbnb.com/rooms/{m.group(1)}"


def http_get(url, limit, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
        if len(data) > limit:
            raise UserError("A file was larger than expected, so I stopped.")
        return data, r.geturl()


def fetch_listing(url):
    try:
        data, final = http_get(url, MAX_PAGE_BYTES)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise UserError("Airbnb says this listing doesn't exist. Check the link.")
        raise UserError(f"Airbnb didn't let me load the listing page (error {e.code}). Try again in a minute.")
    except UserError:
        raise
    except Exception:
        raise UserError("I couldn't reach Airbnb. Try again in a minute.")
    if not HOST_RE.match((urllib.parse.urlparse(final).hostname or "").lower()):
        raise UserError("Airbnb sent me somewhere unexpected, so I stopped.")
    html = data.decode("utf8", "replace")
    title = ""
    m = re.search(r"<title>([^<]*)", html) or re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', html)
    if m:
        import html as H
        title = H.unescape(m.group(1)).split(" - ")[0].strip()
    # tags (room guesses) only appear in one part of the page data, so collect them separately
    tagmap = {}
    for m in re.finditer(r'"uri":"(https://a0\.muscache\.com/[^"?\\]+)","caption":.{0,900}?"tags":\[(.*?)\]', html, re.S):
        tagmap.setdefault(m.group(1), re.findall(r'"name":"([^"]+)"', m.group(2)))
    nativemap = {}
    for m in re.finditer(r'"uri":"(https://a0\.muscache\.com/[^"?\\]+)","caption":(?:null|"[^"]*"),"assetMetadata":\{[^}]*?"originalWidth":(\d+),"originalHeight":(\d+)', html):
        nativemap.setdefault(m.group(1), int(m.group(2)))
    photos, seen = [], set()
    for m in re.finditer(r'"(https://a0\.muscache\.com/im/pictures/(?:hosting|miso)/[^"?\\]+\.(?:jpe?g|png|webp))"', html, re.I):
        u = m.group(1)
        if u in seen:
            continue
        seen.add(u)
        photos.append({"url": u, "tags": tagmap.get(u, []), "native": nativemap.get(u)})
    if not photos:
        raise UserError("I couldn't find photos on that page. Airbnb may have changed the page or blocked me.")
    return title or "Airbnb listing", photos[:MAX_PHOTOS]


def download_photo(photo):
    # Airbnb serves at most 1200px by default and upscales to any width you ask for, so ask only for widths
    # the photo really has (its true size is listed on the page). Small photos are never inflated.
    url, native = photo["url"], photo.get("native") or 0
    width = next((w for w in (2560, 1920, 1440) if native >= w), None)
    data, final = http_get(url + (f"?im_w={width}" if width else ""), MAX_IMG_BYTES, timeout=45)
    if (urllib.parse.urlparse(final).hostname or "") != "a0.muscache.com":
        raise UserError("Unexpected photo host.")
    return data

# ---------------------------------------------------------------- enhancing
LUMA = np.array([0.299, 0.587, 0.114], np.float32)
STRENGTH = {"subtle": 0.6, "balanced": 1.0, "vivid": 1.4}


def _apply(a, p, s):
    """Apply the correction to an array (a full small image or one strip of a big one)."""
    a = np.clip(a * p["wb"], 0, 1)
    lev = np.clip((a - p["lo"]) / max(p["hi"] - p["lo"], 0.2), 0, 1)
    a = a + (lev - a) * min(1.0, s)
    if p["gamma"] != 1:
        a = np.power(a, p["gamma"])
    sc = a * a * (3 - 2 * a)
    a = a + (sc - a) * 0.28 * s
    gray = (a @ LUMA)[..., None]
    sat = np.abs(a - gray).max(-1, keepdims=True)
    a = np.clip(gray + (a - gray) * (1 + 0.16 * s * (1 - np.clip(sat * 2.2, 0, 1))), 0, 1)
    return a


def enhance(img, s):
    """Gentle automatic clean-up: colour cast, levels, exposure, contrast, colour.
    The settings are worked out on a small copy, then applied in strips so big photos stay light on memory."""
    small = img.copy(); small.thumbnail((256, 256))
    sa = np.asarray(small, np.float32) / 255.0
    mean = sa.reshape(-1, 3).mean(0)
    g = np.clip(mean.mean() / np.maximum(mean, 1e-3), 0.92, 1.08)
    p = {"wb": (1 + (g - 1) * 0.6 * min(s, 1.2)).astype(np.float32)}
    wb = np.clip(sa * p["wb"], 0, 1)
    lo, hi = np.percentile(wb @ LUMA, [0.5, 99.5])
    p["lo"], p["hi"], p["gamma"] = min(float(lo), 0.10), max(float(hi), 0.90), 1.0
    lev = np.clip((wb - p["lo"]) / max(p["hi"] - p["lo"], 0.2), 0, 1)
    L = float(((wb + (lev - wb) * min(1.0, s)) @ LUMA).mean())
    gamma = float(np.clip(math.log(0.47) / math.log(max(L, 0.03)), 0.75, 1.2))
    p["gamma"] = 1 + (gamma - 1) * 0.75 * min(s, 1.3)
    src = np.asarray(img)                                   # uint8, no copy
    out = np.empty_like(src)
    for y in range(0, src.shape[0], 96):
        strip = src[y:y + 96].astype(np.float32) / 255.0
        out[y:y + 96] = (_apply(strip, p, s) * 255 + 0.5).astype(np.uint8)
    return Image.fromarray(out)


def smart_crop_box(img, ratio):
    """Crop to ratio (w/h), sliding the window to where the detail is."""
    w, h = img.size
    if abs(w / h - ratio) < 0.004:
        return (0, 0, w, h)
    small = img.copy(); small.thumbnail((320, 320))
    arr = np.asarray(small, np.float32) / 255
    gray = arr @ LUMA
    gx = np.abs(np.diff(gray, axis=1))[:-1, :]; gy = np.abs(np.diff(gray, axis=0))[:, :-1]
    sat = (arr.max(-1) - arr.min(-1))[:-1, :-1]
    sal = gx + gy + 0.4 * sat
    sw, sh = sal.shape[1], sal.shape[0]
    if w / h < ratio:                                   # too tall: choose a vertical window
        cw, ch = w, int(round(w / ratio)); prof = sal.sum(1); n, win, total = sh, max(1, int(round(sh * ch / h))), h
    else:                                               # too wide: choose a horizontal window
        cw, ch = int(round(h * ratio)), h; prof = sal.sum(0); n, win, total = sw, max(1, int(round(sw * cw / w))), w
    csum = np.concatenate([[0], np.cumsum(prof)])
    best, best_i = -1, 0
    for i in range(0, max(1, n - win + 1)):
        centre = (i + win / 2) / n - 0.5
        score = (csum[i + win] - csum[i]) * (1 - 0.35 * abs(centre))   # mild pull toward the middle
        if score > best:
            best, best_i = score, i
    off = int(round(best_i / n * total))
    if w / h < ratio:
        off = min(off, h - ch); return (0, off, cw, off + ch)
    off = min(off, w - cw); return (off, 0, off + cw, ch)


def fit_with_blur(img, size):
    tw, th = size
    bg = ImageOps.fit(img, (tw // 12, th // 12), Image.LANCZOS).filter(ImageFilter.GaussianBlur(3)).resize((tw, th), Image.BICUBIC)
    bg = Image.eval(bg, lambda v: int(v * 0.88))
    k = min(tw / img.width, th / img.height)
    fg = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.LANCZOS)
    bg.paste(fg, ((tw - fg.width) // 2, (th - fg.height) // 2))
    return bg


def process_one(raw, opts):
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    sw, sh = img.size
    ratio = opts["ratio"]
    tw = opts["width"]; th = round(tw / ratio)
    if opts["crop"] == "blur" and abs(sw / sh - ratio) > 0.05 and sw / sh < ratio:
        out_size = (min(tw, max(sw, 1024)), round(min(tw, max(sw, 1024)) / ratio))
        out = fit_with_blur(enhance(img, opts["s"]), out_size)
        img = fit_with_blur(img, out_size)              # the untouched version, for the before/after view
    else:
        box = smart_crop_box(img, ratio)
        img = img.crop(box)
        w = min(tw, img.width)                          # never upscale
        out_size = (w, round(w / ratio))
        img = img.resize(out_size, Image.LANCZOS) if img.size != out_size else img
        out = enhance(img, opts["s"])
    out = out.filter(ImageFilter.UnsharpMask(radius=1.1, percent=int(55 * opts["s"]), threshold=3))
    warn = None
    if sw < 1024 or sh < 683:
        warn = f"Small original ({sw}×{sh}). Airbnb asks for at least 1024×683."
    return img, out, warn, (sw, sh)


def ahash(img):
    g = np.asarray(img.convert("L").resize((16, 16), Image.BILINEAR), np.float32)
    return (g > g.mean()).flatten()


def jpeg_bytes(im, q=88, thumb=None):
    if thumb:
        im = im.copy(); im.thumbnail((thumb, thumb))
    b = io.BytesIO()
    im.save(b, "JPEG", quality=q, optimize=True, progressive=True)     # no EXIF/ICC is written: metadata is stripped
    return b.getvalue()

# ---------------------------------------------------------------- ordering
ROOM_ORDER = ["Exterior", "Living_room", "Dining_room", "Kitchen", "Bedroom", "Full_bathroom", "Half_bathroom",
              "Balcony/Deck/Porch", "Pool", "Gym", "Laundry_room", "Garage"]
LABELS = {"Living_room": "living-room", "Dining_room": "dining-room", "Full_bathroom": "bathroom", "Half_bathroom": "bathroom",
          "Balcony/Deck/Porch": "outdoor", "Laundry_room": "laundry", "Exterior": "exterior", "Kitchen": "kitchen",
          "Bedroom": "bedroom", "Pool": "pool", "Gym": "gym", "Garage": "garage"}


def room_of(tags):
    for t in tags:
        if t in ROOM_ORDER:
            return t
    return None


def organise(results):
    """Cover photo stays first. The rest are grouped by room, in the order a guest walks through a home."""
    if len(results) <= 2:
        return results
    cover, rest = results[0], results[1:]
    key = lambda r: ROOM_ORDER.index(r["room"]) if r["room"] else len(ROOM_ORDER)
    return [cover] + sorted(rest, key=key)          # sorted() is stable: host order is kept inside each group

# ---------------------------------------------------------------- jobs
def run_job(job, url, opts):
    d = job["dir"]
    try:
        job["stage"] = "Reading the listing"
        title, photos = fetch_listing(url)
        job["title"], job["total"] = title, len(photos)
        job["stage"] = "Downloading photos"
        with ThreadPoolExecutor(6) as ex:
            raws = list(ex.map(lambda p: _safe(download_photo, p), photos))
        job["stage"] = "Editing photos"
        results, skipped = [], 0

        def work(i):
            raw = raws[i]
            raws[i] = None                                           # free the download as soon as it is used
            if raw is None:
                return None
            try:
                before, after, warn, native = process_one(raw, opts)
                r = {"i": i, "tags": photos[i]["tags"], "room": room_of(photos[i]["tags"]), "warn": warn,
                     "native": native, "before_thumb": jpeg_bytes(before, 80, 520), "hash": ahash(after),
                     "data": jpeg_bytes(after, 88), "after_thumb": jpeg_bytes(after, 82, 520), "dims": list(after.size)}
            except Exception:
                return None
            job["done"] += 1
            return r
        with ThreadPoolExecutor(WORKERS) as ex:
            for r in ex.map(work, range(len(photos))):
                if r is None:
                    skipped += 1
                else:
                    results.append(r)
        if not results:
            raise UserError("I found the photos but couldn't download them. Try again in a minute.")
        dupes = 0
        if opts["dedupe"]:
            kept = []
            for r in results:
                if any(np.count_nonzero(r["hash"] != k["hash"]) <= 10 for k in kept):
                    dupes += 1
                    continue
                kept.append(r)
            results = kept
        if opts["organise"]:
            results = organise(results)
        job["stage"] = "Packing the ZIP"
        items, used = [], {}
        zpath = os.path.join(d, "photos.zip")
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
            for n, r in enumerate(results, 1):
                label = ""     # room tags are only a guess, so they order the photos but never name them
                used[label] = used.get(label, 0) + 1
                name = f"{n:02d}" + (f"-{label}" if label else "") + ".jpg"
                data = r["data"]
                z.writestr(name, data)
                job["thumbs"][n - 1] = (r["before_thumb"], r["after_thumb"])
                items.append({"n": n, "name": name, "room": label or None, "warn": r["warn"], "size": len(data),
                              "dims": r["dims"]})
            notes = [f"Edited from {url}", f"{len(results)} photos, {opts['label']}.",
                     "Applied: colour-cast fix, levels, exposure, light contrast and colour, crop to the chosen shape, sharpening.",
                     "All metadata (EXIF, location, camera) removed.", ""]
            notes += [f"{i['name']}: {i['warn']}" for i in items if i["warn"]]
            z.writestr("notes.txt", "\n".join(notes))
        job["items"], job["dupes"], job["skipped"] = items, dupes, skipped
        job["state"] = "done"
    except UserError as e:
        job["state"], job["error"] = "error", str(e)
    except Exception as e:                                           # never leak internals
        print("job failed:", repr(e)); job["state"], job["error"] = "error", "Something went wrong while editing. Try again."
    finally:
        job["finished"] = time.time()


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


def make_opts(body):
    ratio = {"3:2": 3 / 2, "4:3": 4 / 3, "16:9": 16 / 9}.get(body.get("shape", "3:2"), 1.5)
    width = {"1920": 1920, "1600": 1600, "1280": 1280}.get(str(body.get("width", "1920")), 1920)
    strength = body.get("strength", "balanced")
    crop = "blur" if body.get("tall") == "blur" else "smart"
    return {"ratio": ratio, "width": width, "s": STRENGTH.get(strength, 1.0), "crop": crop,
            "organise": bool(body.get("organise", True)), "dedupe": bool(body.get("dedupe", True)),
            "label": f"{body.get('shape', '3:2')} at up to {width}px wide (smaller originals are not enlarged), {strength} edit"}


def cleanup_loop():
    while True:
        time.sleep(60)
        now = time.time()
        with JOBS_LOCK:
            for jid in [j for j, v in JOBS.items() if now - v["created"] > JOB_TTL]:
                shutil.rmtree(JOBS[jid]["dir"], ignore_errors=True); del JOBS[jid]
            for ip in list(HITS):
                HITS[ip] = [t for t in HITS[ip] if now - t < 600]
                if not HITS[ip]: del HITS[ip]

# ---------------------------------------------------------------- http
class H(BaseHTTPRequestHandler):
    server_version = "ListingPolisher"

    def log_message(self, *a):
        pass

    def ip(self):
        if TRUST_PROXY and self.headers.get("X-Forwarded-For"):
            return self.headers["X-Forwarded-For"].split(",")[0].strip()
        return self.client_address[0]

    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        m = re.match(r"^/api/jobs/([0-9a-f]{16})(?:/(zip|thumb/(\d+)/(before|after)))?$", path)
        if not m:
            return self.send(404, {"error": "Not found"})
        job = JOBS.get(m.group(1))
        if not job:
            return self.send(404, {"error": "This job expired. Paste the link again."})
        if m.group(2) is None:
            out = {k: job.get(k) for k in ("state", "stage", "title", "total", "done", "error", "items", "dupes", "skipped")}
            return self.send(200, out)
        if job["state"] != "done":
            return self.send(409, {"error": "Not ready yet"})
        if m.group(2) == "zip":
            with open(os.path.join(job["dir"], "photos.zip"), "rb") as f:
                data = f.read()
            slug = re.sub(r"[^a-z0-9]+", "-", (job.get("title") or "listing").lower()).strip("-")[:40] or "listing"
            return self.send(200, data, "application/zip", {"Content-Disposition": f'attachment; filename="{slug}-photos.zip"'})
        n = int(m.group(3)); t = job["thumbs"].get(n)
        if t is None:
            return self.send(404, {"error": "No such photo"})
        return self.send(200, t[0] if m.group(4) == "before" else t[1], "image/jpeg")

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/api/jobs":
            return self.send(404, {"error": "Not found"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 20000:
                raise ValueError
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.send(400, {"error": "Bad request."})
        if not body.get("consent"):
            return self.send(400, {"error": "Please confirm you own these photos or have permission to edit them."})
        try:
            _, url = parse_listing_url(str(body.get("url", "")))
        except UserError as e:
            return self.send(400, {"error": str(e)})
        now, ip = time.time(), self.ip()
        with JOBS_LOCK:
            hits = [t for t in HITS.get(ip, []) if now - t < 600]
            if len(hits) >= JOBS_PER_IP:
                return self.send(429, {"error": "That's a lot of listings in a short time. Wait a few minutes and try again."})
            HITS[ip] = hits + [now]
            if sum(1 for j in JOBS.values() if j["state"] == "working") >= 8:
                return self.send(503, {"error": "I'm busy right now. Try again in a minute."})
            jid = secrets.token_hex(8)
            job = {"state": "working", "stage": "Starting", "title": None, "total": 0, "done": 0, "items": [], "thumbs": {},
                   "created": now, "dir": tempfile.mkdtemp(prefix="polish-")}
            JOBS[jid] = job
        opts = make_opts(body)

        def go():
            with SLOTS:
                run_job(job, url, opts)
        threading.Thread(target=go, daemon=True).start()
        return self.send(202, {"id": jid})


if __name__ == "__main__":
    threading.Thread(target=cleanup_loop, daemon=True).start()
    print(f"Listing Polisher on http://localhost:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
