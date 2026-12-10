"""Frame counters, local SQLite measurements and explicit quality assessments."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4

from .providers import DEFAULT_DELEGATE
from .quality import Assessment

WORK_KINDS = ("delegation", "native_direct", "analysis")
WORK_KIND_PARAMS = ",".join("?" for _ in WORK_KINDS)


@dataclass
class Frames:
    sent_bytes: int = 0
    received_bytes: int = 0
    sent_frames: int = 0
    received_frames: int = 0

    def add(self, direction, size, *, frame=True):
        if direction == "sent":
            self.sent_bytes += size
            self.sent_frames += int(frame)
        else:
            self.received_bytes += size
            self.received_frames += int(frame)

    def breakdown(self, sent_payload=0, received_payload=0):
        def side(total, payload):
            return {"frame_bytes": total, "payload_bytes": payload,
                    "overhead_bytes": total - payload if 0 <= payload <= total else None}
        return {**asdict(self), "source": "stdio_utf8", "evidence": "measured",
                "sent": side(self.sent_bytes, sent_payload),
                "received": side(self.received_bytes, received_payload)}


def identifier(value):
    if not isinstance(value, str) or UUID(hex=value).hex != value:
        raise ValueError("invalid opaque identifier")
    return value


def token_record(usage, source):
    return {"source": source, "evidence": "unavailable"} if usage is None else {
        "source": source, "readings": asdict(usage),
    }


class Store:
    """Application measurements and separately registered assessments."""

    def __init__(self, path: Path, *, readonly=False, existing=False):
        if readonly:
            self.db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)
            return
        flags = os.O_WRONLY | os.O_NOFOLLOW
        if not existing:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags |= os.O_CREAT
        fd = os.open(path, flags, 0o600)
        try:
            if os.fstat(fd).st_mode & 0o077:
                raise ValueError("measurement database must be private (0600)")
        finally:
            os.close(fd)
        if existing:
            self.db = sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True)
            return
        self.db = sqlite3.connect(path)
        with self.db:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS measurements (
                    seq INTEGER PRIMARY KEY,
                    run TEXT NOT NULL, connection TEXT NOT NULL,
                    condition TEXT, work TEXT, kind TEXT NOT NULL,
                    observed_at TEXT NOT NULL, metrics TEXT NOT NULL
                )
            """)
            self.db.execute("""
                CREATE INDEX IF NOT EXISTS measurement_scope
                ON measurements(run, condition, work)
            """)

    def check_append(self, run, connection, condition, work, kind):
        # Exercise the real write path, including journal creation, without keeping a row.
        if self.db.in_transaction:
            raise ValueError("measurement transaction already active")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._insert(run, connection, condition, work, kind, {})
        finally:
            self.db.rollback()

    def append(self, run, connection, condition, work, kind, metrics):
        with self.db:
            self._insert(run, connection, condition, work, kind, metrics)

    def _insert(self, run, connection, condition, work, kind, metrics):
        self.db.execute(
            "INSERT INTO measurements VALUES (NULL,?,?,?,?,?,?,?)",
            (identifier(run), identifier(connection), condition,
             identifier(work) if work is not None else None, kind,
             datetime.now(timezone.utc).isoformat(), json.dumps(metrics, allow_nan=False)),
        )

    def record_quality(self, work, assessment: Assessment):
        work = identifier(work)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute(
                f"SELECT 1 FROM measurements WHERE work=? AND kind IN ({WORK_KIND_PARAMS}) LIMIT 1",
                (work, *WORK_KINDS),
            ).fetchone() is None:
                return False
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS quality_assessments (
                    work TEXT PRIMARY KEY NOT NULL, rating TEXT NOT NULL,
                    reviewer TEXT NOT NULL, reason TEXT, rework_count INTEGER
                )
            """)
            self.db.execute("""
                INSERT INTO quality_assessments (work, rating, reviewer, reason, rework_count)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(work) DO UPDATE SET rating=excluded.rating, reviewer=excluded.reviewer,
                    reason=excluded.reason, rework_count=excluded.rework_count
            """, (work, assessment.rating, assessment.reviewer, assessment.reason, assessment.rework_count))
        return True

    def read(self, run=None, *, connection=None, work=None, kinds=None, newest_first=False, limit=None,
             include_quality=False, provider=None):
        columns = "m.connection,m.condition,m.work,m.kind,m.observed_at,m.metrics"
        source = "measurements AS m"
        args = []
        if include_quality and self.db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='quality_assessments'"
        ).fetchone():
            columns += ",q.rating,q.reviewer,q.reason,q.rework_count"
            source += f" LEFT JOIN quality_assessments AS q ON q.work=m.work AND m.kind IN ({WORK_KIND_PARAMS})"
            args.extend(WORK_KINDS)
        sql = f"SELECT {columns} FROM {source} WHERE 1=1"
        if run is not None:
            sql += " AND m.run=?"
            args.append(identifier(run))
        if connection is not None:
            sql += " AND m.connection=?"
            args.append(identifier(connection))
        if work is not None:
            sql += " AND m.work=?"
            args.append(identifier(work))
        if kinds is not None:
            if kinds:
                sql += " AND m.kind IN (" + ",".join("?" for _ in kinds) + ")"
                args.extend(kinds)
            else:
                sql += " AND 0"
        if provider is not None:
            sql += " AND COALESCE(json_extract(m.metrics, '$.provider'), ?) = ?"
            args.extend((DEFAULT_DELEGATE, provider))
        sql += " ORDER BY m.observed_at DESC, m.seq DESC" if newest_first else " ORDER BY m.seq"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        rows = []
        for scope, condition, work_id, kind, observed, metrics, *quality in self.db.execute(sql, args):
            row = {"connection": scope, "condition": condition, "work_id": work_id,
                   "kind": kind, "observed_at": observed, "metrics": json.loads(metrics)}
            if include_quality:
                row["quality"] = Assessment(*quality) if quality and quality[0] is not None else None
            rows.append(row)
        return rows

    def close(self):
        self.db.close()


def new_id():
    return uuid4().hex


def workload_fingerprint(run, task, common):
    # Bind comparable task inputs without retaining their text.
    data = json.dumps(
        [identifier(run), task.instruction, task.success_criteria, common.context, common.constraints],
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(data.encode("utf-8")).hexdigest()
