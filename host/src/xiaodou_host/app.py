import asyncio
import logging
from pathlib import Path

from .config import Config
from .gateway.server import serve
from .tasks.frontdesk import FrontDesk
from .tasks.runner import DEFAULT_COMMAND, Runner
from .tasks.store import TaskStore

log = logging.getLogger(__name__)

DEFAULT_DATA_DIR = "~/.local/share/xiaodou"


def build_desk(config: Config) -> FrontDesk:
    t = config.settings.get("tasks", {})
    ark = config.settings.get("ark", {})
    data = Path(t.get("data_dir", DEFAULT_DATA_DIR)).expanduser()
    store = TaskStore(data / "tasks.db")
    desk: FrontDesk | None = None

    async def on_finished(task):
        await desk.on_task_finished(task)

    model = t.get("claude_model", "sonnet")
    command = [*DEFAULT_COMMAND, "--model", model] if model else None
    runner = Runner(store, data / "work", on_finished, command=command,
                    max_parallel=int(t.get("max_parallel", 1)), timeout_s=float(t.get("timeout_min", 60)) * 60)
    desk = FrontDesk(store, runner, config.credentials["ark"]["api_key"], ark["model"],
                     ark.get("reasoning_effort", "none"), float(t.get("route_threshold", 0.7)))
    log.info("task data in %s", data)
    return desk


async def run(config: Config) -> None:
    log.info("cloud path: %s", config.cloud.path)
    desk = build_desk(config) if config.credentials.get("ark", {}).get("api_key") else None
    if desk is None:
        log.warning("no ark api key: front desk and background tasks disabled")
        await serve(config)
        return
    loop = asyncio.create_task(desk.runner.loop())
    try:
        await serve(config, desk=desk)
    finally:
        loop.cancel()
