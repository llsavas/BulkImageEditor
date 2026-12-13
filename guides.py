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
    "pt": dict(find="Neste guia você encontra:", doubts="Qualquer dúvida, é só me mandar uma mensagem.", hello="Bem-vindo", enjoy="Aproveite sua estadia", search="Buscar no guia", home="Início", noresult="Nada encontrado.", rate="Avaliação", guide="Guia do hóspede", welcome="Boas-vindas", host="Seu anfitrião", checkin="Check-in e check-out", ci="Check-in", ci_from="a partir de", co="Check-out", co_until="Até",
               door="Código da porta", wifi="Wi-Fi", net="Rede", pw="Senha", copy="Copiar", copied="Copiado ✓", sel="Selecione e copie", rules="Regras da casa", house="A casa", photos="Fotos",
               region="A região", eat="Onde comer", see="O que visitar", shop="Compras", other="Outras dicas", map="Ver no mapa", near="Perto daqui", rest="Restaurantes", cafes="Cafés",
               markets="Mercados", pharm="Farmácias", parks="Parques", hosp="Hospitais", q_rest="restaurantes", q_cafes="cafés", q_markets="supermercados", q_pharm="farmácias", q_parks="parques", q_hosp="hospitais",
               near_of="perto de", getting="Como chegar", contacts="Contatos", talk="Falar com", the_host="o anfitrião", emerg="Emergências", police="Polícia", fire="Bombeiros",
               review="Avaliar sua estadia no Airbnb", save="Guardar este guia", save_t="Abra o menu do navegador e escolha <b>Adicionar à tela inicial</b>. No iPhone: botão de compartilhar, depois <b>Adicionar à Tela de Início</b>.",
               made="Guia feito com", short=dict(checkin="Check-in", casa="A casa", regiao="Região", chegar="Chegar", app="Guardar")),
    "en": dict(find="In this guide you will find:", doubts="Any questions, just send me a message.", hello="Welcome", enjoy="Enjoy your stay", search="Search the guide", home="Home", noresult="Nothing found.", rate="Review", guide="Guest guide", welcome="Welcome", host="Your host", checkin="Check-in & check-out", ci="Check-in", ci_from="from", co="Check-out", co_until="By",
               door="Door code", wifi="Wi-Fi", net="Network", pw="Password", copy="Copy", copied="Copied ✓", sel="Select and copy", rules="House rules", house="The home", photos="Photos",
               region="The area", eat="Where to eat", see="What to see", shop="Shopping", other="More tips", map="View on map", near="Nearby", rest="Restaurants", cafes="Cafés",
               markets="Groceries", pharm="Pharmacies", parks="Parks", hosp="Hospitals", q_rest="restaurants", q_cafes="cafes", q_markets="supermarkets", q_pharm="pharmacies", q_parks="parks", q_hosp="hospitals",
               near_of="near", getting="Getting here", contacts="Contacts", talk="Message", the_host="your host", emerg="Emergencies", police="Police", fire="Fire dept.",
               review="Review your stay on Airbnb", save="Save this guide", save_t="Open your browser menu and choose <b>Add to Home Screen</b>. On iPhone: tap Share, then <b>Add to Home Screen</b>.",
               made="Guide made with", short=dict(checkin="Check-in", casa="Home", regiao="Area", chegar="Getting here", app="Save")),
    "es": dict(find="En esta guía encontrarás:", doubts="Cualquier duda, escríbeme un mensaje.", hello="Bienvenido", enjoy="Disfruta tu estancia", search="Buscar en la guía", home="Inicio", noresult="No se encontró nada.", rate="Valoración", guide="Guía del huésped", welcome="Bienvenida", host="Tu anfitrión", checkin="Check-in y check-out", ci="Check-in", ci_from="a partir de", co="Check-out", co_until="Hasta",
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
    # region + tips per category
    area = d["area"]

    def place_cards(cat):
        out = []
        for p in [p for p in d["places"] if p["cat"] == cat]:
            q = f'{p["name"]} {p.get("geo") or area}'.strip()
            out.append(f'<div class="place"><b>{E(p["name"])}</b>' + (f'<p>{E(p["note"])}</p>' if p["note"] else "") +
                       f'<a href="{E(maps_url(q))}" target="_blank" rel="noopener">{T["map"]} ↗</a></div>')
        return "".join(out)
    reg = []
    if area or d.get("geo"):
        reg.append(f'<h3>{T["near"]}</h3><div class="chips">' + "".join(
            f'<a href="{E(maps_url(q + " " + T["near_of"] + " " + (d.get("geo") or area)))}" target="_blank" rel="noopener">{lab}</a>'
            for lab, q in ((f"🍽️ {T['rest']}", T["q_rest"]), (f"☕ {T['cafes']}", T["q_cafes"]), (f"🛒 {T['markets']}", T["q_markets"]),
                           (f"💊 {T['pharm']}", T["q_pharm"]), (f"🌳 {T['parks']}", T["q_parks"]), (f"🏥 {T['hosp']}", T["q_hosp"]))) + "</div>")
    if place_cards("other"):
        reg.append(f'<h3>{T["other"]}</h3>' + place_cards("other"))
    if reg:
        secs.append(("regiao", "📍", T["region"], "".join(reg)))
    for cat, ic in (("eat", "🍽️"), ("see", "🏛️"), ("shop", "🛍️")):
        if place_cards(cat):
            secs.append((cat, ic, T[cat], place_cards(cat)))
    if d["getting_there"]:
        secs.append(("chegar", "🚗", T["getting"], ul(d["getting_there"])))
    ct = []
    if d["host_phone"]:
        ct.append(f'<a class="btn" href="https://wa.me/{E(d["host_phone"])}" target="_blank" rel="noopener">💬 {T["talk"]} {E(d["host_name"] or T["the_host"])}</a>')
    if d["contacts"]:
        ct.append(ul(d["contacts"]))
    emerg = f'<a href="tel:190"><b>190</b> {T["police"]}</a><a href="tel:192"><b>192</b> SAMU</a><a href="tel:193"><b>193</b> {T["fire"]}</a>'
    if ct:
        secs.append(("contatos", "📞", T["contacts"], "".join(ct)))
    if d["listing_url"]:
        secs.append(("avaliacao", "⭐", T["rate"], f'<p><a class="btn alt" href="{E(d["listing_url"])}" target="_blank" rel="noopener">⭐ {T["review"]}</a></p>'))
    wl = [f'<p>{E(x)}</p>' for x in d["welcome"].split("\n") if x.strip()]
    if d["host_name"] and d["host_photo"]:
        wl.insert(0, f'<div class="hostrow"><img class="hostph" src="{E(d["host_photo"])}?im_w=240" alt=""></div>')
    items = [(i, ic, t) for i, ic, t, _ in secs if i not in ("avaliacao",)]
    if items:
        wl.append(f'<p>{T["find"]}</p><ul class="nobul">' + "".join(f'<li>{ic} {E(t)}</li>' for _, ic, t in items) + "</ul>")
    sign = E(d["host_name"]) if d["host_name"] else ""
    if wl or sign:
        wl.append(f'<p>{T["doubts"]}</p>' + (f'<p><b>{sign}</b></p>' if sign else ""))
        if d["host_phone"]:
            wl.append(f'<a class="btn" href="https://wa.me/{E(d["host_phone"])}" target="_blank" rel="noopener">💬 {T["talk"]} {E(d["host_name"] or T["the_host"])}</a>')
        secs.append(("boas-vindas", "👋", T["welcome"], "".join(wl)))
    order = ["boas-vindas", "checkin", "wifi", "regras", "contatos", "casa", "fotos", "regiao", "eat", "see", "shop", "chegar", "avaliacao"]
    secs.sort(key=lambda s: order.index(s[0]) if s[0] in order else 99)
    tint = ["#FDEBD3", "#DDF1E6", "#FFE0EC", "#DDEFF1"]
    tiles = "".join(f'<a class="tile" href="#{i}" data-s="{i}"><span style="background:{tint[n % 4]}">{ic}</span><small>{E(T["short"].get(i) or t)}</small></a>' for n, (i, ic, t, _) in enumerate(secs))
    body = "".join(f'<section id="s-{i}" data-t="{E(t)}"><h2><span>{ic}</span> {E(t)}</h2>{h}</section>' for i, ic, t, h in secs)
    js_copied, js_sel = json.dumps(T["copied"]), json.dumps(T["sel"])
    switch = "".join('<a href="?lang=%s"%s>%s</a>' % (l, ' class="on"' if l == lang else "", l.upper()) for l in LANGS)
    cover = f'<img src="{E(d["photos"][0])}?im_w=1200" alt="">' if d["photos"] else ""
    return f'''<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="theme-color" content="#FFF7EC"><title>{E(d["title"])} · {T["guide"]}</title>
<style>
:root{{--accent:{color};--green:#0E5A43;--ink:#15372B;--bg:#FFF7EC;--line:#F0D9BC}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:17px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}}
.wrap{{max-width:620px;margin:auto;padding:0 18px 50px}}
.lang{{display:flex;gap:6px;justify-content:flex-end;padding:14px 0 0}}.lang a{{color:var(--ink);text-decoration:none;font-weight:700;font-size:13px;padding:6px 11px;border-radius:999px;background:#fff;border:1px solid var(--line)}}.lang a.on{{background:var(--green);color:#fff;border-color:var(--green)}}
.hero{{text-align:center;padding:8px 0 4px}}.hero h1{{margin:6px 0 0;font:600 clamp(40px,12vw,58px)/1.05 Georgia,"Times New Roman",serif;letter-spacing:.06em;text-transform:uppercase;color:var(--green)}}
.hero p{{margin:6px 0 0;letter-spacing:.2em;text-transform:uppercase;font-size:13px;color:#5A6B60}}.hero .ptitle{{letter-spacing:0;text-transform:none;font-size:15px;margin-top:10px;font-weight:600;color:var(--ink)}}
.cover{{margin:14px 0 0;border-radius:24px;overflow:hidden;aspect-ratio:16/8;background:var(--green)}}.cover img{{width:100%;height:100%;object-fit:cover;display:block}}
.search{{margin:18px 0 12px}}.search input{{width:100%;font:inherit;padding:14px 18px 14px 46px;border:2px solid var(--line);border-radius:999px;background:#fff url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='20' height='20' fill='none' stroke='%235A6B60' stroke-width='2' stroke-linecap='round'%3E%3Ccircle cx='8.5' cy='8.5' r='6'/%3E%3Cpath d='M13 13l5 5'/%3E%3C/svg%3E") no-repeat 16px center}}
.search input:focus{{outline:3px solid color-mix(in srgb,var(--accent) 35%,white);border-color:var(--accent)}}
.tiles{{display:grid;grid-template-columns:repeat(3,1fr);gap:16px 8px;margin:18px 0}}.tile{{text-align:center;text-decoration:none;color:var(--ink)}}
.tile span{{display:grid;place-items:center;width:74px;height:74px;border-radius:50%;margin:0 auto 8px;font-size:30px}}.tile small{{display:block;font-size:14px;font-weight:600;line-height:1.25}}
.card{{background:#fff;border:2px solid var(--line);border-radius:20px;padding:16px 20px;margin:14px 0}}.card h3{{margin:0 0 4px;font-size:17px}}.card p{{margin:4px 0;color:#3b4d43;font-size:16px}}
.em{{background:#FFE9E3;border-color:#FFD2C6}}.em h3{{font-size:13px;letter-spacing:.16em;text-transform:uppercase;color:#8a3a26}}.em .chips a{{background:#fff;color:var(--ink)}}.em b{{color:#B0452B}}
.bar{{position:sticky;top:0;z-index:5;background:var(--bg);display:flex;align-items:center;gap:10px;padding:12px 0}}.bar button{{font:inherit;font-weight:700;border:2px solid var(--line);background:#fff;border-radius:999px;padding:8px 16px;cursor:pointer;color:var(--green)}}
section{{background:#fff;border:2px solid var(--line);border-radius:22px;padding:18px 20px;margin:0 0 16px}}
.js section{{display:none}}.js section.on{{display:block}}.js #view{{display:none}}.js .viewing #view{{display:block}}.js .viewing #hb,.js .viewing #hb2{{display:none}}.js .viewing:not(.searching) .search{{display:none}}
ul.nobul{{list-style:none;padding-left:4px}}h2{{margin:0 0 10px;font-size:22px;color:var(--green)}}h3{{margin:16px 0 6px;font-size:17px}}ul{{margin:6px 0;padding-left:20px}}li{{margin:4px 0}}p{{margin:8px 0}}.muted{{color:#5A6B60}}
.code{{display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:#FDEBD3;border-radius:14px;padding:10px 14px;margin:8px 0}}.code span{{font-size:14px;color:#5A6B60;min-width:110px}}.code b{{font-size:20px;letter-spacing:.04em;word-break:break-all}}
.copy,.btn{{font:inherit;font-weight:700;border:0;border-radius:999px;padding:9px 16px;background:var(--accent);color:#fff;text-decoration:none;display:inline-block;cursor:pointer}}.btn.alt{{background:var(--green)}}.btn{{margin:6px 0}}
.gal{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}}.gal img{{width:100%;aspect-ratio:4/3;object-fit:cover;border-radius:12px;display:block}}
.place{{border-top:1px solid var(--line);padding:10px 0}}.place p{{margin:2px 0 4px;color:#3b4d43}}.place a,.chips a{{color:var(--green);font-weight:700}}
.chips{{display:flex;flex-wrap:wrap;gap:8px}}.chips a{{background:#FDEBD3;border-radius:999px;padding:8px 14px;text-decoration:none}}
.hostrow{{display:flex;align-items:center;gap:12px}}.hostph{{width:56px;height:56px;border-radius:50%;object-fit:cover}}
.none{{text-align:center;color:#5A6B60;padding:20px 0}}
footer{{text-align:center;color:#5A6B60;font-size:14px;padding:10px 16px 40px}}footer a{{color:var(--green)}}
</style></head><body><div class="wrap">
<div class="lang">{switch}</div>
<div id="home">
<div id="hb">
<div class="hero"><h1>{T["hello"]}</h1><p>{T["enjoy"]}</p><p class="ptitle">{E(d["title"])}</p></div>
<div class="cover">{cover}</div>
</div>
<div class="search"><input id="q" type="search" placeholder="{T["search"]}" aria-label="{T["search"]}" autocomplete="off"></div>
<div id="hb2">
<div class="tiles" id="tiles">{tiles}</div>
<div class="card"><h3>{T["save"]}</h3><p>{T["save_t"]}</p></div>
<div class="card em"><h3>{T["emerg"]}</h3><div class="chips">{emerg}</div></div>
</div>
</div>
<div id="view"><div class="bar"><button id="back" type="button">← {T["home"]}</button></div>
<div id="none" class="none" hidden>{T["noresult"]}</div>
<main>{body}</main></div>
<footer>{T["made"]} <a href="{E(base_url)}/criar-guia">{E(brand)}</a></footer>
</div>
<script>
document.documentElement.className='js';
var secs=[].slice.call(document.querySelectorAll('section')),body=document.body;
function norm(s){{return (s||'').toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g,'').replace(/[^a-z0-9]+/g,'')}}
function openSec(id){{body.classList.remove('searching');secs.forEach(function(s){{s.classList.toggle('on',s.id==='s-'+id)}});body.classList.add('viewing');document.getElementById('none').hidden=true;window.scrollTo(0,0)}}
function goHome(){{body.classList.remove('viewing');body.classList.remove('searching');secs.forEach(function(s){{s.classList.remove('on')}});document.getElementById('q').value='';history.replaceState(null,'',location.pathname+location.search)}}
document.querySelectorAll('.tile').forEach(function(a){{a.onclick=function(e){{e.preventDefault();history.pushState({{s:a.dataset.s}},'','#'+a.dataset.s);openSec(a.dataset.s)}}}});
document.getElementById('back').onclick=function(){{if(history.state&&history.state.s)history.back();else goHome()}};
window.addEventListener('popstate',function(){{var h=location.hash.slice(1);if(h&&document.getElementById('s-'+h))openSec(h);else goHome()}});
document.getElementById('q').addEventListener('input',function(){{var q=norm(this.value.trim());if(!q){{goHome();return}}var n=0;secs.forEach(function(s){{var m=norm(s.textContent).indexOf(q)>=0;s.classList.toggle('on',m);if(m)n++}});body.classList.add('viewing');body.classList.add('searching');document.getElementById('none').hidden=n>0}});
if(location.hash&&document.getElementById('s-'+location.hash.slice(1)))openSec(location.hash.slice(1));
document.querySelectorAll('.copy').forEach(function(b){{b.onclick=function(){{var t=b.dataset.t;(navigator.clipboard?navigator.clipboard.writeText(t):Promise.reject()).then(function(){{b.textContent={js_copied}}},function(){{b.textContent={js_sel}}})}}}})
</script>
</body></html>'''
