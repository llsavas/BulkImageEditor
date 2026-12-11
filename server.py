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
BRAND_NAME = os.environ.get("BRAND_NAME", "Listing Polish")
BRAND_TAGLINE = os.environ.get("BRAND_TAGLINE", "Better photos for your listing")
BRAND_COLOR = os.environ.get("BRAND_COLOR", "#1f5eff")
if not re.match(r"^#[0-9a-fA-F]{6}$", BRAND_COLOR):
    BRAND_COLOR = "#1f5eff"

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
STRENGTH = {"subtle": 0.7, "balanced": 1.15, "vivid": 1.6}
BRIGHT = {"natural": 0, "brighter": 1, "brightest": 2}      # target brightness and how hard dark areas are opened up


def _apply(a, m, p, s, lvl=1):
    """Correct an array (a whole small image or one strip of a big one). m is the blurred brightness map for the same rows."""
    k = min(s, 1.6)
    a = np.clip(a * p["wb"], 0, 1)
    lev = np.clip((a - p["lo"]) / max(p["hi"] - p["lo"], 0.2), 0, 1)
    a = a + (lev - a) * 0.8 * min(1.0, s)
    if p["gamma"] != 1:
        ag = np.power(a, p["gamma"])
        if p["gamma"] < 1:                                   # brighten the room, but leave windows and lamps alone
            ag = a + (ag - a) * (1 - 0.8 * np.clip((m - 0.6) / 0.4, 0, 1))[..., None]
        a = ag
    # open up dark areas and calm bright ones (windows, lamps) without flattening the room
    wl = (np.clip((0.5 - m) / 0.5, 0, 1) * (0.4 + 0.2 * lvl) * k)[..., None]
    a = a + (np.power(a, 0.65) - a) * wl
    wh = (np.clip((m - 0.6) / 0.4, 0, 1) * (0.5 + 0.18 * lvl) * k)[..., None]
    a = a - (a - np.power(a, 1.35 + 0.35 * lvl)) * wh      # pull bright windows down so the view outside shows
    sc = a * a * (3 - 2 * a)
    a = a + (sc - a) * 0.16 * s
    gray = (a @ LUMA)[..., None]
    sat = np.abs(a - gray).max(-1, keepdims=True)
    a = np.clip(gray + (a - gray) * (1 + 0.13 * s * (1 - np.clip(sat * 2.2, 0, 1))), 0, 1)
    wm = 1 - np.clip((m - 0.6) / 0.4, 0, 1)                 # warmth only where it is not already bright (skies, lamps)
    a[..., 0] *= 1 + 0.012 * k * wm                         # a touch of warmth, as in well-lit homes
    a[..., 2] *= 1 - 0.015 * k * wm
    return np.clip(a, 0, 1)


def enhance(img, s, lvl=1):
    """Automatic clean-up: colour cast, levels, exposure, shadows and highlights, contrast, colour, clarity.
    Settings are worked out on a small copy, then applied in strips so big photos stay light on memory."""
    small = img.copy(); small.thumbnail((256, 256))
    sa = np.asarray(small, np.float32) / 255.0
    mean = sa.reshape(-1, 3).mean(0)
    g = np.clip(mean.mean() / np.maximum(mean, 1e-3), 0.95, 1.05)       # small corrections only: a blue sky is not a colour cast
    p = {"wb": (1 + (g - 1) * 0.5 * min(s, 1.2)).astype(np.float32)}
    wb = np.clip(sa * p["wb"], 0, 1)
    lo, hi = np.percentile(wb @ LUMA, [0.5, 99.5])
    p["lo"], p["hi"], p["gamma"] = min(float(lo), 0.10), max(float(hi), 0.90), 1.0
    lev = np.clip((wb - p["lo"]) / max(p["hi"] - p["lo"], 0.2), 0, 1)
    L = float(((wb + (lev - wb) * min(1.0, s)) @ LUMA).mean())
    gamma = float(np.clip(math.log(0.47 + 0.065 * lvl) / math.log(max(L, 0.03)), 0.65, 1.2))
    p["gamma"] = 1 + (gamma - 1) * (0.75 + 0.1 * lvl) * min(s, 1.3)
    mask = np.asarray(small.convert("L").filter(ImageFilter.GaussianBlur(4)).resize(img.size, Image.BILINEAR), np.uint8)
    src = np.asarray(img)                                   # uint8, no copy
    out = np.empty_like(src)
    for y in range(0, src.shape[0], 96):
        strip = src[y:y + 96].astype(np.float32) / 255.0
        m = mask[y:y + 96].astype(np.float32) / 255.0
        out[y:y + 96] = (_apply(strip, m, p, s, lvl) * 255 + 0.5).astype(np.uint8)
    res = Image.fromarray(out)
    return res.filter(ImageFilter.UnsharpMask(radius=max(12, res.width / 40), percent=int(12 * s), threshold=3))   # clarity


def _tilt_of(g):
    """Best-aligning angle for the near-vertical edges of a grayscale array, with how convincing it is."""
    gx = g[1:-1, 2:] - g[1:-1, :-2]; gy = g[2:, 1:-1] - g[:-2, 1:-1]
    mag = np.hypot(gx, gy)
    vertical = (np.abs(gx) > 2.2 * np.abs(gy)) & (mag > np.percentile(mag, 90))      # edges of near-vertical lines
    ys, xs = np.nonzero(vertical)
    if len(xs) < 200:
        return 0.0, 1.0, 1.0
    if len(xs) > 30000:
        pick = np.random.default_rng(0).choice(len(xs), 30000, replace=False); ys, xs = ys[pick], xs[pick]
    w = mag[ys, xs].astype(np.float64)
    rng = np.random.default_rng(1)       # sub-pixel jitter: whole-pixel columns would fake a perfect peak at 0 degrees
    xs, ys = xs + rng.uniform(-0.5, 0.5, len(xs)), ys + rng.uniform(-0.5, 0.5, len(ys))
    angles = np.arange(-3.5, 3.51, 0.25)
    span = int(g.shape[1] + g.shape[0]) + 4
    scores = []
    for th in angles:
        r = math.radians(th)
        h, _ = np.histogram(xs * math.cos(r) + ys * math.sin(r), bins=span, weights=w)
        scores.append(float((h ** 2).sum()))
    scores = np.array(scores)
    best = int(np.argmax(scores)); t0 = int(np.argmin(np.abs(angles)))
    if best in (0, len(angles) - 1):
        return 0.0, 1.0, 1.0
    return float(angles[best]), scores[best] / max(scores[t0], 1e-9), scores[best] / max(np.median(scores), 1e-9)


def estimate_tilt(img):
    """Degrees to rotate (PIL convention) to level the photo, judged from near-vertical lines such as door frames,
    windows and walls. Left and right halves must agree: a real camera tilt shows everywhere, while diagonal
    furniture or architecture only fools one part. Returns 0 unless the evidence is clear, because a wrong
    fix is worse than none."""
    small = img.copy(); small.thumbnail((640, 640))
    g = np.asarray(small.convert("L"), np.float32)
    half = g.shape[1] // 2
    found = []
    for part in (g[:, :half + 20], g[:, half - 20:]):
        t, gain, peak = _tilt_of(part)
        if abs(t) < 0.5 or gain < 1.03 or peak < 1.1:
            return 0.0
        found.append(t)
    if abs(found[0] - found[1]) > 0.75 or found[0] * found[1] <= 0:
        return 0.0
    return round((found[0] + found[1]) / 2, 2)               # sign is matched to straighten() in the tests


def straighten(img, tilt):
    if not tilt:
        return img
    w, h = img.size
    r = img.rotate(tilt, resample=Image.BICUBIC, expand=False)        # sign verified in tests
    sn, cs = abs(math.sin(math.radians(tilt))), math.cos(math.radians(tilt))
    mx, my = int(math.ceil(h * sn + w * (1 - cs))) + 1, int(math.ceil(w * sn + h * (1 - cs))) + 1
    return r.crop((mx, my, w - mx, h - my))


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
    tilt = 0.0
    if opts["straighten"]:
        tilt = estimate_tilt(img)
        if tilt:
            img = straighten(img, tilt)
    ratio = opts["ratio"]
    tw = opts["width"]
    if opts["crop"] == "blur" and abs(img.width / img.height - ratio) > 0.05 and img.width / img.height < ratio:
        w = min(tw, max(img.width, 1024))
        out_size = (w, round(w / ratio))
        out = fit_with_blur(enhance(img, opts["s"], opts["lvl"]), out_size)
        img = fit_with_blur(img, out_size)              # the untouched version, for the before/after view
    else:
        img = img.crop(smart_crop_box(img, ratio))
        w = min(tw, img.width)                          # never upscale
        out_size = (w, round(w / ratio))
        img = img.resize(out_size, Image.LANCZOS) if img.size != out_size else img
        out = enhance(img, opts["s"], opts["lvl"])
    out = out.filter(ImageFilter.UnsharpMask(radius=1.1, percent=int(40 * opts["s"]), threshold=3))
    warn = None
    if sw < 1024 or sh < 683:
        warn = f"Small original ({sw}×{sh}). Airbnb asks for at least 1024×683."
    return img, out, warn, (sw, sh), tilt


def photo_metrics(img):
    """Cheap quality signals on a small copy, used to suggest the strongest cover photo."""
    t = img.copy(); t.thumbnail((384, 384))
    a = np.asarray(t, np.float32) / 255.0
    g = a @ LUMA
    lap = 4 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    chroma = (a.max(-1) - a.min(-1)).mean()
    mean = float(g.mean()); clipped = float(((g < 0.03) | (g > 0.97)).mean())
    return {"sharp": float(lap.var()), "colour": float(chroma), "expo": max(0.0, 1 - abs(mean - 0.5) * 2 - clipped * 2)}


COVER_LIKELY = {"Living_room", "Exterior", "Pool", "Bedroom", "Balcony/Deck/Porch", "Dining_room", "Kitchen"}
COVER_UNLIKELY = {"Laundry_room", "Garage", "Half_bathroom", "Full_bathroom"}


def rank_cover(results):
    """Mark the photo most likely to make a good cover: sharp, well lit, colourful, wide, high resolution."""
    if not results:
        return
    def ranks(key):
        order = sorted(range(len(results)), key=lambda i: results[i]["m"][key])
        r = [0.0] * len(results)
        for pos, i in enumerate(order):
            r[i] = pos / max(1, len(results) - 1)
        return r
    sharp, colour = ranks("sharp"), ranks("colour")
    for i, r in enumerate(results):
        wide = 1.0 if r["dims"][0] / r["dims"][1] >= 1.3 else 0.5
        res = min(1.0, r["native"][0] / 1920)
        prior = 0.06 if r["room"] in COVER_LIKELY else -0.1 if r["room"] in COVER_UNLIKELY else 0.0
        r["score"] = 0.35 * sharp[i] + 0.2 * colour[i] + 0.25 * r["m"]["expo"] + 0.1 * res + 0.1 * wide + prior
    max(results, key=lambda r: r["score"])["best"] = True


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
        skipped = 0

        def work(i):
            raw = raws[i]
            raws[i] = None                                           # free the download as soon as it is used
            if raw is None:
                return None
            try:
                before, after, warn, native, tilt = process_one(raw, opts)
                data = jpeg_bytes(after, 88)
                files = {"after": data, "thumb": jpeg_bytes(after, 80, 480),
                         "bview": jpeg_bytes(before, 82, 1400), "aview": jpeg_bytes(after, 84, 1400)}
                for kind, blob in files.items():
                    with open(os.path.join(d, f"{i}_{kind}.jpg"), "wb") as f:
                        f.write(blob)
                r = {"id": i, "tags": photos[i]["tags"], "room": room_of(photos[i]["tags"]), "warn": warn, "native": native,
                     "hash": ahash(after), "dims": list(after.size), "size": len(data), "tilt": tilt, "m": photo_metrics(after)}
            except Exception as e:
                print("photo failed:", repr(e))
                return None
            job["done"] += 1
            return r
        results = []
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
        rank_cover(results)
        if opts["organise"]:
            results = organise(results)
        job["items"] = [{"id": r["id"], "dims": r["dims"], "size": r["size"], "warn": r["warn"],
                         "tilt": r["tilt"] or None, "best": bool(r.get("best"))} for r in results]
        job["opts_label"] = opts["label"]
        job["dupes"], job["skipped"] = dupes, skipped
        job["state"] = "done"
    except UserError as e:
        job["state"], job["error"] = "error", str(e)
    except Exception as e:                                           # never leak internals
        print("job failed:", repr(e)); job["state"], job["error"] = "error", "Something went wrong while editing. Try again."
    finally:
        job["finished"] = time.time()


def build_zip(job, order):
    ids = [i["id"] for i in job["items"]]
    chosen = [i for i in order if i in ids] if order else ids
    if not chosen:
        return None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for n, i in enumerate(chosen, 1):
            with open(os.path.join(job["dir"], f"{i}_after.jpg"), "rb") as f:
                z.writestr(f"{n:02d}.jpg", f.read())
        info = {x["id"]: x for x in job["items"]}
        notes = [f"Edited from {job['url']}", f"{len(chosen)} photos, {job['opts_label']}.",
                 "Applied: colour-cast fix, levels, exposure, shadows and highlights, contrast, colour, clarity, sharpening; "
                 "tilt fixed only where it was clear; crop to the chosen shape.",
                 "All metadata (EXIF, location, camera) removed.", ""]
        for n, i in enumerate(chosen, 1):
            if info[i]["warn"]:
                notes.append(f"{n:02d}.jpg: {info[i]['warn']}")
        z.writestr("notes.txt", "\n".join(notes))
    return buf.getvalue()


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


def make_opts(body):
    ratio = {"3:2": 3 / 2, "4:3": 4 / 3, "16:9": 16 / 9}.get(body.get("shape", "3:2"), 1.5)
    width = {"1920": 1920, "1600": 1600, "1280": 1280}.get(str(body.get("width", "1920")), 1920)
    strength = body.get("strength", "balanced")
    if strength not in STRENGTH:
        strength = "balanced"
    crop = "blur" if body.get("tall") == "blur" else "smart"
    bright = body.get("bright", "brighter")
    if bright not in BRIGHT:
        bright = "brighter"
    return {"ratio": ratio, "width": width, "s": STRENGTH[strength], "lvl": BRIGHT[bright], "crop": crop,
            "organise": bool(body.get("organise", True)), "dedupe": bool(body.get("dedupe", True)),
            "straighten": bool(body.get("straighten", True)),
            "label": f"{body.get('shape', '3:2')} at up to {width}px wide (smaller originals are not enlarged), {strength} edit, {bright} look"}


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
        u = urllib.parse.urlparse(self.path); path = u.path
        if path in ("/", "/index.html"):
            import html as Hh
            with open(os.path.join(STATIC, "index.html"), "r", encoding="utf8") as f:
                page = f.read()
            for k, v in (("__BRAND_NAME__", Hh.escape(BRAND_NAME)), ("__BRAND_TAGLINE__", Hh.escape(BRAND_TAGLINE)), ("__BRAND_COLOR__", BRAND_COLOR)):
                page = page.replace(k, v)
            return self.send(200, page, "text/html; charset=utf-8")
        m = re.match(r"^/api/jobs/([0-9a-f]{16})(?:/(zip)|/img/(\d+)/(thumb|bview|aview))?$", path)
        if not m:
            return self.send(404, {"error": "Not found"})
        job = JOBS.get(m.group(1))
        if not job:
            return self.send(404, {"error": "This job expired. Paste the link again."})
        if m.group(2) is None and m.group(3) is None:
            out = {k: job.get(k) for k in ("state", "stage", "title", "total", "done", "error", "items", "dupes", "skipped")}
            return self.send(200, out)
        if job["state"] != "done":
            return self.send(409, {"error": "Not ready yet"})
        if m.group(2) == "zip":
            q = urllib.parse.parse_qs(u.query).get("order", [""])[0]
            order = [int(x) for x in q.split(",") if x.isdigit()][:200]
            data = build_zip(job, order)
            if data is None:
                return self.send(400, {"error": "Choose at least one photo."})
            slug = re.sub(r"[^a-z0-9]+", "-", (job.get("title") or "listing").lower()).strip("-")[:40] or "listing"
            return self.send(200, data, "application/zip", {"Content-Disposition": f'attachment; filename="{slug}-photos.zip"'})
        i = int(m.group(3))
        if i not in {x["id"] for x in job["items"]}:
            return self.send(404, {"error": "No such photo"})
        try:
            with open(os.path.join(job["dir"], f"{i}_{m.group(4) if m.group(4) != 'thumb' else 'thumb'}.jpg"), "rb") as f:
                return self.send(200, f.read(), "image/jpeg", {"Cache-Control": "private, max-age=1800"})
        except OSError:
            return self.send(404, {"error": "No such photo"})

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
            job = {"state": "working", "stage": "Starting", "title": None, "total": 0, "done": 0, "items": [], "url": url,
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
    print(f"{BRAND_NAME} on http://localhost:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
