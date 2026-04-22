#!/usr/bin/env python3
"""
Incremental sync of Polymarket Gamma API events/markets count.

- Stores last_offset and totals in a state file so we don't recount from scratch.
- On each run: only fetches the next page(s) (from last_offset + per_page onward).
- Once the end is reached, status is set to "complete" and totals are stored.
- Dashboard can read the state file to get total_events and total_markets without
  calling the API.

Usage:
  python sync_events_count.py [--state-file PATH] [--force-full]
  From backend: python scripts/sync_events_count.py

State file (default: backend/data/events_count_state.json):
  last_offset, total_events, total_markets, events_per_page, status, last_updated
"""

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

EVENTS_API = "https://gamma-api.polymarket.com/events"
EVENTS_PER_PAGE = 100
DEFAULT_STATE_FILE = os.path.join(
    os.path.dirname(__file__), "..", "data", "events_count_state.json"
)


def get_state_path(custom_path: str | None) -> str:
    path = custom_path or DEFAULT_STATE_FILE
    return os.path.abspath(path)


def load_state(state_path: str) -> dict | None:
    if not os.path.isfile(state_path):
        return None
    try:
        with open(state_path, "r") as f:
            return json.load(f)
    except Exception as e:
        print(f"Warning: could not load state: {e}")
        return None


def save_state(state_path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    with open(state_path, "w") as f:
        json.dump(state, f, indent=2)
    print(f"Saved state to {state_path}")


def fetch_page(offset: int, limit: int = EVENTS_PER_PAGE) -> list:
    url = f"{EVENTS_API}?limit={limit}&offset={offset}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (PolymarketSync/1.0)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def run_incremental(state_path: str, force_full: bool = False) -> dict:
    state = None if force_full else load_state(state_path)
    events_per_page = EVENTS_PER_PAGE

    if state is None or force_full:
        # First run or force: start from 0 and fetch until last page
        total_events = 0
        total_markets = 0
        offset = 0
        page_num = 0
        while True:
            data = fetch_page(offset, events_per_page)
            n = len(data)
            if n == 0:
                break
            events_on_page = n
            markets_on_page = sum(len(e.get("markets", [])) for e in data)
            total_events += events_on_page
            total_markets += markets_on_page
            page_num += 1
            last_offset = offset
            state = {
                "last_offset": last_offset,
                "total_events": total_events,
                "total_markets": total_markets,
                "events_per_page": events_per_page,
                "status": "complete" if n < events_per_page else "syncing",
                "last_updated": datetime.now(timezone.utc).isoformat(),
            }
            save_state(state_path, state)
            if n < events_per_page:
                print(f"Done. Last page had {n} events, {markets_on_page} markets.")
                break
            offset += events_per_page
        return state

    # We have state and status was complete: only fetch next page(s)
    last_offset = state.get("last_offset", 0)
    total_events = state.get("total_events", 0)
    total_markets = state.get("total_markets", 0)
    next_offset = last_offset + events_per_page

    data = fetch_page(next_offset, events_per_page)
    n = len(data)

    if n == 0:
        # No new data; just refresh last_updated
        state["last_updated"] = datetime.now(timezone.utc).isoformat()
        save_state(state_path, state)
        print("No new data. Totals unchanged.")
        return state

    # New data: add this page and any further full pages
    while n > 0:
        events_on_page = n
        markets_on_page = sum(len(e.get("markets", [])) for e in data)
        total_events += events_on_page
        total_markets += markets_on_page
        last_offset = next_offset
        state["last_offset"] = last_offset
        state["total_events"] = total_events
        state["total_markets"] = total_markets
        state["last_updated"] = datetime.now(timezone.utc).isoformat()
        state["status"] = "complete" if n < events_per_page else "syncing"
        save_state(state_path, state)
        print(f"Fetched offset {next_offset}: +{n} events, +{markets_on_page} markets. Total: {total_events} events, {total_markets} markets.")
        if n < events_per_page:
            break
        next_offset += events_per_page
        data = fetch_page(next_offset, events_per_page)
        n = len(data)

    return state


def main():
    parser = argparse.ArgumentParser(description="Incremental sync of Polymarket events/markets count")
    parser.add_argument("--state-file", default=None, help="Path to state JSON file")
    parser.add_argument("--force-full", action="store_true", help="Ignore state and recount from offset 0")
    args = parser.parse_args()

    state_path = get_state_path(args.state_file)
    print(f"State file: {state_path}")

    try:
        state = run_incremental(state_path, force_full=args.force_full)
        print("--- Result ---")
        print(f"Total events:  {state.get('total_events', 0)}")
        print(f"Total markets: {state.get('total_markets', 0)}")
        print(f"Last updated:  {state.get('last_updated', '')}")
        return 0
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
