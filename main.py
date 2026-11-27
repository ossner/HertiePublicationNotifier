#!/usr/bin/env python3
"""
Thermal-printer publication alerts for a list of OpenAlex authors.

- Polls OpenAlex for recent works by the authors in AUTHORS
- Deduplicates works co-authored by several tracked authors (printed once)
- Remembers what was already printed in a small JSON state file
- Prints: header image, title, all authors, publication date,
  abstract (truncated), and the DOI as a QR code

Designed to be run by cron: each invocation polls once and exits.

Usage:
    python paper_alerts.py              # poll once, print new works
    python paper_alerts.py --dry-run    # render to console instead of printer
    python paper_alerts.py --testrun    # print the latest work by any listed
                                        # author (any date), ignoring state

Example crontab entry (every hour, on the hour):
    0 * * * * OPENALEX_API_KEY=your_key /usr/bin/python3 /path/to/paper_alerts.py >> /path/to/paper_alerts.log 2>&1

Requirements:
    pip install python-escpos requests
    pip install unidecode   # optional, nicer handling of accented characters
"""

import argparse
import json
import logging
import os
import fcntl
import sys
import textwrap
from datetime import date, timedelta
from pathlib import Path

import requests

# ============================================================
# Configuration
# ============================================================

# OpenAlex author IDs -> display name (dummy values, replace with your own).
# IDs may be short ("A5000000001") or full URLs ("https://openalex.org/A5000000001").
AUTHORS = {
    "A5023181480": "Florian Kofler",
    "A5066884630": "Kerstin Ritter",
    "A5043130208": "Philipp Berens",
    "A5043422612": "Ziwei Huang",
    "A5003511001": "Amir Harris",
    "A5046719904": "Shreyash Garg",
    "A5007799077": "Mohammed Raees",
    "A5119587261": "Julius Würzler",
    "A5117291586": "Stella Namuganza",
    "A5104344614": "Muthu Jeyanthi Prakash",
    # "A0000000000": "Aleksejs Timčenko", # unknown
    "A5098110919": "Kerol Djoumessi",
    "A5066849683": "Lars Chen",
    "A5012894482": "Georgia Koppe",
    "A5132936623": "Xiaojun Zhou",
    "A5036330569": "Stefanie Liebe",
    "A5048169702": "Larisa Ivanova",
    # "A0000000000": "Marina Lex", # unknown 
    "A5001788459": "Kyra Kadhim",
    "A5120862151": "Erik Großkopf",
    "A5137548815": "Paula Buzduga",
    "A5108912553": "Nys Tjade Siegel",
    # "A5043130208": "Harini Sudha J G", # unknown
    "A5016004563": "Sam Gijsen",
    "A5075052497": "Simone Ebert",
    "A5081336490": "Meghal Dani",
    "A5045467405": "Jonathan Oesterle",
    "A5133932181": "Suraj Yadav",
    "A5103306761": "Julius Gervelmeyer",
    "A5039935856": "Yahel Shwartz",
    "A5164234717": "Azhar Akhmetova",
    "A5042707303": "Samuel Ofosu Mensah",
    # "A5046719904": "Ziqing Zhao", # unknown
    "A5094028838": "Lydia Federmann",
    "A5014308726": "Didem Stark",
    "A5030631790": "Trang-Anh Estelle Nghiem",
    "A5064917874": "Nicolas Münster",
    "A5000408018": "Marc-André Schulz",
    "A5073384333": "Sebastian Damrich",
    "A5036139070": "Roshan Rane",
    "A5057256445": "Marija Tochadse",
    "A5038161329": "Serli Kopar",
    # "A5066884630": "Florentin Beck", # unknown
    # "A5043130208": "Chiu Yi Lam", # unknown
    "A5084958623": "Jonas Beck",
    "A5085123886": "Jan Lause",
    "A5101753044": "Sarah Müller",
    # "A5007799077": "Yu Leng", # unknown
    "A5119532287": "Verena Jasmin Hallitschke",
    # "A5003511001": "Sacha Sokolski", # unknown
    "A5019086623": "Ifeoma Veronica Nwabufo",
    "A5152480086": "Fabio Seel",
    "A5033456763": "Christina Kulka",
    "A5093468286": "Sebastian Oßner",
    "A5090098834": "Felix Steinbauer",
}

# Since Feb 2026 OpenAlex wants a (free) API key: https://openalex.org/settings/api
OPENALEX_API_KEY = os.environ.get("OPENALEX_API_KEY", "")
OPENALEX_URL = "https://api.openalex.org/works"

# cron runs with a different working directory, so resolve paths
# relative to this script's location.
BASE_DIR = Path(__file__).resolve().parent

LOOKBACK_DAYS = 60                # publication-date window to scan each run
STATE_FILE = BASE_DIR / "seen_works.json"
LOCK_FILE = BASE_DIR / ".paper_alerts.lock"

# On the very first run, mark everything currently found as "seen"
# instead of printing the whole backlog.
PRINT_BACKLOG_ON_FIRST_RUN = False

# Printer: Epson TM-T88 series over USB
PRINTER_VENDOR_ID = 0x04B8
PRINTER_PRODUCT_ID = 0x0202
PRINTER_PROFILE = "TM-T88V"       # or "TM-T88III"
HEADER_IMAGE = str(BASE_DIR / "logos" / "hertie-bw.png")
TEXT_WIDTH = 42
MAX_ABSTRACT_CHARS = 500

# Author lists longer than this are shortened to: first, second, any tracked
# authors, and the last author(s), with "..." marking skipped names.
MAX_AUTHORS_FULL = 10
# How many authors at the end of the list to always keep. OpenAlex does not
# mark shared last authorship, so set this to 2 if you want the second-to-last
# author shown too.
LAST_AUTHORS_TO_KEEP = 1
QR_SIZE = 5

log = logging.getLogger("paper_alerts")

# ============================================================
# OpenAlex
# ============================================================


def short_id(openalex_id: str) -> str:
    """'https://openalex.org/A123' -> 'A123'."""
    return openalex_id.rstrip("/").rsplit("/", 1)[-1]


TRACKED = {short_id(k): v for k, v in AUTHORS.items()}


def fetch_recent_works(author_ids, since: date) -> dict:
    """
    Return {work_id: work} for all works by any of author_ids published since
    `since`. A single OR-filter query returns each work once, even when several
    tracked authors are on it; the dict additionally dedupes across chunks.
    """
    works = {}
    ids = sorted(author_ids)
    chunk_size = 50  # OpenAlex allows up to 100 OR values per filter

    for i in range(0, len(ids), chunk_size):
        chunk = ids[i:i + chunk_size]
        cursor = "*"
        while cursor:
            params = {
                "filter": f"author.id:{'|'.join(chunk)},"
                          f"from_publication_date:{since.isoformat()}",
                "select": "id,doi,display_name,publication_date,"
                          "authorships,abstract_inverted_index",
                "per-page": 200,
                "cursor": cursor,
            }
            if OPENALEX_API_KEY:
                params["api_key"] = OPENALEX_API_KEY

            r = requests.get(OPENALEX_URL, params=params, timeout=30)
            r.raise_for_status()
            data = r.json()

            for w in data.get("results", []):
                works[short_id(w["id"])] = w
            cursor = data.get("meta", {}).get("next_cursor")
            if not data.get("results"):
                break

    return works


def fetch_latest_work(author_ids):
    """
    Return the most recently published work by any of author_ids, with no
    lower date limit. Asks OpenAlex for one result per chunk, sorted by
    publication date; future-dated records are excluded.
    """
    latest = None
    ids = sorted(author_ids)
    chunk_size = 50

    for i in range(0, len(ids), chunk_size):
        chunk = ids[i:i + chunk_size]
        params = {
            "filter": f"author.id:{'|'.join(chunk)},"
                      f"to_publication_date:{date.today().isoformat()}",
            "select": "id,doi,display_name,publication_date,"
                      "authorships,abstract_inverted_index",
            "sort": "publication_date:desc",
            "per-page": 1,
        }
        if OPENALEX_API_KEY:
            params["api_key"] = OPENALEX_API_KEY

        r = requests.get(OPENALEX_URL, params=params, timeout=30)
        r.raise_for_status()
        results = r.json().get("results", [])
        if results and (latest is None or
                        (results[0].get("publication_date") or "") >
                        (latest.get("publication_date") or "")):
            latest = results[0]

    return latest


def reconstruct_abstract(inverted_index) -> str:
    """OpenAlex stores abstracts as {word: [positions]}; rebuild the text."""
    if not inverted_index:
        return ""
    positions = [(pos, word)
                 for word, pos_list in inverted_index.items()
                 for pos in pos_list]
    return " ".join(word for _, word in sorted(positions))


def author_names(work) -> list:
    """
    Return the author names to print, in order. Tracked authors are marked
    with '*'. Lists longer than MAX_AUTHORS_FULL keep only the first, second,
    tracked, and last author(s); each run of skipped names becomes '...'.
    """
    names, tracked_idx = [], set()
    for i, a in enumerate(work.get("authorships", [])):
        author = a.get("author") or {}
        name = author.get("display_name") or a.get("raw_author_name") or "?"
        if short_id(author.get("id") or "") in TRACKED:
            name += "*"
            tracked_idx.add(i)
        names.append(name)

    n = len(names)
    if n <= MAX_AUTHORS_FULL:
        return names

    keep = {0, 1} | tracked_idx | set(range(max(0, n - LAST_AUTHORS_TO_KEEP), n))
    shortened, prev = [], -1
    for i in sorted(keep):
        if i > prev + 1:
            shortened.append("...")
        shortened.append(names[i])
        prev = i
    return shortened


# ============================================================
# State (already printed works)
# ============================================================


def load_state():
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text())), False
    return set(), True


def save_state(seen: set):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(seen), indent=0))
    tmp.replace(STATE_FILE)


# ============================================================
# Printing
# ============================================================

try:
    from unidecode import unidecode
except ImportError:
    unidecode = None


def clean(text: str) -> str:
    """Thermal printers have limited code pages; transliterate if possible."""
    text = " ".join((text or "").split())
    return unidecode(text) if unidecode else text


def truncate(text: str, limit: int = MAX_ABSTRACT_CHARS) -> str:
    """Cut text to `limit` characters at a word boundary, adding '...'."""
    text = clean(text)
    if len(text) <= limit:
        return text
    cut = text[:limit - 3].rsplit(" ", 1)[0].rstrip(" ,;:.")
    return cut + "..."


def wrap(text: str) -> str:
    return textwrap.fill(clean(text), width=TEXT_WIDTH) + "\n"


def open_printer(dry_run: bool):
    if dry_run:
        from escpos.printer import Dummy
        return Dummy()
    from escpos.printer import Usb
    return Usb(PRINTER_VENDOR_ID, PRINTER_PRODUCT_ID, 0, profile=PRINTER_PROFILE)


def print_work(work, dry_run: bool = False):
    title = work.get("display_name") or "(untitled)"
    authors = author_names(work)
    pub_date = work.get("publication_date") or "unknown"
    abstract = truncate(reconstruct_abstract(work.get("abstract_inverted_index")))
    doi = work.get("doi")  # already a full https://doi.org/... URL
    link = doi or work["id"]

    if dry_run:
        print("=" * TEXT_WIDTH)
        print(f"[header image: {HEADER_IMAGE}]")
        print(wrap(title))
        print(wrap(", ".join(authors)))
        print(f"Published: {pub_date}\n")
        print(wrap(abstract or "(no abstract available)"))
        print(f"[QR: {link}]")
        print("=" * TEXT_WIDTH)
        return

    p = open_printer(dry_run)
    try:
        p.set(align="center")
        p.image(HEADER_IMAGE)
        p.text("\n")

        p.set(align="left", bold=True, double_height=False)
        p.text(wrap(title))
        p.set(align="left", bold=False)
        p.text("\n")

        p.text(wrap(", ".join(authors)))
        p.text("\n")

        p.set(bold=True)
        p.text("Published: ")
        p.set(bold=False)
        p.text(f"{pub_date}\n")
        p.text("-" * TEXT_WIDTH + "\n")

        p.text(wrap(abstract or "(no abstract available)"))

        p.set(align="center")
        p.qr(link, size=QR_SIZE)
        p.text(wrap(doi.replace("https://doi.org/", "doi:") if doi else link))
        p.set(align="left")

        p.cut()
    finally:
        p.close()


# ============================================================
# Main (one run per cron invocation)
# ============================================================


def poll_once(dry_run: bool):
    seen, first_run = load_state()
    since = date.today() - timedelta(days=LOOKBACK_DAYS)
    works = fetch_recent_works(TRACKED.keys(), since)
    new = [w for wid, w in works.items() if wid not in seen]
    log.info("Found %d works since %s, %d new", len(works), since, len(new))

    if first_run and not PRINT_BACKLOG_ON_FIRST_RUN:
        seen.update(short_id(w["id"]) for w in new)
        save_state(seen)
        log.info("First run: marked %d existing works as seen", len(new))
        return

    # Oldest first, so the paper roll reads chronologically
    for w in sorted(new, key=lambda w: w.get("publication_date") or ""):
        log.info("Printing: %s", w.get("display_name"))
        print_work(w, dry_run=dry_run)
        seen.add(short_id(w["id"]))
        save_state(seen)  # save after each print so a crash doesn't reprint


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print to console")
    ap.add_argument("--testrun", action="store_true",
                    help="print the latest published work by any listed "
                         "author (no date limit), ignoring and not "
                         "changing the seen-works state")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if not OPENALEX_API_KEY:
        log.warning("No OPENALEX_API_KEY set; the keyless quota is very small.")

    if args.testrun:
        try:
            latest = fetch_latest_work(TRACKED.keys())
        except requests.RequestException as e:
            sys.exit(f"OpenAlex request failed: {e}")
        if latest is None:
            sys.exit("No works found for the listed authors. "
                     "Check the author IDs in AUTHORS.")
        log.info("Test run: printing '%s' (%s)",
                 latest.get("display_name"), latest.get("publication_date"))
        print_work(latest, dry_run=args.dry_run)
        return

    # Prevent overlapping runs if a previous cron run is still printing
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("Another run is still active; exiting.")
            return

        try:
            poll_once(args.dry_run)
        except requests.RequestException as e:
            log.error("OpenAlex request failed: %s", e)
            sys.exit(1)
        except Exception:
            log.exception("Unexpected error (printer?)")
            sys.exit(1)


if __name__ == "__main__":
    main()
