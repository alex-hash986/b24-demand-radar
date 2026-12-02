from src.contracts import DTO, ExtractionField, FieldName, MissingProductRequest
from src.extractor import (
    Extractor,
    Fact,
    budget_rubles,
    normalize_product,
    validate_extraction,
)
from src.storage import Storage

FIELD_NAMES: dict[str, FieldName] = {
    "vehicle": "vehicle",
    "item": "part",
    "spec": "spec",
    "budget": "budget_rub",
    "outcome": "outcome",
    "loss_reason": "reason",
    "feedback": "feedback",
    "summary": "summary",
    "missing_product_request": "missing_product_request",
    "quotes": "quotes",
}


class AnalysisReport(DTO):
    threads_processed: int
    fields_written: int
    null_fields_skipped: int
    manual_fields_protected: int


def analyze(storage: Storage, extractor: Extractor) -> AnalysisReport:
    processed = written = skipped = protected = 0
    for key in storage.thread_keys():
        for _ in range(3):
            thread = storage.load_thread(key)
            result = validate_extraction(thread, extractor.extract(thread))
            fields = []
            missing = None
            for result_name, storage_name in FIELD_NAMES.items():
                fact = getattr(result, result_name)
                if isinstance(fact, Fact):
                    value = (
                        budget_rubles(fact.value)
                        if result_name == "budget"
                        else fact.value
                    )
                    message_id = fact.quote.message_id
                elif result_name == "quotes" and result.quotes:
                    value = result.model_dump_json(include={"quotes"})
                    message_id = None
                elif (
                    result_name == "missing_product_request"
                    and result.missing_product_request
                ):
                    request = result.missing_product_request
                    value = request.model_dump_json()
                    message_id = request.quote.message_id
                    price = (
                        budget_rubles(request.desired_price.value)
                        if request.desired_price
                        else None
                    )
                    missing = MissingProductRequest(
                        account=thread.account,
                        thread_id=thread.thread_id,
                        product_key=normalize_product(request.product_name),
                        product_name=request.product_name,
                        evidence_quote=request.quote.text,
                        requested_at=next(
                            msg.sent_at
                            for msg in thread.messages
                            if msg.message_id == message_id
                        ),
                        estimated_price_kopecks=(
                            int(price.replace(".", ""))
                            if "." in price
                            else int(price) * 100
                        )
                        if price
                        else None,
                    )
                else:
                    continue
                if value is not None:
                    fields.append(
                        ExtractionField(
                            name=storage_name,
                            value=value,
                            source="ai",
                            evidence_message_id=message_id,
                        )
                    )
            changes = storage.apply_extraction(thread, tuple(fields), missing)
            if changes is not None:
                processed += 1
                written += changes[0]
                protected += changes[1]
                skipped += len(FIELD_NAMES) - len(fields)
                break
        else:
            raise RuntimeError("Сообщения изменились во время трёх попыток анализа")
    return AnalysisReport(
        threads_processed=processed,
        fields_written=written,
        null_fields_skipped=skipped,
        manual_fields_protected=protected,
    )
