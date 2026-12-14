import asyncio
import logging
from pathlib import Path

from .config import Config
from .glossary import Glossary
from .memory import Dreamer, Memory, ark_chat
from .tape import Tape
from .gateway.server import serve
from .tasks.frontdesk import FrontDesk
from .tasks.runner import DEFAULT_COMMAND, DEFAULT_PARALLEL, Runner
from .tasks.store import TaskStore
from .tasks.workdirs import Picker, load_workdirs
from .telemetry import set_sink
from .telemetry.recorder import purge
from .telemetry.store import TelemetryStore

log = logging.getLogger(__name__)

DEFAULT_DATA_DIR = "~/.local/share/xiaodou"


def data_dir(config: Config) -> Path:
    s = config.settings
    return Path(s.get("data_dir") or s.get("tasks", {}).get("data_dir") or DEFAULT_DATA_DIR).expanduser()


def build_desk(config: Config) -> FrontDesk:
    t = config.settings.get("tasks", {})
    ark = config.settings.get("ark", {})
    tp = config.settings.get("tape", {})
    mem = config.settings.get("memory", {})
    data = data_dir(config)
    store = TaskStore(data / "tasks.db")
    tape = Tape(data / "tasks.db")
    memory = Memory(data / "tasks.db") if mem.get("enabled", True) else None
    tape.memory = memory
    tape.front_chars = int(mem.get("front_chars", 600))
    gl = config.settings.get("glossary", {})
    glossary = Glossary(data / "tasks.db") if gl.get("enabled", True) else None
    tape.glossary = glossary
    tape.glossary_chars = int(gl.get("front_chars", 300))
    desk: FrontDesk | None = None

    async def on_finished(task):
        await desk.on_task_finished(task)

    model = t.get("claude_model", "sonnet")
    command = [*DEFAULT_COMMAND, "--model", model] if model else None
    workdirs = load_workdirs(t.get("workdirs"))
    picker = Picker(workdirs, ark_chat(config.credentials["ark"]["api_key"], ark["model"],
                                       ark.get("reasoning_effort", "none")), memory) if workdirs else None
    runner = Runner(store, data / "work", on_finished, command=command,
                    max_parallel=int(t.get("max_parallel", DEFAULT_PARALLEL)), timeout_s=float(t.get("timeout_min", 60)) * 60,
                    picker=picker)
    desk = FrontDesk(store, runner, config.credentials["ark"]["api_key"], ark["model"],
                     ark.get("reasoning_effort", "none"), float(t.get("route_threshold", 0.7)),
                     push=bool(t.get("push", True)), tape=tape,
                     context_entries=int(tp.get("context_entries", 40)), context_chars=int(tp.get("context_chars", 4000)),
                     keep_recent=int(tp.get("keep_recent", 10)), memory=memory, glossary=glossary)
    log.info("task data in %s", data)
    return desk


def build_dreamer(config: Config, desk: FrontDesk) -> Dreamer | None:
    if desk.memory is None:
        return None
    mem = config.settings.get("memory", {})
    ark = config.settings.get("ark", {})
    chat = ark_chat(config.credentials["ark"]["api_key"], mem.get("model") or ark["model"],
                    ark.get("reasoning_effort", "none"))
    return Dreamer(desk.memory, desk.tape, chat, front_chars=desk.tape.front_chars,
                   batch=int(mem.get("batch_entries", 200)))


async def purge_loop(audio_root: Path, keep_days: int) -> None:
    while True:
        for d in purge(audio_root, keep_days):
            log.info("deleted recordings %s", d)
        await asyncio.sleep(86400)


async def run(config: Config) -> None:
    log.info("cloud path: %s", config.cloud.path)
    tel = config.settings.get("telemetry", {})
    data = data_dir(config)
    set_sink(TelemetryStore(data / "telemetry.db"))
    audio_root = data / "sessions" if tel.get("record_audio", True) else None
    background = []
    if audio_root:
        background.append(asyncio.create_task(purge_loop(audio_root, int(tel.get("retention_days", 30)))))
    log.info("telemetry in %s; recording %s", data, "on" if audio_root else "off")
    desk = build_desk(config) if config.credentials.get("ark", {}).get("api_key") else None
    if desk is None:
        log.warning("no ark api key: front desk and background tasks disabled")
    else:
        background.append(asyncio.create_task(desk.runner.loop()))
        dreamer = build_dreamer(config, desk)
        if dreamer:
            idle_s = float(config.settings.get("memory", {}).get("idle_min", 10)) * 60
            background.append(asyncio.create_task(dreamer.keep(lambda: bool(desk.sessions), idle_s)))
    try:
        await serve(config, desk=desk, audio_root=audio_root)
    finally:
        for t in background:
            t.cancel()
