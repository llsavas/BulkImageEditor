# Listing Polisher

Paste an Airbnb listing link, get back one ZIP of cleaned-up, ordered photos.

## Run on your computer
    pip install -r requirements.txt
    python server.py
Open http://localhost:8080 (set PORT to change it).

## Put it on a website
It needs a server, because the page can't read Airbnb from the browser. Any host that runs a Docker container works
(Render, Fly.io, Railway, Google Cloud Run). The included Dockerfile is enough:

    docker build -t listing-polisher .
    docker run -p 8080:8080 listing-polisher

Settings (environment variables): PORT, WORKERS (photos edited at once, default 2; the Dockerfile sets 1 for small hosts), MAX_PHOTOS (default 60), JOBS_PER_IP (default 6 per 10 minutes),
MAX_CONCURRENT_JOBS (default 2), TRUST_PROXY=1 when running behind a proxy so limits count real visitors.

## Your branding
Set these environment variables (on Render: Environment tab) and redeploy:
BRAND_NAME (shown in the header and tab title, default "Listing Polish"), BRAND_TAGLINE, BRAND_COLOR (hex, e.g. #1f5eff).

## What it does
1. Accepts only airbnb.com/rooms/<id> links (nothing else is fetched).
2. Reads the listing page, downloads each photo at the largest size it really has (small photos are never enlarged).
3. Brightens the room while pulling bright windows down so the view outside stays visible (Natural / Brighter / Brightest).
   Fixes colour cast, levels, exposure, shadows and highlights, contrast, colour and clarity; straightens photos only when
   the tilt is clear (a cautious detector: level shots are never touched); crops to 3:2 / 4:3 / 16:9 keeping the detail
   in frame (or keeps the whole photo on a blurred backdrop); light sharpening.
4. Keeps the cover photo first, groups the rest by room, drops near-identical shots, and suggests the strongest photo
   as cover. The results page lets people compare before/after, reorder, remove and choose the cover before downloading.
5. Strips all metadata and returns a ZIP. Jobs are deleted after 30 minutes.

## Know before you launch
- Airbnb's terms restrict automated access, and the page layout can change without notice, so fetching can break
  or be blocked. Have a fallback (let people upload photos instead).
- Photos belong to their owners. The page asks users to confirm they own the photos or have permission.
- Room labels come from Airbnb's own tags and are only a guess, so they order the photos but never name them.

## Free hosting (Koyeb)
Memory use peaks around 130 MB with WORKERS=1, so the free 512 MB instance is enough.
1. Put this folder in a GitHub repository.
2. On koyeb.com: Create service, GitHub, pick the repo, builder "Dockerfile", instance "Free", port 8080, HTTP health check on /.
3. Deploy. Koyeb shows the public address when it is healthy.
Check Koyeb's current free-tier terms first. Other hosts work too (Cloud Run, Render): run the Dockerfile and keep it to ONE instance,
because jobs are held in that instance's memory.

## Modo IA (opcional) e liberação paga

Variáveis de ambiente (Render → Environment). Nada disso vai para o GitHub:

- `GEMINI_API_KEY`: liga o botão "Arrumar com IA". Sem ela o botão não aparece.
- `GEMINI_MODEL`: modelo de imagem (padrão `gemini-2.5-flash-image`).
- `PAY_URL`: link `https://` de pagamento (Pix, Stripe, Mercado Pago...). Aparece no botão "Pagar".
- `UNLOCK_CODES`: códigos separados por vírgula (ex.: `ab12cd,ef34gh`). Cada código libera um anúncio e só vale uma vez (a lista de usados zera se o servidor reiniciar, então troque os códigos depois de usados).
- `TIDY_PAID_MAX` (padrão 15) e `TIDY_FREE_PER_IP_DAY` (padrão 3).

A primeira foto de cada anúncio é grátis; as outras só abrem com um código.

Por padrão só a primeira foto é processada; as outras aparecem borradas e bloqueadas. `UNLOCK_ENABLED=1` reativa a liberação por código (as outras fotos ainda precisariam ser processadas).

### OpenAI (opcional, preferido quando existe)
`OPENAI_API_KEY` (e `OPENAI_MODEL`, padrão `gpt-image-2`). Se existir, o site usa a OpenAI para a edição; senão, o Gemini.

## Guia digital do hóspede (`/criar-guia`)
Uma página pública por apartamento (`/guia/<slug>`), com QR code e link secreto de edição. Os dados ficam no Supabase
(tabela `guide_guides`, acessada só por funções RPC). Variáveis no Render: `SUPABASE_KEY` (chave *publishable*) e,
opcionalmente, `SUPABASE_URL`.

## Cupom e senha mestra
Na tela de resultado há o campo "Tenho um cupom". Variáveis no Render: `ADMIN_CODE` (senha mestra, uso ilimitado, até
`ADMIN_TIDY_MAX` fotos melhoradas, padrão 60) e/ou `UNLOCK_CODES` (códigos de uso único separados por vírgula, até `TIDY_PAID_MAX`).
Um código válido baixa, processa e melhora todas as outras fotos do anúncio.
