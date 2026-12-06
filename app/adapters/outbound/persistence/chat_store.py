"""Durable conversations, separate from immutable analysis results."""

import json
import sqlite3
from contextlib import contextmanager
from uuid import uuid4

from app.domain.models import now


class ChatStore:
    def __init__(self, directory):
        self.database = directory / "analysis-chats.sqlite3"
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, source_key TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS messages (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, payload TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS chat_project ON conversations(project_id, created_at)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS chat_messages ON messages(conversation_id)")
            for identifier, payload in db.execute("SELECT id,payload FROM messages").fetchall():
                message = json.loads(payload)
                if message["status"] == "running":
                    message.update(
                        status="failed",
                        error="Der Server wurde während der Antwort neu gestartet. Bitte die Frage erneut stellen.",
                    )
                    db.execute(
                        "UPDATE messages SET payload=? WHERE id=?",
                        (json.dumps(message, ensure_ascii=False), identifier),
                    )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def conversations(self, project_id):
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM conversations WHERE project_id=? ORDER BY created_at DESC",
                    (project_id,),
                )
            ]

    def create(self, project_id, source_key, revision):
        value = {
            "id": str(uuid4()),
            "project_id": project_id,
            "source_key": source_key,
            "revision": revision,
            "created_at": now(),
        }
        with self.connect() as db:
            db.execute(
                "INSERT INTO conversations VALUES (:id,:project_id,:source_key,:revision,:created_at)",
                value,
            )
        return value

    def follow(self, identifier, source_key, revision):
        """A change made from this chat moves the chat along to the new revision."""
        with self.connect() as db:
            db.execute(
                "UPDATE conversations SET source_key=?, revision=? WHERE id=?",
                (source_key, revision, identifier),
            )

    def conversation(self, project_id, identifier):
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM conversations WHERE project_id=? AND id=?", (project_id, identifier)
            ).fetchone()
            if not row:
                raise ValueError("Dieser Chat gehört nicht zum ausgewählten Vergleich.")
            messages = [
                json.loads(item[0])
                for item in db.execute(
                    "SELECT payload FROM messages WHERE conversation_id=? ORDER BY rowid",
                    (identifier,),
                )
            ]
        return {**dict(row), "messages": messages}

    def message(self, project_id, identifier):
        with self.connect() as db:
            row = db.execute(
                "SELECT messages.payload FROM messages JOIN conversations ON conversations.id=messages.conversation_id WHERE conversations.project_id=? AND messages.id=?",
                (project_id, identifier),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_message(self, message):
        with self.connect() as db:
            owner = db.execute(
                "SELECT conversation_id FROM messages WHERE id=?", (message["id"],)
            ).fetchone()
            if owner and owner[0] != message["conversation_id"]:
                raise ValueError("Diese Anfragekennung gehört zu einem anderen Chat.")
            db.execute(
                "INSERT INTO messages(id,conversation_id,payload) VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                (
                    message["id"],
                    message["conversation_id"],
                    json.dumps(message, ensure_ascii=False),
                ),
            )
