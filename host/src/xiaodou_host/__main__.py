import argparse
import asyncio
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import load_config
from .app import run


def main() -> None:
    parser = argparse.ArgumentParser(prog="xiaodou-host")
    parser.add_argument("--config", type=Path, default=Path("../config/xiaodou.yaml"))
    parser.add_argument("--log-file", type=Path, default=Path("../logs/xiaodou-host.log"))
    args = parser.parse_args()
    args.log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), RotatingFileHandler(args.log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8")],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run(load_config(args.config)))


if __name__ == "__main__":
    main()
