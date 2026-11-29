"""Operational ledger; deliberately outside the proof journal hash chain."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path


class RequestConflict(ValueError):
    pass


class JobLedger:
    def __init__(self, path: str | Path):
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("""CREATE TABLE IF NOT EXISTS operations (
            operation_id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
            body_hash TEXT NOT NULL, workspace TEXT NOT NULL,
            operation TEXT NOT NULL, phase TEXT NOT NULL, response TEXT NOT NULL
        )""")
        columns = {row['name'] for row in self.conn.execute('PRAGMA table_info(operations)')}
        for column in ('formal_json', 'cycle_json', 'intake_json', 'research_json', 'refinement_json', 'bounded_json'):
            if column not in columns:
                self.conn.execute(f'ALTER TABLE operations ADD COLUMN {column} TEXT')
        if 'request_body' not in columns:
            self.conn.execute('ALTER TABLE operations ADD COLUMN request_body BLOB')
        from .bounded_ledger import create_tables
        create_tables(self.conn)

    def submit(self, request: dict) -> tuple[dict, bool]:
        body = json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(body).hexdigest()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT * FROM operations WHERE request_id=?", (request["request_id"],)).fetchone()
            if row:
                if row["body_hash"] != digest:
                    raise RequestConflict("request_id reused with different body")
                result = self._decode(row)
                created = False
            else:
                operation_id = str(uuid.uuid4())
                result = {"operation_id": operation_id, "phase": "submitted", "transport_status": "accepted"}
                if request["operation"] in {"proof-cycle", "proof-cycle-selected", "parent-refine",'bounded-refine'}:
                    result["proof_id"] = request["arguments"]["proof"]
                self.conn.execute("INSERT INTO operations (operation_id, request_id, body_hash, workspace, operation, phase, response, request_body) VALUES (?,?,?,?,?,?,?,?)", (
                    operation_id, request["request_id"], digest, request["workspace"],
                    request["operation"], "submitted", json.dumps(result, sort_keys=True), body,
                ))
                created = True
            self.conn.execute("COMMIT")
            return result, created
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict:
        return json.loads(row["response"])

    def update(self, operation_id: str, response: dict) -> None:
        self.conn.execute("UPDATE operations SET phase=?, response=? WHERE operation_id=?", (
            response["phase"], json.dumps(response, sort_keys=True), operation_id,
        ))

    def get(self, operation_id: str, workspace: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM operations WHERE operation_id=? AND workspace=?", (operation_id, workspace)).fetchone()
        return self._decode(row) if row else None

    def formal_state(self, operation_id: str) -> dict:
        row = self.conn.execute('SELECT formal_json FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
        return json.loads(row['formal_json']) if row and row['formal_json'] else {}

    def save_formal(self, operation_id: str, state: dict) -> None:
        self.conn.execute('UPDATE operations SET formal_json=? WHERE operation_id=?',
                          (json.dumps(state, sort_keys=True, allow_nan=False), operation_id))

    def cycle_state(self, operation_id: str) -> dict:
        row = self.conn.execute('SELECT cycle_json FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
        return json.loads(row['cycle_json']) if row and row['cycle_json'] else {}

    def save_cycle(self, operation_id: str, state: dict) -> None:
        self.conn.execute('UPDATE operations SET cycle_json=? WHERE operation_id=?',
            (json.dumps(state, sort_keys=True, allow_nan=False), operation_id))

    def active_cycle(self, proof_id: str, workspace: str, *, excluding_request_id: str | None = None) -> dict | None:
        # Operational deduplication only while a cycle is in flight.
        rows = self.conn.execute("SELECT request_id, response FROM operations WHERE workspace=? AND operation IN ('proof-cycle','proof-cycle-selected','parent-refine') AND phase NOT IN ('finished','failed')", (workspace,)).fetchall()
        for row in rows:
            if row["request_id"] == excluding_request_id:
                continue
            result = json.loads(row["response"])
            if result.get("proof_id") == proof_id:
                return result
        return None

    def intake_state(self, operation_id: str) -> dict:
        row = self.conn.execute('SELECT intake_json FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
        return json.loads(row['intake_json']) if row and row['intake_json'] else {}

    def save_intake(self, operation_id: str, state: dict) -> None:
        changed = self.conn.execute('UPDATE operations SET intake_json=? WHERE operation_id=?',
            (json.dumps(state, sort_keys=True, allow_nan=False), operation_id)).rowcount
        if changed != 1:
            raise ValueError('intake requires a durably admitted operation')

    def research_state(self, operation_id: str) -> dict:
        row = self.conn.execute('SELECT research_json FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
        return json.loads(row['research_json']) if row and row['research_json'] else {}

    def refinement_state(self, operation_id: str) -> dict:
        row = self.conn.execute('SELECT refinement_json FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
        return json.loads(row['refinement_json']) if row and row['refinement_json'] else {}

    def save_refinement(self, operation_id: str, state: dict) -> None:
        changed = self.conn.execute('UPDATE operations SET refinement_json=? WHERE operation_id=?',
            (json.dumps(state, sort_keys=True, allow_nan=False), operation_id)).rowcount
        if changed != 1:
            raise ValueError('refinement requires a durably admitted operation')

    def save_research(self, operation_id: str, state: dict) -> None:
        changed = self.conn.execute('UPDATE operations SET research_json=? WHERE operation_id=?',
            (json.dumps(state, sort_keys=True, allow_nan=False), operation_id)).rowcount
        if changed != 1:
            raise ValueError('research requires a durably admitted operation')
