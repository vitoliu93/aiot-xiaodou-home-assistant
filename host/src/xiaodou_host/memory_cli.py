"""xiaodou-memory: look at and steer the household memory.

  xiaodou-memory list [--all]            active facts; --all adds candidates and retired ones
  xiaodou-memory history <n>             every version of fact n
  xiaodou-memory remember "<text>"       add an explicit fact now
  xiaodou-memory retire <n> / restore <n>
  xiaodou-memory revise <n> "<text>"     correct fact n; the old version stays in its history
  xiaodou-memory merge <n> <m>... "<text>"   merge into fact n; the others are retired
  xiaodou-memory dream --dry-run         run the dream on the real tape, print the plan, write nothing
  xiaodou-memory dream                   run it for real
  xiaodou-memory mark-test <session>...  keep test sessions out of the dream (id prefix is enough)
  xiaodou-memory mark-test --from "2026-12-12 17:39" --to "2026-12-12 18:05"
  xiaodou-memory tests                   sessions marked as tests
  xiaodou-memory terms list [--all]      glossary: how misheard names are really written
  xiaodou-memory terms add "<right>" --wrong "<misheard>" [--wrong ...] [--note "<what it is>"] [--only-when "<word>" ...]
  xiaodou-memory terms revise <n> [--text ...] [--wrong ...] [--note ...] [--only-when ...]
  xiaodou-memory terms retire <n> / restore <n> / history <n>
"""

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from .app import DEFAULT_DATA_DIR
from .glossary import Glossary
from .memory import Dreamer, Memory, ark_chat
from .tape import Tape, stamp

NAMES = {"active": "生效", "candidate": "候选", "retired": "停用"}


def load(path: str):
    from .config import load_config
    p = Path(path)
    return load_config(p) if p.exists() else None


def data_dir(config) -> Path:
    if config is None:
        return Path(DEFAULT_DATA_DIR).expanduser()
    from .app import data_dir as dd
    return dd(config)


def show(f) -> str:
    return (f"[{f.fact}] {NAMES.get(f.status, f.status)} {f.kind:<8} {f.text}  "
            f"(依据 {','.join(map(str, f.sources)) or '-'}；日期 {','.join(f.dates) or '-'}；{f.op} by {f.by})")


def sessions_between(tape: Tape, start: str, end: str) -> list[str]:
    t0 = datetime.strptime(start, "%Y-%m-%d %H:%M").timestamp()
    t1 = datetime.strptime(end, "%Y-%m-%d %H:%M").timestamp() + 59.999
    rows = tape.db.execute("select distinct session_id from tape where session_id is not null and ts between ? and ? "
                           "order by id", (t0, t1))
    return [r[0] for r in rows]


def resolve(tape: Tape, prefix: str) -> str | None:
    rows = [r[0] for r in tape.db.execute("select distinct session_id from tape where session_id like ?", (prefix + "%",))]
    return rows[0] if len(rows) == 1 else None


async def dream(config, db: Path, dry_run: bool) -> int:
    if config is None or not config.credentials.get("ark", {}).get("api_key"):
        print("需要 --config 指向带方舟密钥的配置。", file=sys.stderr)
        return 1
    mem_cfg = config.settings.get("memory", {})
    ark = config.settings.get("ark", {})
    memory = Memory(db, readonly=dry_run)
    tape = Tape(db, readonly=dry_run)
    chat = ark_chat(config.credentials["ark"]["api_key"], mem_cfg.get("model") or ark["model"],
                    ark.get("reasoning_effort", "none"))
    d = Dreamer(memory, tape, chat, front_chars=int(mem_cfg.get("front_chars", 600)),
                batch=int(mem_cfg.get("batch_entries", 200)))
    if dry_run:
        p = await d.plan()
    else:
        from .telemetry import set_sink
        from .telemetry.store import TelemetryStore
        set_sink(TelemetryStore(db.parent / "telemetry.db"))
        p = await d.run("cli")
    print(f"{'试跑，不写入' if dry_run else '已执行'}：游标 {memory.cursor()} → {p.upto}，读了 {p.entries} 条，"
          f"测试会话跳过 {p.test_skipped} 条，给模型 {p.used} 条")
    if p.raw:
        print("\n模型原样返回：\n" + p.raw.strip())
    print("\n通过检查的操作：")
    for o in p.ops:
        print("  " + json.dumps(o, ensure_ascii=False))
    if not p.ops:
        print("  （无）")
    if p.dropped:
        print("\n丢弃的操作：")
        for o in p.dropped:
            print("  " + json.dumps(o, ensure_ascii=False))
    if p.rejected:
        print(f"\n整次作废：{p.rejected}")
    return 0


def show_term(t) -> str:
    return (f"[{t.term}] {'生效' if t.status == 'active' else '停用'} {t.text}"
            + (f"  错写：{'、'.join(t.wrong)}" if t.wrong else "")
            + (f"  只在含「{'、'.join(t.only_when)}」时替换" if t.only_when else "")
            + (f"  说明：{t.note}" if t.note else "") + f"  ({t.op} by {t.by})")


def terms(args, config, db: Path) -> int:
    g = Glossary(db)
    try:
        if args.tcmd == "list":
            for t in (g.terms() if args.all else g.terms("active")):
                print(show_term(t))
            lines, chars, left = g.front(int((config.settings.get("glossary", {}) if config else {}).get("front_chars", 300)))
            print(f"\n前台会带 {len(lines)} 条，{chars} 字" + (f"；{left} 条超出上限没带" if left else ""))
            return 0
        if args.tcmd == "add":
            n = g.add(args.text, args.wrong or [], "cli", args.note, args.only_when)
        elif args.tcmd == "revise":
            n = g.revise(args.term, "cli", text=args.text, wrong=args.wrong, note=args.note, only_when=args.only_when).term
        elif args.tcmd == "retire":
            n = g.retire(args.term, "cli").term
        elif args.tcmd == "restore":
            n = g.restore(args.term, "cli").term
        else:
            for t in g.history(args.term):
                print(f"{time.strftime('%m-%d %H:%M', time.localtime(t.ts))} v{t.version} " + show_term(t))
            return 0
    except ValueError as e:
        print(f"没改：{e}", file=sys.stderr)
        return 1
    t = g.get(n)
    print(show_term(t))
    tape = Tape(db)
    seen = {w: tape.db.execute("select count(*) from tape where kind = 'user' and text like ?", (f"%{w}%",)).fetchone()[0]
            for w in t.wrong}
    for w in g.warnings(t.wrong, seen):
        print(f"提醒：{w}。替换会改到这些地方；可以用 --only-when 限定语境，或 retire 停用。")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(prog="xiaodou-memory", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="../config/xiaodou.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list")
    s.add_argument("--all", action="store_true")
    for name in ("history", "retire", "restore"):
        sub.add_parser(name).add_argument("fact", type=int)
    sub.add_parser("remember").add_argument("text")
    s = sub.add_parser("revise")
    s.add_argument("fact", type=int)
    s.add_argument("text")
    s = sub.add_parser("merge")
    s.add_argument("facts", type=int, nargs="+")
    s.add_argument("text")
    s = sub.add_parser("dream")
    s.add_argument("--dry-run", action="store_true")
    s = sub.add_parser("mark-test")
    s.add_argument("sessions", nargs="*")
    s.add_argument("--from", dest="start")
    s.add_argument("--to", dest="end")
    s.add_argument("--note", default="")
    sub.add_parser("tests")
    s = sub.add_parser("terms")
    tsub = s.add_subparsers(dest="tcmd", required=True)
    tl = tsub.add_parser("list")
    tl.add_argument("--all", action="store_true")
    for name in ("add", "revise"):
        t = tsub.add_parser(name)
        if name == "add":
            t.add_argument("text")
        else:
            t.add_argument("term", type=int)
            t.add_argument("--text")
        t.add_argument("--wrong", action="append")
        t.add_argument("--note")
        t.add_argument("--only-when", dest="only_when", action="append")
    for name in ("retire", "restore", "history"):
        tsub.add_parser(name).add_argument("term", type=int)
    args = ap.parse_args()

    config = load(args.config)
    db = data_dir(config) / "tasks.db"
    if args.cmd == "dream":
        sys.exit(asyncio.run(dream(config, db, args.dry_run)))

    from .telemetry import set_sink
    from .telemetry.store import TelemetryStore
    set_sink(TelemetryStore(db.parent / "telemetry.db"))
    if args.cmd == "terms":
        sys.exit(terms(args, config, db))
    memory = Memory(db)
    if args.cmd == "list":
        facts = memory.facts() if args.all else memory.facts("active")
        for f in facts:
            print(show(f))
        texts, chars, left = memory.front(int((config.settings.get("memory", {}) if config else {}).get("front_chars", 600)))
        print(f"\n前台会带 {len(texts)} 条，{chars} 字" + (f"；{left} 条超出上限没带" if left else ""))
    elif args.cmd == "history":
        for f in memory.history(args.fact):
            print(f"{time.strftime('%m-%d %H:%M', time.localtime(f.ts))} v{f.version} " + show(f)
                  + (f" 备注：{f.note}" if f.note else ""))
    elif args.cmd == "remember":
        n = memory.add(args.text, "explicit", [], [time.strftime("%Y-%m-%d")], "cli")
        print(show(memory.get(n)))
    elif args.cmd in ("revise", "merge"):
        try:
            if args.cmd == "revise":
                old = memory.get(args.fact)
                memory.revise(args.fact, args.text, [], [time.strftime("%Y-%m-%d")], "cli",
                              note=f"命令行更正，原为「{old.text}」" if old else None)
                n = args.fact
            else:
                n = memory.merge(args.facts, args.text, "cli")
        except ValueError as e:
            print(f"没改：{'含敏感内容' if str(e) == 'sensitive' else e}", file=sys.stderr)
            sys.exit(1)
        for f in [memory.get(n)] + ([memory.get(i) for i in args.facts[1:]] if args.cmd == "merge" else []):
            print(show(f))
    elif args.cmd == "retire":
        memory.retire(args.fact, "cli")
        print(show(memory.get(args.fact)))
    elif args.cmd == "restore":
        memory.restore(args.fact, "cli")
        print(show(memory.get(args.fact)))
    elif args.cmd == "mark-test":
        tape = Tape(db)
        ids = []
        if args.start and args.end:
            ids += sessions_between(tape, args.start, args.end)
        for p in args.sessions:
            sid = resolve(tape, p)
            if sid is None:
                print(f"找不到唯一匹配 {p} 的会话。", file=sys.stderr)
                sys.exit(1)
            ids.append(sid)
        if not ids:
            print("没有要标的会话。", file=sys.stderr)
            sys.exit(1)
        new = memory.mark_test(ids, args.note)
        for sid in ids:
            first = tape.db.execute("select ts, text from tape where session_id = ? and kind = 'user' order by id limit 1",
                                    (sid,)).fetchone()
            print(f"{sid[:8]} {'新标' if sid in new else '已标过'}  {stamp(first[0]) + ' ' + first[1][:30] if first else ''}")
        marked = set(ids)
        hit = [f for f in memory.facts("active", "candidate")
               if any(r[0] in marked for s in f.sources
                      for r in tape.db.execute("select session_id from tape where id = ?", (s,)))]
        if hit:
            print("\n下面这些事实的依据来自刚标的会话（已提炼过的不会自动撤销），不对就用 retire 停用：")
            for f in hit:
                print("  " + show(f))
    elif args.cmd == "tests":
        for sid, ts, note in memory.db.execute("select session_id, ts, note from memory_test_sessions order by ts"):
            print(f"{sid[:8]}  标于 {stamp(ts)}  {note or ''}")


if __name__ == "__main__":
    main()
