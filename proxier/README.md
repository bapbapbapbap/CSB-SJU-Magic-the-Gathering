# mtg-proxier

Decklist in, printable PDF out. First time? Follow the [tutorial](../TUTORIAL.md). Reads a CSV or plain-text decklist, looks every card up on [Scryfall](https://scryfall.com), and lays the card images out 3×3 at real card size (63 × 88 mm) with cut marks, ready to print, cut, and sleeve in front of a basic land.

**Windows** (PowerShell or cmd, in this folder):

```
.\proxy.bat my-deck.csv
```

On first run it sets up its own Python environment and installs everything. It only needs Python itself, from [python.org](https://www.python.org/downloads/): tick "Add python.exe to PATH" in the installer.

**macOS / Linux:**

```
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python mtg_proxier.py my-deck.csv
```

That writes `my-deck.pdf` next to the list. **Print at 100% / "Actual size"**, not "Fit to page", or the cards come out small.

## Input

**CSV** with a header row. Columns are matched by name, in any order, and anything unrecognized is ignored, so exports from deckbuilders work as they are:

| What | Column names it recognizes |
|---|---|
| Card name (required) | `Name`, `Card Name`, `Card` |
| Quantity | `Quantity`, `Qty`, `Count`, `Amount` |
| Exact printing | `Scryfall ID` (best), or `Set` / `Set Code` / `Edition Code` / `Edition` + `Collector Number` |
| Category | `Category`, `Categories`, `Board` |

- **Archidekt**: in the export dialog, tick *Exclude maybeboard(s)*, choose CSV, enable at least *Quantity*, *Name* and *Scryfall ID*, and keep *Include header line* checked. The Scryfall ID pins the exact printing you picked. Exporting with every column enabled works too: Archidekt's header for that export is malformed (`Edition dateCategory`, missing a comma), and the tool repairs it. Maybeboard and Sideboard rows are dropped by default either way.
- **Moxfield**, **ManaBox**, **Deckbox**: their CSV exports work too. A set *name* in an `Edition` column (Deckbox) is ignored, and the card is looked up by name.
- No header? `qty,name[,set,collector_number]` or one name per line works too.

**Plain text** (`.txt`, or anything that isn't `.csv`/`.tsv`) in the usual decklist formats. Section headings (`Commander`, `Sideboard`, or any custom heading like `Anthem` in a list where cards have quantities) are read as categories, never as cards. **Archidekt's text export with categories** works too: trailing tags like `[Haymaker,Removal]` or `[Commander{top}]` are read as categories, so Maybeboard and Sideboard drop out just as they do from a CSV. A bracket holding only a set code, like `[C21]`, is still read as the set.

```
Commander
1 Atraxa, Praetors' Voice
1x Sol Ring
1 Command Tower (CMM) 1032
SB: 1 Swords to Plowshares
```

## Options

| Flag | Does |
|---|---|
| `--skip-basics` | Leaves out basic lands: Plains, Island, Swamp, Mountain, Forest, Wastes, and snow basics. It checks the name first, so basics are never sent to the API, then checks each card's Scryfall type line to catch anything listed under another name. Dryad Arbor and other nonbasic Forests still print. Page 1 of the PDF says which basics were left out and how many, e.g. *Basic lands not included (16): 12 Forest, 3 Snow-Covered Island, 1 Wastes*. |
| `--exclude-category NAME` | Drops rows in that Archidekt category or Moxfield board. Repeatable. Default: `Maybeboard` and `Sideboard` (neither is part of a Commander deck). `--exclude-category none` prints everything. |
| `--no-art` | Turns card art off. Instead of printing Scryfall's card images, each card is typeset in black on white from Scryfall's card data: name, mana cost, type line, rules text, and power/toughness, loyalty or defense. Nothing is downloaded but the card data, and a page takes almost no ink. Split, adventure and flip cards print with both halves on one card, divided by a dashed line. Double-faced cards print one card per face, marked *front face* / *back face* in the bottom strip (`--no-backs` still drops the back). Type size adapts to each card: short rules text grows to about 12 pt to fill the card, long text shrinks to fit rather than being cut. Rules text is styled the way printed cards set it: loyalty costs in **bold**, ability words (*Landfall* —) in italics, reminder text in grey italics so the rules themselves stand out, and a hanging indent on modes (•), Spree costs and loyalty abilities so each reads as its own block. Mana costs in the title are compact (`1GU`; hybrid stays `{G/U}`). Each card carries its set and collector number and *Playtest card - not for sale*. Mana symbols in rules text print as text: `{2}{G}`, `{T}`. `--no-ub` does nothing in this mode, since there's no art to swap. |
| `--no-backs` | Prints only the front of double-faced cards. Default is front and back as separate cards. |
| `--no-ub` | Swaps Universes Beyond printings (Final Fantasy, Spider-Man, Lord of the Rings, Secret Lair crossovers, etc.) for non-UB art, using Scryfall's `prefer:notub`. It first asks Scryfall which of the deck's printings are UB (`is:ub`) and only replaces those, so a non-UB printing you chose stays put. It also overrides UB printings pinned by Scryfall ID or set + number, since Archidekt exports pin every card. Cards that were only ever printed as UB (The One Ring, for one) keep their UB art and are listed in the output (`only printed as Universes Beyond, kept: ...`). Each swap is printed too (`non-UB art: Sol Ring (FIN 255) -> C21 263`). Omenpaths and Universes Within versions count as non-UB, so a Spider-Man card comes out with its in-universe Magic art. Costs about two extra API calls per 15 cards. |
| `--no-fuzzy` | Turns off typo correction. By default, a name that doesn't match exactly is retried with Scryfall's fuzzy search, and every correction is printed (`corrected (line 12): 'Swords to Plow' -> Swords to Plowshares`). It completes partial or missing words; it won't fix swapped letters so you can check it. Printings pinned by Scryfall ID or by set + collector number are never guessed. |
| `--page letter\|a4` | Paper size (default `letter`). |
| `--gap MM` | Space between cards. The default, 0, means neighbors share a cut line, so a sheet takes 4 + 4 cuts. |
| `--card-height MM` | Fine-tune if your printer scales. Width follows at 63:88. |
| `--image png\|large\|normal` | Scryfall image size. `png` (745×1040) is the sharpest. |
| `--quality 1-100` | JPEG quality for the card images inside the PDF (default `90`). Scryfall's PNGs are stored as JPEG at the same 745×1040 pixels (300 dpi at card size) with full color resolution, so rules text and mana symbols stay sharp. That cuts the PDF to roughly a third of its size, about 0.3 MB per card instead of 0.85 MB, with no visible difference on paper. `85` gets it smaller still. |
| `--lossless` | Embeds Scryfall's PNGs as they are, for about three times the file size. |
| `--no-qr` | Leaves out the QR card (below). |
| `--corner-fill black\|white\|#hex` | Color behind the rounded corners of the image. |
| `--dry-run` | Look everything up and list what would print, without downloading images or writing a PDF. |

Every PDF ends with one extra card: a QR code to this repo, with its address written under it, so whoever ends up holding the printout can find the tool, the decklists and the deck box. It takes the first empty slot on the last page. If the last page is full, it goes on a page of its own. In a PDF viewer it's also a clickable link. It's drawn as vector shapes, so it costs no ink beyond the code itself and nothing in file size.

Any card that still can't be found is listed with its line number, in the terminal and in the top margin of page 1 (*Not found, not printed (1): …*), so whoever gets the printout knows what to add. The PDF still gets made, and the exit code is 1.

**Typical Commander run:** `python mtg_proxier.py deck.csv --skip-basics`

**Same deck, no art, almost no ink:** `python mtg_proxier.py deck.csv --skip-basics --no-art`

## Being a good Scryfall citizen

Scryfall's API is free, and the tool follows their rules for using it:

- Sends a real `User-Agent` (`mtg-proxier/<version>`) and an `Accept` header, which are required.
- Looks cards up with `/cards/collection`, 75 at a time, no faster than 2 requests a second, and backs off on `429`.
- Caches images for 24 hours (in `~/.cache/mtg-proxier`), so reprinting a deck doesn't hit the network again.
- Prints card images **whole**: no cropping, stretching, recoloring, or watermarks, so the artist credit and copyright line stay on every card. The only change is the file format: the PNG is re-saved as a high-quality JPEG at full resolution to keep the PDF a sensible size (`--lossless` skips even that). To leave the art out, `--no-art` doesn't touch the images at all: it never downloads them and typesets the card from its text instead.

## Proxies, not counterfeits

These are playtest cards for personal, non-commercial play: testing a deck before you buy into it, or loaning a deck to a new player. Every page is footed *"Playtest cards. Not for sale."* Don't sell them, and don't pass them off as real cards. Card images are © Wizards of the Coast. This project is unofficial Fan Content and isn't approved or endorsed by Wizards of the Coast or by Scryfall.

## What's written into the PDF

Every PDF credits each owner for what's theirs. You can see this in any PDF viewer's document properties, and in Acrobat's copyright panel:

| Field | Says |
|---|---|
| Rights (`/Rights`, XMP `dc:rights`) | Card images, text and names are © Wizards of the Coast LLC. Unofficial Fan Content, not endorsed by Wizards. Not covered by this software's license. |
| Rights owner (XMP `xmpRights:Owner`) | Wizards of the Coast LLC, linked to their [Fan Content Policy](https://company.wizards.com/en/legal/fancontentpolicy) |
| Source (`/Source`, XMP `dc:source`) | Images and card data came from Scryfall. Not produced by, endorsed by, or affiliated with Scryfall. |
| Generator (`/Generator`, `Creator`) | Made with mtg-proxier, with a link to this repo. The GPL covers the software only, not the PDF or the cards in it. |
| Subject | Playtest cards for personal, non-commercial use. Not for sale. |
| Not included (`/NotIncluded`) | The same page-1 notes: basics left out with their counts, and cards not found. Never cut short, even when the page margin has to be. |

The GPL is never stated as the license of the PDF itself. The PDF is mostly Wizards' card art, and that was never ours to license.

With `--no-art` there are no images in the PDF at all, so the same fields drop every mention of them: Rights credits Wizards for the card text and names, Source says only card data came from Scryfall, and Subject says the cards are text only.

## License

The code is [GPL-3.0-or-later](../LICENSES/GPL-3.0-or-later.txt). You can fork it, change it, and ship it, but anything you distribute that's built on it has to be GPL too, with source available. Card images aren't part of this repo: they're downloaded at run time and stay © Wizards of the Coast.

## Testing against the live API

`tests/crash-test.txt` is a deck built to hit every case: split, adventure, transform and modal double-faced cards, basics and snow basics, Dryad Arbor, a partial name, and a card that doesn't exist. The full step-by-step procedure, with the expected output for each run, is in [`llms.txt`](../llms.txt) at the repo root. It's written so an LLM can walk anyone through it, and it reads fine for a person too.

## Tests

```
pip install pytest
pytest tests
```

The tests run against a fake Scryfall, so they need no network access.
