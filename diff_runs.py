#!/usr/bin/env python3
"""
diff_runs.py
-------------
Compares two output files from this project (JSON, as written by
output_writer.save) and reports what changed between them, keyed on `sku`.

    python3 diff_runs.py --old givenchy_products.2026-09-01.json \\
                          --new givenchy_products.2026-09-08.json

Typical use is a scheduled re-run of one category, kept under a dated
filename and diffed against the previous one to track price moves,
restocks and delistings.

Five buckets, each keyed on sku:

  added          — sku present in --new, absent from --old
  removed        — sku present in --old, absent from --new (delisted, or
                   just off this particular listing)
  changed        — sku in both, with a different tracked field
  source_changed — sku in both, whose price differs AND whose
                   `price_source` differs. Reported separately and ignored
                   by --fail-on-change, because it says something about our
                   own two readings, not about the site. See below.
  unmatched      — a row this project's parser could not recover a sku for,
                   counted rather than folded into added/removed

Why `source_changed` exists here when the transfermarkt sibling has no such
bucket: this site has FOUR ways of stating a price and they are not equally
trustworthy — a tile's microdata, a gift-set tile's bare text, a product
page's JSON-LD, and a product page's rendered price (see
output_writer.Product.price_source). A category run and a product run of the
same sku therefore read the same price through different instruments, and
so do two category runs if the site changes a tile from a set-price block to
a normal one. Reporting that as a price change would be reporting our own
instrument: a false "price changed".

There is no `--price-tolerance-pct`: every row of one run comes from one
locale and therefore one currency (`price` and `currency` are read together
from the same node), so there is no exchange-rate tick to absorb. A price on
this site moves in whole currency units, not continuously.

A run against a showcase locale (`int/en`, `ru`) has `price=None` on every
row. Diffing two of those is legitimate and reports title, availability and
delisting changes; it will simply never report a price change, because the
site publishes none.
"""

import argparse
import json
import re
import sys
from typing import Dict, List, Tuple

from output_writer import UNIQUE_BY_SKU_MODES

TRACKED_FIELDS = (
    # Family prefix — the two every repo in this family diffs.
    "price", "currency",
    # What actually moves on a beauty catalogue between two runs, in the
    # order it matters for price monitoring: a markdown appearing or ending
    # (`original_price` goes from None to a figure and back), a product
    # going out of stock, a rename, a shade range being cut, a pack size
    # change, and the site's own badge ("New" falling off a product).
    "original_price", "discount_pct", "availability", "title",
    "shade", "shade_count", "size", "badge",
    # NOT tracked: `image_url` (its CDN path carries a build hash that
    # changes without the image changing — `dw80db15cd` in the middle of
    # every one, so every row would report a change on a deploy),
    # `scraped_at` and `page`/`row_index` (a row's position in a listing is
    # the site's merchandising, not a fact about the product).
)


def _load(path: str) -> List[dict]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _by_sku(rows: List[dict]) -> Tuple[Dict[str, dict], int]:
    indexed = {}
    unmatchable = 0
    for r in rows:
        sku = r.get("sku")
        if sku is None:
            unmatchable += 1
            continue
        if sku in indexed:
            unmatchable += 1
            continue
        indexed[sku] = r
    return indexed, unmatchable


def diff_rows(old: List[dict], new: List[dict]) -> dict:
    old_by_sku, old_unmatchable = _by_sku(old)
    new_by_sku, new_unmatchable = _by_sku(new)

    added = [new_by_sku[sku] for sku in new_by_sku.keys() - old_by_sku.keys()]
    removed = [old_by_sku[sku] for sku in old_by_sku.keys() - new_by_sku.keys()]

    changed = []
    source_changed = []
    for sku in old_by_sku.keys() & new_by_sku.keys():
        before, after = old_by_sku[sku], new_by_sku[sku]
        field_changes = {
            field: {"old": before.get(field), "new": after.get(field)}
            for field in TRACKED_FIELDS
            if before.get(field) != after.get(field)
        }
        if not field_changes:
            continue
        # A price difference that arrives WITH a price_source difference is
        # our two instruments disagreeing, not the shelf price moving — so it
        # is routed away from `changed` and --fail-on-change ignores it.
        #
        # ONLY the price fields are routed. The first version of this moved
        # the WHOLE row, which meant a product going out of stock, being
        # renamed or losing its discount was silently ignored whenever the
        # price happened to be read through a different instrument in the
        # same pair of runs. An external audit reproduced exactly that:
        # price 10->11, price_source tile-text->jsonld, availability
        # InStock->OutOfStock, title Old->New, and `changed` came back empty.
        # A stock change is never an artefact of how we read the price.
        instrument_moved = (before.get("price_source") != after.get("price_source"))
        PRICE_FIELDS = ("price", "currency")
        priced = {f: v for f, v in field_changes.items() if f in PRICE_FIELDS}
        material = {f: v for f, v in field_changes.items() if f not in PRICE_FIELDS}

        if priced and instrument_moved:
            source_changed.append({
                "sku": sku, "title": after.get("title"), "changes": priced,
                "price_source": {"old": before.get("price_source"),
                                 "new": after.get("price_source")}})
        elif priced:
            material.update(priced)

        if material:
            changed.append({"sku": sku, "title": after.get("title"),
                            "changes": material})

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "source_changed": source_changed,
        "unmatchable_old": old_unmatchable,
        "unmatchable_new": new_unmatchable,
    }


def _print_summary(result: dict) -> None:
    print(f"[+] {len(result['added'])} added, {len(result['removed'])} removed, "
          f"{len(result['changed'])} changed, "
          f"{len(result.get('source_changed', []))} read differently.")
    for r in result["added"]:
        print(f"  + {r.get('sku')}  {r.get('title')}  {r.get('price')} {r.get('currency')}")
    for r in result["removed"]:
        print(f"  - {r.get('sku')}  {r.get('title')}  {r.get('price')} {r.get('currency')}")
    for c in result["changed"]:
        deltas = ", ".join(f"{f}: {v['old']!r} -> {v['new']!r}" for f, v in c["changes"].items())
        print(f"  ~ {c['sku']}  {c['title']}  {deltas}")
    for c in result.get("source_changed", []):
        src = c.get("price_source", {})
        deltas = ", ".join(f"{f}: {v['old']!r} -> {v['new']!r}"
                           for f, v in c["changes"].items())
        print(f"  ? {c['sku']}  {c['title']}  {deltas}  "
              f"[read differently: {src.get('old')!r} -> {src.get('new')!r}, "
              f"not counted as a price change]")
    unmatchable = result["unmatchable_old"] + result["unmatchable_new"]
    if unmatchable:
        print(f"[!] {unmatchable} row(s) across both files had no sku or a "
              f"duplicate sku, and could not be matched across runs.")


def _run_status(path: str):
    meta_path = re.sub(r"\.json$", "", path) + ".meta.json"
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None, None
    return meta.get("status"), meta


def _check_comparable(args) -> bool:
    """Refuse a diff between runs that are not both complete, or that are
    different modes. See mediamarkt-scraper's diff_runs.py for the full
    rationale — unchanged here except that this repo's modes are named
    category/product.
    """
    problems = []
    modes = {}
    for label, path in (("--old", args.old), ("--new", args.new)):
        status, meta = _run_status(path)
        if status is None:
            continue
        mode = (meta or {}).get("mode")
        if mode:
            modes[label] = mode
        if mode and mode not in UNIQUE_BY_SKU_MODES:
            problems.append(
                f"{label} ({path}) is a {mode!r} run, which this tool does "
                f"not know how to diff.")
        if status not in ("complete", "empty"):
            problems.append(
                f"{label} ({path}) was a {status!r} run — stopped after "
                f"{meta.get('pages_completed')} of {meta.get('pages_requested')} "
                f"page(s), reason {meta.get('stop_reason')!r}")
    if len(set(modes.values())) > 1:
        problems.append(
            f"the two runs are different modes ({modes}). A category "
            f"row and a product row come from different pages, so "
            f"added/removed would describe the mode change rather than the "
            f"data.")
    if not problems:
        return True

    print("[!] Refusing to diff these two runs:")
    for line in problems:
        print(f"      {line}")
    if any("stopped after" in line for line in problems):
        print("    Re-run the incomplete side, or pass --force to compare "
              "anyway (added/removed will include rows that were simply "
              "never fetched).")
    else:
        print("    Pass --force to compare anyway.")
    return False


def parse_args():
    p = argparse.ArgumentParser(
        description="Diff two givenchy-scraper JSON outputs by sku.")
    p.add_argument("--old", required=True, help="Earlier run's JSON output.")
    p.add_argument("--new", required=True, help="Later run's JSON output.")
    p.add_argument("--out", default=None,
                   help="Write the full diff as JSON to this path too.")
    p.add_argument("--fail-on-change", action="store_true",
                   help="Exit 1 if anything was added, removed or changed — "
                        "for a cron job that should only notify on a real diff.")
    p.add_argument("--force", action="store_true",
                   help="Diff even when a run's .meta.json says it was "
                        "partial or failed, or the modes or locales differ.")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    if not args.force and not _check_comparable(args):
        return 2

    try:
        old = _load(args.old)
        new = _load(args.new)
    except (OSError, json.JSONDecodeError) as e:
        print(f"[!] Could not read one of the input files: {e}")
        return 2

    if not args.force:
        locales = {label: sorted({r.get("locale") for r in rows
                                  if isinstance(r, dict) and r.get("locale")})
                   for label, rows in (("--old", old), ("--new", new))}
        if locales["--old"] and locales["--new"] and locales["--old"] != locales["--new"]:
            # One locale is one currency. us against gb reported 12 "price
            # changes" such as 32.0 USD -> 22.0 GBP, and --fail-on-change
            # exited 1 on them (2026-12-11).
            print("[!] Refusing to diff these two runs:")
            print(f"      they are different storefronts (--old "
                  f"{', '.join(locales['--old'])}, --new "
                  f"{', '.join(locales['--new'])}). Prices are in different "
                  f"currencies and the catalogues differ, so every price "
                  f"would show as changed.")
            print("    Diff two runs of the same --site-locale, or pass "
                  "--force to compare anyway.")
            return 2

    result = diff_rows(old, new)
    _print_summary(result)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print(f"[+] Full diff written to {args.out}")

    if args.fail_on_change and (result["added"] or result["removed"] or result["changed"]):
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(1)
