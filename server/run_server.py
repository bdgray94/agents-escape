"""Cross-platform (Windows 11 & Linux) launcher for Agent's Escape World Server."""
from __future__ import annotations

import asyncio

from app.main import run_servers


def main() -> None:
    try:
        asyncio.run(run_servers())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
