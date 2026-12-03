# book-check

*"Do I already own this book?"* — a tiny self-hosted web service for people whose ebook library is
scattered across Kindle, Kobo and elsewhere. Type a title (and optionally an author) on your phone
before you buy; it answers:

- **Owned:** yes / maybe / no, and where (Kindle, Kobo, Physical, …)
- **Read / reviewed:** yes / maybe / no, from a book-review site's Markdown files

It also has a **"What should I read next?"** page (`/next`). It picks six unread books you own and shows
each one's cover, a summary, the public rating with its vote count, and where you own it. Picks are random
but weighted toward well-rated books.

Pure Python standard library (3.11+), no dependencies. Meant to run on a home server and be reached over
a private network such as Tailscale. **There is no authentication**, so don't expose it to the internet.

## How it works

- **Owned books** live in SQLite (`data/library.db`). It's seeded once from a CSV export of a spreadsheet,
  then grows in two ways:
  - **Manual adds** from the web page ("I bought it — add to library", or the Add form) or `POST /add`
  - **Receipt emails**: `mailimport.py` polls Gmail over IMAP every 15 minutes (read-only; uses `BODY.PEEK`
    so nothing is marked as read) and parses:
    - Kindle order receipts from `digital-no-reply@amazon.com` (one or more items; these receipts don't name the author)
    - Kindle refunds (the copy that was imported from email is removed again)
    - Kobo order receipts and pre-order confirmations from `noreply@kobo.com`

    A book you already own on the same platform is skipped, and each email is processed only once.
- **Read books** come from a git repo of reviews (`content/reviews/<type>/<slug>/index.md` with YAML
  front matter: `title`, `authors: [{first, last, role}]`, `date_reviewed`, `rating`, `isbn`). It's
  sparse-cloned, so only the `index.md` files are downloaded, and pulled hourly.
- **Suggestions** (`recommend.py`): unread means owned, not matching a review, and not dismissed
  ("Already read" / "Not interested"). Prime borrows are skipped. Metadata comes from
  [Hardcover](https://hardcover.app) (needs a free API token) and Open Library, both matched on main title
  plus author surname with a fuzzy author check. It's cached in `book_meta` for 90 days, and a background
  thread slowly fills it in for the whole unread pile. The rating weight shrinks toward 3.8 when there are
  few votes, then scales as `exp(1.4 × (rating − 3.8))`. Page counts (Hardcover `books_by_pk.pages`, else Open Library's median) are shown,
  and the Length control (`short=0..3`) multiplies the weight by `(350 / pages) ^ (short / 2)`; unknown lengths are neutral.
- **Matching:** the main title (subtitle, series and edition stripped) is fuzzy-matched with `difflib`.
  Author surname overlap confirms or blocks a match. "yes" means a strong title match with no conflicting author.

## Setup

```bash
git clone https://github.com/mburnamfink/book-check.git ~/dev/book-check && cd ~/dev/book-check
mkdir -p data

# 1. Optional one-time seed: CSV with columns Title, Author(s), Where, Notes, ISBN, Amazon link
cp ~/my-library.csv data/owned.csv        # or: export BOOKCHECK_SEED_CSV_URL=<csv export url>

# 2. Optional receipt import: Gmail app password (https://myaccount.google.com/apppasswords)
mkdir -p ~/.config/book-check && install -m600 /dev/null ~/.config/book-check/imap.env
cat >> ~/.config/book-check/imap.env <<'EOF'
GMAIL_USER=you@gmail.com
GMAIL_APP_PASSWORD=xxxxxxxxxxxxxxxx
BACKFILL_SINCE=2026-01-01
EOF

# 3. Optional ratings/summaries: Hardcover API token (https://hardcover.app/account/api).
#    New tokens can take a few minutes to start working.
install -m600 /dev/null ~/.config/book-check/hardcover.env
echo 'HARDCOVER_TOKEN=...' > ~/.config/book-check/hardcover.env

# 4. Run (or install deploy/book-check.service as a systemd user unit)
BOOKCHECK_REVIEWS_REPO=https://github.com/you/your-reviews.git python3 bookcheck.py
```

It listens on `127.0.0.1:8788`. To publish it on your tailnet with HTTPS, under a path:

```bash
tailscale serve --bg --set-path /books http://127.0.0.1:8788
```

Environment variables: `BOOKCHECK_PORT`, `BOOKCHECK_REVIEWS_REPO`, `BOOKCHECK_SEED_CSV_URL`,
`BOOKCHECK_IMAP_CONF`, `BOOKCHECK_HARDCOVER_CONF`.

## API

| | |
|---|---|
| `GET /check?title=&author=` (or `?q=Title by Author`) | `{owned, owned_where, read, matches[]}` |
| `POST /add` `{title, authors, where, isbn?, notes?, link?, force?}` | 409 if already owned unless `force=1` |
| `POST /delete` `{id}` · `GET /recent` · `GET /status` | |
| `POST /refresh` | pull reviews and check mail now |
| `GET /suggest?exclude=k1,k2&short=0..3` | six unread picks with summary, rating, pages, where owned |
| `POST /dismiss` `{key, title, reason}` · `GET /suggest-status` | |

The page also accepts `?title=&author=`, `?q=` or `?text=`, so a bookmark or share link can pre-fill it and run the check.

## Debugging the email parser

```bash
python3 mailimport.py dump /tmp/receipts 2026-09-01   # save matching receipts as .eml
python3 mailimport.py parse /tmp/receipts/*.eml       # show what would be imported
```

Receipt formats change. If a purchase isn't picked up, check `seen_mail.result` in the database,
then adjust `parse_amazon` / `parse_kobo`.

## License

MIT
