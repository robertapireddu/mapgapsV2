#!/usr/bin/env python3
"""
Download every record of a Europeana collection into ONE JSON file.

    pip install requests
    export EUROPEANA_API_KEY=your-key
    python3 scripts/download-europeana.py                     # all of TopFoto (2024904)
    python3 scripts/download-europeana.py --max 1000          # the first 1000
    python3 scripts/download-europeana.py --filter "proxy_dcterms_isPartOf:WEAVE"

The Search API returns at most 100 records per request, so this follows its
cursor from page to page until the collection ends, then fetches each full
record from the Record API.

Records are slimmed as in slim-europeana.py, because full ones run to several
GB for TopFoto; --raw keeps them whole. The output is an array the dashboard's
"Upload collection" accepts, and never contains the API key.

Progress is kept in <output>.partial: if the download stops, run the same
command again and it continues where it left off.
"""
import argparse
import importlib.util
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

API = "https://api.europeana.eu/record/v2"
_spec = importlib.util.spec_from_file_location("slim_europeana", Path(__file__).with_name("slim-europeana.py"))
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
slim = _module.slim

_local = threading.local()


def get(url, params, tries=6):
    """GET JSON, waiting and retrying on network errors, rate limits and server errors."""
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
    for attempt in range(tries):
        try:
            r = _local.session.get(url, params=params, timeout=60)
            if r.status_code != 429 and r.status_code < 500:
                if not r.ok:  # not raise_for_status(): its message would print the key
                    raise RuntimeError(f"HTTP {r.status_code}")
                return r.json()
            problem = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as e:
            problem = type(e).__name__
        if attempt < tries - 1:
            time.sleep(2 ** attempt)
    raise RuntimeError(f"{problem} after {tries} tries")


def list_ids(key, query, limit):
    ids, cursor = {}, "*"  # a dict keeps the order and drops duplicates
    while cursor and (not limit or len(ids) < limit):
        page = get(f"{API}/search.json", {
            "wskey": key, "query": query, "rows": 100, "profile": "minimal", "cursor": cursor,
        })
        if not page.get("items"):
            break
        ids.update((i["id"], None) for i in page["items"])
        cursor = page.get("nextCursor")
        print(f"\rListing records: {len(ids)} of {page['totalResults']}", end="", flush=True)
    print()
    return list(ids)[:limit or None]


def read_partial(path):
    """Yield (id, JSON text) per saved record; a line cut off by an interruption is skipped."""
    if not path.exists():
        return
    with path.open(encoding="utf-8") as f:
        for line in f:
            record_id, _, body = line.rstrip("\n").partition("\t")
            if body.endswith("}"):
                try:
                    json.loads(body)
                except ValueError:
                    continue
                yield record_id, body


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--collection", default="2024904", help="dataset number (default: 2024904, TopFoto)")
    ap.add_argument("--filter", help="extra Europeana query to narrow the collection")
    ap.add_argument("--max", type=int, default=0, help="stop after this many records (default: all)")
    ap.add_argument("--raw", action="store_true", help="keep full records instead of slimmed ones")
    ap.add_argument("--workers", type=int, default=8, help="simultaneous requests (default: 8)")
    ap.add_argument("--out", help="output file (default: collection_<number>_ALL_RECORDS.json)")
    args = ap.parse_args()

    key = os.environ.get("EUROPEANA_API_KEY")
    if not key:
        sys.exit("Set EUROPEANA_API_KEY first (free key: https://pro.europeana.eu/page/get-api)")
    out = Path(args.out or f"collection_{args.collection}_ALL_RECORDS.json")
    partial = Path(f"{out}.{'raw' if args.raw else 'slim'}.partial")

    query = f"europeana_collectionName:{args.collection}*"
    if args.filter:
        query += f" AND ({args.filter})"
    try:
        ids = list_ids(key, query, args.max)
    except RuntimeError as e:
        sys.exit(f"\nCould not list the collection: {e}")
    if not ids:
        sys.exit("No records found.")
    done = {record_id for record_id, _ in read_partial(partial)}
    todo = [i for i in ids if i not in done]
    print(f"{len(ids)} records, {len(ids) - len(todo)} already downloaded")

    def fetch(record_id):
        try:
            obj = get(f"{API}{record_id}.json", {"wskey": key})["object"]
            record = {"object": obj} if args.raw else slim(obj)
            return record_id, json.dumps(record, ensure_ascii=False, separators=(",", ":")), None
        except (RuntimeError, KeyError) as e:
            return record_id, None, e

    failed = []
    with partial.open("a", encoding="utf-8") as f, ThreadPoolExecutor(args.workers) as pool:
        if f.tell():
            f.write("\n")  # ends a line cut off by an interruption
        # in batches, so finished records never pile up in memory
        for start in range(0, len(todo), 200):
            batch = todo[start:start + 200]
            for record_id, body, error in pool.map(fetch, batch):
                if error:
                    failed.append(record_id)
                    print(f"\nFailed: {record_id}: {error}")
                else:
                    f.write(f"{record_id}\t{body}\n")
            f.flush()
            print(f"\rDownloaded {start + len(batch)} of {len(todo)}", end="", flush=True)
    print()

    wanted, count = set(ids), 0
    with out.open("w", encoding="utf-8") as f:
        f.write("[")
        for record_id, body in read_partial(partial):
            if record_id in wanted:
                wanted.remove(record_id)
                f.write((",\n" if count else "\n") + body)
                count += 1
        f.write("\n]\n")
    print(f"Saved {count} records to {out} ({out.stat().st_size / 1e6:.1f} MB)")
    if failed:
        sys.exit(f"{len(failed)} records failed; run the same command again to retry them.")
    partial.unlink()


if __name__ == "__main__":
    main()
