#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""mtg-proxier: turn a decklist (CSV or plain text) into a printable PDF of
playtest cards, using card images from the Scryfall API.

    python mtg_proxier.py deck.csv -o deck.pdf

Card images are printed whole: no cropping, stretching, recoloring or
watermarks, so the artist and copyright lines stay intact (Scryfall's image
guidelines). Scryfall's PNGs are stored in the PDF as full-resolution,
full-color JPEG (quality 90 by default, about a quarter of the size and
indistinguishable in print); --lossless keeps them as PNG. With --no-art, no images are used at all: each card is typeset
from Scryfall's card data (name, cost, type line, rules text, stats).
Playtest cards are for personal, non-commercial use.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

__version__ = "0.3.0"

API = "https://api.scryfall.com"
USER_AGENT = f"mtg-proxier/{__version__}"
REPO_URL = "https://github.com/bapbapbapbap/CSB-SJU-Magic-the-Gathering"
FAN_CONTENT_POLICY = "https://company.wizards.com/en/legal/fancontentpolicy"
HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json;q=0.9,*/*;q=0.8"}
COLLECTION_BATCH = 75          # Scryfall's max identifiers per /cards/collection call
COLLECTION_INTERVAL = 0.5      # /cards/collection is limited to 2 requests/second
IMAGE_INTERVAL = 0.05          # be polite to the image CDN too
NAMED_INTERVAL = 0.1           # /cards/named and other API endpoints: 10 requests/second
UB_BATCH = 15                  # oracle IDs per /cards/search query (keeps the q string short)
CACHE_TTL = 24 * 3600          # Scryfall asks clients to cache for at least 24 h
JPEG_QUALITY = 90              # 745x1040 at 63x88 mm is 300 dpi; q90 with no chroma subsampling
                               # keeps rules text and mana symbols crisp at ~1/4 of the PNG's size

MM = 72 / 25.4                 # PDF points per millimetre
PAGE_SIZES = {"letter": (215.9, 279.4), "a4": (210.0, 297.0)}
BASIC_LANDS = {"plains", "island", "swamp", "mountain", "forest", "wastes",
               "snow-covered plains", "snow-covered island", "snow-covered swamp",
               "snow-covered mountain", "snow-covered forest"}


# --------------------------------------------------------------------------
# Decklist parsing
# --------------------------------------------------------------------------

@dataclass
class Entry:
    name: str
    qty: int = 1
    set: str | None = None
    collector_number: str | None = None
    line: int = 0                       # source line, for error messages
    scryfall_id: str | None = None      # exact printing (Archidekt, Moxfield, ManaBox exports)
    categories: tuple[str, ...] = ()    # Archidekt "Category" / Moxfield "Board" etc.

    def identifier(self) -> dict:
        if self.scryfall_id:
            return {"id": self.scryfall_id.lower()}
        if self.set and self.collector_number:
            return {"set": self.set.lower(), "collector_number": self.collector_number}
        if self.set:
            return {"name": self.name, "set": self.set.lower()}
        return {"name": self.name}


HEADER_ALIASES = {
    "name": {"name", "card name", "card", "cardname", "card_name"},
    "qty": {"quantity", "qty", "count", "amount", "#", "number of copies"},
    "set": {"set", "set code", "set_code", "setcode", "edition", "edition code"},
    "collector_number": {"collector number", "collector_number", "collectornumber",
                         "cn", "card number", "number", "collector #"},
    "scryfall_id": {"scryfall id", "scryfall_id", "scryfallid", "scryfall uuid", "scryfall_uuid"},
    "categories": {"category", "categories", "board"},
    "categories2": {"secondary categories", "secondary category"},
}
SET_CODE = re.compile(r"^[A-Za-z0-9]{2,6}$")    # "Edition" is a code on Moxfield, a full name on Deckbox
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

SECTION_HEADERS = re.compile(
    r"^(commander|companion|deck|main ?deck|mainboard|sideboard|maybeboard|"
    r"considering|tokens?|lands?|creatures?|instants?|sorceries|artifacts?|"
    r"enchantments?|planeswalkers?|battles?|other)\s*(\(\d+\))?:?$", re.I)
# "1 Sol Ring", "1x Sol Ring", "1 Sol Ring (C21) 263", "1 Sol Ring [C21]", "Sol Ring"
TEXT_LINE = re.compile(
    r"^(?:(?P<qty>\d+)\s*[xX]?\s+)?(?P<name>.+?)"
    r"(?:\s+[\(\[](?P<set>[A-Za-z0-9]{2,6})[\)\]](?:\s+(?P<cn>[\w★†\-]+))?)?"
    r"(?:\s+\*[A-Z]+\*)?$")          # trailing "*F*" foil markers from some exporters


def _canon_header(h: str) -> str | None:
    h = h.strip().lower()
    for key, aliases in HEADER_ALIASES.items():
        if h in aliases:
            return key
    return None


# Archidekt's full CSV export drops the comma between "Edition date" and
# "Category" (header reads "Edition dateCategory"), so every column after it
# is off by one. Rows themselves are fine. Split the merged cell back apart.
MERGED_HEADER = re.compile(r"^(.*\bdate)\s*(categor(?:y|ies))$", re.I)


def repair_header(header: list[str]) -> list[str]:
    out = []
    for h in header:
        m = MERGED_HEADER.match(h.strip())
        out.extend([m[1], m[2]] if m else [h])
    return out


def header_mapping(header: list[str]) -> dict[int, str]:
    """Column index -> field. The first column with a given meaning wins:
    Archidekt's full export has a second "Collector Number" column that
    actually holds ownership ("not owned")."""
    mapping, seen = {}, set()
    for i, h in enumerate(header):
        key = _canon_header(h)
        if key and key not in seen:
            mapping[i] = key
            seen.add(key)
    return mapping


def parse_csv(text: str) -> list[Entry]:
    rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return []
    mapping = header_mapping(repair_header(rows[0]))
    has_header = "name" in mapping.values()
    if not has_header:
        # Headerless: qty,name[,set[,collector_number]] or name only
        mapping = ({0: "qty", 1: "name", 2: "set", 3: "collector_number"}
                   if rows[0][0].strip().isdigit() else {0: "name"})
    body = rows[1:] if has_header else rows
    start = 2 if has_header else 1
    out = []
    for n, row in enumerate(body, start=start):
        vals = {mapping[i]: c.strip() for i, c in enumerate(row) if mapping.get(i) and c.strip()}
        if not vals.get("name"):
            continue
        qty = vals.get("qty", "1")
        try:
            qty = int(float(qty))
        except ValueError:
            raise ValueError(f"line {n}: quantity {qty!r} is not a number")
        set_ = vals.get("set")
        if set_ and not SET_CODE.match(set_):
            set_ = None                          # a set *name*, not a code: fall back to card name
        sid = vals.get("scryfall_id")
        if sid and not UUID.match(sid):
            sid = None
        raw_cats = ",".join(v for v in (vals.get("categories"), vals.get("categories2")) if v)
        cats = tuple(c.strip() for c in re.split(r"[,;]", raw_cats) if c.strip())
        out.append(Entry(vals["name"], qty, set_, vals.get("collector_number") if set_ else None,
                         n, sid, cats))
    return out


# Archidekt's text export with categories ends each line with its tags:
# "1 Martial Coup [Haymaker,Removal]", "1 Iroas, God of Victory [Commander{top}]".
TRAILING_TAGS = re.compile(r"\s+\[(?P<tags>[^\[\]]+)\]\s*$")
SET_IN_BRACKETS = re.compile(r"^(?:[A-Z0-9]{2,6}|[a-z0-9]{2,6})$")   # [C21], [cmm]; not [Draw]
QTY_LINE = re.compile(r"^\s*(?:SB:\s*)?\d+\s*[xX]?\s+\S", re.I)


def _split_tags(line: str, tags_only: bool) -> tuple[str, tuple[str, ...]]:
    """Strip a trailing [..] when it holds categories rather than a set code."""
    m = TRAILING_TAGS.search(line)
    if not m:
        return line, ()
    raw = m["tags"]
    if not tags_only and SET_IN_BRACKETS.match(raw.strip()):
        return line, ()                          # "1 Arcane Signet [ELD]": a set code
    tags = tuple(t for t in (re.sub(r"\{[^}]*\}", "", x).strip() for x in raw.split(",")) if t)
    return line[:m.start()].rstrip(), tags


def parse_text(text: str) -> list[Entry]:
    lines = text.splitlines()
    # Files where cards carry quantities: a line without one is a section heading
    # ("Anthem", "Removal", "Maybeboard"), never a card.
    counted = sum(bool(QTY_LINE.match(l)) for l in lines)
    named = sum(1 for l in lines if l.strip() and not l.strip().startswith(("//", "#")))
    headings_unnumbered = counted > 0 and counted >= named / 2
    # Any tag with braces or commas means this is Archidekt's tagged export,
    # so every trailing [..] on a line is a category, even [Draw].
    tags_only = any((m := TRAILING_TAGS.search(l)) and re.search(r"[{,]", m["tags"]) for l in lines)
    out, section = [], ()
    for n, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith(("//", "#")):
            continue
        heading = line.rstrip(":")
        if SECTION_HEADERS.match(line) or (headings_unnumbered and not QTY_LINE.match(line)):
            section = (re.sub(r"\s*\(\d+\)$", "", heading).strip(),)
            continue
        cats = section
        if line.upper().startswith("SB:"):
            line, cats = line[3:].strip(), ("Sideboard",)
        line, tags = _split_tags(line, tags_only)
        m = TEXT_LINE.match(line)
        if not m:
            continue
        out.append(Entry(m["name"].strip(), int(m["qty"] or 1), m["set"], m["cn"], n,
                         categories=tuple(dict.fromkeys(cats + tags))))
    return out


def parse_decklist(path: Path) -> list[Entry]:
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() in {".csv", ".tsv"}:
        if path.suffix.lower() == ".tsv":
            text = text.replace("\t", ",")
        return parse_csv(text)
    return parse_text(text)


# --------------------------------------------------------------------------
# Scryfall
# --------------------------------------------------------------------------

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def is_basic_land(card: dict) -> bool:
    """True for basic lands, judged by Scryfall's type line ("Basic Land — Forest",
    "Basic Snow Land — Island", Wastes), so foreign or oddly named rows still count."""
    tl = card.get("type_line", "").split("//")[0]
    return "Basic" in tl and "Land" in tl


def card_matches(ident: dict, card: dict) -> bool:
    if "id" in ident:
        return card.get("id", "").lower() == ident["id"]
    if "collector_number" in ident:
        return (card.get("set", "").lower() == ident["set"]
                and str(card.get("collector_number", "")).lower() == ident["collector_number"].lower())
    if "set" in ident and card.get("set", "").lower() != ident["set"]:
        return False
    want = _norm(ident["name"])
    full = card.get("name", "")
    names = {_norm(full)} | {_norm(part) for part in full.split(" // ")}
    names |= {_norm(f.get("name", "")) for f in card.get("card_faces", [])}
    return want in names


def oracle_id(card: dict) -> str | None:
    """Reversible cards keep their oracle ID on the faces, not the card."""
    if card.get("oracle_id"):
        return card["oracle_id"]
    return next((f["oracle_id"] for f in card.get("card_faces", []) if f.get("oracle_id")), None)


class Scryfall:
    def __init__(self, cache_dir: Path, session=None, sleep=time.sleep):
        if session is None:
            import requests
            session = requests.Session()
        self.http = session
        self.http.headers.update(HEADERS)
        self.cache = cache_dir
        self.cache.mkdir(parents=True, exist_ok=True)
        self.sleep = sleep
        self._last_collection = 0.0

    def _post_collection(self, idents: list[dict]) -> dict:
        wait = COLLECTION_INTERVAL - (time.monotonic() - self._last_collection)
        if wait > 0:
            self.sleep(wait)
        for attempt in range(4):
            r = self.http.post(f"{API}/cards/collection", json={"identifiers": idents}, timeout=30)
            self._last_collection = time.monotonic()
            if r.status_code == 429:
                self.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("Scryfall kept answering 429 Too Many Requests; try again in a minute")

    def resolve(self, entries: list[Entry]) -> tuple[dict[int, dict], list[Entry]]:
        """Returns ({entry index: card object}, [entries not found])."""
        found: dict[int, dict] = {}
        unique: list[tuple[str, dict]] = []
        seen = set()
        for e in entries:
            key = json.dumps(e.identifier(), sort_keys=True)
            if key not in seen:
                seen.add(key)
                unique.append((key, e.identifier()))
        by_key: dict[str, dict] = {}
        for i in range(0, len(unique), COLLECTION_BATCH):
            batch = unique[i:i + COLLECTION_BATCH]
            data = self._post_collection([ident for _, ident in batch]).get("data", [])
            for key, ident in batch:
                card = next((c for c in data if card_matches(ident, c)), None)
                if card:
                    by_key[key] = card
        missing = []
        for idx, e in enumerate(entries):
            card = by_key.get(json.dumps(e.identifier(), sort_keys=True))
            if card:
                found[idx] = card
            else:
                missing.append(e)
        return found, missing

    def fuzzy(self, e: Entry) -> dict | None:
        """One /cards/named?fuzzy= lookup for a line the exact lookup missed.
        Only for name lookups: a pinned printing (Scryfall ID, set + number) never gets guessed."""
        if e.scryfall_id or e.collector_number:
            return None
        params = {"fuzzy": e.name}
        if e.set:
            params["set"] = e.set.lower()
        for attempt in range(4):
            r = self.http.get(f"{API}/cards/named", params=params, timeout=30)
            self.sleep(NAMED_INTERVAL)
            if r.status_code == 429:
                self.sleep(2 ** attempt)
                continue
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()
        return None

    def _search(self, q: str, unique: str, multilingual: bool = False) -> list[dict]:
        """Every result of a /cards/search query, following pagination. No match -> []."""
        url, params = f"{API}/cards/search", {"q": q, "unique": unique}
        if multilingual:
            params["include_multilingual"] = "true"
        out: list[dict] = []
        while url:
            for attempt in range(4):
                r = self.http.get(url, params=params, timeout=30)
                self.sleep(NAMED_INTERVAL)
                if r.status_code != 429:
                    break
                self.sleep(2 ** attempt)
            else:
                raise RuntimeError("Scryfall kept answering 429 Too Many Requests; try again in a minute")
            if r.status_code == 404:          # Scryfall's answer to "no cards matched"
                return out
            r.raise_for_status()
            page = r.json()
            out.extend(page.get("data", []))
            url, params = (page.get("next_page"), None) if page.get("has_more") else (None, None)
        return out

    def _by_oracle(self, oids: list[str], suffix: str, unique: str, multilingual: bool = False) -> list[dict]:
        cards = []
        for i in range(0, len(oids), UB_BATCH):
            ors = " or ".join(f"oracleid:{o}" for o in oids[i:i + UB_BATCH])
            cards.extend(self._search(f"({ors}) {suffix}", unique, multilingual))
        return cards

    def avoid_ub(self, cards: list[dict]) -> tuple[dict[str, dict], list[dict]]:
        """Swap Universes Beyond printings for the printing Scryfall picks under
        prefer:notub. Printings that aren't UB are left alone, pinned or not.
        Returns ({old card id: replacement}, [UB cards with no other printing])."""
        oids = sorted({o for c in cards if (o := oracle_id(c))})
        if not oids:
            return {}, []
        # 1. which of these printings are UB? (Scryfall has no field for it on the card object)
        ub_ids = {c["id"] for c in self._by_oracle(oids, "is:ub", "prints", multilingual=True)}
        flagged = [c for c in cards if c["id"] in ub_ids]
        if not flagged:
            return {}, []
        # 2. for those, the printing Scryfall prefers when UB is pushed to the back
        f_oids = sorted({o for c in flagged if (o := oracle_id(c))})
        best = {oracle_id(c): c for c in self._by_oracle(f_oids, "prefer:notub", "cards")}
        swaps, ub_only = {}, []
        for c in flagged:
            b = best.get(oracle_id(c))
            if b and b["id"] not in ub_ids:
                swaps[c["id"]] = b
            else:                              # nothing but UB printings exist: keep the one asked for
                ub_only.append(c)
        return swaps, ub_only

    def image(self, url: str) -> Path:
        name = hashlib.sha1(url.split("?")[0].encode()).hexdigest()
        ext = ".png" if ".png" in url else ".jpg"
        path = self.cache / f"{name}{ext}"
        if path.exists() and time.time() - path.stat().st_mtime < CACHE_TTL:
            return path
        r = self.http.get(url, timeout=60)
        r.raise_for_status()
        path.write_bytes(r.content)
        self.sleep(IMAGE_INTERVAL)
        return path


def print_image(path: Path, quality: int | None, fill: str | None) -> Path:
    """The file to embed for one card image. Scryfall's PNG is lossless RGBA, which
    a PDF stores at ~1.2 MB per card; re-encoded as JPEG at the same 745x1040 pixels
    and full color resolution (4:4:4) it is ~0.3 MB and looks the same on paper.
    The transparent rounded corners are flattened onto the corner fill color, which
    is what gets drawn behind them anyway. quality=None, or an image that is already
    a JPEG (--image large / normal), is embedded unchanged. Cached next to the PNG."""
    if quality is None or path.suffix.lower() != ".png":
        return path
    from PIL import Image, ImageColor
    rgb = ImageColor.getrgb(fill) if fill else (255, 255, 255)
    out = path.with_name(f"{path.stem}.q{quality}.{'%02x%02x%02x' % rgb[:3]}.jpg")
    if out.exists() and out.stat().st_mtime >= path.stat().st_mtime:
        return out
    with Image.open(path) as im:
        im = im.convert("RGBA")
        flat = Image.new("RGB", im.size, rgb[:3])
        flat.paste(im, mask=im.getchannel("A"))
    tmp = out.with_suffix(".tmp")
    flat.save(tmp, "JPEG", quality=quality, subsampling=0, optimize=True)
    os.replace(tmp, out)
    return out


def face_images(card: dict, size: str, backs: bool) -> list[str]:
    """Image URLs to print for one copy of a card: front, plus back for
    transform / modal double-faced cards when backs=True."""
    if "image_uris" in card:                       # single image: normal, split, flip, adventure, meld
        return [card["image_uris"][size]]
    faces = [f["image_uris"][size] for f in card.get("card_faces", []) if "image_uris" in f]
    return faces if backs else faces[:1]


@dataclass
class TextCard:
    """One printed text-only card: the faces typeset on it, top to bottom."""
    faces: list[dict]
    set: str = ""
    collector_number: str = ""
    side: str = ""                    # "front face" / "back face" on double-faced cards


def text_cards(card: dict, backs: bool) -> list[TextCard]:
    """What --no-art prints for one copy of a card, following the same split
    as face_images: a card that is one physical image (split, adventure, flip,
    normal) is one text card with every half on it; a double-faced card whose
    faces have their own images is one text card per face (front only when
    backs=False)."""
    set_, cn = card.get("set", "").upper(), str(card.get("collector_number", ""))
    faces = card.get("card_faces") or []
    if "image_uris" in card or not faces:
        halves = [dict(f) for f in faces] or [card]
        if faces and not any(f.get("oracle_text") or f.get("type_line") for f in halves):
            halves = [card]                     # faces carry names only: use the whole card
        return [TextCard(halves, set_, cn)]
    printed = faces if backs else faces[:1]
    sides = ["front face"] + ["back face"] * (len(faces) - 1)
    return [TextCard([f], set_, cn, sides[i]) for i, f in enumerate(printed)]


# --------------------------------------------------------------------------
# PDF layout
# --------------------------------------------------------------------------

@dataclass
class Layout:
    page: str = "letter"
    card_w: float = 63.0          # mm
    card_h: float = 88.0          # mm
    gap: float = 0.0              # mm between cards
    cols: int = 3
    rows: int = 3
    crop_marks: bool = True
    corner_fill: str | None = "black"   # fill behind rounded PNG corners; None = paper white

    @property
    def per_page(self) -> int:
        return self.cols * self.rows

    def origin(self) -> tuple[float, float]:
        pw, ph = PAGE_SIZES[self.page]
        grid_w = self.cols * self.card_w + (self.cols - 1) * self.gap
        grid_h = self.rows * self.card_h + (self.rows - 1) * self.gap
        if grid_w > pw or grid_h > ph:
            raise ValueError(f"{self.cols}x{self.rows} grid ({grid_w:.1f}x{grid_h:.1f} mm) "
                             f"doesn't fit on {self.page} ({pw}x{ph} mm)")
        return (pw - grid_w) / 2, (ph - grid_h) / 2

    def slot(self, i: int) -> tuple[float, float]:
        """Bottom-left corner (mm, PDF coordinates) of slot i, filled left→right, top→bottom."""
        ox, oy = self.origin()
        col, row = i % self.cols, i // self.cols
        x = ox + col * (self.card_w + self.gap)
        y = oy + (self.rows - 1 - row) * (self.card_h + self.gap)
        return x, y


# What this PDF is, and whose is what. The tool's license (GPL) covers the tool,
# not this output: the card images in it belong to Wizards of the Coast, and the
# image hosting and card data come from Scryfall. Nothing here claims either.
META_SUBJECT = "Magic: The Gathering playtest cards. Personal, non-commercial use. Not for sale."
META_RIGHTS = ("Card images, card text and card names are \u00a9 Wizards of the Coast LLC. "
               "Unofficial Fan Content; not approved or endorsed by Wizards of the Coast. "
               "These rights are not covered by any license of the software that made this file.")
META_SOURCE = ("Card images and card data retrieved from Scryfall (https://scryfall.com) at the time "
               "this file was made. Not produced by, endorsed by, or affiliated with Scryfall.")
META_GENERATOR = (f"Made with mtg-proxier {__version__} ({REPO_URL}). The software is licensed "
                  "GPL-3.0-or-later; that license applies to the software only, not to this "
                  "document or the card images in it.")
META_KEYWORDS = "Magic: The Gathering; MTG; playtest cards; proxies; not for sale; Scryfall"
# --no-art: the same credits, minus anything about images, since there are none
META_SUBJECT_NO_ART = ("Magic: The Gathering playtest cards, text only (no card art). "
                       "Personal, non-commercial use. Not for sale.")
META_RIGHTS_NO_ART = ("Card text and card names are \u00a9 Wizards of the Coast LLC. "
                      "Unofficial Fan Content; not approved or endorsed by Wizards of the Coast. "
                      "These rights are not covered by any license of the software that made this file.")
META_SOURCE_NO_ART = ("Card data retrieved from Scryfall (https://scryfall.com) at the time this file "
                      "was made. Not produced by, endorsed by, or affiliated with Scryfall.")
META_GENERATOR_NO_ART = (f"Made with mtg-proxier {__version__} ({REPO_URL}), text-only mode. The software "
                         "is licensed GPL-3.0-or-later; that license applies to the software only, not "
                         "to this document or the card text in it.")


def _xml(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


def _xmp_packet(title: str, producer: str, created: str, art: bool = True) -> bytes:
    subject, rights, source = ((META_SUBJECT, META_RIGHTS, META_SOURCE) if art else
                               (META_SUBJECT_NO_ART, META_RIGHTS_NO_ART, META_SOURCE_NO_ART))
    def alt(v):
        return f'<rdf:Alt><rdf:li xml:lang="x-default">{_xml(v)}</rdf:li></rdf:Alt>'
    xml = f"""<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:dc="http://purl.org/dc/elements/1.1/"
    xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:pdf="http://ns.adobe.com/pdf/1.3/"
    xmlns:xmpRights="http://ns.adobe.com/xap/1.0/rights/">
   <dc:format>application/pdf</dc:format>
   <dc:title>{alt(title)}</dc:title>
   <dc:description>{alt(subject)}</dc:description>
   <dc:rights>{alt(rights)}</dc:rights>
   <dc:source>https://scryfall.com</dc:source>
   <dc:subject><rdf:Bag>{"".join(f"<rdf:li>{_xml(k.strip())}</rdf:li>" for k in META_KEYWORDS.split(";"))}</rdf:Bag></dc:subject>
   <xmpRights:Marked>True</xmpRights:Marked>
   <xmpRights:Owner><rdf:Bag><rdf:li>Wizards of the Coast LLC</rdf:li></rdf:Bag></xmpRights:Owner>
   <xmpRights:UsageTerms>{alt(subject + " " + source)}</xmpRights:UsageTerms>
   <xmpRights:WebStatement>{FAN_CONTENT_POLICY}</xmpRights:WebStatement>
   <xmp:CreatorTool>{_xml(f"mtg-proxier {__version__} ({REPO_URL})")}</xmp:CreatorTool>
   <xmp:CreateDate>{created}</xmp:CreateDate>
   <xmp:MetadataDate>{created}</xmp:MetadataDate>
   <pdf:Producer>{_xml(producer)}</pdf:Producer>
   <pdf:Keywords>{_xml(META_KEYWORDS)}</pdf:Keywords>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""
    return xml.encode("utf-8")


def write_metadata(path: Path, title: str, notes: list[str] = (), art: bool = True) -> None:
    """Stamp attribution into the PDF: standard Info fields, custom /Rights,
    /Source and /Generator keys, and an XMP packet (dc:rights, xmpRights:*),
    which is what Acrobat's copyright panel and asset managers read."""
    from datetime import datetime, timezone
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(str(path)))
    producer = str((writer.metadata or {}).get("/Producer", "ReportLab"))
    now = datetime.now(timezone.utc)
    writer.add_metadata({
        "/Title": title,
        "/Author": "",
        "/Subject": META_SUBJECT if art else META_SUBJECT_NO_ART,
        "/Keywords": META_KEYWORDS,
        "/Creator": f"mtg-proxier {__version__} ({REPO_URL})",
        "/Rights": META_RIGHTS if art else META_RIGHTS_NO_ART,
        "/Source": META_SOURCE if art else META_SOURCE_NO_ART,
        "/Generator": META_GENERATOR if art else META_GENERATOR_NO_ART,
        "/NotIncluded": " | ".join(notes) if notes else "Nothing left out.",
    })
    writer.xmp_metadata = _xmp_packet(title, producer, now.strftime("%Y-%m-%dT%H:%M:%SZ"), art)
    from pypdf.generic import NameObject
    stream = writer.root_object["/Metadata"].get_object()      # tag it so readers recognize it
    stream[NameObject("/Type")] = NameObject("/Metadata")
    stream[NameObject("/Subtype")] = NameObject("/XML")
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "wb") as f:
        writer.write(f)
    os.replace(tmp, path)


FOOTER = ("Playtest cards. Not for sale. Card images © Wizards of the Coast LLC. "
          "Images and data via Scryfall, not affiliated. Print at 100% / actual size.")
FOOTER_NO_ART = ("Playtest cards, text only. Not for sale. Card text © Wizards of the Coast LLC. "
                 "Data via Scryfall, not affiliated. Print at 100% / actual size.")


def omission_notes(skipped_basics: Counter, missing: list[Entry]) -> list[str]:
    """Lines for page 1 saying what the PDF leaves out, so whoever gets the
    printout knows to add basics and which cards to find elsewhere."""
    notes = []
    if skipped_basics:
        parts = ", ".join(f"{n} {name}" for name, n in
                          sorted(skipped_basics.items(), key=lambda kv: (-kv[1], kv[0])))
        notes.append(f"Basic lands not included ({sum(skipped_basics.values())}): {parts}")
    if missing:
        qty = sum(e.qty for e in missing)
        parts = ", ".join(f"{e.qty} {e.name}" for e in missing)
        notes.append(f"Not found, not printed ({qty}): {parts}")
    return notes


def _fit(c, text: str, width_pt: float, size: float = 7.0, min_size: float = 5.0) -> tuple[str, float]:
    """Shrink to fit the margin; if it still won't fit, cut it with an ellipsis."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    while size > min_size and stringWidth(text, "Helvetica-Bold", size) > width_pt:
        size -= 0.25
    if stringWidth(text, "Helvetica-Bold", size) > width_pt:
        while text and stringWidth(text + " \u2026 (full list in PDF properties)", "Helvetica-Bold", size) > width_pt:
            text = text[:-1]
        text = text.rstrip(" ,") + " \u2026 (full list in PDF properties)"
    return text, size


def render_pdf(images: list, out: Path, layout: Layout, notes: list[str] = (), art: bool = True,
               quality: int | None = JPEG_QUALITY, qr: bool = True) -> int:
    """images: card image Paths, or TextCards when printing with art off.
    quality: JPEG quality for PNG card images (None = embed the PNG losslessly).
    qr: end with a card-size panel holding a QR code to the repo, in the first
    empty slot of the last page, or on a page of its own if the last page is full."""
    from reportlab import rl_config
    from reportlab.pdfgen import canvas
    from reportlab.lib.colors import black, HexColor

    rl_config.useA85 = 0   # store images as binary, not ASCII85 text: ~25% smaller, same pixels

    pw, ph = PAGE_SIZES[layout.page]
    c = canvas.Canvas(str(out), pagesize=(pw * MM, ph * MM))
    c.setTitle(out.stem)
    c.setAuthor("")
    c.setCreator(f"mtg-proxier {__version__} ({REPO_URL})")
    card_pages = max(1, -(-len(images) // layout.per_page))
    qr_slot = len(images) - (card_pages - 1) * layout.per_page if qr else None
    if qr_slot is not None and qr_slot >= layout.per_page:     # last page full: one more page
        qr_page, qr_slot = card_pages, layout.per_page // 2    # centre slot of its own page
    else:
        qr_page = card_pages - 1
    pages = card_pages + (qr and qr_page == card_pages)
    fill = None if not layout.corner_fill else ("#000000" if layout.corner_fill == "black"
                                                 else layout.corner_fill)
    for p in range(pages):
        chunk = images[p * layout.per_page:(p + 1) * layout.per_page]
        for i, img in enumerate(chunk):
            x, y = layout.slot(i)
            if isinstance(img, TextCard):
                draw_text_card(c, img, x, y, layout.card_w, layout.card_h)
                continue
            if layout.corner_fill:
                c.setFillColor(HexColor("#000000") if layout.corner_fill == "black"
                               else HexColor(layout.corner_fill))
                c.rect(x * MM, y * MM, layout.card_w * MM, layout.card_h * MM, stroke=0, fill=1)
            # preserveAspectRatio: never stretch the card image
            c.drawImage(str(print_image(img, quality, fill)), x * MM, y * MM,
                        layout.card_w * MM, layout.card_h * MM,
                        preserveAspectRatio=True, anchor="c", mask="auto")
        if qr and p == qr_page:
            x, y = layout.slot(qr_slot)
            draw_qr_card(c, x, y, layout.card_w, layout.card_h)
        if layout.crop_marks and chunk:
            _crop_marks(c, layout, black)
        c.setFillColor(black)
        c.setFont("Helvetica", 6)
        c.drawCentredString(pw / 2 * MM, 2 * MM, FOOTER if art else FOOTER_NO_ART)
        c.drawRightString((pw - 5) * MM, (ph - 3) * MM, f"{p + 1}/{pages}")
        if p == 0 and notes:
            _page_one_notes(c, layout, notes)
        c.showPage()
    c.save()
    write_metadata(out, out.stem, notes, art=art)
    return pages


# --------------------------------------------------------------------------
# Text-only cards (--no-art)
# --------------------------------------------------------------------------

_PDF_SAFE = {"−": "-", "‐": "-", "‑": "-", " ": " ", " ": " ",
             "★": "*", "→": "->", "∞": "infinity", "—": "—"}


def pdf_text(s: str) -> str:
    """The built-in PDF fonts only cover Windows-1252. Swap the few other
    characters Scryfall uses (the planeswalker minus sign, mainly) for plain
    ones, and anything else for '?', so nothing prints as a blank box."""
    out = []
    for ch in s or "":
        ch = _PDF_SAFE.get(ch, ch)
        try:
            ch.encode("cp1252")
        except UnicodeEncodeError:
            ch = "?"
        out.append(ch)
    return "".join(out)


def _stats(face: dict) -> str:
    if face.get("power") is not None and face.get("toughness") is not None:
        return f"{face['power']}/{face['toughness']}"
    if face.get("loyalty") is not None:
        return f"Loyalty {face['loyalty']}"
    if face.get("defense") is not None:
        return f"Defense {face['defense']}"
    return ""


# Rules-text styling, as printed cards do it: loyalty costs bold, ability words
# ("Landfall —") italic, reminder text "(...)" italic and grey, so the rules
# themselves stand out. Modes ("• ", Spree's "+ {1} —") and loyalty abilities
# get a hanging indent, so each one reads as its own block.
FONT = {"r": "Helvetica", "i": "Helvetica-Oblique", "b": "Helvetica-Bold", "rem": "Helvetica-Oblique"}
LOYALTY = re.compile(r"^(\[?[+\-]?(?:\d+|X)\]?:)\s")
ABILITY_WORD = re.compile(r"^((?!Choose\b)[A-Z][A-Za-z' ]{2,30}?) — ")
HANGING = re.compile(r"^(• |\+ )")
REMINDER = re.compile(r"(\([^()]*\))")
SCALE_MAX = 1.45          # short cards grow to ~12 pt body text; long ones shrink as before
SCALE_MIN = 0.5


def compact_cost(cost: str) -> str:
    """{1}{G}{U} -> 1GU. Symbols longer than one character keep their braces ({G/U}, {10})."""
    return re.sub(r"\{([^{}])\}", r"\1", cost or "")


def rules_runs(para: str) -> tuple[list[tuple[str, str]], str]:
    """One paragraph of rules text -> ([(text, style)], hanging-indent prefix)."""
    runs, hang = [], ""
    m = LOYALTY.match(para)
    if m:
        runs.append((m[1] + " ", "b"))
        hang, para = m[1] + " ", para[m.end():]
    else:
        m = ABILITY_WORD.match(para)
        if m:
            runs.append((m[1], "i"))
            para = para[len(m[1]):]
        h = HANGING.match(para)
        if h:
            hang = h[1]
    for k, piece in enumerate(REMINDER.split(para)):
        if piece:
            runs.append((piece, "rem" if k % 2 else "r"))
    return runs, hang


def wrap_runs(runs: list[tuple[str, str]], size: float, width: float, indent: float) -> list[list[tuple[str, str]]]:
    """Greedy word wrap across styled runs. Lines after the first are `indent` pt narrower."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    words = [(w, st) for text, st in runs for w in re.findall(r"\S+\s*|\s+", text)]
    lines, line, used = [], [], 0.0
    for w, st in words:
        room = width - (indent if lines else 0)
        ww = stringWidth(w, FONT[st], size)
        if line and used + stringWidth(w.rstrip(), FONT[st], size) > room:
            lines.append(line)
            line, used = [], 0.0
            if not w.strip():
                continue
        line.append((w, st))
        used += ww
    if line:
        lines.append(line)
    return lines or [[]]


def _face_lines(face: dict, width: float, s: float) -> list[tuple]:
    """Draw list for one face at scale s, as (kind, height_mm, payload) rows.
    width is in points; heights in mm."""
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfbase.pdfmetrics import stringWidth
    head = min(s, 1.2)                         # titles grow less than rules text
    name_pt, type_pt, body_pt = 9.5 * head, 7.5 * min(s, 1.25), 8.5 * s
    rows = []
    cost = pdf_text(compact_cost(face.get("mana_cost", "")))
    name = pdf_text(face.get("name", ""))
    cost_w = stringWidth(cost, "Helvetica-Bold", name_pt) if cost else 0
    npt = name_pt
    while npt > 5 and stringWidth(name, "Helvetica-Bold", npt) + cost_w + 4 > width:
        npt -= 0.25
    rows.append(("title", name_pt * 1.25 / MM, (name, npt, cost, name_pt)))
    rows.append(("rule", 1.2, None))
    for ln in simpleSplit(pdf_text(face.get("type_line", "")), "Helvetica-Oblique", type_pt, width) or [""]:
        rows.append(("type", type_pt * 1.2 / MM, (ln, type_pt)))
    rows.append(("rule", 1.6, None))
    paras = pdf_text(face.get("oracle_text", "")).split("\n")
    for k, para in enumerate(p for p in paras if p.strip()):
        if k:
            rows.append(("space", body_pt * 0.45 / MM, None))
        runs, hang = rules_runs(para)
        indent = stringWidth(hang, "Helvetica-Bold" if LOYALTY.match(para) else "Helvetica", body_pt)
        for i, ln in enumerate(wrap_runs(runs, body_pt, width, indent)):
            rows.append(("body", body_pt * 1.18 / MM, (ln, body_pt, indent if i else 0)))
    stats = _stats(face)
    if stats:
        rows.append(("stats", name_pt * 1.4 / MM, (pdf_text(stats), name_pt * 1.1)))
    return rows


def draw_text_card(c, card: TextCard, x: float, y: float, w: float, h: float) -> None:
    """Typeset one text-only card in the w x h mm box whose bottom-left is (x, y).
    Shrinks every font together until all faces fit; black on white, thin lines."""
    from reportlab.lib.colors import black, HexColor
    from reportlab.pdfbase.pdfmetrics import stringWidth
    grey = HexColor("#808080")
    reminder_grey = HexColor("#555555")         # dark enough to print clearly, light enough to recede
    pad = 3.0                                  # mm inside the cut line
    info_h = 3.2                               # bottom strip: set / number, "playtest card"
    width_pt = (w - 2 * pad) * MM
    room = h - 2 * pad - info_h
    sep = 2.5                                  # mm between stacked halves
    s = SCALE_MAX                              # biggest type that fits: short cards grow, long ones shrink
    while True:
        blocks = [_face_lines(f, width_pt, s) for f in card.faces]
        need = sum(sum(r[1] for r in b) for b in blocks) + sep * (len(blocks) - 1)
        if need <= room or s <= SCALE_MIN:
            break
        s -= 0.03

    c.saveState()
    c.setStrokeColor(grey)
    c.setLineWidth(0.3)
    c.rect(x * MM, y * MM, w * MM, h * MM, stroke=1, fill=0)          # doubles as a cut guide
    p = c.beginPath()                                                 # never draw past the card
    p.rect(x * MM, y * MM, w * MM, h * MM)
    c.clipPath(p, stroke=0, fill=0)
    left, right = (x + pad) * MM, (x + w - pad) * MM
    cur = y + h - pad                                                 # mm, moving down
    single = len(blocks) == 1
    for bi, rows in enumerate(blocks):
        if bi:
            cur -= sep / 2
            c.setStrokeColor(grey)
            c.setDash(2, 2)
            c.line(left, cur * MM, right, cur * MM)
            c.setDash()
            cur -= sep / 2
        for kind, rh, pl in rows:
            if kind == "stats" and single:                            # bottom right, like a real card
                c.setFillColor(black)
                c.setFont("Helvetica-Bold", pl[1])
                c.drawRightString(right, (y + pad + info_h) * MM, pl[0])
                continue
            base = (cur - rh * 0.8) * MM
            c.setFillColor(black)
            if kind == "title":
                name, npt, cost, cpt = pl
                c.setFont("Helvetica-Bold", npt)
                c.drawString(left, base, name)
                if cost:
                    c.setFont("Helvetica-Bold", cpt)
                    c.drawRightString(right, base, cost)
            elif kind == "rule":
                c.setStrokeColor(grey)
                c.line(left, (cur - rh / 2) * MM, right, (cur - rh / 2) * MM)
            elif kind == "type":
                c.setFont("Helvetica-Oblique", pl[1])
                c.drawString(left, base, pl[0])
            elif kind == "body":
                words, size, indent = pl
                xx = left + indent
                for w, st in words:
                    c.setFont(FONT[st], size)
                    c.setFillColor(reminder_grey if st == "rem" else black)
                    c.drawString(xx, base, w)
                    xx += stringWidth(w, FONT[st], size)
            elif kind == "stats":
                c.setFont("Helvetica-Bold", pl[1])
                c.drawRightString(right, base, pl[0])
            cur -= rh
    c.setFillColor(grey)
    c.setFont("Helvetica", 5)
    where = " ".join(v for v in (card.set, card.collector_number) if v)
    c.drawString(left, (y + pad - 0.5) * MM, pdf_text(" - ".join(v for v in (where, card.side) if v)))
    c.drawRightString(right, (y + pad - 0.5) * MM, "Playtest card - not for sale")
    c.restoreState()


QR_LINES = ("Decklists, deck box and this tool,", "free and open source:")
REPO_SHORT = REPO_URL.removeprefix("https://")


def draw_qr_card(c, x: float, y: float, w: float, h: float) -> None:
    """A card-size panel with a QR code to the repo, in the w x h mm box whose
    bottom-left is (x, y). Vector, black on white, thin grey border to cut on.
    The QR is also a clickable link in the PDF."""
    from reportlab.graphics import renderPDF
    from reportlab.graphics.barcode.qr import QrCodeWidget
    from reportlab.graphics.shapes import Drawing
    from reportlab.lib.colors import black, white, HexColor
    from reportlab.pdfbase.pdfmetrics import stringWidth
    grey = HexColor("#808080")
    c.saveState()
    c.setFillColor(white)
    c.setStrokeColor(grey)
    c.setLineWidth(0.3)
    c.rect(x * MM, y * MM, w * MM, h * MM, stroke=1, fill=1)
    cx = (x + w / 2) * MM
    c.setFillColor(black)
    c.setFont("Helvetica-Bold", 12)
    c.drawCentredString(cx, (y + h - 9) * MM, "mtg-proxier")
    c.setFont("Helvetica", 7)
    c.drawCentredString(cx, (y + h - 13) * MM, "Made with a free playtest card printer")
    side = min(w - 14, h - 40)                          # mm; ~49 mm on a standard card
    widget = QrCodeWidget(REPO_URL, barLevel="M", barBorder=0)
    bx0, by0, bx1, by1 = widget.getBounds()
    d = Drawing(side * MM, side * MM,
                transform=[side * MM / (bx1 - bx0), 0, 0, side * MM / (by1 - by0), 0, 0])
    d.add(widget)
    qx, qy = x + (w - side) / 2, y + (h - side) / 2 - 1.5
    renderPDF.draw(d, c, qx * MM, qy * MM)
    c.linkURL(REPO_URL, (qx * MM, qy * MM, (qx + side) * MM, (qy + side) * MM), relative=0)
    c.setFillColor(black)
    c.setFont("Helvetica", 6.5)
    yline = qy - 4.5
    for t in QR_LINES:
        c.drawCentredString(cx, yline * MM, t)
        yline -= 3
    head, _, tail = REPO_SHORT.rpartition("/")
    for t in (head + "/", tail):
        size = 6.5
        while size > 4.5 and stringWidth(t, "Helvetica-Bold", size) > (w - 6) * MM:
            size -= 0.25
        c.setFont("Helvetica-Bold", size)
        c.drawCentredString(cx, yline * MM, t)
        yline -= 3
    c.restoreState()


def _page_one_notes(c, layout: Layout, notes: list[str]) -> None:
    """Top margin of page 1, clear of the crop ticks (which end 3 mm past the grid)."""
    from reportlab.lib.colors import black
    pw, ph = PAGE_SIZES[layout.page]
    ox, oy = layout.origin()
    left, right = ox, pw - 14          # leave room for the page counter
    top_grid = oy + layout.rows * layout.card_h + (layout.rows - 1) * layout.gap
    room = ph - (top_grid + 3.0)       # mm between the tick ends and the page edge
    line_h = 2.6
    lines = notes[: max(1, int((room - 0.6) // line_h))]
    if len(lines) < len(notes):        # out of room: merge what's left onto the last line
        lines = lines[:-1] + [" | ".join(notes[len(lines) - 1:])]
    c.setFillColor(black)
    for i, text in enumerate(lines):
        text, size = _fit(c, text, (right - left) * MM)
        c.setFont("Helvetica-Bold", size)
        c.drawString(left * MM, (ph - 3 - i * line_h) * MM, text)


def _crop_marks(c, layout: Layout, color) -> None:
    """Short ticks in the page margin lining up with every cut line."""
    pw, ph = PAGE_SIZES[layout.page]
    ox, oy = layout.origin()
    xs, ys = set(), set()
    for col in range(layout.cols):
        x = ox + col * (layout.card_w + layout.gap)
        xs |= {x, x + layout.card_w}
    for row in range(layout.rows):
        y = oy + row * (layout.card_h + layout.gap)
        ys |= {y, y + layout.card_h}
    top, right = oy + layout.rows * layout.card_h + (layout.rows - 1) * layout.gap, \
        ox + layout.cols * layout.card_w + (layout.cols - 1) * layout.gap
    tick = 3.0
    c.setStrokeColor(color)
    c.setLineWidth(0.25)
    for x in xs:
        c.line(x * MM, max(oy - tick, 0.5) * MM, x * MM, (oy - 0.75) * MM)
        c.line(x * MM, (top + 0.75) * MM, x * MM, min(top + tick, ph - 0.5) * MM)
    for y in ys:
        c.line(max(ox - tick, 0.5) * MM, y * MM, (ox - 0.75) * MM, y * MM)
        c.line((right + 0.75) * MM, y * MM, min(right + tick, pw - 0.5) * MM, y * MM)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def default_cache() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or (
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "") if os.name == "nt"
        else os.path.expanduser("~/.cache"))
    return Path(base) / "mtg-proxier"


def _quality(v: str) -> int:
    q = int(v)
    if not 1 <= q <= 100:
        raise argparse.ArgumentTypeError("must be 1-100")
    return q


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mtg-proxier",
        description="Decklist (CSV or text) -> printable PDF of playtest cards via Scryfall.")
    p.add_argument("decklist", type=Path, help=".csv/.tsv with a header row, or a plain-text decklist")
    p.add_argument("-o", "--output", type=Path, help="PDF path (default: <decklist>.pdf)")
    p.add_argument("--page", choices=sorted(PAGE_SIZES), default="letter")
    p.add_argument("--gap", type=float, default=0.0, help="mm between cards (default 0: shared cut lines)")
    p.add_argument("--card-height", type=float, default=88.0,
                   help="mm; width follows at 63/88 (use to correct printer scaling)")
    p.add_argument("--image", choices=["png", "large", "normal"], default="png",
                   help="Scryfall image size (png = 745x1040, best for print)")
    p.add_argument("--quality", type=_quality, default=JPEG_QUALITY, metavar="1-100",
                   help=f"JPEG quality for card images in the PDF (default {JPEG_QUALITY}: about a quarter "
                        "of the PNG's size, same 745x1040 pixels, no visible difference in print)")
    p.add_argument("--lossless", action="store_true",
                   help="embed Scryfall's PNGs as they are (about 4x larger PDF)")
    p.add_argument("--no-qr", action="store_true",
                   help="leave out the card-size QR code to this project's GitHub at the end")
    p.add_argument("--no-backs", action="store_true", help="skip back faces of double-faced cards")
    p.add_argument("--no-art", action="store_true",
                   help="text-only cards: typeset name, cost, type line, rules text and stats from "
                        "Scryfall's card data instead of printing card images (no image downloads, "
                        "almost no ink)")
    p.add_argument("--no-fuzzy", action="store_true",
                   help="don't retry unmatched names with Scryfall's fuzzy search (typo correction)")
    p.add_argument("--skip-basics", action="store_true",
                   help="leave out basic lands (Plains, Island, Swamp, Mountain, Forest, Wastes, snow basics)")
    p.add_argument("--exclude-category", action="append", default=None, metavar="NAME",
                   help="drop rows in this Archidekt category / Moxfield board; repeatable "
                        "(default: Maybeboard and Sideboard). Pass --exclude-category none to keep everything")
    p.add_argument("--no-ub", action="store_true",
                   help="swap Universes Beyond printings for non-UB art (Scryfall prefer:notub), "
                        "including printings pinned in the decklist; cards printed only as UB stay as they are")
    p.add_argument("--no-crop-marks", action="store_true")
    p.add_argument("--corner-fill", default="black",
                   help="color behind the rounded card corners: black, white, or #rrggbb")
    p.add_argument("--cache-dir", type=Path, default=None)
    p.add_argument("--dry-run", action="store_true", help="resolve cards and report, no images/PDF")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv=None, session=None, sleep=time.sleep) -> int:
    args = build_parser().parse_args(argv)
    if not args.decklist.exists():
        print(f"error: {args.decklist} not found", file=sys.stderr)
        return 2
    try:
        entries = parse_decklist(args.decklist)
    except ValueError as e:
        print(f"error: {args.decklist}: {e}", file=sys.stderr)
        return 2
    excluded = {_norm(c) for c in (args.exclude_category or ["Maybeboard", "Sideboard"])} - {"none"}
    if excluded:
        before = len(entries)
        entries = [e for e in entries if not excluded & {_norm(c) for c in e.categories}]
        if before - len(entries):
            print(f"Skipping {before - len(entries)} line(s) in: {', '.join(sorted(excluded))}")
    skipped_basics: Counter = Counter()
    if args.skip_basics:   # cheap name check first, so basics never hit the API
        for e in entries:
            if _norm(e.name) in BASIC_LANDS:
                skipped_basics[_norm(e.name).title()] += e.qty
        entries = [e for e in entries if _norm(e.name) not in BASIC_LANDS]
    if not entries:
        print("error: no cards to print in the decklist", file=sys.stderr)
        return 2

    sf = Scryfall(args.cache_dir or default_cache(), session=session, sleep=sleep)
    total = sum(e.qty for e in entries)
    print(f"Looking up {len(entries)} unique lines ({total} cards) on Scryfall...")
    found, missing = sf.resolve(entries)
    if missing and not args.no_fuzzy:
        still = []
        for e in missing:
            card = sf.fuzzy(e)
            if card:
                found[entries.index(e)] = card
                if not card_matches({"name": e.name}, card):
                    print(f"  corrected (line {e.line}): {e.name!r} -> {card['name']}", file=sys.stderr)
            else:
                still.append(e)
        missing = still
    if args.skip_basics:   # then the type line, for anything the name check missed
        for i, c in found.items():
            if is_basic_land(c):
                skipped_basics[c["name"]] += entries[i].qty
        found = {i: c for i, c in found.items() if not is_basic_land(c)}
    if args.no_ub and args.no_art:
        print("  --no-ub skipped: with --no-art no card art is printed, so the printing doesn't matter")
    elif args.no_ub and found:
        uniq = {c["id"]: c for c in found.values()}
        swaps, ub_only = sf.avoid_ub(list(uniq.values()))
        for old_id, new in swaps.items():
            old = uniq[old_id]
            print(f"  non-UB art: {old['name']} ({old['set'].upper()} {old['collector_number']}) -> "
                  f"{new['set'].upper()} {new['collector_number']}")
        for c in ub_only:
            print(f"  only printed as Universes Beyond, kept: {c['name']} "
                  f"({c['set'].upper()} {c['collector_number']})")
        found = {i: swaps.get(c["id"], c) for i, c in found.items()}
    for e in missing:
        where = f" [{e.set}{' #' + e.collector_number if e.collector_number else ''}]" if e.set else ""
        print(f"  not found (line {e.line}): {e.name}{where}", file=sys.stderr)
    if args.dry_run:
        for idx, card in sorted(found.items()):
            e = entries[idx]
            print(f"  {e.qty} x {card['name']} ({card['set'].upper()} {card['collector_number']})")
        return 1 if missing else 0

    images: list = []
    for idx, card in sorted(found.items()):
        if args.no_art:
            images.extend(text_cards(card, backs=not args.no_backs) * entries[idx].qty)
            continue
        urls = face_images(card, args.image, backs=not args.no_backs)
        paths = [sf.image(u) for u in urls]
        images.extend(paths * entries[idx].qty)

    layout = Layout(page=args.page, gap=args.gap,
                    card_h=args.card_height, card_w=args.card_height * 63 / 88,
                    crop_marks=not args.no_crop_marks,
                    corner_fill=None if args.corner_fill.lower() == "white" else args.corner_fill)
    out = args.output or args.decklist.with_suffix(".pdf")
    notes = omission_notes(skipped_basics, missing)
    pages = render_pdf(images, out, layout, notes, art=not args.no_art,
                       quality=None if args.lossless else args.quality, qr=not args.no_qr)
    print(f"Wrote {out}: {len(images)} {'text-only ' if args.no_art else ''}cards on {pages} page(s), "
          f"{out.stat().st_size / 1e6:.1f} MB.")
    for n in notes:
        print(f"  page 1 notes: {n}")
    if missing:
        print(f"{len(missing)} line(s) not found; see above.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
