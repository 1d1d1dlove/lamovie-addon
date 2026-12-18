import asyncio
import html as html_lib
import json
import re
import unicodedata
from urllib.parse import quote, urljoin, urlparse
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
import httpx

app = FastAPI(
    title=(
        "LaMovie / Hackstore / Hackstore.is / DoramasFlix / SeriesMetro /"
        " AnimeAV1 Addons"
    )
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

LAMOVIE_BEARER = "eyJpdiI6Im1oSERNSnlWZ2plM09DZ1dBNHV6TXc9PSIsImRhdGEiOiJoclNEEgk2cU4wRzJ0MGRvNVZ0dmt0WmowS1NPZlhWMFZRaElhUnpZVG1FPSJ9"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)

WP_SOURCES = {
    "lamovie": {
        "id": "org.carol.lamovie",
        "name": "LaMovie",
        "base_url": "https://lamovie.org",
        "referer": "https://lamovie.org/",
        "bearer": LAMOVIE_BEARER,
    },
    "hackstore": {
        "id": "org.carol.hackstore",
        "name": "Hackstore.mx",
        "base_url": "https://hackstore.mx",
        "referer": "https://hackstore.mx/",
        "bearer": None,
    },
}

STOPWORDS = {
    "los",
    "las",
    "del",
    "una",
    "uno",
    "por",
    "para",
    "con",
    "sin",
    "the",
    "and",
    "for",
    "from",
    "with",
    "that",
    "this",
    "ver",
    "pelicula",
    "completa",
    "espanol",
    "latino",
    "online",
    "gratis",
    "seriesmetro",
    "animeav1",
}

DORAMAS_SLUG_ALIASES = {
    "tt39201866": ["100-days-of-deception"],
}


def normalize_text(text: str) -> str:
  text = unicodedata.normalize("NFKD", text or "")
  text = "".join(ch for ch in text if not unicodedata.combining(ch))
  return text.lower().strip()


def extract_keywords(texts: list[str], min_len: int = 3) -> set[str]:
  words = set()
  for t in texts:
    for w in re.findall(r"[a-z0-9]+", normalize_text(t)):
      if len(w) >= min_len and w not in STOPWORDS:
        words.add(w)
  return words


def get_source_headers(source: dict, with_auth: bool = False):
  headers = {
      "Accept": "application/json",
      "Referer": source["referer"],
      "User-Agent": USER_AGENT,
  }
  if with_auth and source.get("bearer"):
    headers["Authorization"] = f"Bearer {source['bearer']}"
  return headers


def not_found_stream(source_name: str = ""):
  return []


def unpack_js_packer(html: str) -> str:
  """Desempaqueta eval(function(p,a,c,k,e,d)...) típico de Streamwish/Fastream."""
  match = re.search(
      r"eval\(function\(p,a,c,k,e,d\)\{.*?\}\('(.*?)',(\d+),(\d+),'(.*?)'\.split\('\|'\)",
      html,
      re.DOTALL,
  )
  if not match:
    return ""

  p, a, c, k = (
      match.group(1),
      int(match.group(2)),
      int(match.group(3)),
      match.group(4).split("|"),
  )

  def base_encode(num: int, base: int) -> str:
    chars = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if num == 0:
      return "0"
    res = ""
    while num > 0:
      num, rem = divmod(num, base)
      res = chars[rem] + res
    return res

  d = {}
  for i in range(c - 1, -1, -1):
    key = base_encode(i, a)
    d[key] = k[i] if i < len(k) and k[i] else key

  return re.sub(r"\b\w+\b", lambda m: d.get(m.group(0), m.group(0)), p)


def build_proxy_url(base_url: str, target_url: str, referer: str) -> str:
  return f"{base_url}/proxy?url={quote(target_url, safe='')}&ref={quote(referer, safe='')}"


@app.get("/")
def root():
  return {
      "status": "ok",
      "version": "3.1.1",
      "addons": {
          "Todos (independiente)": "/all/manifest.json",
          "LaMovie": "/lamovie/manifest.json",
          "Hackstore.mx": "/hackstore/manifest.json",
          "Hackstore.is": "/hackstore-is/manifest.json",
          "DoramasFlix": "/doramasflix/manifest.json",
          "SeriesMetro": "/seriesmetro/manifest.json",
          "AnimeAV1": "/animeav1/manifest.json",
      },
  }


def make_manifest(addon_id: str, name: str, description: str):
  return {
      "id": addon_id,
      "version": "3.1.1",
      "name": name,
      "description": description,
      "resources": ["stream"],
      "types": ["movie", "series"],
      "idPrefixes": ["tt"],
      "catalogs": [],
  }


# ---------------- PROXY HLS (MISMA IP DE RENDER) ----------------


@app.get("/proxy")
async def proxy_hls(request: Request, url: str, ref: str = ""):
  if not url.startswith(("http://", "https://")):
    raise HTTPException(status_code=400, detail="URL inválida")

  referer = ref or "https://doramasflix.io/"
  parsed_ref = urlparse(referer)
  origin = f"{parsed_ref.scheme}://{parsed_ref.netloc}"

  headers = {
      "User-Agent": USER_AGENT,
      "Referer": referer,
      "Origin": origin,
  }
  if "range" in request.headers:
    headers["Range"] = request.headers["range"]

  base_url = str(request.base_url).rstrip("/")
  is_m3u8 = (
      ".m3u8" in url.lower()
      or "player.zilla-networks.com/m3u8/" in url.lower()
  )

  if is_m3u8:
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
      resp = await client.get(url, headers=headers)
    if resp.status_code >= 400:
      raise HTTPException(
          status_code=resp.status_code, detail="Error en origen HLS"
      )

    final_url = str(resp.url)
    rewritten_lines = []
    for line in resp.text.splitlines():
      stripped = line.strip()
      if not stripped:
        rewritten_lines.append(line)
      elif stripped.startswith("#"):

        def replace_uri(m):
          abs_u = urljoin(final_url, m.group(1))
          return f'URI="{build_proxy_url(base_url, abs_u, referer)}"'

        rewritten_lines.append(re.sub(r'URI="([^"]+)"', replace_uri, line))
      else:
        abs_u = urljoin(final_url, stripped)
        rewritten_lines.append(build_proxy_url(base_url, abs_u, referer))

    return Response(
        content="\n".join(rewritten_lines),
        media_type="application/vnd.apple.mpegurl",
        headers={"Access-Control-Allow-Origin": "*"},
    )

  client = httpx.AsyncClient(timeout=60.0, follow_redirects=True)
  req = client.build_request("GET", url, headers=headers)
  resp = await client.send(req, stream=True)

  if resp.status_code >= 400:
    await resp.aclose()
    await client.aclose()
    raise HTTPException(status_code=resp.status_code, detail="Error en segmento")

  async def stream_gen():
    try:
      async for chunk in resp.aiter_bytes(chunk_size=65536):
        yield chunk
    finally:
      await resp.aclose()
      await client.aclose()

  out_headers = {"Access-Control-Allow-Origin": "*"}
  for h in ("content-length", "content-range", "accept-ranges"):
    if h in resp.headers:
      out_headers[h] = resp.headers[h]

  return StreamingResponse(
      stream_gen(),
      status_code=resp.status_code,
      media_type=resp.headers.get("content-type", "video/mp2t"),
      headers=out_headers,
  )


# ---------------- MANIFESTS ----------------


@app.get("/all/manifest.json")
def manifest_all():
  return make_manifest(
      "org.carol.all",
      "Latino All-in-One",
      (
          "LaMovie, Hackstore.mx, Hackstore.is, DoramasFlix, SeriesMetro y"
          " AnimeAV1"
      ),
  )


@app.get("/manifest.json")
@app.get("/lamovie/manifest.json")
def manifest_lamovie():
  return make_manifest(
      "org.carol.lamovie",
      "LaMovie Latino",
      "Streams directos desde LaMovie (Vimeos HLS)",
  )


@app.get("/hackstore/manifest.json")
def manifest_hackstore():
  return make_manifest(
      "org.carol.hackstore",
      "Hackstore.mx Latino",
      "Streams directos desde Hackstore.mx (Vimeos HLS)",
  )


@app.get("/hackstore-is/manifest.json")
def manifest_hackstore_is():
  return make_manifest(
      "org.carol.hackstoreis",
      "Hackstore.is Latino",
      "Streams directos desde Hackstore.is (Vimeos HLS)",
  )


@app.get("/doramasflix/manifest.json")
def manifest_doramasflix():
  return make_manifest(
      "org.carol.doramasflix",
      "DoramasFlix Latino",
      "Streams directos desde DoramasFlix (Streamwish / Streamtape)",
  )


@app.get("/seriesmetro/manifest.json")
def manifest_seriesmetro():
  return make_manifest(
      "org.carol.seriesmetro",
      "SeriesMetro Latino",
      "Streams desde SeriesMetro (Fastream HLS)",
  )


@app.get("/animeav1/manifest.json")
def manifest_animeav1():
  return make_manifest(
      "org.carol.animeav1",
      "AnimeAV1",
      "Streams de anime desde AnimeAV1",
  )


# ---------------- FUNCIONES COMUNES ----------------


async def get_imdb_meta(
    client: httpx.AsyncClient, content_type: str, imdb_id: str
):
  url = f"https://v3-cinemeta.strem.io/meta/{content_type}/{imdb_id}.json"
  resp = await client.get(url)
  if resp.status_code != 200:
    return None, None
  meta = resp.json().get("meta", {})
  return meta.get("name"), str(meta.get("releaseInfo", ""))[:4]


async def get_wikidata_titles(
    client: httpx.AsyncClient, imdb_id: str, lang: str, exclude_text: str = ""
):
  titles = []

  def add_title(t):
    t = (t or "").strip()
    if t and t.lower() != exclude_text.lower() and t not in titles:
      titles.append(t)

  try:
    sparql = f"""
        SELECT DISTINCT ?name WHERE {{
          ?item wdt:P345 "{imdb_id}" .
          {{ ?item rdfs:label ?name . }} UNION {{ ?item skos:altLabel ?name . }}
          FILTER(LANG(?name) = "{lang}")
        }} LIMIT 10
        """
    resp = await client.get(
        "https://query.wikidata.org/sparql",
        params={"query": sparql, "format": "json"},
        headers={
            "User-Agent": "LaMovieAddon/3.0 (https://lamovie-addon.onrender.com)"
        },
        timeout=6.0,
    )
    if resp.status_code == 200:
      for b in resp.json().get("results", {}).get("bindings", []):
        add_title(b.get("name", {}).get("value", ""))
  except Exception:
    pass

  return titles


async def get_spanish_titles(
    client: httpx.AsyncClient, imdb_id: str, text: str
):
  titles = await get_wikidata_titles(client, imdb_id, "es", text)

  def add_title(t):
    t = (t or "").strip()
    if t and t.lower() != text.lower() and t not in titles:
      titles.append(t)

  if not titles:
    try:
      resp = await client.get(
          "https://translate.googleapis.com/translate_a/single",
          params={
              "client": "gtx",
              "sl": "en",
              "tl": "es",
              "dt": "t",
              "q": text,
          },
          headers={"User-Agent": USER_AGENT},
          timeout=5.0,
      )
      if resp.status_code == 200:
        data = resp.json()
        translated = "".join(part[0] for part in data[0] if part[0])
        add_title(translated)
    except Exception:
      pass

  if not titles:
    try:
      resp = await client.get(
          "https://api.mymemory.translated.net/get",
          params={"q": text, "langpair": "en|es"},
          timeout=5.0,
      )
      if resp.status_code == 200:
        translated = (
            resp.json().get("responseData", {}).get("translatedText", "")
        )
        add_title(translated)
    except Exception:
      pass

  return titles


async def build_queries(client: httpx.AsyncClient, imdb_id: str, title: str):
  spanish_titles = await get_spanish_titles(client, imdb_id, title)

  raw_queries = list(spanish_titles)
  raw_queries.append(title)

  queries = []
  for t in raw_queries:
    if t and t not in queries:
      queries.append(t)
    if ":" in t:
      for chunk in (t.split(":")[0].strip(), t.split(":")[-1].strip()):
        if chunk and chunk not in queries:
          queries.append(chunk)
    clean_t = re.sub(r"[^a-zA-Z0-9áéíóúÁÉÍÓÚñÑ\s]", " ", t).strip()
    if clean_t and clean_t not in queries:
      queries.append(clean_t)

  return spanish_titles, queries


async def get_episode_post_id(
    client: httpx.AsyncClient, source: dict, show_id, season: int, episode: int
):
  resp = await client.get(
      f"{source['base_url']}/wp-api/v1/single/episodes/list",
      params={
          "_id": show_id,
          "season": season,
          "page": 1,
          "postsPerPage": 50,
      },
      headers=get_source_headers(source),
  )
  if resp.status_code != 200:
    return None
  posts = resp.json().get("data", {}).get("posts", [])
  for ep in posts:
    if (
        int(ep.get("season_number", -1)) == season
        and int(ep.get("episode_number", -1)) == episode
    ):
      return ep.get("_id")
  return None


async def extract_vimeos_hls(
    client: httpx.AsyncClient, embed_url: str, referer: str
):
  embed_url = embed_url.replace("\\/", "/")
  headers = {
      "Referer": referer,
      "User-Agent": USER_AGENT,
      "Accept": (
          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
      ),
  }
  resp = await client.get(embed_url, headers=headers, follow_redirects=True)
  if resp.status_code != 200:
    return None, None

  html = resp.text

  if 'id="playback"' in html:
    form_data = dict(
        re.findall(
            r'<input[^>]+name=["\']([^"\']+)["\'][^>]+value=["\']([^"\']*)["\']',
            html,
        )
    )
    action_match = re.search(r'<form[^>]+action=["\']([^"\']+)["\']', html)
    post_path = action_match.group(1) if action_match else "/embed.html"
    post_url = (
        post_path
        if post_path.startswith("http")
        else f"https://vimeos.net{post_path}"
    )

    post_headers = {
        "Origin": "https://vimeos.net",
        "Referer": str(resp.url),
        "User-Agent": USER_AGENT,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        ),
    }
    post_resp = await client.post(
        post_url, data=form_data, headers=post_headers, follow_redirects=True
    )
    if post_resp.status_code != 200:
      return None, None
    html = post_resp.text

  match = re.search(
      r"XVSPlaybackGuard\.create\(\s*(\{.*?\})\s*\)", html, re.DOTALL
  )
  if not match:
    return None, None

  guard_data = json.loads(match.group(1))
  return guard_data.get("url"), guard_data.get("credential")


# ---------------- EXTRACTOR WP-API (LAMOVIE / HACKSTORE.MX) ----------------


async def fetch_source_streams(
    client: httpx.AsyncClient,
    source: dict,
    content_type: str,
    title: str,
    year: str,
    queries: list,
    season: int,
    episode: int,
):
  found_streams = []
  expected_types = (
      {"movies"} if content_type == "movie" else {"tvshows", "animes"}
  )
  candidates = []
  fallback_candidates = []
  seen_ids = set()

  for q in queries[:4]:
    try:
      search_resp = await client.get(
          f"{source['base_url']}/wp-api/v1/search",
          params={"postType": "any", "q": q, "postsPerPage": 15},
          headers=get_source_headers(source),
      )
    except Exception:
      continue
    if search_resp.status_code != 200:
      continue
    posts = search_resp.json().get("data", {}).get("posts", [])
    for p in posts:
      pid = p.get("_id")
      if not pid or pid in seen_ids:
        continue
      if p.get("type") not in expected_types:
        continue

      seen_ids.add(pid)
      rel_date = str(p.get("release_date", ""))
      year_match = bool(year and year in rel_date)
      has_other_year = bool(
          year and re.search(r"\b(19|20)\d{2}\b", rel_date) and not year_match
      )

      if content_type == "movie" and has_other_year:
        fallback_candidates.append(p)
        continue

      score = (1 if year_match else 0,)
      candidates.append((score, p))

  candidates.sort(key=lambda x: x[0], reverse=True)
  ordered_candidates = [p for _, p in candidates] + fallback_candidates

  if not ordered_candidates:
    return found_streams

  player_headers = get_source_headers(source, with_auth=True)

  for chosen in ordered_candidates[:6]:
    post_id = chosen.get("_id")
    target_id = post_id

    if content_type == "series":
      try:
        ep_id = await get_episode_post_id(
            client, source, post_id, season, episode
        )
      except Exception:
        continue
      if not ep_id:
        continue
      target_id = ep_id

    try:
      player_resp = await client.get(
          f"{source['base_url']}/wp-api/v1/player",
          params={"postId": target_id, "demo": 0},
          headers=player_headers,
      )
    except Exception:
      continue
    if player_resp.status_code != 200:
      continue

    embeds = player_resp.json().get("data", {}).get("embeds", [])
    for embed in embeds:
      embed_url = embed.get("url", "").replace("\\/", "/")
      if "vimeos.net" not in embed_url:
        continue

      try:
        m3u8_url, credential = await extract_vimeos_hls(
            client, embed_url, source["referer"]
        )
      except Exception:
        continue
      if not m3u8_url:
        continue

      lang = embed.get("language", "Latino")
      quality = embed.get("quality", "Full HD")
      req_headers = {
          "Origin": "https://vimeos.net",
          "Referer": "https://vimeos.net/",
          "User-Agent": USER_AGENT,
      }
      if credential:
        req_headers["X-Xvs-Playback"] = credential

      found_streams.append({
          "name": f"{source['name']}\n{quality}",
          "title": f"{chosen.get('title', title)} • {lang} (Vimeos)",
          "url": m3u8_url,
          "behaviorHints": {
              "notWebReady": True,
              "proxyHeaders": {"request": req_headers},
          },
      })
    if found_streams:
      break

  return found_streams


# ---------------- EXTRACTOR HTML (HACKSTORE.IS) ----------------


async def fetch_hackstore_is_streams(
    client: httpx.AsyncClient,
    content_type: str,
    title: str,
    year: str,
    queries: list,
    season: int,
    episode: int,
):
  found_streams = []
  base_url = "https://hackstore.is"
  html_headers = {
      "User-Agent": USER_AGENT,
      "Accept": (
          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
      ),
      "Referer": f"{base_url}/",
  }

  seen_urls = set()
  scored_candidates = []

  if content_type == "movie":
    path_pattern = r"https://hackstore\.is/peliculas/[a-zA-Z0-9\-]+/?"
  else:
    path_pattern = r"https://hackstore\.is/(?:series|animes)/[a-zA-Z0-9\-]+/?"

  search_queries = [title] + [q for q in queries if q != title]

  for q in search_queries[:4]:
    try:
      r = await client.get(
          f"{base_url}/",
          params={"s": q},
          headers=html_headers,
          follow_redirects=True,
      )
    except Exception:
      continue
    if r.status_code != 200:
      continue

    slug_words = [
        w
        for w in re.findall(r"[a-z0-9]+", normalize_text(q))
        if len(w) >= 3 and w not in STOPWORDS
    ]
    if not slug_words:
      continue

    for url in re.findall(path_pattern, r.text):
      clean_url = url.rstrip("/") + "/"
      url_lower = clean_url.lower()
      if clean_url in seen_urls:
        continue

      hits = sum(1 for w in slug_words if w in url_lower)
      has_year = bool(year and year in url_lower)

      if content_type == "movie" and year:
        if has_year and hits >= 1:
          seen_urls.add(clean_url)
          score = (1 if has_year else 0, hits)
          scored_candidates.append((score, clean_url))
      elif hits == len(slug_words) or (has_year and hits >= 1):
        seen_urls.add(clean_url)
        score = (1 if has_year else 0, hits)
        scored_candidates.append((score, clean_url))

  scored_candidates.sort(key=lambda x: x[0], reverse=True)
  candidates = [u for _, u in scored_candidates]

  for page_url in candidates[:4]:
    target_url = page_url
    try:
      page_resp = await client.get(
          target_url, headers=html_headers, follow_redirects=True
      )
    except Exception:
      continue
    if page_resp.status_code != 200:
      continue
    page_html = page_resp.text

    if content_type == "series":
      ep_patterns = [
          rf'href=["\'](https://hackstore\.is/[^"\']*{season}x0?{episode}[^"\']*)["\']',
          rf'href=["\'](https://hackstore\.is/[^"\']*temporada-{season}[^"\']*episodio-0?{episode}[^"\']*)["\']',
      ]
      ep_url = None
      for pat in ep_patterns:
        m = re.search(pat, page_html, re.IGNORECASE)
        if m:
          ep_url = m.group(1)
          break
      if not ep_url:
        continue
      target_url = ep_url
      try:
        page_resp = await client.get(
            target_url, headers=html_headers, follow_redirects=True
        )
      except Exception:
        continue
      if page_resp.status_code != 200:
        continue
      page_html = page_resp.text

    matches = re.findall(
        r'data-player-src=["\'](/play\.php\?[^"\']+)["\'][^>]*>\s*vimeos\s*(?:<span[^>]*>([^<]*)</span>)?',
        page_html,
        re.IGNORECASE,
    )
    if not matches:
      continue

    title_match = re.search(
        r'<meta property=["\']og:title["\'] content=["\']([^"\']+)["\']',
        page_html,
    )
    page_title = (
        html_lib.unescape(title_match.group(1))
        .replace("Descargar ", "")
        .replace(" - HACKSTORE", "")
        if title_match
        else title
    )

    for play_path, quality_raw in matches:
      play_url = f"{base_url}{html_lib.unescape(play_path)}"
      try:
        play_resp = await client.get(
            play_url,
            headers={**html_headers, "Referer": target_url},
            follow_redirects=True,
        )
      except Exception:
        continue
      if play_resp.status_code != 200:
        continue

      vimeos_match = re.search(
          r"https://vimeos\.net/embed-[a-zA-Z0-9]+\.html", play_resp.text
      )
      if not vimeos_match:
        continue
      embed_url = vimeos_match.group(0)

      try:
        m3u8_url, credential = await extract_vimeos_hls(
            client, embed_url, f"{base_url}/"
        )
      except Exception:
        continue
      if not m3u8_url:
        continue

      quality = (quality_raw or "Full HD").strip().title()
      req_headers = {
          "Origin": "https://vimeos.net",
          "Referer": "https://vimeos.net/",
          "User-Agent": USER_AGENT,
      }
      if credential:
        req_headers["X-Xvs-Playback"] = credential

      found_streams.append({
          "name": f"Hackstore.is\n{quality}",
          "title": f"{page_title} • Latino (Vimeos)",
          "url": m3u8_url,
          "behaviorHints": {
              "notWebReady": True,
              "proxyHeaders": {"request": req_headers},
          },
      })
    if found_streams:
      break

  return found_streams


# ---------------- EXTRACTORES DORAMASFLIX (STREAMWISH + PROXY / STREAMTAPE) ----------------


async def extract_streamwish_hls(
    client: httpx.AsyncClient,
    embed_url: str,
    referer: str = "https://doramasflix.io/",
):
  headers = {
      "User-Agent": USER_AGENT,
      "Referer": referer,
  }
  resp = await client.get(embed_url, headers=headers, follow_redirects=True)
  if resp.status_code != 200:
    return None

  unpacked = unpack_js_packer(resp.text)
  search_space = unpacked if unpacked else resp.text

  m3u8_match = re.search(r"https?://[^\s'\"<>]+\.m3u8[^\s'\"<>]*", search_space)
  if m3u8_match:
    return m3u8_match.group(0)

  return None


async def extract_streamtape_mp4(client: httpx.AsyncClient, embed_url: str):
  headers = {
      "User-Agent": USER_AGENT,
      "Referer": "https://streamtape.com/",
  }
  resp = await client.get(embed_url, headers=headers, follow_redirects=True)
  if resp.status_code != 200:
    return None

  html = resp.text
  match = re.search(
      r"getElementById\(['\"](?:robotlink|norobotlink|ideoooolink)['\"]\)\.innerHTML\s*=\s*['\"]([^'\"]+)['\"]\s*\+\s*\(['\"]([^'\"]+)['\"]\)((?:\.substring\(\d+\))+)?",
      html,
  )
  if not match:
    return None

  base_part = match.group(1)
  token_part = match.group(2)
  subs = match.group(3) or ""
  for s in re.findall(r"\.substring\((\d+)\)", subs):
    token_part = token_part[int(s) :]

  url = f"{base_part}{token_part}&stream=1"
  if url.startswith("//"):
    url = "https:" + url

  parsed = urlparse(url)
  if "streamtape." not in parsed.netloc or "/get_video" not in parsed.path:
    return None
  url = url.replace(
      f"{parsed.scheme}://{parsed.netloc}", "https://streamtape.com", 1
  )
  return url


async def resolve_embedshortener(
    client: httpx.AsyncClient, shortener_url: str
):
  headers = {
      "User-Agent": USER_AGENT,
      "Origin": "https://embedshortener.co",
      "Referer": shortener_url,
      "Accept": "text/x-component",
      "Content-Type": "text/plain;charset=UTF-8",
      "Next-Action": "40845ac7230f2132e916a0a6cab98560f430182c88",
  }
  token_match = re.search(r"/e/([A-Za-z0-9\-_\.]+)", shortener_url)
  if not token_match:
    return None
  jwt_token = token_match.group(1)

  resp = await client.post(
      shortener_url,
      content=json.dumps([jwt_token]),
      headers=headers,
      follow_redirects=True,
  )
  if resp.status_code != 200:
    return None

  iframe_match = re.search(r'"iframeUrl"\s*:\s*"([^"]+)"', resp.text)
  return (
      iframe_match.group(1).replace("\\/", "/") if iframe_match else None
  )


async def fetch_doramasflix_streams(
    client: httpx.AsyncClient,
    imdb_id: str,
    content_type: str,
    title: str,
    year: str,
    queries: list,
    season: int,
    episode: int,
    proxy_base_url: str,
):
  found_streams = []
  if content_type != "series":
    return found_streams

  base_url = "https://doramasflix.io"
  headers = {"User-Agent": USER_AGENT, "Referer": f"{base_url}/"}

  candidate_slugs = list(DORAMAS_SLUG_ALIASES.get(imdb_id, []))

  en_aliases = await get_wikidata_titles(client, imdb_id, "en", title)
  ordered_titles = [title] + en_aliases + [q for q in queries if q != title]
  for q in ordered_titles:
    slug = re.sub(r"[^a-z0-9]+", "-", normalize_text(q)).strip("-")
    if slug and slug not in candidate_slugs:
      candidate_slugs.append(slug)

  skip_domains = ("primeload.co", "voe.sx", "bysefujedu.com")

  for slug in candidate_slugs[:8]:
    ep_url = f"{base_url}/capitulos/{slug}-{season}x{episode}"
    try:
      r = await client.get(ep_url, headers=headers, follow_redirects=True)
    except Exception:
      continue
    if r.status_code != 200:
      continue

    short_links = list(
        dict.fromkeys(
            re.findall(
                r"https://embedshortener\.co/e/[A-Za-z0-9\-_\.]+",
                r.text.replace("\\/", "/"),
            )
        )
    )
    if not short_links:
      continue

    for s_url in short_links:
      try:
        iframe_url = await resolve_embedshortener(client, s_url)
      except Exception:
        continue
      if not iframe_url or any(d in iframe_url for d in skip_domains):
        continue

      if "streamtape.com" in iframe_url:
        try:
          mp4_url = await extract_streamtape_mp4(client, iframe_url)
        except Exception:
          continue
        if mp4_url:
          found_streams.append({
              "name": "DoramasFlix\nStreamtape",
              "title": f"{title} {season}x{episode} • DoramasFlix",
              "url": mp4_url,
              "behaviorHints": {"notWebReady": False},
          })
      else:
        try:
          hls_url = await extract_streamwish_hls(
              client, iframe_url, f"{base_url}/"
          )
        except Exception:
          continue
        if hls_url:
          parsed = urlparse(iframe_url)
          ref = f"{parsed.scheme}://{parsed.netloc}/"
          proxied = build_proxy_url(proxy_base_url, hls_url, ref)
          found_streams.append({
              "name": "DoramasFlix\nStreamwish",
              "title": f"{title} {season}x{episode} • DoramasFlix (HLS Proxy)",
              "url": proxied,
              "behaviorHints": {"notWebReady": False},
          })

    if found_streams:
      break

  return found_streams


# ---------------- EXTRACTOR HTML (SERIESMETRO / TREMBED + FASTREAM) ----------------


async def fetch_seriesmetro_streams(
    client: httpx.AsyncClient,
    content_type: str,
    title: str,
    year: str,
    queries: list,
    season: int,
    episode: int,
    proxy_base_url: str,
):
  found_streams = []
  base_url = "https://www3.seriesmetro.net"
  html_headers = {
      "User-Agent": USER_AGENT,
      "Accept": (
          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
      ),
      "Referer": f"{base_url}/",
  }

  seen_urls = set()
  scored_candidates = []

  if content_type == "movie":
    path_pattern = r"https://www3\.seriesmetro\.net/pelicula/[a-zA-Z0-9\-]+/?"
  else:
    path_pattern = r"https://www3\.seriesmetro\.net/(?:serie|series|anime|animes|capitulo)/[a-zA-Z0-9\-]+/?"

  must_match_words = extract_keywords([title], min_len=3) or extract_keywords(
      [title], min_len=2
  )
  search_queries = [title] + [q for q in queries[:3] if q != title]

  for q in search_queries:
    try:
      r = await client.get(
          f"{base_url}/",
          params={"s": q},
          headers=html_headers,
          follow_redirects=True,
      )
    except Exception:
      continue
    if r.status_code != 200:
      continue

    for url in re.findall(path_pattern, r.text):
      clean_url = url.rstrip("/") + "/"
      url_lower = normalize_text(clean_url)
      if clean_url in seen_urls:
        continue

      slug_part = re.split(
          r"/(?:pelicula|serie|series|anime|animes|capitulo)/", url_lower
      )[-1]
      url_tokens = set(re.findall(r"[a-z0-9]+", slug_part))
      hits = len(must_match_words & url_tokens) if must_match_words else 0
      if must_match_words and hits == 0:
        continue

      has_year = bool(year and year in url_lower)

      seen_urls.add(clean_url)
      score = (hits, 1 if has_year else 0)
      scored_candidates.append((score, clean_url))

  scored_candidates.sort(key=lambda x: x[0], reverse=True)
  candidates = [u for _, u in scored_candidates]

  for page_url in candidates[:4]:
    target_url = page_url
    try:
      page_resp = await client.get(
          target_url, headers=html_headers, follow_redirects=True
      )
    except Exception:
      continue
    if page_resp.status_code != 200:
      continue
    page_html = page_resp.text

    title_match = re.search(
        r'<meta property=["\']og:title["\'] content=["\']([^"\']+)["\']',
        page_html,
    )
    page_title = (
        html_lib.unescape(title_match.group(1))
        .replace(" - SERIESMETRO", "")
        .replace(" | SeriesMetro", "")
        if title_match
        else title
    )

    page_title_words = extract_keywords([page_title], min_len=2)
    if must_match_words and not (must_match_words & page_title_words):
      continue

    already_on_ep = False
    if content_type == "series":
      if "/capitulo/" in target_url.lower():
        if re.search(
            rf"temporada-{season}-capitulo-{episode}\b", target_url.lower()
        ):
          already_on_ep = True

      if not already_on_ep:
        ep_patterns = [
            rf'href=["\'](https://www3\.seriesmetro\.net/capitulo/[^"\']*temporada-{season}-capitulo-{episode}/?)["\']',
            rf'href=["\'](https://www3\.seriesmetro\.net/[^"\']*{season}x0?{episode}[^"\']*)["\']',
            rf'href=["\'](https://www3\.seriesmetro\.net/[^"\']*temporada-{season}[^"\']*episodio-0?{episode}[^"\']*)["\']',
            rf'href=["\'](https://www3\.seriesmetro\.net/[^"\']*capitulo-{season}x0?{episode}[^"\']*)["\']',
        ]
        ep_url = None
        for pat in ep_patterns:
          m = re.search(pat, page_html, re.IGNORECASE)
          if m:
            ep_url = html_lib.unescape(m.group(1))
            break
        if not ep_url:
          continue
        target_url = ep_url
        try:
          page_resp = await client.get(
              target_url, headers=html_headers, follow_redirects=True
          )
        except Exception:
          continue
        if page_resp.status_code != 200:
          continue
        page_html = page_resp.text

        title_match = re.search(
            r'<meta property=["\']og:title["\'] content=["\']([^"\']+)["\']',
            page_html,
        )
        page_title = (
            html_lib.unescape(title_match.group(1))
            .replace(" - SERIESMETRO", "")
            .replace(" | SeriesMetro", "")
            if title_match
            else title
        )

    trembed_raw = re.findall(
        r'(?:src|data-src)=["\']([^"\']*\?trembed=[^"\']*)["\']',
        page_html,
        re.IGNORECASE,
    )
    trembed_urls = []
    for raw_u in trembed_raw:
      full_u = urljoin(target_url, html_lib.unescape(raw_u))
      if full_u not in trembed_urls:
        trembed_urls.append(full_u)

    option_labels = {}
    for idx_str, label_raw in re.findall(
        r'href=["\']#options-(\d+)["\'][^>]*>(.*?)</a>',
        page_html,
        re.IGNORECASE | re.DOTALL,
    ):
      clean_label = re.sub(r"<[^>]+>", " ", label_raw)
      clean_label = re.sub(r"\s+", " ", clean_label).strip()
      clean_label = re.sub(
          r"^Opcion\s*\d+\s*-?\s*", "", clean_label, flags=re.IGNORECASE
      ).strip()
      if clean_label:
        option_labels[idx_str] = clean_label

    for tr_url in trembed_urls[:5]:
      m_idx = re.search(r"[?&]trembed=(\d+)", tr_url)
      opt_label = (
          option_labels.get(m_idx.group(1), "Latino") if m_idx else "Latino"
      )
      try:
        tr_resp = await client.get(
            tr_url,
            headers={**html_headers, "Referer": target_url},
            follow_redirects=True,
        )
      except Exception:
        continue
      if tr_resp.status_code != 200:
        continue
      tr_html = tr_resp.text

      embed_candidates = []
      for u in re.findall(
          r"https?://(?:s\d+\.)?fastream\.to/[^\s'\"<>\\]+",
          tr_html.replace("\\/", "/"),
      ):
        if u not in embed_candidates:
          embed_candidates.append(u)
      for u in re.findall(
          r'<iframe[^>]+src=["\']([^"\']+)["\']',
          tr_html,
          re.IGNORECASE,
      ):
        full_emb = urljoin(str(tr_resp.url), html_lib.unescape(u))
        if full_emb not in embed_candidates:
          embed_candidates.append(full_emb)

      for emb in embed_candidates[:3]:
        try:
          hls_url = await extract_streamwish_hls(
              client, emb, str(tr_resp.url)
          )
        except Exception:
          continue
        if hls_url:
          parsed = urlparse(emb)
          ref = (
              f"{parsed.scheme}://{parsed.netloc}/"
              if parsed.netloc
              else f"{base_url}/"
          )
          proxied = build_proxy_url(proxy_base_url, hls_url, ref)
          if not any(s["url"] == proxied for s in found_streams):
            found_streams.append({
                "name": f"SeriesMetro\n{opt_label}",
                "title": f"{page_title} • {opt_label} (Fastream Proxy)",
                "url": proxied,
                "behaviorHints": {"notWebReady": False},
            })

    if found_streams:
      break

  return found_streams


# ---------------- EXTRACTOR HTML / API (ANIMEAV1) ----------------


async def fetch_animeav1_streams(
    client: httpx.AsyncClient,
    content_type: str,
    title: str,
    year: str,
    queries: list,
    season: int,
    episode: int,
    proxy_base_url: str,
):
  found_streams = []
  base_url = "https://animeav1.com"
  api_headers = {
      "User-Agent": USER_AGENT,
      "Accept": "application/json, text/plain, */*",
      "Content-Type": "application/json",
      "Origin": base_url,
      "Referer": f"{base_url}/",
  }
  html_headers = {
      "User-Agent": USER_AGENT,
      "Accept": (
          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
      ),
      "Referer": f"{base_url}/",
  }

  must_match_words = extract_keywords([title], min_len=3) or extract_keywords(
      [title], min_len=2
  )
  all_words = (
      extract_keywords([title] + queries[:4], min_len=3) or must_match_words
  )

  seen_slugs = set()
  scored_candidates = []
  search_queries = [title] + [q for q in queries[:3] if q != title]

  for q in search_queries:
    try:
      r = await client.post(
          f"{base_url}/api/search",
          json={"query": q},
          headers=api_headers,
          follow_redirects=True,
      )
    except Exception:
      continue
    if r.status_code != 200:
      continue

    try:
      items = r.json()
    except Exception:
      items = []
    if isinstance(items, dict):
      items = items.get("results") or items.get("data") or []
    if not isinstance(items, list):
      continue

    for item in items:
      if not isinstance(item, dict):
        continue
      slug = (item.get("slug") or "").strip().strip("/")
      item_title = item.get("title") or ""
      if not slug or slug in seen_slugs:
        continue

      slug_tokens = set(re.findall(r"[a-z0-9]+", normalize_text(slug)))
      title_tokens = set(re.findall(r"[a-z0-9]+", normalize_text(item_title)))
      combined_tokens = slug_tokens | title_tokens

      hits = len(all_words & combined_tokens) if all_words else 0
      strict_hit = (
          bool(must_match_words & combined_tokens) if must_match_words else True
      )
      if all_words and hits == 0:
        continue

      seen_slugs.add(slug)
      score = (1 if strict_hit else 0, hits)
      scored_candidates.append((score, slug, item_title))

  scored_candidates.sort(key=lambda x: x[0], reverse=True)

  for _, slug, item_title in scored_candidates[:4]:
    ep_num = episode if (content_type == "series" and episode > 0) else 1
    target_urls = [
        f"{base_url}/media/{slug}/{ep_num}",
        f"{base_url}/media/{slug}",
    ]

    page_html = ""
    target_url = target_urls[0]
    for cand_url in target_urls:
      try:
        resp = await client.get(
            cand_url, headers=html_headers, follow_redirects=True
        )
      except Exception:
        continue
      if resp.status_code == 200 and "<html" in resp.text.lower():
        target_url = str(resp.url)
        page_html = resp.text
        break

    if not page_html:
      continue

    title_match = re.search(
        r'<meta property=["\']og:title["\'] content=["\']([^"\']+)["\']',
        page_html,
    )
    page_title = (
        html_lib.unescape(title_match.group(1))
        .replace(" - AnimeAV1", "")
        .replace(" | AnimeAV1", "")
        .strip()
        if title_match
        else (item_title or title)
    )

    unescaped_blob = html_lib.unescape(page_html).replace("\\/", "/")
    ep_tag = f" {season}x{episode}" if content_type == "series" else ""

    # 1) Zilla Networks directo con proxyHeaders para evitar HTTP 403 en Nuvio
    zilla_hashes = list(
        dict.fromkeys(
            re.findall(
                r"https?://player\.zilla-networks\.com/(?:play|embed|m3u8)/([a-zA-Z0-9_-]+)",
                unescaped_blob,
            )
        )
    )
    for z_hash in zilla_hashes[:3]:
      m3u8_url = f"https://player.zilla-networks.com/m3u8/{z_hash}"
      if not any(s["url"] == m3u8_url for s in found_streams):
        found_streams.append({
            "name": "AnimeAV1\nZilla HLS",
            "title": f"{page_title}{ep_tag} • AnimeAV1 (Directo)",
            "url": m3u8_url,
            "behaviorHints": {
                "notWebReady": True,
                "proxyHeaders": {
                    "request": {
                        "Referer": "https://player.zilla-networks.com/",
                        "Origin": "https://player.zilla-networks.com",
                        "User-Agent": USER_AGENT,
                    }
                },
            },
        })

    # 2) Fallback a otros embeds si no hubo Zilla
    if not found_streams:
      raw_links = []
      for u in re.findall(r"https?://[^\s'\"<>\\]+", unescaped_blob):
        cleaned = u.rstrip("\\\"',;)")
        if base_url in cleaned:
          continue
        if any(
            host in cleaned.lower()
            for host in (
                ".m3u8",
                ".mp4",
                "streamwish",
                "fastream",
                "streamtape",
                "mp4upload",
                "uqload",
                "filemoon",
                "dood",
                "voe",
                "yourupload",
                "sendvid",
                "ok.ru",
            )
        ):
          if cleaned not in raw_links:
            raw_links.append(cleaned)

      for emb in raw_links[:6]:
        parsed = urlparse(emb)
        host_label = parsed.netloc.replace("www.", "") or "AnimeAV1"
        if ".m3u8" in emb.lower():
          ref = (
              f"{parsed.scheme}://{parsed.netloc}/"
              if parsed.netloc
              else f"{base_url}/"
          )
          proxied = build_proxy_url(proxy_base_url, emb, ref)
          if not any(s["url"] == proxied for s in found_streams):
            found_streams.append({
                "name": f"AnimeAV1\n{host_label}",
                "title": f"{page_title}{ep_tag} • AnimeAV1 (HLS Proxy)",
                "url": proxied,
                "behaviorHints": {"notWebReady": False},
            })
        elif "streamtape." in host_label:
          try:
            mp4_url = await extract_streamtape_mp4(client, emb)
          except Exception:
            mp4_url = None
          if mp4_url and not any(s["url"] == mp4_url for s in found_streams):
            found_streams.append({
                "name": "AnimeAV1\nStreamtape",
                "title": f"{page_title}{ep_tag} • AnimeAV1",
                "url": mp4_url,
                "behaviorHints": {"notWebReady": False},
            })
        else:
          try:
            hls_url = await extract_streamwish_hls(client, emb, target_url)
          except Exception:
            hls_url = None
          if hls_url:
            ref = (
                f"{parsed.scheme}://{parsed.netloc}/"
                if parsed.netloc
                else f"{base_url}/"
            )
            proxied = build_proxy_url(proxy_base_url, hls_url, ref)
            if not any(s["url"] == proxied for s in found_streams):
              found_streams.append({
                  "name": f"AnimeAV1\n{host_label}",
                  "title": f"{page_title}{ep_tag} • AnimeAV1 (HLS Proxy)",
                  "url": proxied,
                  "behaviorHints": {"notWebReady": False},
              })

    if found_streams:
      break

  return found_streams


# ---------------- ENDPOINT UNIFICADO (SIN BLOQUEO POR FUENTES LENTAS) ----------------


@app.get("/all/stream/{content_type}/{content_id}.json")
async def stream_all(request: Request, content_type: str, content_id: str):
  parts = content_id.split(":")
  imdb_id = parts[0]
  season = int(parts[1]) if len(parts) > 1 else 0
  episode = int(parts[2]) if len(parts) > 2 else 0
  proxy_base_url = str(request.base_url).rstrip("/")

  async with httpx.AsyncClient(timeout=12.0) as client:
    title, year = await get_imdb_meta(client, content_type, imdb_id)
    if not title:
      return {"streams": []}

    _, queries = await build_queries(client, imdb_id, title)

    async def run_with_limit(coro, limit_sec: float = 8.0):
      try:
        res = await asyncio.wait_for(coro, timeout=limit_sec)
        return res if isinstance(res, list) else []
      except Exception:
        return []

    results = await asyncio.gather(
        run_with_limit(
            fetch_source_streams(
                client,
                WP_SOURCES["lamovie"],
                content_type,
                title,
                year,
                queries,
                season,
                episode,
            ),
            8.0,
        ),
        run_with_limit(
            fetch_source_streams(
                client,
                WP_SOURCES["hackstore"],
                content_type,
                title,
                year,
                queries,
                season,
                episode,
            ),
            8.0,
        ),
        run_with_limit(
            fetch_hackstore_is_streams(
                client, content_type, title, year, queries, season, episode
            ),
            8.0,
        ),
        run_with_limit(
            fetch_doramasflix_streams(
                client,
                imdb_id,
                content_type,
                title,
                year,
                queries,
                season,
                episode,
                proxy_base_url,
            ),
            9.0,
        ),
        run_with_limit(
            fetch_seriesmetro_streams(
                client,
                content_type,
                title,
                year,
                queries,
                season,
                episode,
                proxy_base_url,
            ),
            9.0,
        ),
        run_with_limit(
            fetch_animeav1_streams(
                client,
                content_type,
                title,
                year,
                queries,
                season,
                episode,
                proxy_base_url,
            ),
            9.0,
        ),
    )

    streams = []
    for res in results:
      streams.extend(res)

    return {"streams": streams}


# ---------------- ENDPOINTS STREAM SEPARADOS ----------------


@app.get("/stream/{content_type}/{content_id}.json")
@app.get("/lamovie/stream/{content_type}/{content_id}.json")
async def stream_lamovie(content_type: str, content_id: str):
  parts = content_id.split(":")
  imdb_id = parts[0]
  season = int(parts[1]) if len(parts) > 1 else 0
  episode = int(parts[2]) if len(parts) > 2 else 0

  async with httpx.AsyncClient(timeout=18.0) as client:
    title, year = await get_imdb_meta(client, content_type, imdb_id)
    if not title:
      return {"streams": []}
    _, queries = await build_queries(client, imdb_id, title)
    streams = await fetch_source_streams(
        client,
        WP_SOURCES["lamovie"],
        content_type,
        title,
        year,
        queries,
        season,
        episode,
    )
    return {"streams": streams}


@app.get("/hackstore/stream/{content_type}/{content_id}.json")
async def stream_hackstore(content_type: str, content_id: str):
  parts = content_id.split(":")
  imdb_id = parts[0]
  season = int(parts[1]) if len(parts) > 1 else 0
  episode = int(parts[2]) if len(parts) > 2 else 0

  async with httpx.AsyncClient(timeout=18.0) as client:
    title, year = await get_imdb_meta(client, content_type, imdb_id)
    if not title:
      return {"streams": []}
    _, queries = await build_queries(client, imdb_id, title)
    streams = await fetch_source_streams(
        client,
        WP_SOURCES["hackstore"],
        content_type,
        title,
        year,
        queries,
        season,
        episode,
    )
    return {"streams": streams}


@app.get("/hackstore-is/stream/{content_type}/{content_id}.json")
async def stream_hackstore_is(content_type: str, content_id: str):
  parts = content_id.split(":")
  imdb_id = parts[0]
  season = int(parts[1]) if len(parts) > 1 else 0
  episode = int(parts[2]) if len(parts) > 2 else 0

  async with httpx.AsyncClient(timeout=18.0) as client:
    title, year = await get_imdb_meta(client, content_type, imdb_id)
    if not title:
      return {"streams": []}
    _, queries = await build_queries(client, imdb_id, title)
    streams = await fetch_hackstore_is_streams(
        client, content_type, title, year, queries, season, episode
    )
    return {"streams": streams}


@app.get("/doramasflix/stream/{content_type}/{content_id}.json")
async def stream_doramasflix(
    request: Request, content_type: str, content_id: str
):
  parts = content_id.split(":")
  imdb_id = parts[0]
  season = int(parts[1]) if len(parts) > 1 else 0
  episode = int(parts[2]) if len(parts) > 2 else 0
  proxy_base_url = str(request.base_url).rstrip("/")

  async with httpx.AsyncClient(timeout=20.0) as client:
    title, year = await get_imdb_meta(client, content_type, imdb_id)
    if not title:
      return {"streams": []}
    _, queries = await build_queries(client, imdb_id, title)
    streams = await fetch_doramasflix_streams(
        client,
        imdb_id,
        content_type,
        title,
        year,
        queries,
        season,
        episode,
        proxy_base_url,
    )
    return {"streams": streams}


@app.get("/seriesmetro/stream/{content_type}/{content_id}.json")
async def stream_seriesmetro(
    request: Request, content_type: str, content_id: str
):
  parts = content_id.split(":")
  imdb_id = parts[0]
  season = int(parts[1]) if len(parts) > 1 else 0
  episode = int(parts[2]) if len(parts) > 2 else 0
  proxy_base_url = str(request.base_url).rstrip("/")

  async with httpx.AsyncClient(timeout=20.0) as client:
    title, year = await get_imdb_meta(client, content_type, imdb_id)
    if not title:
      return {"streams": []}
    _, queries = await build_queries(client, imdb_id, title)
    streams = await fetch_seriesmetro_streams(
        client,
        content_type,
        title,
        year,
        queries,
        season,
        episode,
        proxy_base_url,
    )
    return {"streams": streams}


@app.get("/animeav1/stream/{content_type}/{content_id}.json")
async def stream_animeav1(
    request: Request, content_type: str, content_id: str
):
  parts = content_id.split(":")
  imdb_id = parts[0]
  season = int(parts[1]) if len(parts) > 1 else 0
  episode = int(parts[2]) if len(parts) > 2 else 0
  proxy_base_url = str(request.base_url).rstrip("/")

  async with httpx.AsyncClient(timeout=20.0) as client:
    title, year = await get_imdb_meta(client, content_type, imdb_id)
    if not title:
      return {"streams": []}
    _, queries = await build_queries(client, imdb_id, title)
    streams = await fetch_animeav1_streams(
        client,
        content_type,
        title,
        year,
        queries,
        season,
        episode,
        proxy_base_url,
    )
    return {"streams": streams}
