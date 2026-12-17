import html as html_lib
import json
import re
from urllib.parse import quote
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import httpx

app = FastAPI(title="LaMovie + Hackstore + Hackstore.is Nuvio Addon")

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

SOURCES = [
    {
        "name": "LaMovie",
        "base_url": "https://lamovie.org",
        "referer": "https://lamovie.org/",
        "bearer": LAMOVIE_BEARER,
    },
    {
        "name": "Hackstore",
        "base_url": "https://hackstore.mx",
        "referer": "https://hackstore.mx/",
        "bearer": None,
    },
]


def get_source_headers(source: dict, with_auth: bool = False):
  headers = {
      "Accept": "application/json",
      "Referer": source["referer"],
      "User-Agent": USER_AGENT,
  }
  if with_auth and source.get("bearer"):
    headers["Authorization"] = f"Bearer {source['bearer']}"
  return headers


@app.get("/")
def root():
  return {
      "status": "ok",
      "addon": "LaMovie + Hackstore + Hackstore.is Latino",
  }


@app.get("/manifest.json")
def get_manifest():
  return {
      "id": "org.carol.lamovie",
      "version": "1.2.1",
      "name": "LaMovie Latino",
      "description": (
          "Streams directos desde LaMovie, Hackstore y Hackstore.is (Vimeos"
          " HLS)"
      ),
      "resources": ["stream"],
      "types": ["movie", "series"],
      "idPrefixes": ["tt"],
      "catalogs": [],
  }


async def get_imdb_meta(
    client: httpx.AsyncClient, content_type: str, imdb_id: str
):
  url = f"https://v3-cinemeta.strem.io/meta/{content_type}/{imdb_id}.json"
  resp = await client.get(url)
  if resp.status_code != 200:
    return None, None
  meta = resp.json().get("meta", {})
  return meta.get("name"), str(meta.get("releaseInfo", ""))[:4]


async def get_spanish_titles(
    client: httpx.AsyncClient, imdb_id: str, text: str
):
  titles = []

  def add_title(t):
    t = (t or "").strip()
    if t and t.lower() != text.lower() and t not in titles:
      titles.append(t)

  # Intento 1: Wikidata por ID de IMDb (etiqueta principal + alias en español)
  try:
    sparql = f"""
        SELECT DISTINCT ?name WHERE {{
          ?item wdt:P345 "{imdb_id}" .
          {{ ?item rdfs:label ?name . }} UNION {{ ?item skos:altLabel ?name . }}
          FILTER(LANG(?name) = "es")
        }} LIMIT 10
        """
    resp = await client.get(
        "https://query.wikidata.org/sparql",
        params={"query": sparql, "format": "json"},
        headers={
            "User-Agent": "LaMovieAddon/1.0 (https://lamovie-addon.onrender.com)"
        },
        timeout=12.0,
    )
    if resp.status_code == 200:
      for b in resp.json().get("results", {}).get("bindings", []):
        add_title(b.get("name", {}).get("value", ""))
  except Exception:
    pass

  # Intento 2: Google Translate (solo si Wikidata no devolvió nada)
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
      )
      if resp.status_code == 200:
        data = resp.json()
        translated = "".join(part[0] for part in data[0] if part[0])
        add_title(translated)
    except Exception:
      pass

  # Intento 3: MyMemory
  if not titles:
    try:
      resp = await client.get(
          "https://api.mymemory.translated.net/get",
          params={"q": text, "langpair": "en|es"},
      )
      if resp.status_code == 200:
        translated = (
            resp.json().get("responseData", {}).get("translatedText", "")
        )
        add_title(translated)
    except Exception:
      pass

  # Intento 4: Lingva
  if not titles:
    try:
      resp = await client.get(
          f"https://lingva.ml/api/v1/en/es/{quote(text)}",
          headers={"User-Agent": USER_AGENT},
      )
      if resp.status_code == 200:
        add_title(resp.json().get("translation", ""))
    except Exception:
      pass

  return titles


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
  seen_ids = set()

  for q in queries:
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
      if p.get("type") in expected_types:
        seen_ids.add(pid)
        candidates.append(p)

  if year:
    candidates.sort(
        key=lambda p: 0 if year in str(p.get("release_date", "")) else 1
    )

  if not candidates:
    return found_streams

  player_headers = get_source_headers(source, with_auth=True)

  for chosen in candidates[:5]:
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


async def fetch_hackstore_is_streams(
    client: httpx.AsyncClient,
    content_type: str,
    title: str,
    year: str,
    queries: list,
    season: int,
    episode: int,
):
  """Scraping clásico de https://hackstore.is/ (búsqueda ?s= y /play.php?u=...)."""
  found_streams = []
  base_url = "https://hackstore.is"
  html_headers = {
      "User-Agent": USER_AGENT,
      "Accept": (
          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
      ),
      "Referer": f"{base_url}/",
  }

  candidates = []
  seen_urls = set()

  if content_type == "movie":
    path_pattern = r"https://hackstore\.is/peliculas/[a-zA-Z0-9\-]+/?"
  else:
    path_pattern = r"https://hackstore\.is/(?:series|animes)/[a-zA-Z0-9\-]+/?"

  for q in queries[:3]:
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
        w.lower() for w in re.findall(r"[a-zA-Z0-9]+", q) if len(w) >= 3
    ]
    for url in re.findall(path_pattern, r.text):
      clean_url = url.rstrip("/") + "/"
      url_lower = clean_url.lower()
      if clean_url in seen_urls:
        continue
      if slug_words and not any(w in url_lower for w in slug_words):
        continue
      seen_urls.add(clean_url)
      candidates.append(clean_url)
    if candidates:
      break

  if year:
    candidates.sort(key=lambda u: 0 if year in u else 1)

  for page_url in candidates[:5]:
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

    # Para series/animes, buscamos el link del episodio (ej: 1x05, temporada-1-episodio-5, etc.)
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

    # Extraer data-player-src="/play.php?..." de la pestaña vimeos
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


@app.get("/debug/{content_type}/{content_id}")
async def debug_lookup(content_type: str, content_id: str):
  imdb_id = content_id.split(":")[0]
  async with httpx.AsyncClient(timeout=20.0) as client:
    title, year = await get_imdb_meta(client, content_type, imdb_id)
    if not title:
      return {"error": "No se encontro metadata en Cinemeta"}
    spanish_titles, queries = await build_queries(client, imdb_id, title)
    found = {}
    for source in SOURCES:
      source_found = {}
      for q in queries:
        try:
          r = await client.get(
              f"{source['base_url']}/wp-api/v1/search",
              params={"postType": "any", "q": q, "postsPerPage": 10},
              headers=get_source_headers(source),
          )
          if r.status_code == 200:
            posts = r.json().get("data", {}).get("posts", [])
            source_found[q] = [
                {
                    "_id": p.get("_id"),
                    "title": p.get("title"),
                    "type": p.get("type"),
                    "release_date": p.get("release_date"),
                }
                for p in posts
            ]
          else:
            source_found[q] = f"HTTP {r.status_code}"
        except Exception as e:
          source_found[q] = str(e)
      found[source["name"]] = source_found
    return {
        "imdb_title": title,
        "year": year,
        "spanish_titles": spanish_titles,
        "queries": queries,
        "results": found,
    }


@app.get("/stream/{content_type}/{content_id}.json")
async def get_streams(content_type: str, content_id: str):
  parts = content_id.split(":")
  imdb_id = parts[0]
  season = int(parts[1]) if len(parts) > 1 else 0
  episode = int(parts[2]) if len(parts) > 2 else 0

  streams = []

  async with httpx.AsyncClient(timeout=20.0) as client:
    title, year = await get_imdb_meta(client, content_type, imdb_id)
    if not title:
      return {"streams": []}

    _, queries = await build_queries(client, imdb_id, title)

    for source in SOURCES:
      source_streams = await fetch_source_streams(
          client, source, content_type, title, year, queries, season, episode
      )
      streams.extend(source_streams)

    hackstore_is_streams = await fetch_hackstore_is_streams(
        client, content_type, title, year, queries, season, episode
    )
    streams.extend(hackstore_is_streams)

  return {"streams": streams}
