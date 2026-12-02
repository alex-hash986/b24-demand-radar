from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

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

ACCOUNTS: tuple[AccountId, ...] = ("avito_1", "avito_2", "avito_3")
SCENARIOS = (
    (
        "лип-спойлер",
        "привет! за 3500 отдашь? на солярис 17г подойдёт??",
        "На рестайлинг подходит. 4200 минимум.",
        "дорого, пас",
    ),
    (
        "пороги",
        "ку. королла е150 2008, пороги не для е120 случайно?",
        "Для E150, но отправка только в пятницу.",
        "надо завтра, отменяем",
    ),
    (
        "крыло",
        "нужно крыло левое на весту св кросс 20г белое. есть??",
        "Белого левого нет, поставку пока не обещаем.",
        "если появится напишите плз",
    ),
    (
        "брызговики",
        "на рио 2018 комплект? заберу вечером",
        "Да, четыре штуки. Самовывоз до 20:00.",
        "забрал, всё встало, спасибо!",
    ),
)
START = datetime(2026, 1, 15, 9, tzinfo=UTC)


def generate(
    *,
    followup: bool = False,
) -> Iterator[tuple[AvitoThread, DemandCard, tuple[MissingProductRequest, ...]]]:
    for account_number, account_id in enumerate(ACCOUNTS):
        account = Account(channel="avito", account_id=account_id)
        for index, (part, buyer, seller, reply) in enumerate(SCENARIOS):
            thread_id = f"mock-{index + 1:02d}"
            sent_at = START + timedelta(days=account_number, hours=index)
            messages: tuple[AvitoMessage, ...] = (
                AvitoMessage(
                    message_id="m1", sent_at=sent_at, author="buyer", text=buyer
                ),
                AvitoMessage(
                    message_id="m2",
                    sent_at=sent_at + timedelta(minutes=4),
                    author="seller",
                    text=seller,
                ),
                AvitoMessage(
                    message_id="m3",
                    sent_at=sent_at + timedelta(minutes=8),
                    author="buyer",
                    text=reply,
                ),
            )
            if followup:
                messages += (
                    AvitoMessage(
                        message_id="m4",
                        sent_at=sent_at + timedelta(days=1),
                        author="buyer",
                        text=f"ещё уточню: {part} нужен именно на рестайл",
                    ),
                )
            thread = AvitoThread(
                account=account, thread_id=thread_id, messages=messages
            )
            card = DemandCard(
                account=account,
                thread_id=thread_id,
                fields=(
                    ExtractionField(
                        name="part",
                        value=f"{part} (рестайлинг)" if followup else part,
                        source="ai",
                        evidence_message_id="m4" if followup else "m1",
                    ),
                ),
            )
            missing: tuple[MissingProductRequest, ...] = ()
            if index == 2:
                missing = (
                    MissingProductRequest(
                        account=account,
                        thread_id=thread_id,
                        product_key="vesta-cross-left-white-wing",
                        product_name="Белое левое крыло Веста SW Cross",
                        requested_at=sent_at,
                    ),
                )
            yield thread, card, missing


def ingest_mock(storage: Storage, *, followup: bool = False) -> None:
    for thread, card, missing in generate(followup=followup):
        storage.ingest(thread, card, missing)
