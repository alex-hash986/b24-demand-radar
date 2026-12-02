import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile, is_zipfile

import pytest
from openpyxl import load_workbook

from src.storage import Storage

ROOT = Path(__file__).resolve().parents[1]


def test_clean_cli_end_to_end(tmp_path: Path) -> None:
    database = tmp_path / "clean.sqlite3"
    storage = Storage(database)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AVITO_", "BITRIX24_", "OPENAI_", "LLM_"))
    }
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    mapping = tmp_path / "config" / "bitrix_fields.json"
    mapping.parent.mkdir()
    mapping.write_text('{"item": "UF_CRM_ITEM"}', encoding="utf-8")

    def cli(*args: str) -> Any:
        return json.loads(
            subprocess.check_output(
                [sys.executable, "-m", "src", "--db", str(database), *args],
                cwd=tmp_path,
                env=env,
                encoding="utf-8",
            )
        )

    def locked_field() -> tuple[object, ...]:
        with storage.connect() as db:
            row = db.execute(
                """SELECT value, source, manual_locked, updated_at FROM field_states
                WHERE account_id='avito_1' AND thread_id='mock-03' AND name='part'"""
            ).fetchone()
        assert row is not None
        return tuple(row)

    assert cli("init-db")["threads"] == 0
    assert cli("mock-avito")["messages"] == 36
    assert cli("analyze", "--mode", "deterministic")["threads_processed"] == 12
    manual = "Крыло переднее левое"
    cli(
        "override",
        "--account",
        "avito_1",
        "--thread",
        "mock-03",
        "--field",
        "item",
        "--value",
        manual,
    )
    locked = locked_field()
    assert locked[:3] == (manual, "manual", 1)
    assert cli("mock-avito", "--followup")["messages"] == 48
    assert locked_field() == locked
    assert cli("analyze", "--mode", "deterministic")["manual_fields_protected"] == 1
    assert locked_field() == locked
    assert cli("analyze", "--mode", "deterministic")["fields_written"] == 0
    assert cli("mock-avito", "--followup")["messages"] == 48
    assert locked_field() == locked

    dry_run = cli("b24-sync", "--dry-run")
    assert dry_run["mode"] == "dry-run"
    assert dry_run["mutations"] == 0
    assert len(dry_run["cards"]) == 12
    assert sum("UF_CRM_ITEM" not in card["fields"] for card in dry_run["cards"]) == 1
    assert locked_field() == locked
    with storage.connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT COUNT(*) FROM bitrix_sync_state").fetchone() == (0,)
        assert db.execute("SELECT COUNT(bitrix_deal_id) FROM threads").fetchone() == (
            0,
        )
        actual = set(
            db.execute(
                """SELECT account_id, thread_id, name, value FROM field_states
                WHERE name IN ('outcome', 'reason')"""
            )
        )
        expected = {
            (account, thread, name, value)
            for account in ("avito_1", "avito_2", "avito_3")
            for thread, name, value in (
                ("mock-01", "outcome", "lost"),
                ("mock-01", "reason", "price"),
                ("mock-02", "outcome", "lost"),
                ("mock-02", "reason", "delivery"),
                ("mock-04", "outcome", "won"),
            )
        }
        assert actual == expected
    metrics = storage.metrics()
    assert (
        metrics.accounts,
        metrics.threads,
        metrics.messages,
        metrics.missing_requests,
    ) == (3, 12, 48, 3)

    snapshots = []
    for filename in ("first.xlsx", "second.xlsx"):
        report = tmp_path / filename
        total = cli(
            "export-excel", "--out", str(report), "--fallback-category-price", "3500"
        )[0]
        assert (total["won"], total["lost"], total["conversion"]) == (3, 6, 0.25)
        assert total["estimated_lost_revenue"] == 10500
        book = load_workbook(report)
        try:
            assert book.sheetnames == [
                "Сводка и каналы",
                "Причины отказов",
                "Дефицит и новые товары",
                "Детализация сделок",
            ]
            snapshots.append([list(sheet.values) for sheet in book.worksheets])
            details = snapshots[-1][-1]
            keys = [row[:2] for row in details[1:]]
            assert len(keys) == len(set(keys)) == 12
            row = details[1 + keys.index(("avito_1", "mock-03"))]
            assert row[6:8] == (manual, "manual_locked")
        finally:
            book.close()
        assert locked_field() == locked
    assert snapshots[0] == snapshots[1]


CREDENTIAL_SIGNATURE = re.compile(
    rb"/rest/\d+/[\w-]+|\bsk-[\w-]{12,}|"
    rb"\bBearer[ \t]+[\w.=-]{16,}|"
    rb"(?im:^[ \t]*(?:export[ \t]+)?"
    rb"(?:BITRIX24_WEBHOOK_URL|OPENAI_API_KEY|AVITO_[123]_CLIENT_(?:ID|SECRET))"
    rb"[ \t]*=[ \t]*[^\s#])",
    re.IGNORECASE,
)


def artifact_payloads(data: bytes) -> Iterator[bytes]:
    yield data
    if is_zipfile(BytesIO(data)):
        with ZipFile(BytesIO(data)) as archive:
            for member in archive.infolist():
                if not member.is_dir():
                    yield member.filename.encode()
                    yield from artifact_payloads(archive.read(member))


def test_repository_and_artifacts_contain_no_credentials() -> None:
    env_file = ROOT / ".env"
    values: set[bytes] = set()
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            name, separator, raw = line.removeprefix("export ").partition("=")
            if not separator or not name.strip() or name.lstrip().startswith("#"):
                continue
            raw = raw.strip()
            if raw.startswith(("'", '"')):
                value = raw[1:].split(raw[0], 1)[0]
            else:
                value = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
            if value:
                values.update(
                    value.encode(encoding)
                    for encoding in ("utf-8", "utf-16-le", "utf-16-be")
                )

    files = [
        ROOT / "README.md",
        *(ROOT / "docs").rglob("*"),
        *(ROOT / "build").rglob("*"),
    ]
    for path in files:
        if path.is_file() and any(
            CREDENTIAL_SIGNATURE.search(payload)
            or any(value in payload for value in values)
            for payload in artifact_payloads(path.read_bytes())
        ):
            pytest.fail(
                "В документации или build обнаружены признаки учётных данных",
                pytrace=False,
            )
    assert (ROOT / "README.md").is_file()
    assert {path.name for path in ROOT.glob("*.md")} == {
        "README.md",
        "AGENTS.md",
        "status.md",
    }
    assert all(
        re.fullmatch(r"[A-Z][A-Z0-9_]*=", line)
        for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )
