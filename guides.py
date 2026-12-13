"""Digital guest guides: one public page per apartment, stored in Supabase (through RPC functions, no secret key needed)."""
import hashlib, html, json, re, secrets, urllib.parse, urllib.request

SUPABASE_URL = ""
SUPABASE_KEY = ""
PHOTO_HOST = "a0.muscache.com"


def configure(url, key):
    global SUPABASE_URL, SUPABASE_KEY
    SUPABASE_URL, SUPABASE_KEY = url.rstrip("/"), key


def enabled():
    return bool(SUPABASE_URL and SUPABASE_KEY)


def rpc(fn, payload):
    req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/rpc/{fn}", data=json.dumps(payload).encode(), method="POST",
                                 headers={"apikey": SUPABASE_KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        body = r.read()
    return json.loads(body) if body else None


def hash_token(t):
    return hashlib.sha256(t.encode()).hexdigest()


def new_slug(title):
    base = re.sub(r"[^a-z0-9]+", "-", re.sub(r"[^\x00-\x7f]", lambda m: "", title.lower().encode("ascii", "ignore").decode())).strip("-")[:28] or "guia"
    return f"{base}-{secrets.token_hex(4)}"


# ---------------------------------------------------------------- validation
def _s(v, n=300):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(v or "")).strip()[:n]


def _lines(v, n=40, w=240):
    if isinstance(v, list):
        v = "\n".join(str(x) for x in v)
    return [l for l in (_s(x, w) for x in str(v or "").replace("\r", "").split("\n")[:n * 2]) if l][:n]


def clean(d):
    d = d if isinstance(d, dict) else {}
    photos = []
    for u in (d.get("photos") or [])[:20]:
        try:
            p = urllib.parse.urlparse(str(u))
        except Exception:
            continue
        if p.scheme == "https" and p.hostname == PHOTO_HOST and len(str(u)) < 400:
            photos.append(f"https://{PHOTO_HOST}{p.path}")
    places = []
    for x in (d.get("places") or [])[:30]:
        if isinstance(x, dict) and _s(x.get("name"), 100):
            cat = x.get("cat") if x.get("cat") in ("eat", "see", "shop", "other") else "other"
            places.append({"cat": cat, "name": _s(x.get("name"), 100), "note": _s(x.get("note"), 240)})
    listing = _s(d.get("listing_url"), 200)
    if not re.match(r"^https://(www\.)?airbnb\.[a-z.]{2,6}/rooms/\d+", listing):
        listing = ""
    return {
        "title": _s(d.get("title"), 90) or "Meu apartamento",
        "welcome": _s(d.get("welcome"), 600),
        "host_name": _s(d.get("host_name"), 60),
        "host_phone": re.sub(r"\D", "", _s(d.get("host_phone"), 30))[:15],
        "listing_url": listing,
        "photos": list(dict.fromkeys(photos)),
        "wifi_name": _s(d.get("wifi_name"), 60), "wifi_pass": _s(d.get("wifi_pass"), 80),
        "checkin_time": _s(d.get("checkin_time"), 30), "checkin_text": _lines(d.get("checkin_text"), 15),
        "door_code": _s(d.get("door_code"), 40),
        "checkout_time": _s(d.get("checkout_time"), 30), "checkout_text": _lines(d.get("checkout_text"), 15),
        "rules": _lines(d.get("rules"), 25), "house": _lines(d.get("house"), 40),
        "contacts": _lines(d.get("contacts"), 12),
        "area": _s(d.get("area"), 120), "places": places,
        "getting_there": _lines(d.get("getting_there"), 12),
    }


# ---------------------------------------------------------------- page
E = html.escape
SHORT = {"checkin": "Check-in", "casa": "A casa", "regiao": "Região", "chegar": "Chegar", "app": "Guardar"}


def qr_svg(url):
    import segno
    import io
    b = io.BytesIO()
    segno.make(url, error="m").save(b, kind="svg", scale=8, border=2, dark="#0E5A43", xmldecl=False, svgns=True)
    return b.getvalue()


def maps_url(q):
    return "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(q)


def render(g, brand, color, base_url):
    d = g
    ul = lambda items: "<ul>" + "".join(f"<li>{E(x)}</li>" for x in items) + "</ul>"
    secs = []   # (id, icon, title, html)
    parts = []
    if d["welcome"]:
        parts.append(f'<p>{E(d["welcome"])}</p>')
    if d["host_name"]:
        parts.append(f'<p class="muted">Seu anfitrião: <b>{E(d["host_name"])}</b></p>')
    if parts:
        secs.append(("boas-vindas", "👋", "Boas-vindas", "".join(parts)))
    ci = []
    if d["checkin_time"]:
        ci.append(f'<p><b>Check-in:</b> a partir de {E(d["checkin_time"])}</p>')
    if d["door_code"]:
        ci.append(f'<div class="code"><span>Código da porta</span><b id="door">{E(d["door_code"])}</b></div>')
    if d["checkin_text"]:
        ci.append(ul(d["checkin_text"]))
    if d["checkout_time"] or d["checkout_text"]:
        ci.append('<h3>Check-out</h3>')
        if d["checkout_time"]:
            ci.append(f'<p><b>Até</b> {E(d["checkout_time"])}</p>')
        if d["checkout_text"]:
            ci.append(ul(d["checkout_text"]))
    if ci:
        secs.append(("checkin", "🔑", "Check-in e check-out", "".join(ci)))
    if d["wifi_name"]:
        w = f'<div class="code"><span>Rede</span><b>{E(d["wifi_name"])}</b></div>'
        if d["wifi_pass"]:
            w += f'<div class="code"><span>Senha</span><b id="wp">{E(d["wifi_pass"])}</b><button class="copy" data-t="{E(d["wifi_pass"], True)}" type="button">Copiar</button></div>'
        secs.append(("wifi", "📶", "Wi-Fi", w))
    if d["rules"]:
        secs.append(("regras", "📋", "Regras da casa", ul(d["rules"])))
    if d["house"]:
        secs.append(("casa", "🏠", "A casa", ul(d["house"])))
    if d["photos"]:
        g_ = "".join(f'<a href="{E(p)}?im_w=1440" target="_blank" rel="noopener"><img loading="lazy" src="{E(p)}?im_w=480" alt=""></a>' for p in d["photos"])
        secs.append(("fotos", "📸", "Fotos", f'<div class="gal">{g_}</div>'))
    # region
    area = d["area"]
    reg = []
    names = {"eat": "Onde comer", "see": "O que visitar", "shop": "Compras", "other": "Outras dicas"}
    for cat in ("eat", "see", "shop", "other"):
        its = [p for p in d["places"] if p["cat"] == cat]
        if not its:
            continue
        reg.append(f"<h3>{names[cat]}</h3>")
        for p in its:
            q = f'{p["name"]} {area}'.strip()
            reg.append(f'<div class="place"><b>{E(p["name"])}</b>' + (f'<p>{E(p["note"])}</p>' if p["note"] else "") +
                       f'<a href="{E(maps_url(q))}" target="_blank" rel="noopener">Ver no mapa ↗</a></div>')
    if area:
        reg.append('<h3>Perto daqui</h3><div class="chips">' + "".join(
            f'<a href="{E(maps_url(q + " perto de " + area))}" target="_blank" rel="noopener">{lab}</a>'
            for lab, q in (("🍽️ Restaurantes", "restaurantes"), ("☕ Cafés", "cafés"), ("🛒 Mercados", "supermercados"),
                           ("💊 Farmácias", "farmácias"), ("🌳 Parques", "parques"), ("🏥 Hospitais", "hospitais"))) + "</div>")
    if reg:
        secs.append(("regiao", "🗺️", "A região", "".join(reg)))
    if d["getting_there"]:
        secs.append(("chegar", "🚗", "Como chegar", ul(d["getting_there"])))
    ct = []
    if d["host_phone"]:
        ct.append(f'<a class="btn" href="https://wa.me/{E(d["host_phone"])}" target="_blank" rel="noopener">💬 Falar com {E(d["host_name"] or "o anfitrião")}</a>')
    if d["contacts"]:
        ct.append(ul(d["contacts"]))
    ct.append('<h3>Emergências</h3><div class="chips"><a href="tel:190">🚓 Polícia 190</a><a href="tel:192">🚑 SAMU 192</a><a href="tel:193">🚒 Bombeiros 193</a></div>')
    if d["listing_url"]:
        ct.append(f'<p><a class="btn alt" href="{E(d["listing_url"])}" target="_blank" rel="noopener">⭐ Avaliar sua estadia no Airbnb</a></p>')
    secs.append(("contatos", "📞", "Contatos", "".join(ct)))
    secs.append(("app", "📲", "Guardar este guia", '<p>Abra o menu do navegador e escolha <b>Adicionar à tela inicial</b>. No iPhone: botão de compartilhar, depois <b>Adicionar à Tela de Início</b>.</p>'))
    nav = "".join(f'<a href="#{i}" title="{E(t)}"><span>{ic}</span><small>{E(SHORT.get(i, t.split(" ")[0]))}</small></a>' for i, ic, t, _ in secs)
    body = "".join(f'<section id="{i}"><h2><span>{ic}</span> {E(t)}</h2>{h}</section>' for i, ic, t, h in secs)
    cover = f'<img class="cover" src="{E(d["photos"][0])}?im_w=1200" alt="">' if d["photos"] else ""
    return f'''<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="theme-color" content="#0E5A43"><title>{E(d["title"])} · Guia do hóspede</title>
<style>
:root{{--accent:{color};--green:#0E5A43;--ink:#15372B;--bg:#FFF7EC;--line:#F0D9BC}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:17px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}}
header{{position:relative;color:#fff;background:var(--green);min-height:280px;display:flex;align-items:flex-end;overflow:hidden}}
.cover{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}}
header:after{{content:"";position:absolute;inset:0;background:linear-gradient(180deg,rgba(0,0,0,.05),rgba(14,60,45,.88))}}
.hd{{position:relative;z-index:1;padding:24px 20px;max-width:760px;margin:auto;width:100%}}
.hd small{{letter-spacing:.14em;text-transform:uppercase;font-weight:700;opacity:.9}}.hd h1{{margin:6px 0 0;font-size:clamp(28px,7vw,44px);line-height:1.08}}
nav{{position:sticky;top:0;z-index:5;background:#fff;border-bottom:1px solid var(--line);display:flex;gap:4px;overflow-x:auto;padding:6px 10px;scrollbar-width:none}}
nav a{{flex:none;text-decoration:none;color:var(--ink);text-align:center;padding:4px 10px;border-radius:12px;min-width:62px}}nav a span{{display:block;font-size:22px}}nav small{{font-size:12px;font-weight:600}}
main{{max-width:760px;margin:auto;padding:12px 16px 60px}}
section{{background:#fff;border:2px solid var(--line);border-radius:22px;padding:18px 20px;margin:16px 0;scroll-margin-top:84px}}
h2{{margin:0 0 10px;font-size:22px;color:var(--green)}}h3{{margin:16px 0 6px;font-size:17px}}ul{{margin:6px 0;padding-left:20px}}li{{margin:4px 0}}p{{margin:8px 0}}.muted{{color:#5A6B60}}
.code{{display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:#FDEBD3;border-radius:14px;padding:10px 14px;margin:8px 0}}.code span{{font-size:14px;color:#5A6B60;min-width:110px}}.code b{{font-size:20px;letter-spacing:.04em;word-break:break-all}}
.copy,.btn{{font:inherit;font-weight:700;border:0;border-radius:999px;padding:9px 16px;background:var(--accent);color:#fff;text-decoration:none;display:inline-block;cursor:pointer}}.btn.alt{{background:var(--green)}}.btn{{margin:6px 0}}
.gal{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}}.gal img{{width:100%;aspect-ratio:4/3;object-fit:cover;border-radius:12px;display:block}}
.place{{border-top:1px solid var(--line);padding:10px 0}}.place p{{margin:2px 0 4px;color:#3b4d43}}.place a,.chips a{{color:var(--green);font-weight:700}}
.chips{{display:flex;flex-wrap:wrap;gap:8px}}.chips a{{background:#FDEBD3;border-radius:999px;padding:8px 14px;text-decoration:none}}
footer{{text-align:center;color:#5A6B60;font-size:14px;padding:0 16px 40px}}footer a{{color:var(--green)}}
</style></head><body>
<header>{cover}<div class="hd"><small>Guia do hóspede</small><h1>{E(d["title"])}</h1></div></header>
<nav>{nav}</nav><main>{body}</main>
<footer>Guia feito com <a href="{E(base_url)}/criar-guia">{E(brand)}</a></footer>
<script>document.querySelectorAll('.copy').forEach(function(b){{b.onclick=function(){{var t=b.dataset.t;(navigator.clipboard?navigator.clipboard.writeText(t):Promise.reject()).then(function(){{b.textContent='Copiado ✓'}},function(){{b.textContent='Selecione e copie'}})}}}})</script>
</body></html>'''
