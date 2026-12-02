import json
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook

from src.__main__ import main
from src.analytics import analyze_demand
from src.contracts import (
    Account,
    AccountId,
    AvitoMessage,
    AvitoThread,
    DemandCard,
    ExtractionField,
    MissingProductRequest,
)
from src.storage import Storage

STAMP = datetime(2026, 1, 15, tzinfo=UTC)


def _seed(
    storage: Storage,
    account_id: AccountId,
    thread_id: str,
    *,
    fields: tuple[ExtractionField, ...] = (),
    quote: str = "Ищу крыло",
    price: int | None = None,
    product: str | None = None,
    deal_id: int | None = None,
) -> None:
    account = Account(
        channel="wb" if account_id == "wb" else "avito", account_id=account_id
    )
    if account_id == "wb":
        storage.save_card(
            DemandCard(account=account, thread_id=thread_id, fields=fields)
        )
        with storage.connect() as db:
            db.execute(
                "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)",
                (account_id, thread_id, "m1", STAMP.isoformat(), "buyer", quote),
            )
        return
    thread = AvitoThread(
        account=account,
        thread_id=thread_id,
        messages=(
            AvitoMessage(message_id="m1", sent_at=STAMP, author="buyer", text=quote),
        ),
    )
    card = DemandCard(
        account=account, thread_id=thread_id, bitrix_deal_id=deal_id, fields=fields
    )
    missing = (
        ()
        if product is None
        else (
            MissingProductRequest(
                account=account,
                thread_id=thread_id,
                product_key=product,
                product_name=product.strip(),
                requested_at=STAMP,
                estimated_price_kopecks=price,
                evidence_quote=f"В каталоге нет: {product}",
            ),
        )
    )
    storage.ingest(thread, card, missing)


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    db = Storage(tmp_path / "analytics.sqlite3")
    db.initialize()
    won = ExtractionField(name="outcome", value="won", source="ai")
    lost = ExtractionField(name="outcome", value="lost", source="ai")
    _seed(
        db,
        "avito_1",
        "won",
        deal_id=42,
        quote="Бюджет: 1000,25 ₽",
        fields=(
            won,
            ExtractionField(
                name="budget_rub",
                value="1000.25",
                source="ai",
                evidence_message_id="m1",
            ),
            ExtractionField(
                name="part", value="=2+2", source="manual", manual_locked=True
            ),
        ),
    )
    _seed(
        db,
        "avito_2",
        "won",
        fields=(
            won,
            ExtractionField(
                name="budget_rub", value="9999", source="ai", evidence_message_id="m1"
            ),
        ),
    )
    losses: tuple[tuple[AccountId, str], ...] = (
        ("avito_1", "lost-1"),
        ("avito_2", "lost-2"),
    )
    for account_id, thread_id in losses:
        _seed(
            db,
            account_id,
            thread_id,
            quote="Дорого, пас",
            fields=(
                lost,
                ExtractionField(
                    name="reason", value="price", source="ai", evidence_message_id="m1"
                ),
            ),
        )
    _seed(db, "avito_2", "lost-3", fields=(lost,))
    for _ in range(2):
        _seed(db, "avito_1", "missing", product="Крыло", price=150_050)
    _seed(db, "avito_2", "missing", product="крыло", quote="Крыло ещё ищу")
    _seed(db, "avito_2", "spoiler", product="Спойлер", quote="Ищу спойлер")
    _seed(
        db,
        "avito_2",
        "feedback",
        quote="Отзыв: недоволен",
        fields=(
            ExtractionField(
                name="feedback",
                value="недоволен",
                source="ai",
                evidence_message_id="m1",
            ),
        ),
    )
    _seed(
        db,
        "wb",
        "feedback",
        quote="Отзыв: спасибо",
        fields=(
            ExtractionField(
                name="feedback", value="спасибо", source="ai", evidence_message_id="m1"
            ),
        ),
    )
    return db


def test_conversion_and_empty_database(tmp_path: Path, storage: Storage) -> None:
    empty = Storage(tmp_path / "empty.sqlite3")
    empty.initialize()
    assert all(
        m.total == m.won == m.conversion == 0 for m in analyze_demand(empty).channels
    )
    metrics = {m.account: m for m in analyze_demand(storage).channels}
    assert list(metrics) == ["total", "avito_1", "avito_2", "avito_3", "wb"]
    total = metrics["total"]
    assert (
        total.total,
        total.won,
        total.lost,
        total.in_progress,
        total.new_product_request,
    ) == (10, 2, 3, 2, 3)
    assert total.conversion == 0.2
    assert metrics["avito_1"].conversion == 1 / 3
    assert metrics["avito_3"].conversion == 0


def test_loss_reasons_and_feedback(storage: Storage) -> None:
    report = analyze_demand(storage)
    price, unknown = [r for r in report.loss_reasons if r.account == "total"]
    assert (price.reason, price.count, price.quotes) == ("price", 2, ("Дорого, пас",))
    assert price.share_pct == pytest.approx(200 / 3)
    assert unknown.reason == "unspecified"
    assert price.share_pct + unknown.share_pct == pytest.approx(100)
    assert [(f.account, f.sentiment, f.quote) for f in report.feedback] == [
        ("avito_2", "negative", "Отзыв: недоволен"),
        ("wb", "positive", "Отзыв: спасибо"),
    ]


@pytest.mark.parametrize("fallback", [None, "800,25"])
def test_confirmed_money_and_missed_demand(
    storage: Storage, fallback: str | None
) -> None:
    report = analyze_demand(storage, fallback_category_price=fallback)
    total = report.channels[0]
    assert total.confirmed_revenue == 1000.25
    assert total.missed_requests == 3
    assert total.estimated_lost_revenue == (1500.5 if fallback is None else 3101)
    wing, spoiler = [r for r in report.missed_demand if r.account == "total"]
    assert wing.requests_count == 2
    assert wing.avg_stated_price == 1500.5
    assert wing.quotes == ("Ищу крыло", "Крыло ещё ищу")
    assert wing.pricing_basis == (
        "stated_price",
        "unpriced" if fallback is None else "category_fallback",
    )
    assert wing.estimated_lost_revenue == (1500.5 if fallback is None else 2300.75)
    assert spoiler.avg_stated_price is None
    assert spoiler.pricing_basis == (
        ("unpriced",) if fallback is None else ("category_fallback",)
    )
    assert spoiler.estimated_lost_revenue == (None if fallback is None else 800.25)


def test_excel_cli_cells_security_and_order(
    tmp_path: Path,
    storage: Storage,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    token = "synthetic-private-value"
    webhook = "https://example.invalid/rest/12/synthetic-webhook/"
    monkeypatch.setenv("AVITO_1_CLIENT_SECRET", token)
    _seed(
        storage,
        "avito_2",
        "secrets",
        fields=(
            ExtractionField(
                name="summary", value=f"Пример {token} {webhook}", source="ai"
            ),
            ExtractionField(name="spec", value="sk-test-another-secret", source="ai"),
        ),
    )
    outputs = [tmp_path / name for name in ("first.xlsx", "second.xlsx")]
    for output in outputs:
        assert (
            main(
                [
                    "export-excel",
                    "--db",
                    str(storage.path),
                    "--out",
                    str(output),
                    "--fallback-category-price",
                    "800.25",
                ]
            )
            == 0
        )
        console = capsys.readouterr().out
        assert json.loads(console)[0]["estimated_lost_revenue"] == 3101
        assert token not in console and "Дорого" not in console

    book, repeated = (load_workbook(output) for output in outputs)
    try:
        assert book.sheetnames == [
            "Сводка и каналы",
            "Причины отказов",
            "Дефицит и новые товары",
            "Детализация сделок",
        ]
        for sheet in book:
            assert sheet.freeze_panes == "A2"
            assert sheet.auto_filter.ref
            assert list(sheet.values) == list(repeated[sheet.title].values)
        summary, losses, missing, details = book.worksheets
        assert summary["H2"].value == 1000.25
        assert summary["G2"].number_format == "0.0%"
        assert losses["D2"].value == pytest.approx(2 / 3)
        assert missing["K2"].value == 2300.75
        assert missing["F2"].value == "stated_price, category_fallback"
        row = next(row for row in details.iter_rows(min_row=2) if row[2].value == 42)
        assert row[3].value == "won"
        assert row[6].value == "=2+2" and row[6].data_type == "s"
        assert row[7].value == "manual_locked"
    finally:
        book.close()
        repeated.close()
    with ZipFile(outputs[0]) as archive:
        payload = b"".join(archive.read(name) for name in archive.namelist())
        for secret in (token, webhook, "sk-test-another-secret"):
            assert secret.encode() not in payload
