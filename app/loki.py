import json
import re
import time
from datetime import datetime, timezone

import httpx

_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?")


def _iso(timestamp_ns):
    return datetime.fromtimestamp(int(timestamp_ns) // 1_000_000_000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def merge_repeats(entries):
    """Collapse lines that differ only in their timestamp, so a restart loop costs one entry each."""
    merged = {}
    for timestamp, line in sorted(entries, key=lambda entry: int(entry[0])):
        line = line.strip()
        if not line:
            continue
        # Re-inserting keeps the result ordered by last occurrence.
        previous = merged.pop(key := _TIMESTAMP.sub("", line), None)
        merged[key] = {
            "line": line[:2000],
            "count": previous["count"] + 1 if previous else 1,
            "last_seen": _iso(timestamp),
        }
    # Newest first: if this is truncated for the model, the oldest lines go.
    return list(reversed(merged.values()))


def collect(settings, namespace, pod):
    end = time.time_ns()
    query = f'{{namespace={json.dumps(namespace)},pod={json.dumps(pod)}}}'
    response = httpx.get(
        f"{settings.loki_url}/loki/api/v1/query_range",
        params={
            "query": query,
            "start": end - settings.lookback_minutes * 60 * 1_000_000_000,
            "end": end,
            "limit": 100,
            "direction": "backward",
        },
        timeout=settings.http_timeout,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != "success":
        raise ValueError(f"Loki query failed: {payload.get('error', 'unknown error')}")
    return merge_repeats(
        (timestamp, line) for stream in payload["data"]["result"] for timestamp, line in stream["values"]
    )
