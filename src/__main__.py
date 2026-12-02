import argparse
import json
from pathlib import Path
from typing import get_args

from src.analytics import analyze_demand
from src.bitrix_client import BitrixClient, BitrixError, webhook_url
from src.bitrix_sync import load_mapping, sync
from src.contracts import AccountId, FieldName
from src.excel_exporter import export_excel
from src.extractor import DeterministicRuleExtractor, ExtractionError, OpenAIExtractor
from src.mock_avito import ingest_mock
from src.pipeline import FIELD_NAMES, analyze
from src.storage import Storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Локальная база потребностей клиентов")
    parser.add_argument("--db", type=Path, default=Path("data/demand.sqlite3"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db", help="Создать схему SQLite WAL")
    excel = commands.add_parser(
        "export-excel", help="Сформировать Excel-отчёт по спросу"
    )
    excel.add_argument("--db", type=Path, default=argparse.SUPPRESS)
    excel.add_argument("--out", type=Path, default=Path("build/demand_report.xlsx"))
    excel.add_argument("--fallback-category-price", metavar="РУБЛИ")
    mock = commands.add_parser("mock-avito", help="Загрузить синтетические диалоги")
    mock.add_argument(
        "--followup", action="store_true", help="Включить досланные сообщения"
    )
    analysis = commands.add_parser("analyze", help="Извлечь факты из переписок")
    analysis.add_argument(
        "--mode", choices=("deterministic", "llm"), default="deterministic"
    )
    override = commands.add_parser(
        "override", help="Записать и заблокировать ручную правку"
    )
    override.add_argument(
        "--account", required=True, choices=("avito_1", "avito_2", "avito_3")
    )
    target = override.add_mutually_exclusive_group(required=True)
    target.add_argument("--thread")
    target.add_argument("--deal-id", type=int)
    override.add_argument(
        "--field",
        required=True,
        choices=sorted(set(FIELD_NAMES) | set(get_args(FieldName))),
    )
    override.add_argument("--value", required=True)
    commands.add_parser("b24-inspect", help="Inspect Bitrix24 deal fields")
    b24 = commands.add_parser("b24-sync", help="Synchronize a test deal")
    mode = b24.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--live", action="store_true")
    b24.add_argument("--limit", type=int)
    b24.add_argument("--thread-id")
    args = parser.parse_args(argv)

    if args.command == "b24-inspect":
        try:
            inspection = BitrixClient(webhook_url()).inspection()
            output = Path("build/b24_fields_inspect.json")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(inspection, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except (BitrixError, OSError) as error:
            parser.exit(1, f"{error}\n")
        print(json.dumps(inspection, ensure_ascii=True))
        return 0
    if args.command == "b24-sync":
        if args.limit is not None and args.limit < 1:
            parser.error("--limit must be positive")
        if args.live and (
            args.limit not in (None, 1) or (args.limit != 1 and not args.thread_id)
        ):
            parser.error("--live requires --limit 1 or an unambiguous --thread-id")

    storage = Storage(args.db)
    if args.command == "export-excel" and not storage.path.is_file():
        parser.error("SQLite-база для экспорта не найдена")
    if args.command == "export-excel" and args.out.resolve() == storage.path.resolve():
        parser.error("Путь Excel-отчёта совпадает с путём SQLite-базы")
    storage.initialize()
    if args.command == "export-excel":
        try:
            demand_report = analyze_demand(
                storage, fallback_category_price=args.fallback_category_price
            )
            export_excel(demand_report, args.out)
        except ValueError as error:
            parser.error(str(error))
        except OSError:
            parser.exit(
                1,
                "Не удалось сохранить Excel-отчёт. Проверьте путь и доступ к файлу.\n",
            )
        print(json.dumps([channel.model_dump() for channel in demand_report.channels]))
        return 0
    if args.command == "b24-sync":
        try:
            result = sync(
                storage,
                load_mapping(),
                client=BitrixClient(webhook_url()) if args.live else None,
                thread_id=args.thread_id,
                limit=args.limit,
            )
        except BitrixError as error:
            parser.exit(1, f"{error}\n")
        print(json.dumps(result, ensure_ascii=True))
        return 0
    if args.command == "mock-avito":
        ingest_mock(storage, followup=args.followup)
    if args.command == "analyze":
        try:
            extractor = (
                OpenAIExtractor()
                if args.mode == "llm"
                else DeterministicRuleExtractor()
            )
            report = analyze(storage, extractor)
        except (ExtractionError, RuntimeError) as error:
            parser.exit(1, f"{error}\n")
        print(report.model_dump_json())
        return 0
    if args.command == "override":
        account: AccountId = args.account
        name: FieldName = FIELD_NAMES.get(args.field, args.field)
        try:
            storage.apply_manual_override(
                account,
                args.thread,
                name,
                args.value,
                deal_id=args.deal_id,
            )
        except ValueError:
            parser.exit(
                1,
                "Не удалось применить ручную правку. Проверьте сделку и значение поля.\n",
            )
    print(storage.metrics().model_dump_json())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
