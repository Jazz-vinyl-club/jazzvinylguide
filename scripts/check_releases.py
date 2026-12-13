#!/usr/bin/env python3
"""
Jazz Vinyl Guide — Discogs Release Matcher

Looks up every Discogs release linked in a guide and checks that it is the
pressing the guide says it is. The weekly price job only notices links that no
longer exist, so a link to the wrong album or the wrong pressing passes there.

Errors (exit code 1):
  - the release no longer exists on Discogs
  - the release is a different album

Warnings (exit code 0), each needing a person to look:
  - the catalogue number or year in the tier table doesn't match the release
  - the link points to a test pressing the guide doesn't mention

If Discogs rejects the token or too many lookups fail, it exits with code 2,
so an incomplete run is never mistaken for a clean one.

For each flagged table row it lists what the linked release is, and other
Discogs releases of the album with the catalogue number in the table.

It only reads. It never edits a guide.

Usage (needs DISCOGS_TOKEN, as fetch_market_data.py does):
    python3 scripts/check_releases.py                    # every guide
    python3 scripts/check_releases.py giant-steps go      # specific guides
"""

import argparse
import json
import os
import re
import sys
import time
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_market_data as discogs  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_FAILED_SHARE = 0.10
LINK_RE = re.compile(r"(?:\[([^\[\]]*)\]\()?https?://(?:www\.)?discogs\.com/release/(\d+)")
# Other titles an album is listed under on Discogs.
ALSO_TITLED = {
    "moanin": ["Art Blakey and the Jazz Messengers"],
    "the-atomic-mr-basie": ["Basie"],
    "sarah-vaughan-with-clifford-brown": ["Sarah Vaughan"],
    "ella-fitzgerald-sings-the-cole-porter-songbook": [
        "Sings the Cole Porter Song Book", "The Cole Porter Songbook"],
}
NUMBERS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7"}
STOP_WORDS = {"the", "a", "an", "and", "at", "in", "of", "on", "vol", "volume", "with"}


def words(text):
    text = unicodedata.normalize("NFKD", text.lower()).replace("’", "'").replace("'", "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return {NUMBERS.get(w, w) for w in re.findall(r"[^\W_]+", text) if w not in STOP_WORDS}


def code(text):
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def collect_links(albums):
    """One entry per release and guide. Tier table rows carry the catalogue
    number and year to compare; links elsewhere are checked for album only."""
    links = {}
    for album in albums:
        with open(os.path.join(ROOT, "_content", album["content_file"]), encoding="utf-8") as f:
            lines = f.read().splitlines()
        for number, line in enumerate(lines, 1):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            is_row = line.startswith("| **") and len(cells) >= 8
            for label, release_id in LINK_RE.findall(line):
                link = links.setdefault((release_id, album["slug"]), {
                    "id": release_id, "album": album, "line": number, "names": "", "rows": []})
                link["names"] += f" {label} {cells[1] if is_row else ''}"
                if is_row:
                    link["rows"].append({"line": number, "cat": cells[2], "year": cells[3]})
    return list(links.values())


def is_same_album(album, release, names):
    """True if the release is this album, a set containing it, or a box or
    compilation the guide names in its link or pressing column. More than half
    the title's words must match, as titles vary between editions."""
    title, release_title = words(album["title"]), words(release.get("title", ""))
    if 2 * len(title & release_title) > len(title):
        return True
    if words(album["title"].split(":")[0]) <= release_title:
        return True
    if any(release_title == words(t) for t in ALSO_TITLED.get(album["slug"], [])):
        return True
    if any(title <= words(t.get("title", "")) for t in release.get("tracklist", [])
           if t.get("type_") in ("heading", "index")):
        return True
    main_title = words(re.split(r"[:,]| [-–(]", release.get("title", ""))[0])
    return bool(main_title) and main_title <= words(names)


def catalogue_matches(cell, release):
    """None if the table gives nothing to compare."""
    wanted = [code(c) for c in re.split(r"[/,()]| or ", cell)]
    wanted = [c for c in wanted if re.search(r"\d{2}", c)]
    if not wanted:
        return None
    listed = [label.get("catno", "") for label in release.get("labels", [])]
    listed += [i.get("value", "") for i in release.get("identifiers", [])]
    listed = [code(c) for c in listed]
    listed = [c for c in listed if re.search(r"\d{2}", c)]
    return any(w in c or (len(c) > 3 and c in w) for w in wanted for c in listed)


def year_range(cell):
    """Earliest and latest year a table cell covers, or None."""
    years = []
    for year, decade in re.findall(r"\b(\d{4})(s?)", cell):
        years += [int(year), int(year) + 9] if decade else [int(year)]
    if not years:
        return None
    for short, decade in re.findall(r"[–-](\d{2})(s?)(?!\d)", cell):
        end = years[0] // 100 * 100 + int(short)
        years.append(end + 9 if decade else end)
    latest = 9999 if re.search(r"\+|onwards", cell) else max(years)
    return min(years), latest


def compare(link, release):
    """Returns (errors, warnings) for one release in one guide."""
    errors, warnings = [], []
    where = f"{link['album']['slug']} line {link['line']}, release {link['id']}"
    if release is None:
        return [f"{where}: no longer exists on Discogs"], []

    if not is_same_album(link["album"], release, link["names"]):
        return [f"{where}: is \"{release.get('title')}\", not \"{link['album']['title']}\""], []

    formats = " ".join(d for f in release.get("formats", []) for d in f.get("descriptions") or [])
    if "test pressing" in formats.lower() and "test pressing" not in link["names"].lower():
        warnings.append(f"{where}: is a test pressing")

    for row in link["rows"]:
        row_where = f"{link['album']['slug']} line {row['line']}, release {link['id']}"
        if catalogue_matches(row["cat"], release) is False:
            listed = ", ".join(sorted({l.get("catno", "") for l in release.get("labels", [])}))
            warnings.append(f"{row_where}: guide says {row['cat']}, Discogs says {listed}")
        years, released = year_range(row["year"]), release.get("year")
        if years and released and not years[0] - 1 <= released <= years[1] + 1:
            warnings.append(f"{row_where}: guide says {row['year']}, Discogs says {released}")
    return errors, warnings


def describe(release):
    """One line on what the linked release actually is."""
    labels = ", ".join(dict.fromkeys(
        f"{l.get('name', '')} {l.get('catno', '')}".strip() for l in release.get("labels", [])))
    formats = "; ".join(", ".join(
        [f"{f.get('qty', '')}x{f.get('name', '')}"] + (f.get("descriptions") or []) +
        ([f["text"]] if f.get("text") else [])) for f in release.get("formats", []))
    return f"{release.get('year') or 'no year'}, {release.get('country') or 'no country'}, {labels}, {formats}"


def notes(release):
    """Who pressed and mastered a release, plus its notes, on one line."""
    credits = [f"{c.get('entity_type_name', '')} {c.get('name', '')}" for c in release.get("companies", [])
               if re.search(r"press|master|lacquer", c.get("entity_type_name", ""), re.I)]
    credits += [f"{a.get('role', '')} {a.get('name', '')}" for a in release.get("extraartists", [])
                if re.search(r"master|lacquer", a.get("role", ""), re.I)]
    return " ".join("; ".join(dict.fromkeys(credits + [release.get("notes") or ""])).split())[:500]


def search(album, **query):
    """Vinyl releases of an album on Discogs."""
    results = discogs.discogs_get("/database/search", {
        "type": "release", "release_title": album["title"].split(":")[0],
        "format": "Vinyl", "per_page": 100, **query})
    time.sleep(discogs.REQUEST_DELAY)
    return (results or {}).get("results", [])


def suggest(album, row):
    """Releases of this album that could be the one in a table row. Those with
    the table's catalogue number and years come first, then, if there are none,
    those with only the years. The closest few include their notes."""
    years = year_range(row["year"]) or (0, 9999)
    in_years = lambda item: years[0] <= int(item.get("year") or 0) <= years[1]
    found = {}
    for number in re.split(r"[/,()]| or ", row["cat"]):
        if re.search(r"\d{2}", number):
            found.update({item["id"]: item for item in search(album, catno=number.strip())})
    close = [item for item in found.values() if in_years(item)]
    others = [item for item in found.values() if not in_years(item)]
    if not close:
        for page in (1, 2, 3):
            results = search(album, artist=album["artist"], page=page)
            close += [item for item in results if in_years(item)]
            if len(results) < 100:
                break

    lines = []
    for n, item in enumerate((close + others)[:14]):
        lines.append(f"{item['id']}: {item.get('year', 'no year')}, {item.get('country', '')}, "
                     f"{item.get('catno', '')}, {', '.join(item.get('format', []))}")
        if n < 6 and item in close:
            release = discogs.discogs_get(f"/releases/{item['id']}")
            time.sleep(discogs.REQUEST_DELAY)
            if release:
                lines[-1] = f"{item['id']}: {describe(release)} | {notes(release)}"
    return lines


def explain(links, releases, errors, warnings):
    """Details for each flagged table row, to help pick the right release."""
    flagged = " ".join(errors + warnings)
    lines = []
    for link in links:
        release = releases.get(link["id"])
        for row in link["rows"]:
            if f"line {row['line']}, release {link['id']}:" not in flagged and not any(
                    f"line {link['line']}, release {link['id']}:" in e
                    for e in errors + [w for w in warnings if w.endswith("is a test pressing")]):
                continue
            lines.append(f"- **{link['album']['slug']} line {row['line']}** ({row['cat']}, {row['year']})")
            if release:
                lines.append(f"  - {link['id']} is {describe(release)} | {notes(release)}")
            try:
                lines += [f"  - option {s}" for s in suggest(link["album"], row)]
            except Exception as e:
                lines.append(f"  - search failed: {e}")
    return lines


def report(errors, warnings, details, checked):
    lines = [f"Checked {checked} Discogs releases: {len(errors)} errors, {len(warnings)} to review."]
    for heading, items in (("Errors", errors), ("To review", warnings)):
        if items:
            lines += ["", f"### {heading}", ""] + [f"- {item}" for item in items]
    if details:
        lines += ["", "### Possible matches", ""] + details
    text = "\n".join(lines)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")


def main():
    parser = argparse.ArgumentParser(description="Check that Discogs links match their guides.")
    parser.add_argument("slugs", nargs="*", help="guides to check (default: all)")
    args = parser.parse_args()

    with open(os.path.join(ROOT, "albums.json"), encoding="utf-8") as f:
        albums = json.load(f)
    unknown = set(args.slugs) - {a["slug"] for a in albums}
    if unknown:
        sys.exit(f"ERROR: unknown guide: {', '.join(sorted(unknown))}")
    if not discogs.DISCOGS_TOKEN:
        print("ERROR: set the DISCOGS_TOKEN environment variable.")
        sys.exit(2)

    links = collect_links([a for a in albums if not args.slugs or a["slug"] in args.slugs])
    release_ids = sorted({link["id"] for link in links}, key=int)
    releases, failed = {}, []
    for release_id in release_ids:
        try:
            releases[release_id] = discogs.discogs_get(f"/releases/{release_id}")
        except Exception as e:
            print(f"Lookup failed for {release_id}: {e}")
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                print("ERROR: Discogs rejected the token, so nothing more was checked.")
                sys.exit(2)
            failed.append(release_id)
        time.sleep(discogs.REQUEST_DELAY)

    errors, warnings = [], []
    for link in links:
        if link["id"] in releases:
            found = compare(link, releases[link["id"]])
            errors += found[0]
            warnings += found[1]
    warnings += [f"release {r}: lookup failed, not checked" for r in failed]
    report(errors, warnings, explain(links, releases, errors, warnings), len(releases))

    if len(failed) > MAX_FAILED_SHARE * len(release_ids):
        print(f"ERROR: {len(failed)} of {len(release_ids)} lookups failed.")
        sys.exit(2)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
