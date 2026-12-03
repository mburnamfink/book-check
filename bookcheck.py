#!/usr/bin/env python3
"""book-check: "do I already own this book?" service.

Sources:
  - owned: SQLite data/library.db. Seeded once from a CSV export of a spreadsheet,
    then grown by manual adds and Kindle/Kobo receipt emails (mailimport.py).
  - read:  github.com/mburnamfink/book-review-site reviews (sparse clone, pulled hourly).

Stdlib only. Endpoints:
  GET  /                       mobile search + add page
  GET  /check?title=&author=   JSON verdict (also accepts q="Title by Author")
  GET  /recent                 JSON: most recently added owned books
  GET  /next                   reading-suggestions page
  GET  /suggest?exclude=k,k&short=0..3   JSON: six unread owned books (summary, rating, pages);
                               short>0 favours shorter books
  GET  /suggest-status         JSON: metadata enrichment progress
  POST /dismiss  {key, title, reason}   drop a suggestion ("read" / "not interested")
  GET  /status                 JSON source stats
  POST /add      {title, authors, where, notes?, isbn?, link?}  (JSON or form)
  POST /delete   {id}
  POST /refresh  pull reviews + check mail now
"""
import csv, difflib, io, json, os, re, sqlite3, subprocess, threading, time, unicodedata, urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import mailimport
import recommend

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
REVIEWS = DATA / "reviews"
DB_PATH = DATA / "library.db"
# One-time seed: a CSV with columns Title, Author(s), Where, Notes, ISBN, Amazon link.
# Put it at data/owned.csv, or set BOOKCHECK_SEED_CSV_URL (e.g. a Google Sheet export URL).
SEED_CSV_URL = os.environ.get("BOOKCHECK_SEED_CSV_URL", "")
REPO_URL = os.environ.get("BOOKCHECK_REVIEWS_REPO", "https://github.com/mburnamfink/book-review-site.git")
PORT = int(os.environ.get("BOOKCHECK_PORT", "8788"))
REFRESH_SECS = 3600
MAIL_SECS = 900

# ---------------------------------------------------------------- normalization
STOP = {"the", "a", "an", "of", "and", "&", "in", "on", "to", "for"}
SUFFIX_JUNK = re.compile(r"\b(a novel|novel|unabridged|kindle edition|ebook)\b")


def fold(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("’", "'").replace("‘", "'").replace("&", " and ")
    return s


def words(s):
    return re.findall(r"[a-z0-9]+", fold(s).replace("'", ""))


def short_title(t):
    """Main title only: drop subtitle, (series info), [edition] etc."""
    t = fold(t)
    t = re.sub(r"[\(\[].*?[\)\]]", " ", t)
    t = re.split(r"[:;]| - | — | – ", t)[0]
    t = SUFFIX_JUNK.sub(" ", t)
    w = words(t)
    if w and w[0] in ("the", "a", "an") and len(w) > 1:
        w = w[1:]
    return " ".join(w)


def full_title(t):
    t = re.sub(r"[\(\[].*?[\)\]]", " ", fold(t))
    w = [x for x in words(t) if x not in STOP]
    return " ".join(w)


def author_tokens(a):
    return {w for w in words(a) if len(w) > 1}


# ---------------------------------------------------------------- loading
def _prefix_ok(a, b):
    """One full title is a word-prefix of the other, and the shorter is substantial."""
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return (len(short) >= 8 and short.count(" ") >= 1
            and (long_ == short or long_.startswith(short + " ")))


class Entry:
    __slots__ = ("title", "authors", "kind", "where", "notes", "link", "extra", "st", "ft", "at")

    def __init__(self, title, authors, kind, where="", notes="", link="", extra=None):
        self.title, self.authors, self.kind = (title or "").strip(), (authors or "").strip(), kind
        self.where, self.notes, self.link, self.extra = where, notes, link, extra or {}
        self.st, self.ft, self.at = short_title(title), full_title(title), author_tokens(authors)


# ---------------------------------------------------------------- owned-books store
SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  authors TEXT NOT NULL DEFAULT '',
  where_ TEXT NOT NULL DEFAULT '',      -- Kindle / Kobo / Physical / Humble / ...
  notes TEXT NOT NULL DEFAULT '',
  isbn TEXT NOT NULL DEFAULT '',
  link TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL,                 -- sheet / manual / email
  source_ref TEXT,                      -- e.g. email Message-ID + item index
  added_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE UNIQUE INDEX IF NOT EXISTS books_source_ref ON books(source_ref) WHERE source_ref IS NOT NULL;
CREATE TABLE IF NOT EXISTS seen_mail (msg_id TEXT PRIMARY KEY, seen_at TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""
_db_lock = threading.Lock()


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with _db_lock, db() as con:
        con.executescript(SCHEMA)
        if con.execute("SELECT COUNT(*) FROM books").fetchone()[0] == 0:
            seed_from_sheet(con)


def seed_from_sheet(con):
    """One-time import from data/owned.csv, downloading it from SEED_CSV_URL if absent."""
    cache = DATA / "owned.csv"
    if cache.exists():
        text = cache.read_text()
    elif not SEED_CSV_URL:
        print("no seed CSV (data/owned.csv or BOOKCHECK_SEED_CSV_URL); starting empty", flush=True)
        return
    else:
        req = urllib.request.Request(SEED_CSV_URL, headers={"User-Agent": "book-check/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            text = r.read().decode("utf-8")
        cache.write_text(text)
    n = 0
    for row in csv.DictReader(io.StringIO(text)):
        t = (row.get("Title") or "").strip()
        if not t:
            continue
        con.execute("INSERT INTO books(title,authors,where_,notes,isbn,link,source,added_at) "
                    "VALUES (?,?,?,?,?,?,'sheet',datetime('now','localtime'))",
                    (t, (row.get("Author(s)") or "").strip(), (row.get("Where") or "").strip(),
                     (row.get("Notes") or "").strip(), (row.get("ISBN") or "").strip(),
                     (row.get("Amazon link") or "").strip()))
        n += 1
    con.execute("INSERT OR REPLACE INTO meta VALUES ('seeded_from_sheet', ?)", (f"{n} rows {time.ctime()}",))
    print(f"seeded {n} books from sheet", flush=True)


def add_book(title, authors="", where="", notes="", isbn="", link="", source="manual", source_ref=None):
    title = (title or "").strip()
    if not title:
        raise ValueError("title required")
    with _db_lock, db() as con:
        cur = con.execute("INSERT OR IGNORE INTO books(title,authors,where_,notes,isbn,link,source,source_ref) "
                          "VALUES (?,?,?,?,?,?,?,?)",
                          (title, (authors or "").strip(), (where or "").strip(), (notes or "").strip(),
                           (isbn or "").strip(), (link or "").strip(), source, source_ref))
        new_id = cur.lastrowid if cur.rowcount else None
    LIB.reload_owned()
    return new_id


def delete_book(book_id):
    with _db_lock, db() as con:
        n = con.execute("DELETE FROM books WHERE id=?", (int(book_id),)).rowcount
    LIB.reload_owned()
    return n


def remove_refunded(title, where):
    """Delete email-imported copies of a refunded book (sheet/manual rows are never touched)."""
    st = short_title(title)
    with _db_lock, db() as con:
        rows = con.execute("SELECT id, title FROM books WHERE source='email' AND where_=?", (where,)).fetchall()
        ids = [r["id"] for r in rows if short_title(r["title"]) == st]
        for i in ids:
            con.execute("DELETE FROM books WHERE id=?", (i,))
    LIB.reload_owned()
    return len(ids)


def recent_books(limit=30):
    with db() as con:
        rows = con.execute("SELECT * FROM books WHERE source != 'sheet' ORDER BY id DESC LIMIT ?",
                           (limit,)).fetchall()
    return [dict(r) for r in rows]


def load_owned():
    with db() as con:
        rows = con.execute("SELECT * FROM books").fetchall()
    out = []
    for r in rows:
        extra = {"id": r["id"], "source": r["source"], "added_at": r["added_at"]}
        if r["isbn"]:
            extra["isbn"] = r["isbn"]
        out.append(Entry(r["title"], r["authors"], "owned", r["where_"], r["notes"], r["link"], extra))
    return out


def yaml_scalar(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    if len(v) >= 2 and v[0] == v[-1] == '"':
        return json.loads(v) if "\\" in v else v[1:-1]
    return v


def parse_frontmatter(text):
    if not text.startswith("---"):
        return {}
    fm = text.split("---", 2)[1]
    lines = fm.splitlines()
    out, authors, i = {}, [], 0
    while i < len(lines):
        ln = lines[i]
        m = re.match(r"^([a-z_]+):\s*(.*)$", ln)
        if not m:
            i += 1
            continue
        key, val = m.groups()
        i += 1
        if key == "authors":
            cur = None
            while i < len(lines) and (lines[i].startswith(" ") or lines[i].startswith("-")):
                am = re.match(r"^[-\s]*(first|last|role):\s*(.*)$", lines[i])
                if lines[i].lstrip().startswith("- ") or lines[i].startswith("-"):
                    cur = {}
                    authors.append(cur)
                if am and cur is not None:
                    cur[am.group(1)] = yaml_scalar(am.group(2))
                i += 1
            continue
        # folded continuation lines for long quoted scalars
        while i < len(lines) and lines[i].startswith("  ") and not lines[i].lstrip().startswith("- "):
            val += " " + lines[i].strip()
            i += 1
        if key in ("title", "date_reviewed", "rating", "isbn", "type"):
            out[key] = yaml_scalar(val)
    out["authors"] = ", ".join(
        " ".join(x for x in (a.get("first", ""), a.get("last", "")) if x).strip()
        for a in authors if a.get("role", "author") == "author") or ", ".join(
        " ".join(x for x in (a.get("first", ""), a.get("last", "")) if x) for a in authors)
    return out


def sync_reviews():
    if (REVIEWS / ".git").exists():
        subprocess.run(["git", "-C", str(REVIEWS), "pull", "-q", "--ff-only"], check=True, timeout=300)
    else:
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", REPO_URL, str(REVIEWS)],
                       check=True, timeout=600)
        subprocess.run(["git", "-C", str(REVIEWS), "sparse-checkout", "set", "--no-cone",
                        "/content/reviews/*/*/index.md"], check=True)
        subprocess.run(["git", "-C", str(REVIEWS), "checkout", "-q"], check=True, timeout=600)


def load_reviews():
    out = []
    for p in sorted((REVIEWS / "content" / "reviews").glob("*/*/index.md")):
        kind_dir = p.parent.parent.name  # book / audiobook / rpg
        if kind_dir == "rpg":
            continue
        fm = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        if not fm.get("title"):
            continue
        extra = {k: fm[k] for k in ("date_reviewed", "rating", "isbn") if fm.get(k)}
        extra["format"] = kind_dir
        out.append(Entry(fm["title"], fm["authors"], "read", extra=extra,
                         link=f"{kind_dir}/{p.parent.name}"))
    return out


class Library:
    def __init__(self):
        self.entries, self.status, self.lock = [], {}, threading.Lock()

    def reload_owned(self):
        owned = load_owned()
        with self.lock:
            self.entries = owned + [e for e in self.entries if e.kind == "read"]
            self.status["owned_count"] = len(owned)

    def refresh(self):
        st = {"refreshed": time.strftime("%Y-%m-%d %H:%M:%S")}
        read = None
        try:
            sync_reviews()
            st["reviews"] = "ok"
        except Exception as e:
            st["reviews"] = f"git error: {e} (using local copy)"
        try:
            read = load_reviews()
        except Exception as e:
            st["reviews"] = f"error: {e}"
        owned = load_owned()
        with self.lock:
            if read is None:
                read = [e for e in self.entries if e.kind == "read"]
            self.entries = owned + read
            st["owned_count"], st["read_count"] = len(owned), len(read)
            st["mail"] = self.status.get("mail", "not configured")
            self.status = st
        print(json.dumps(st), flush=True)

    def set_mail_status(self, msg):
        with self.lock:
            self.status["mail"] = msg

    def loop(self):
        while True:
            time.sleep(REFRESH_SECS)
            self.refresh()

    # ------------------------------------------------------------ matching
    def check(self, title, author=""):
        qst, qft, qat = short_title(title), full_title(title), author_tokens(author)
        if not qst:
            return {"error": "title required"}
        scored = []
        with self.lock:
            entries = self.entries
        for e in entries:
            ts = max(difflib.SequenceMatcher(None, qst, e.st).ratio(),
                     difflib.SequenceMatcher(None, qft, e.ft).ratio())
            if qst == e.st:
                ts = 1.0
            elif e.ft and qft and _prefix_ok(qft, e.ft):
                ts = max(ts, 0.92)
            if ts < 0.6:
                continue
            if qat:
                au = 1.0 if qat & e.at else 0.0
            else:
                au = None
            score = ts if au is None else 0.75 * ts + 0.25 * au
            scored.append((score, ts, au, e))
        scored.sort(key=lambda x: -x[0])

        def verdict(ts, au):
            if ts >= 0.9 and au != 0.0:
                return "yes"
            if ts >= 0.9 or (ts >= 0.75 and au != 0.0):
                return "maybe"
            return "no"

        matches = []
        for score, ts, au, e in scored[:8]:
            v = verdict(ts, au)
            if v == "no" and matches:
                continue
            matches.append({"verdict": v, "score": round(score, 3), "kind": e.kind, "title": e.title,
                            "authors": e.authors, "where": e.where, "notes": e.notes, "link": e.link,
                            **e.extra})
        matches = [m for m in matches if m["verdict"] != "no"]

        def best(kind):
            vs = [m["verdict"] for m in matches if m["kind"] == kind]
            return "yes" if "yes" in vs else "maybe" if "maybe" in vs else "no"

        owned, read = best("owned"), best("read")
        where = sorted({m["where"] for m in matches if m["kind"] == "owned" and m["verdict"] == owned
                        and owned != "no"})
        return {"query": {"title": title, "author": author}, "owned": owned, "owned_where": where,
                "read": read, "matches": matches}


LIB = Library()


def split_q(q):
    m = re.match(r"^(.*?)\s+(?:by|-|—|–)\s+(.+)$", q.strip(), re.I)
    return (m.group(1), m.group(2)) if m else (q, "")


# ---------------------------------------------------------------- HTTP
PAGE = HERE / "index.html"
NEXT_PAGE = HERE / "next.html"
REC = recommend.Recommender(LIB, lambda e: e.st)


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = u.path.rstrip("/") or "/"
        if path.endswith("/check"):
            title, author = qs.get("title", ""), qs.get("author", "")
            if not title and qs.get("q"):
                title, author = split_q(qs["q"])
            self._send(200, json.dumps(LIB.check(title, author), indent=1))
        elif path.endswith("/status"):
            self._send(200, json.dumps(LIB.status, indent=1))
        elif path.endswith("/suggest-status"):
            self._send(200, json.dumps(REC.enrich_status(), indent=1))
        elif path.endswith("/suggest"):
            ex = [k for k in qs.get("exclude", "").split(",") if k]
            short = min(max(float(qs.get("short", 0) or 0), 0.0), 3.0)
            self._send(200, json.dumps(REC.pick(int(qs.get("n", 6)), ex, short), indent=1))
        elif path.endswith("/next"):
            self._send(200, NEXT_PAGE.read_bytes(), "text/html")
        elif path.endswith("/recent"):
            self._send(200, json.dumps(recent_books(int(qs.get("limit", 30))), indent=1))
        elif path in ("/", "/books", "/index.html"):
            self._send(200, PAGE.read_bytes(), "text/html")
        else:
            self._send(404, '{"error":"not found"}')

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8") if n else ""
        if "json" in (self.headers.get("Content-Type") or ""):
            return json.loads(raw or "{}")
        return {k: v[0] for k, v in parse_qs(raw).items()}

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        try:
            if path.endswith("/refresh"):
                LIB.refresh()
                if mailimport.configured():
                    run_mail()
                self._send(200, json.dumps(LIB.status, indent=1))
            elif path.endswith("/add"):
                b = self._body()
                title = b.get("title", "")
                if not title and b.get("q"):
                    title, b["authors"] = split_q(b["q"])
                authors = b.get("authors", b.get("author", ""))
                dup = LIB.check(title, authors)
                if dup.get("owned") == "yes" and str(b.get("force", "")).lower() not in ("1", "true", "yes"):
                    self._send(409, json.dumps({"error": "already owned (send force=1 to add anyway)",
                                                "check": dup}, indent=1))
                    return
                new_id = add_book(title, authors, b.get("where", ""), b.get("notes", ""),
                                  b.get("isbn", ""), b.get("link", ""))
                self._send(200, json.dumps({"added": new_id, "title": title}))
            elif path.endswith("/dismiss"):
                b = self._body()
                REC.dismiss(b["key"], b.get("title", ""), b.get("reason", "not interested"))
                self._send(200, '{"ok":true}')
            elif path.endswith("/delete"):
                self._send(200, json.dumps({"deleted": delete_book(self._body()["id"])}))
            else:
                self._send(404, '{"error":"not found"}')
        except (ValueError, KeyError) as e:
            self._send(400, json.dumps({"error": str(e)}))

    def log_message(self, fmt, *args):
        pass


def run_mail():
    try:
        LIB.set_mail_status(mailimport.run_once(add_book, LIB.check, remove_refunded))
    except Exception as e:
        LIB.set_mail_status(f"error {time.strftime('%H:%M')}: {e}")
    print(json.dumps({"mail": LIB.status.get("mail")}), flush=True)


def mail_loop():
    while True:
        if mailimport.configured():
            run_mail()
        time.sleep(MAIL_SECS)


def main():
    DATA.mkdir(exist_ok=True)
    init_db()
    recommend.init()
    LIB.refresh()
    threading.Thread(target=REC.enrich_loop, daemon=True).start()
    threading.Thread(target=LIB.loop, daemon=True).start()
    threading.Thread(target=mail_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    print(f"book-check listening on 127.0.0.1:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
