import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import get_args

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from src.analytics import AnalyticsReport
from src.contracts import FieldName

CellValue = str | int | float | None
MONEY = '#,##0.00 "₽"'
PERCENT = "0.0%"
SECRET_PATTERN = re.compile(
    r"/rest/\d+/[^/\s\"<>]+|\bsk-[\w-]+|\bBearer\s+\S+|"
    r"\b(?:BITRIX24_WEBHOOK_URL|OPENAI_API_KEY|AVITO_\d+_CLIENT_(?:ID|SECRET))"
    r"\W{1,8}\S+",
    re.IGNORECASE,
)
SECRET_NAMES = (
    "BITRIX24_WEBHOOK_URL",
    "OPENAI_API_KEY",
    *(
        f"AVITO_{number}_CLIENT_{kind}"
        for number in range(1, 4)
        for kind in ("ID", "SECRET")
    ),
)
FIELD_LABELS = {
    "part": "Позиция",
    "vehicle": "Автомобиль",
    "year": "Год",
    "budget_rub": "Бюджет клиента, ₽",
    "outcome": "Извлечённый исход",
    "reason": "Причина отказа",
    "spec": "Характеристики",
    "feedback": "Отзыв",
    "missing_product_request": "Запрос отсутствующей позиции",
    "summary": "Сводка",
    "quotes": "Цитаты из экстракции",
}


def _sheet(
    workbook: Workbook,
    title: str,
    headers: tuple[str, ...],
    rows: Iterable[tuple[CellValue, ...]],
    secrets: tuple[str, ...],
    formats: Mapping[int, str] | None = None,
) -> None:
    sheet = workbook.create_sheet(title)
    sheet.sheet_view.showGridLines = False
    sheet.freeze_panes = "A2"
    widths = [len(header) for header in headers]
    for index, header in enumerate(headers, 1):
        cell = sheet.cell(1, index, header)
        cell.fill = PatternFill("solid", fgColor="243B53")
        cell.font = Font(name="Calibri", bold=True, color="FFFFFF")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 32
    for row_index, row in enumerate(rows, 2):
        for index, value in enumerate(row, 1):
            if isinstance(value, str):
                if SECRET_PATTERN.search(value) or any(
                    secret in value for secret in secrets
                ):
                    value = "[скрыто]"
                value = ILLEGAL_CHARACTERS_RE.sub("\ufffd", value)
                if len(value) > 32767:
                    value = value[:32766] + "…"
            cell = sheet.cell(row_index, index, value)
            if isinstance(value, str):
                cell.data_type = "s"
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if row_index % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="F0F5FA")
            if formats and index in formats:
                cell.number_format = formats[index]
            if value is not None:
                widths[index - 1] = max(
                    widths[index - 1], *(len(line) for line in str(value).split("\n"))
                )
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = min(
            64, max(13, width + 3)
        )
    sheet.auto_filter.ref = sheet.dimensions


def export_excel(report: AnalyticsReport, output: Path) -> None:
    if output.suffix.lower() != ".xlsx":
        raise ValueError("Имя файла отчёта должно оканчиваться на .xlsx")
    secrets = tuple(value for name in SECRET_NAMES if (value := os.environ.get(name)))
    workbook = Workbook()
    workbook.remove(workbook.worksheets[0])
    feedback = {
        (signal.account, signal.thread_id): signal for signal in report.feedback
    }
    feedback_counts = Counter(
        (signal.account, signal.sentiment) for signal in report.feedback
    )
    feedback_counts.update(("total", signal.sentiment) for signal in report.feedback)
    _sheet(
        workbook,
        "Сводка и каналы",
        (
            "Канал",
            "Лиды",
            "Продажи",
            "Отказы",
            "В работе",
            "Запросы новых товаров",
            "Конверсия",
            "Подтверждённая выручка",
            "Запросы по дефициту",
            "Потенциальная выручка по оценённым запросам",
            "Положительные отзывы",
            "Негативные отзывы",
            "Отзывы без классификации",
        ),
        (
            (
                m.account,
                m.total,
                m.won,
                m.lost,
                m.in_progress,
                m.new_product_request,
                m.conversion,
                m.confirmed_revenue,
                m.missed_requests,
                m.estimated_lost_revenue,
                feedback_counts[m.account, "positive"],
                feedback_counts[m.account, "negative"],
                feedback_counts[m.account, "unclassified"],
            )
            for m in report.channels
        ),
        secrets,
        {7: PERCENT, 8: MONEY, 10: MONEY},
    )
    _sheet(
        workbook,
        "Причины отказов",
        (
            "Канал",
            "Причина",
            "Отказы",
            "Доля от отказов",
            "Цитаты",
        ),
        (
            (r.account, r.reason, r.count, r.share_pct / 100, "\n".join(r.quotes))
            for r in report.loss_reasons
        ),
        secrets,
        {4: PERCENT},
    )
    _sheet(
        workbook,
        "Дефицит и новые товары",
        (
            "Канал",
            "Ключ позиции",
            "Позиция",
            "Запросы",
            "Средняя названная цена",
            "Основания оценки",
            "С названной ценой",
            "По цене категории",
            "Без оценки",
            "Цена категории",
            "Потенциальная выручка",
            "Цитаты покупателей",
        ),
        (
            (
                r.account,
                r.product_key,
                r.position,
                r.requests_count,
                r.avg_stated_price,
                ", ".join(r.pricing_basis),
                r.stated_price_count,
                r.category_fallback_count,
                r.unpriced_count,
                r.fallback_category_price,
                r.estimated_lost_revenue,
                "\n".join(r.quotes),
            )
            for r in report.missed_demand
        ),
        secrets,
        {5: MONEY, 10: MONEY, 11: MONEY},
    )
    names = get_args(FieldName)

    def details() -> Iterable[tuple[CellValue, ...]]:
        for deal in report.deals:
            signal = feedback.get((deal.account, deal.thread_id))
            row: list[CellValue] = [
                deal.account,
                deal.thread_id,
                deal.bitrix_deal_id,
                deal.status,
                signal.sentiment if signal else None,
                signal.quote if signal else None,
            ]
            for name in names:
                field = deal.fields.get(name)
                if field:
                    row.extend(
                        (
                            field.value,
                            "manual_locked" if field.manual_locked else field.source,
                            field.evidence_message_id,
                        )
                    )
                else:
                    row.extend((None, None, None))
            yield tuple(row)

    _sheet(
        workbook,
        "Детализация сделок",
        (
            "Канал",
            "ID треда",
            "ID сделки Битрикс24",
            "Статус",
            "Тональность отзыва",
            "Цитата отзыва",
            *(
                header
                for name in names
                for header in (
                    FIELD_LABELS[name],
                    f"{FIELD_LABELS[name]} · источник",
                    f"{FIELD_LABELS[name]} · ID сообщения",
                )
            ),
        ),
        details(),
        secrets,
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, suffix=".xlsx", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        workbook.save(temporary)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
