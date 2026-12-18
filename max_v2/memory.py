"""
memory.py - Max remembers you and your conversations across restarts.

Storage: SQLite at data/memory.db
    messages(id, ts, role, text)                 every user/assistant turn
    facts(id, ts, fact, source)                  small profile ("User's name is Rinku")
    summaries(id, ts, covers_until_id, text)     rolling summaries of old turns
    messages_fts                                 FTS5 index for recall()

Prompt assembly (build_messages), kept under MEM_PROMPT_TOKEN_BUDGET:
    system prompt
    + profile facts (max MEM_MAX_FACTS, newest first)
    + latest summary
    + up to MEM_RECALL_SNIPPETS relevant older snippets (FTS5 keyword search)
    + last MEM_RECENT_TURNS turns verbatim
If over budget it drops, in order: snippets, oldest facts, summary, oldest turns.

Summarising never runs in the reply path: the voice loop calls
maybe_summarise() from a background thread with a cheap LLM function.

Wipe everything:  python max_v2/memory.py --wipe-memory
"""

from __future__ import annotations

import argparse
import logging
import sys
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import config

log = logging.getLogger("memory")

# Things that must never be stored as facts.
SECRET_RE = re.compile(
    r"\b(password|passcode|passwd|pin|otp|one[- ]time|api[ _-]?key|token|secret|"
    r"cvv|card number|credit card|debit card|bank account|aadhaar|ssn)\b"
    r"|\b\d{12,19}\b",
    re.I)
WORD_RE = re.compile(r"[A-Za-z0-9']{3,}")
STOP_WORDS = {"the", "and", "you", "your", "are", "was", "what", "who", "how", "for",
              "that", "this", "with", "have", "has", "can", "about", "tell", "please",
              "max", "hey", "remember", "did", "does", "will", "would", "could", "should",
              "from", "there", "their", "they", "them", "then", "than", "when", "where",
              "which", "why", "its", "it's", "i'm", "me", "my"}


def estimate_tokens(text: str) -> int:
    """Rough token count (≈4 characters per token for English)."""
    return max(1, len(text) // 4)


class Memory:
    def __init__(self, db_path: Path = config.MEMORY_DB, *,
                 recent_turns: int = config.MEM_RECENT_TURNS,
                 summarise_after: int = config.MEM_SUMMARISE_AFTER,
                 max_facts: int = config.MEM_MAX_FACTS,
                 recall_snippets: int = config.MEM_RECALL_SNIPPETS,
                 token_budget: int = config.MEM_PROMPT_TOKEN_BUDGET,
                 store_conversations: Optional[bool] = None,
                 keep_conversations: Optional[int] = None):
        self.db_path = Path(db_path)
        self.recent_turns = recent_turns
        self.summarise_after = summarise_after
        self.max_facts = max_facts
        self.recall_snippets = recall_snippets
        self.token_budget = token_budget
        self.keep_conversations = (config.MEM_KEEP_CONVERSATIONS if keep_conversations is None
                                   else keep_conversations)
        if store_conversations is None:
            store_conversations = self.keep_conversations > 0
        self.store_conversations = store_conversations
        self._conv: Optional[int] = None          # current conversation number
        # RAM-only history used when conversations are not stored on disk
        from collections import deque
        self._session: deque = deque(maxlen=max(2, recent_turns * 2))
        self._session_id = 0
        self._lock = threading.RLock()
        self._summarising = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._init_schema()
        self._migrate()

    # ---- schema ------------------------------------------------------------
    def _init_schema(self) -> None:
        with self._lock, self._db:
            self._db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS facts(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL, fact TEXT NOT NULL, source TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS summaries(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL, covers_until_id INTEGER NOT NULL, text TEXT NOT NULL);
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts
                USING fts5(text, content='messages', content_rowid='id');
            CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
            END;
            CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, text)
                VALUES ('delete', old.id, old.text);
            END;
            """)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def wipe(self) -> None:
        with self._lock, self._db:
            self._db.executescript("""
                DELETE FROM messages; DELETE FROM facts; DELETE FROM summaries;
                INSERT INTO messages_fts(messages_fts) VALUES ('rebuild');
            """)
        log.warning("Memory wiped")

    # ---- messages ------------------------------------------------------------
    def _migrate(self) -> None:
        """Older memory.db files have no conversation column: add it."""
        with self._lock, self._db:
            cols = [r[1] for r in self._db.execute("PRAGMA table_info(messages)")]
            if "conv" not in cols:
                self._db.execute("ALTER TABLE messages ADD COLUMN conv INTEGER")
                # the search index may be missing rows from before it existed:
                # rebuild it, or later deletes would corrupt it
                self._db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")

    # ---- conversations -------------------------------------------------------
    def start_conversation(self) -> int:
        """Begin a new conversation and forget everything older than the last
        `keep_conversations` ones. Returns the new conversation number."""
        if not self.store_conversations:
            return 0
        with self._lock:
            last = self._db.execute("SELECT COALESCE(MAX(conv), 0) FROM messages").fetchone()[0]
            self._conv = int(last) + 1
        self.prune()
        return self._conv

    def prune(self) -> int:
        """Delete messages outside the last `keep_conversations` finished
        conversations (+ the current one). Returns messages deleted."""
        if not self.store_conversations or self.keep_conversations <= 0:
            return 0
        with self._lock, self._db:
            keep = [r[0] for r in self._db.execute(
                "SELECT DISTINCT conv FROM messages WHERE conv IS NOT NULL AND conv != ? "
                "ORDER BY conv DESC LIMIT ?", (self._conv or -1, self.keep_conversations))]
            if self._conv:
                keep.append(self._conv)
            if not keep:
                return 0
            marks = ",".join("?" * len(keep))
            cur = self._db.execute(
                f"DELETE FROM messages WHERE conv IS NULL OR conv NOT IN ({marks})", keep)
            removed = cur.rowcount
            if removed:
                first = self._db.execute("SELECT COALESCE(MIN(id), 0) FROM messages").fetchone()[0]
                self._db.execute("DELETE FROM summaries WHERE covers_until_id < ?", (first,))
                log.info("Memory: forgot %d old message(s) (keeping %d conversations)",
                         removed, self.keep_conversations)
        return removed

    def conversations(self) -> list[dict]:
        """Saved conversations, oldest first: number, start time, size, first line."""
        with self._lock:
            rows = self._db.execute(
                "SELECT conv, MIN(ts) AS start, COUNT(*) AS n, "
                "(SELECT text FROM messages m2 WHERE m2.conv = m.conv AND role='user' "
                " ORDER BY id LIMIT 1) AS first "
                "FROM messages m WHERE conv IS NOT NULL GROUP BY conv ORDER BY conv").fetchall()
        return [{"conv": r["conv"], "messages": r["n"], "first": r["first"] or "",
                 "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["start"]))}
                for r in rows]

    def add_message(self, role: str, text: str) -> int:
        text = (text or "").strip()
        if role not in ("user", "assistant") or not text:
            return 0
        if not self.store_conversations:          # RAM only, gone on exit
            with self._lock:
                self._session_id += 1
                self._session.append({"id": self._session_id, "role": role, "text": text})
                return self._session_id
        if self._conv is None:                   # caller forgot start_conversation()
            self.start_conversation()
        with self._lock, self._db:
            cur = self._db.execute("INSERT INTO messages(ts, role, text, conv) VALUES (?,?,?,?)",
                                   (time.time(), role, text, self._conv))
            return int(cur.lastrowid)

    def recent(self, turns: Optional[int] = None) -> list[dict]:
        """Last `turns` user+assistant pairs as chat messages, oldest first."""
        n = (turns if turns is not None else self.recent_turns) * 2
        if not self.store_conversations:
            with self._lock:
                rows = list(self._session)[-n:]
            return [{"id": r["id"], "role": r["role"], "content": r["text"]} for r in rows]
        with self._lock:
            rows = self._db.execute(
                "SELECT id, role, text FROM messages ORDER BY id DESC LIMIT ?", (n,)).fetchall()
        return [{"id": r["id"], "role": r["role"], "content": r["text"]} for r in reversed(rows)]

    def message_count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    # ---- facts ---------------------------------------------------------------
    def add_fact(self, fact: str, source: str = "user") -> dict:
        fact = re.sub(r"\s+", " ", (fact or "")).strip().rstrip(".")
        if not fact:
            return {"ok": False, "error": "empty"}
        if SECRET_RE.search(fact):
            return {"ok": False, "error": "looks_secret",
                    "detail": "I don't store passwords, PINs, keys or card numbers."}
        if len(fact) > 200:
            fact = fact[:200]
        with self._lock, self._db:
            dup = self._db.execute("SELECT id FROM facts WHERE lower(fact)=lower(?)",
                                   (fact,)).fetchone()
            if dup:
                self._db.execute("UPDATE facts SET ts=? WHERE id=?", (time.time(), dup["id"]))
                return {"ok": True, "id": dup["id"], "fact": fact, "duplicate": True}
            cur = self._db.execute("INSERT INTO facts(ts, fact, source) VALUES (?,?,?)",
                                   (time.time(), fact, source))
            return {"ok": True, "id": int(cur.lastrowid), "fact": fact}

    def facts(self, limit: Optional[int] = None) -> list[str]:
        with self._lock:
            rows = self._db.execute("SELECT fact FROM facts ORDER BY ts DESC, id DESC LIMIT ?",
                                    (limit or self.max_facts,)).fetchall()
        return [r["fact"] for r in rows]

    def forget_fact(self, query: str) -> dict:
        """Delete the fact(s) that best match `query` (keyword overlap)."""
        words = {w.lower() for w in WORD_RE.findall(query or "")} - STOP_WORDS
        if not words:
            return {"ok": False, "error": "no_keywords"}
        with self._lock:
            rows = self._db.execute("SELECT id, fact FROM facts").fetchall()
        scored = []
        for r in rows:
            fw = {w.lower() for w in WORD_RE.findall(r["fact"])}
            score = len(words & fw)
            if score:
                scored.append((score, r["id"], r["fact"]))
        if not scored:
            return {"ok": False, "error": "not_found"}
        best = max(s[0] for s in scored)
        doomed = [(i, f) for s, i, f in scored if s == best]
        with self._lock, self._db:
            self._db.executemany("DELETE FROM facts WHERE id=?", [(i,) for i, _ in doomed])
        return {"ok": True, "forgotten": [f for _, f in doomed]}

    # ---- summaries -----------------------------------------------------------
    def latest_summary(self) -> Optional[str]:
        with self._lock:
            row = self._db.execute(
                "SELECT text FROM summaries ORDER BY id DESC LIMIT 1").fetchone()
        return row["text"] if row else None

    def _unsummarised(self) -> list[sqlite3.Row]:
        """Messages after the last summary, excluding the recent verbatim window."""
        if not self.store_conversations:
            return []
        with self._lock:
            last = self._db.execute(
                "SELECT COALESCE(MAX(covers_until_id), 0) FROM summaries").fetchone()[0]
            recent_ids = [m["id"] for m in self.recent()]
            cutoff = min(recent_ids) if recent_ids else 10 ** 12
            return self._db.execute(
                "SELECT id, role, text FROM messages WHERE id>? AND id<? ORDER BY id",
                (last, cutoff)).fetchall()

    def needs_summary(self) -> bool:
        return len(self._unsummarised()) > self.summarise_after

    def maybe_summarise(self, llm: Callable[[str], str]) -> bool:
        """If enough old turns piled up, summarise them with `llm(prompt)->text`.

        Call from a background thread. Returns True if a summary was stored.
        """
        if not self._summarising.acquire(blocking=False):
            return False
        try:
            rows = self._unsummarised()
            if len(rows) <= self.summarise_after:
                return False
            previous = self.latest_summary() or "(none)"
            convo = "\n".join(f"{r['role']}: {r['text']}" for r in rows)
            prompt = (
                f"You maintain the long-term memory of a home robot called Max that talks to "
                f"{config.USER_NAME}.\n"
                f"Previous summary: {previous}\n\nNew conversation:\n{convo}\n\n"
                "Write an updated summary in 3 to 5 sentences covering both. Then, on separate "
                "lines starting with 'FACT:', list at most 3 stable personal facts about the "
                "user worth remembering for months (name, preferences, people, routines). "
                "Never include passwords, PINs, keys, card or account numbers. "
                "If there are no such facts, write no FACT lines.")
            text = (llm(prompt) or "").strip()
            if not text:
                return False
            summary_lines, new_facts = [], []
            for line in text.splitlines():
                if line.strip().upper().startswith("FACT:"):
                    new_facts.append(line.split(":", 1)[1].strip())
                elif line.strip():
                    summary_lines.append(line.strip())
            summary = " ".join(summary_lines)[:1200]
            with self._lock, self._db:
                self._db.execute(
                    "INSERT INTO summaries(ts, covers_until_id, text) VALUES (?,?,?)",
                    (time.time(), rows[-1]["id"], summary))
            for f in new_facts[:3]:
                self.add_fact(f, source="summary")
            log.info("Memory: summarised %d messages (+%d facts)", len(rows), len(new_facts))
            return True
        except Exception:                        # noqa: BLE001 - background job
            log.exception("Summarising failed")
            return False
        finally:
            self._summarising.release()

    # ---- recall ----------------------------------------------------------------
    def recall(self, query: str, k: Optional[int] = None,
               exclude_recent: bool = True) -> list[dict]:
        """Older messages matching the keywords in `query` (FTS5, best first)."""
        words = [w for w in WORD_RE.findall(query or "") if w.lower() not in STOP_WORDS]
        if not words or not self.store_conversations:
            return []
        match = " OR ".join('"' + w.replace('"', "") + '"' for w in words[:12])
        cutoff = 10 ** 12
        if exclude_recent:
            ids = [m["id"] for m in self.recent()]
            cutoff = min(ids) if ids else cutoff
        with self._lock:
            try:
                rows = self._db.execute(
                    "SELECT m.id, m.ts, m.role, m.text FROM messages_fts f "
                    "JOIN messages m ON m.id=f.rowid "
                    "WHERE messages_fts MATCH ? AND m.id<? ORDER BY rank LIMIT ?",
                    (match, cutoff, k or self.recall_snippets)).fetchall()
            except sqlite3.OperationalError as exc:
                log.warning("recall query failed: %s", exc)
                return []
        return [{"id": r["id"], "role": r["role"], "text": r["text"],
                 "when": time.strftime("%Y-%m-%d", time.localtime(r["ts"]))} for r in rows]

    # ---- prompt assembly -------------------------------------------------------
    def build_messages(self, system_prompt: str, user_text: str) -> list[dict]:
        """Chat messages for the LLM: memory-enriched system prompt + recent turns
        + the new user message. Does NOT store user_text (call add_message)."""
        facts = self.facts()
        summary = self.latest_summary()
        snippets = self.recall(user_text)
        turns = [{"role": m["role"], "content": m["content"]} for m in self.recent()]

        def system_text() -> str:
            parts = [system_prompt]
            if facts:
                parts.append(f"What you know about {config.USER_NAME}:\n" +
                             "\n".join(f"- {f}" for f in facts))
            if summary:
                parts.append("Summary of earlier conversations: " + summary)
            if snippets:
                parts.append("Possibly relevant things said before:\n" + "\n".join(
                    f"- ({s['when']}, {s['role']}) {s['text'][:160]}" for s in snippets))
            return "\n\n".join(parts)

        def total() -> int:
            return (estimate_tokens(system_text()) + estimate_tokens(user_text) +
                    sum(estimate_tokens(t["content"]) + 4 for t in turns))

        # trim to budget: snippets -> facts -> summary -> oldest turns
        while total() > self.token_budget and snippets:
            snippets.pop()
        while total() > self.token_budget and len(facts) > 3:
            facts.pop()
        if total() > self.token_budget:
            summary = None
        while total() > self.token_budget and len(turns) > 2:
            turns = turns[2:]
        return ([{"role": "system", "content": system_text()}] + turns +
                [{"role": "user", "content": user_text}])

    # ---- backup / restore ------------------------------------------------------
    def export(self) -> dict:
        """Everything Max remembers, as plain JSON-able data."""
        with self._lock:
            q = lambda sql: [dict(r) for r in self._db.execute(sql).fetchall()]  # noqa: E731
            return {"format": "maxrobo-memory", "version": 1,
                    "exported": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "messages": q("SELECT ts, role, text, conv FROM messages ORDER BY id"),
                    "facts": q("SELECT ts, fact, source FROM facts ORDER BY id"),
                    "summaries": q("SELECT ts, covers_until_id, text FROM summaries ORDER BY id")}

    def export_file(self, path: Path) -> Path:
        import json
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.export(), ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)                        # never leave a half-written backup
        return path

    def import_file(self, path: Path, replace: bool = False) -> dict:
        """Restore from an export. replace=False merges (skips exact duplicates)."""
        import json
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data.get("format") != "maxrobo-memory":
            raise ValueError(f"{path} is not a MAX ROBO memory export")
        if replace:
            self.wipe()
        added = {"messages": 0, "facts": 0, "summaries": 0}
        with self._lock, self._db:
            have = {(r["ts"], r["role"], r["text"]) for r in
                    self._db.execute("SELECT ts, role, text FROM messages").fetchall()}
            for m in sorted(data.get("messages", []), key=lambda m: m["ts"]):
                key = (m["ts"], m["role"], m["text"])
                if key not in have:
                    self._db.execute("INSERT INTO messages(ts, role, text, conv) VALUES (?,?,?,?)",
                                     (*key, m.get("conv")))
                    added["messages"] += 1
            facts = {r["fact"].lower() for r in self._db.execute("SELECT fact FROM facts")}
            for f in data.get("facts", []):
                if f["fact"].lower() not in facts:
                    self._db.execute("INSERT INTO facts(ts, fact, source) VALUES (?,?,?)",
                                     (f["ts"], f["fact"], f.get("source", "import")))
                    added["facts"] += 1
            sums = {r["text"] for r in self._db.execute("SELECT text FROM summaries")}
            last_id = self._db.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
            for sm in data.get("summaries", []):
                if sm["text"] not in sums:
                    # message ids change on import: the summary covers all restored messages
                    self._db.execute("INSERT INTO summaries(ts, covers_until_id, text) "
                                     "VALUES (?,?,?)", (sm["ts"], last_id, sm["text"]))
                    added["summaries"] += 1
        return added

    def auto_backup(self, folder: Path, keep: int = 14) -> Optional[Path]:
        """One backup file per day (memory_YYYY-MM-DD.json); keeps the newest `keep`."""
        folder = Path(folder)
        if self.message_count() == 0 and not self.facts():
            return None
        path = self.export_file(folder / f"memory_{time.strftime('%Y-%m-%d')}.json")
        for old in sorted(folder.glob("memory_*.json"))[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass
        return path

    def erase_conversations(self) -> int:
        """Delete ALL saved conversation messages + summaries (facts are kept) and
        compact the file so the deleted text is really gone from disk."""
        with self._lock:
            n = self._db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            with self._db:
                self._db.execute("DELETE FROM messages")
                self._db.execute("DELETE FROM summaries")
                self._db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._db.execute("VACUUM")
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return n

    def delete_last_turns(self, n: int) -> int:
        """Remove the newest n messages (e.g. a conversation that went wrong)."""
        with self._lock, self._db:
            ids = [r["id"] for r in self._db.execute(
                "SELECT id FROM messages ORDER BY id DESC LIMIT ?", (n,)).fetchall()]
            self._db.executemany("DELETE FROM messages WHERE id=?", [(i,) for i in ids])
        return len(ids)

    def describe(self) -> str:
        """Plain-language answer to 'what do you remember about me'."""
        facts = self.facts()
        summary = self.latest_summary()
        if not facts and not summary:
            return "I don't remember anything about you yet."
        parts = []
        if facts:
            parts.append("Facts: " + "; ".join(facts) + ".")
        if summary:
            parts.append("From earlier chats: " + summary)
        return " ".join(parts)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description="MAX ROBO memory tool",
        epilog="Backups are made automatically every day in data/backups/ by the voice loop.")
    ap.add_argument("--show", action="store_true", help="print what Max remembers (default)")
    ap.add_argument("--history", type=int, metavar="N", help="print the last N messages")
    ap.add_argument("--conversations", action="store_true", help="list the saved conversations")
    ap.add_argument("--export", metavar="FILE", help="save all memory to a JSON file")
    ap.add_argument("--import", dest="import_", metavar="FILE",
                    help="restore memory from a JSON file (merges)")
    ap.add_argument("--replace", action="store_true", help="with --import: replace instead of merge")
    ap.add_argument("--forget-last", type=int, metavar="N",
                    help="delete the newest N messages (a conversation that went wrong)")
    ap.add_argument("--erase-conversations", action="store_true",
                    help="delete all saved conversations + their backups (keeps facts)")
    ap.add_argument("--wipe-memory", action="store_true", help="delete ALL memory")
    a = ap.parse_args()
    mem = Memory()
    if a.erase_conversations:
        n = mem.erase_conversations()
        removed = 0
        for f in (config.DATA_DIR / "backups").glob("*.json"):
            f.unlink()
            removed += 1
        print(f"Erased {n} saved conversation message(s) and {removed} backup file(s). "
              f"Facts kept: {len(mem.facts(1000))}.")
    elif a.export:
        print(f"Saved {mem.message_count()} messages + {len(mem.facts(1000))} facts to "
              f"{mem.export_file(Path(a.export))}")
    elif a.import_:
        if a.replace and input("Replace ALL current memory with the file? Type YES: ").strip() != "YES":
            sys.exit("Cancelled.")
        mem.export_file(config.DATA_DIR / "backups" /
                        f"before_import_{time.strftime('%Y%m%d_%H%M%S')}.json")
        print("Restored:", mem.import_file(Path(a.import_), replace=a.replace),
              "(a safety copy of the old memory is in data/backups/)")
    elif a.forget_last:
        for m in mem.recent(a.forget_last)[-a.forget_last:]:
            print(f"  {m['role']}: {m['content'][:90]}")
        if input(f"Delete these {a.forget_last} message(s)? Type YES: ").strip() == "YES":
            print(f"Deleted {mem.delete_last_turns(a.forget_last)} message(s).")
    elif a.conversations:
        convs = mem.conversations()
        print(f"Keeping the last {mem.keep_conversations} conversations; {len(convs)} saved:")
        for c in convs:
            print(f"  #{c['conv']:<4} {c['when']}  {c['messages']:>3} msgs  \"{c['first'][:60]}\"")
    elif a.history:
        for m in mem.recent(a.history)[-a.history:]:
            print(f"{m['role']:>9}: {m['content']}")
    elif a.wipe_memory:
        if input("Delete ALL of Max's memory? Type YES: ").strip() == "YES":
            mem.export_file(config.DATA_DIR / "backups" /
                            f"before_wipe_{time.strftime('%Y%m%d_%H%M%S')}.json")
            mem.wipe()
            print("Memory wiped (a safety copy is in data/backups/).")
    else:
        print(mem.describe())
        print(f"{mem.message_count()} messages stored in {mem.db_path}")
