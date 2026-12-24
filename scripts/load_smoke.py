"""Smoke-test local HTTP endpoints concurrently and report response times."""

import argparse
import math
import ssl
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="https://127.0.0.1:8000")
    parser.add_argument("--requests", type=int, default=180, choices=range(1, 1001), metavar="1-1000")
    parser.add_argument("--workers", type=int, default=16, choices=range(1, 33), metavar="1-32")
    parser.add_argument("--ca", type=Path, default=Path("dev-certs/ca.pem"))
    args = parser.parse_args()
    parsed = urlsplit(args.base)
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or parsed.scheme not in {"https", "http"}:
        parser.error("Use a local HTTP or HTTPS endpoint")
    ctx = ssl.create_default_context(cafile=str(args.ca)) if parsed.scheme == "https" else None
    paths = ("/health", "/api/v2/news", "/api/v2/spotlights")

    def request(index: int) -> tuple[str, float]:
        started = monotonic()
        try:
            with urlopen(args.base.rstrip("/") + paths[index % len(paths)], context=ctx, timeout=5) as response:
                response.read()
                status = str(response.status)
        except HTTPError as exc:
            status = str(exc.code)
        except (URLError, TimeoutError):
            status = "transport error"
        return status, (monotonic() - started) * 1000

    started = monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(request, range(args.requests)))
    elapsed = monotonic() - started
    timings = sorted(duration for _, duration in results)
    p95 = timings[math.ceil(0.95 * len(timings)) - 1]
    counts = Counter(status for status, _ in results)
    print(f"{counts} | {args.requests / elapsed:.1f} requests/s | p95 {p95:.1f} ms")
    if counts != {"200": args.requests}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
