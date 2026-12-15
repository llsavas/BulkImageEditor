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
BRAND_TAGLINE = os.environ.get("BRAND_TAGLINE", "Fotos melhores para o seu anúncio")
BRAND_COLOR = os.environ.get("BRAND_COLOR", "#D91E6B")
if not re.match(r"^#[0-9a-fA-F]{6}$", BRAND_COLOR):
    BRAND_COLOR = "#D91E6B"

JOBS, JOBS_LOCK = {}, threading.Lock()
import guides
guides.configure(os.environ.get("SUPABASE_URL", "https://txzbunjcbfsodcurlbsi.supabase.co"), os.environ.get("SUPABASE_KEY", ""))
GUIDE_HITS = {}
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
        raise UserError("Isso não parece um link.")
    host = (u.hostname or "").lower()
    m = ROOM_RE.match(u.path or "")
    if u.scheme not in ("http", "https") or not HOST_RE.match(host) or not m:
        raise UserError("Cole um link de anúncio no formato airbnb.com.br/rooms/123456789.")
    return m.group(1), f"https://www.airbnb.com/rooms/{m.group(1)}"


def http_get(url, limit, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
        if len(data) > limit:
            raise UserError("Um arquivo veio maior do que o esperado, então parei.")
        return data, r.geturl()


def fetch_listing(url):
    t, p, _ = fetch_listing_full(url)
    return t, p


def fetch_listing_full(url):
    try:
        data, final = http_get(url, MAX_PAGE_BYTES)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise UserError("O Airbnb diz que esse anúncio não existe. Confira o link.")
        raise UserError(f"O Airbnb não deixou carregar a página do anúncio (erro {e.code}). Tente de novo em um minuto.")
    except UserError:
        raise
    except Exception:
        raise UserError("Não consegui acessar o Airbnb. Tente de novo em um minuto.")
    if not HOST_RE.match((urllib.parse.urlparse(final).hostname or "").lower()):
        raise UserError("O Airbnb me levou a um lugar inesperado, então parei.")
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
        raise UserError("Não encontrei fotos nessa página. O Airbnb pode ter mudado a página ou me bloqueado.")
    return title or "Airbnb listing", photos[:MAX_PHOTOS], listing_details(html)


def listing_details(page):
    """What the Airbnb page itself says: description, house rules, amenities, check-in hints, city and coordinates.
    Never invents anything: a field that is not on the page stays empty."""
    out = {"welcome": "", "facts": [], "about": "", "building": [], "rules": [], "house": [], "checkin_text": [], "area": "", "geo": "", "host_id": "", "guide_id": ""}
    m = re.search(r'"hostId":"(\d{3,20})"', page)
    out["host_id"] = m.group(1) if m else ""
    m = re.search(r'/guidebooks/(\d{3,20})', page)
    out["guide_id"] = m.group(1) if m else ""
    dec = json.JSONDecoder()

    def obj_at(i):
        return dec.raw_decode(page[i:])[0]
    try:
        m = re.search(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S)
        if m:
            ld = json.loads(m.group(1))
            desc = re.sub(r"\s+", " ", str(ld.get("description") or "")).strip()
            out["welcome"] = desc[:600]
            out["area"] = str((ld.get("address") or {}).get("addressLocality") or "")[:100]
            if isinstance(ld.get("latitude"), (int, float)) and isinstance(ld.get("longitude"), (int, float)):
                out["geo"] = f"{ld['latitude']:.4f},{ld['longitude']:.4f}"
    except Exception:
        pass
    try:
        i = page.index('"rules":{"__typename":"StaysPdpRuleDetails"')
        r = obj_at(page.index("{", i + 7))
        for g in r.get("groupItems") or []:
            for it in g.get("items") or []:
                t = (it.get("title") or "").strip()
                d = ((it.get("description") or {}).get("text") or "").strip() if isinstance(it.get("description"), dict) else ""
                if t:
                    out["rules"].append(f"{t}: {d}" if d and len(d) < 80 else t)
    except Exception:
        pass
    try:
        m = re.search(r'"overview":\{"__typename":"StaysPdpOverview","title":"[^"]*","items":(\[[^\]]*\])', page)
        out["facts"] = json.loads(m.group(1)) if m else []
    except Exception:
        out["facts"] = []
    out["about"] = out["welcome"]
    try:
        seen = set()
        for m in re.finditer(r'\{"__typename":"AmenityItemsGroup"', page):
            g = obj_at(m.start())
            if g.get("id") in seen:
                continue
            seen.add(g.get("id"))
            have = [a for a in g.get("amenities") or [] if a.get("available") and a.get("title")]
            if not have or not g.get("title") or "incluso" in g["title"].lower() or "not included" in g["title"].lower():
                continue
            names = [re.sub(r"^Other\s+|\s+Other$", "", a["title"]).strip() for a in have][:14]
            for a in have:
                tl = a["title"].lower()
                for key, word in (("piscina", "piscina"), ("academia", "academia"), ("estacionamento", "garagem"), ("garagem", "garagem"), ("elevador", "elevador")):
                    if key in tl and word not in out["building"]:
                        out["building"].append(word)
            out["house"].append(f"{g.get('title')}: " + ", ".join(names))
            for a in have:
                sub = ((a.get("subtitle") or {}).get("text") or "").strip()
                if sub and any(k in a["title"].lower() for k in ("teclado", "caixa", "fechadura", "porteiro", "check-in")):
                    out["checkin_text"].append(f"{a['title']}: {sub}")
    except Exception:
        pass
    return out


def listing_extras(det):
    """Public pages linked from the listing: the host's profile (name, photo) and the host's own guidebook (places to eat, see...)."""
    out = {"host_name": "", "host_photo": "", "places": []}

    def host():
        if not det.get("host_id"):
            return
        d, f = http_get(f"https://pt.airbnb.com/users/show/{det['host_id']}", MAX_PAGE_BYTES, timeout=25)
        t = d.decode("utf8", "replace")
        m = re.search(r'"smartName":"([^"]{1,60})","displayFirstName":"[^"]*","isSuperhost":(?:true|false),"profilePictureUrl":"(https://a0\.muscache\.com/[^"?]+)', t)
        if m:
            out["host_name"], out["host_photo"] = json.loads('"' + m.group(1) + '"'), m.group(2)

    def book():
        if not det.get("guide_id"):
            return
        d, f = http_get(f"https://pt.airbnb.com/s/guidebooks?refinement_paths[]=/guidebooks/{det['guide_id']}", 6 * 1024 * 1024, timeout=30)
        t = d.decode("utf8", "replace")
        dec = json.JSONDecoder()
        per = {}
        for m in re.finditer(r'\{"__typename":"DoraExploreV3GuidebookThemedListsSection"', t):
            try:
                sec, _ = dec.raw_decode(t[m.start():])
            except Exception:
                continue
            title = (sec.get("title") or "").lower()
            cat = ("eat" if re.search(r"food|comer|comida|restaur|caf[eé]|bar|gastro", title) else
                   "shop" if re.search(r"shop|compra|mercad|loja", title) else
                   "see" if re.search(r"sight|visit|passeio|parque|pra[cç]a|atra|atividade|museu|cultura|igreja|turis", title) else "other")
            for it in sec.get("items") or []:
                name = str(it.get("name") or "").strip()
                if name:
                    c2 = ("shop" if re.search(r"shopping|floricult|loja", name, re.I) else
                          "see" if re.search(r"skate|parque|praia|museu|est[aá]dio|igreja|church|wake|santu[aá]rio|pra[cç]a|casa de cultura|funda[cç][aã]o|cais", name, re.I) else cat)
                    per.setdefault(c2, []).append({"cat": c2, "name": name[:100], "note": str(it.get("tip") or "").strip()[:240],
                                                    "geo": f"{float(it['latString']):.5f},{float(it['lngString']):.5f}" if it.get("latString") and it.get("lngString") else "",
                                                    "n": int(it.get("recommendationsCount") or 0)})
        for cat, items in per.items():
            items.sort(key=lambda x: -x["n"])
            out["places"] += [{k: v for k, v in x.items() if k != "n"} for x in items[:8]]

    with ThreadPoolExecutor(2) as ex:
        for fu in [ex.submit(host), ex.submit(book)]:
            try:
                fu.result()
            except Exception as e:
                print("extras failed:", type(e).__name__)
    return out


def reverse_area(geo):
    """Neighbourhood and city from the listing's (approximate) coordinates, using OpenStreetMap's free reverse geocoder."""
    try:
        lat, lon = geo.split(",")
        req = urllib.request.Request(f"https://nominatim.openstreetmap.org/reverse?format=jsonv2&zoom=16&accept-language=pt-BR&lat={float(lat)}&lon={float(lon)}",
                                     headers={"User-Agent": "ListingPolisher-guest-guide/1.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            a = json.loads(r.read()).get("address") or {}
        nb = a.get("suburb") or a.get("neighbourhood") or a.get("city_district") or a.get("quarter") or ""
        city = a.get("city") or a.get("town") or a.get("municipality") or a.get("village") or ""
        return str(nb)[:80], str(city)[:80]
    except Exception as e:
        print("reverse geocode failed:", type(e).__name__)
        return "", ""


def build_welcome(d):
    """A friendly welcome text made only from facts found on the listing page (no invention)."""
    host = d.get("host_name") or ""
    p1 = "Olá, seja bem-vindo ao nosso apartamento!" + (f" Eu sou o {host}, seu anfitrião." if host else "")
    bits = []
    place = d.get("area") or ""
    if d.get("neighborhood") and d.get("city"):
        place = f"no bairro {d['neighborhood']}, em {d['city']}"
    elif place:
        place = f"em {place}"
    facts = [f for f in d.get("facts") or [] if isinstance(f, str)]
    cap = next((f for f in facts if "hóspede" in f), "")
    rest = [f for f in facts if f != cap and "banheiro" not in f]
    s = "O apartamento"
    if place:
        s += f" fica {place}"
    if cap:
        m = re.match(r"(\d+)", cap)
        s += (", " if place else " ") + (f"recebe até {m.group(1)} hóspedes" if m else f"tem espaço para {cap}")
    if rest:
        s += (" e" if (place or cap) else "") + " tem " + ", ".join(rest[:-1]) + (" e " if len(rest) > 1 else "") + rest[-1]
    if d.get("building"):
        b = d["building"]
        s += (", " if len(s) > 14 else " ") + "em um prédio com " + ", ".join(b[:-1]) + (" e " if len(b) > 1 else "") + b[-1]
    if len(s) > 14:
        bits.append(s + ".")
    return "\n".join([p1] + bits)


def download_photo(photo):
    # Airbnb serves at most 1200px by default and upscales to any width you ask for, so ask only for widths
    # the photo really has (its true size is listed on the page). Small photos are never inflated.
    url, native = photo["url"], photo.get("native") or 0
    width = next((w for w in (2560, 1920, 1440) if native >= w), None)
    data, final = http_get(url + (f"?im_w={width}" if width else ""), MAX_IMG_BYTES, timeout=45)
    if (urllib.parse.urlparse(final).hostname or "") != "a0.muscache.com":
        raise UserError("Servidor de fotos inesperado.")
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


# ---------- optional AI tidy-up (Gemini) with a paywall: first photo free, the rest unlock with a code ----------
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = re.sub(r"[^A-Za-z0-9._-]", "", os.environ.get("OPENAI_MODEL", "gpt-image-2")) or "gpt-image-2"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
AI_ENABLED = bool(OPENAI_API_KEY or GEMINI_API_KEY)
GEMINI_MODELS = [re.sub(r"[^A-Za-z0-9._-]", "", m) for m in
                 os.environ.get("GEMINI_MODEL", "gemini-3-pro-image-preview,gemini-2.5-flash-image").split(",") if m.strip()]
GEMINI_MODEL = GEMINI_MODELS[0] if GEMINI_MODELS else "gemini-2.5-flash-image"
PAY_URL = os.environ.get("PAY_URL", "").strip()
if not PAY_URL.startswith("https://"):
    PAY_URL = ""
UNLOCK_ENABLED = os.environ.get("UNLOCK_ENABLED", "0") == "1"      # off: only the first photo is ever processed
UNLOCK_CODES = {c.strip() for c in os.environ.get("UNLOCK_CODES", "").split(",") if c.strip()}
ADMIN_CODE = os.environ.get("ADMIN_CODE", "").strip()                # master code: unlimited uses, set only in Render
ADMIN_TIDY_MAX = int(os.environ.get("ADMIN_TIDY_MAX", "60"))
COUPONS_ON = UNLOCK_ENABLED or bool(ADMIN_CODE) or bool(UNLOCK_CODES)
USED_CODES, CODE_FAILS = set(), {}
TIDY_PAID_MAX = int(os.environ.get("TIDY_PAID_MAX", "15"))         # AI edits per unlocked listing
TIDY_FREE_PER_IP_DAY = int(os.environ.get("TIDY_FREE_PER_IP_DAY", "3"))
TIDY_SLOTS = threading.Semaphore(3)
TIDY_FREE_HITS = {}
TIDY_PROMPT = 'Melhore esta fotografia imobiliária para um anúncio premium no Airbnb, utilizando técnicas profissionais de edição fotográfica, sem descaracterizar o ambiente original.\n\nIluminação e exposição\n- Aumente a luminosidade de maneira equilibrada e natural.\n- Recupere detalhes nas sombras e controle as áreas superexpostas.\n- Equilibre a iluminação artificial com a luz natural.\n- Preserve a vista real da janela.\n\nCores e texturas\n- Corrija o balanço de branco, eliminando tons excessivamente azulados ou amarelados.\n- Preserve as cores originais das paredes, móveis e decoração.\n- Utilize saturação moderada e contraste equilibrado.\n- Realce as texturas naturais dos materiais sem exagerar na nitidez.\n\nOrganização e apresentação\n- Alise a roupa de cama, removendo vincos e amassados excessivos.\n- Organize os travesseiros e as toalhas de maneira elegante e natural, seguindo padrões de hotelaria.\n- Corrija pequenas desorganizações visuais, sem adicionar objetos decorativos inexistentes.\n\nComposição fotográfica\n- Corrija suavemente a perspectiva e as linhas verticais, como se a fotografia tivesse sido realizada por um fotógrafo profissional utilizando tripé.\n- Preserve as proporções, dimensões e o enquadramento horizontal original.\n- Não aumente artificialmente o tamanho do ambiente ou dos móveis.\n\nResultado esperado\nUma fotografia clara, convidativa, sofisticada e autêntica, otimizada para aumentar o interesse e o CTR do anúncio no Airbnb.\nO resultado deve parecer uma fotografia real editada profissionalmente no Adobe Lightroom, e não uma imagem gerada por inteligência artificial.\nNão redesenhe o apartamento, não altere sua arquitetura, não substitua móveis, não invente comodidades e não aplique efeitos exagerados de HDR.\n\nDevolva apenas a fotografia editada, na mesma proporção da original.'


def _gemini_request(model, b64, size, modalities, prompt):
    cfg = {"responseModalities": modalities}
    if size:
        cfg["imageConfig"] = {"imageSize": size}
    body = json.dumps({"contents": [{"parts": [{"text": prompt}, {"inline_data": {"mime_type": "image/jpeg", "data": b64}}]}],
                       "generationConfig": cfg}).encode()
    base = os.environ.get("GEMINI_BASE", "https://generativelanguage.googleapis.com")
    req = urllib.request.Request(f"{base}/v1beta/models/{model}:generateContent", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read(60_000_000))


def gemini_tidy(jpeg, prompt=None):
    prompt = prompt or TIDY_PROMPT
    """Send one photo to Gemini and return the edited PIL image. The key travels only in a header, never in logs or URLs.
    Tries the best model first and quietly falls back (unknown model, or a setting the model does not accept)."""
    import base64
    b64 = base64.b64encode(jpeg).decode()
    attempts = []
    for m in GEMINI_MODELS or ["gemini-2.5-flash-image"]:
        pro = "pro" in m
        attempts += [(m, "2K" if pro else None, ["IMAGE"]), (m, None, ["TEXT", "IMAGE"])]
    data, last = None, None
    for model, size, modal in attempts:
        try:
            data = _gemini_request(model, b64, size, modal, prompt)
            break
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read(20000)).get("error", {})
            except Exception:
                err = {}
            detail = " ".join(str(err.get("message", "")).split())[:300]
            print("gemini http", e.code, model, err.get("status"), detail)         # the key is never part of this message
            last = (e.code, err, detail)
            if e.code in (400, 404):                  # model unknown or setting not accepted: try the next combination
                continue
            break
        except Exception as e:
            print("gemini failed:", type(e).__name__)
            raise UserError("A IA não respondeu a tempo. Tente de novo.")
    if data is None:
        code, err, detail = last or (0, {}, "")
        low = detail.lower()
        if code == 429 or err.get("status") == "RESOURCE_EXHAUSTED":
            if "limit: 0" in low or "billing" in low or "free" in low:
                raise UserError("O Google recusou: essa chave não tem cota para imagens (limite 0). Ative o faturamento do projeto no Google AI Studio e tente de novo.")
            raise UserError("O Google diz que a cota foi excedida. Espere um minuto e tente de novo. Se continuar, verifique o faturamento da chave. (" + detail[:120] + ")")
        if code in (400, 403) and ("api key" in low or "permission" in low or "billing" in low):
            raise UserError("O Google recusou a chave ou o projeto: " + detail[:160])
        if code == 404:
            raise UserError("Nenhum modelo de imagem foi encontrado. Ajuste GEMINI_MODEL no Render.")
        raise UserError("A IA não conseguiu agora (erro %s). %s" % (code, detail[:140]))
    for cand in data.get("candidates", []):
        for part in (cand.get("content") or {}).get("parts", []):
            blob = part.get("inlineData") or part.get("inline_data")
            if blob and blob.get("data"):
                return Image.open(io.BytesIO(base64.b64decode(blob["data"]))).convert("RGB")
    raise UserError("A IA não devolveu uma imagem para essa foto. Tente de novo ou use outra.")



def _multipart(fields, files):
    boundary = "----polish" + secrets.token_hex(12)
    out = []
    for k, v in fields.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, (fn, ctype, data) in files.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fn}"\r\nContent-Type: {ctype}\r\n\r\n'.encode() + data + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def openai_tidy(jpeg, prompt=None):
    prompt = prompt or TIDY_PROMPT
    """Edit one photo with OpenAI's image model. The key travels only in a header. Tries the richest request first and
    falls back to the minimal one if the API rejects an option."""
    import base64
    base = os.environ.get("OPENAI_BASE", "https://api.openai.com")
    ladders = [{"quality": "high", "input_fidelity": "high"}, {"quality": "high"}, {}]
    last = None
    for extra in ladders:
        fields = {"model": OPENAI_MODEL, "prompt": prompt, "n": "1", **extra}
        body, ctype = _multipart(fields, {"image[]": ("photo.jpg", "image/jpeg", jpeg)})
        req = urllib.request.Request(f"{base}/v1/images/edits", data=body, method="POST",
                                     headers={"Content-Type": ctype, "Authorization": "Bearer " + OPENAI_API_KEY})
        try:
            with urllib.request.urlopen(req, timeout=240) as r:
                data = json.loads(r.read(60_000_000))
            for item in data.get("data", []):
                if item.get("b64_json"):
                    return Image.open(io.BytesIO(base64.b64decode(item["b64_json"]))).convert("RGB")
            raise UserError("A IA não devolveu uma imagem para essa foto. Tente de novo.")
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read(20000)).get("error", {})
            except Exception:
                err = {}
            detail = " ".join(str(err.get("message", "")).split())[:300]
            print("openai http", e.code, err.get("code"), detail)                # the key is never part of this message
            last = (e.code, err, detail)
            if e.code == 400:
                continue
            break
        except UserError:
            raise
        except Exception as e:
            print("openai failed:", type(e).__name__)
            raise UserError("A IA não respondeu a tempo. Tente de novo.")
    code, err, detail = last or (0, {}, "")
    low = detail.lower()
    if code == 401:
        raise UserError("A OpenAI recusou a chave. Confira a OPENAI_API_KEY no Render.")
    if code == 403 and ("verif" in low or "organization" in low):
        raise UserError("A OpenAI exige verificação da organização para esse modelo: " + detail[:140])
    if code == 429 or err.get("code") in ("insufficient_quota", "billing_hard_limit_reached"):
        raise UserError("A conta da OpenAI está sem crédito ou no limite. Adicione crédito em platform.openai.com e tente de novo.")
    if code == 404:
        raise UserError("O modelo %s não foi encontrado na sua conta. Ajuste OPENAI_MODEL no Render." % OPENAI_MODEL)
    raise UserError("A IA não conseguiu agora (erro %s). %s" % (code, detail[:140]))


# Intensity: "enhanced" is the owner's prompt, untouched. The other two only add a short extra block before the last line.
STYLES = {"natural": 0.0, "enhanced": 0.4, "intense": 0.9}          # strength of the classical finishing step per style
_STYLE_EXTRA = {
    "natural": "\n\nIntensidade desta edição: SUTIL. Faça apenas correções discretas de luz, balanço de branco e organização; "
               "a foto deve ficar muito próxima da original, apenas mais limpa.",
    "intense": "\n\nIntensidade desta edição: FORTE. Deixe o ambiente bem mais luminoso e arejado, com sombras abertas, "
               "janelas com a vista visível (recupere o céu e a paisagem estourados), cores vivas porém reais, contraste limpo e "
               "aparência de fotografia profissional de revista. Mantenha as cores de paredes, roupa de cama e móveis, "
               "brancos neutros, e não adicione nem remova objetos fixos.",
}


def style_prompt(style):
    extra = _STYLE_EXTRA.get(style)
    if not extra:
        return TIDY_PROMPT
    tail = "\n\nDevolva apenas a fotografia editada"
    head, sep, rest = TIDY_PROMPT.partition(tail)
    return head + extra + sep + rest


def ai_tidy(jpeg, style="enhanced"):
    pr = style_prompt(style)
    return openai_tidy(jpeg, pr) if OPENAI_API_KEY else gemini_tidy(jpeg, pr)


def finish(img, style):
    """Classical, deterministic last touch after the AI: gentle shadow/highlight balance, contrast, colour and clarity,
    plus a small tilt correction when the horizon/verticals lean slightly. Never changes the picture's shape."""
    k = STYLES.get(style, 0.4)
    if k <= 0:
        return img
    try:
        out = enhance(img, k, 1)
        tilt = estimate_tilt(out)
        if 0.4 <= abs(tilt) <= 2.5 and k >= 0.4:
            out = straighten(out, tilt)
            if out.size != img.size:
                out = out.resize(img.size, Image.LANCZOS)
        return out
    except Exception as e:
        print("finish skipped:", type(e).__name__)
        return img


def do_tidy(job, i):
    """AI-tidy one photo of a finished job. Raises UserError with a message that is safe to show."""
    src_path = os.path.join(job["dir"], f"{i}_before.jpg")
    if not os.path.exists(src_path):
        src_path = os.path.join(job["dir"], f"{i}_after.jpg")
    with open(src_path, "rb") as f:
        src = f.read()
    ref = Image.open(io.BytesIO(src))
    with TIDY_SLOTS:
        out = ai_tidy(src, job.get("style", "enhanced"))
    ra, oa = ref.width / ref.height, out.width / out.height
    if abs(oa - ra) / ra > 0.15:
        raise UserError("A IA mudou o enquadramento da foto, então descartei. Tente de novo.")
    if abs(oa - ra) / ra > 0.02:                                      # small difference: trim the edges to the original shape
        if oa > ra:
            w = round(out.height * ra); x = (out.width - w) // 2; out = out.crop((x, 0, x + w, out.height))
        else:
            h = round(out.width / ra); y = (out.height - h) // 2; out = out.crop((0, y, out.width, y + h))
    if out.width > ref.width:
        out = out.resize(ref.size, Image.LANCZOS)
    out = finish(out, job.get("style", "enhanced"))
    with open(os.path.join(job["dir"], f"{i}_tidy.jpg"), "wb") as f:
        f.write(jpeg_bytes(out, 90))
    with open(os.path.join(job["dir"], f"{i}_tview.jpg"), "wb") as f:
        f.write(jpeg_bytes(out, 84, 1400))
    if i not in job["tidy"]:
        job["tidy"].append(i)
    return list(out.size)


# ---------- outdoor look: blue sky, livelier water and greenery (no AI, nothing is added to the scene) ----------

def _noise(h, w, rng, cells):
    """Smooth value noise in [0,1]: a small random grid scaled up."""
    g = rng.random((cells[1] + 2, cells[0] + 2)).astype(np.float32)
    im = Image.fromarray((g * 255).astype(np.uint8)).resize((w, h), Image.BICUBIC)
    return np.asarray(im, np.float32) / 255.0


def find_sky(img):
    """Return (mask at full size, 0..1) of a dull, overcast sky that touches the top edge, else (None, 0).
    Per column, the sky is the smooth run from the top edge down to the first real edge (skyline, trees, roof).
    Only grey/white overcast skies are replaced; blue, sunset or dusk skies are left alone."""
    w0, h0 = img.size
    sw = 400
    sm = img.resize((sw, max(8, round(h0 * sw / w0))), Image.BILINEAR)
    a = np.asarray(sm, np.float32) / 255.0
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mx, mn = a.max(-1), a.min(-1)
    sat = (mx - mn) / (mx + 1e-4)
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    # edge strength from a lightly smoothed luminance (clouds are soft, skylines are sharp)
    sl = np.asarray(Image.fromarray((lum * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.2)), np.float32) / 255
    gy, gx = np.gradient(sl)
    grad = np.hypot(gx, gy)
    # sky is grey, white or bluish: never pink/red/yellow (flowers, roofs, walls) and never green
    cand = (lum > 0.45) & (sat < 0.22) & (b >= r - 0.03) & (g <= b + 0.03) & (grad < 0.12)
    cand_img = Image.fromarray((cand * 255).astype(np.uint8))
    cur = np.zeros_like(cand)
    cur[:2] = cand[:2]                                           # seeds: the top edge
    grow = Image.fromarray((cur * 255).astype(np.uint8))
    cmask = np.asarray(cand_img) > 0
    for _ in range(sm.height):                                   # grow downwards/sideways through sky-like pixels
        nxt = np.asarray(grow.filter(ImageFilter.MaxFilter(3))) > 0
        nxt &= cmask
        if nxt.sum() == (np.asarray(grow) > 0).sum():
            break
        grow = Image.fromarray((nxt * 255).astype(np.uint8))
    run = (np.asarray(grow) > 0).astype(np.float32)
    run = np.asarray(Image.fromarray((run * 255).astype(np.uint8)).filter(ImageFilter.MedianFilter(5)), np.float32) / 255
    sky_px = run > 0.5
    frac = float(sky_px.mean())
    if frac < 0.05 or float(sky_px.any(0).mean()) < 0.5:
        return None, 0.0
    top = slice(0, max(4, sm.height // 3))
    if float((((b - r) > 0.12) & (sat > 0.2))[top].mean()) > 0.06:         # real blue up there: already a nice sky
        return None, 0.0
    # dull sky only: low colour, bright, not warm (sunset)
    if float(np.median(sat[sky_px])) > 0.13 or float(np.median(lum[sky_px])) < 0.6 or float(np.median((r - b)[sky_px])) > 0.03:
        return None, 0.0
    # outdoor check: real greenery below the sky (a blue bed or sofa must not count as "water"), and the sky
    # must not swallow most of the picture (a ceiling and walls are smooth, grey and bright too)
    below = ~sky_px
    greenery = (g > r + 0.03) & (g > b + 0.01) & (sat > 0.10)
    if float((greenery & below).mean()) < 0.06 or frac > 0.5:
        return None, 0.0
    m = Image.fromarray((run * 255).astype(np.uint8)).resize((w0, h0), Image.BILINEAR)
    m = m.filter(ImageFilter.MaxFilter(3 if w0 < 1000 else 5)).filter(ImageFilter.GaussianBlur(max(1.2, w0 / 800)))
    return np.asarray(m, np.float32) / 255.0, frac


def make_sky(h, w, horizon, seed):
    rng = np.random.default_rng(seed)
    t = np.linspace(0, 1, h, dtype=np.float32)[:, None]
    t = np.clip(t / max(horizon, 0.2), 0, 1)
    top = np.array([0.20, 0.47, 0.84], np.float32)
    low = np.array([0.62, 0.82, 0.96], np.float32)
    sky = top[None, None, :] * (1 - t[..., None]) + low[None, None, :] * t[..., None]
    sky = np.broadcast_to(sky, (h, w, 3)).copy()
    # soft clouds: large + small noise, thresholded
    ar = max(1.0, w / h)
    n = 0.55 * _noise(h, w, rng, (round(5 * ar), 5)) + 0.30 * _noise(h, w, rng, (round(11 * ar), 11)) + 0.15 * _noise(h, w, rng, (round(24 * ar), 24))
    cl = np.clip((n - 0.55) * 3.2, 0, 1) ** 1.3 * 0.8
    cl *= np.clip(1.1 - t[..., 0:1] * 0.6, 0, 1)                # a bit thinner near the horizon
    sky = sky * (1 - 0.85 * cl[..., None]) + 0.97 * 0.85 * cl[..., None]
    return sky


def outdoor_look(img, strength=1.0):
    """Blue sky (only on outdoor photos with a dull sky), plus livelier pool/sea water and greenery.
    Returns the new image and a flag saying whether the sky was replaced."""
    a = np.asarray(img, np.float32) / 255.0
    h, w = a.shape[:2]
    mask, frac = find_sky(img)
    swapped = mask is not None
    if swapped:
        # keep the real lighting of the sky: use its original brightness only to modulate the new sky slightly
        horizon = min(1.0, max(0.3, float((mask > 0.5).any(1).nonzero()[0].max() + 1) / h))
        sky = make_sky(h, w, horizon, seed=w * 7 + h)
        m = mask[..., None]
        a = a * (1 - m) + sky * m
    # water and greenery: selective saturation boost in HSV, applied in strips to keep memory low
    out = np.empty((h, w, 3), np.uint8)
    cur = Image.fromarray((np.clip(a, 0, 1) * 255).astype(np.uint8))
    hsv = np.asarray(cur.convert("HSV"), np.float32).copy()
    H = hsv[..., 0] * (360 / 255.0)
    S = hsv[..., 1] / 255.0
    V = hsv[..., 2] / 255.0
    water = np.exp(-((H - 188) / 22.0) ** 2) * np.clip((S - 0.12) / 0.25, 0, 1)
    green = np.exp(-((H - 105) / 38.0) ** 2) * np.clip((S - 0.15) / 0.25, 0, 1)
    if swapped:
        water *= (1 - mask)                                      # do not touch the new sky
    k = strength
    S2 = S * (1 + (0.30 * water + 0.18 * green) * k)
    V2 = V * (1 + 0.05 * water * k)
    hsv[..., 1] = np.clip(S2, 0, 1) * 255
    hsv[..., 2] = np.clip(V2, 0, 1) * 255
    res = Image.fromarray(hsv.astype(np.uint8), "HSV").convert("RGB")
    return res, swapped


def process_one(raw, opts):
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    sw, sh = img.size
    if opts.get("raw"):
        # no edits of any kind here: the look is left entirely to the AI step. Only orientation and a size cap.
        if img.width > opts["width"]:
            img = img.resize((opts["width"], round(img.height * opts["width"] / img.width)), Image.LANCZOS)
        warn = f"Original pequeno ({sw}×{sh}). O Airbnb pede pelo menos 1024×683." if (sw < 1024 or sh < 683) else None
        return img, img, warn, (sw, sh), 0.0, False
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
    sky = False
    if opts.get("outdoor", True):
        out, sky = outdoor_look(out, min(1.3, opts["s"]))
    out = out.filter(ImageFilter.UnsharpMask(radius=1.1, percent=int(40 * opts["s"]), threshold=3))
    warn = None
    if sw < 1024 or sh < 683:
        warn = f"Original pequeno ({sw}×{sh}). O Airbnb pede pelo menos 1024×683."
    return img, out, warn, (sw, sh), tilt, sky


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
        job["stage"] = "Lendo o anúncio"
        title, photos = fetch_listing(url)
        job["title"], job["total"] = title, len(photos)
        # Only the first photo is edited. The others are just small teasers (served blurred, never edited, never in the ZIP).
        job["stage"] = "Baixando as fotos"
        job["photos_meta"], job["opts"] = photos, opts

        def teaser(i):
            try:
                u = photos[i]["url"] + "?im_w=720"
                raw, final = http_get(u, MAX_IMG_BYTES, timeout=30)
                if (urllib.parse.urlparse(final).hostname or "") != "a0.muscache.com":
                    raise UserError("x")
                im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
            except Exception:
                im = Image.new("RGB", (480, 320), (200, 204, 212))
            with open(os.path.join(d, f"{i}_thumb.jpg"), "wb") as f:
                f.write(jpeg_bytes(im, 60, 480))

        free_i, first_raw = None, None
        for i in range(min(len(photos), 4)):                          # normally the very first photo works
            raw = _safe(download_photo, photos[i])
            if raw:
                free_i, first_raw = i, raw
                break
        if free_i is None:
            raise UserError("Encontrei as fotos, mas não consegui baixá-las. Tente de novo em um minuto.")
        others = [i for i in range(len(photos)) if i != free_i]
        with ThreadPoolExecutor(6) as ex:
            list(ex.map(teaser, others))
        job["stage"] = "Editando as fotos"
        before, after, warn, native, tilt, sky = process_one(first_raw, opts)
        first_raw = None
        data = jpeg_bytes(after, 88)
        files = {"after": data, "thumb": jpeg_bytes(after, 80, 480), "before": jpeg_bytes(before, 92),
                 "bview": jpeg_bytes(before, 82, 1400), "aview": jpeg_bytes(after, 84, 1400)}
        for kind, blob in files.items():
            with open(os.path.join(d, f"{free_i}_{kind}.jpg"), "wb") as f:
                f.write(blob)
        job["done"] = 1
        job["items"] = [{"id": i, "dims": list(after.size) if i == free_i else [0, 0], "size": len(data) if i == free_i else 0,
                         "warn": warn if i == free_i else None, "tilt": (tilt or None) if i == free_i else None,
                         "sky": bool(sky) if i == free_i else False, "best": False} for i in [free_i] + [x for x in range(len(photos)) if x != free_i]]
        job["opts_label"] = opts["label"]
        job["dupes"], job["skipped"] = 0, 0
        job["total"] = len(photos)
        job["free_id"] = job["items"][0]["id"] if job["items"] else None
        if AI_ENABLED and job["free_id"] is not None:
            job["stage"] = "Arrumando a primeira foto com IA"
            now = time.time()
            with JOBS_LOCK:
                hits = [t for t in TIDY_FREE_HITS.get(job.get("ip", ""), []) if now - t < 86400]
                over = len(hits) >= TIDY_FREE_PER_IP_DAY
                if not over:
                    TIDY_FREE_HITS[job.get("ip", "")] = hits + [now]
                    job["tidy_tries"] += 1
            if over:
                job["ai_error"] = "Limite diário de testes grátis atingido. Volte amanhã."
            else:
                try:
                    do_tidy(job, job["free_id"])
                except UserError as e:
                    job["ai_error"] = str(e)
                    job["tidy_tries"] = max(0, job["tidy_tries"] - 1)
                except Exception as e:
                    print("auto tidy failed:", type(e).__name__)
                    job["ai_error"] = "Algo deu errado na IA. A foto segue sem IA."
                    job["tidy_tries"] = max(0, job["tidy_tries"] - 1)
        job["state"] = "done"
    except UserError as e:
        job["state"], job["error"] = "error", str(e)
    except Exception as e:                                           # never leak internals
        print("job failed:", repr(e)); job["state"], job["error"] = "error", "Algo deu errado na edição. Tente de novo."
    finally:
        job["finished"] = time.time()


UPLOAD_MAX = 10
UPLOAD_MAX_BYTES = 12 * 1024 * 1024
UPLOAD_AI_PER_IP_DAY = int(os.environ.get("UPLOAD_AI_PER_IP_DAY", "10"))   # AI-improved uploaded photos per IP per day
UPLOAD_HITS = {}


def run_upload_job(job, opts):
    """Photos uploaded by the user: every one of them is improved (up to UPLOAD_MAX)."""
    d = job["dir"]
    try:
        paths = job["raws"]
        job["stage"] = "Editando as fotos"
        items = []
        for i, pth in enumerate(paths):
            with open(pth, "rb") as f:
                raw = f.read()
            before, after, warn, native, tilt, sky = process_one(raw, opts)
            raw = None
            data = jpeg_bytes(after, 88)
            files = {"after": data, "thumb": jpeg_bytes(after, 80, 480), "before": jpeg_bytes(before, 92),
                     "bview": jpeg_bytes(before, 82, 1400), "aview": jpeg_bytes(after, 84, 1400)}
            for kind, blob in files.items():
                with open(os.path.join(d, f"{i}_{kind}.jpg"), "wb") as f:
                    f.write(blob)
            items.append({"id": i, "dims": list(after.size), "size": len(data), "warn": warn, "tilt": None, "sky": False, "best": False})
            job["done"] = i + 1
        job["opts_label"] = opts["label"]
        job["dupes"], job["skipped"] = 0, 0
        job["total"] = len(items)
        job["free_id"] = 0
        job["items"] = items
        job["ai_done"] = 0
        job["ai_errors"] = {}
        if AI_ENABLED and items:
            job["stage"] = "Arrumando a primeira foto com IA"
            now = time.time()
            with JOBS_LOCK:
                hits = [t for t in UPLOAD_HITS.get(job["ip"], []) if now - t < 86400]
                room = max(0, UPLOAD_AI_PER_IP_DAY - len(hits))
                todo = [it["id"] for it in items][:room]
                UPLOAD_HITS[job["ip"]] = hits + [now] * len(todo)
                job["tidy_tries"] += len(todo)
            for it in items[room:]:
                job["ai_errors"][it["id"]] = "Limite diário de fotos melhoradas atingido. Volte amanhã."

            def one(i):
                try:
                    do_tidy(job, i)
                except UserError as e:
                    job["ai_errors"][i] = str(e)
                except Exception as e:
                    print("upload tidy failed:", type(e).__name__)
                    job["ai_errors"][i] = "Algo deu errado ao melhorar esta foto. Tente de novo."
                if i in job["ai_errors"]:
                    job["tidy_tries"] = max(0, job["tidy_tries"] - 1)
                job["ai_done"] += 1
            with ThreadPoolExecutor(3) as ex:
                list(ex.map(one, todo))
        job["state"] = "done"
    except UserError as e:
        job["state"], job["error"] = "error", str(e)
    except Exception as e:
        print("upload job failed:", repr(e)); job["state"], job["error"] = "error", "Algo deu errado na edição. Tente de novo."
    finally:
        job["finished"] = time.time()


def ai_translate(src):
    """Translate the host's guide text into English and Spanish with whichever AI key is set. Returns {'en':..., 'es':...} or raises."""
    prompt = ("Translate the JSON values below from Brazilian Portuguese into English (key 'en') and Spanish (key 'es'). "
              "This is a vacation-rental guest guide. Keep the exact same JSON structure (same keys, same list lengths, same order). "
              "Keep numbers, times, codes, prices, e-mail/phone, brand names and street or place names unchanged. Do not add or remove anything. "
              'Reply with JSON only: {"en": {...}, "es": {...}}.\n\n' + json.dumps(src, ensure_ascii=False))
    if OPENAI_API_KEY:
        base = os.environ.get("OPENAI_BASE", "https://api.openai.com")
        body = json.dumps({"model": os.environ.get("OPENAI_TEXT_MODEL", "gpt-4o-mini"), "response_format": {"type": "json_object"},
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request(base + "/v1/chat/completions", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + OPENAI_API_KEY})
        with urllib.request.urlopen(req, timeout=60) as r:
            txt = json.loads(r.read())["choices"][0]["message"]["content"]
    else:
        base = os.environ.get("GEMINI_BASE", "https://generativelanguage.googleapis.com")
        body = json.dumps({"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"responseMimeType": "application/json"}}).encode()
        req = urllib.request.Request(f"{base}/v1beta/models/{os.environ.get('GEMINI_TEXT_MODEL', 'gemini-2.5-flash')}:generateContent", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY})
        with urllib.request.urlopen(req, timeout=60) as r:
            txt = json.loads(r.read())["candidates"][0]["content"]["parts"][0]["text"]
    out = json.loads(txt)
    return guides.clean_i18n(out)


def with_translations(data, old=None):
    """Attach en/es text to a cleaned guide. Reuses the old translation when the source text did not change."""
    h = guides.src_hash(data)
    data["i18n_src"], data["i18n"] = "", {}
    if old and old.get("i18n_src") == h and old.get("i18n"):
        data["i18n_src"], data["i18n"] = h, old["i18n"]
        return True
    if not AI_ENABLED:
        return False
    try:
        src = guides.source_for_translation(data)
        tr = ai_translate(src)
        ok = {}
        for l, t in tr.items():       # keep only translations whose shape matches the source
            if len(t.get("notes", [])) == len(src["notes"]) and all(len(t[k]) == len(src[k]) for k in guides.LIST_KEYS) and t.get("title"):
                ok[l] = t
        if len(ok) == 2:
            data["i18n_src"], data["i18n"] = h, ok
            return True
    except Exception as e:
        print("translate failed:", type(e).__name__)
    return False


def unlock_all(job):
    """After a valid coupon: download, process and AI-improve every other photo of the listing."""
    try:
        photos, opts, free = job["photos_meta"], job["opts"], job["free_id"]
        ids = [i for i in range(len(photos)) if i != free]
        job["unlock_total"], job["unlock_done"] = len(ids) * 2, 0
        d = job["dir"]

        def prep(i):
            try:
                raw = download_photo(photos[i])
                before, after, warn, native, tilt, sky = process_one(raw, opts)
                data = jpeg_bytes(after, 88)
                for kind, blob in {"after": data, "thumb": jpeg_bytes(after, 80, 480), "before": jpeg_bytes(before, 92),
                                   "bview": jpeg_bytes(before, 82, 1400), "aview": jpeg_bytes(after, 84, 1400)}.items():
                    with open(os.path.join(d, f"{i}_{kind}.jpg"), "wb") as f:
                        f.write(blob)
                it = {"id": i, "dims": list(after.size), "size": len(data), "warn": warn, "tilt": None, "sky": False, "best": False}
            except Exception as e:
                print("unlock prep failed:", type(e).__name__)
                it = None
            job["unlock_done"] += 1
            return it
        with ThreadPoolExecutor(3) as ex:
            done = {r["id"]: r for r in ex.map(prep, ids) if r}
        job["items"] = [x if x["id"] == free else done[x["id"]] for x in job["items"] if x["id"] == free or x["id"] in done]
        job["skipped"] = len(ids) - len(done)
        job["unlocked"] = True
        job["ai_errors"] = {}
        if AI_ENABLED:
            cap = job.get("cap", TIDY_PAID_MAX)
            todo = [x["id"] for x in job["items"] if x["id"] != free and x["id"] not in job["tidy"]][:cap]
            job["unlock_total"] = len(ids) + len(todo)

            def one(i):
                try:
                    do_tidy(job, i)
                    job["tidy_tries"] += 1
                except UserError as e:
                    job["ai_errors"][i] = str(e)
                except Exception as e:
                    print("unlock tidy failed:", type(e).__name__)
                    job["ai_errors"][i] = "Algo deu errado ao melhorar esta foto. Tente de novo."
                job["unlock_done"] += 1
            with ThreadPoolExecutor(3) as ex:
                list(ex.map(one, todo))
    except Exception as e:
        print("unlock_all failed:", repr(e))
    finally:
        job["unlocking"] = False


def build_zip(job, order, ai=()):
    ids = [i["id"] for i in job["items"]]
    chosen = [i for i in order if i in ids] if order else ids
    if not chosen:
        return None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for n, i in enumerate(chosen, 1):
            use_ai = i in ai and i in job["tidy"]
            with open(os.path.join(job["dir"], f"{i}_{'tidy' if use_ai else 'after'}.jpg"), "rb") as f:
                z.writestr(f"{n:02d}.jpg", f.read())
        info = {x["id"]: x for x in job["items"]}
        notes = [f"Fonte: {job['url']}", f"{len(chosen)} foto(s).",
                 "Todos os metadados (EXIF, localização, câmera) foram removidos.", ""]
        for n, i in enumerate(chosen, 1):
            if i in ai and i in job["tidy"]:
                notes.append(f"{n:02d}.jpg: editada por IA (clareada, cama arrumada, bagunça removida). Revisada e aprovada por você. Só use se continuar fiel ao quarto real.")
            else:
                notes.append(f"{n:02d}.jpg: foto original, sem edição.")
        z.writestr("notes.txt", "\n".join(notes))
    return buf.getvalue()


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


def make_opts(body):
    # The only look edit is the AI step. Here: no crop, no colour, no sky, no sharpening.
    return {"raw": True, "ratio": 1.5, "width": 1920, "s": 1.0, "lvl": 1, "crop": "smart", "organise": False, "dedupe": False,
            "straighten": False, "outdoor": False,
            "label": "foto original (sem edição manual); o visual é decidido só pela IA"}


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
        if path in ("/hero-before.jpg", "/hero-after.jpg"):             # optional real example photos for the landing page
            fp = os.path.join(STATIC, path.lstrip("/"))
            if os.path.exists(fp):
                with open(fp, "rb") as f:
                    return self.send(200, f.read(), "image/jpeg", {"Cache-Control": "public, max-age=3600"})
            return self.send(404, {"error": "Not found"})
        if path == "/criar-guia":
            import html as Hh
            with open(os.path.join(STATIC, "criar-guia.html"), "r", encoding="utf8") as f:
                page = f.read()
            for k, v in (("__BRAND_NAME__", Hh.escape(BRAND_NAME)), ("__BRAND_COLOR__", BRAND_COLOR), ("__ENABLED__", "1" if guides.enabled() else "")):
                page = page.replace(k, v)
            return self.send(200, page, "text/html; charset=utf-8")
        mg = re.match(r"^/guia/([a-z0-9-]{6,80})(/qr\.svg)?$", path)
        if mg:
            return self.get_guide(mg.group(1), bool(mg.group(2)))
        if path == "/api/config":
            return self.send(200, {"ai": AI_ENABLED, "pay_url": PAY_URL, "paid_max": TIDY_PAID_MAX,
                                   "guides": guides.enabled(), "coupon": COUPONS_ON, "hero": all(os.path.exists(os.path.join(STATIC, n)) for n in ("hero-before.jpg", "hero-after.jpg"))})
        m = re.match(r"^/api/jobs/([0-9a-f]{16})(?:/(zip)|/img/(\d+)/(thumb|bview|aview|tview))?$", path)
        if not m:
            return self.send(404, {"error": "Not found"})
        job = JOBS.get(m.group(1))
        if not job:
            return self.send(404, {"error": "Esse trabalho expirou. Cole o link de novo."})
        if m.group(2) is None and m.group(3) is None:
            out = {k: job.get(k) for k in ("state", "stage", "title", "total", "done", "error", "items", "dupes", "skipped", "unlocked", "free_id", "tidy", "ai_error", "ai_errors", "ai_done", "kind", "unlocking", "unlock_done", "unlock_total", "style")}
            return self.send(200, out)
        if job["state"] != "done" and m.group(2) == "zip":
            return self.send(409, {"error": "Ainda não está pronto"})
        if m.group(2) == "zip":
            q = urllib.parse.parse_qs(u.query).get("order", [""])[0]
            order = [int(x) for x in q.split(",") if x.isdigit()][:200]
            if not job["unlocked"]:
                order = [x for x in order if x == job["free_id"]]            # locked photos are never handed out
            aq = urllib.parse.parse_qs(u.query).get("ai", [""])[0]
            data = build_zip(job, order, {int(x) for x in aq.split(",") if x.isdigit()})
            if data is None:
                return self.send(400, {"error": "Escolha pelo menos uma foto."})
            slug = re.sub(r"[^a-z0-9]+", "-", (job.get("title") or "listing").lower()).strip("-")[:40] or "listing"
            return self.send(200, data, "application/zip", {"Content-Disposition": f'attachment; filename="{slug}-photos.zip"'})
        i = int(m.group(3))
        if i not in {x["id"] for x in job["items"]}:
            return self.send(404, {"error": "Foto não encontrada"})
        locked = not job["unlocked"] and i != job["free_id"]
        if locked and m.group(4) != "thumb":
            return self.send(403, {"error": "Foto bloqueada."})
        try:
            with open(os.path.join(job["dir"], f"{i}_{m.group(4)}.jpg"), "rb") as f:
                data = f.read()
            if locked:                                                   # only a small, heavily blurred teaser
                im = Image.open(io.BytesIO(data)).convert("RGB")
                im.thumbnail((120, 120))
                data = jpeg_bytes(im.filter(ImageFilter.GaussianBlur(5)).resize((480, round(480 * im.height / im.width)), Image.BILINEAR), 60)
                return self.send(200, data, "image/jpeg", {"Cache-Control": "private, max-age=60"})
            return self.send(200, data, "image/jpeg", {"Cache-Control": "private, max-age=1800"})
        except OSError:
            return self.send(404, {"error": "Foto não encontrada"})

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 20000:
                raise ValueError
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return None

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        m = re.match(r"^/api/jobs/([0-9a-f]{16})/(unlock|tidy)$", path)
        if m:
            return self.post_job_action(m.group(1), m.group(2))
        if path.startswith("/api/guides"):
            return self.post_guide(path)
        mu = re.match(r"^/api/uploads(?:/([0-9a-f]{16})/(photo|start))?$", path)
        if mu:
            return self.post_upload(mu.group(1), mu.group(2))
        if path != "/api/jobs":
            return self.send(404, {"error": "Not found"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 20000:
                raise ValueError
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.send(400, {"error": "Pedido inválido."})
        if not body.get("consent"):
            return self.send(400, {"error": "Confirme que as fotos são suas ou que você tem permissão para editá-las."})
        try:
            _, url = parse_listing_url(str(body.get("url", "")))
        except UserError as e:
            return self.send(400, {"error": str(e)})
        now, ip = time.time(), self.ip()
        with JOBS_LOCK:
            hits = [t for t in HITS.get(ip, []) if now - t < 600]
            if len(hits) >= JOBS_PER_IP:
                return self.send(429, {"error": "Muitos anúncios em pouco tempo. Espere alguns minutos e tente de novo."})
            HITS[ip] = hits + [now]
            if sum(1 for j in JOBS.values() if j["state"] == "working") >= 8:
                return self.send(503, {"error": "Estou ocupado agora. Tente de novo em um minuto."})
            jid = secrets.token_hex(8)
            job = {"state": "working", "stage": "Começando", "title": None, "total": 0, "done": 0, "items": [], "url": url,
                   "created": now, "dir": tempfile.mkdtemp(prefix="polish-"),
                   "unlocked": False, "tidy": [], "tidy_tries": 0, "free_id": None, "ai_error": None, "ip": ip,
                   "style": body.get("style") if body.get("style") in STYLES else "enhanced"}
            JOBS[jid] = job
        opts = make_opts(body)

        def go():
            with SLOTS:
                run_job(job, url, opts)
        threading.Thread(target=go, daemon=True).start()
        return self.send(202, {"id": jid})

    def base_url(self):
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""
        proto = "https" if (TRUST_PROXY and self.headers.get("X-Forwarded-Proto", "https") == "https") else "http"
        return f"{proto}://{host}" if re.match(r"^[A-Za-z0-9.:-]{1,100}$", host) else ""

    def get_guide(self, slug, qr):
        if not guides.enabled():
            return self.send(503, "Guias ainda não estão ligados.", "text/plain; charset=utf-8")
        try:
            g = guides.rpc("guide_get", {"p_slug": slug})
        except Exception:
            return self.send(502, "Não consegui abrir o guia agora. Tente de novo.", "text/plain; charset=utf-8")
        if not g:
            return self.send(404, "Guia não encontrado.", "text/plain; charset=utf-8")
        base = self.base_url()
        if qr:
            return self.send(200, guides.qr_svg(f"{base}/guia/{slug}"), "image/svg+xml", {"Cache-Control": "public, max-age=3600"})
        lang = guides.pick_lang(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("lang", [""])[0], self.headers.get("Accept-Language"))
        page = guides.render(guides.clean(g), BRAND_NAME, BRAND_COLOR, base, lang, slug)
        return self.send(200, page, "text/html; charset=utf-8", {"Cache-Control": "public, max-age=60", "Vary": "Accept-Language", "X-Robots-Tag": "noindex"})

    def post_guide(self, path):
        if not guides.enabled():
            return self.send(503, {"error": "Os guias ainda não estão ligados."})
        ip, now = self.ip(), time.time()
        with JOBS_LOCK:
            hits = [t for t in GUIDE_HITS.get(ip, []) if now - t < 600]
            if len(hits) >= 40:
                return self.send(429, {"error": "Muitas ações em pouco tempo. Espere alguns minutos."})
            GUIDE_HITS[ip] = hits + [now]
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 100000:
                raise ValueError
            body = json.loads(self.rfile.read(n) or b"{}")
            assert isinstance(body, dict)
        except Exception:
            return self.send(400, {"error": "Pedido inválido."})
        try:
            if path == "/api/guides/draft":                       # name + photos from an Airbnb link
                _, url = parse_listing_url(str(body.get("url", "")))
                try:                                                # Portuguese page first (so rules and amenities come in Portuguese)
                    title, photos, details = fetch_listing_full(url.replace("://www.airbnb.com/", "://pt.airbnb.com/"))
                except UserError:
                    title, photos, details = fetch_listing_full(url)
                urls = [p["url"] for p in photos][:20]
                details.update(listing_extras(details))
                details["neighborhood"], details["city"] = reverse_area(details.get("geo", "")) if details.get("geo") else ("", "")
                if details["neighborhood"]:
                    details["area"] = f"{details['neighborhood']}, {details['city'] or details['area']}"
                details["house"] = ([f"Sobre o apartamento: {details['about'][:440]}"] if details.get("about") else []) + details["house"]
                details["welcome"] = build_welcome(details)
                return self.send(200, {"title": title, "photos": urls, "listing_url": url, "details": details})
            if path == "/api/guides":
                data = guides.clean(body.get("data"))
                translated = with_translations(data)
                token = secrets.token_urlsafe(24)
                for _ in range(3):
                    slug = guides.new_slug(data["title"])
                    if guides.rpc("guide_create", {"p_slug": slug, "p_edit_hash": guides.hash_token(token), "p_data": data}):
                        return self.send(200, {"slug": slug, "token": token, "translated": translated})
                return self.send(500, {"error": "Não consegui criar o guia. Tente de novo."})
            m = re.match(r"^/api/guides/([a-z0-9-]{6,80})/(load|save)$", path)
            if m:
                tok = str(body.get("token", ""))[:100]
                if not tok:
                    return self.send(403, {"error": "Link de edição inválido."})
                h = guides.hash_token(tok)
                if m.group(2) == "load":
                    d = guides.rpc("guide_get_edit", {"p_slug": m.group(1), "p_edit_hash": h})
                    if not d:
                        return self.send(403, {"error": "Link de edição inválido."})
                    return self.send(200, {"data": guides.clean(d)})
                old = guides.rpc("guide_get_edit", {"p_slug": m.group(1), "p_edit_hash": h})
                if not old:
                    return self.send(403, {"error": "Link de edição inválido."})
                data = guides.clean(body.get("data"))
                translated = with_translations(data, guides.clean(old))
                ok = guides.rpc("guide_update", {"p_slug": m.group(1), "p_edit_hash": h, "p_data": data})
                return self.send(200, {"ok": True, "translated": translated}) if ok else self.send(403, {"error": "Link de edição inválido."})
        except UserError as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:
            print("guide error:", type(e).__name__)
            return self.send(502, {"error": "Algo deu errado ao falar com o banco de dados. Tente de novo."})
        return self.send(404, {"error": "Not found"})

    def post_upload(self, jid, action):
        ip, now = self.ip(), time.time()
        if jid is None:                                              # create an upload job
            body = self.read_body()
            if not isinstance(body, dict) or not body.get("consent"):
                return self.send(400, {"error": "Confirme que as fotos são suas ou que você tem permissão para editá-las."})
            with JOBS_LOCK:
                hits = [t for t in HITS.get(ip, []) if now - t < 600]
                if len(hits) >= JOBS_PER_IP:
                    return self.send(429, {"error": "Muitos envios em pouco tempo. Espere alguns minutos e tente de novo."})
                HITS[ip] = hits + [now]
                if len(JOBS) > 200:
                    return self.send(503, {"error": "Estou ocupado agora. Tente de novo em um minuto."})
                nid = secrets.token_hex(8)
                JOBS[nid] = {"state": "uploading", "kind": "upload", "stage": "Recebendo as fotos", "title": "Suas fotos", "total": 0, "done": 0,
                             "items": [], "url": "fotos enviadas", "created": now, "dir": tempfile.mkdtemp(prefix="polish-"),
                             "unlocked": True, "tidy": [], "tidy_tries": 0, "free_id": None, "ai_error": None, "ip": ip, "raws": [],
                             "style": body.get("style") if body.get("style") in STYLES else "enhanced"}
            return self.send(202, {"id": nid})
        job = JOBS.get(jid)
        if not job or job.get("kind") != "upload" or job["ip"] != ip or job["state"] != "uploading":
            return self.send(404, {"error": "Esse envio expirou. Escolha as fotos de novo."})
        if action == "photo":
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = 0
            if n <= 0 or n > UPLOAD_MAX_BYTES:
                self.close_connection = True
                return self.send(413, {"error": "Foto grande demais (máx. 12 MB)."})
            data = self.rfile.read(n)
            with JOBS_LOCK:
                if len(job["raws"]) >= UPLOAD_MAX:
                    return self.send(400, {"error": f"Máximo de {UPLOAD_MAX} fotos."})
                k = len(job["raws"])
                job["raws"].append(None)
            try:
                im = Image.open(io.BytesIO(data))
                if im.width * im.height > 60_000_000 or min(im.size) < 200:
                    raise ValueError
                im.verify()
            except Exception:
                job["raws"][k] = ""
                return self.send(400, {"error": "Não consegui ler uma das fotos. Use JPG, PNG ou WebP."})
            pth = os.path.join(job["dir"], f"{k}_raw.bin")
            with open(pth, "wb") as f:
                f.write(data)
            job["raws"][k] = pth
            return self.send(200, {"ok": True, "n": k + 1})
        # start
        raws = [p for p in job["raws"] if p]
        if not raws:
            return self.send(400, {"error": "Escolha pelo menos uma foto."})
        job["raws"] = raws
        job["state"], job["total"] = "working", len(raws)
        opts = make_opts({})

        def go():
            with SLOTS:
                run_upload_job(job, opts)
        threading.Thread(target=go, daemon=True).start()
        return self.send(202, {"ok": True})

    def post_job_action(self, jid, action):
        job = JOBS.get(jid)
        body = self.read_body()
        if not job or job["state"] != "done":
            return self.send(404, {"error": "Esse trabalho expirou. Cole o link de novo."})
        if not isinstance(body, dict):
            return self.send(400, {"error": "Pedido inválido."})
        ip, now = self.ip(), time.time()
        if action == "unlock":
            if not COUPONS_ON:
                return self.send(400, {"error": "Os cupons ainda não estão disponíveis."})
            if job.get("unlocking") or job["unlocked"]:
                return self.send(200, {"unlocked": True, "unlocking": bool(job.get("unlocking"))})
            fails = CODE_FAILS.get(ip, [])
            if len(fails) >= 8:
                wait = 60 - (now - fails[-1])                       # 8 wrong codes in a row: locked for 1 minute
                if wait > 0:
                    return self.send(429, {"error": f"Muitas tentativas erradas. Tente de novo em {int(wait) + 1} segundos."})
                fails = []
                CODE_FAILS.pop(ip, None)
            code = str(body.get("code", "")).strip()[:100]
            import hmac
            with JOBS_LOCK:
                master = bool(ADMIN_CODE) and hmac.compare_digest(code.encode(), ADMIN_CODE.encode())
                if code and (master or (code in UNLOCK_CODES and code not in USED_CODES)) and not job.get("kind") == "upload":
                    if not master:
                        USED_CODES.add(code)
                    job["unlocking"], job["cap"] = True, (ADMIN_TIDY_MAX if master else TIDY_PAID_MAX)
                    threading.Thread(target=unlock_all, args=(job,), daemon=True).start()
                    return self.send(200, {"unlocked": True, "unlocking": True})
            CODE_FAILS[ip] = fails + [now]
            return self.send(400, {"error": "Cupom inválido ou já usado."})
        # tidy
        if not AI_ENABLED:
            return self.send(503, {"error": "O modo IA ainda não está ligado."})
        if body.get("style") in STYLES:
            job["style"] = body["style"]
        try:
            i = int(body.get("id"))
        except (TypeError, ValueError):
            return self.send(400, {"error": "Foto inválida."})
        if i not in {x["id"] for x in job["items"]}:
            return self.send(404, {"error": "Foto não encontrada"})
        free = i == job["free_id"]
        if not free and not job["unlocked"]:
            return self.send(402, {"error": "Essa foto está bloqueada. Libere com o código de pagamento.", "locked": True})
        with JOBS_LOCK:
            if free and not job["unlocked"]:
                if job["tidy_tries"] >= 2:
                    return self.send(402, {"error": "A foto grátis já foi usada. Libere as outras com o código.", "locked": True})
                hits = [t for t in TIDY_FREE_HITS.get(ip, []) if now - t < 86400]
                if len(hits) >= TIDY_FREE_PER_IP_DAY:
                    return self.send(429, {"error": "Limite diário de testes grátis atingido. Volte amanhã ou libere com o código."})
                TIDY_FREE_HITS[ip] = hits + [now]
            if job["unlocked"] and job["tidy_tries"] >= job.get("cap", TIDY_PAID_MAX) + 2:
                return self.send(429, {"error": f"Limite de {job.get('cap', TIDY_PAID_MAX)} fotos com IA por anúncio atingido."})
            job["tidy_tries"] += 1
        try:
            dims = do_tidy(job, i)
        except UserError as e:
            job["tidy_tries"] = max(0, job["tidy_tries"] - 1)        # nothing was billed: give the try back
            return self.send(502, {"error": str(e)})
        except Exception as e:
            print("tidy failed:", type(e).__name__)
            job["tidy_tries"] = max(0, job["tidy_tries"] - 1)
            return self.send(500, {"error": "Algo deu errado na IA. Tente de novo."})
        job["ai_error"] = None
        return self.send(200, {"ok": True, "dims": dims})


if __name__ == "__main__":
    threading.Thread(target=cleanup_loop, daemon=True).start()
    print(f"{BRAND_NAME} on http://localhost:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
