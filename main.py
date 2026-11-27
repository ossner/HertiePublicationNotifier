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
import re
import sys
import textwrap
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path

import requests

# ============================================================
# Configuration
# ============================================================

# OpenAlex author IDs -> display name (dummy values, replace with your own).
# IDs may be short ("A5000000001") or full URLs ("https://openalex.org/A5000000001").
AUTHORS = {
    "A5000000001": "Jane Doe",
    "A5000000002": "John Smith",
    "A5000000003": "Erika Mustermann",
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
    Return the authors to print, in order, as (name, is_tracked) pairs.
    Lists longer than MAX_AUTHORS_FULL keep only the first, second, tracked,
    and last author(s); each run of skipped names becomes ("...", False).
    """
    names, tracked_idx = [], set()
    for i, a in enumerate(work.get("authorships", [])):
        author = a.get("author") or {}
        name = author.get("display_name") or a.get("raw_author_name") or "?"
        tracked = short_id(author.get("id") or "") in TRACKED
        if tracked:
            tracked_idx.add(i)
        names.append((name, tracked))

    n = len(names)
    if n <= MAX_AUTHORS_FULL:
        return names

    keep = {0, 1} | tracked_idx | set(range(max(0, n - LAST_AUTHORS_TO_KEEP), n))
    shortened, prev = [], -1
    for i in sorted(keep):
        if i > prev + 1:
            shortened.append(("...", False))
        shortened.append(names[i])
        prev = i
    return shortened


def author_tokens(authors) -> list:
    """
    Turn (name, is_tracked) pairs into printable words for render_rich:
    tracked authors are underlined, the separating commas are not.
    """
    tokens = []
    for k, (name, tracked) in enumerate(authors):
        styles = frozenset({UNDERLINE}) if tracked else frozenset()
        words = [[(w, styles)] for w in name.split()] or [[("?", styles)]]
        if k < len(authors) - 1:
            words[-1].append((",", frozenset()))
        tokens.extend(words)
    return tokens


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
# Markup in titles and abstracts
# ============================================================
#
# OpenAlex passes titles and abstracts through as the publishers deposited
# them, so they can contain HTML (<i>, <b>, <sub>, <sup>), JATS XML
# (<jats:italic>, <jats:title>, <jats:p>, <jats:sc>) or LaTeX (\emph{},
# \textbf{}, $x^{2}$). A TM-T88 can print bold and underline, but has no
# italics, sub- or superscript, so markup is mapped like this:
#
#   emphasis / italic   -> bold        (in the title, which is bold: underline)
#   bold / strong       -> bold        (in the title: underline)
#   underline           -> underline
#   small caps          -> UPPERCASE
#   superscript         -> ^x          (10^-3)
#   subscript           -> plain       (CO2)
#   section headings    -> bold, on their own line ("Background", "Methods")
#   paragraphs, <br>    -> line break
#   any other tag       -> removed, its text kept
#   HTML entities       -> decoded     (&lt; -> <)

EMPH, STRONG, UNDERLINE, SMALLCAPS, SUP, SUB, HEADING = (
    "em", "strong", "u", "sc", "sup", "sub", "heading")

TAG_STYLES = {
    "i": EMPH, "em": EMPH, "italic": EMPH, "emph": EMPH,
    "b": STRONG, "strong": STRONG, "bold": STRONG,
    "u": UNDERLINE, "ins": UNDERLINE, "underline": UNDERLINE,
    "sc": SMALLCAPS, "smallcaps": SMALLCAPS,
    "sup": SUP, "superscript": SUP,
    "sub": SUB, "subscript": SUB,
    "title": HEADING, "h1": HEADING, "h2": HEADING, "h3": HEADING,
    "h4": HEADING, "h5": HEADING, "h6": HEADING,
}
BLOCK_TAGS = {"p", "div", "sec", "li", "list-item", "list", "ul", "ol", "br",
              "abstract", "trans-abstract", "disp-quote", "title",
              "h1", "h2", "h3", "h4", "h5", "h6"}

# LaTeX commands with a {argument} that map onto the HTML tags above
LATEX_STYLES = {
    "emph": "i", "textit": "i", "textsl": "i", "mathit": "i",
    "textbf": "b", "mathbf": "b", "boldsymbol": "b",
    "underline": "u", "uline": "u",
    "textsc": "sc",
    "textsuperscript": "sup", "textsubscript": "sub",
}
LATEX_ESCAPES = set("%&$_#{}")
BREAK = "BREAK"  # token marking a paragraph break


def latex_to_html(text: str) -> str:
    """Translate the LaTeX markup that shows up in abstracts into HTML tags."""
    out, i, n, math = [], 0, len(text), False

    def group_end(start):
        """Index of the '}' matching the '{' at `start`."""
        depth = 0
        for j in range(start, n):
            if text[j] == "\\":
                continue
            if text[j] == "{" and (j == 0 or text[j - 1] != "\\"):
                depth += 1
            elif text[j] == "}" and text[j - 1] != "\\":
                depth -= 1
                if depth == 0:
                    return j
        return n - 1

    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            if text[i + 1] in LATEX_ESCAPES:          # \% \& \$ ...
                out.append(text[i + 1])
                i += 2
                continue
            m = re.match(r"[A-Za-z]+", text[i + 1:])
            if not m:                                 # \\ or similar
                i += 2
                continue
            name = m.group(0)
            j = i + 1 + len(name)
            k = j
            while k < n and text[k] == " ":
                k += 1
            if k < n and text[k] == "{":             # \cmd{argument}
                close = group_end(k)
                inner = latex_to_html(text[k + 1:close])
                tag = LATEX_STYLES.get(name)
                out.append(f"<{tag}>{inner}</{tag}>" if tag else inner)
                i = close + 1
            else:                                     # \alpha -> alpha
                out.append(name)
                i = j
        elif c == "$":
            math = not math
            i += 2 if text[i:i + 2] == "$$" else 1
        elif math and c in "^_" and i + 1 < n:       # x^{2}, x_1
            tag = "sup" if c == "^" else "sub"
            if text[i + 1] == "{":
                close = group_end(i + 1)
                inner = latex_to_html(text[i + 2:close])
                i = close + 1
            else:
                inner = text[i + 1]
                i += 2
            out.append(f"<{tag}>{inner}</{tag}>")
        elif c in "{}" and (math or "\\" in text):   # bare grouping braces
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


class _MarkupParser(HTMLParser):
    """Turns HTML/JATS markup into ('text', str, styles) items and BREAKs."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self.active = {}

    @staticmethod
    def _name(tag):
        return tag.rsplit(":", 1)[-1].lower()   # jats:italic -> italic

    def handle_starttag(self, tag, attrs):
        name = self._name(tag)
        if name in BLOCK_TAGS:
            self.items.append(BREAK)
        if name in TAG_STYLES:
            style = TAG_STYLES[name]
            self.active[style] = self.active.get(style, 0) + 1

    def handle_endtag(self, tag):
        name = self._name(tag)
        if name in TAG_STYLES:
            style = TAG_STYLES[name]
            self.active[style] = max(0, self.active.get(style, 0) - 1)
        if name in BLOCK_TAGS:
            self.items.append(BREAK)

    def handle_startendtag(self, tag, attrs):
        if self._name(tag) in BLOCK_TAGS:
            self.items.append(BREAK)

    def handle_data(self, data):
        styles = frozenset(s for s, count in self.active.items() if count > 0)
        self.items.append(("text", data, styles))


def parse_markup(text: str) -> list:
    """
    Parse a title or abstract into tokens: each token is either BREAK or a
    word, given as a list of (fragment, styles) pairs. A word can have several
    fragments, e.g. 'CO<sub>2</sub>' is one word with two fragments.
    """
    if not text:
        return []
    if "\\" in text or "$" in text:
        text = latex_to_html(text)

    parser = _MarkupParser()
    parser.feed(text)
    parser.close()

    tokens, word = [], []

    def end_word():
        nonlocal word
        if word:
            tokens.append(word)
            word = []

    for item in parser.items:
        if item == BREAK:
            end_word()
            if tokens and tokens[-1] != BREAK:
                tokens.append(BREAK)
            continue
        _, data, styles = item
        if SMALLCAPS in styles:
            data = data.upper()
        if SUP in styles and data.strip():
            data = "^" + data.strip()
        for part in re.split(r"(\s+)", data):
            if not part:
                continue
            if part.isspace():
                end_word()
            else:
                word.append((part, styles))
    end_word()

    while tokens and tokens[0] == BREAK:
        tokens.pop(0)
    while tokens and tokens[-1] == BREAK:
        tokens.pop()

    # Drop a redundant leading "Abstract" / "Abstract:" label
    if tokens and tokens[0] != BREAK:
        first = "".join(f for f, _ in tokens[0]).rstrip(":.").lower()
        if first == "abstract":
            tokens.pop(0)
            while tokens and tokens[0] == BREAK:
                tokens.pop(0)
    return tokens


def word_len(word) -> int:
    return sum(len(translit(f)) for f, _ in word)


def truncate_tokens(tokens, limit: int = MAX_ABSTRACT_CHARS) -> list:
    """Keep at most `limit` visible characters, ending on a word plus '...'."""
    total = sum(1 if t == BREAK else word_len(t) + 1 for t in tokens) - 1
    if total <= limit:
        return tokens

    kept, used = [], 0
    for t in tokens:
        cost = 1 if t == BREAK else word_len(t) + (1 if kept else 0)
        if used + cost > limit - 3:
            break
        kept.append(t)
        used += cost
    while kept and kept[-1] == BREAK:
        kept.pop()
    if not kept:
        return []

    last = list(kept[-1])
    frag, styles = last[-1]
    last[-1] = (frag.rstrip(",;:.") + "...", styles)
    kept[-1] = last
    return kept


# ============================================================
# Printing
# ============================================================

try:
    from unidecode import unidecode
except ImportError:
    unidecode = None


def translit(text: str) -> str:
    """Thermal printers have limited code pages; transliterate if possible."""
    return unidecode(text) if unidecode else text


def clean(text: str) -> str:
    return translit(" ".join((text or "").split()))


def wrap(text: str) -> str:
    return textwrap.fill(clean(text), width=TEXT_WIDTH) + "\n"


class PrinterOut:
    """ESC/POS output; only sends style commands when the style changes."""

    def __init__(self):
        from escpos.printer import Usb
        self.p = Usb(PRINTER_VENDOR_ID, PRINTER_PRODUCT_ID, 0,
                     profile=PRINTER_PROFILE)
        self.state = None
        self.align = "left"

    def _apply(self, bold, underline):
        # Always pass every setting: python-escpos 2.x resets unspecified ones
        state = (self.align, bold, underline)
        if state != self.state:
            self.p.set(align=self.align, bold=bold, underline=1 if underline else 0)
            self.state = state

    def set_align(self, align):
        self.align = align
        self._apply(False, False)

    def text(self, s, bold=False, underline=False):
        self._apply(bold, underline)
        self.p.text(translit(s))

    def image(self, path):
        self.p.image(path)

    def qr(self, data):
        self.p.qr(data, size=QR_SIZE)

    def finish(self):
        try:
            self.p.cut()
        finally:
            self.p.close()


class ConsoleOut:
    """--dry-run output: bold and underline shown with terminal colors."""

    def set_align(self, align):
        pass

    def text(self, s, bold=False, underline=False):
        codes = ("\033[1m" if bold else "") + ("\033[4m" if underline else "")
        s = translit(s)
        sys.stdout.write(f"{codes}{s}\033[0m" if codes else s)

    def image(self, path):
        print("=" * TEXT_WIDTH)
        print(f"[header image: {path}]")

    def qr(self, data):
        print(f"[QR: {data}]")

    def finish(self):
        print("=" * TEXT_WIDTH)


def printer_style(styles, in_title: bool):
    """Map markup styles to the (bold, underline) the printer can do."""
    emphasised = bool(styles & {EMPH, STRONG, HEADING})
    if in_title:
        return True, emphasised or UNDERLINE in styles
    return emphasised, UNDERLINE in styles


def split_long_word(word, width):
    """Hard-split words longer than a line (e.g. long URLs)."""
    if word_len(word) <= width:
        return [word]
    pieces, current, length = [], [], 0
    for frag, styles in word:
        frag = translit(frag)
        while frag:
            room = width - length
            current.append((frag[:room], styles))
            length += len(frag[:room])
            frag = frag[room:]
            if length == width:
                pieces.append(current)
                current, length = [], 0
    if current:
        pieces.append(current)
    return pieces


def layout(tokens, width=TEXT_WIDTH):
    """Greedy line filling; returns a list of lines, each a list of words."""
    lines, line, length = [], [], 0
    for t in tokens:
        if t == BREAK:
            lines.append(line)
            line, length = [], 0
            continue
        for word in split_long_word(t, width):
            wl = word_len(word)
            if line and length + 1 + wl > width:
                lines.append(line)
                line, length = [], 0
            length += wl + (1 if line else 0)
            line.append(word)
    if line:
        lines.append(line)
    return lines


def render_rich(out, tokens, in_title=False):
    base = (True, False) if in_title else (False, False)
    for line in layout(tokens):
        prev = None
        for word in line:
            first = printer_style(word[0][1], in_title)
            if prev is not None:
                # Keep the space styled only if both neighbours share a style
                out.text(" ", *(prev if prev == first else base))
            for frag, styles in word:
                out.text(frag, *printer_style(styles, in_title))
            prev = printer_style(word[-1][1], in_title)
        out.text("\n", *base)


def print_work(work, dry_run: bool = False):
    title = parse_markup(work.get("display_name") or "(untitled)")
    authors = author_names(work)
    pub_date = work.get("publication_date") or "unknown"
    abstract = truncate_tokens(parse_markup(
        reconstruct_abstract(work.get("abstract_inverted_index"))))
    doi = work.get("doi")  # already a full https://doi.org/... URL
    link = doi or work["id"]

    out = ConsoleOut() if dry_run else PrinterOut()
    try:
        out.set_align("center")
        out.image(HEADER_IMAGE)
        out.text("\n")

        out.set_align("left")
        render_rich(out, title, in_title=True)
        out.text("\n")

        render_rich(out, author_tokens(authors))
        out.text("\n")

        out.text("Published: ", bold=True)
        out.text(f"{pub_date}\n")
        out.text("-" * TEXT_WIDTH + "\n")

        if abstract:
            render_rich(out, abstract)
        else:
            out.text("(no abstract available)\n")
        out.text("\n")

        out.set_align("center")
        out.qr(link)
        out.text(wrap(doi.replace("https://doi.org/", "doi:") if doi else link))
        out.set_align("left")
    finally:
        out.finish()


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