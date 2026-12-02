from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

Channel = Literal["avito", "wb", "ozon"]
AccountId = Literal["avito_1", "avito_2", "avito_3", "wb", "ozon"]
Source = Literal["ai", "manual"]
FieldName = Literal[
    "part",
    "vehicle",
    "year",
    "budget_rub",
    "outcome",
    "reason",
    "spec",
    "feedback",
    "missing_product_request",
    "summary",
    "quotes",
]
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Count = Annotated[int, Field(ge=0)]


class DTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Account(DTO):
    channel: Channel
    account_id: AccountId

    @model_validator(mode="after")
    def matching_channel(self) -> Self:
        if self.account_id.split("_")[0] != self.channel:
            raise ValueError("account must belong to channel")
        return self


class AvitoMessage(DTO):
    message_id: NonEmpty
    sent_at: AwareDatetime
    author: Literal["buyer", "seller"]
    text: NonEmpty


class AvitoThread(DTO):
    account: Account
    thread_id: NonEmpty
    messages: Annotated[tuple[AvitoMessage, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def valid_thread(self) -> Self:
        if self.account.channel != "avito":
            raise ValueError("Avito thread requires an Avito account")
        ids = {message.message_id for message in self.messages}
        if len(ids) != len(self.messages):
            raise ValueError("duplicate message id")
        return self


class ExtractionField(DTO):
    name: FieldName
    value: NonEmpty
    source: Source
    manual_locked: bool = False
    evidence_message_id: NonEmpty | None = None
    updated_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def valid_lock(self) -> Self:
        if self.manual_locked and self.source != "manual":
            raise ValueError("only manual values can be locked")
        return self


class DemandCard(DTO):
    account: Account
    thread_id: NonEmpty
    bitrix_deal_id: Annotated[int, Field(gt=0)] | None = None
    fields: tuple[ExtractionField, ...] = ()

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if len({field.name for field in self.fields}) != len(self.fields):
            raise ValueError("duplicate extraction field")
        return self


class MissingProductRequest(DTO):
    account: Account
    thread_id: NonEmpty
    product_key: NonEmpty
    product_name: NonEmpty
    requested_at: AwareDatetime
    estimated_price_kopecks: Count | None = None
    evidence_quote: str | None = None


class ReportMetrics(DTO):
    accounts: Count
    threads: Count
    messages: Count
    missing_requests: Count
    manual_locked_fields: Count


class ExtractionQuality(DTO):
    field: FieldName
    true_positives: Count
    false_positives: Count
    false_negatives: Count
