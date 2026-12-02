import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from src.contracts import (
    Account,
    AccountId,
    AvitoMessage,
    AvitoThread,
    DemandCard,
    ExtractionField,
    FieldName,
    MissingProductRequest,
    ReportMetrics,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    account_id TEXT NOT NULL, thread_id TEXT NOT NULL, bitrix_deal_id INTEGER,
    PRIMARY KEY (account_id, thread_id)
);
CREATE TABLE IF NOT EXISTS bitrix_uncertain_creates (
    portal TEXT NOT NULL, origin TEXT NOT NULL,
    PRIMARY KEY (portal, origin)
);
CREATE TABLE IF NOT EXISTS bitrix_sync_state (
    account_id TEXT NOT NULL, thread_id TEXT NOT NULL, portal TEXT NOT NULL,
    deal_id INTEGER NOT NULL, snapshot TEXT NOT NULL, locked TEXT NOT NULL,
    PRIMARY KEY (account_id, thread_id),
    FOREIGN KEY (account_id, thread_id) REFERENCES threads (account_id, thread_id)
);
CREATE TABLE IF NOT EXISTS messages (
    account_id TEXT NOT NULL, thread_id TEXT NOT NULL, message_id TEXT NOT NULL,
    sent_at TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (account_id, thread_id, message_id),
    FOREIGN KEY (account_id, thread_id) REFERENCES threads (account_id, thread_id)
);
CREATE TABLE IF NOT EXISTS field_states (
    account_id TEXT NOT NULL, thread_id TEXT NOT NULL, name TEXT NOT NULL,
    value TEXT NOT NULL, source TEXT NOT NULL CHECK (source IN ('ai', 'manual')),
    manual_locked INTEGER NOT NULL CHECK (
        manual_locked = 0 OR (manual_locked = 1 AND source = 'manual')
    ),
    evidence_message_id TEXT,
    PRIMARY KEY (account_id, thread_id, name),
    FOREIGN KEY (account_id, thread_id) REFERENCES threads (account_id, thread_id)
);
CREATE TABLE IF NOT EXISTS missing_products (
    account_id TEXT NOT NULL, thread_id TEXT NOT NULL, product_key TEXT NOT NULL,
    product_name TEXT NOT NULL, requested_at TEXT NOT NULL, estimated_price_kopecks INTEGER,
    PRIMARY KEY (account_id, thread_id, product_key),
    FOREIGN KEY (account_id, thread_id) REFERENCES threads (account_id, thread_id)
);
"""


class Storage:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise RuntimeError("SQLite could not enable WAL")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            columns = {
                column[1] for column in db.execute("PRAGMA table_info(field_states)")
            }
            if "updated_at" not in columns:
                db.execute("ALTER TABLE field_states ADD COLUMN updated_at TEXT")
                db.execute(
                    "UPDATE field_states SET updated_at = ?",
                    (datetime.now(UTC).isoformat(),),
                )

            columns = {
                column[1]
                for column in db.execute("PRAGMA table_info(missing_products)")
            }
            if "evidence_quote" not in columns:
                db.execute(
                    "ALTER TABLE missing_products ADD COLUMN evidence_quote TEXT"
                )

    def ingest(
        self,
        thread: AvitoThread,
        card: DemandCard | None = None,
        missing: tuple[MissingProductRequest, ...] = (),
    ) -> None:
        key = (thread.account.account_id, thread.thread_id)
        if card is not None and (card.account, card.thread_id) != (
            thread.account,
            thread.thread_id,
        ):
            raise ValueError("card belongs to a different thread")
        if any(
            (item.account, item.thread_id) != (thread.account, thread.thread_id)
            for item in missing
        ):
            raise ValueError("missing product belongs to a different thread")
        with self.connect() as db:
            db.execute(
                "INSERT INTO threads VALUES (?, ?, NULL) ON CONFLICT DO NOTHING", key
            )
            db.executemany(
                "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (
                    (
                        *key,
                        msg.message_id,
                        msg.sent_at.isoformat(),
                        msg.author,
                        msg.text,
                    )
                    for msg in thread.messages
                ),
            )
            if card is not None:
                self._save_card(db, card)
            db.executemany(
                "INSERT INTO missing_products VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (
                    (
                        *key,
                        item.product_key,
                        item.product_name,
                        item.requested_at.isoformat(),
                        item.estimated_price_kopecks,
                        item.evidence_quote,
                    )
                    for item in missing
                ),
            )

    def save_card(self, card: DemandCard) -> None:
        with self.connect() as db:
            self._save_card(db, card)

    @staticmethod
    def _save_card(db: sqlite3.Connection, card: DemandCard) -> None:
        key = (card.account.account_id, card.thread_id)
        db.execute(
            """INSERT INTO threads VALUES (?, ?, ?)
            ON CONFLICT(account_id, thread_id) DO UPDATE SET
                bitrix_deal_id = COALESCE(excluded.bitrix_deal_id, threads.bitrix_deal_id)""",
            (*key, card.bitrix_deal_id),
        )
        for field in card.fields:
            Storage._save_field(db, key, field)

    @staticmethod
    def _save_field(
        db: sqlite3.Connection, key: tuple[str, str], field: ExtractionField
    ) -> int:
        return db.execute(
            """INSERT INTO field_states
                (account_id, thread_id, name, value, source, manual_locked,
                 evidence_message_id, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, thread_id, name) DO UPDATE SET
                value = excluded.value, source = excluded.source,
                manual_locked = excluded.manual_locked,
                evidence_message_id = excluded.evidence_message_id,
                updated_at = excluded.updated_at
            WHERE (excluded.source = 'manual' OR
                   (field_states.manual_locked = 0 AND field_states.source = 'ai'))
              AND (field_states.value IS NOT excluded.value OR
                   field_states.source IS NOT excluded.source OR
                   field_states.manual_locked IS NOT excluded.manual_locked OR
                   field_states.evidence_message_id IS NOT excluded.evidence_message_id)""",
            (
                *key,
                field.name,
                field.value,
                field.source,
                field.manual_locked,
                field.evidence_message_id,
                (field.updated_at or datetime.now(UTC)).isoformat(),
            ),
        ).rowcount

    def apply_manual_override(
        self,
        account_id: AccountId,
        thread_id: str | None,
        name: FieldName,
        value: str,
        *,
        deal_id: int | None = None,
    ) -> None:
        field = ExtractionField(
            name=name, value=value, source="manual", manual_locked=True
        )
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if thread_id is None:
                matches = db.execute(
                    "SELECT thread_id FROM threads WHERE account_id = ? AND bitrix_deal_id = ?",
                    (account_id, deal_id),
                ).fetchmany(2)
                if len(matches) != 1:
                    raise ValueError("Сделка не найдена однозначно")
                thread_id = str(matches[0][0])
            key = (account_id, thread_id)
            if (
                db.execute(
                    "SELECT 1 FROM threads WHERE account_id = ? AND thread_id = ?", key
                ).fetchone()
                is None
            ):
                raise ValueError("Тред не найден")
            self._save_field(db, key, field)

    def thread_keys(self) -> tuple[tuple[AccountId, str], ...]:
        with self.connect() as db:
            return tuple(
                db.execute(
                    "SELECT DISTINCT account_id, thread_id FROM messages ORDER BY account_id, thread_id"
                )
            )

    @staticmethod
    def _load_thread(db: sqlite3.Connection, key: tuple[AccountId, str]) -> AvitoThread:
        rows = db.execute(
            """SELECT message_id, sent_at, author, body FROM messages
            WHERE account_id = ? AND thread_id = ? ORDER BY message_id""",
            key,
        )
        messages = sorted(
            (
                AvitoMessage(
                    message_id=mid,
                    sent_at=datetime.fromisoformat(sent_at),
                    author=author,
                    text=body,
                )
                for mid, sent_at, author, body in rows
            ),
            key=lambda message: (message.sent_at, message.message_id),
        )
        return AvitoThread(
            account=Account(channel="avito", account_id=key[0]),
            thread_id=key[1],
            messages=tuple(messages),
        )

    def load_thread(self, key: tuple[AccountId, str]) -> AvitoThread:
        with self.connect() as db:
            return self._load_thread(db, key)

    def apply_extraction(
        self,
        thread: AvitoThread,
        fields: tuple[ExtractionField, ...],
        missing: MissingProductRequest | None,
    ) -> tuple[int, int] | None:
        key = (thread.account.account_id, thread.thread_id)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._load_thread(db, key).messages != thread.messages:
                return None
            locked = {
                row[0]
                for row in db.execute(
                    """SELECT name FROM field_states
                WHERE account_id = ? AND thread_id = ? AND manual_locked = 1""",
                    key,
                )
            }
            written = sum(self._save_field(db, key, field) for field in fields)
            if missing:
                db.execute(
                    """INSERT INTO missing_products VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, thread_id, product_key) DO UPDATE SET
                        estimated_price_kopecks = COALESCE(
                            missing_products.estimated_price_kopecks, excluded.estimated_price_kopecks
                        ),
                        evidence_quote = COALESCE(missing_products.evidence_quote, excluded.evidence_quote)
                    WHERE (missing_products.estimated_price_kopecks IS NULL
                           AND excluded.estimated_price_kopecks IS NOT NULL)
                       OR (missing_products.evidence_quote IS NULL AND excluded.evidence_quote IS NOT NULL)""",
                    (
                        *key,
                        missing.product_key,
                        missing.product_name,
                        missing.requested_at.isoformat(),
                        missing.estimated_price_kopecks,
                        missing.evidence_quote,
                    ),
                )
            return written, sum(field.name in locked for field in fields)

    def metrics(self) -> ReportMetrics:
        with self.connect() as db:
            accounts, threads, messages, missing, locks = db.execute(
                """SELECT
                    (SELECT COUNT(DISTINCT account_id) FROM threads),
                    (SELECT COUNT(*) FROM threads),
                    (SELECT COUNT(*) FROM messages),
                    (SELECT COUNT(*) FROM missing_products),
                    (SELECT COUNT(*) FROM field_states WHERE manual_locked = 1)"""
            ).fetchone()
        return ReportMetrics(
            accounts=accounts,
            threads=threads,
            messages=messages,
            missing_requests=missing,
            manual_locked_fields=locks,
        )
