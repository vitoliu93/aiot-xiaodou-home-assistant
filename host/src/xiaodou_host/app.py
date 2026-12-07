import logging

from .config import Config
from .gateway.server import serve

log = logging.getLogger(__name__)


async def run(config: Config) -> None:
    log.info("cloud path: %s", config.cloud.path)
    await serve(config)
