"""Compare two supplied R2 inventories for the 1662 case without contacting storage."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

from .review_evidence import EvidenceMismatch, load_plan


def inventory(rows):
    if not isinstance(rows, list):
        raise EvidenceMismatch("invalid_inventory")
    by_key = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise EvidenceMismatch("invalid_inventory_row")
        key, etag, size = row
        if not isinstance(key, str) or not key or not isinstance(etag, str) or not etag or type(size) is not int or size < 0:
            raise EvidenceMismatch("invalid_inventory_row")
        if key in by_key:
            raise EvidenceMismatch("duplicate_object")
        by_key[key] = (etag, size)
    return by_key


def compare(storage, original_rows, observed_rows):
    original = inventory(original_rows)
    # Match the source host census encoding, including JSON's escaping of non-ASCII keys.
    raw = json.dumps(sorted(original_rows), sort_keys=True, separators=(",", ":")).encode()
    if (hashlib.sha256(raw).hexdigest() != storage["key_etag_size_sha256"]
            or len(original) != storage["objects"] or sum(size for _, size in original.values()) != storage["bytes"]):
        raise EvidenceMismatch("original_inventory_changed")
    observed = inventory(observed_rows)
    for key, metadata in observed.items():
        if key not in original:
            raise EvidenceMismatch("unrecognized_object")
        if metadata != original[key]:
            raise EvidenceMismatch("object_metadata_changed")
    return {"result": "supplied_inventories_compared", "original": len(original),
            "present_in_supplied_list": len(observed), "missing_from_supplied_list": len(original) - len(observed)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "original-list"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--observed-list", required=True, help="JSON file, or - for UTF-8 JSON on stdin")
    args = parser.parse_args()
    try:
        storage = load_plan(args.plan.read_bytes())["r2"]
        observed = sys.stdin.buffer.read() if args.observed_list == "-" else Path(args.observed_list).read_bytes()
        result = compare(storage, json.loads(args.original_list.read_bytes()), json.loads(observed))
    except EvidenceMismatch as exc:
        parser.exit(1, f"{exc}\n")
    except (KeyError, OSError, ValueError, RecursionError):
        parser.exit(1, "invalid_input\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
