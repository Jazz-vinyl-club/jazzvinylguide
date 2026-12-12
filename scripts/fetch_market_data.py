#!/usr/bin/env python3
"""
Jazz Vinyl Guide — Discogs Market Data Fetcher

Pulls, per pressing linked in a guide's tier table:
  - num_for_sale + lowest_price for the release OVERALL, via
    /marketplace/stats/{release_id}?curr_abbr=... (the endpoint explicitly
    documented as returning currency-scoped "marketplace data" -- earlier,
    this script pulled these two fields from /releases/{id} instead, passing
    the same curr_abbr param; a live run requesting USD came back with a
    number that matched the AUD-converted price instead, meaning curr_abbr's
    effect on that particular field of that particular endpoint wasn't
    reliable in practice, whatever the docs imply. Switched to the endpoint
    whose sole purpose is currency-scoped marketplace stats, and this script
    now also verifies the currency actually returned matches what was asked
    for, logging a loud warning if it ever doesn't rather than silently
    mislabeling again.)
  - suggested_price PER CONDITION (Mint, NM, VG+, VG, Good), via
    /marketplace/price_suggestions/{release_id}. This endpoint ignores
    curr_abbr and always answers in the token owner's own Discogs currency
    (AUD in practice), so the values are converted to the requested currency
    here, using the daily reference rate from frankfurter.dev (ECB data).

Safeguards: a release that fails keeps its previous entry, and if too many
fail (an expired token, a Discogs outage) the script exits with an error and
leaves market_data.json untouched, so a bad run can never blank the site.

IMPORTANT, corrected after v1 shipped bad data: Discogs' marketplace/stats
endpoint does NOT support a per-condition filter. v1 of this script passed a
`condition` query param to /marketplace/stats/{id} believing it would return
for_sale/lowest_price scoped to that condition -- it does not. That parameter
belongs to a completely different endpoint (creating a marketplace listing),
and the stats endpoint silently ignored it, returning the same release-wide
numbers on every call regardless of which condition was requested. The result
was 5 near-identical calls per release for nothing, and a widget showing a
distinct "for sale" count under every dot that was actually just the same
release-wide number, duplicated -- implying a precision the API can't back up.

The only thing Discogs actually varies by condition is price_suggestions.
for_sale and lowest_price only ever exist release-wide. This version reflects
that honestly: one for_sale/lowest_price pair per release, one suggested_price
per condition. Confirmed against the documented parameters for both endpoints
before rewriting this.

Median, average, and highest price remain unavailable via the API entirely
(only ever shown on the login-gated /sell/history/ page) -- unchanged from v1.

Output: a single JSON sidecar (market_data.json) at the repo root, keyed by
Discogs release_id, e.g.:

{
  "24373778": {
    "fetched_at": "2026-07-16T09:12:00Z",
    "currency": "USD",
    "suggested_currency": "USD",
    "for_sale": 6,
    "lowest_price": 215.0,
    "suggested_prices": {
      "Good (G)":             12.4,
      "Very Good (VG)":       85.1,
      "Very Good Plus (VG+)": 215.0,
      "Near Mint (NM or M-)": 260.1,
      "Mint (M)":             340.5
    }
  },
  ...
}

build.py reads this sidecar at render time to draw the market widget. This
script never touches _content/*.md and never pushes to GitHub — it only
produces market_data.json for you to review and commit like any other file.

Usage:
    python3 fetch_market_data.py --scan                     # list every release_id found in _content/, no API calls
    python3 fetch_market_data.py --all                       # fetch all releases, write market_data.json
    python3 fetch_market_data.py --release 24373778          # fetch a single release (debugging)
    python3 fetch_market_data.py --all --currency AUD
    python3 fetch_market_data.py --all --dry-run             # fetch but don't write the file, just print
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone

DISCOGS_TOKEN = os.environ.get("DISCOGS_TOKEN", "")
CONTENT_DIR = "_content"
OUTPUT_FILE = "market_data.json"

USER_AGENT = "JazzVinylGuideBot/1.0 +https://jazzvinylguide.com"

# Discogs' 5 collector-relevant conditions, in low-to-high order (matches the
# dot ladder in the tier-table widget). "Fair" and "Poor" are excluded --
# collector-grade guides don't quote prices at that grade, and Gemini/audit
# conventions never reference them either. This order only ever applies to
# suggested_prices now -- for_sale/lowest_price are release-wide, not per
# condition, per the correction above.
CONDITIONS = [
    "Good (G)",
    "Very Good (VG)",
    "Very Good Plus (VG+)",
    "Near Mint (NM or M-)",
    "Mint (M)",
]

# Discogs rate limit: 60 req/min authenticated. We stay under that with a
# fixed delay rather than trying to track a rolling window — simpler, and
# the wall-clock cost is the same either way for a batch job like this.
REQUEST_DELAY = 1.1  # seconds between requests (~54/min, safety margin)

REQUEST_TIMEOUT = 30  # seconds

# Refuse to write the file if more than this share of releases fail, or if the
# number of releases with suggested prices falls below this share of last time.
MAX_FAILED_SHARE = 0.10
MIN_PRICED_SHARE = 0.80

# Entries written before suggested_currency existed hold AUD suggested prices.
LEGACY_SUGGESTED_CURRENCY = "AUD"

RATES_URL = "https://api.frankfurter.dev/v1/latest"
_rates = {}

RELEASE_LINK_RE = re.compile(r"discogs\.com/release/(\d+)")


def discogs_get(path, params=None):
    """GET against api.discogs.com with the personal access token. Returns
    parsed JSON, or None on a 404."""
    url = f"https://api.discogs.com{path}"
    if params:
        query = "&".join(f"{k}={urllib.request.quote(str(v))}" for k, v in params.items())
        url = f"{url}?{query}"

    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Authorization": f"Discogs token={DISCOGS_TOKEN}",
    })

    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 429:
            print("        429 rate limited — waiting 60s...")
            time.sleep(60)
            return discogs_get(path, params)
        body = e.read().decode(errors="replace")
        raise Exception(f"Discogs HTTP {e.code} for {url}: {body[:200]}")


def get_rate(source, target):
    """Exchange rate from source to target currency, looked up once per run.
    Stops the whole run if no rate is available: keeping last week's file is
    better than mixing currencies or mislabelling them."""
    if source == target:
        return 1.0
    if (source, target) not in _rates:
        try:
            req = urllib.request.Request(f"{RATES_URL}?base={source}&symbols={target}",
                                         headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
                rate = float(json.loads(r.read())["rates"][target])
            if rate <= 0:
                raise ValueError(f"unusable rate {rate}")
        except Exception as e:
            sys.exit(f"ERROR: no {source} to {target} exchange rate ({e}). {OUTPUT_FILE} left unchanged.")
        _rates[(source, target)] = rate
        print(f"\n        Exchange rate: 1 {source} = {rate} {target}")
    return _rates[(source, target)]


def convert_prices(prices, source, target):
    rate = get_rate(source, target)
    return {c: round(p * rate, 2) if p else None for c, p in prices.items()}


def load_previous(currency):
    """Last run's data, with suggested prices in the requested currency.
    Entries whose main currency differs are dropped, not relabelled."""
    if not os.path.exists(OUTPUT_FILE):
        return {}
    with open(OUTPUT_FILE) as f:
        previous = json.load(f)
    kept = {}
    for release_id, entry in previous.items():
        if entry.get("currency") != currency:
            continue
        source = entry.get("suggested_currency", LEGACY_SUGGESTED_CURRENCY)
        kept[release_id] = {
            **entry,
            "suggested_prices": convert_prices(entry.get("suggested_prices", {}), source, currency),
            "suggested_currency": currency,
        }
    return kept


def count_priced(data):
    return sum(1 for entry in data.values() if any(entry.get("suggested_prices", {}).values()))


def scan_release_ids():
    """Pull every Discogs release_id referenced in _content/*.md tier tables.
    Returns a dict of release_id -> list of slugs, for traceability, since one
    release can legitimately appear in more than one guide's table (rare, but
    happens with box sets covering two albums)."""
    if not os.path.isdir(CONTENT_DIR):
        print(f"ERROR: {CONTENT_DIR}/ not found. Run this from the repo root.")
        sys.exit(1)

    found = {}
    for filename in sorted(os.listdir(CONTENT_DIR)):
        if not filename.endswith(".md"):
            continue
        slug = filename.replace("_vinyl_guide.md", "").replace(".md", "")
        with open(os.path.join(CONTENT_DIR, filename)) as f:
            text = f.read()
        for match in RELEASE_LINK_RE.finditer(text):
            release_id = match.group(1)
            found.setdefault(release_id, []).append(slug)

    return found


def fetch_release_market_data(release_id, currency="USD"):
    """One release -> release-wide for_sale + lowest_price (via
    /marketplace/stats, which is explicitly documented as currency-scoped
    "marketplace data" -- unlike /releases/{id}, a general database resource
    where curr_abbr's effect on this particular field turned out to be
    unreliable in practice: a live run requesting USD returned a number that
    matched the AUD-converted price, not the USD one) plus per-condition
    suggested_price. Returns None if the release doesn't resolve at all."""

    stats = discogs_get(f"/marketplace/stats/{release_id}", params={"curr_abbr": currency})
    time.sleep(REQUEST_DELAY)

    if stats is None:
        # No stats (e.g. zero listings ever) isn't necessarily a dead link --
        # confirm the release itself still exists before flagging it stale.
        base = discogs_get(f"/releases/{release_id}")
        time.sleep(REQUEST_DELAY)
        if base is None:
            return None
        for_sale, lowest_price, actual_currency = 0, None, currency
    else:
        for_sale = stats.get("num_for_sale") or 0
        lowest = stats.get("lowest_price")
        if isinstance(lowest, dict):
            lowest_price = lowest.get("value")
            actual_currency = lowest.get("currency", currency)
        else:
            lowest_price = lowest
            actual_currency = currency

    if actual_currency != currency:
        print(f"\n        WARNING: requested {currency} but Discogs returned {actual_currency} "
              f"for release {release_id} -- stored value is in {actual_currency}, not {currency}.")

    suggested_prices = {c: None for c in CONDITIONS}
    suggestions = discogs_get(f"/marketplace/price_suggestions/{release_id}")
    time.sleep(REQUEST_DELAY)
    if suggestions:
        for condition in CONDITIONS:
            entry = suggestions.get(condition)
            if entry:
                sugg_currency = entry.get("currency")
                if not sugg_currency:
                    raise Exception(f"price_suggestions for {release_id} has no currency")
                suggested_prices.update(convert_prices(
                    {condition: entry.get("value")}, sugg_currency, currency))

    return {
        "for_sale": for_sale,
        "lowest_price": lowest_price,
        "currency": actual_currency,
        "suggested_currency": currency,
        "suggested_prices": suggested_prices,
    }


def main():
    parser = argparse.ArgumentParser(description="Fetch Discogs market data for all linked pressings")
    parser.add_argument("--scan", action="store_true", help="List release_ids found in _content/, no API calls")
    parser.add_argument("--all", action="store_true", help="Fetch market data for every release_id found")
    parser.add_argument("--release", help="Fetch a single release_id (debugging)")
    parser.add_argument("--currency", default="USD", help="Currency for prices (default USD)")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and print, but don't write market_data.json")
    args = parser.parse_args()

    if args.scan:
        found = scan_release_ids()
        print(f"Found {len(found)} unique release_ids across _content/:")
        for release_id, slugs in sorted(found.items(), key=lambda kv: kv[1]):
            print(f"  {release_id:>10}  <- {', '.join(slugs)}")
        est_calls = len(found) * 2  # 1 release lookup (incl. for_sale/lowest_price) + 1 suggestions
        est_minutes = (est_calls * REQUEST_DELAY) / 60
        print(f"\nEstimated API calls for --all: {est_calls} (~{est_minutes:.0f} min at {REQUEST_DELAY}s/call)")
        return

    if not DISCOGS_TOKEN:
        print("ERROR: Set DISCOGS_TOKEN environment variable (Discogs Settings -> Developers -> Generate new token)")
        sys.exit(1)

    if args.release:
        print(f"Fetching {args.release}...")
        data = fetch_release_market_data(args.release, currency=args.currency)
        if data is None:
            print("  release_id not found on Discogs")
            return
        print(json.dumps(data, indent=2))
        return

    if args.all:
        found = scan_release_ids()
        print(f"Fetching market data for {len(found)} releases (currency={args.currency})...")
        previous = load_previous(args.currency)
        result = {}
        stale = []
        failed = []

        for i, (release_id, slugs) in enumerate(sorted(found.items()), 1):
            print(f"  [{i}/{len(found)}] {release_id} ({', '.join(slugs)})...", end=" ")
            try:
                data = fetch_release_market_data(release_id, currency=args.currency)
            except Exception as e:
                print(f"ERROR: {e}")
                failed.append(release_id)
                if release_id in previous:
                    result[release_id] = previous[release_id]
                continue

            if data is None:
                print("NOT FOUND — link may be stale, flagging for manual check")
                stale.append({"release_id": release_id, "guides": slugs})
                continue

            print(f"{data['for_sale']} for sale overall, from {data['currency']} {data['lowest_price']}")

            result[release_id] = {
                "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                **data,
            }

        print(f"\nDone: {len(found) - len(failed) - len(stale)} releases fetched, "
              f"{len(stale)} stale/not-found, {len(failed)} failed")

        if stale:
            print("\nStale release links (recommend a manual audit pass, not auto-removal):")
            for s in stale:
                print(f"  {s['release_id']} <- {', '.join(s['guides'])}")

        problems = []
        if not result:
            problems.append("no market data was collected")
        if len(failed) + len(stale) > MAX_FAILED_SHARE * len(found):
            problems.append(f"{len(failed)} failed and {len(stale)} not found, out of {len(found)} releases")
        if count_priced(result) < MIN_PRICED_SHARE * count_priced(previous):
            problems.append(f"only {count_priced(result)} releases have suggested prices, "
                            f"down from {count_priced(previous)}")
        if problems:
            sys.exit(f"\nERROR: {'; '.join(problems)}. {OUTPUT_FILE} left unchanged.")

        if args.dry_run:
            print("\n--dry-run set: not writing market_data.json. Sample output:")
            sample_key = next(iter(result), None)
            if sample_key:
                print(json.dumps({sample_key: result[sample_key]}, indent=2))
            return

        tmp_file = OUTPUT_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(result, f, indent=2, sort_keys=True)
        os.replace(tmp_file, OUTPUT_FILE)
        print(f"\nWritten to {OUTPUT_FILE} — review and commit like any other file.")
        return

    parser.print_help()


if __name__ == "__main__":
    main()
