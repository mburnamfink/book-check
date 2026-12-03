"""Reading suggestions: pick unread owned books, enriched with public summaries and ratings.

Unread = owned (books table) minus anything matching a review on the review site, minus books
dismissed from the suggestions ("already read" / "not interested"). Kindle "borrowed (Prime)" rows are skipped.

Metadata sources (cached in SQLite table `book_meta`, keyed by normalized title + author):
  - Hardcover (hardcover.app GraphQL; needs HARDCOVER_TOKEN in ~/.config/book-check/hardcover.env)
  - Open Library (no key; descriptions are often good, ratings come from very few votes)

A background thread enriches the unread pile slowly, so picks become rating-weighted over time.
"""
import difflib, json, math, os, random, re, sqlite3, threading, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "data" / "library.db"
HC_CONF = Path(os.environ.get("BOOKCHECK_HARDCOVER_CONF", Path.home() / ".config/book-check/hardcover.env"))
UA = {"User-Agent": "book-check/1.0 (+https://github.com/mburnamfink/book-check)"}
META_TTL_DAYS = 90

SCHEMA = """
CREATE TABLE IF NOT EXISTS book_meta (
  key TEXT PRIMARY KEY, data TEXT NOT NULL, fetched_at TEXT NOT NULL, sources TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS dismissed (
  key TEXT PRIMARY KEY, title TEXT, reason TEXT, at TEXT DEFAULT (datetime('now','localtime'))
);
"""


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init():
    with db() as con:
        con.executescript(SCHEMA)


def hc_token():
    if not HC_CONF.exists():
        return ""
    for ln in HC_CONF.read_text().splitlines():
        if ln.strip().startswith("HARDCOVER_TOKEN="):
            tok = ln.split("=", 1)[1].strip().strip('"').strip("'")
            return tok[7:].strip() if tok.lower().startswith("bearer ") else tok
    return ""


def http_json(url, data=None, headers=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def clean_desc(d, limit=700):
    d = re.sub(r"<[^>]+>", " ", d or "")
    d = re.sub(r"\[\d+\]|\(\[source\]\[\d+\]\)|\[source\]\[\d+\]|-{3,}.*$", " ", d, flags=re.S)
    d = re.sub(r"\s+", " ", d).strip().strip('"')
    if len(d) <= limit:
        return d
    cut = d[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return (cut[:end + 1] if end > limit * 0.5 else cut.rsplit(" ", 1)[0] + "…")


# ---------------------------------------------------------------- query helpers
def main_title(t):
    """'American Ulysses: A Life of ... (Series Book 2) [Edition]' -> 'American Ulysses'"""
    t = re.sub(r"[\(\[].*?[\)\]]", " ", t or "")
    t = re.split(r":|;| - | — | – ", t)[0]
    return re.sub(r"\s+", " ", t).strip() or (t or "").strip()


def surname(authors):
    """Best-effort surname of the first author from messy sheet/receipt strings."""
    a = re.split(r",|;| and |&", (authors or "").replace(":", " "))[0]
    w = [x for x in re.findall(r"[^\s.]+", a) if x.lower() not in ("jr", "sr", "ii", "iii", "phd", "md", "dr", "sir")]
    return w[-1] if w else ""


def _norm(s):
    return re.sub(r"[^a-z]", "", (s or "").lower())


def author_ok(want, got_names):
    """True if no author known, or the wanted surname (fuzzily) appears among result author names."""
    sn = _norm(surname(want))
    if not sn:
        return True
    for name in got_names or []:
        for tok in re.findall(r"[^\s.,]+", name):
            if difflib.SequenceMatcher(None, sn, _norm(tok)).ratio() >= 0.8:
                return True
    return False


# ---------------------------------------------------------------- sources
OL_FIELDS = "key,title,author_name,first_publish_year,ratings_average,ratings_count,cover_i,subject,number_of_pages_median"


def fetch_openlibrary(title, author):
    mt, sn = main_title(title), surname(author)
    attempts = [{"title": mt, "author": sn}] if sn else []
    attempts.append({"title": mt})
    d = None
    for q in attempts:
        q.update(limit=5, fields=OL_FIELDS)
        docs = http_json("https://openlibrary.org/search.json?" + urllib.parse.urlencode(q)).get("docs", [])
        d = next((x for x in docs if author_ok(author, x.get("author_name"))), None)
        if d:
            break
    if not d:
        return {}
    out = {"ol_url": f"https://openlibrary.org{d['key']}", "year": d.get("first_publish_year"),
           "ol_authors": ", ".join(d.get("author_name", [])[:3])}
    if d.get("ratings_count"):
        out["ol_rating"], out["ol_count"] = round(d["ratings_average"], 2), d["ratings_count"]
    if d.get("number_of_pages_median"):
        out["ol_pages"] = d["number_of_pages_median"]
    if d.get("cover_i"):
        out["cover"] = f"https://covers.openlibrary.org/b/id/{d['cover_i']}-M.jpg"
    out["subjects"] = [s for s in d.get("subject", [])[:40] if len(s) < 30][:5]
    try:
        w = http_json(f"https://openlibrary.org{d['key']}.json")
        desc = w.get("description", "")
        out["ol_desc"] = clean_desc(desc.get("value", "") if isinstance(desc, dict) else desc)
    except Exception:
        pass
    return out


HC_QUERY = """query($q: String!) { search(query: $q, query_type: "Book", per_page: 3) { results } }"""
HC_PAGES = """query($id: Int!) { books_by_pk(id: $id) { pages } }"""


def hc_gql(query, variables, token):
    res = http_json("https://api.hardcover.app/v1/graphql",
                    data=json.dumps({"query": query, "variables": variables}).encode(),
                    headers={"Content-Type": "application/json", "authorization": f"Bearer {token}"})
    if res.get("errors"):
        raise RuntimeError(res["errors"][0].get("message", "hardcover error"))
    return res["data"]


def fetch_hardcover(title, author, token):
    q = f"{main_title(title)} {surname(author)}".strip()
    results = hc_gql(HC_QUERY, {"q": q}, token)["search"]["results"]
    if isinstance(results, str):
        results = json.loads(results)
    docs = [h["document"] for h in results.get("hits", [])]
    doc = next((d for d in docs if author_ok(author, d.get("author_names"))), None)
    if not doc:
        return {}
    out = {"hc_url": f"https://hardcover.app/books/{doc.get('slug')}" if doc.get("slug") else "",
           "hc_desc": clean_desc(doc.get("description") or ""),
           "hc_authors": ", ".join((doc.get("author_names") or [])[:3]),
           "year": doc.get("release_year")}
    if doc.get("ratings_count"):
        out["hc_rating"], out["hc_count"] = round(float(doc.get("rating") or 0), 2), doc["ratings_count"]
    try:
        pages = (hc_gql(HC_PAGES, {"id": int(doc["id"])}, token).get("books_by_pk") or {}).get("pages")
        if pages:
            out["hc_pages"] = int(pages)
    except Exception:
        pass
    img = doc.get("image") or {}
    if isinstance(img, dict) and img.get("url"):
        out["cover_hc"] = img["url"]
    return out


def get_meta(key, title, author, force=False):
    """Cached metadata for one book; fetches from sources that haven't been tried yet."""
    token = hc_token()
    with db() as con:
        row = con.execute("SELECT * FROM book_meta WHERE key=?", (key,)).fetchone()
    data, sources = ({}, set()) if row is None or force else (json.loads(row["data"]), set(row["sources"].split(",")) - {""})
    if row is not None and not force:
        age_days = (time.time() - time.mktime(time.strptime(row["fetched_at"], "%Y-%m-%d %H:%M:%S"))) / 86400
        if age_days > META_TTL_DAYS:
            data, sources = {}, set()
    changed = False
    if "ol2" not in sources:  # (sources are versioned: "ol2"/"hc2" include page counts)
        try:
            data.update({k: v for k, v in fetch_openlibrary(title, author).items() if v})
            sources.add("ol2"); changed = True
        except Exception as e:
            data["ol_error"] = str(e)[:100]
    if token and "hc2" not in sources:
        try:
            data.update({k: v for k, v in fetch_hardcover(title, author, token).items() if v})
            sources.add("hc2"); changed = True
        except Exception as e:
            data["hc_error"] = str(e)[:100]
    if changed:
        with db() as con:
            con.execute("INSERT OR REPLACE INTO book_meta VALUES (?,?,?,?)",
                        (key, json.dumps(data), time.strftime("%Y-%m-%d %H:%M:%S"), ",".join(sorted(sources))))
    return data


def public_rating(m):
    """(rating, count, source) preferring the larger sample."""
    opts = [(m.get("hc_rating"), m.get("hc_count", 0), "Hardcover"), (m.get("ol_rating"), m.get("ol_count", 0), "Open Library")]
    opts = [o for o in opts if o[0]]
    return max(opts, key=lambda o: o[1]) if opts else (None, 0, None)


def pages_of(m):
    return (m or {}).get("hc_pages") or (m or {}).get("ol_pages")


def weight(m, short=0.0):
    """Rating weight x length weight.

    Rating: shrink toward 3.8 with few votes, then favour higher ratings (4.3 ~ 2x, 3.3 ~ 0.5x).
    Length: short in 0..3. Multiplier is (350 / pages) ** (short / 2), so at short=2 a 175-page book is 2x
    and a 700-page book is 0.5x. Unknown page counts are neutral.
    """
    m = m or {}
    w = 1.0
    r, n, _ = public_rating(m)
    if r:
        adj = (r * n + 3.8 * 10) / (n + 10)
        w *= math.exp((adj - 3.8) * 1.4)
    pg = pages_of(m)
    if short and pg:
        w *= (350 / max(pg, 60)) ** (short / 2)
    return w


# ---------------------------------------------------------------- candidates
class Recommender:
    def __init__(self, lib, keyfn):
        self.lib, self.keyfn = lib, keyfn  # lib: bookcheck.Library ; keyfn(entry) -> stable key
        self.lock = threading.Lock()

    def unread(self):
        with self.lib.lock:
            entries = list(self.lib.entries)
        read = [e for e in entries if e.kind == "read"]
        read_by_st = {}
        for e in read:
            read_by_st.setdefault(e.st, []).append(e)
        with db() as con:
            dismissed = {r["key"] for r in con.execute("SELECT key FROM dismissed")}
        groups = {}
        for e in entries:
            if e.kind != "owned" or "borrowed" in e.notes.lower():
                continue
            hits = read_by_st.get(e.st, [])
            if any(not e.at or not h.at or (e.at & h.at) for h in hits):
                continue
            k = self.keyfn(e)
            if k in dismissed:
                continue
            g = groups.setdefault(k, {"key": k, "title": e.title, "authors": e.authors, "where": set(), "notes": set(),
                                      "link": ""})
            g["where"].update(w.strip() for w in e.where.split("+") if w.strip())
            if e.notes:
                g["notes"].add(e.notes)
            if not g["authors"] and e.authors:
                g["authors"] = e.authors
            if e.link and not g["link"]:
                g["link"] = e.link
        return list(groups.values())

    def cached_meta(self, keys):
        out = {}
        with db() as con:
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                for r in con.execute(f"SELECT key, data FROM book_meta WHERE key IN ({','.join('?' * len(chunk))})", chunk):
                    out[r["key"]] = json.loads(r["data"])
        return out

    def pick(self, n=6, exclude=(), short=0.0):
        pool = [b for b in self.unread() if b["key"] not in set(exclude)]
        meta = self.cached_meta([b["key"] for b in pool])
        chosen = []
        while pool and len(chosen) < n:
            ws = [weight(meta.get(b["key"]), short) for b in pool]
            i = random.choices(range(len(pool)), weights=ws)[0]
            chosen.append(pool.pop(i))
        with ThreadPoolExecutor(6) as ex:
            metas = list(ex.map(lambda b: get_meta(b["key"], b["title"], b["authors"]), chosen))
        out = []
        for b, m in zip(chosen, metas):
            r, cnt, src = public_rating(m)
            out.append({
                "key": b["key"], "title": b["title"],
                "authors": b["authors"] or m.get("hc_authors") or m.get("ol_authors", ""),
                "where": sorted(b["where"]), "notes": sorted(b["notes"]), "amazon": b["link"],
                "summary": m.get("hc_desc") or m.get("ol_desc") or "",
                "rating": r, "rating_count": cnt, "rating_source": src,
                "year": m.get("year"), "pages": pages_of(m), "cover": m.get("cover_hc") or m.get("cover"),
                "subjects": m.get("subjects", []), "hardcover": m.get("hc_url"), "openlibrary": m.get("ol_url"),
            })
        return {"unread_count": len(pool) + len(chosen), "picks": out}

    def dismiss(self, key, title, reason):
        with db() as con:
            con.execute("INSERT OR REPLACE INTO dismissed(key,title,reason) VALUES (?,?,?)", (key, title, reason))

    def enrich_loop(self, per_book_sleep=2.0):
        """Slowly fill metadata for the whole unread pile (OL ~1 req/s politeness, Hardcover 60/min)."""
        time.sleep(30)
        while True:
            try:
                pool = self.unread()
                have = {}
                with db() as con:
                    for r in con.execute("SELECT key, sources FROM book_meta"):
                        have[r["key"]] = set(r["sources"].split(","))
                want = {"ol2", "hc2"} if hc_token() else {"ol2"}
                todo = [b for b in pool if not want <= have.get(b["key"], set())]
                random.shuffle(todo)
                for b in todo:
                    get_meta(b["key"], b["title"], b["authors"])
                    time.sleep(per_book_sleep)
            except Exception as e:
                print(json.dumps({"enrich_error": str(e)[:200]}), flush=True)
            time.sleep(3600)

    def enrich_status(self):
        pool = self.unread()
        keys = [b["key"] for b in pool]
        meta = self.cached_meta(keys)
        rated = sum(1 for m in meta.values() if public_rating(m)[0])
        paged = sum(1 for m in meta.values() if pages_of(m))
        return {"unread": len(pool), "with_metadata": len(meta), "rated": rated, "with_pages": paged,
                "hardcover": bool(hc_token())}
