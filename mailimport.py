"""Import Kindle / Kobo ebook purchases from Gmail receipts (IMAP, read-only).

Config: ~/.config/book-check/imap.env  (chmod 600)
    GMAIL_USER=...
    GMAIL_APP_PASSWORD=...
    BACKFILL_SINCE=2026-11-15      # optional

CLI (for debugging):
    python3 mailimport.py dump OUTDIR     # save matching receipts as .eml
    python3 mailimport.py parse FILE.eml  # show what would be imported
"""
import email, email.policy, html as htmllib, imaplib, os, re, sqlite3, sys, time
from datetime import date, datetime, timedelta
from pathlib import Path

CONF = Path(os.environ.get("BOOKCHECK_IMAP_CONF", Path.home() / ".config/book-check/imap.env"))
HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "data" / "library.db"
DEFAULT_SINCE = "2026-11-15"

# Gmail search for candidate receipts; parsers below decide what is actually a book.
GMAIL_QUERY = '{from:digital-no-reply@amazon.com from:noreply@kobo.com}'


def load_conf():
    conf = {}
    if CONF.exists():
        for ln in CONF.read_text().splitlines():
            if "=" in ln and not ln.lstrip().startswith("#"):
                k, v = ln.split("=", 1)
                conf[k.strip()] = v.strip().strip('"').strip("'")
    return conf


def configured():
    c = load_conf()
    return bool(c.get("GMAIL_USER") and c.get("GMAIL_APP_PASSWORD"))


def connect(conf):
    m = imaplib.IMAP4_SSL("imap.gmail.com")
    m.login(conf["GMAIL_USER"], conf["GMAIL_APP_PASSWORD"].replace(" ", ""))
    m.select('"[Gmail]/All Mail"', readonly=True)
    return m


def search(m, since):
    d = since.strftime("%Y/%m/%d")
    typ, data = m.uid("SEARCH", "X-GM-RAW", f'"{GMAIL_QUERY} after:{d}"')
    if typ != "OK":
        raise RuntimeError(f"search failed: {data}")
    return data[0].split()


def fetch(m, uid):
    typ, data = m.uid("FETCH", uid, "(BODY.PEEK[])")  # PEEK: never marks as read
    return email.message_from_bytes(data[0][1], policy=email.policy.default)


# ---------------------------------------------------------------- parsing
def body_text(msg):
    """Plain-text body; falls back to crude HTML->text."""
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        txt = part.get_content()
        if len(txt.strip()) > 40:
            return txt
    part = msg.get_body(preferencelist=("html",))
    if part is None:
        return ""
    h = part.get_content()
    h = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|td|th|li|h\d|table)>", "\n", h)
    h = re.sub(r"<[^>]+>", " ", h)
    h = htmllib.unescape(h)
    lines = [re.sub(r"[ \t ‌]+", " ", ln).strip() for ln in h.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def parse(msg):
    """Return list of {title, authors, where, link, isbn} for ebook purchases in this email."""
    frm = (msg.get("From") or "").lower()
    if "amazon" in frm:
        return parse_amazon(msg)
    if "kobo" in frm or "rakuten" in frm:
        return parse_kobo(msg)
    return []


AMZ_ITEM = re.compile(r"amazon\.com/dp/([A-Z0-9]{10})/ref=TE_DP")


def parse_amazon(msg):
    """Kindle receipts from digital-no-reply@amazon.com.

    Purchase:  '...(https://www.amazon.com/dp/ASIN/ref=TE_DP)' line, then title line, then 'Sold by: ...'
    Refund:    'Item(s) Returned: <title> Kindle Edition Sold by ...'  -> {"refund": True}
    No author is given in either.
    """
    subj = msg.get("Subject") or ""
    text = body_text(msg)
    if "Item(s) Returned:" in text:
        out = []
        for m in re.finditer(r"Item\(s\) Returned:\s*(.+?)\s+Kindle Edition\s+Sold by", text, re.S):
            out.append({"refund": True, "title": " ".join(m.group(1).split()), "where": "Kindle"})
        return out
    if "order of" not in subj.lower() or "kindle" not in text.lower():
        return []  # not a Kindle ebook purchase (apps, music, etc.)
    out, lines = [], text.splitlines()
    for i, ln in enumerate(lines):
        m = AMZ_ITEM.search(ln)
        if not m:
            continue
        title = ""
        for nxt in lines[i + 1:i + 6]:
            nxt = nxt.strip()
            if not nxt:
                continue
            if nxt.startswith("Sold by"):
                break
            title = re.sub(r"^\[(.*)\]\(.*\)$", r"\1", nxt)
            break
        if title:
            out.append({"title": title, "authors": "", "where": "Kindle",
                        "link": f"https://www.amazon.com/dp/{m.group(1)}"})
    return out


def parse_kobo(msg):
    """Receipts / pre-order confirmations from noreply@kobo.com:
         'N. ITEM' / '--------' / <title> / 'By: a, b' / ['Available  <date>'] / STATUS / <status>
    """
    subj = (msg.get("Subject") or "").lower()
    if "receipt" not in subj and "pre-order" not in subj:
        return []
    text = body_text(msg)
    out = []
    for block in re.split(r"\n\s*\d+\.\s*ITEM\s*\n-+\s*\n", text)[1:]:
        block = block.split("----------------------------")[0]
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if not lines:
            continue
        title, authors, notes = lines[0], "", []
        for l in lines[1:]:
            if l.startswith("By:"):
                authors = l[3:].strip()
            elif l.startswith("Available"):
                notes.append("pre-order, " + " ".join(l.split()).lower())
        status = ""
        if "STATUS" in lines:
            j = lines.index("STATUS")
            status = lines[j + 2] if len(lines) > j + 2 and set(lines[j + 1]) == {"-"} else ""
        if "audiobook" in block.lower():
            notes.append("audiobook")
        if status and status.lower() not in ("in library", "pre-ordered"):
            notes.append(f"status: {status}")
        out.append({"title": title, "authors": authors, "where": "Kobo", "notes": ", ".join(notes)})
    return out


# ---------------------------------------------------------------- import
def run_once(add_book, check, remove_refunded=None):
    conf = load_conf()
    since = datetime.strptime(conf.get("BACKFILL_SINCE", DEFAULT_SINCE), "%Y-%m-%d").date()
    con = sqlite3.connect(DB_PATH, timeout=30)
    seen = {r[0] for r in con.execute("SELECT msg_id FROM seen_mail")}
    m = connect(conf)
    added, skipped, scanned = [], 0, 0
    try:
        for uid in search(m, since):
            msg = fetch(m, uid)
            mid = (msg.get("Message-ID") or f"uid-{uid.decode()}").strip()
            if mid in seen:
                continue
            scanned += 1
            items = parse(msg)
            results = []
            for i, it in enumerate(items):
                if it.get("refund"):
                    n = remove_refunded(it["title"], it["where"]) if remove_refunded else 0
                    results.append(f"refund:{it['title']} (removed {n})")
                    continue
                dup = check(it["title"], it.get("authors", ""))
                if dup.get("owned") == "yes" and it["where"] in dup.get("owned_where", []):
                    skipped += 1
                    results.append(f"dup:{it['title']}")
                    continue
                add_book(it["title"], it.get("authors", ""), it["where"], it.get("notes", ""),
                         it.get("isbn", ""), it.get("link", ""), source="email",
                         source_ref=f"{mid}#{i}")
                added.append(it["title"])
                results.append(f"added:{it['title']}")
            with con:
                con.execute("INSERT OR REPLACE INTO seen_mail VALUES (?,?,?)",
                            (mid, time.strftime("%Y-%m-%d %H:%M:%S"),
                             "; ".join(results) or f"no books ({msg.get('Subject', '')[:80]})"))
    finally:
        m.logout()
        con.close()
    return (f"ok {time.strftime('%Y-%m-%d %H:%M')}: scanned {scanned} new, "
            f"added {len(added)}, dup {skipped}" + (f" ({'; '.join(added)[:200]})" if added else ""))


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "dump":
        out = Path(sys.argv[2]); out.mkdir(parents=True, exist_ok=True)
        conf = load_conf()
        since = datetime.strptime(sys.argv[3] if len(sys.argv) > 3 else conf.get("BACKFILL_SINCE", DEFAULT_SINCE),
                                  "%Y-%m-%d").date()
        m = connect(conf)
        uids = search(m, since)
        for uid in uids:
            msg = fetch(m, uid)
            (out / f"{uid.decode()}.eml").write_bytes(msg.as_bytes())
            print(uid.decode(), "|", msg.get("From"), "|", msg.get("Subject"))
        m.logout()
    elif cmd == "parse":
        for f in sys.argv[2:]:
            msg = email.message_from_bytes(Path(f).read_bytes(), policy=email.policy.default)
            print(f, "|", msg.get("Subject"), "->", parse(msg))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
