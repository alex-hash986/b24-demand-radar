import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from html import unescape
from pathlib import Path
from typing import Any

from src.bitrix_client import AmbiguousWrite, BitrixClient, BitrixError
from src.pipeline import FIELD_NAMES
from src.storage import Storage

SOURCE = "b24-demand-radar"
PREFIX = f"[{SOURCE}]"
CONFIG = Path("config/bitrix_fields.json")
FIELDS = {
    "channel": "channel",
    "thread_id": "thread_id",
    **{
        key: name
        for key, name in FIELD_NAMES.items()
        if key not in {"quotes", "missing_product_request"}
    },
    "missing_product": "missing_product_request",
}


def load_mapping(path: Path = CONFIG) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise BitrixError("Не удалось прочитать маппинг Битрикс24") from None
    if not isinstance(data, dict) or not data.keys() <= FIELDS.keys():
        raise BitrixError("Неизвестное логическое поле в маппинге Битрикс24")
    mapping: dict[str, str] = {}
    for name, code in data.items():
        if code is None:
            continue
        if (
            not isinstance(code, str)
            or not re.fullmatch(r"UF_CRM_[A-Z0-9_]+", code)
            or code in mapping.values()
        ):
            raise BitrixError("Некорректный или повторяющийся код в маппинге Битрикс24")
        mapping[name] = code
    return mapping


def external_key(key: tuple[str, str]) -> str:
    return sha256(json.dumps(key).encode()).hexdigest()


@dataclass
class Projection:
    fields: dict[str, str]
    owners: dict[str, list[str]]

    @classmethod
    def load(
        cls, db: sqlite3.Connection, key: tuple[str, str], mapping: dict[str, str]
    ) -> "Projection":
        values = {"channel": "avito", "thread_id": key[1]}
        locked: set[str] = set()
        for name, value, manual in db.execute(
            "SELECT name, value, manual_locked FROM field_states WHERE account_id=? AND thread_id=?",
            key,
        ):
            if manual:
                locked.add(name)
            else:
                values[name] = value
        missing = db.execute(
            """SELECT product_name FROM missing_products
            WHERE account_id=? AND thread_id=? ORDER BY product_key""",
            key,
        ).fetchall()
        if missing:
            values["missing_product_request"] = ", ".join(row[0] for row in missing)
        fields = {}
        owners: dict[str, list[str]] = {}
        fallback = {}
        for logical, local in FIELDS.items():
            code = mapping.get(logical, "COMMENTS")
            owners.setdefault(code, []).append(local)
            if local in locked or local not in values:
                continue
            if code == "COMMENTS":
                fallback[logical] = values[local]
            else:
                fields[code] = values[local]
        # COMMENTS is a single CRM field. Preserve it as a unit if any constituent is locked.
        if fallback and not locked.intersection(owners.get("COMMENTS", [])):
            fields["COMMENTS"] = json.dumps(
                fallback, ensure_ascii=False, sort_keys=True
            )
        return cls(fields, owners)


def sync(
    storage: Storage,
    mapping: dict[str, str],
    *,
    client: BitrixClient | None = None,
    thread_id: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    with storage.connect() as db:
        if client:
            db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            """SELECT account_id, thread_id, bitrix_deal_id FROM threads
            WHERE (? IS NULL OR thread_id=?) ORDER BY account_id, thread_id LIMIT ?""",
            (thread_id, thread_id, limit if limit is not None else -1),
        ).fetchall()
        if client and len(rows) != 1:
            raise BitrixError(
                "Для live-прогона должна быть выбрана ровно одна тестовая карточка"
            )
        results = []
        for account, thread, deal in rows:
            key = account, thread
            projection = Projection.load(db, key, mapping)
            if client:
                results.append(sync_one(db, client, key, deal, projection))
            else:
                results.append(
                    {
                        "planned_calls": (
                            ["crm.deal.get", "crm.deal.update"]
                            if deal
                            else ["crm.deal.list", "crm.deal.add"]
                        ),
                        "fields": sorted(projection.fields),
                    }
                )
        return {
            "mode": "live" if client else "dry-run",
            "mutations": sum(row.get("mutations", 0) for row in results),
            "cards": results,
        }


def sync_one(
    db: sqlite3.Connection,
    client: BitrixClient,
    key: tuple[str, str],
    deal: int | None,
    projection: Projection,
) -> dict[str, Any]:
    state = db.execute(
        """SELECT portal, deal_id, snapshot, locked FROM bitrix_sync_state
        WHERE account_id=? AND thread_id=?""",
        key,
    ).fetchone()
    if state and (state[0], state[1]) != (client.portal, deal):
        raise BitrixError("Локальная привязка Битрикс24 изменилась")
    snapshot: dict[str, str] = json.loads(state[2]) if state else {}
    locked: set[str] = set(json.loads(state[3])) if state else set()
    desired = {
        code: value
        for code, value in projection.fields.items()
        if code not in locked and snapshot.get(code) != value
    }
    if state and not desired:
        return {"status": "duplicate", "deal_id": deal, "mutations": 0}

    origin = external_key(key)
    if deal is None:
        deal = client.find_deal(SOURCE, origin)
    mutations = 0
    if deal is None:
        marker = (client.portal, origin)
        if db.execute(
            "SELECT 1 FROM bitrix_uncertain_creates WHERE portal=? AND origin=?", marker
        ).fetchone():
            raise BitrixError(
                "Исход создания сделки ещё не подтверждён по внешнему ключу"
            )
        try:
            deal = client.add_deal(
                {
                    "TITLE": f"{PREFIX} {origin[:12]}",
                    "OPENED": "N",
                    "ORIGINATOR_ID": SOURCE,
                    "ORIGIN_ID": origin,
                    **desired,
                }
            )
        except AmbiguousWrite:
            db.execute("INSERT INTO bitrix_uncertain_creates VALUES (?, ?)", marker)
            try:
                deal = client.find_deal(SOURCE, origin)
            except BitrixError:
                db.commit()
                raise
            if deal is None:
                db.commit()
                raise
            # Without a confirmed add, inspect the recovered deal before claiming any field.
        else:
            snapshot.update(desired)
            mutations = 1
    if mutations == 0:
        live = client.get_deal(deal)
        if (
            live.get("ORIGINATOR_ID") != SOURCE
            or live.get("ORIGIN_ID") != origin
            or not str(live.get("TITLE", "")).startswith(PREFIX)
        ):
            raise BitrixError("Сделка не подтверждена как выделенная тестовая карточка")
        for code in set(desired) | (snapshot.keys() & projection.owners.keys()):
            if code in locked:
                continue
            current = live.get(code)
            if (
                code == "COMMENTS"
                and isinstance(current, str)
                and current != snapshot.get(code)
            ):
                current = unescape(current)
            if code in live and (
                current == snapshot.get(code)
                if code in snapshot
                else current in (None, "")
            ):
                continue
            locked.add(code)
            db.executemany(
                """UPDATE field_states SET source='manual', manual_locked=1, updated_at=?,
                value=COALESCE(?, value), evidence_message_id=NULL
                WHERE account_id=? AND thread_id=? AND name=? AND manual_locked=0""",
                (
                    (
                        datetime.now(UTC).isoformat(),
                        current
                        if code != "COMMENTS" and isinstance(current, str) and current
                        else None,
                        *key,
                        name,
                    )
                    for name in projection.owners[code]
                ),
            )
        pending = {code: value for code, value in desired.items() if code not in locked}
        if pending:
            # Persist discovered manual locks even if the remote update fails.
            try:
                client.update_deal(deal, pending)
            except BitrixError:
                save_state(db, key, client.portal, deal, snapshot, locked)
                db.commit()
                raise
            snapshot.update(pending)
            mutations = 1
    save_state(db, key, client.portal, deal, snapshot, locked)
    db.execute(
        "DELETE FROM bitrix_uncertain_creates WHERE portal=? AND origin=?",
        (client.portal, origin),
    )
    return {
        "status": "synced" if mutations else "duplicate",
        "deal_id": deal,
        "mutations": mutations,
        "manual_locked": len(locked),
    }


def save_state(
    db: sqlite3.Connection,
    key: tuple[str, str],
    portal: str,
    deal: int,
    snapshot: dict[str, str],
    locked: set[str],
) -> None:
    db.execute(
        "UPDATE threads SET bitrix_deal_id=? WHERE account_id=? AND thread_id=?",
        (deal, *key),
    )
    db.execute(
        """INSERT INTO bitrix_sync_state VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id, thread_id) DO UPDATE SET
            snapshot=excluded.snapshot, locked=excluded.locked""",
        (*key, portal, deal, json.dumps(snapshot), json.dumps(sorted(locked))),
    )
