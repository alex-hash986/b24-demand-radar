import json
import os
import re
import sqlite3
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class BitrixError(RuntimeError):
    pass


class AmbiguousWrite(BitrixError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def webhook_url() -> str:
    path = Path(".env")
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, ValueError):
        raise BitrixError("Не удалось прочитать настройки вебхука") from None
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == "BITRIX24_WEBHOOK_URL" and value.strip():
            return value.strip().strip("'\"")
    return os.environ.get("BITRIX24_WEBHOOK_URL", "")


def http_transport(url: str, data: bytes) -> tuple[int, str, bytes]:
    request = Request(url, data, {"Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            return (
                response.status,
                response.headers.get("Retry-After", ""),
                response.read(),
            )
    except HTTPError as error:
        with error:
            return error.code, error.headers.get("Retry-After", ""), error.read()


def retry_delay(value: str) -> float:
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        return max(
            0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        )
    except (ValueError, TypeError, OverflowError):
        return 0


class BitrixClient:
    def __init__(
        self,
        url: str,
        *,
        transport: Callable[[str, bytes], tuple[int, str, bytes]] = http_transport,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rate_db: Path | None = None,
    ) -> None:
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme == "https"
                and parsed.hostname
                and parsed.port in (None, 443)
                and not (
                    parsed.username
                    or parsed.password
                    or parsed.query
                    or parsed.fragment
                )
                and re.fullmatch(r"/rest/\d+/[A-Za-z0-9_-]+/?", parsed.path)
            )
        except ValueError:
            valid = False
        if not valid:
            raise BitrixError(
                "BITRIX24_WEBHOOK_URL отсутствует или имеет неверный формат"
            )
        self._url = url.rstrip("/")
        self.portal = sha256(str(parsed.hostname).encode()).hexdigest()
        self._rate_db = (
            rate_db or Path(tempfile.gettempdir()) / f"b24-radar-{self.portal}.db"
        )
        self._transport = transport
        self._clock = clock
        self._sleep = sleep

    def _send(self, method: str, data: bytes) -> tuple[int, str, bytes]:
        with closing(sqlite3.connect(self._rate_db, timeout=30)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS rate (id INTEGER PRIMARY KEY, sent REAL)"
            )
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT sent FROM rate WHERE id=1").fetchone()
            now = self._clock()
            while row and row[0] <= now < row[0] + 0.5:
                self._sleep(row[0] + 0.5 - now)
                now = self._clock()
            try:
                return self._transport(f"{self._url}/{method}.json", data)
            finally:
                # Commit even when the request fails. Serialize senders sharing this portal.
                db.execute(
                    "INSERT OR REPLACE INTO rate VALUES (1, ?)", (self._clock(),)
                )
                db.commit()

    def _call(
        self, method: str, payload: dict[str, Any], *, write: bool = False
    ) -> dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode()
        failure = "transport"
        uncertain = False
        for attempt in range(3):
            delay = 0.0
            try:
                status, retry_after, body = self._send(method, data)
                delay = retry_delay(retry_after)
                try:
                    decoded = json.loads(body)
                except (ValueError, UnicodeError):
                    decoded = None
                if (
                    isinstance(decoded, dict)
                    and 200 <= status < 300
                    and "result" in decoded
                    and "error" not in decoded
                ):
                    return decoded
                quota = status == 429 or (
                    isinstance(decoded, dict)
                    and decoded.get("error") == "QUERY_LIMIT_EXCEEDED"
                )
                failure = f"HTTP {status}"
                uncertain = (
                    write
                    and not quota
                    and (
                        status >= 500
                        or status == 408
                        or (
                            200 <= status < 300
                            and not (isinstance(decoded, dict) and "error" in decoded)
                        )
                    )
                )
                retryable = quota or (
                    not write and (status >= 500 or decoded is None and status < 300)
                )
            except (OSError, ValueError, HTTPException, sqlite3.Error):
                failure = "transport"
                uncertain = write
                retryable = not write
            if not retryable or attempt == 2:
                break
            self._sleep(max(2.0**attempt, delay))
        error_type = AmbiguousWrite if uncertain else BitrixError
        raise error_type(f"{method}: ошибка REST ({failure})")

    def user_fields(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        start = 0
        while True:
            page = self._call("crm.deal.userfield.list", {"start": start})
            rows.extend(self._rows(page["result"]))
            next_page = page.get("next")
            if next_page is None:
                return rows
            if type(next_page) is not int or next_page <= start:
                raise BitrixError("Некорректная пагинация REST")
            start = next_page

    def item_fields(self) -> dict[str, Any]:
        return self._object(
            self._object(
                self._call("crm.item.fields", {"entityTypeId": 2})["result"]
            ).get("fields")
        )

    @staticmethod
    def _object(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise BitrixError("Некорректный объект REST")
        return value

    @classmethod
    def _rows(cls, value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise BitrixError("Некорректный список REST")
        return [cls._object(row) for row in value]

    @staticmethod
    def _id(value: Any) -> int:
        if type(value) not in (int, str) or not re.fullmatch(
            r"[1-9][0-9]{0,18}", str(value)
        ):
            raise BitrixError("Некорректный идентификатор REST")
        return int(value)

    def find_deal(self, source: str, key: str) -> int | None:
        page = self._call(
            "crm.deal.list",
            {
                "filter": {"=ORIGINATOR_ID": source, "=ORIGIN_ID": key},
                "select": ["ID", "ORIGINATOR_ID", "ORIGIN_ID"],
            },
        )
        rows = self._rows(page["result"])
        if len(rows) > 1 or page.get("next") is not None:
            raise BitrixError("Внешний ключ сделки неоднозначен")
        if not rows:
            return None
        row = rows[0]
        if (row.get("ORIGINATOR_ID"), row.get("ORIGIN_ID")) != (source, key):
            raise BitrixError("REST вернул сделку с другим внешним ключом")
        return self._id(row.get("ID"))

    def get_deal(self, deal_id: int) -> dict[str, Any]:
        return self._object(self._call("crm.deal.get", {"id": deal_id})["result"])

    def add_deal(self, fields: dict[str, Any]) -> int:
        response = self._call(
            "crm.deal.add",
            {"fields": fields, "params": {"REGISTER_SONET_EVENT": "N"}},
            write=True,
        )
        try:
            return self._id(response["result"])
        except BitrixError:
            raise AmbiguousWrite(
                "REST не подтвердил идентификатор созданной сделки"
            ) from None

    def update_deal(self, deal_id: int, fields: dict[str, Any]) -> None:
        if (
            self._call(
                "crm.deal.update", {"id": deal_id, "fields": fields}, write=True
            )["result"]
            is not True
        ):
            raise BitrixError("REST не подтвердил изменение сделки")

    def add_comment(self, deal_id: int, comment: str) -> int:
        return self._id(
            self._call(
                "crm.timeline.comment.add",
                {
                    "fields": {
                        "ENTITY_ID": deal_id,
                        "ENTITY_TYPE": "deal",
                        "COMMENT": comment,
                    },
                },
                write=True,
            )["result"]
        )

    def inspection(self) -> list[dict[str, str]]:
        fields = []
        secret = urlsplit(self._url).path.rstrip("/").rsplit("/", 1)[-1]
        rows = self.user_fields()
        try:
            labels = {
                field.get("upperName"): field.get("title")
                for field in self.item_fields().values()
                if isinstance(field, dict) and isinstance(field.get("upperName"), str)
            }
        except BitrixError:
            labels = {}
        for row in rows:
            code, kind = row.get("FIELD_NAME"), row.get("USER_TYPE_ID")
            if not isinstance(code, str) or not re.fullmatch(
                r"UF_CRM_[A-Z0-9_]+", code
            ):
                continue
            label = row.get("EDIT_FORM_LABEL") or row.get("LIST_COLUMN_LABEL")
            if isinstance(label, dict):
                label = label.get("ru") or label.get("en")
            if not isinstance(label, str):
                label = labels.get(code)
            name = label if isinstance(label, str) and label != code else code
            if name != code and not re.fullmatch(r"UF_CRM_[A-Z0-9_]+", name):
                name = re.sub(
                    r"https?://\S+|\S+@\S+|\+?\d[\d ()-]{6,}\d",
                    "[скрыто]",
                    name,
                    flags=re.I,
                )
            field_type = (
                kind
                if isinstance(kind, str) and re.fullmatch(r"[a-z0-9_]+", kind)
                else "unknown"
            )
            fields.append(
                {
                    "code": code,
                    "type": field_type,
                    "name": name[:200],
                    "multiple": "Y" if row.get("MULTIPLE") == "Y" else "N",
                }
            )
        return [
            {key: value.replace(secret, "[скрыто]") for key, value in field.items()}
            for field in fields
        ]
