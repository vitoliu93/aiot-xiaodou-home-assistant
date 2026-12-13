"""Glossary: how names and words the speech recognizer mishears are really written.

One row per version, like the facts table: a term is its newest row; nothing is updated or deleted.
Terms are not facts: they do not count against the facts' front budget and the dream never touches them."""

import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from .telemetry import emit

SCHEMA = """
create table if not exists glossary (
    id integer primary key autoincrement,
    term integer not null,
    ts real not null,
    text text not null,
    wrong text not null default '[]',
    only_when text not null default '[]',
    note text,
    status text not null,
    op text not null,
    by text not null
);
create index if not exists glossary_term on glossary(term, id);
create trigger if not exists glossary_no_update before update on glossary
    begin select raise(abort, 'glossary versions are append-only'); end;
create trigger if not exists glossary_no_delete before delete on glossary
    begin select raise(abort, 'glossary versions are append-only'); end;
"""

FRONT_CHARS = 300
MIN_WRONG = 2  # a one-character wrong spelling would hit far too many words
COMMON_SEEN = 3  # a wrong spelling seen this often in past user words may be an ordinary word


@dataclass(frozen=True)
class Term:
    term: int
    version: int
    ts: float
    text: str
    wrong: list[str]
    only_when: list[str]  # replace only when the text also has one of these words; empty: always
    note: str | None
    status: str  # active | retired
    op: str
    by: str


@dataclass
class Fix:
    text: str
    replaced: list[dict] = field(default_factory=list)  # {"wrong", "right", "term", "count"}


def replace_outside(text: str, wrong: str, right: str) -> tuple[str, int]:
    """Replaces wrong with right, except where wrong is already part of right (as in right = wrong + more)."""
    keep = []
    start = 0
    while (i := text.find(right, start)) >= 0:
        keep.append((i, i + len(right)))
        start = i + 1
    out, n, i = [], 0, 0
    while (j := text.find(wrong, i)) >= 0:
        if any(a <= j and j + len(wrong) <= b for a, b in keep):
            out.append(text[i:j + len(wrong)])
        else:
            out.append(text[i:j] + right)
            n += 1
        i = j + len(wrong)
    out.append(text[i:])
    return "".join(out), n


class Glossary:
    def __init__(self, path: Path, readonly: bool = False) -> None:
        if readonly:
            self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path)
            self.db.executescript(SCHEMA)

    # ---- read
    def _rows(self, where: str = "", args: tuple = ()) -> list[Term]:
        sql = ("select term, id, ts, text, wrong, only_when, note, status, op, by from glossary g "
               f"where id = (select max(id) from glossary where term = g.term) {where} order by term")
        try:
            rows = self.db.execute(sql, args).fetchall()
        except sqlite3.OperationalError:
            return []
        return [Term(r[0], r[1], r[2], r[3], json.loads(r[4]), json.loads(r[5]), r[6], r[7], r[8], r[9]) for r in rows]

    def terms(self, *statuses: str) -> list[Term]:
        if not statuses:
            return self._rows()
        return self._rows(f"and status in ({','.join('?' * len(statuses))})", statuses)

    def get(self, term: int) -> Term | None:
        rows = self._rows("and term = ?", (term,))
        return rows[0] if rows else None

    def history(self, term: int) -> list[Term]:
        rows = self.db.execute("select term, id, ts, text, wrong, only_when, note, status, op, by from glossary "
                               "where term = ? order by id", (term,)).fetchall()
        return [Term(r[0], r[1], r[2], r[3], json.loads(r[4]), json.loads(r[5]), r[6], r[7], r[8], r[9]) for r in rows]

    def find(self, text: str) -> Term | None:
        """The active term written text, or the one that lists text as a wrong spelling."""
        for t in self.terms("active"):
            if t.text == text:
                return t
        for t in self.terms("active"):
            if text in t.wrong:
                return t
        return None

    # ---- use
    def apply(self, text: str) -> Fix:
        """Rewrites every known wrong spelling. Code does this, not a prompt."""
        fix = Fix(text)
        pairs = [(w, t) for t in self.terms("active") for w in t.wrong]
        for w, t in sorted(pairs, key=lambda p: -len(p[0])):  # longer wrong spellings first
            if t.only_when and not any(k in fix.text for k in t.only_when):
                continue
            fix.text, n = replace_outside(fix.text, w, t.text)
            if n:
                fix.replaced.append({"wrong": w, "right": t.text, "term": t.term, "count": n})
        return fix

    def front(self, limit: int = FRONT_CHARS) -> tuple[list[str], int, int]:
        """Lines for the front desk's instructions, whole terms only: (lines, chars, terms left out)."""
        out, chars, left = [], 0, 0
        for t in self.terms("active"):
            line = t.text + (f"（{t.note}）" if t.note else "") + (f"，不要写成{'、'.join(t.wrong)}" if t.wrong else "")
            if chars + len(line) > limit:
                left += 1
                continue
            out.append(line)
            chars += len(line)
        return out, chars, left

    def warnings(self, wrong: list[str], seen: dict[str, int] | None = None) -> list[str]:
        """Why a wrong spelling may hit ordinary words. seen: how often each appeared in past user words."""
        out = []
        for w in wrong:
            if (seen or {}).get(w, 0) >= COMMON_SEEN:
                out.append(f"「{w}」在以前的话里出现过 {seen[w]} 次，可能是常用词")
        return out

    # ---- write
    def _check(self, text: str, wrong: list[str]) -> list[str]:
        text = text.strip()
        wrong = list(dict.fromkeys(w.strip() for w in wrong if w and w.strip() and w.strip() != text))
        if not text:
            raise ValueError("empty")
        short = [w for w in wrong if len(w) < MIN_WRONG]
        if short:
            raise ValueError(f"错写太短：{'、'.join(short)}（至少 {MIN_WRONG} 个字，否则会误伤别的词）")
        return wrong

    def _insert(self, term: int | None, text: str, wrong: list[str], only_when: list[str], note: str | None,
                status: str, op: str, by: str) -> int:
        if term is None:
            term = self.db.execute("select coalesce(max(term), 0) + 1 from glossary").fetchone()[0]
        self.db.execute("insert into glossary (term, ts, text, wrong, only_when, note, status, op, by) "
                        "values (?,?,?,?,?,?,?,?,?)",
                        (term, time.time(), text, json.dumps(wrong, ensure_ascii=False),
                         json.dumps(only_when, ensure_ascii=False), note, status, op, by))
        self.db.commit()
        emit("glossary.term", op=op, term=term, text=text, wrong=wrong, only_when=only_when, status=status, by=by)
        return term

    def add(self, text: str, wrong: list[str], by: str, note: str | None = None,
            only_when: list[str] | None = None) -> int:
        wrong = self._check(text, wrong)
        return self._insert(None, text.strip(), wrong, list(only_when or []), note, "active", "add", by)

    def revise(self, term: int, by: str, text: str | None = None, wrong: list[str] | None = None,
               note: str | None = None, only_when: list[str] | None = None) -> Term:
        t = self.get(term)
        if t is None or t.status != "active":
            raise ValueError(f"no active term {term}")
        new_text = (text or t.text).strip()
        new_wrong = self._check(new_text, wrong if wrong is not None else t.wrong)
        self._insert(term, new_text, new_wrong, t.only_when if only_when is None else list(only_when),
                     t.note if note is None else note, "active", "revise", by)
        return self.get(term)

    def learn(self, right: str, wrong: list[str], by: str, note: str | None = None) -> tuple[int, str]:
        """A spoken correction: 「不是 A，是 B」. Updates the term it touches, or adds one. Returns (term, op)."""
        right = right.strip()
        t = self.find(right) or next((self.find(w) for w in wrong if self.find(w)), None)
        if t is None:
            return self.add(right, wrong, by, note), "add"
        merged = [w for w in [*t.wrong, *wrong, t.text] if w != right]
        self.revise(t.term, by, text=right, wrong=merged, note=note or t.note)
        return t.term, "revise"

    def retire(self, term: int, by: str) -> Term:
        t = self.get(term)
        if t is None or t.status != "active":
            raise ValueError(f"no active term {term}")
        self._insert(term, t.text, t.wrong, t.only_when, t.note, "retired", "retire", by)
        return t

    def restore(self, term: int, by: str) -> Term:
        t = self.get(term)
        if t is None or t.status != "retired":
            raise ValueError(f"term {term} is not retired")
        self._insert(term, t.text, t.wrong, t.only_when, t.note, "active", "restore", by)
        return self.get(term)
