#!/usr/bin/env python3
"""
Fetch total market count from https://gamma-api.polymarket.com/markets
by paginating with limit=100 until no more results. Saves result to
backend/data/markets_count.json so the dashboard can show Total Markets
without needing the events sync script.
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

MARKETS_API = "https://gamma-api.polymarket.com/markets"
LIMIT = 100
DEFAULT_OUTPUT_FILE = os.path.join(
    os.path.dirname(__file__), "..", "data", "markets_count.json"
)


def fetch_markets_page(offset: int, limit: int = LIMIT) -> list:
    url = f"{MARKETS_API}?limit={limit}&offset={offset}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (PolymarketSync/1.0)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read())
    return data if isinstance(data, list) else []


def find_total_fast():
    """Binary search for last page offset, then compute total. Much faster than full pagination."""
    # Find first offset that returns 0
    lo, hi = 0, 300000
    while lo < hi - 1:
        mid = (lo + hi) // 2
        data = fetch_markets_page(mid, LIMIT)
        n = len(data)
        if n == 0:
            hi = mid
        else:
            lo = mid
    # lo is last offset with data; total = lo + len(last_page)
    last_page = fetch_markets_page(lo, LIMIT)
    return lo + len(last_page)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Fetch total market count from Gamma API")
    parser.add_argument("--output", "-o", default=None, help="Output JSON file path")
    parser.add_argument("--no-save", action="store_true", help="Only print count, do not save to file")
    parser.add_argument("--fast", action="store_true", help="Use binary search to get total quickly (~20 requests)")
    args = parser.parse_args()

    output_path = os.path.abspath(args.output or DEFAULT_OUTPUT_FILE) if not args.no_save else None

    try:
        if args.fast:
            print(f"Fetching total from {MARKETS_API} (fast mode: binary search)...")
            total = find_total_fast()
            print(f"Total markets: {total}")
        else:
            total = 0
            offset = 0
            page = 0
            print(f"Fetching from {MARKETS_API} (limit={LIMIT})...")
            while True:
                data = fetch_markets_page(offset, LIMIT)
                n = len(data)
                if n == 0:
                    break
                total += n
                page += 1
                print(f"  Page {page}: +{n} markets (total so far: {total})", flush=True)
                if n < LIMIT:
                    break
                offset += LIMIT
            print()
            print("--- Result ---")
            print(f"Total markets: {total}")

        if output_path and not args.no_save:
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            out = {
                "total_markets": total,
                "source": "gamma-api.polymarket.com/markets",
                "last_updated": datetime.now(timezone.utc).isoformat(),
            }
            with open(output_path, "w") as f:
                json.dump(out, f, indent=2)
            print(f"Saved to {output_path}")

        return 0
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
