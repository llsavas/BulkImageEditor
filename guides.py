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


LANGS = ("pt", "en", "es")
LIST_KEYS = ("checkin_text", "checkout_text", "rules", "house", "contacts", "getting_there")


def source_for_translation(d):
    return {"title": d["title"], "welcome": d["welcome"], **{k: d[k] for k in LIST_KEYS},
            "notes": [p["note"] for p in d["places"]]}


def src_hash(d):
    return hashlib.sha256(json.dumps(source_for_translation(d), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def clean_tr(t):
    t = t if isinstance(t, dict) else {}
    out = {"title": _s(t.get("title"), 120), "welcome": _s(t.get("welcome"), 800)}
    for k in LIST_KEYS:
        out[k] = _lines(t.get(k), 40, 520)
    out["notes"] = [_s(x, 320) for x in (t.get("notes") or [])[:30]] if isinstance(t.get("notes"), list) else []
    return out


def clean_i18n(v):
    v = v if isinstance(v, dict) else {}
    return {l: clean_tr(v[l]) for l in ("en", "es") if isinstance(v.get(l), dict)}


def localized(d, lang):
    """The guide's text in the requested language (falls back to the host's own text)."""
    tr = (d.get("i18n") or {}).get(lang) if lang != "pt" else None
    if not tr:
        return d, False
    o = dict(d)
    for k in ("title", "welcome") + LIST_KEYS:
        if tr.get(k):
            o[k] = tr[k]
    notes = tr.get("notes") or []
    o["places"] = [dict(p, note=(notes[i] if i < len(notes) and notes[i] else p["note"])) for i, p in enumerate(d["places"])]
    return o, True


UI = {
    "pt": dict(guide="Guia do hóspede", welcome="Boas-vindas", host="Seu anfitrião", checkin="Check-in e check-out", ci="Check-in", ci_from="a partir de", co="Check-out", co_until="Até",
               door="Código da porta", wifi="Wi-Fi", net="Rede", pw="Senha", copy="Copiar", copied="Copiado ✓", sel="Selecione e copie", rules="Regras da casa", house="A casa", photos="Fotos",
               region="A região", eat="Onde comer", see="O que visitar", shop="Compras", other="Outras dicas", map="Ver no mapa", near="Perto daqui", rest="Restaurantes", cafes="Cafés",
               markets="Mercados", pharm="Farmácias", parks="Parques", hosp="Hospitais", q_rest="restaurantes", q_cafes="cafés", q_markets="supermercados", q_pharm="farmácias", q_parks="parques", q_hosp="hospitais",
               near_of="perto de", getting="Como chegar", contacts="Contatos", talk="Falar com", the_host="o anfitrião", emerg="Emergências", police="Polícia", fire="Bombeiros",
               review="Avaliar sua estadia no Airbnb", save="Guardar este guia", save_t="Abra o menu do navegador e escolha <b>Adicionar à tela inicial</b>. No iPhone: botão de compartilhar, depois <b>Adicionar à Tela de Início</b>.",
               made="Guia feito com", short=dict(checkin="Check-in", casa="A casa", regiao="Região", chegar="Chegar", app="Guardar")),
    "en": dict(guide="Guest guide", welcome="Welcome", host="Your host", checkin="Check-in & check-out", ci="Check-in", ci_from="from", co="Check-out", co_until="By",
               door="Door code", wifi="Wi-Fi", net="Network", pw="Password", copy="Copy", copied="Copied ✓", sel="Select and copy", rules="House rules", house="The home", photos="Photos",
               region="The area", eat="Where to eat", see="What to see", shop="Shopping", other="More tips", map="View on map", near="Nearby", rest="Restaurants", cafes="Cafés",
               markets="Groceries", pharm="Pharmacies", parks="Parks", hosp="Hospitals", q_rest="restaurants", q_cafes="cafes", q_markets="supermarkets", q_pharm="pharmacies", q_parks="parks", q_hosp="hospitals",
               near_of="near", getting="Getting here", contacts="Contacts", talk="Message", the_host="your host", emerg="Emergencies", police="Police", fire="Fire dept.",
               review="Review your stay on Airbnb", save="Save this guide", save_t="Open your browser menu and choose <b>Add to Home Screen</b>. On iPhone: tap Share, then <b>Add to Home Screen</b>.",
               made="Guide made with", short=dict(checkin="Check-in", casa="Home", regiao="Area", chegar="Getting here", app="Save")),
    "es": dict(guide="Guía del huésped", welcome="Bienvenida", host="Tu anfitrión", checkin="Check-in y check-out", ci="Check-in", ci_from="a partir de", co="Check-out", co_until="Hasta",
               door="Código de la puerta", wifi="Wi-Fi", net="Red", pw="Contraseña", copy="Copiar", copied="Copiado ✓", sel="Selecciona y copia", rules="Normas de la casa", house="La casa", photos="Fotos",
               region="La zona", eat="Dónde comer", see="Qué visitar", shop="Compras", other="Más consejos", map="Ver en el mapa", near="Cerca de aquí", rest="Restaurantes", cafes="Cafés",
               markets="Supermercados", pharm="Farmacias", parks="Parques", hosp="Hospitales", q_rest="restaurantes", q_cafes="cafés", q_markets="supermercados", q_pharm="farmacias", q_parks="parques", q_hosp="hospitales",
               near_of="cerca de", getting="Cómo llegar", contacts="Contactos", talk="Escribir a", the_host="tu anfitrión", emerg="Emergencias", police="Policía", fire="Bomberos",
               review="Valora tu estancia en Airbnb", save="Guardar esta guía", save_t="Abre el menú del navegador y elige <b>Añadir a la pantalla de inicio</b>. En iPhone: botón compartir, luego <b>Añadir a pantalla de inicio</b>.",
               made="Guía hecha con", short=dict(checkin="Check-in", casa="La casa", regiao="Zona", chegar="Llegar", app="Guardar")),
}


def pick_lang(q, accept):
    if q in LANGS:
        return q
    for part in (accept or "").split(","):
        c = part.split(";")[0].strip().lower()[:2]
        if c in LANGS:
            return c
    return "pt"


def _geo(v):
    v = _s(v, 30)
    return v if re.match(r"^-?\d{1,3}\.\d+,-?\d{1,3}\.\d+$", v) else ""


def _photo(u):
    try:
        p = urllib.parse.urlparse(str(u))
    except Exception:
        return ""
    return f"https://{PHOTO_HOST}{p.path}" if p.scheme == "https" and p.hostname == PHOTO_HOST and len(str(u)) < 400 else ""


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
    for x in (d.get("places") or [])[:40]:
        if isinstance(x, dict) and _s(x.get("name"), 100):
            cat = x.get("cat") if x.get("cat") in ("eat", "see", "shop", "other") else "other"
            places.append({"cat": cat, "name": _s(x.get("name"), 100), "note": _s(x.get("note"), 240), "geo": _geo(x.get("geo"))})
    listing = _s(d.get("listing_url"), 200)
    if not re.match(r"^https://(www\.)?airbnb\.[a-z.]{2,6}/rooms/\d+", listing):
        listing = ""
    return {
        "title": _s(d.get("title"), 90) or "Meu apartamento",
        "welcome": _s(d.get("welcome"), 600),
        "host_name": _s(d.get("host_name"), 60), "host_photo": _photo(d.get("host_photo")),
        "host_phone": re.sub(r"\D", "", _s(d.get("host_phone"), 30))[:15],
        "listing_url": listing,
        "photos": list(dict.fromkeys(photos)),
        "wifi_name": _s(d.get("wifi_name"), 60), "wifi_pass": _s(d.get("wifi_pass"), 80),
        "checkin_time": _s(d.get("checkin_time"), 30), "checkin_text": _lines(d.get("checkin_text"), 15),
        "door_code": _s(d.get("door_code"), 40),
        "checkout_time": _s(d.get("checkout_time"), 30), "checkout_text": _lines(d.get("checkout_text"), 15),
        "rules": _lines(d.get("rules"), 25), "house": _lines(d.get("house"), 40, 500),
        "contacts": _lines(d.get("contacts"), 12),
        "area": _s(d.get("area"), 120), "places": places,
        "geo": _geo(d.get("geo")),
        "getting_there": _lines(d.get("getting_there"), 12),
        "i18n": clean_i18n(d.get("i18n")), "i18n_src": _s(d.get("i18n_src"), 64),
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


def render(g, brand, color, base_url, lang="pt", slug=""):
    d, _ = localized(g, lang)
    T = UI[lang]
    ul = lambda items: "<ul>" + "".join(f"<li>{E(x)}</li>" for x in items) + "</ul>"
    secs = []   # (id, icon, title, html)
    parts = []
    if d["welcome"]:
        parts.append(f'<p>{E(d["welcome"])}</p>')
    if d["host_name"]:
        ph = f'<img class="hostph" src="{E(d["host_photo"])}?im_w=240" alt="">' if d["host_photo"] else ""
        parts.append(f'<div class="hostrow">{ph}<p class="muted">{T["host"]}: <b>{E(d["host_name"])}</b></p></div>')
    if parts:
        secs.append(("boas-vindas", "👋", T["welcome"], "".join(parts)))
    ci = []
    if d["checkin_time"]:
        ci.append(f'<p><b>{T["ci"]}:</b> {T["ci_from"]} {E(d["checkin_time"])}</p>')
    if d["door_code"]:
        ci.append(f'<div class="code"><span>{T["door"]}</span><b id="door">{E(d["door_code"])}</b></div>')
    if d["checkin_text"]:
        ci.append(ul(d["checkin_text"]))
    if d["checkout_time"] or d["checkout_text"]:
        ci.append(f'<h3>{T["co"]}</h3>')
        if d["checkout_time"]:
            ci.append(f'<p><b>{T["co_until"]}</b> {E(d["checkout_time"])}</p>')
        if d["checkout_text"]:
            ci.append(ul(d["checkout_text"]))
    if ci:
        secs.append(("checkin", "🔑", T["checkin"], "".join(ci)))
    if d["wifi_name"]:
        w = f'<div class="code"><span>{T["net"]}</span><b>{E(d["wifi_name"])}</b></div>'
        if d["wifi_pass"]:
            w += f'<div class="code"><span>{T["pw"]}</span><b id="wp">{E(d["wifi_pass"])}</b><button class="copy" data-t="{E(d["wifi_pass"], True)}" type="button">{T["copy"]}</button></div>'
        secs.append(("wifi", "📶", T["wifi"], w))
    if d["rules"]:
        secs.append(("regras", "📋", T["rules"], ul(d["rules"])))
    if d["house"]:
        secs.append(("casa", "🏠", T["house"], ul(d["house"])))
    if d["photos"]:
        g_ = "".join(f'<a href="{E(p)}?im_w=1440" target="_blank" rel="noopener"><img loading="lazy" src="{E(p)}?im_w=480" alt=""></a>' for p in d["photos"])
        secs.append(("fotos", "📸", T["photos"], f'<div class="gal">{g_}</div>'))
    # region
    area = d["area"]
    reg = []
    names = {"eat": T["eat"], "see": T["see"], "shop": T["shop"], "other": T["other"]}
    for cat in ("eat", "see", "shop", "other"):
        its = [p for p in d["places"] if p["cat"] == cat]
        if not its:
            continue
        reg.append(f"<h3>{names[cat]}</h3>")
        for p in its:
            q = f'{p["name"]} {p.get("geo") or area}'.strip()
            reg.append(f'<div class="place"><b>{E(p["name"])}</b>' + (f'<p>{E(p["note"])}</p>' if p["note"] else "") +
                       f'<a href="{E(maps_url(q))}" target="_blank" rel="noopener">{T["map"]} ↗</a></div>')
    if area or d.get("geo"):
        reg.append(f'<h3>{T["near"]}</h3><div class="chips">' + "".join(
            f'<a href="{E(maps_url(q + " " + T["near_of"] + " " + (d.get("geo") or area)))}" target="_blank" rel="noopener">{lab}</a>'
            for lab, q in ((f"🍽️ {T['rest']}", T["q_rest"]), (f"☕ {T['cafes']}", T["q_cafes"]), (f"🛒 {T['markets']}", T["q_markets"]),
                           (f"💊 {T['pharm']}", T["q_pharm"]), (f"🌳 {T['parks']}", T["q_parks"]), (f"🏥 {T['hosp']}", T["q_hosp"]))) + "</div>")
    if reg:
        secs.append(("regiao", "🗺️", T["region"], "".join(reg)))
    if d["getting_there"]:
        secs.append(("chegar", "🚗", T["getting"], ul(d["getting_there"])))
    ct = []
    if d["host_phone"]:
        ct.append(f'<a class="btn" href="https://wa.me/{E(d["host_phone"])}" target="_blank" rel="noopener">💬 {T["talk"]} {E(d["host_name"] or T["the_host"])}</a>')
    if d["contacts"]:
        ct.append(ul(d["contacts"]))
    ct.append(f'<h3>{T["emerg"]}</h3><div class="chips"><a href="tel:190">🚓 {T["police"]} 190</a><a href="tel:192">🚑 SAMU 192</a><a href="tel:193">🚒 {T["fire"]} 193</a></div>')
    if d["listing_url"]:
        ct.append(f'<p><a class="btn alt" href="{E(d["listing_url"])}" target="_blank" rel="noopener">⭐ {T["review"]}</a></p>')
    secs.append(("contatos", "📞", T["contacts"], "".join(ct)))
    secs.append(("app", "📲", T["save"], f'<p>{T["save_t"]}</p>'))
    nav = "".join(f'<a href="#{i}" title="{E(t)}"><span>{ic}</span><small>{E(T["short"].get(i, t.split(" ")[0]))}</small></a>' for i, ic, t, _ in secs)
    body = "".join(f'<section id="{i}"><h2><span>{ic}</span> {E(t)}</h2>{h}</section>' for i, ic, t, h in secs)
    js_copied, js_sel = json.dumps(T["copied"]), json.dumps(T["sel"])
    switch = "".join('<a href="?lang=%s"%s>%s</a>' % (l, ' class="on"' if l == lang else "", l.upper()) for l in LANGS)
    cover = f'<img class="cover" src="{E(d["photos"][0])}?im_w=1200" alt="">' if d["photos"] else ""
    return f'''<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="theme-color" content="#0E5A43"><title>{E(d["title"])} · {T["guide"]}</title>
<style>
:root{{--accent:{color};--green:#0E5A43;--ink:#15372B;--bg:#FFF7EC;--line:#F0D9BC}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:17px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}}
header{{position:relative;color:#fff;background:var(--green);min-height:280px;display:flex;align-items:flex-end;overflow:hidden}}
.cover{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}}
header .lang{{position:absolute;top:14px;right:14px;z-index:2;display:flex;gap:6px}}.lang a{{color:#fff;text-decoration:none;font-weight:700;font-size:13px;padding:6px 11px;border-radius:999px;background:rgba(0,0,0,.35)}}.lang a.on{{background:#fff;color:var(--green)}}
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
  .hostrow{{display:flex;align-items:center;gap:12px}}.hostph{{width:56px;height:56px;border-radius:50%;object-fit:cover}}
footer{{text-align:center;color:#5A6B60;font-size:14px;padding:0 16px 40px}}footer a{{color:var(--green)}}
</style></head><body>
<header>{cover}<div class="lang">{switch}</div><div class="hd"><small>{T["guide"]}</small><h1>{E(d["title"])}</h1></div></header>
<nav>{nav}</nav><main>{body}</main>
<footer>{T["made"]} <a href="{E(base_url)}/criar-guia">{E(brand)}</a></footer>
<script>document.querySelectorAll('.copy').forEach(function(b){{b.onclick=function(){{var t=b.dataset.t;(navigator.clipboard?navigator.clipboard.writeText(t):Promise.reject()).then(function(){{b.textContent={js_copied}}},function(){{b.textContent={js_sel}}})}}}})</script>
</body></html>'''
