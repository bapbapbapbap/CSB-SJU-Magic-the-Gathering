# SPDX-License-Identifier: GPL-3.0-or-later
import io
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mtg_proxier as mp  # noqa: E402


# ---------------------------------------------------------------- parsing

def test_csv_moxfield_style_header():
    text = "Count,Name,Edition,Collector Number\n1,Sol Ring,C21,263\n2,Island,,\n"
    e = mp.parse_csv(text)
    assert [(x.qty, x.name, x.set, x.collector_number) for x in e] == [
        (1, "Sol Ring", "C21", "263"), (2, "Island", None, None)]


def test_csv_manabox_style_header_any_column_order():
    text = "Name,Set code,Collector number,Quantity,Foil\nCommand Tower,cmm,1032,1,normal\n"
    (e,) = mp.parse_csv(text)
    assert (e.name, e.set, e.collector_number, e.qty) == ("Command Tower", "cmm", "1032", 1)


def test_csv_headerless():
    assert [(x.qty, x.name) for x in mp.parse_csv("1,Sol Ring\n3,Forest\n")] == [(1, "Sol Ring"), (3, "Forest")]
    assert [(x.qty, x.name) for x in mp.parse_csv("Sol Ring\nForest\n")] == [(1, "Sol Ring"), (1, "Forest")]


def test_csv_bad_quantity_names_the_line():
    with pytest.raises(ValueError, match="line 3"):
        mp.parse_csv("qty,name\n1,Sol Ring\nlots,Forest\n")


def test_text_decklist_formats():
    text = """Commander
1 Atraxa, Praetors' Voice
// ramp
1x Sol Ring
1 Command Tower (CMM) 1032
1 Arcane Signet [ELD]
1 Fire // Ice
Sideboard
SB: 2 Swords to Plowshares
1 Lightning Bolt (2X2) 117 *F*
"""
    got = [(e.qty, e.name, e.set, e.collector_number) for e in mp.parse_text(text)]
    assert got == [
        (1, "Atraxa, Praetors' Voice", None, None),
        (1, "Sol Ring", None, None),
        (1, "Command Tower", "CMM", "1032"),
        (1, "Arcane Signet", "ELD", None),
        (1, "Fire // Ice", None, None),
        (2, "Swords to Plowshares", None, None),
        (1, "Lightning Bolt", "2X2", "117"),
    ]


def test_identifier_shapes():
    assert mp.Entry("Sol Ring").identifier() == {"name": "Sol Ring"}
    assert mp.Entry("Sol Ring", set="C21").identifier() == {"name": "Sol Ring", "set": "c21"}
    assert mp.Entry("Sol Ring", set="C21", collector_number="263").identifier() == {
        "set": "c21", "collector_number": "263"}


# ---------------------------------------------------------------- fake Scryfall

def _png(color, size=(745, 1040)):
    """Plain placeholder image with transparent corners, like Scryfall's png."""
    img = Image.new("RGBA", size, color)
    for x in range(30):
        for y in range(30 - x):
            for cx, cy in [(x, y), (size[0] - 1 - x, y), (x, size[1] - 1 - y), (size[0] - 1 - x, size[1] - 1 - y)]:
                img.putpixel((cx, cy), (0, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _uuid(set_, cn):
    import hashlib
    h = hashlib.md5(f"{set_}{cn}".encode()).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def _card(name, set_, cn, faces=None, type_line="Artifact", ub=False, oracle=None):
    base = f"https://cards.scryfall.io/png/front/{set_}/{cn}"
    c = {"object": "card", "id": _uuid(set_, cn), "name": name, "set": set_,
         "collector_number": cn, "type_line": type_line,
         "oracle_id": _uuid("oracle", oracle or name), "_ub": ub}   # _ub: fake-only, Scryfall has no such field
    if faces:
        c["card_faces"] = [{"name": f, "image_uris": {"png": f"{base}-{i}.png?1", "large": f"{base}-{i}.jpg"}}
                           for i, f in enumerate(faces)]
    else:
        c["image_uris"] = {"png": f"{base}.png?1", "large": f"{base}.jpg"}
    return c


DB = [
    _card("Sol Ring", "c21", "263"),
    _card("Sol Ring", "cmm", "400"),
    _card("Command Tower", "cmm", "1032"),
    _card("Forest", "fdn", "280", type_line="Basic Land \u2014 Forest"),
    _card("Snow-Covered Island", "khm", "277", type_line="Basic Snow Land \u2014 Island"),
    _card("Wastes", "ogw", "183", type_line="Basic Land"),
    _card("Dryad Arbor", "fut", "174", type_line="Land Creature \u2014 Forest Dryad"),
    _card("Delver of Secrets // Insectile Aberration", "isd", "51",
          faces=["Delver of Secrets", "Insectile Aberration"],
          type_line="Creature \u2014 Human Wizard // Creature \u2014 Human Insect"),
    _card("Fire // Ice", "mh2", "290"),
    # Adventure as the real API shapes it: one image, faces carry names only
    dict(_card("Brazen Borrower // Petty Theft", "eld", "39", type_line="Creature // Instant \u2014 Adventure"),
         card_faces=[{"name": "Brazen Borrower"}, {"name": "Petty Theft"}]),
    # and the same layout with no card_faces at all, to prove the " // " split alone works
    _card("Bonecrusher Giant // Stomp", "eld", "115", type_line="Creature // Instant \u2014 Adventure"),
    # Universes Beyond printings, listed after the normal ones
    _card("Sol Ring", "fin", "255", ub=True),
    _card("The One Ring", "ltr", "246", ub=True),                      # exists only as UB
    _card("The One Ring", "ltc", "380", ub=True),
    _card("Spider-Punk", "spm", "92", ub=True),
    _card("Spider-Punk", "om1", "92", oracle="Spider-Punk"),           # Omenpaths reprint, same oracle ID
]


def _fake_search(params):
    """/cards/search for the two query shapes avoid_ub sends: '(oracleid:.. or ..) is:ub' and '... prefer:notub'."""
    import re
    q = params["q"]
    oids = re.findall(r"oracleid:([0-9a-f-]{36})", q)
    assert len(oids) <= mp.UB_BATCH
    prints = [c for c in DB if c["oracle_id"] in oids]
    if q.endswith(" is:ub"):
        assert params["unique"] == "prints"
        hits = [c for c in prints if c["_ub"]]
    else:
        assert q.endswith(" prefer:notub") and params["unique"] == "cards"
        hits = []
        for o in oids:   # one card per oracle ID: first non-UB printing, else first printing
            mine = [c for c in prints if c["oracle_id"] == o]
            pick = next((c for c in mine if not c["_ub"]), mine[0] if mine else None)
            hits += [pick] if pick else []
    return hits


class Resp:
    def __init__(self, status=200, payload=None, content=b""):
        self.status_code, self._payload, self.content = status, payload, content

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, throttle_first=0):
        self.headers = {}
        self.posts, self.gets, self.named, self.searches = [], [], [], []
        self.throttle = throttle_first
        self.pages = {}            # next_page URL -> remaining results (page size 2, to exercise paging)

    def post(self, url, json=None, timeout=None):
        assert url.endswith("/cards/collection")
        assert len(json["identifiers"]) <= mp.COLLECTION_BATCH
        self.posts.append(json["identifiers"])
        if self.throttle:
            self.throttle -= 1
            return Resp(429)
        data, nf = [], []
        for ident in json["identifiers"]:
            hits = [c for c in DB if mp.card_matches(ident, c)]
            (data.append(hits[0]) if hits else nf.append(ident))
        return Resp(payload={"object": "list", "not_found": nf, "data": data})

    def get(self, url, params=None, timeout=None):
        self.gets.append(url)
        if "/cards/search" in url:
            if params is not None:
                self.searches.append(params)
                hits = _fake_search(params)
            else:
                hits = self.pages.pop(url)
            if not hits and params is not None:
                return Resp(404, payload={"object": "error", "code": "not_found"})
            page, rest = hits[:2], hits[2:]
            payload = {"object": "list", "data": page, "has_more": bool(rest)}
            if rest:
                payload["next_page"] = f"{mp.API}/cards/search?page={len(self.gets)}"
                self.pages[payload["next_page"]] = rest
            return Resp(payload=payload)
        if url.endswith("/cards/named"):
            self.named.append(params)
            q = params["fuzzy"].lower().replace(" ", "")
            for c in DB:
                if "set" in params and c["set"] != params["set"]:
                    continue
                n = c["name"].lower().replace(" ", "")
                if sorted(q) == sorted(n[:len(q)]) or n.startswith(q):   # crude stand-in for fuzzy
                    return Resp(payload=c)
            return Resp(404, payload={"object": "error"})
        return Resp(content=_png((90, 90, 120, 255)))


def test_required_headers_are_set(tmp_path):
    s = FakeSession()
    mp.Scryfall(tmp_path, session=s, sleep=lambda _: None)
    assert s.headers["User-Agent"].startswith("mtg-proxier/")
    assert "Accept" in s.headers


def test_resolve_matches_by_name_set_and_number(tmp_path):
    sf = mp.Scryfall(tmp_path, session=FakeSession(), sleep=lambda _: None)
    entries = [mp.Entry("Sol Ring", set="cmm", collector_number="400"),
               mp.Entry("sol ring"),
               mp.Entry("Delver of Secrets"),
               mp.Entry("Not A Real Card")]
    found, missing = sf.resolve(entries)
    assert found[0]["set"] == "cmm"
    assert found[1]["name"] == "Sol Ring"
    assert found[2]["name"].startswith("Delver")
    assert [m.name for m in missing] == ["Not A Real Card"]


def test_resolve_batches_at_75_and_dedupes(tmp_path):
    s = FakeSession()
    sf = mp.Scryfall(tmp_path, session=s, sleep=lambda _: None)
    entries = [mp.Entry(f"Card {i}") for i in range(160)] + [mp.Entry("Card 3")]
    sf.resolve(entries)
    assert [len(p) for p in s.posts] == [75, 75, 10]


def test_resolve_backs_off_on_429(tmp_path):
    waits = []
    s = FakeSession(throttle_first=2)
    sf = mp.Scryfall(tmp_path, session=s, sleep=waits.append)
    found, _ = sf.resolve([mp.Entry("Sol Ring")])
    assert found and len(s.posts) == 3 and 1 in waits and 2 in waits


def test_face_images():
    delver = next(c for c in DB if c["name"].startswith("Delver"))
    assert len(mp.face_images(delver, "png", backs=True)) == 2
    assert len(mp.face_images(delver, "png", backs=False)) == 1
    fire_ice = next(c for c in DB if c["name"] == "Fire // Ice")
    assert len(mp.face_images(fire_ice, "png", backs=True)) == 1   # split card: one image


def test_image_cache_is_reused(tmp_path):
    s = FakeSession()
    sf = mp.Scryfall(tmp_path, session=s, sleep=lambda _: None)
    a = sf.image("https://cards.scryfall.io/png/front/x.png?123")
    b = sf.image("https://cards.scryfall.io/png/front/x.png?456")
    assert a == b and len(s.gets) == 1


# ---------------------------------------------------------------- layout + end to end

@pytest.mark.parametrize("page", ["letter", "a4"])
def test_layout_fits_and_centers(page):
    lay = mp.Layout(page=page)
    pw, ph = mp.PAGE_SIZES[page]
    ox, oy = lay.origin()
    assert ox > 5 and oy > 5
    assert ox + 3 * 63 == pytest.approx(pw - ox)
    assert lay.slot(0) == pytest.approx((ox, oy + 2 * 88))      # top-left first
    assert lay.slot(8) == pytest.approx((ox + 2 * 63, oy))


def test_layout_too_big_raises():
    with pytest.raises(ValueError, match="doesn't fit"):
        mp.Layout(page="letter", gap=10).origin()


def test_end_to_end_pdf(tmp_path, capsys):
    deck = tmp_path / "deck.csv"
    deck.write_text("Quantity,Name,Set,Collector Number\n"
                    "1,Sol Ring,c21,263\n"
                    "1,Command Tower,,\n"
                    "8,Forest,,\n"
                    "1,Delver of Secrets,,\n"
                    "1,Totally Fake Card,,\n")
    out = tmp_path / "deck.pdf"
    rc = mp.main([str(deck), "-o", str(out), "--cache-dir", str(tmp_path / "cache")],
                 session=FakeSession(), sleep=lambda _: None)
    err = capsys.readouterr().err
    assert rc == 1 and "Totally Fake Card" in err          # missing card reported, PDF still made
    assert out.exists()
    info = subprocess.run(["pdfinfo", str(out)], capture_output=True, text=True).stdout
    assert _pages(out) == 2                                  # 1+1+8+2 faces = 12 cards -> 2 pages
    assert "612 x 792 pts" in info                           # US Letter


def test_skip_basics_and_no_backs(tmp_path):
    deck = tmp_path / "d.txt"
    deck.write_text("8 Forest\n1 Delver of Secrets\n1 Sol Ring\n")
    out = tmp_path / "d.pdf"
    rc = mp.main([str(deck), "-o", str(out), "--skip-basics", "--no-backs",
                  "--cache-dir", str(tmp_path / "c")], session=FakeSession(), sleep=lambda _: None)
    assert rc == 0
    assert _pages(out) == 1


def test_dry_run_makes_no_pdf(tmp_path, capsys):
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring\n")
    rc = mp.main([str(deck), "--dry-run", "--cache-dir", str(tmp_path / "c")],
                 session=FakeSession(), sleep=lambda _: None)
    assert rc == 0 and not (tmp_path / "d.pdf").exists()
    assert "Sol Ring (C21 263)" in capsys.readouterr().out


# ---------------------------------------------------------------- Archidekt + basics

ARCHIDEKT_HEADER = ("Quantity,Name,Finish,Condition,Date Added,Language,Purchase Price,Tags,"
                    "Edition Name,Edition Code,Multiverse Id,Scryfall ID,MTGO ID,Collector Number,"
                    "Mana Value,Colors,Identities,Mana cost,Types,Sub-types,Super-types,Rarity,Price,Category")


def _arch_row(qty, name, set_name, set_, cn, category):
    return (f'{qty},"{name}",Normal,NM,2026-11-01,EN,,,"{set_name}",{set_},,{_uuid(set_, cn)},,{cn},'
            f',,,,,,,,,"{category}"')


ARCHIDEKT_DECK = "\n".join([
    ARCHIDEKT_HEADER,
    _arch_row(1, "Sol Ring", "Commander Masters", "cmm", "400", "Ramp"),
    _arch_row(1, "Command Tower", "Commander Masters", "cmm", "1032", "Land"),
    _arch_row(12, "Forest", "Foundations", "fdn", "280", "Land"),
    _arch_row(3, "Snow-Covered Island", "Kaldheim", "khm", "277", "Land"),
    _arch_row(1, "Wastes", "Oath of the Gatewatch", "ogw", "183", "Land"),
    _arch_row(1, "Dryad Arbor", "Future Sight", "fut", "174", "Land,Creature"),
    _arch_row(1, "Fire // Ice", "Modern Horizons 2", "mh2", "290", "Maybeboard"),
]) + "\n"


def test_archidekt_csv_parses_ids_and_categories():
    rows = mp.parse_csv(ARCHIDEKT_DECK)
    sol = rows[0]
    assert (sol.qty, sol.name, sol.set, sol.collector_number) == (1, "Sol Ring", "cmm", "400")
    assert sol.identifier() == {"id": _uuid("cmm", "400")}       # exact printing wins
    assert rows[5].categories == ("Land", "Creature")
    assert rows[6].categories == ("Maybeboard",)


def test_set_name_in_edition_column_is_not_used_as_code():
    (e,) = mp.parse_csv("Count,Name,Edition,Card Number\n4,Sol Ring,Commander 2021,263\n")
    assert e.set is None and e.collector_number is None and e.identifier() == {"name": "Sol Ring"}


def test_is_basic_land():
    by_name = {c["name"]: c for c in DB}
    assert mp.is_basic_land(by_name["Forest"])
    assert mp.is_basic_land(by_name["Snow-Covered Island"])
    assert mp.is_basic_land(by_name["Wastes"])
    assert not mp.is_basic_land(by_name["Dryad Arbor"])         # Forest subtype, not basic
    assert not mp.is_basic_land(by_name["Command Tower"])


def _pages(pdf):
    out = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True).stdout
    return int(next(l.split()[-1] for l in out.splitlines() if l.startswith("Pages:")))


def test_archidekt_skip_basics_and_maybeboard(tmp_path, capsys):
    deck = tmp_path / "archidekt.csv"
    deck.write_text(ARCHIDEKT_DECK)
    out = tmp_path / "a.pdf"
    s = FakeSession()
    rc = mp.main([str(deck), "-o", str(out), "--skip-basics", "--cache-dir", str(tmp_path / "c")],
                 session=s, sleep=lambda _: None)
    assert rc == 0
    printed = capsys.readouterr().out
    assert "Skipping 1 line(s) in: maybeboard" in printed
    assert "3 cards" in printed and _pages(out) == 1           # Sol Ring, Command Tower, Dryad Arbor
    looked_up = [i for batch in s.posts for i in batch]
    assert len(looked_up) == 3                                 # basics never sent to Scryfall


def test_archidekt_keep_everything(tmp_path):
    deck = tmp_path / "archidekt.csv"
    deck.write_text(ARCHIDEKT_DECK)
    out = tmp_path / "a.pdf"
    rc = mp.main([str(deck), "-o", str(out), "--exclude-category", "none",
                  "--cache-dir", str(tmp_path / "c")], session=FakeSession(), sleep=lambda _: None)
    assert rc == 0 and _pages(out) == 3                        # 1+1+12+3+1+1+1 = 20 cards


def test_basic_caught_by_type_line_when_name_differs(tmp_path):
    """A basic listed under an unexpected name (e.g. foreign) is still dropped via type line."""
    deck = tmp_path / "d.csv"
    deck.write_text(f"Quantity,Name,Scryfall ID\n10,Wald,{_uuid('fdn', '280')}\n1,Sol Ring,\n")
    out = tmp_path / "d.pdf"
    rc = mp.main([str(deck), "-o", str(out), "--skip-basics", "--cache-dir", str(tmp_path / "c")],
                 session=FakeSession(), sleep=lambda _: None)
    assert rc == 0 and _pages(out) == 1


# ---------------------------------------------------------------- PDF metadata

def test_pdf_metadata_attributes_correctly(tmp_path):
    import xml.etree.ElementTree as ET
    from pypdf import PdfReader

    deck = tmp_path / "Atraxa Superfriends.txt"
    deck.write_text("1 Sol Ring\n")
    out = tmp_path / "out.pdf"
    assert mp.main([str(deck), "-o", str(out), "--cache-dir", str(tmp_path / "c")],
                   session=FakeSession(), sleep=lambda _: None) == 0
    r = PdfReader(str(out))
    info = r.metadata

    assert info["/Title"] == "out"
    assert "Not for sale" in info["/Subject"]
    assert "Wizards of the Coast LLC" in info["/Rights"]
    assert "not covered by any license of the software" in info["/Rights"]
    assert "Scryfall" in info["/Source"] and "Not produced by, endorsed by, or affiliated with Scryfall" in info["/Source"]
    assert "GPL-3.0-or-later" in info["/Generator"] and "software only" in info["/Generator"]
    assert mp.REPO_URL in info["/Creator"]
    # The GPL is only ever named as the software's license, never the document's
    for key in ("/Title", "/Subject", "/Rights", "/Source", "/Keywords"):
        assert "GPL" not in info[key]

    raw = r.trailer["/Root"]["/Metadata"].get_object().get_data()
    root = ET.fromstring(raw.split(b"?>", 1)[1].rsplit(b"<?xpacket", 1)[0])   # well-formed XML
    ns = {"dc": "http://purl.org/dc/elements/1.1/",
          "xmpRights": "http://ns.adobe.com/xap/1.0/rights/",
          "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#"}
    rights = root.find(".//dc:rights/rdf:Alt/rdf:li", ns).text
    assert rights == mp.META_RIGHTS
    assert root.find(".//xmpRights:Marked", ns).text == "True"
    assert root.find(".//xmpRights:Owner/rdf:Bag/rdf:li", ns).text == "Wizards of the Coast LLC"
    assert root.find(".//xmpRights:WebStatement", ns).text == mp.FAN_CONTENT_POLICY
    assert root.find(".//dc:source", ns).text == "https://scryfall.com"
    assert not out.with_suffix(".pdf.tmp").exists()


def test_xmp_stream_is_tagged(tmp_path):
    from pypdf import PdfReader
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring\n")
    out = tmp_path / "d.pdf"
    mp.main([str(deck), "-o", str(out), "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    md = PdfReader(str(out)).trailer["/Root"]["/Metadata"].get_object()
    assert md["/Type"] == "/Metadata" and md["/Subtype"] == "/XML"
    r = subprocess.run(["pdfinfo", str(out)], capture_output=True, text=True)
    assert "Unknown Metadata" not in r.stderr


# ---------------------------------------------------------------- adventures, fuzzy

def test_adventure_and_split_match_on_either_half(tmp_path):
    sf = mp.Scryfall(tmp_path, session=FakeSession(), sleep=lambda _: None)
    found, missing = sf.resolve([mp.Entry("Brazen Borrower"), mp.Entry("Bonecrusher Giant"),
                                 mp.Entry("Fire"), mp.Entry("Fire // Ice")])
    assert not missing and len(found) == 4
    assert mp.face_images(found[0], "png", backs=True) == [found[0]["image_uris"]["png"]]   # one image


def test_fuzzy_corrects_typos_and_says_so(tmp_path, capsys):
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Rnig\n1 Zzzz Not A Card\n")
    s = FakeSession()
    rc = mp.main([str(deck), "-o", str(tmp_path / "d.pdf"), "--cache-dir", str(tmp_path / "c")],
                 session=s, sleep=lambda _: None)
    err = capsys.readouterr().err
    assert "corrected (line 1): 'Sol Rnig' -> Sol Ring" in err
    assert "not found (line 2): Zzzz Not A Card" in err
    assert rc == 1 and len(s.named) == 2


def test_fuzzy_never_guesses_a_pinned_printing(tmp_path):
    s = FakeSession()
    sf = mp.Scryfall(tmp_path, session=s, sleep=lambda _: None)
    assert sf.fuzzy(mp.Entry("Sol Ring", set="c21", collector_number="999")) is None
    assert sf.fuzzy(mp.Entry("Sol Ring", scryfall_id="00000000-0000-0000-0000-000000000000")) is None
    assert s.named == []


def test_no_fuzzy_flag(tmp_path, capsys):
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Rnig\n1 Sol Ring\n")
    s = FakeSession()
    rc = mp.main([str(deck), "--no-fuzzy", "-o", str(tmp_path / "d.pdf"), "--cache-dir", str(tmp_path / "c")],
                 session=s, sleep=lambda _: None)
    assert rc == 1 and s.named == [] and "not found (line 1): Sol Rnig" in capsys.readouterr().err


# ---------------------------------------------------------------- page-one notes

def _page1_text(pdf):
    return subprocess.run(["pdftotext", "-f", "1", "-l", "1", "-layout", str(pdf), "-"],
                          capture_output=True, text=True).stdout


def test_omission_notes_text():
    notes = mp.omission_notes(mp.Counter({"Forest": 12, "Snow-Covered Island": 3, "Wastes": 1}),
                              [mp.Entry("Zzzz Not A Card", 2)])
    assert notes == ["Basic lands not included (16): 12 Forest, 3 Snow-Covered Island, 1 Wastes",
                     "Not found, not printed (2): 2 Zzzz Not A Card"]
    assert mp.omission_notes(mp.Counter(), []) == []


def test_skipped_basics_are_listed_on_page_one_with_counts(tmp_path, capsys):
    from pypdf import PdfReader
    deck = tmp_path / "archidekt.csv"
    deck.write_text(ARCHIDEKT_DECK)
    out = tmp_path / "a.pdf"
    mp.main([str(deck), "-o", str(out), "--skip-basics", "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    want = "Basic lands not included (16): 12 Forest, 3 Snow-Covered Island, 1 Wastes"
    assert want in capsys.readouterr().out
    assert want in " ".join(_page1_text(out).split())
    assert PdfReader(str(out)).metadata["/NotIncluded"] == want


def test_basics_caught_by_type_line_are_counted_too(tmp_path):
    deck = tmp_path / "d.csv"
    deck.write_text(f"Quantity,Name,Scryfall ID\n10,Wald,{_uuid('fdn', '280')}\n1,Sol Ring,\n")
    out = tmp_path / "d.pdf"
    mp.main([str(deck), "-o", str(out), "--skip-basics", "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    assert "Basic lands not included (10): 10 Forest" in " ".join(_page1_text(out).split())


def test_letter_merges_notes_onto_one_line_and_a4_stacks_them(tmp_path):
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring\n7 Forest\n2 Island\n1 Zzzz Not A Card\n")
    for page, merged in (("letter", True), ("a4", False)):
        out = tmp_path / f"{page}.pdf"
        mp.main([str(deck), "-o", str(out), "--skip-basics", "--page", page,
                 "--cache-dir", str(tmp_path / "c")], session=FakeSession(), sleep=lambda _: None)
        lines = [l for l in _page1_text(out).splitlines() if "not included" in l or "Not found" in l]
        text = " ".join(" ".join(lines).split())
        assert "Basic lands not included (9): 7 Forest, 2 Island" in text
        assert "Not found, not printed (1): 1 Zzzz Not A Card" in text
        assert (len(lines) == 1) == merged


def test_no_notes_when_nothing_left_out(tmp_path):
    from pypdf import PdfReader
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring\n")
    out = tmp_path / "d.pdf"
    mp.main([str(deck), "-o", str(out), "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    assert "not included" not in _page1_text(out)
    assert PdfReader(str(out)).metadata["/NotIncluded"] == "Nothing left out."


def test_long_note_is_cut_with_pointer_to_properties(tmp_path):
    from pypdf import PdfReader
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring\n" + "".join(f"1 Zzzz Missing Card Number {i}\n" for i in range(40)))
    out = tmp_path / "d.pdf"
    mp.main([str(deck), "-o", str(out), "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    assert "full list in PDF properties" in _page1_text(out)
    assert "Zzzz Missing Card Number 39" in PdfReader(str(out)).metadata["/NotIncluded"]


def test_images_stored_binary_not_ascii85(tmp_path):
    from pypdf import PdfReader
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring\n")
    out = tmp_path / "d.pdf"
    mp.main([str(deck), "-o", str(out), "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    for xo in PdfReader(str(out)).pages[0]["/Resources"]["/XObject"].values():
        filters = xo.get_object().get("/Filter")
        filters = [filters] if isinstance(filters, str) else list(filters or [])
        assert "/ASCII85Decode" not in filters


# ---------------------------------------------------------------- Archidekt full export

FULL_EXPORT = Path(__file__).with_name("archidekt-full-export.csv")


def test_archidekt_full_export_header_is_repaired():
    """Real rows from an Archidekt export with every column enabled. Its header
    reads "Edition dateCategory" (missing comma) and has a second "Collector
    Number" column holding ownership; card text with commas spills extra fields."""
    rows = mp.parse_csv(FULL_EXPORT.read_text(encoding="utf-8-sig"))
    tower, familiar, liege, maybe = rows
    assert tower.name == "Command Tower"
    assert tower.scryfall_id == "1ac6cb62-45da-4e9a-84c6-09e6eacf0664"
    assert (tower.set, tower.collector_number) == ("frc", "22")    # not the price, not "not owned"
    assert tower.categories == ("Land",)
    assert familiar.categories[0] == "Sideboard"
    assert liege.scryfall_id == "41a21a0c-fe3d-456b-a905-8d962c0b1e3c"   # despite 22 fields
    assert "Maybeboard" in maybe.categories


def test_sideboard_and_maybeboard_dropped_by_default(tmp_path, capsys):
    deck = tmp_path / "d.csv"
    deck.write_text(FULL_EXPORT.read_text(encoding="utf-8-sig"))
    rc = mp.main([str(deck), "--dry-run", "--cache-dir", str(tmp_path / "c")],
                 session=FakeSession(), sleep=lambda _: None)
    out = capsys.readouterr().out
    assert "Skipping 2 line(s) in: maybeboard, sideboard" in out


# ---------------------------------------------------------------- Archidekt text export

ARCHIDEKT_TEXT = """Commander
1 Iroas, God of Victory [Commander{top}]

Anthem
1 Balefire Liege [Anthem]

Draw
1 Court of Grace [Draw]

Haymaker
1 Martial Coup [Haymaker,Removal]

Land
10 Mountain [Land]

Maybeboard
1 Sol Ring [Maybeboard]
"""


def test_archidekt_text_export_tags_and_headings():
    rows = mp.parse_text(ARCHIDEKT_TEXT)
    got = [(e.qty, e.name, e.set, e.categories) for e in rows]
    assert got == [
        (1, "Iroas, God of Victory", None, ("Commander",)),       # {top} stripped
        (1, "Balefire Liege", None, ("Anthem",)),                 # "Anthem" heading is not a card
        (1, "Court of Grace", None, ("Draw",)),                   # [Draw] is a tag, not a set code
        (1, "Martial Coup", None, ("Haymaker", "Removal")),
        (10, "Mountain", None, ("Land",)),
        (1, "Sol Ring", None, ("Maybeboard",)),
    ]


def test_archidekt_text_export_drops_maybeboard(tmp_path, capsys):
    deck = tmp_path / "d.txt"
    deck.write_text(ARCHIDEKT_TEXT)
    mp.main([str(deck), "--dry-run", "--skip-basics", "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    assert "Skipping 1 line(s) in: maybeboard, sideboard" in capsys.readouterr().out


def test_strength_in_numbers_precon_parses_to_100():
    deck = Path(__file__).parents[2] / "decks" / "precon-strength-in-numbers.txt"
    rows = mp.parse_decklist(deck)
    assert sum(e.qty for e in rows) == 100
    assert not any(e.set for e in rows)                            # no tag misread as a set
    assert sum(e.qty for e in rows if mp._norm(e.name) in mp.BASIC_LANDS) == 27


# ---------------------------------------------------------------- --no-ub

def _ub_entries():
    return [mp.Entry("Sol Ring", set="fin", collector_number="255"),   # pinned UB printing
            mp.Entry("Sol Ring", set="cmm", collector_number="400"),   # pinned non-UB: must not move
            mp.Entry("Spider-Punk"),                                   # default printing is UB
            mp.Entry("The One Ring"),                                  # UB-only card
            mp.Entry("Command Tower")]


def test_avoid_ub_swaps_only_ub_printings(tmp_path):
    s = FakeSession()
    sf = mp.Scryfall(tmp_path, session=s, sleep=lambda _: None)
    found, _ = sf.resolve(_ub_entries())
    swaps, ub_only = sf.avoid_ub(list({c["id"]: c for c in found.values()}.values()))
    by_old = {(found[i]["set"], found[i]["collector_number"]): swaps.get(found[i]["id"]) for i in found}
    assert (by_old[("fin", "255")]["set"], by_old[("fin", "255")]["collector_number"]) == ("c21", "263")
    assert by_old[("spm", "92")]["set"] == "om1"
    assert by_old[("cmm", "400")] is None and by_old[("cmm", "1032")] is None
    assert [c["name"] for c in ub_only] == ["The One Ring"]
    # step 1 asks for every print incl. other languages; step 2 only for the cards that were UB
    first, second = s.searches
    assert first["unique"] == "prints" and first["include_multilingual"] == "true"
    assert second["q"].count("oracleid:") == 3


def test_avoid_ub_batches_and_follows_pages(tmp_path):
    s = FakeSession()
    sf = mp.Scryfall(tmp_path, session=s, sleep=lambda _: None)
    cards = [dict(DB[0], id=f"x{i}", oracle_id=f"{i:08d}-0000-0000-0000-000000000000") for i in range(20)]
    cards.append(next(c for c in DB if c["set"] == "fin"))   # one real UB card
    swaps, ub_only = sf.avoid_ub(cards)
    assert [p["q"].count("oracleid:") for p in s.searches] == [15, 6, 1]   # 21 IDs -> 15 + 6, then 1 flagged
    assert len(swaps) == 1 and not ub_only


def test_avoid_ub_no_ub_cards_means_one_query(tmp_path):
    s = FakeSession()
    sf = mp.Scryfall(tmp_path, session=s, sleep=lambda _: None)
    swaps, ub_only = sf.avoid_ub([DB[0], DB[2]])   # 404 from the is:ub search
    assert swaps == {} and ub_only == [] and len(s.searches) == 1


def test_avoid_ub_reversible_card_oracle_on_faces():
    card = {"id": "r", "card_faces": [{"oracle_id": "abc"}, {"oracle_id": "abc"}]}
    assert mp.oracle_id(card) == "abc"


def test_no_ub_flag_end_to_end(tmp_path, capsys):
    deck = tmp_path / "ub.txt"
    deck.write_text("1 Sol Ring (FIN) 255\n1 Spider-Punk\n1 The One Ring\n1 Command Tower\n")
    rc = mp.main([str(deck), "--no-ub", "--dry-run", "--cache-dir", str(tmp_path / "c")],
                 session=FakeSession(), sleep=lambda _: None)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Sol Ring (C21 263)" in out and "Spider-Punk (OM1 92)" in out
    assert "The One Ring (LTR 246)" in out and "only printed as Universes Beyond, kept: The One Ring" in out
    assert "non-UB art: Sol Ring (FIN 255) -> C21 263" in out


def test_without_no_ub_nothing_is_searched(tmp_path, capsys):
    deck = tmp_path / "ub.txt"
    deck.write_text("1 Sol Ring (FIN) 255\n")
    s = FakeSession()
    mp.main([str(deck), "--dry-run", "--cache-dir", str(tmp_path / "c")], session=s, sleep=lambda _: None)
    assert "Sol Ring (FIN 255)" in capsys.readouterr().out and s.searches == []


# ---------------------------------------------------------------- --no-art (text-only cards)

def _pdf_text(path):
    return subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True).stdout


PLANESWALKER_DFC = {
    "object": "card", "id": _uuid("mh3", "242"), "name": "Tamiyo, Inquisitive Student // Tamiyo, Seasoned Scholar",
    "set": "mh3", "collector_number": "242", "layout": "transform",
    "card_faces": [
        {"name": "Tamiyo, Inquisitive Student", "mana_cost": "{U}",
         "type_line": "Legendary Creature — Moonfolk Wizard", "oracle_text": "Flying",
         "power": "0", "toughness": "3", "image_uris": {"png": "https://x/a.png"}},
        {"name": "Tamiyo, Seasoned Scholar", "mana_cost": "",
         "type_line": "Legendary Planeswalker — Tamiyo",
         "oracle_text": "−3: Return target instant or sorcery card from your graveyard to your hand.",
         "loyalty": "2", "image_uris": {"png": "https://x/b.png"}}]}
SPLIT = {"object": "card", "id": _uuid("mh2", "290"), "name": "Fire // Ice", "set": "mh2",
         "collector_number": "290", "image_uris": {"png": "https://x/c.png"},
         "card_faces": [
             {"name": "Fire", "mana_cost": "{1}{R}", "type_line": "Instant",
              "oracle_text": "Fire deals 2 damage divided as you choose among one or two targets."},
             {"name": "Ice", "mana_cost": "{1}{U}", "type_line": "Instant",
              "oracle_text": "Tap target permanent.\nDraw a card."}]}


def test_text_cards_split_follows_face_images():
    dfc = mp.text_cards(PLANESWALKER_DFC, backs=True)
    assert [len(t.faces) for t in dfc] == [1, 1]                       # one card per face
    assert [t.side for t in dfc] == ["front face", "back face"]
    assert len(mp.text_cards(PLANESWALKER_DFC, backs=False)) == 1
    (split,) = mp.text_cards(SPLIT, backs=True)
    assert [f["name"] for f in split.faces] == ["Fire", "Ice"]          # both halves on one card
    assert split.set == "MH2" and split.collector_number == "290"
    sol = next(c for c in DB if c["name"] == "Sol Ring")
    (one,) = mp.text_cards(sol, backs=True)
    assert one.faces == [sol]
    brazen = next(c for c in DB if c["name"].startswith("Brazen"))     # faces with names only
    assert mp.text_cards(brazen, backs=True)[0].faces == [brazen]


def test_pdf_text_swaps_characters_the_builtin_fonts_lack():
    assert mp.pdf_text("−3: Draw. — Lim-Dûl") == "-3: Draw. — Lim-Dûl"
    assert mp.pdf_text("あ") == "?"


def test_text_card_fits_a_wall_of_text(tmp_path):
    wall = {"name": "Wall", "mana_cost": "{1}{B}", "type_line": "Enchantment — Aura",
            "oracle_text": "\n".join(["Enchanted creature gets +1/+1 and doesn't untap during "
                                      "its controller's untap step."] * 9),
            "set": "ice", "collector_number": "118"}
    out = tmp_path / "w.pdf"
    mp.render_pdf(mp.text_cards(wall, True), out, mp.Layout(), art=False)
    assert _pdf_text(out).count("untap step") == 9                     # shrunk, not cut


def test_no_art_end_to_end(tmp_path, capsys):
    from pypdf import PdfReader
    deck = tmp_path / "d.txt"
    deck.write_text("2 Sol Ring\n1 Delver of Secrets\n")
    out = tmp_path / "d.pdf"
    s = FakeSession()
    rc = mp.main([str(deck), "-o", str(out), "--no-art", "--cache-dir", str(tmp_path / "c")],
                 session=s, sleep=lambda _: None)
    assert rc == 0
    assert not [u for u in s.gets if "cards.scryfall.io" in u]          # no image downloads
    assert not list((tmp_path / "c").iterdir())
    assert "4 text-only cards" in capsys.readouterr().out               # 2 Sol Ring + Delver front/back
    r = PdfReader(str(out))
    assert all(not p["/Resources"].get("/XObject") for p in r.pages)    # nothing but text and lines
    txt = _pdf_text(out)
    assert "Sol Ring" in txt and "Delver of Secrets" in txt and "Insectile Aberration" in txt
    assert "back face" in txt and "Card images" not in txt
    info = r.metadata
    assert info["/Rights"] == mp.META_RIGHTS_NO_ART and "images" not in info["/Rights"]
    assert "text only" in info["/Subject"] and "Card images" not in info["/Source"]
    assert "GPL" not in info["/Rights"] + info["/Subject"] + info["/Source"]


def test_no_art_makes_no_ub_a_no_op(tmp_path, capsys):
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring (FIN) 255\n")
    s = FakeSession()
    rc = mp.main([str(deck), "-o", str(tmp_path / "d.pdf"), "--no-art", "--no-ub",
                  "--cache-dir", str(tmp_path / "c")], session=s, sleep=lambda _: None)
    assert rc == 0 and s.searches == []
    assert "--no-ub skipped" in capsys.readouterr().out


# ---------------------------------------------------------------- JPEG images, QR card

def _xobject_filters(pdf):
    from pypdf import PdfReader
    out = []
    for page in PdfReader(str(pdf)).pages:
        for xo in (page["/Resources"].get("/XObject") or {}).values():
            f = xo.get_object().get("/Filter")
            out += [f] if isinstance(f, str) else list(f or [])
    return out


def _links(pdf, page):
    from pypdf import PdfReader
    annots = PdfReader(str(pdf)).pages[page].get("/Annots") or []
    return [a.get_object()["/A"]["/URI"] for a in annots if "/A" in a.get_object()]


def test_card_images_embed_as_jpeg_by_default_and_png_with_lossless(tmp_path, capsys):
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring\n1 Command Tower\n")
    jpg, png = tmp_path / "j.pdf", tmp_path / "p.pdf"
    for out, extra in ((jpg, []), (png, ["--lossless"])):
        assert mp.main([str(deck), "-o", str(out), "--cache-dir", str(tmp_path / "c"), *extra],
                       session=FakeSession(), sleep=lambda _: None) == 0
    assert "/DCTDecode" in _xobject_filters(jpg) and "/DCTDecode" not in _xobject_filters(png)
    assert " MB." in capsys.readouterr().out


def test_jpeg_flattens_corners_onto_the_corner_fill(tmp_path):
    from PIL import Image
    src = tmp_path / "a.png"
    src.write_bytes(_png((200, 30, 30, 255)))
    black = Image.open(mp.print_image(src, 90, "#000000"))
    white = Image.open(mp.print_image(src, 90, None))
    assert black.mode == "RGB" and black.size == (745, 1040)            # full resolution kept
    assert max(black.getpixel((0, 0))) < 20 and min(white.getpixel((0, 0))) > 235
    assert abs(black.getpixel((372, 520))[0] - 200) < 8                 # card itself unchanged
    assert mp.print_image(src, None, "#000000") == src                  # lossless: the PNG itself
    jpg = tmp_path / "b.jpg"
    jpg.write_bytes(b"x")
    assert mp.print_image(jpg, 90, "#000000") == jpg                    # already JPEG: untouched


def test_qr_card_fills_a_free_slot_on_the_last_page(tmp_path):
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring\n")
    out = tmp_path / "d.pdf"
    mp.main([str(deck), "-o", str(out), "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    assert _pages(out) == 1 and _links(out, 0) == [mp.REPO_URL]
    assert "CSB-SJU-Magic-the-Gathering" in _pdf_text(out)


def test_qr_card_gets_its_own_page_when_the_last_page_is_full(tmp_path):
    deck = tmp_path / "d.txt"
    deck.write_text("9 Sol Ring\n")
    out = tmp_path / "d.pdf"
    mp.main([str(deck), "-o", str(out), "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    assert _pages(out) == 2 and _links(out, 0) == [] and _links(out, 1) == [mp.REPO_URL]
    assert "2/2" in _pdf_text(out)


def test_no_qr_flag(tmp_path):
    deck = tmp_path / "d.txt"
    deck.write_text("9 Sol Ring\n")
    out = tmp_path / "d.pdf"
    mp.main([str(deck), "-o", str(out), "--no-qr", "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    assert _pages(out) == 1 and _links(out, 0) == []


def test_qr_card_in_text_only_pdf_is_vector(tmp_path):
    deck = tmp_path / "d.txt"
    deck.write_text("1 Sol Ring\n")
    out = tmp_path / "d.pdf"
    mp.main([str(deck), "-o", str(out), "--no-art", "--cache-dir", str(tmp_path / "c")],
            session=FakeSession(), sleep=lambda _: None)
    assert _links(out, 0) == [mp.REPO_URL] and _xobject_filters(out) == []


def test_quality_must_be_1_to_100(tmp_path):
    with pytest.raises(SystemExit):
        mp.build_parser().parse_args(["d.txt", "--quality", "0"])


# ---------------------------------------------------------------- --no-art styling

def test_compact_cost():
    assert mp.compact_cost("{1}{G}{U}") == "1GU"
    assert mp.compact_cost("{3}{G/U}{G/U}") == "3{G/U}{G/U}"          # hybrid keeps its braces
    assert mp.compact_cost("{10}{R}") == "{10}R"
    assert mp.compact_cost("") == ""


def test_rules_runs_styles():
    runs, hang = mp.rules_runs("+2: Create a Food token. (It's an artifact.)")
    assert runs[0] == ("+2: ", "b") and hang == "+2: " and runs[-1] == ("(It's an artifact.)", "rem")
    runs, hang = mp.rules_runs("Landfall — Whenever a land you control enters, draw a card.")
    assert runs[0] == ("Landfall", "i") and hang == ""
    assert mp.rules_runs("Choose one —")[0] == [("Choose one —", "r")]      # not an ability word
    assert mp.rules_runs("• Destroy target creature.")[1] == "• "
    assert mp.rules_runs("+ {1} — Copy target spell.")[1] == "+ "
    assert mp.rules_runs("-X: Destroy target creature.")[0][0] == ("-X: ", "b")


def test_wrap_runs_hangs_continuation_lines():
    runs, _ = mp.rules_runs("• " + "word " * 40)
    lines = mp.wrap_runs(runs, 9, 150, 8)
    assert len(lines) > 3 and "".join(w for ln in lines for w, _ in ln).split() == ("• " + "word " * 40).split()


def test_short_text_grows_and_long_text_shrinks():
    short = mp._face_lines({"name": "Sol Ring", "type_line": "Artifact", "oracle_text": "{T}: Add {C}{C}."},
                           150, mp.SCALE_MAX)
    assert short[-1][2][1] > 12                                         # body text well above 8.5 pt
