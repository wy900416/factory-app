"""Entry point for `python -m bpack`."""

from __future__ import annotations

import sys

from bpack.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
