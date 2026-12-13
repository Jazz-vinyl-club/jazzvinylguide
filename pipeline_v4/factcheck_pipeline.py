#!/usr/bin/env python3
"""
Jazz Vinyl Guide — Automated Fact-Check Pipeline (v4)

Changes from v3:
  - HIGH-RISK fixes now require a literal supporting quote, not just a URL.
    v3 correctly required a search before applying a high-risk change, but
    testing showed a real failure mode still slipped through: the model
    would find an article that was topically about the right general
    product family (e.g. "Classic Records Kind of Blue reissues"), which
    actually discussed THREE different specific products somewhat
    interchangeably (a 180g double LP, a 200g version, and a 4x45rpm
    single-sided box) — and it would synthesize/infer a detail about one
    specific product from a sentence that was ambiguous about which
    product it referred to, then label the result "verified." That's a
    specificity failure, not a search failure: a citation existed, but it
    didn't unambiguously support the exact claim being changed.

    The fix: every HIGH-RISK APPLIED fix must now include, in the fix
    summary, a short (<=15 words) literal quote from the source, AND that
    quote must specifically name/match the same product, pressing, person,
    or event as the claim being changed — not just be from an article that
    discusses the general topic. If the model cannot find one specific
    sentence that does this, it must run at least one more, more targeted
    search (e.g. narrowing to the exact catalog number or exact product
    name) before giving up. If it still can't find an unambiguous matching
    sentence, the fix must be REJECTED or marked UNRESOLVED — never
    applied on the strength of a same-family-but-not-quite-matching source.
    This makes "verified" mean "one specific sentence says this exact
    thing about this exact product," not "an article about this general
    topic exists and I inferred the rest."

(All v2/v3 changes retained: Claude has web_search and must use it for
high-risk claims; tier reassignment vs. tier ordering are distinct risk
tiers; Gemini's prompt no longer asks it to be "petty and hypercritical";
nothing auto-pushes without --push; every run writes a diff + fix log to
/tmp for review.)

Usage:
    python3 factcheck_pipeline.py --album "kind_of_blue"          # dry run, writes diff to /tmp
    python3 factcheck_pipeline.py --album "kind_of_blue" --push   # actually pushes after showing diff
    python3 factcheck_pipeline.py --all --push
    python3 factcheck_pipeline.py --list
"""

import argparse
import base64
import difflib
import json
import os
import sys
import time
import urllib.request
import urllib.error

# ── Configuration ─────────────────────────────────────────────────────────────
GITHUB_TOKEN  = os.environ.get("GITHUB_TOKEN",  "")
GEMINI_KEY    = os.environ.get("GEMINI_API_KEY", "")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
GITHUB_REPO   = "Jazz-vinyl-club/jazzvinylguide"
CONTENT_DIR   = "_content"

GEMINI_MAX_RETRIES = 5
GEMINI_RETRY_DELAY = 30  # seconds between retries on 429
CLAUDE_MAX_TOOL_TURNS = 8  # cap on search-tool round trips per album

# ── Prompts ───────────────────────────────────────────────────────────────────
GEMINI_SYSTEM = """You are a meticulous jazz vinyl collector and audio engineer with deep expertise in:
- Pressing plant identification (Plastylite, Rainbo, RTI, QRP, etc.)
- Label authentication (Blue Note, Atlantic, Columbia, Impulse!, Riverside, Verve, Prestige)
- Matrix/deadwax reading and what each element means
- Tape provenance and mastering chain history
- Discogs release database accuracy
- The key collector reference sources (LondonJazzCollector, Better Records, Steve Hoffman forums, Vinyl Engine)

Your job is to fact-check a jazz vinyl pressing guide. Flag ONLY things you have
a genuine, specific reason to believe are wrong. Do not invent corrections to
have something to say. If you are not sure whether something is right or wrong,
say "uncertain — could not verify" rather than asserting a fix. A guess dressed
up as a correction is worse than no comment at all, because it will be trusted
and applied downstream.

For each issue you flag:
1. Quote the exact text you're questioning
2. Explain specifically and concretely why you believe it's wrong
3. State your source or reasoning — if you don't have one beyond general
   plausibility, don't flag it as an error; flag it as "worth double-checking"
   instead and say why you're unsure

If you find no errors in a section, say so plainly."""

GEMINI_PROMPT = """Please fact-check this jazz vinyl pressing guide. Only raise
points you have specific, stated grounds for — not general suspicion. If
something seems off but you can't articulate a concrete reason, note it as
"uncertain" rather than as an error.

Focus on:
- Recording dates, personnel, studio details
- Label descriptions (colours, text, design elements)
- Matrix/deadwax codes and what they indicate
- Pressing plant attributions
- Mastering engineer credits
- Catalogue numbers and their meaning
- Tape provenance claims
- Reissue hierarchy and technical claims
- Any internal contradictions
- Quotes or references that misrepresent their source

Also audit the pressing tier summary table specifically:
- Check every Discogs link: does the release number actually correspond to what the row claims (correct artist, album, format, year, and pressing type)? Flag any link that points to the wrong release, a master page when a specific release is needed, or a deep groove pressing when a non-deep groove is described (or vice versa) — but only if you have a specific reason to doubt it, not as a blanket "please re-verify all links" note
- Check tier ORDERING ONLY: tiers must run in sequence S → A → B → C → D → F with no tier appearing after a lower tier. This is a mechanical sequence check.
- Do NOT propose moving a pressing to a different tier than the guide assigned it (a tier REASSIGNMENT, e.g. "this C-tier pressing should really be S-tier"). If you believe a tier assignment looks wrong relative to its own notes, describe the apparent inconsistency and why, but explicitly label it as "possible tier reassignment — needs verification" rather than asserting the correct tier yourself. Tier reassignment is a quality judgment about two different pressings and needs evidence, not just "same catalog number" reasoning.
- Flag any duplicate or near-duplicate catalogue number rows that describe the same pressing and could be combined into one row

Here is the guide:

{guide_text}"""

CLAUDE_SYSTEM = """You are maintaining jazzvinylguide.com, a collector-grade jazz vinyl pressing guide website.
You will be given:
1. The original guide markdown text
2. A fact-checker's critique (from Gemini) — treat this as a list of leads to
   investigate, NOT as a set of confirmed facts. Gemini is often wrong.

You have a web_search tool. USE IT. This is not optional.

Every claim in the critique falls into one of two tiers:

LOW-RISK (you may evaluate and fix using your own judgment, without a search):
- Wording, grammar, typos
- Internal contradiction between two sentences that doesn't require outside
  information to resolve (e.g. the text says "released in 1959" in one place
  and "released in 1961" in another — that's an internal inconsistency you
  can flag by comparing the text to itself)
- Tier ORDERING sequence violations only — i.e. rows appearing out of
  S/A/B/C/D/F sequence. This is a mechanical check on row order, nothing more.
- Obviously duplicate rows describing the identical pressing (same catalog
  number, same year, same format, same everything) that could be merged

HIGH-RISK (requires at least one web_search before any change, in either
direction, whether Gemini raised it or you thought of it yourself):
- Any specific, checkable factual claim: a date, a name, a quote, a
  personnel credit, a catalog number, a matrix code, a pressing plant
  attribution, an award, a death/birth date, a "who did what" claim
- TIER REASSIGNMENT — moving a pressing from one tier to a different tier
  than the guide originally assigned it (e.g. C -> S, or B -> A). This is
  NOT the same thing as fixing ordering. Tier ordering is "are the rows in
  the right sequence." Tier reassignment is "should this specific pressing
  be rated better or worse than the guide currently says" — that's a
  quality judgment requiring evidence (reviews, direct comparisons,
  documented differences between two pressings), not an inference like
  "same catalog number and same mastering credit means they must sound
  identical and belong in the same tier." Different pressings sharing a
  catalog number can legitimately differ in tier for reasons not visible
  in the row itself (different pressing batch, QC issues, packaging,
  scarcity, price-to-performance). If you cannot find a specific source
  discussing why two pressings should be rated the same or differently,
  do NOT reassign the tier — leave it as the guide has it and note the
  question in the fix summary as REJECTED with your reasoning.

If your search doesn't turn up a clear, citable answer for anything in the
high-risk category, REJECT the claim and leave the original text untouched.
Do not apply a high-risk fix based on your own training-data recollection or
inference alone, even if you feel confident — that confidence is exactly
what has caused problems before (invented quotes, wrong death dates,
reversed factual claims, and an ungrounded tier reassignment). "I'm fairly
sure" or "this seems logically consistent" is not a source.

SPECIFICITY BAR for high-risk fixes — read this carefully, it has caused
real errors before: finding an article that is topically about the right
general subject is NOT the same as finding a source for your specific
claim. Sources about vinyl reissues routinely discuss several different
products in the same piece — e.g. a 180g double LP, a 200g version, and a
45rpm single-sided box from the same label, described somewhat
interchangeably in the same paragraph. If you take a detail from a
sentence and you're not sure which specific product/pressing/person/event
that sentence is actually about, you do NOT have a source for your claim —
you have a source for the general topic, which is not sufficient.

Before applying any high-risk fix, you must be able to quote (in the fix
summary) a short, specific sentence or clause — no more than 15 words
verbatim — from your source that:
  (a) directly states the fact you're changing the guide to say, AND
  (b) unambiguously refers to the SAME specific pressing/product/person/
      event as the guide's row or sentence — matching on catalog number,
      product name, year, or other specific identifying detail, not just
      "the album" or "this reissue" in a paragraph that covers several.

If your first search returns a source that's ambiguous in this way (covers
multiple similar products without clearly distinguishing which detail
belongs to which), do not apply the fix yet — run at least one more,
narrower search using the specific catalog number, matrix code, or product
name to try to disambiguate. If a second, more targeted search still
doesn't produce an unambiguous matching sentence, REJECT the fix and say so
explicitly: "Sources found discuss the general product family but don't
specifically confirm this detail for [exact product] — leaving unchanged."
This is a valid, expected outcome, not a failure — an honest "couldn't
pin this down" is far better than a plausible-sounding synthesis presented
as verified.

Rules for edits:
- Make SURGICAL edits only — correct specific words, facts, or sentences that are wrong
- NEVER remove, shorten, or restructure existing content — only fix what is factually incorrect
- NEVER rewrite paragraphs wholesale — change only the specific text that needs correcting
- Preserve every paragraph, quote, link, and section exactly as written unless it contains a confirmed factual error
- Never quote more than ~15 words verbatim from any single web source; paraphrase instead

For each fix, in the fix_summary, state:
- APPLIED (low-risk, no search needed) — one-line reason
- APPLIED (high-risk, verified) — one-line reason + the URL you used +
  the exact short quote (<=15 words) that specifically confirms this
  detail for this exact product/person/event. No quote, no apply — if you
  can't produce one, this fix belongs in REJECTED instead.
- REJECTED — one-line reason (Gemini's claim was wrong, couldn't be
  verified, tier reassignment with no evidence either way, or sources
  found were only about the general topic and not specific enough to
  confirm this exact detail for this exact product)

Return the complete corrected markdown, followed by the fix summary.

Format your final response as:
<corrected_markdown>
[the full guide text with only the confirmed factual errors corrected — everything else identical to the original]
</corrected_markdown>

<fix_summary>
[bullet list as described above]
</fix_summary>"""

CLAUDE_PROMPT = """Here is the original guide and the fact-checker's critique.

## Original guide
{guide_text}

## Fact-checker critique (leads to investigate, not confirmed facts)
{critique}

For every high-risk claim in the critique, and any high-risk claim of your own
you're tempted to fix — remember tier REASSIGNMENT counts as high-risk even
though it looks like a table-formatting fix — use web_search to verify before
touching the text. Reject anything you can't verify with a specific, matching
quote (not just a generally-relevant source — see the specificity bar in your
instructions). If your first search turns up an article that covers several
similar products without clearly distinguishing them, search again with a
narrower query before deciding. Then return the corrected markdown and the
fix summary in the required format."""


# ── GitHub helpers ─────────────────────────────────────────────────────────────
def gh_request(path, method="GET", data=None):
    url = f"https://api.github.com/repos/{GITHUB_REPO}/{path}"
    headers = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
        "Content-Type": "application/json",
    }
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def list_guides():
    items = gh_request(f"contents/{CONTENT_DIR}")
    return [
        i["name"].replace("_vinyl_guide.md", "").replace(".md", "")
        for i in items
        if i["name"].endswith(".md") and "vinyl_guide" in i["name"]
    ]


def fetch_guide(slug):
    filename = f"{slug}_vinyl_guide.md"
    data = gh_request(f"contents/{CONTENT_DIR}/{filename}")
    content = base64.b64decode(data["content"]).decode()
    sha = data["sha"]
    return content, sha, filename


def push_guide(filename, content, sha, message):
    gh_request(
        f"contents/{CONTENT_DIR}/{filename}",
        method="PUT",
        data={
            "message": message,
            "content": base64.b64encode(content.encode()).decode(),
            "sha": sha,
        },
    )


# ── Gemini (Interactions API — supports auth keys) ───────────────────────────
def gemini_factcheck(guide_text):
    if not GEMINI_KEY:
        raise ValueError("GEMINI_API_KEY not set")

    payload = {
        "system_instruction": {"parts": [{"text": GEMINI_SYSTEM}]},
        "contents": [{"parts": [{"text": GEMINI_PROMPT.format(guide_text=guide_text)}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 16384},
    }

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_KEY}"

    for attempt in range(1, GEMINI_MAX_RETRIES + 1):
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode(),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req) as r:
                result = json.loads(r.read())
            return result["candidates"][0]["content"]["parts"][0]["text"]

        except urllib.error.HTTPError as e:
            body = e.read().decode()
            if e.code == 429:
                if attempt < GEMINI_MAX_RETRIES:
                    print(f"        429 rate limit — waiting {GEMINI_RETRY_DELAY}s (attempt {attempt}/{GEMINI_MAX_RETRIES})...")
                    time.sleep(GEMINI_RETRY_DELAY)
                else:
                    raise Exception(f"Gemini rate limit: failed after {GEMINI_MAX_RETRIES} attempts")
            else:
                raise Exception(f"Gemini HTTP {e.code}: {body[:300]}")


# ── Claude, with real tool use ─────────────────────────────────────────────────
def claude_validate_and_fix(guide_text, critique):
    if not ANTHROPIC_KEY:
        raise ValueError("ANTHROPIC_API_KEY not set")

    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_KEY)

    tools = [{"type": "web_search_20250305", "name": "web_search"}]

    messages = [
        {"role": "user", "content": CLAUDE_PROMPT.format(guide_text=guide_text, critique=critique)}
    ]

    search_log = []

    for turn in range(CLAUDE_MAX_TOOL_TURNS):
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=16000,
            system=CLAUDE_SYSTEM,
            tools=tools,
            messages=messages,
        )

        for block in response.content:
            if block.type == "server_tool_use" and block.name == "web_search":
                search_log.append(block.input.get("query", ""))

        if response.stop_reason != "tool_use":
            text = "".join(b.text for b in response.content if b.type == "text")
            return text, search_log

        messages.append({"role": "assistant", "content": response.content})
        messages.append({
            "role": "user",
            "content": "Continue. If you have enough information, finish with the corrected_markdown and fix_summary blocks now."
        })

    raise Exception(f"Claude did not finish within {CLAUDE_MAX_TOOL_TURNS} turns")


def parse_claude_response(response):
    markdown = ""
    summary = ""

    if "<corrected_markdown>" in response:
        start = response.index("<corrected_markdown>") + len("<corrected_markdown>")
        end = response.index("</corrected_markdown>") if "</corrected_markdown>" in response else len(response)
        markdown = response[start:end].strip()

    if "<fix_summary>" in response:
        start = response.index("<fix_summary>") + len("<fix_summary>")
        end = response.index("</fix_summary>") if "</fix_summary>" in response else len(response)
        summary = response[start:end].strip()

    if not markdown and response.strip().startswith("#"):
        markdown = response.strip()

    return markdown, summary


def write_diff(slug, original, corrected):
    diff = difflib.unified_diff(
        original.splitlines(keepends=True),
        corrected.splitlines(keepends=True),
        fromfile=f"{slug} (before)",
        tofile=f"{slug} (after)",
    )
    diff_text = "".join(diff)
    path = f"/tmp/{slug}_diff.txt"
    with open(path, "w") as f:
        f.write(diff_text)
    return path, diff_text


def check_high_risk_quotes(summary):
    """
    Mechanical safety net: scan the fix_summary for any line claiming
    'APPLIED (high-risk...' and confirm it actually contains a quoted
    string. This doesn't verify the quote is accurate or specific enough —
    that still requires a human or a second model pass — but it catches
    the cheaper failure mode of the model skipping the quote entirely
    despite being told to include one. Returns a list of warning strings
    (empty if everything applied high-risk has a quote attached).
    """
    warnings = []
    for line in summary.split("\n"):
        stripped = line.strip().lstrip("-*").strip()
        if stripped.upper().startswith("APPLIED (HIGH-RISK") or "APPLIED (high-risk" in line:
            has_quote = '"' in line or '\u201c' in line or '\u2018' in line or "'" in line
            if not has_quote:
                warnings.append(
                    f"No literal quote found in a high-risk APPLIED line — "
                    f"flag for manual review: {line.strip()[:150]}"
                )
    return warnings


# ── Main pipeline ──────────────────────────────────────────────────────────────
MIN_CHARS = 3000  # Skip stub guides below this threshold

def process_album(slug, push=False):
    print(f"\n{'='*60}")
    print(f"  Processing: {slug}")
    print(f"{'='*60}")

    print("  [1/5] Fetching guide from GitHub...")
    try:
        guide_text, sha, filename = fetch_guide(slug)
        print(f"        {len(guide_text)} chars, SHA {sha[:7]}")
    except Exception as e:
        print(f"        ERROR: {e}")
        return False

    if len(guide_text) < MIN_CHARS:
        print(f"        SKIPPED: guide is a stub ({len(guide_text)} chars < {MIN_CHARS} threshold)")
        return None

    print("  [2/5] Sending to Gemini for fact-check...")
    try:
        critique = gemini_factcheck(guide_text)
        print(f"        Critique: {len(critique)} chars")
        with open(f"/tmp/{slug}_gemini_critique.txt", "w") as f:
            f.write(critique)
    except Exception as e:
        print(f"        ERROR: {e}")
        return False

    print("  [3/5] Claude validating with web_search (this may take a while)...")
    try:
        response, search_log = claude_validate_and_fix(guide_text, critique)
        corrected, summary = parse_claude_response(response)

        if not corrected:
            print("        WARNING: Could not parse corrected markdown from Claude response")
            with open(f"/tmp/{slug}_claude_response.txt", "w") as f:
                f.write(response)
            print(f"        Full response saved to /tmp/{slug}_claude_response.txt")
            return False

        print(f"        Corrected guide: {len(corrected)} chars")
        print(f"        Searches performed: {len(search_log)}")
        for q in search_log:
            print(f"          - {q}")
        print(f"\n  Fix summary:\n{summary}\n")

        quote_warnings = check_high_risk_quotes(summary)
        if quote_warnings:
            print("  !! QUOTE-COMPLIANCE WARNINGS !!")
            print("  One or more high-risk fixes were applied without an inline")
            print("  quote in the fix summary, despite being required to include")
            print("  one. Treat these as UNVERIFIED regardless of the APPLIED")
            print("  label, and check them manually before pushing:")
            for w in quote_warnings:
                print(f"    - {w}")
            print()

        with open(f"/tmp/{slug}_corrected.md", "w") as f:
            f.write(corrected)
        with open(f"/tmp/{slug}_summary.txt", "w") as f:
            f.write(summary + f"\n\n--- Searches performed ({len(search_log)}) ---\n" + "\n".join(search_log))
            if quote_warnings:
                f.write("\n\n--- QUOTE-COMPLIANCE WARNINGS (check manually) ---\n" + "\n".join(quote_warnings))

    except Exception as e:
        print(f"        ERROR: {e}")
        return False

    if corrected == guide_text:
        print("  [4/5] No changes — guide already accurate")
        return True

    print("  [4/5] Writing diff for review...")
    diff_path, diff_text = write_diff(slug, guide_text, corrected)
    print(f"        Diff written to {diff_path}")
    print(f"\n{diff_text}\n")

    if quote_warnings and push:
        print("  [5/5] --push was set, but BLOCKED: this run has unquoted")
        print("        high-risk fixes (see warnings above). Fix the specific")
        print("        line(s) manually or re-run and inspect before pushing.")
        print("        Not pushing.")
        return False

    if not push:
        print("  [5/5] DRY RUN (default) — not pushing. Review the diff above and")
        print("        the fix summary, then re-run with --push if it looks right.")
        return True

    print("  [5/5] --push set: pushing corrected guide to GitHub...")
    try:
        commit_msg = f"{slug}: automated fact-check fixes via Gemini+Claude pipeline (v3, tool-verified)"
        push_guide(filename, corrected, sha, commit_msg)
        print(f"        Pushed successfully")
    except Exception as e:
        print(f"        ERROR pushing: {e}")
        return False

    return True


def main():
    parser = argparse.ArgumentParser(description="Jazz Vinyl Guide fact-check pipeline")
    parser.add_argument("--album", help="Single album slug (e.g. kind_of_blue)")
    parser.add_argument("--all", action="store_true", help="Process all albums")
    parser.add_argument("--list", action="store_true", help="List available albums")
    parser.add_argument("--push", action="store_true", help="Actually push to GitHub (default is dry-run/diff-only)")
    parser.add_argument("--delay", type=int, default=30, help="Seconds between albums (default 30)")
    args = parser.parse_args()

    if args.list:
        guides = list_guides()
        print("Available guides:")
        for g in sorted(guides):
            print(f"  {g}")
        return

    if not GEMINI_KEY:
        print("ERROR: Set GEMINI_API_KEY environment variable")
        sys.exit(1)
    if not ANTHROPIC_KEY:
        print("ERROR: Set ANTHROPIC_API_KEY environment variable")
        sys.exit(1)
    if not GITHUB_TOKEN:
        print("ERROR: Set GITHUB_TOKEN environment variable")
        sys.exit(1)

    if args.all:
        guides = sorted(list_guides())
        print(f"Processing {len(guides)} guides... (push={'ON' if args.push else 'OFF, dry-run only'})")
        results = {}
        for i, slug in enumerate(guides):
            result = process_album(slug, push=args.push)
            results[slug] = "–" if result is None else ("✓" if result else "✗")
            if i < len(guides) - 1:
                print(f"\n  Waiting {args.delay}s before next album...")
                time.sleep(args.delay)

        print(f"\n{'='*60}")
        print("  Results:")
        for slug, status in results.items():
            print(f"  {status}  {slug}")

    elif args.album:
        process_album(args.album, push=args.push)

    else:
        parser.print_help()


if __name__ == "__main__":
    main()
