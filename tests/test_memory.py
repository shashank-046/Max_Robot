"""memory.py: facts, secrets filter, recall (FTS5), summaries, prompt budget."""
import pytest

from memory import Memory, estimate_tokens


@pytest.fixture
def mem(tmp_path):
    m = Memory(tmp_path / "m.db", recent_turns=3, summarise_after=4, token_budget=800,
               store_conversations=True)
    yield m
    m.close()


def test_facts_add_dedupe_forget(mem):
    assert mem.add_fact("User's name is Rinku")["ok"]
    mem.add_fact("User prefers short answers")
    assert mem.facts()[0] == "User prefers short answers"     # newest first
    assert mem.add_fact("user's name is rinku")["duplicate"]  # case-insensitive dedupe
    assert mem.facts()[0] == "User's name is Rinku"           # re-said -> newest again
    assert len(mem.facts()) == 2
    r = mem.forget_fact("forget that I prefer short answers")
    assert r["ok"] and r["forgotten"] == ["User prefers short answers"]
    assert mem.facts() == ["User's name is Rinku"]


def test_secrets_are_refused(mem):
    for s in ["My wifi password is hunter2", "my PIN is 4321", "card 4111111111111111"]:
        assert mem.add_fact(s)["error"] == "looks_secret"
    assert mem.facts() == []


def test_recall_finds_older_messages_only(mem):
    mem.add_message("user", "My sister Priya lives in Pune")
    mem.add_message("assistant", "Nice, Pune is lovely")
    for i in range(6):                                       # push it out of the recent window
        mem.add_message("user", f"filler question {i}")
        mem.add_message("assistant", f"filler answer {i}")
    hits = mem.recall("where does Priya live?")
    assert hits and "Priya" in hits[0]["text"]
    mem.add_message("user", "Priya again")                   # recent: excluded by default
    assert all(h["text"] != "Priya again" for h in mem.recall("Priya"))


def test_summary_runs_and_stores_facts(mem):
    for i in range(6):
        mem.add_message("user", f"I like robots number {i}")
        mem.add_message("assistant", f"Robots are great {i}")
    assert mem.needs_summary()
    calls = []

    def fake_llm(prompt):
        calls.append(prompt)
        return "Rinku talked about robots a lot.\nFACT: User loves robots\nFACT: my password is x"
    assert mem.maybe_summarise(fake_llm)
    assert mem.latest_summary() == "Rinku talked about robots a lot."
    assert "User loves robots" in mem.facts()
    assert not any("password" in f for f in mem.facts())     # secret proposal dropped
    assert not mem.needs_summary()


def test_build_messages_shape_and_budget(mem):
    mem.add_fact("User's name is Rinku")
    for i in range(10):
        mem.add_message("user", "long message " * 40)
        mem.add_message("assistant", "long reply " * 40)
    msgs = mem.build_messages("You are Max.", "hello")
    assert msgs[0]["role"] == "system" and "Rinku" in msgs[0]["content"]
    assert msgs[-1] == {"role": "user", "content": "hello"}
    total = sum(estimate_tokens(m["content"]) for m in msgs)
    assert total <= 800 + 50
    assert len(msgs) >= 4                                    # keeps at least the last turn


def test_wipe(mem):
    mem.add_fact("x likes y")
    mem.add_message("user", "hi")
    mem.wipe()
    assert mem.facts() == [] and mem.message_count() == 0


def test_no_store_mode_keeps_chat_in_ram_only(tmp_path):
    db = tmp_path / "private.db"
    m = Memory(db, recent_turns=2, store_conversations=False)
    m.add_message("user", "my secret plan is pizza")
    m.add_message("assistant", "sounds tasty")
    assert [x["content"] for x in m.recent()] == ["my secret plan is pizza", "sounds tasty"]
    assert m.message_count() == 0 and m.recall("pizza") == []      # nothing on disk
    assert not m.needs_summary()
    for i in range(5):
        m.add_message("user", f"q{i}")
    assert len(m.recent()) == 4                                     # bounded RAM window
    msgs = m.build_messages("sys", "next")
    assert msgs[-1]["content"] == "next" and msgs[-2]["content"] == "q4"
    m.close()
    m2 = Memory(db, store_conversations=False)                       # "restart"
    assert m2.recent() == []
    assert b"pizza" not in db.read_bytes()
    m2.close()


def test_keeps_only_last_8_conversations(tmp_path):
    m = Memory(tmp_path / "c.db", keep_conversations=8)
    for i in range(1, 11):                       # 10 conversations
        m.start_conversation()
        m.add_message("user", f"question in conversation {i}")
        m.add_message("assistant", f"answer {i}")
    convs = m.conversations()
    # the 8 previous ones + the current (10th) survive; 1 and 2 are gone
    assert [c["conv"] for c in convs] == list(range(2, 11))
    m.start_conversation()                       # 11th starts -> keep 3..10
    nums = [c["conv"] for c in m.conversations()]
    assert nums == list(range(3, 11)) and len(nums) == 8
    assert "conversation 2" not in " ".join(x["content"] for x in m.recent(50))
    hits = m.recall("conversation", k=20, exclude_recent=False)   # kept ones searchable
    assert hits and all("conversation 2" not in h["text"] for h in hits)
    m.close()
    m2 = Memory(tmp_path / "c.db", keep_conversations=8)          # restart: history is back
    assert m2.recent(1)[-1]["content"] == "answer 10"
    m2.close()


def test_old_database_gets_conversation_column(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, "
              "role TEXT NOT NULL, text TEXT NOT NULL)")
    c.execute("INSERT INTO messages(ts, role, text) VALUES (1, 'user', 'very old')")
    c.commit(); c.close()
    m = Memory(db, keep_conversations=8)
    m.start_conversation()                       # pre-upgrade messages count as oldest
    m.add_message("user", "new")
    assert [x["content"] for x in m.recent()] == ["new"]
    m.close()
