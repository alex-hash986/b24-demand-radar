import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import Request

import pytest
from pydantic import ValidationError

from src.__main__ import main
from src.contracts import Account, AvitoMessage, AvitoThread, DemandCard
from src.extractor import (
    DeterministicRuleExtractor,
    ExtractionResult,
    Fact,
    OpenAIExtractor,
    Quote,
    validate_extraction,
)
from src.pipeline import AnalysisReport
from src.storage import Storage


def thread(*messages: tuple[str, str]) -> AvitoThread:
    return AvitoThread(
        account=Account(channel="avito", account_id="avito_1"),
        thread_id="stage02",
        messages=tuple(
            AvitoMessage.model_validate(
                {
                    "message_id": f"m{index}",
                    "sent_at": datetime(2026, 1, 1, tzinfo=UTC)
                    + timedelta(minutes=index),
                    "author": author,
                    "text": text,
                }
            )
            for index, (author, text) in enumerate(messages)
        ),
    )


def test_unknown_fields_remain_null() -> None:
    result = DeterministicRuleExtractor().extract(
        thread(("buyer", "Здравствуйте!"), ("seller", "Цена 5000 ₽."))
    )
    assert result.model_dump() == {
        name: [] if name == "quotes" else None for name in ExtractionResult.model_fields
    }


def test_quotes_and_fact_values_are_verified() -> None:
    dialog = thread(("buyer", "Ищу крыло"), ("seller", "Цена 5000 ₽."))
    extractor = DeterministicRuleExtractor()
    result = extractor.extract(dialog)
    assert result.item == Fact(
        value="крыло", quote=Quote(message_id="m0", text="Ищу крыло")
    )
    fabricated = Quote(message_id="m0", text="Ищу капот")
    wrong_id = Quote(message_id="m1", text="Ищу крыло")
    assert result.item is not None
    proposal = result.model_copy(
        update={
            "item": Fact(value="капот", quote=result.item.quote),
            "vehicle": Fact(value="крыло", quote=result.item.quote),
            "budget": Fact(
                value="5000 ₽", quote=Quote(message_id="m1", text="Цена 5000 ₽.")
            ),
            "outcome": Fact(value="won", quote=fabricated),
            "quotes": [fabricated, wrong_id],
        }
    )
    verified = validate_extraction(dialog, proposal)
    assert (
        verified.item is verified.vehicle is verified.budget is verified.outcome is None
    )
    assert verified.summary is None
    assert verified.quotes == []


def test_override_followup_and_repeat(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    storage = Storage(tmp_path / "stage02.sqlite3")
    storage.initialize()
    messages = (
        ("buyer", "Товар: крыло"),
        ("buyer", "Бюджет: 3 500,50 ₽"),
        ("seller", "В каталоге нет: крыло"),
    )
    first = thread(*messages)
    storage.ingest(
        first,
        DemandCard(account=first.account, thread_id=first.thread_id, bitrix_deal_id=24),
    )
    cli = ["--db", str(storage.path)]

    def run_analysis() -> AnalysisReport:
        assert main([*cli, "analyze", "--mode", "deterministic"]) == 0
        return AnalysisReport.model_validate_json(capsys.readouterr().out)

    assert run_analysis() == AnalysisReport(
        threads_processed=1,
        fields_written=6,
        null_fields_skipped=4,
        manual_fields_protected=0,
    )
    assert (
        main(
            [
                *cli,
                "override",
                "--account",
                "avito_1",
                "--deal-id",
                "24",
                "--field",
                "item",
                "--value",
                "Ручная правка",
            ]
        )
        == 0
    )
    capsys.readouterr()
    storage.ingest(
        thread(*messages, ("buyer", "Товар: КРЫЛО"), ("buyer", "Артикул: X24"))
    )
    report = run_analysis()
    assert report.manual_fields_protected == 1
    assert report.fields_written > 0

    def snapshot() -> list[tuple[object, ...]]:
        with storage.connect() as db:
            return db.execute("SELECT * FROM field_states ORDER BY name").fetchall()

    before = snapshot()
    repeat = run_analysis()
    assert repeat.fields_written == 0
    assert repeat.manual_fields_protected == 1
    assert snapshot() == before
    with storage.connect() as db:
        assert db.execute(
            "SELECT value, source, manual_locked, updated_at FROM field_states WHERE name='part'"
        ).fetchone()[:3] == ("Ручная правка", "manual", 1)
        assert db.execute(
            "SELECT value FROM field_states WHERE name='spec'"
        ).fetchone() == ("X24",)
        assert db.execute(
            "SELECT product_key, estimated_price_kopecks, evidence_quote FROM missing_products"
        ).fetchall() == [("крыло", 350050, "В каталоге нет: крыло")]


def test_structured_api_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    dialog = thread(("buyer", "Авто: Веста"))
    result = DeterministicRuleExtractor().extract(dialog)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-stage02")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.test/v1")
    monkeypatch.setenv("LLM_MODEL", "synthetic-model")

    def respond(request: Request, *, timeout: int) -> io.BytesIO:
        assert request.full_url == "https://api.example.test/v1/chat/completions"
        assert request.get_header("Authorization") == "Bearer synthetic-stage02"
        assert timeout == 30
        assert isinstance(request.data, bytes)
        payload = json.loads(request.data)
        schema = payload["response_format"]["json_schema"]
        assert payload["model"] == "synthetic-model"
        assert schema["strict"] is True
        assert set(schema["schema"]["required"]) == set(ExtractionResult.model_fields)
        assert schema["schema"]["additionalProperties"] is False
        return io.BytesIO(
            json.dumps(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": result.model_dump_json(),
                            },
                        }
                    ]
                }
            ).encode()
        )

    monkeypatch.setattr("src.extractor.urlopen", respond)
    assert OpenAIExtractor().extract(dialog) == result
    with pytest.raises(ValidationError):
        ExtractionResult.model_validate({**result.model_dump(), "extra": True})
    with pytest.raises(ValidationError):
        Fact.model_validate(
            {"value": 123, "quote": {"message_id": "m0", "text": "123"}}
        )


def test_stage01_schema_migration_preserves_locks(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "legacy.sqlite3")
    storage.initialize()
    dialog = thread(("buyer", "Авто: Веста"))
    storage.ingest(dialog)
    storage.apply_manual_override("avito_1", "stage02", "vehicle", "Лада")
    with storage.connect() as db:
        db.execute("ALTER TABLE field_states DROP COLUMN updated_at")
        db.execute("ALTER TABLE missing_products DROP COLUMN evidence_quote")
    storage.initialize()
    storage.initialize()
    with storage.connect() as db:
        name, value, source, locked, timestamp = db.execute(
            "SELECT name, value, source, manual_locked, updated_at FROM field_states"
        ).fetchone()
    assert (name, value, source, locked) == ("vehicle", "Лада", "manual", 1)
    assert datetime.fromisoformat(timestamp).utcoffset() == timedelta(0)
