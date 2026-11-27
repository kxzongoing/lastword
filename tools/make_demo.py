#!/usr/bin/env python3
"""Build the demo archive in docs/demo/ from invented transcripts.

The generator itself lives in the package (`lastword demo`); this wrapper
just points it at the checkout's docs/ for screenshots and UI checks.

    python3 tools/make_demo.py            # -> docs/demo/
    python3 tools/make_demo.py --open     # ...and open it
"""

from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lastword.demo import build_demo  # noqa: E402
from lastword.manifest import ArchiveError  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--output", default=os.path.join(ROOT, "docs", "demo"), help="Where to write the demo archive")
    ap.add_argument("--open", action="store_true", help="Open the result when finished")
    args = ap.parse_args()
    try:
        return build_demo(args.output, open_when_done=args.open)
    except ArchiveError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
