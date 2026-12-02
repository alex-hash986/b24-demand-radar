import json
import logging
from html import escape
from pathlib import Path
from typing import Any
from urllib.error import URLError

import pytest

from src.bitrix_client import BitrixClient, BitrixError
from src.bitrix_sync import sync
from src.contracts import ExtractionField
from src.mock_avito import generate
from src.storage import Storage

URL = "https://portal.example/rest/1/synthetic-secret/"
ITEM = "UF_CRM_ITEM"
BUDGET = "UF_CRM_BUDGET"


def ok(result: Any) -> tuple[int, str, bytes]:
    return 200, "", json.dumps({"result": result}).encode()


class Clock:
    now = 10.0

    def tick(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Portal:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.deal: dict[str, Any] = {}
        self.lose_add_response = False
        self.hide_deal = False

    def __call__(self, url: str, body: bytes) -> tuple[int, str, bytes]:
        method = url.rsplit("/", 1)[-1].removesuffix(".json")
        self.calls.append(method)
        data = json.loads(body)
        if method == "crm.deal.list":
            if not self.deal or self.hide_deal:
                return ok([])
            assert data["filter"]["=ORIGIN_ID"] == self.deal["ORIGIN_ID"]
            return ok([self.deal])
        if method == "crm.deal.add":
            assert not self.deal
            self.deal = {
                "ID": "42",
                BUDGET: "",
                ITEM: "",
                "COMMENTS": "",
                **data["fields"],
            }
            if self.lose_add_response:
                raise URLError(url)
            return ok(42)
        if method == "crm.deal.get":
            return ok(
                {**self.deal, "COMMENTS": escape(self.deal["COMMENTS"], quote=True)}
            )
        if method == "crm.deal.update":
            self.deal.update(data["fields"])
            return ok(True)
        raise AssertionError(method)


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    db = Storage(tmp_path / "demand.sqlite3")
    db.initialize()
    seed(db)
    return db


def seed(storage: Storage, *, followup: bool = False) -> None:
    thread, card, _ = next(generate(followup=followup))
    if followup:
        card = card.model_copy(
            update={
                "fields": (
                    *card.fields,
                    ExtractionField(name="budget_rub", value="3500", source="ai"),
                    ExtractionField(name="spec", value="demo spec", source="ai"),
                )
            }
        )
    storage.ingest(thread, card)


def test_rate_limit_shared_by_portal_and_retry_after(tmp_path: Path) -> None:
    clock = Clock()
    sent: list[float] = []

    def transport(url: str, body: bytes) -> tuple[int, str, bytes]:
        sent.append(clock.tick())
        if len(sent) == 1:
            return 503, "", b"{}"
        if len(sent) == 2:
            return 429, "3", b"{}"
        return ok({})

    a = BitrixClient(
        URL,
        transport=transport,
        clock=clock.tick,
        sleep=clock.sleep,
        rate_db=tmp_path / "rate.db",
    )
    b = BitrixClient(
        "https://portal.example/rest/2/other-secret",
        transport=transport,
        clock=clock.tick,
        sleep=clock.sleep,
        rate_db=tmp_path / "rate.db",
    )
    a.get_deal(1)
    b.get_deal(2)
    a.get_deal(3)
    assert sent == [10, 11, 14, 14.5, 15]


def test_secret_absent_after_three_attempts(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    sent = []

    def transport(url: str, body: bytes) -> tuple[int, str, bytes]:
        sent.append(clock.tick())
        if len(sent) == 1:
            raise URLError(url)
        return 503, "", json.dumps({"error_description": url}).encode()

    client = BitrixClient(
        URL,
        transport=transport,
        clock=clock.tick,
        sleep=clock.sleep,
        rate_db=tmp_path / "rate.db",
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(BitrixError) as error:
        client.get_deal(1)
    assert sent == [10, 11, 13]
    assert error.value.__context__ is None
    assert "synthetic-secret" not in str(error.value) + caplog.text


@pytest.mark.parametrize("local", [True, False])
def test_sync_duplicate_and_manual_edit(
    storage: Storage,
    tmp_path: Path,
    local: bool,
) -> None:
    clock = Clock()
    portal = Portal()
    client = BitrixClient(
        URL,
        transport=portal,
        clock=clock.tick,
        sleep=clock.sleep,
        rate_db=tmp_path / "rate.db",
    )
    mapping = {"item": ITEM, "budget": BUDGET}
    assert sync(storage, mapping)["mutations"] == 0 and not portal.calls
    first = sync(storage, mapping, client=client, limit=1)
    assert first["cards"][0]["deal_id"] == 42
    assert portal.calls == ["crm.deal.list", "crm.deal.add"]
    assert sync(storage, mapping, client=client, limit=1)["mutations"] == 0
    assert portal.calls == ["crm.deal.list", "crm.deal.add"]
    with storage.connect() as db:
        assert db.execute("SELECT bitrix_deal_id FROM threads").fetchone() == (42,)
    initial = portal.deal[ITEM]
    if local:
        storage.apply_manual_override("avito_1", "mock-01", "part", "local override")
    else:
        portal.deal[ITEM] = "portal override"
    seed(storage, followup=True)
    result = sync(storage, mapping, client=client, limit=1)
    assert result["mutations"] == 1 and result["cards"][0]["deal_id"] == 42
    assert portal.calls[-2:] == ["crm.deal.get", "crm.deal.update"]
    assert portal.deal[ITEM] == (initial if local else "portal override")
    assert portal.deal[BUDGET] == "3500"
    assert "demo spec" in portal.deal["COMMENTS"]
    with storage.connect() as db:
        assert db.execute(
            "SELECT value, manual_locked FROM field_states WHERE name='part'"
        ).fetchone() == (
            "local override" if local else "portal override",
            1,
        )
    before = len(portal.calls)
    assert (
        sync(storage, mapping, client=client, limit=1)["cards"][0]["status"]
        == "duplicate"
    )
    assert len(portal.calls) == before


def test_recovers_lost_create_response(storage: Storage, tmp_path: Path) -> None:
    clock = Clock()
    portal = Portal()
    portal.lose_add_response = True
    client = BitrixClient(
        URL,
        transport=portal,
        clock=clock.tick,
        sleep=clock.sleep,
        rate_db=tmp_path / "rate.db",
    )
    result = sync(storage, {"item": ITEM}, client=client, limit=1)
    assert result["cards"][0]["deal_id"] == 42
    assert portal.calls == [
        "crm.deal.list",
        "crm.deal.add",
        "crm.deal.list",
        "crm.deal.get",
    ]
    assert sync(storage, {"item": ITEM}, client=client, limit=1)["mutations"] == 0
    assert portal.calls.count("crm.deal.add") == 1


def test_uncertain_create_waits_for_external_key(
    storage: Storage, tmp_path: Path
) -> None:
    clock = Clock()
    portal = Portal()
    portal.lose_add_response = portal.hide_deal = True
    client = BitrixClient(
        URL,
        transport=portal,
        clock=clock.tick,
        sleep=clock.sleep,
        rate_db=tmp_path / "rate.db",
    )
    with pytest.raises(BitrixError):
        sync(storage, {"item": ITEM}, client=client, limit=1)
    with pytest.raises(BitrixError):
        sync(storage, {"item": ITEM}, client=client, limit=1)
    portal.hide_deal = False
    assert (
        sync(storage, {"item": ITEM}, client=client, limit=1)["cards"][0]["deal_id"]
        == 42
    )
    assert portal.calls.count("crm.deal.add") == 1
