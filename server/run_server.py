"""Cross-platform (Windows 11 & Linux) launcher for Agent's Escape World Server."""
from __future__ import annotations

import asyncio
import sys

from app.main import run_servers


def main() -> None:
    try:
        exit_code = asyncio.run(run_servers())
    except KeyboardInterrupt:
        return
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
