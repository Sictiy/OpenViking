# SPDX-License-Identifier: AGPL-3.0
"""Turn-scoped memory, scoped to an OpenViking account and user."""

import hashlib
import json
import math
import re
import sqlite3
import time
import unicodedata
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from openviking.utils.token_estimation import estimate_text_tokens, truncate_text_to_token_budget

DAY = 86400
TTL = {"P0": None, "P1": 30 * DAY, "P2": 7 * DAY}
WEAK_TTL = {"P1": 3 * DAY, "P2": DAY}
GLOBAL = ""
PIN_LIMIT = 12
POSITIVE = {"verified_success", "user_confirmed"}
NEGATIVE = {"verified_failure", "user_correction", "counter_evidence", "rollback"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS memory (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project TEXT NOT NULL,
    content TEXT NOT NULL, title_key TEXT NOT NULL, priority TEXT NOT NULL,
    resident INTEGER NOT NULL DEFAULT 0, prior_priority TEXT,
    managed INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
    expires REAL, dormant INTEGER NOT NULL DEFAULT 0,
    source_thread TEXT, last_injected REAL,
    utility REAL NOT NULL DEFAULT 0, version TEXT NOT NULL,
    stale INTEGER NOT NULL DEFAULT 0, meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS memory_scope ON memory(owner, project, updated);
CREATE TABLE IF NOT EXISTS snapshots (
    owner TEXT NOT NULL, project TEXT NOT NULL, thread TEXT NOT NULL, turn TEXT NOT NULL,
    revision INTEGER NOT NULL, id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
    PRIMARY KEY(owner, project, thread, turn, revision)
);
CREATE TABLE IF NOT EXISTS turn_writes (
    owner TEXT NOT NULL, project TEXT NOT NULL, thread TEXT NOT NULL, turn TEXT NOT NULL,
    revision INTEGER NOT NULL, changes TEXT NOT NULL, reversed INTEGER NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(owner, project, thread, turn, revision)
);
CREATE TABLE IF NOT EXISTS extraction_jobs (
    owner TEXT NOT NULL, project TEXT NOT NULL, thread TEXT NOT NULL,
    turn TEXT NOT NULL, revision INTEGER NOT NULL,
    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, updated REAL NOT NULL,
    PRIMARY KEY(owner, project, thread, turn, revision)
);
CREATE TABLE IF NOT EXISTS events (
    memory_id TEXT NOT NULL REFERENCES memory(id) ON DELETE CASCADE,
    project TEXT NOT NULL,
    thread TEXT NOT NULL, turn TEXT NOT NULL, revision INTEGER NOT NULL,
    kind TEXT NOT NULL, created REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(memory_id, project, thread, turn, revision, kind)
);
CREATE TABLE IF NOT EXISTS lineage (
    source TEXT NOT NULL REFERENCES memory(id) ON DELETE CASCADE,
    target TEXT NOT NULL REFERENCES memory(id) ON DELETE CASCADE,
    relation TEXT NOT NULL, PRIMARY KEY(source, target, relation)
);
CREATE TABLE IF NOT EXISTS recall_vectors (
    memory_id TEXT NOT NULL REFERENCES memory(id) ON DELETE CASCADE,
    model TEXT NOT NULL, text_key TEXT NOT NULL, vector TEXT NOT NULL,
    PRIMARY KEY(memory_id, model)
);
CREATE TABLE IF NOT EXISTS result_sets (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project TEXT NOT NULL,
    scope TEXT NOT NULL, shared_projects TEXT NOT NULL, entries TEXT NOT NULL, created REAL NOT NULL
);
"""


def _key(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _terms(value):
    value = _key(value)
    terms = re.findall(r"[^\W_]+", re.sub(r"[\u3040-\u30ff\u3400-\u9fff]+", " ", value))
    for run in re.findall(r"[\u3040-\u30ff\u3400-\u9fff]+", value):
        terms.extend(run)
        terms.extend(run[index : index + 2] for index in range(len(run) - 1))
    return terms


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def owner_key(account_id, user_id):
    return _dump([account_id, user_id])


def database_path(workspace):
    return workspace / "_system" / "super-memory" / "memory.db"


def _expiry(priority, now):
    return None if priority == "P0" else now + TTL[priority]


def _embedding_text(content):
    data = json.loads(content)
    text = f"{data['l0']}\n{data['l1']}"
    return hashlib.sha256(text.encode()).hexdigest(), text


def _vector_scores(rows, semantic):
    if not semantic:
        return {}
    return {
        row["id"]: semantic[row["id"]][1]
        for row in rows
        if row["id"] in semantic and _embedding_text(row["content"])[0] == semantic[row["id"]][0]
    }


def _state(row, now=None):
    if row["stale"]:
        return "stale"
    expires = row["expires"]
    if row["dormant"] or (now is not None and expires is not None and expires <= now):
        return "dormant"
    return "active"


def _restored_meta(row, now):
    if _state(row, now) == "active":
        return row["meta"]
    meta = json.loads(row["meta"])
    for field in ("superseded_by", "invalidated_at", "invalidated_reason"):
        meta.pop(field, None)
    meta["restored_count"] = meta.get("restored_count", 0) + 1
    return _dump(meta)


def classify(candidate):
    if candidate.kind not in ("memory", "skill") or candidate.durability == "turn_local":
        return None
    if candidate.durability == "durable" and candidate.confidence >= 0.75:
        return "P1"
    if candidate.confidence >= 0.60 or candidate.evidence in ("explicit", "repeated"):
        return "P2"
    return None


def rank(rows, query, context=(), vectors=None):
    """Weighted lexical matching, with optional semantic candidates and scope-neutral ties."""
    terms = set(_terms(query))
    related = set(_terms(" ".join(context))) - terms
    if not terms and not vectors:
        return []
    documents = []
    document_frequency = Counter()
    for row in rows:
        content = json.loads(row["content"])
        words = Counter()
        for field, weight in (("l0", 3), ("anchor", 3), ("l1", 2), ("l2", 0.8)):
            words.update(dict.fromkeys(_terms(content.get(field, "")), weight))
        words.update(dict.fromkeys(_terms(" ".join(content.get("tags", ()))), 1.5))
        document_frequency.update(words.keys())
        documents.append((row, content, words))
    weights = {
        term: math.log1p(
            (len(rows) - document_frequency[term] + 0.5) / (document_frequency[term] + 0.5)
        )
        for term in terms | related
    }
    total = sum(weights[term] for term in terms) or 1
    ranked = []
    for row, content, words in documents:
        lexical = sum(weights[t] * words[t] / (1.2 + words[t]) for t in terms) / total
        support = sum(weights[t] * words[t] / (1.2 + words[t]) for t in related)
        support = min(0.15, support / total * 0.12)
        semantic = (vectors or {}).get(row["id"], 0)
        if lexical <= 0 and semantic < 0.70:
            continue
        relevance = max(lexical + support, semantic * 0.85)
        relevance *= {"P0": 1.12, "P1": 1.06, "P2": 1}[row["priority"]]
        relevance *= (0.8 + 0.2 * content.get("confidence", 1)) * (1 + 0.1 * row["utility"])
        ranked.append((row, min(1.0, relevance)))
    return sorted(ranked, key=lambda item: (-item[1], -item[0]["updated"], item[0]["id"]))


class SuperMemory:
    def __init__(self, path: Path, clock=time.time):
        self.path = path
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
        with self._connection(write=True) as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(memory)")}
            if "stale" not in columns:
                db.execute("ALTER TABLE memory ADD COLUMN stale INTEGER NOT NULL DEFAULT 0")
            if "meta" not in columns:
                db.execute("ALTER TABLE memory ADD COLUMN meta TEXT NOT NULL DEFAULT '{}'")
            if "evidence" not in {
                row["name"] for row in db.execute("PRAGMA table_info(turn_writes)")
            }:
                db.execute("ALTER TABLE turn_writes ADD COLUMN evidence TEXT NOT NULL DEFAULT '{}'")

    @contextmanager
    def _connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def _visible(db, owner, project, scope="all", shared_projects=()):
        projects = {"workspace": (project,), "global": (GLOBAL,), "all": (project, GLOBAL)}[scope]
        projects = (*projects, *shared_projects)
        placeholders = ",".join("?" for _ in projects)
        return db.execute(
            f"SELECT * FROM memory WHERE owner = ? AND project IN ({placeholders})",
            (owner, *projects),
        ).fetchall()

    def _sweep(self, db, owner):
        db.execute(
            "UPDATE memory SET dormant=1 WHERE owner=? AND dormant=0 AND expires<=?",
            (owner, self.clock()),
        )

    @staticmethod
    def _view(row, level="l2", *, now=None):
        content = json.loads(row["content"])
        if level == "l0":
            content.pop("l1", None)
        if level != "l2":
            content.pop("l2", None)
        meta = json.loads(row["meta"])
        return {
            **content,
            **{
                key: meta[key]
                for key in ("superseded_by", "invalidated_reason", "restored_count")
                if key in meta
            },
            "id": row["id"],
            "uri": f"viking://super-memory/{row['id']}",
            "project": row["project"] or None,
            "priority": row["priority"],
            "resident": bool(row["resident"]),
            "state": _state(row, now),
            "expires_at": row["expires"],
            "updated_at": row["updated"],
            "utility": row["utility"],
        }

    def _insert(self, db, owner, project, content, priority, thread=None, occurred_at=None):
        created = self.clock() if occurred_at is None else occurred_at
        memory_id = uuid.uuid4().hex
        db.execute(
            """INSERT INTO memory(id,owner,project,content,title_key,priority,managed,
                                  created,updated,expires,source_thread,version)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                memory_id,
                owner,
                project,
                _dump(content),
                _key(content["l0"]),
                priority,
                int(thread is None),
                created,
                created,
                _expiry(priority, created),
                thread,
                memory_id,
            ),
        )
        return memory_id

    def add(self, owner, project, content, priority):
        with self._connection(write=True) as db:
            return self._insert(db, owner, project, content, priority)

    def history(self, owner, project, memory_id):
        with self._connection() as db:
            memory = db.execute(
                "SELECT * FROM memory WHERE id=? AND owner=? AND project=?",
                (memory_id, owner, project),
            ).fetchone()
            if memory is None:
                raise KeyError(memory_id)
            turns = []
            for row in db.execute(
                """SELECT project,thread,turn,revision,reversed,evidence,
                          json_extract(changes, ?) AS change
                   FROM turn_writes WHERE owner=? AND project=? AND json_type(changes, ?)='object'
                   ORDER BY rowid DESC LIMIT 20""",
                (f"$.{memory_id}", owner, project, f"$.{memory_id}"),
            ):
                turn = dict(row)
                change = json.loads(turn.pop("change"))
                turn["evidence"] = json.loads(turn["evidence"])
                turn["created"] = change["previous"] is None
                turn["can_reverse"] = (
                    not turn["reversed"] and change["version"] == memory["version"]
                )
                turns.append(turn)
            events = []
            for row in db.execute(
                """SELECT e.project,e.thread,e.turn,e.revision,e.kind,e.created,e.active,s.payload
                   FROM events e LEFT JOIN snapshots s ON s.owner=? AND s.project=e.project
                   AND s.thread=e.thread AND s.turn=e.turn AND s.revision=e.revision
                   WHERE e.memory_id=? ORDER BY e.created DESC,e.rowid DESC LIMIT 30""",
                (owner, memory_id),
            ):
                event = dict(row)
                snapshot = event.pop("payload")
                if snapshot and event["kind"] in ("recalled", "injected"):
                    entry = next(
                        (
                            entry
                            for entry in json.loads(snapshot)["entries"]
                            if entry["id"] == memory_id
                        ),
                        None,
                    )
                    if entry:
                        event.update(
                            {key: entry[key] for key in ("source", "tier", "score") if key in entry}
                        )
                events.append(event)
            links = [
                dict(row)
                for row in db.execute(
                    """SELECT m.id, m.project, json_extract(m.content, '$.l0') AS title, l.relation,
                          CASE WHEN l.source=? THEN 'outgoing' ELSE 'incoming' END AS direction
                   FROM lineage l JOIN memory m ON m.id=CASE WHEN l.source=? THEN l.target ELSE l.source END
                   WHERE (l.source=? OR l.target=?) AND m.owner=?
                   ORDER BY m.updated DESC LIMIT 20""",
                    (memory_id, memory_id, memory_id, memory_id, owner),
                )
            ]
            return {"turns": turns, "events": events, "links": links}

    def review(self, owner, project, memory_id, kind):
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM memory WHERE id=? AND owner=? AND project=?",
                (memory_id, owner, project),
            ).fetchone()
            if row is None:
                raise KeyError(memory_id)
            now = self.clock()
            event = "user_confirmed" if kind == "helpful" else "user_correction"
            saved = db.execute(
                """INSERT OR IGNORE INTO events(memory_id,project,thread,turn,revision,kind,created)
                   VALUES (?,?,'studio-review',?,1,?,?)""",
                (memory_id, project, row["version"], event, now),
            ).rowcount
            if not saved:
                return self._view(row, now=now)
            if kind == "outdated" and not row["stale"]:
                meta = json.loads(row["meta"])
                meta.update(invalidated_at=now, invalidated_reason="Marked outdated in Studio.")
                db.execute(
                    "UPDATE memory SET stale=1,dormant=1,meta=?,updated=? WHERE id=?",
                    (_dump(meta), now, memory_id),
                )
            row = db.execute("SELECT * FROM memory WHERE id=?", (memory_id,)).fetchone()
            self._update_outcome(db, row, event)
            return self._view(
                db.execute("SELECT * FROM memory WHERE id=?", (memory_id,)).fetchone(), now=now
            )

    def pin(self, owner, project, memory_id, pinned):
        with self._connection(write=True) as db:
            rows = self._visible(db, owner, project)
            row = next((item for item in rows if item["id"] == memory_id), None)
            if row is None:
                raise KeyError(memory_id)
            now = self.clock()
            if bool(row["resident"]) == pinned and (not pinned or _state(row, now) == "active"):
                return self._view(row, now=now)
            # A global pin affects every project for this principal.
            if pinned and not row["resident"]:
                counts = Counter(
                    item[0]
                    for item in db.execute(
                        "SELECT project FROM memory WHERE owner=? AND resident=1", (owner,)
                    )
                )
                project_count = (
                    counts[row["project"]]
                    if row["project"]
                    else max((count for name, count in counts.items() if name), default=0)
                )
                if counts[GLOBAL] + project_count >= PIN_LIMIT:
                    raise ValueError("The project and global resident limit is 12")
            priority = "P0" if pinned else row["prior_priority"] or "P0"
            prior_priority = row["prior_priority"] if row["resident"] else row["priority"]
            db.execute(
                """UPDATE memory SET resident=?, priority=?, prior_priority=?, expires=?,
                   managed=1, dormant=?, stale=?, meta=?, version=?, updated=? WHERE id=?""",
                (
                    pinned,
                    priority,
                    prior_priority if pinned else None,
                    _expiry(priority, now),
                    0 if pinned else row["stale"],
                    0 if pinned else row["stale"],
                    _restored_meta(row, now) if pinned else row["meta"],
                    uuid.uuid4().hex,
                    now,
                    memory_id,
                ),
            )
            return self._view(
                db.execute("SELECT * FROM memory WHERE id=?", (memory_id,)).fetchone()
            )

    def remove(self, owner, project, memory_id):
        with self._connection(write=True) as db:
            removed = db.execute(
                "DELETE FROM memory WHERE owner=? AND project IN (?,?) AND id=?",
                (owner, project, GLOBAL, memory_id),
            ).rowcount
            if not removed:
                return False
            db.execute(
                """UPDATE snapshots
                   SET payload=json_set(payload, '$.text', '', '$.entries', json('[]'),
                                        '$.estimated_tokens', 0)
                   WHERE owner=? AND (instr(payload, ?) > 0 OR instr(payload, ?) > 0)""",
                (owner, f'"id":"{memory_id}"', f"[id:{memory_id}]"),
            )
            db.execute(
                """UPDATE turn_writes SET changes=json_remove(changes, ?)
                   WHERE owner=? AND instr(changes, ?) > 0""",
                (f"$.{memory_id}", owner, memory_id),
            )
            return True

    def delete_identity(self, account_id, user_id=None):
        with self._connection(write=True) as db:
            for table in ("memory", "snapshots", "turn_writes", "result_sets", "extraction_jobs"):
                if user_id is None:
                    db.execute(
                        f"DELETE FROM {table} WHERE json_extract(owner, '$[0]')=?", (account_id,)
                    )
                else:
                    db.execute(
                        f"DELETE FROM {table} WHERE owner=?", (owner_key(account_id, user_id),)
                    )

    def browse(
        self,
        owner,
        project,
        query,
        offset,
        limit,
        kind=None,
        priority=None,
        state=None,
        resident=None,
    ):
        conditions = ["owner = ?"]
        parameters = [owner]
        for column, value in (
            ("project", project),
            ("json_extract(content, '$.kind')", kind),
            ("priority", priority),
            ("resident", resident),
        ):
            if value is not None:
                conditions.append(f"{column} = ?")
                parameters.append(value)
        now = self.clock()
        if state == "stale":
            conditions.append("stale = 1")
        elif state == "dormant":
            conditions.append("stale = 0 AND (dormant = 1 OR expires <= ?)")
            parameters.append(now)
        elif state == "active":
            conditions.append("stale = 0 AND dormant = 0 AND (expires IS NULL OR expires > ?)")
            parameters.append(now)
        keyword = _key(query)
        if keyword:
            conditions.append(
                """instr(memory_key(json_extract(content, '$.l0') || ' ' ||
                       json_extract(content, '$.l1') || ' ' ||
                       json_extract(content, '$.l2')), ?) > 0"""
            )
            parameters.append(keyword)
        where = " AND ".join(conditions)
        with self._connection() as db:
            db.create_function("memory_key", 1, _key, deterministic=True)
            db.execute("BEGIN")
            projects = db.execute(
                "SELECT DISTINCT project FROM memory WHERE owner = ? AND project != '' ORDER BY project",
                (owner,),
            ).fetchall()
            total = db.execute(f"SELECT count(*) FROM memory WHERE {where}", parameters).fetchone()[
                0
            ]
            rows = db.execute(
                f"SELECT * FROM memory WHERE {where} ORDER BY updated DESC, id LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).fetchall()
        return {
            "items": [self._view(row, now=now) for row in rows],
            "projects": [row["project"] for row in projects],
            "total": total,
        }

    @staticmethod
    def _search_set(db, owner, request):
        result = db.execute(
            "SELECT entries,scope,shared_projects FROM result_sets WHERE id=? AND owner=? AND project=?",
            (request.within, owner, request.project),
        ).fetchone()
        if not result:
            raise KeyError(request.within)
        return result

    def search(self, owner, request, semantic=None):
        with self._connection(write=True) as db:
            self._sweep(db, owner)
            shared_projects = request.shared_projects if request.scope != "global" else []
            rows = self._visible(db, owner, request.project, request.scope, shared_projects)
            rows = [
                row
                for row in rows
                if row["project"] in (request.project, GLOBAL)
                or json.loads(row["content"])["kind"] in ("skill", "experience")
            ]
            if request.ids:
                by_id = {
                    row["id"]: row
                    for row in rows
                    if request.state == "all" or _state(row) == request.state
                }
                opened = [self._view(by_id[i]) for i in dict.fromkeys(request.ids) if i in by_id]
                for item in opened:
                    item["lineage"] = [
                        dict(edge)
                        for edge in db.execute(
                            "SELECT source,target,relation FROM lineage WHERE source=? OR target=?",
                            (item["id"], item["id"]),
                        )
                    ]
                return {"type": "open", "items": opened, "total": len(opened)}
            result_set = None
            if request.within:
                result_set = self._search_set(db, owner, request)
                allowed = set(json.loads(result_set["entries"]))
                shared_projects = json.loads(result_set["shared_projects"])
                rows = [
                    row
                    for row in self._visible(
                        db, owner, request.project, result_set["scope"], shared_projects
                    )
                    if row["id"] in allowed
                ]
            rows = [
                row
                for row in rows
                if (
                    (request.state == "all" or _state(row) == request.state)
                    and (not request.kind or json.loads(row["content"])["kind"] == request.kind)
                    and (not request.priority or row["priority"] == request.priority)
                    and (request.after is None or row["updated"] >= request.after)
                    and (request.before is None or row["updated"] < request.before)
                    and all(_key(term) in _key(row["content"]) for term in request.exact)
                )
            ]
            queries = tuple(
                dict.fromkeys(q for q in [request.query, *request.queries] if q.strip())
            )
            scores = Counter()
            if queries:
                by_id = {row["id"]: row for row in rows}
                for query in queries:
                    vectors = _vector_scores(rows, (semantic or {}).get(query, {}))
                    for position, (row, _) in enumerate(rank(rows, query, vectors=vectors)):
                        scores[row["id"]] += 1 / (60 + position)
                rows = [by_id[i] for i, _ in scores.most_common()]
            if request.sort in ("newest", "oldest") or not queries:
                rows.sort(
                    key=lambda row: (
                        row["priority"] if request.sort == "relevance" else "",
                        row["updated"] * (1 if request.sort == "oldest" else -1),
                        row["id"],
                    )
                )
            page = rows[request.offset : request.offset + request.limit]
            items = [
                self._view(row, "l1" if request.level == "l2" and index >= 3 else request.level)
                for index, row in enumerate(page)
            ]
            result_id = None
            if rows:
                result_id = uuid.uuid4().hex
                scope = result_set["scope"] if result_set else request.scope
                db.execute(
                    "INSERT INTO result_sets VALUES (?,?,?,?,?,?,?)",
                    (
                        result_id,
                        owner,
                        request.project,
                        scope,
                        _dump(shared_projects),
                        _dump([r["id"] for r in rows]),
                        self.clock(),
                    ),
                )
                db.execute(
                    """DELETE FROM result_sets WHERE owner=? AND id NOT IN (
                           SELECT id FROM result_sets WHERE owner=? ORDER BY created DESC,rowid DESC LIMIT 32)""",
                    (owner, owner),
                )
            return {
                "type": "search" if queries else "list",
                "items": items,
                "total": len(rows),
                "set_id": result_id,
            }

    @staticmethod
    def _turn_key(owner, request):
        return owner, request.project, request.thread, request.turn, request.revision

    def vector_inputs(self, owner, request, model):
        with self._connection() as db:
            scope = getattr(request, "scope", "all")
            shared_projects = request.shared_projects if scope != "global" else ()
            result_set = (
                self._search_set(db, owner, request) if getattr(request, "within", None) else None
            )
            if result_set:
                scope = result_set["scope"]
                shared_projects = json.loads(result_set["shared_projects"])
            rows = self._visible(db, owner, request.project, scope, shared_projects)
            if result_set:
                allowed = set(json.loads(result_set["entries"]))
                rows = [row for row in rows if row["id"] in allowed]
            vectors = {}
            missing = []
            for row in sorted(rows, key=lambda item: -item["updated"]):
                key, text = _embedding_text(row["content"])
                saved = db.execute(
                    "SELECT vector FROM recall_vectors WHERE memory_id=? AND model=? AND text_key=?",
                    (row["id"], model, key),
                ).fetchone()
                if saved:
                    vectors[row["id"]] = (key, json.loads(saved["vector"]))
                elif len(missing) < 16:
                    missing.append((row["id"], key, text))
            return len(rows), vectors, missing

    def save_vector(self, owner, model, memory_id, key, vector):
        with self._connection(write=True) as db:
            current = db.execute(
                "SELECT content FROM memory WHERE id=? AND owner=?", (memory_id, owner)
            ).fetchone()
            if current and _embedding_text(current["content"])[0] == key:
                db.execute(
                    "INSERT OR REPLACE INTO recall_vectors VALUES (?,?,?,?)",
                    (memory_id, model, key, _dump(vector)),
                )

    def missing_vectors(self, owner, model, ids):
        placeholders = ",".join("?" for _ in ids)
        with self._connection() as db:
            rows = db.execute(
                f"""SELECT m.id, m.content, v.text_key FROM memory m LEFT JOIN recall_vectors v
                    ON v.memory_id=m.id AND v.model=? WHERE m.owner=? AND m.id IN ({placeholders})""",
                (model, owner, *ids),
            )
            missing = []
            for row in rows:
                key, text = _embedding_text(row["content"])
                if key != row["text_key"]:
                    missing.append((row["id"], key, text))
            return missing

    def capture(self, owner, request, semantic=None):
        key = self._turn_key(owner, request)
        with self._connection(write=True) as db:
            existing = db.execute(
                "SELECT payload FROM snapshots WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)",
                key,
            ).fetchone()
            if existing:
                return json.loads(existing["payload"])
            self._sweep(db, owner)
            rows = self._visible(
                db, owner, request.project, shared_projects=request.shared_projects
            )
            snapshot = self._format_snapshot(rows, request, semantic or {})
            db.execute(
                "INSERT INTO snapshots VALUES (?,?,?,?,?,?,?)",
                (*key, snapshot["id"], _dump(snapshot)),
            )
            return snapshot

    def captured(self, owner, request):
        with self._connection() as db:
            row = db.execute(
                "SELECT payload FROM snapshots WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)",
                self._turn_key(owner, request),
            ).fetchone()
            return json.loads(row["payload"]) if row else None

    def given_memories(self, owner, request):
        now = self.clock()
        with self._connection() as db:
            snapshot = self._load_snapshot(db, self._turn_key(owner, request), request.snapshot_id)
            given = []
            for entry in (snapshot or {}).get("entries", ()):
                if entry["source"] != "dynamic":
                    continue
                row = db.execute(
                    """SELECT * FROM memory WHERE owner=? AND id=? AND resident=0
                       AND managed=0 AND priority<>'P0'""",
                    (owner, entry["id"]),
                ).fetchone()
                if row and _state(row, now) == "active":
                    content = json.loads(row["content"])
                    given.append(
                        {"id": row["id"], **{field: content[field] for field in ("l0", "l1", "l2")}}
                    )
            return given

    def _format_snapshot(self, rows, request, semantic):
        now = self.clock()
        rows = [row for row in rows if not row["stale"]]
        own_projects = (GLOBAL, request.project)
        residents = sorted(
            (
                row
                for row in rows
                if row["resident"] and not row["dormant"] and row["project"] in own_projects
            ),
            key=lambda row: (-row["updated"], row["id"]),
        )[:PIN_LIMIT]
        paths = {
            p.replace("\\", "/").casefold()
            for p in [*request.touched_paths, *request.open_files, request.current_file]
            if p
        }
        omitted = Counter()
        dynamic = []
        evidence = [
            request.current_file,
            *request.touched_paths[-5:],
            *request.open_files[:3],
            *request.symbols[-5:],
            *request.recent_turns[-4:],
        ]
        vector_scores = _vector_scores(rows, semantic)
        for row, score in rank(rows, request.query, evidence, vector_scores):
            content = json.loads(row["content"])
            other_project = row["project"] not in own_projects
            if other_project and (row["dormant"] or content["kind"] not in ("skill", "experience")):
                continue
            threshold = 0.8 if row["dormant"] else 0.70 if other_project else 0.45
            if (row["resident"] and not other_project) or score < threshold:
                continue
            if row["source_thread"] == request.thread and now - row["updated"] < 1800:
                omitted["same_thread"] += 1
                continue
            if paths.intersection(
                p.replace("\\", "/").casefold() for p in content.get("paths", ())
            ):
                omitted["duplicate"] += 1
                continue
            if (
                row["last_injected"] is not None
                and now - row["last_injected"] < 120
                and score < 0.75
            ):
                omitted["cooldown"] += 1
                continue
            dynamic.append((row, score))
        inventory = (
            f"Memory inventory: {len(rows)} entries. Use memories_recall for details."
            if rows
            else ""
        )
        hints = [
            f"[id:{row['id']}] {json.loads(row['content'])['l0'][:80]}" for row, _ in dynamic[4:7]
        ]
        if hints:
            inventory += " Other matches: " + "; ".join(hints)
        inventory = truncate_text_to_token_budget(inventory, request.token_budget // 4, marker="")
        parts = [inventory] if inventory else []
        entries = []
        available = request.token_budget - sum(estimate_text_tokens(part) + 1 for part in parts)
        for source, group, cap in (
            ("resident", [(row, 1.0) for row in residents], 3200),
            ("dynamic", dynamic[:4], 1800),
        ):
            budget = min(cap // 4, available)
            for index, (row, score) in enumerate(group):
                content = json.loads(row["content"])
                prefix = f"[{row['priority']}|{source}] "
                share = budget // (len(group) - index)
                prefix_tokens = estimate_text_tokens(prefix)
                if share <= prefix_tokens + 1:
                    omitted["budget"] += len(group) - index
                    break
                title = " ".join(content["l0"].split())[:200]
                tier = "l0"
                title = truncate_text_to_token_budget(title, share - prefix_tokens - 1, marker="")
                line = prefix + title
                remaining = share - estimate_text_tokens(line) - 2
                preferred = "l2" if source == "dynamic" and score >= 0.75 else "l1"
                if remaining > 0 and content.get(preferred):
                    detail = truncate_text_to_token_budget(
                        " ".join(content[preferred].split()), remaining, marker=""
                    )
                    if detail:
                        line += ": " + detail
                        tier = preferred
                parts.append(line)
                used = estimate_text_tokens(line) + 1
                budget -= used
                available -= used
                entries.append(
                    {
                        "id": row["id"],
                        "tier": tier,
                        "source": source,
                        "score": round(score, 3),
                        "kind": content["kind"],
                        "project": row["project"] or None,
                    }
                )
        omitted["budget"] += max(0, len(dynamic) - 4)
        text = "\n".join(parts)
        return {
            "id": uuid.uuid4().hex,
            "version": 2,
            "text": text,
            "entries": entries,
            "estimated_tokens": estimate_text_tokens(text),
            "omissions": dict(+omitted),
            "query_hash": hashlib.sha256(request.query.encode()).hexdigest(),
            "ranking": "hybrid" if vector_scores else "lexical",
        }

    @staticmethod
    def _completed(db, key):
        previous = db.execute(
            "SELECT changes,reversed,evidence FROM turn_writes WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)",
            key,
        ).fetchone()
        if previous:
            result = {
                "status": "reversed" if previous["reversed"] else "completed",
                "ids": list(json.loads(previous["changes"])),
            }
            evidence = json.loads(previous["evidence"])
            if "source" in evidence:
                result.update(expired=evidence["expired"], expired_turn=evidence["expired_turn"])
            return result

    def completed(self, owner, request):
        key = self._turn_key(owner, request)
        with self._connection() as db:
            previous = self._completed(db, key)
            if not previous:
                self._load_snapshot(db, key, request.snapshot_id)
            return previous

    def import_status(self, owner, project, turns):
        results = []
        with self._connection() as db:
            for thread, turn in turns:
                key = (owner, project, thread, turn, 1)
                result = self._completed(db, key)
                if result is None:
                    job = db.execute(
                        "SELECT status FROM extraction_jobs WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)",
                        key,
                    ).fetchone()
                    status = "missing" if job is None else job["status"]
                    result = {"status": status, "ids": []}
                results.append(result)
        return results

    def unimported_codex_turns(self, owner, turns):
        available = []
        with self._connection() as db:
            for project, session, turn in turns:
                imported = (owner, project, f"import:codex:{session}", turn, 1)
                if self._completed(db, imported):
                    continue
                ids = (f"import:codex:{session}", f"codex:{session}")
                args = (owner, project, turn, *ids)
                if db.execute(
                    """SELECT 1 FROM extraction_jobs WHERE owner=? AND project=? AND turn=?
                       AND thread IN (?,?) AND status IN ('pending','running','cancelled')""",
                    args,
                ).fetchone():
                    continue
                if db.execute(
                    """SELECT 1 FROM turn_writes WHERE owner=? AND project=? AND turn=?
                       AND thread IN (?,?) AND (reversed=1 OR changes<>'{}')""",
                    args,
                ).fetchone():
                    continue
                available.append((project, session, turn))
        return available

    def latest_turn_context(self, owner, project, thread, before_turn):
        with self._connection() as db:
            row = db.execute(
                """SELECT w.turn, w.revision, w.changes, s.id, s.payload
                   FROM turn_writes w LEFT JOIN snapshots s USING(owner,project,thread,turn,revision)
                   WHERE w.owner=? AND w.project=? AND w.thread=? AND w.turn<>? AND w.reversed=0
                   ORDER BY w.rowid DESC LIMIT 1""",
                (owner, project, thread, before_turn),
            ).fetchone()
            if row is None:
                return None
            snapshot = json.loads(row["payload"]) if row["payload"] else {}
            ids = [entry["id"] for entry in snapshot.get("entries", ())]
            ids.extend(
                memory_id
                for memory_id, change in json.loads(row["changes"]).items()
                if change["previous"] is None
            )
            return {
                "turn": row["turn"],
                "revision": row["revision"],
                "snapshot_id": row["id"],
                "target_ids": list(dict.fromkeys(ids)),
            }

    def memory_titles(self, owner, ids):
        placeholders = ",".join("?" for _ in ids)
        with self._connection() as db:
            return [
                row["title"]
                for row in db.execute(
                    f"SELECT json_extract(content, '$.l0') AS title FROM memory WHERE owner=? AND id IN ({placeholders})",
                    (owner, *ids),
                )
            ]

    def enqueue_job(self, owner, request, payload_dict):
        key = self._turn_key(owner, request)
        now = self.clock()
        with self._connection(write=True) as db:
            previous = self._completed(db, key)
            if previous:
                return previous
            snapshot = self._load_snapshot(db, key, request.snapshot_id)
            if snapshot:
                self._record_injection(db, key, snapshot)
            db.execute(
                """INSERT INTO extraction_jobs(owner,project,thread,turn,revision,payload,created,updated)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(owner,project,thread,turn,revision) DO UPDATE SET
                       payload=excluded.payload, status='pending', error='', updated=excluded.updated
                   WHERE extraction_jobs.status='failed'""",
                (*key, _dump(payload_dict), now, now),
            )
            return {"status": "queued", "ids": []}

    def pending_jobs(self, limit=100, *, scope=None):
        conditions = "status IN ('pending','running')"
        if scope is not None:
            conditions += " AND owner=? AND project=?"
        with self._connection() as db:
            return [
                dict(row)
                for row in db.execute(
                    f"SELECT * FROM extraction_jobs WHERE {conditions} ORDER BY created,rowid LIMIT ?",
                    (*(scope or ()), limit),
                )
            ]

    def pending_job_scopes(self):
        with self._connection() as db:
            return [
                tuple(row)
                for row in db.execute(
                    "SELECT DISTINCT owner,project FROM extraction_jobs WHERE status IN ('pending','running')"
                )
            ]

    def mark_job(self, owner, project, thread, turn, revision, status, error="", *, attempts=None):
        with self._connection(write=True) as db:
            row = db.execute(
                """UPDATE extraction_jobs SET status=?, error=?, updated=?,
                       attempts=attempts+(?='running'), payload=CASE WHEN ?='running' THEN payload ELSE '{}' END
                   WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)
                       AND status IN ('pending','running') AND (? IS NULL OR attempts=?)
                   RETURNING attempts""",
                (
                    status,
                    error,
                    self.clock(),
                    status,
                    status,
                    owner,
                    project,
                    thread,
                    turn,
                    revision,
                    attempts,
                    attempts,
                ),
            ).fetchone()
            return row["attempts"] if row else None

    def job_counts(self, owner):
        with self._connection() as db:
            pending, failed = db.execute(
                """SELECT count(*) FILTER (WHERE status IN ('pending','running')),
                          count(*) FILTER (WHERE status='failed') FROM extraction_jobs WHERE owner=?""",
                (owner,),
            ).fetchone()
            return {"pending": pending, "failed": failed}

    def _compact(self, db, owner, project, file_count):
        budgets = (
            (20, 10, 5)
            if file_count is not None and file_count <= 500
            else ((50, 30, 15) if file_count is not None and file_count > 5000 else (35, 20, 10))
        )
        rows = db.execute(
            """SELECT id,content FROM memory WHERE owner=? AND project=? AND dormant=0
               AND managed=0 AND priority<>'P0' ORDER BY priority,utility DESC,updated DESC,id""",
            (owner, project),
        )
        counts = Counter()
        limits = dict(zip(("memory", "skill", "experience"), budgets, strict=True))
        dormant = []
        for row in rows:
            kind = json.loads(row["content"])["kind"]
            if kind in limits:
                counts[kind] += 1
                if counts[kind] > limits[kind]:
                    dormant.append((row["id"],))
        db.executemany("UPDATE memory SET dormant=1 WHERE id=?", dormant)

    def related(self, owner, project, candidate, semantic=None):
        with self._connection() as db:
            rows = [
                row
                for row in self._visible(db, owner, project, "workspace")
                if json.loads(row["content"])["kind"] == candidate.kind
            ]
            now = self.clock()
            vectors = _vector_scores(rows, semantic or {})
            return [
                {
                    "id": row["id"],
                    "version": row["version"],
                    "state": _state(row, now),
                    "managed": bool(row["managed"]),
                    "l0": content["l0"],
                    "l1": content["l1"],
                    "l2": content["l2"][:800],
                }
                for row, score in rank(rows, f"{candidate.l0} {candidate.anchor}", vectors=vectors)[
                    :5
                ]
                if score >= 0.3
                for content in [json.loads(row["content"])]
            ]

    def complete(
        self,
        owner,
        request,
        candidates,
        plans=None,
        artifacts=(),
        invalidated=(),
        *,
        reaction=None,
        job_attempt=None,
    ):
        key = self._turn_key(owner, request)
        with self._connection(write=True) as db:
            now = self.clock()
            if (
                job_attempt is not None
                and not db.execute(
                    """SELECT 1 FROM extraction_jobs WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)
                   AND status='running' AND attempts=?""",
                    (*key, job_attempt),
                ).fetchone()
            ):
                raise KeyError(request.turn)
            previous = self._completed(db, key)
            if previous:
                return previous
            if db.execute(
                "SELECT 1 FROM turn_writes WHERE (owner,project,thread,turn)=(?,?,?,?) AND reversed=0",
                key[:4],
            ).fetchone():
                raise ValueError(
                    "Reverse the previous turn revision before completing another revision"
                )
            snapshot = self._load_snapshot(db, key, request.snapshot_id)
            invalidations = {}
            for entry in invalidated:
                if not isinstance(entry, dict):
                    continue
                memory_id, reason = entry.get("id"), entry.get("reason")
                if (
                    not isinstance(memory_id, str)
                    or not isinstance(reason, str)
                    or not reason.strip()
                ):
                    continue
                row = db.execute(
                    """SELECT * FROM memory WHERE id=? AND owner=? AND project=?
                       AND managed=0 AND priority<>'P0' AND stale=0""",
                    (memory_id, owner, request.project),
                ).fetchone()
                if row:
                    invalidations.setdefault(memory_id, (row, reason.strip()[:300]))
            changes = {}
            occurred_at = getattr(request, "occurred_at", None)
            expired = 0
            seen = set()
            for index, candidate in enumerate(candidates[:6]):
                priority = classify(candidate)
                content = candidate.model_dump()
                title = _key(candidate.l0)
                identity = (candidate.kind, title)
                if priority is None or identity in seen:
                    continue
                seen.add(identity)
                experience = (
                    candidate.kind == "skill"
                    and candidate.evidence == "resolved_outcome"
                    and request.verification in ("success", "recovered")
                )
                if (
                    candidate.kind == "skill"
                    and candidate.evidence == "resolved_outcome"
                    and not experience
                ):
                    if request.verification == "failure":
                        continue
                    priority = "P2"
                if occurred_at is not None and occurred_at + TTL[priority] <= now:
                    expired += 1
                    continue
                matching = db.execute(
                    "SELECT * FROM memory WHERE owner=? AND project=? AND title_key=? ORDER BY updated DESC",
                    (owner, request.project, title),
                ).fetchall()
                matches = [
                    item
                    for item in matching
                    if item["id"] not in invalidations
                    and json.loads(item["content"])["kind"]
                    == ("experience" if experience else candidate.kind)
                ]
                previous = next(
                    (
                        item
                        for item in matches
                        if not item["managed"]
                        and item["priority"] != "P0"
                        and not item["stale"]
                        and len(candidate.l2) >= len(json.loads(item["content"])["l2"]) * 0.70
                    ),
                    None,
                )
                plan = (plans or {}).get(index)
                restoring = False
                if plan:
                    action, target, merged = plan
                    current = (
                        db.execute(
                            """SELECT * FROM memory WHERE id=? AND owner=? AND project=? AND version=?""",
                            (target["id"], owner, request.project, target["version"]),
                        ).fetchone()
                        if target and target["id"] not in invalidations
                        else None
                    )
                    previous = None
                    if action == "skip" and current is not None:
                        continue
                    if (
                        action in ("merge", "restore")
                        and current is not None
                        and not current["managed"]
                        and current["priority"] != "P0"
                        and (
                            _state(current, now) != "active"
                            if action == "restore"
                            else not current["stale"]
                        )
                        and len(merged.l2) >= len(json.loads(current["content"])["l2"]) * 0.70
                    ):
                        previous = current
                        content = merged.model_dump()
                        restoring = action == "restore"
                if any(
                    _key(json.loads(item["content"])["l2"]) == _key(candidate.l2)
                    and not (restoring and item["id"] == previous["id"])
                    for item in matches
                ):
                    continue
                if experience:
                    content["kind"] = "experience"
                if previous is None:
                    memory_id = self._insert(
                        db,
                        owner,
                        request.project,
                        content,
                        priority,
                        request.thread,
                        occurred_at,
                    )
                    changes[memory_id] = {"previous": None, "version": memory_id}
                    continue
                memory_id = previous["id"]
                priority = min(priority, previous["priority"])
                if memory_id in changes or (
                    occurred_at is not None and previous["updated"] > occurred_at
                ):
                    continue
                updated = now if occurred_at is None else occurred_at
                expires = _expiry(priority, updated)
                if occurred_at is not None and previous["expires"] is not None:
                    expires = max(expires, previous["expires"])
                version = uuid.uuid4().hex
                changes[memory_id] = {
                    "previous": dict(previous),
                    "version": version,
                }
                db.execute(
                    """UPDATE memory SET content=?,title_key=?,priority=?,expires=?,dormant=0,stale=0,meta=?,updated=?,
                       source_thread=?,version=? WHERE id=?""",
                    (
                        _dump(content),
                        _key(content["l0"]),
                        priority,
                        expires,
                        _restored_meta(previous, now),
                        updated,
                        request.thread,
                        version,
                        memory_id,
                    ),
                )
            superseded_by = next(iter(changes), None)
            if request.trajectory is not None:
                content = request.trajectory.model_dump()
                trajectory = self._insert(db, owner, request.project, content, "P2", request.thread)
                for target in changes:
                    db.execute(
                        "INSERT INTO lineage VALUES (?,?,?)", (trajectory, target, "derived_from")
                    )
                changes[trajectory] = {"previous": None, "version": trajectory}
            for artifact in artifacts:
                memory_id = self._insert(
                    db, owner, request.project, artifact.model_dump(), "P2", request.thread
                )
                db.execute("UPDATE memory SET managed=1 WHERE id=?", (memory_id,))
                changes[memory_id] = {"previous": None, "version": memory_id}
            for memory_id, (row, reason) in invalidations.items():
                meta = json.loads(row["meta"])
                meta.update(invalidated_at=now, invalidated_reason=reason)
                if superseded_by:
                    meta["superseded_by"] = superseded_by
                version = uuid.uuid4().hex
                db.execute(
                    "UPDATE memory SET stale=1,dormant=1,meta=?,updated=?,version=? WHERE id=?",
                    (_dump(meta), now, version, memory_id),
                )
                changes[memory_id] = {"previous": dict(row), "version": version}
            if snapshot:
                self._record_injection(db, key, snapshot)
            if request.verification != "unknown":
                outcome = (
                    "verified_failure" if request.verification == "failure" else "verified_success"
                )
                # Verification describes this turn's results. Recalled experiences need their own feedback.
                for memory_id in changes:
                    row = db.execute(
                        "SELECT * FROM memory WHERE id=? AND owner=?", (memory_id, owner)
                    ).fetchone()
                    if row and json.loads(row["content"])["kind"] == "experience":
                        db.execute(
                            "INSERT OR IGNORE INTO events(memory_id,project,thread,turn,revision,kind,created) VALUES (?,?,?,?,?,?,?)",
                            (memory_id, *key[1:], outcome, now),
                        )
                        self._update_outcome(db, row, outcome)
            evidence = {"verification": request.verification, "checks": request.checks, "time": now}
            result = {"status": "completed", "ids": list(changes)}
            if occurred_at is not None:
                result.update(expired=expired, expired_turn=occurred_at + TTL["P1"] <= now)
                evidence.update(
                    source=request.source,
                    occurred_at=occurred_at,
                    expired=result["expired"],
                    expired_turn=result["expired_turn"],
                )
            db.execute(
                """INSERT INTO turn_writes(owner,project,thread,turn,revision,changes,evidence)
                   VALUES (?,?,?,?,?,?,?)""",
                (*key, _dump(changes), _dump(evidence)),
            )
            if reaction:
                context, kind = reaction
                previous_key = (*key[:3], context["turn"], context["revision"])
                self._feedback(db, previous_key, context["snapshot_id"], context["target_ids"], kind)
            if changes:
                self._compact(db, owner, request.project, request.project_file_count)
            return result

    @staticmethod
    def _load_snapshot(db, key, snapshot_id):
        if not snapshot_id:
            return None
        row = db.execute(
            "SELECT payload FROM snapshots WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?) AND id=?",
            (*key, snapshot_id),
        ).fetchone()
        if not row:
            raise KeyError(snapshot_id)
        return json.loads(row["payload"])

    def acknowledge(self, owner, request):
        key = self._turn_key(owner, request)
        with self._connection(write=True) as db:
            previous = self._completed(db, key)
            if previous and previous["status"] == "reversed":
                raise ValueError("This turn revision was reversed")
            return self._record_injection(
                db, key, self._load_snapshot(db, key, request.snapshot_id)
            )

    def _record_injection(self, db, key, snapshot):
        now = self.clock()
        acknowledged = 0
        for entry in snapshot["entries"]:
            row = db.execute(
                "SELECT priority,expires FROM memory WHERE id=? AND owner=?", (entry["id"], key[0])
            ).fetchone()
            if row is None:
                continue
            inserted = 0
            for kind in ("recalled", "injected"):
                inserted = db.execute(
                    "INSERT OR IGNORE INTO events(memory_id,project,thread,turn,revision,kind,created) VALUES (?,?,?,?,?,?,?)",
                    (entry["id"], *key[1:], kind, now),
                ).rowcount
            if not inserted:
                continue
            acknowledged += 1
            expires = row["expires"]
            if row["priority"] in WEAK_TTL:
                expires = max(expires or 0, now + WEAK_TTL[row["priority"]])
            db.execute(
                "UPDATE memory SET last_injected=?,expires=? WHERE id=?",
                (now, expires, entry["id"]),
            )
        return acknowledged

    def feedback(self, owner, request):
        key = self._turn_key(owner, request)
        with self._connection(write=True) as db:
            affected = self._feedback(db, key, request.snapshot_id, request.ids, request.kind)
            if affected is None:
                raise KeyError(request.turn)
            return affected

    def _feedback(self, db, key, snapshot_id, ids, kind):
        journal = db.execute(
            "SELECT changes,reversed FROM turn_writes WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)",
            key,
        ).fetchone()
        if not journal or journal["reversed"]:
            return None
        snapshot = self._load_snapshot(db, key, snapshot_id)
        entries = (snapshot or {}).get("entries", ())
        eligible = {entry["id"] for entry in entries}
        eligible.update(json.loads(journal["changes"]))
        related_projects = [entry["project"] for entry in entries if entry.get("project")]
        rows = self._visible(db, *key[:2], shared_projects=related_projects)
        affected = []
        for row in rows:
            if row["id"] not in eligible or row["id"] not in ids:
                continue
            result = db.execute(
                "INSERT OR IGNORE INTO events(memory_id,project,thread,turn,revision,kind,created) VALUES (?,?,?,?,?,?,?)",
                (row["id"], *key[1:], kind, self.clock()),
            )
            if result.rowcount:
                self._update_outcome(db, row, kind)
                affected.append(row["id"])
        return affected

    def _update_outcome(self, db, row, kind=None, *, preserve_lifecycle=False):
        events = db.execute(
            "SELECT * FROM events WHERE memory_id=? AND active=1", (row["id"],)
        ).fetchall()
        positives = [event for event in events if event["kind"] in POSITIVE]
        independent = len(
            {
                (event["project"], event["thread"], event["turn"])
                for event in positives
                if event["kind"] == "user_confirmed"
            }
        )
        negative = sum(event["kind"] in NEGATIVE for event in events)
        positive = len(positives)
        total = positive + 1.5 * negative
        utility = (positive - 1.5 * negative) / total if total else 0
        priority, dormant, expires = row["priority"], row["dormant"], row["expires"]
        if not preserve_lifecycle and not row["managed"] and priority != "P0":
            content = json.loads(row["content"])
            priority = (
                "P1"
                if independent >= 2 and not negative
                else (
                    "P2"
                    if negative and negative / (positive + negative) >= 0.34
                    else "P1"
                    if content.get("durability") == "durable"
                    and content.get("confidence", 0) >= 0.75
                    else "P2"
                )
            )
            if negative and negative >= positive:
                dormant = 1
            elif (
                kind in POSITIVE
                or kind is None
                and row["expires"]
                and row["expires"] > self.clock()
            ):
                dormant = 0
            if kind in POSITIVE and not negative:
                expires = _expiry(priority, self.clock())
        last_injected = max((e["created"] for e in events if e["kind"] == "injected"), default=None)
        db.execute(
            "UPDATE memory SET priority=?,dormant=?,utility=?,expires=?,last_injected=? WHERE id=?",
            (priority, 1 if row["stale"] else dormant, utility, expires, last_injected, row["id"]),
        )

    def reverse(self, owner, request, *, memory_id=None):
        key = self._turn_key(owner, request)
        with self._connection(write=True) as db:
            journal = db.execute(
                "SELECT changes,reversed FROM turn_writes WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)",
                key,
            ).fetchone()
            if memory_id is not None:
                row = db.execute(
                    "SELECT version FROM memory WHERE id=? AND owner=? AND project=?",
                    (memory_id, owner, request.project),
                ).fetchone()
                change = json.loads(journal["changes"]).get(memory_id) if journal else None
                if row is None or change is None:
                    raise KeyError(memory_id)
                if journal["reversed"] or row["version"] != change["version"]:
                    raise ValueError("This memory no longer has the selected turn revision")
            job = db.execute(
                """UPDATE extraction_jobs SET status='cancelled', payload='{}', error='', updated=?
                   WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?) AND status<>'cancelled'""",
                (self.clock(), *key),
            )
            if journal and journal["reversed"]:
                return {"reversed": False, "preserved": []}
            if journal is None:
                known = db.execute(
                    "SELECT 1 FROM snapshots WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)",
                    key,
                ).fetchone()
                if not known and not job.rowcount:
                    return {"reversed": False, "preserved": []}
                db.execute(
                    "INSERT INTO turn_writes(owner,project,thread,turn,revision,changes,reversed) VALUES (?,?,?,?,?,'{}',1)",
                    key,
                )
            rows = {row["id"]: row for row in self._visible(db, owner, request.project)}
            reversed_versions = {
                change["version"]: change["previous"]
                for record in db.execute(
                    "SELECT changes FROM turn_writes WHERE owner=? AND project=? AND reversed=1",
                    (owner, request.project),
                )
                for change in json.loads(record["changes"]).values()
            }
            preserved = []
            restored_invalidations = set()
            for memory_id, change in (json.loads(journal["changes"]) if journal else {}).items():
                row = rows.get(memory_id)
                if row is None:
                    continue
                if row["version"] != change["version"]:
                    preserved.append(memory_id)
                    continue
                previous = change["previous"]
                while previous is not None and previous["version"] in reversed_versions:
                    previous = reversed_versions[previous["version"]]
                if previous is None:
                    db.execute("DELETE FROM memory WHERE id=?", (memory_id,))
                else:
                    if row["stale"]:
                        restored_invalidations.add(memory_id)
                    previous = {"stale": 0, "meta": "{}", **previous}
                    fields = (
                        "content",
                        "title_key",
                        "priority",
                        "expires",
                        "dormant",
                        "stale",
                        "meta",
                        "updated",
                        "source_thread",
                        "version",
                    )
                    db.execute(
                        f"UPDATE memory SET {','.join(field + '=?' for field in fields)} WHERE id=?",
                        (*[previous[field] for field in fields], memory_id),
                    )
            affected = db.execute(
                """UPDATE events SET active=0 WHERE (project,thread,turn,revision)=(?,?,?,?) AND active=1
                   AND memory_id IN (SELECT id FROM memory WHERE owner=?)
                   RETURNING memory_id""",
                (*key[1:], owner),
            ).fetchall()
            for memory_id in {row["memory_id"] for row in affected}:
                row = db.execute("SELECT * FROM memory WHERE id=?", (memory_id,)).fetchone()
                self._update_outcome(
                    db, row, preserve_lifecycle=memory_id in restored_invalidations
                )
            db.execute(
                "UPDATE turn_writes SET reversed=1 WHERE (owner,project,thread,turn,revision)=(?,?,?,?,?)",
                key,
            )
            return {"reversed": True, "preserved": preserved}
