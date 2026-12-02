import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.contracts import Account, DemandCard, ExtractionField, ReportMetrics
from src.mock_avito import generate, ingest_mock
from src.storage import Storage


def test_strict_contracts() -> None:
    with pytest.raises(ValidationError):
        Account.model_validate({"channel": "wb", "account_id": "avito_1"})
    with pytest.raises(ValidationError):
        Account.model_validate(
            {"channel": "avito", "account_id": "avito_1", "extra": 1}
        )
    with pytest.raises(ValidationError):
        ExtractionField.model_validate(
            {"name": "part", "value": "крыло", "source": "ai", "manual_locked": True}
        )
    with pytest.raises(ValidationError):
        ExtractionField.model_validate({"name": "part", "value": 123, "source": "ai"})
    assert Account(channel="ozon", account_id="ozon").channel == "ozon"


def test_generator_is_deterministic() -> None:
    initial = list(generate())
    assert initial == list(generate())
    assert list(generate(followup=True)) == list(generate(followup=True))
    for (thread, _, _), (updated, _, _) in zip(
        initial, generate(followup=True), strict=True
    ):
        assert (updated.account, updated.thread_id) == (
            thread.account,
            thread.thread_id,
        )
        assert updated.messages[:-1] == thread.messages


def test_wal_dedup_and_manual_lock(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "radar.sqlite3")
    storage.initialize()
    ingest_mock(storage)
    ingest_mock(storage)
    assert storage.metrics() == ReportMetrics(
        accounts=3, threads=12, messages=36, missing_requests=3, manual_locked_fields=0
    )
    thread, _, _ = next(generate())
    storage.save_card(
        DemandCard(
            account=thread.account,
            thread_id=thread.thread_id,
            bitrix_deal_id=123,
            fields=(
                ExtractionField(
                    name="part", value="Правка", source="manual", manual_locked=True
                ),
            ),
        )
    )
    reopened = Storage(storage.path)
    ingest_mock(reopened, followup=True)
    ingest_mock(reopened, followup=True)
    assert reopened.metrics() == ReportMetrics(
        accounts=3, threads=12, messages=48, missing_requests=3, manual_locked_fields=1
    )
    with reopened.connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert db.execute("PRAGMA busy_timeout").fetchone() == (5000,)
        assert db.execute(
            "SELECT value, source, manual_locked FROM field_states "
            "WHERE account_id = 'avito_1' AND thread_id = 'mock-01'"
        ).fetchone() == ("Правка", "manual", 1)
        assert db.execute(
            "SELECT value FROM field_states WHERE account_id = 'avito_2' AND thread_id = 'mock-01'"
        ).fetchone() == ("лип-спойлер (рестайлинг)",)
        assert db.execute(
            "SELECT bitrix_deal_id FROM threads WHERE account_id = 'avito_1' AND thread_id = 'mock-01'"
        ).fetchone() == (123,)


def test_cli_artifacts_exclude_credentials(tmp_path: Path) -> None:
    marker = "stage01-synthetic-secret-canary"
    root = Path(__file__).resolve().parents[1]
    env_file = tmp_path / ".env"
    env_file.write_text(f"OPENAI_API_KEY={marker}\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(root), "BITRIX24_WEBHOOK_URL": marker}
    path = tmp_path / "output" / "radar.sqlite3"
    for command in (["init-db"], ["mock-avito"], ["mock-avito", "--followup"]):
        result = subprocess.run(
            [sys.executable, "-m", "src", "--db", str(path), *command],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=True,
        )
        assert marker.encode() not in result.stdout + result.stderr
        metrics = ReportMetrics.model_validate_json(result.stdout)
        assert metrics.accounts == (0 if command == ["init-db"] else 3)
    assert all(
        marker.encode() not in file.read_bytes() for file in path.parent.iterdir()
    )
    lines = (root / ".env.example").read_text(encoding="utf-8").splitlines()
    assert all(line.partition("=")[2] == "" for line in lines if "=" in line)
