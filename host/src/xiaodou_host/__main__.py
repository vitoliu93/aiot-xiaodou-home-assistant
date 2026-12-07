import argparse
import asyncio
import logging
from pathlib import Path

from .config import load_config
from .app import run


def main() -> None:
    parser = argparse.ArgumentParser(prog="xiaodou-host")
    parser.add_argument("--config", type=Path, default=Path("../config/xiaodou.yaml"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(run(load_config(args.config)))


if __name__ == "__main__":
    main()
