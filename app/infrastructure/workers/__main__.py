"""Worker entrypoint: python -m app.infrastructure.workers.runner"""

from __future__ import annotations

import asyncio
import logging

logging.basicConfig(level=logging.INFO)


if __name__ == "__main__":
    from app.infrastructure.workers.runner import run_workers

    asyncio.run(run_workers())
