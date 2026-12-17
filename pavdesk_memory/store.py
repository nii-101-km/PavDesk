"""Append-only revisions. Every query is bound to an explicit memory scope."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from threading import RLock
from time import time_ns
from uuid import uuid4


class Conflict(ValueError):
    """The caller must reread the current revision before writing."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    scope TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL,
    parent_id TEXT, title TEXT NOT NULL, content TEXT NOT NULL,
    archived INTEGER NOT NULL, deleted INTEGER NOT NULL,
    links TEXT NOT NULL, sources TEXT NOT NULL,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    PRIMARY KEY (scope, id, version)
);
CREATE VIEW IF NOT EXISTS current AS
    SELECT r.* FROM revisions r WHERE version = (
        SELECT max(version) FROM revisions v WHERE v.scope=r.scope AND v.id=r.id
    );
CREATE TABLE IF NOT EXISTS cores (
    scope TEXT NOT NULL, version INTEGER NOT NULL, content TEXT NOT NULL,
    updated_at INTEGER NOT NULL, PRIMARY KEY (scope, version)
);
CREATE TABLE IF NOT EXISTS core_bindings (
    scope TEXT NOT NULL, epoch INTEGER NOT NULL,
    global_version INTEGER NOT NULL, local_version INTEGER NOT NULL,
    PRIMARY KEY (scope, epoch)
);
CREATE TABLE IF NOT EXISTS sleep_batches (
    seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, after_turn INTEGER NOT NULL,
    through_turn INTEGER NOT NULL, partial INTEGER NOT NULL, core_version INTEGER NOT NULL,
    epoch INTEGER NOT NULL, turns INTEGER NOT NULL, tokens INTEGER,
    summary TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sleep_by_scope ON sleep_batches(scope, seq);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, kind TEXT NOT NULL,
    details TEXT NOT NULL, created_at INTEGER NOT NULL, batch INTEGER UNIQUE
);
CREATE TABLE IF NOT EXISTS progress (
    scope TEXT PRIMARY KEY, through_turn INTEGER NOT NULL
);
"""


class MemoryStore:
    def __init__(self, directory=None):
        path = ":memory:"
        if directory is not None:
            root = Path(directory)
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = root / "memory-v1.sqlite3"
            path.touch(mode=0o600, exist_ok=True)
        self._lock = RLock()
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.create_function("fold", 1, str.casefold, deterministic=True)
        self._db.executescript(_SCHEMA)
        if not any(row["name"] == "metrics" for row in self._db.execute("PRAGMA table_info(sleep_batches)")):
            self._db.execute("ALTER TABLE sleep_batches ADD COLUMN metrics TEXT")

        with self.transaction():
            self._db.execute("""INSERT OR IGNORE INTO activity(scope,kind,details,created_at,batch)
                SELECT scope,'sleep','{}',created_at,seq FROM sleep_batches
                WHERE seq > COALESCE((SELECT max(batch) FROM activity),0) ORDER BY seq""")

    def record_activity(self, kind, scope, details, batch=None):
        with self._lock:
            self._db.execute("INSERT INTO activity(scope,kind,details,created_at,batch) VALUES(?,?,?,?,?)",
                             (scope, kind, json.dumps(details), time_ns(), batch))

    def activity(self, before, limit):
        with self._lock:
            return self._db.execute("""SELECT a.*, b.after_turn,b.through_turn,b.partial,b.core_version,
                b.summary,b.metrics FROM activity a LEFT JOIN sleep_batches b ON a.batch=b.seq
                WHERE a.id < ? ORDER BY a.id DESC LIMIT ?""", (before or 2**63-1, limit)).fetchall()

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def transaction(self):
        """Group record changes, core publication and cursor advancement atomically."""
        with self._lock:
            nested = self._db.in_transaction
            self._db.execute("SAVEPOINT edit" if nested else "BEGIN IMMEDIATE")
            try:
                yield self
                self._db.execute("RELEASE edit" if nested else "COMMIT")
            except BaseException:
                if nested:
                    self._db.execute("ROLLBACK TO edit")
                    self._db.execute("RELEASE edit")
                else:
                    self._db.rollback()
                raise

    def recent_batches(self):
        with self._lock:
            return [dict(row) for row in self._db.execute(
                "SELECT * FROM sleep_batches ORDER BY seq DESC LIMIT 10")]

    def forget_conversation(self, key):
        """Remove only the deleted chat's private revisions, core and progress."""
        with self.transaction():
            for table in ("revisions", "cores", "core_bindings", "sleep_batches", "activity", "progress"):
                self._db.execute(f"DELETE FROM {table} WHERE scope=?", ("chat:" + key,))

    def scope(self, name):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Missing memory scope")
        return Scope(self, name)


def _record(row):
    if row is None:
        raise KeyError("Memory entry unavailable")
    data = dict(row)
    data.pop("scope")
    for field in ("links", "sources"):
        data[field] = json.loads(data[field])
    for field in ("archived", "deleted"):
        data[field] = bool(data[field])
    return data


class Scope:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def _query(self, sql, *params):
        return self.store._db.execute(sql, (self.name, *params))

    def read(self, entry, version=None):
        with self.store._lock:
            if version is not None:
                return _record(self._query("SELECT * FROM revisions WHERE scope=? AND id=? AND version=?",
                                           entry, version).fetchone())
            return _record(self._query("SELECT * FROM current WHERE scope=? AND id=? AND NOT deleted",
                                       entry).fetchone())

    def versions(self, entry):
        with self.store._lock:
            return [dict(row) for row in self._query(
                "SELECT version,updated_at,deleted FROM revisions WHERE scope=? AND id=? ORDER BY version DESC", entry)]

    def _append(self, data):
        if not isinstance(data["title"], str) or not data["title"].strip() or len(data["title"]) > 256:
            raise ValueError("Invalid title")
        if type(data["content"]) is not str or type(data["archived"]) is not bool:
            raise ValueError("Invalid memory content or archive flag")
        for field in ("links", "sources"):
            refs = data[field]
            if type(refs) is not list or any(type(v) is not str or not v for v in refs):
                raise ValueError("Expected a list of reference IDs")
        for link in data["links"]:
            if not self.versions(link):
                raise ValueError("Unknown link in this scope")
        parent = data["parent_id"]
        while parent is not None:
            if type(parent) is not str or parent == data["id"]:
                raise ValueError("Invalid or cyclic parent")
            parent = self.read(parent)["parent_id"]
        data["version"] += 1
        data["updated_at"] = time_ns()
        self._query("INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    data["id"], data["version"], data["parent_id"], data["title"], data["content"],
                    data["archived"], data["deleted"], json.dumps(data["links"]), json.dumps(data["sources"]),
                    data["created_at"], data["updated_at"])
        return data

    def create(self, title, content="", *, parent_id=None, links=None, sources=None):
        with self.store.transaction():
            return self._append(dict(id=uuid4().hex, version=0, title=title, content=content, parent_id=parent_id,
                                     links=[] if links is None else links, sources=[] if sources is None else sources,
                                     archived=False, deleted=False, created_at=time_ns()))

    def _expected(self, entry, expected):
        row = _record(self._query("SELECT * FROM current WHERE scope=? AND id=?", entry).fetchone())
        if type(expected) is not int or row["version"] != expected:
            raise Conflict("Memory entry changed")
        return row

    def update(self, entry, expected, **changes):
        if not changes or changes.keys() - {"title", "content", "parent_id", "links", "sources", "archived"}:
            raise ValueError("Invalid memory fields")
        with self.store.transaction():
            row = self._expected(entry, expected)
            if row["deleted"]:
                raise KeyError("Deleted entry")
            return self._append(dict(row, **changes))

    def delete(self, entry, expected):
        with self.store.transaction():
            row = self._expected(entry, expected)
            if row["deleted"] or self.browse(parent_id=entry, area="all"):
                raise ValueError("Only live leaves can be deleted")
            return self._append(dict(row, deleted=True))

    def revert(self, entry, expected, version):
        with self.store.transaction():
            current = self._expected(entry, expected)
            old = self.read(entry, version)
            if old["deleted"]:
                raise ValueError("Select a live version")
            return self._append(dict(old, version=current["version"]))

    def browse(self, *, parent_id=None, query=None, area="active", limit=50, offset=0):
        """List direct children or search the entire scope. Descendants inherit archival."""
        if area not in ("active", "archive", "all") or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid area or limit")
        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid offset")
        if query is None:
            predicate, args = "parent_id IS ?", (parent_id,)
        elif isinstance(query, str) and query.strip():
            predicate, args = "instr(fold(title), ?) OR instr(fold(content), ?)", (query.casefold(),)*2
        else:
            raise ValueError("Empty search")
        flag = {"all": None, "active": 0, "archive": 1}[area]
        with self.store._lock:
            rows = self._query(f"""
                WITH RECURSIVE live AS (SELECT * FROM current WHERE scope=? AND NOT deleted),
                tree(id,hidden) AS (
                    SELECT id, archived FROM live WHERE parent_id IS NULL
                    UNION ALL
                    SELECT c.id, c.archived OR p.hidden FROM live c JOIN tree p ON c.parent_id=p.id
                )
                SELECT id,parent_id,title,version,hidden AS archived FROM live JOIN tree USING(id)
                WHERE ({predicate}) AND (? IS NULL OR hidden=?)
                ORDER BY fold(title),id LIMIT ? OFFSET ?
            """, *args, flag, flag, limit, offset)
            return [dict(row, archived=bool(row["archived"])) for row in rows]

    def recent_hypotheses(self):
        """Bound the sleep prompt. Archiving a parent would hide its children."""
        with self.store._lock:
            rows = self._query("""
                SELECT id,version,title,content FROM current AS h
                WHERE scope=? AND parent_id IS NULL AND NOT archived AND NOT deleted
                  AND (title LIKE '[Hypothesis] %' OR title LIKE '[Предположение] %')
                  AND length(content) <= 4000
                  AND NOT EXISTS (SELECT 1 FROM current c WHERE c.scope=h.scope
                                  AND c.parent_id=h.id AND NOT c.deleted)
                ORDER BY updated_at DESC,id LIMIT 3""")
            return [dict(row) for row in rows]

    def core(self, version=None):
        if version == 0:
            return dict(version=0, content="")
        with self.store._lock:
            row = self._query("SELECT version,content FROM cores WHERE scope=? AND (? IS NULL OR version=?) "
                              "ORDER BY version DESC LIMIT 1", version, version).fetchone()
            if row is None and version is not None:
                raise KeyError("Unknown memory core")
            return dict(row) if row else dict(version=0, content="")

    def publish(self, content, expected):
        with self.store.transaction():
            if type(content) is not str or type(expected) is not int or self.core()["version"] != expected:
                raise Conflict("Invalid or outdated memory core")
            self._query("INSERT INTO cores VALUES (?,?,?,?)", expected + 1, content, time_ns())
            return self.core()

    def pinned_cores(self, epoch):
        """Freeze both revisions together, including an initially empty core."""
        if self.name == "global" or type(epoch) is not int or epoch < 0:
            raise ValueError("Expected an individual memory scope and context epoch")
        shared = self.store.scope("global")
        with self.store.transaction():
            row = self._query("SELECT global_version, local_version FROM core_bindings "
                              "WHERE scope=? AND epoch=?", epoch).fetchone()
            if row is None:
                global_core, local_core = shared.core(), self.core()
                self._query("INSERT INTO core_bindings VALUES (?,?,?,?)", epoch,
                            global_core["version"], local_core["version"])
                return global_core, local_core
            return shared.core(row[0]), self.core(row[1])

    def sleep_log(self, limit=10):
        with self.store._lock:
            return [dict(row) for row in self._query(
                "SELECT * FROM sleep_batches WHERE scope=? ORDER BY seq DESC LIMIT ?", limit)]

    def checkpoint(self):
        with self.store._lock:
            cursor = self.cursor()
            rows = self.sleep_log(1)
            if rows and rows[0]["through_turn"] == cursor:
                return rows[0]
            return dict(seq=0, through_turn=cursor, partial=0, epoch=-1, turns=0, tokens=0)

    def save_batch(self, previous, through, partial, expected, core, summary, note, epoch, budget, *, metrics=None):
        """One commit binds knowledge, continuation and the exact input range."""
        with self.store.transaction():
            if self.checkpoint() != previous:
                raise Conflict("Maintenance checkpoint changed")
            after = previous["through_turn"]
            if partial < 0 or (through, partial) <= (after, previous["partial"]):
                raise ValueError("Invalid maintenance progress")
            version = self.publish(core, expected)["version"]
            if note:
                source = f"turns:{after + 1}-{through + bool(partial)}"
                replacement = self.create(note["title"], note["content"], sources=[source])
                if "refutes" in note:
                    entry, revision = note["refutes"]
                    old = self._expected(entry, revision)
                    if (partial or not note["title"].startswith(("[Fact] ", "[Факт] "))
                            or not any(h["id"] == entry for h in self.recent_hypotheses())):
                        raise Conflict("Hypothesis no longer eligible for archival")
                    self.update(entry, revision, archived=True, links=[*old["links"], replacement["id"]])
            if through > after:
                self.advance(after, through)
            batch = self._query("""INSERT INTO sleep_batches
                (scope,after_turn,through_turn,partial,core_version,epoch,turns,tokens,summary,created_at,metrics)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""", after, through, partial, version, epoch,
                budget.get("turns", 0), budget.get("tokens"), summary, time_ns(), json.dumps(metrics) if metrics else None)

            self.store.record_activity("sleep", self.name, {"note": note["title"]} if note else {},
                                       batch.lastrowid)

    def cursor(self):
        with self.store._lock:
            row = self._query("SELECT through_turn FROM progress WHERE scope=?").fetchone()
            return row[0] if row else 0

    def advance(self, expected, through):
        with self.store.transaction():
            if type(expected) is not int or type(through) is not int or through <= expected or self.cursor() != expected:
                raise Conflict("Invalid history range")
            self._query("INSERT OR REPLACE INTO progress VALUES (?,?)", through)
