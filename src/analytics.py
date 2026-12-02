from collections import Counter, defaultdict
from typing import Literal, get_args

from src.contracts import DTO, AccountId
from src.extractor import (
    Outcome,
    budget_rubles,
    normalize_product,
    stated_budget_rubles,
)
from src.storage import Storage

PricingBasis = Literal["stated_price", "category_fallback", "unpriced"]
Sentiment = Literal["positive", "negative", "unclassified"]


class Field(DTO):
    value: str
    source: str
    manual_locked: bool
    evidence_message_id: str | None
    quote: str | None
    buyer_evidence: bool
    updated_at: str | None


class Deal(DTO):
    account: str
    thread_id: str
    bitrix_deal_id: int | None
    status: str
    fields: dict[str, Field]


class LossReason(DTO):
    account: str
    reason: str
    count: int
    share_pct: float
    quotes: tuple[str, ...]


class Feedback(DTO):
    account: str
    thread_id: str
    sentiment: Sentiment
    text: str
    quote: str | None


class MissingRequest(DTO):
    product_key: str
    position: str
    stated_kopecks: int | None
    buyer_quotes: tuple[str, ...]


class MissedDemand(DTO):
    account: str
    product_key: str
    position: str
    requests_count: int
    avg_stated_price: float | None
    estimated_lost_revenue: float | None
    pricing_basis: tuple[PricingBasis, ...]
    stated_price_count: int
    category_fallback_count: int
    unpriced_count: int
    fallback_category_price: float | None
    quotes: tuple[str, ...]


class ChannelMetrics(DTO):
    account: str
    total: int
    won: int
    lost: int
    in_progress: int
    new_product_request: int
    conversion: float
    confirmed_revenue: float
    missed_requests: int
    estimated_lost_revenue: float | None


class AnalyticsReport(DTO):
    channels: tuple[ChannelMetrics, ...]
    loss_reasons: tuple[LossReason, ...]
    missed_demand: tuple[MissedDemand, ...]
    feedback: tuple[Feedback, ...]
    deals: tuple[Deal, ...]


def price_kopecks(value: str) -> int:
    normalized = budget_rubles(value)
    if normalized is None:
        raise ValueError(
            "Ожидается неотрицательная цена в рублях с точностью до копеек"
        )
    whole, _, fraction = normalized.partition(".")
    return int(whole) * 100 + int(fraction or "0")


def _feedback(deal: Deal) -> Feedback | None:
    field = deal.fields.get("feedback")
    if field is None:
        return None
    text = field.value.casefold()
    positive = any(
        word in text for word in ("спасибо", "доволен", "отлично", "понравил")
    )
    negative = any(
        word in text
        for word in ("недоволен", "не доволен", "не понравил", "плохо", "брак", "ужас")
    )
    sentiment: Sentiment = (
        "negative" if negative else ("positive" if positive else "unclassified")
    )
    return Feedback(
        account=deal.account,
        thread_id=deal.thread_id,
        sentiment=sentiment,
        text=field.value,
        quote=field.quote if field.buyer_evidence else None,
    )


def _missed(
    account: str, requests: list[MissingRequest], fallback: int | None
) -> tuple[list[MissedDemand], float | None]:
    groups: dict[str, list[MissingRequest]] = defaultdict(list)
    for request in requests:
        groups[request.product_key].append(request)
    result = []
    estimated_total = priced_total = 0
    for key, items in sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0])):
        prices = [
            item.stated_kopecks for item in items if item.stated_kopecks is not None
        ]
        remaining = len(items) - len(prices)
        fallback_count = remaining if fallback is not None else 0
        unpriced = remaining - fallback_count
        amount = sum(prices) + fallback_count * (fallback or 0)
        basis: list[PricingBasis] = []
        if prices:
            basis.append("stated_price")
        if fallback_count:
            basis.append("category_fallback")
        if unpriced:
            basis.append("unpriced")
        priced = len(prices) + fallback_count
        priced_total += priced
        estimated_total += amount
        result.append(
            MissedDemand(
                account=account,
                product_key=key,
                position=items[0].position,
                requests_count=len(items),
                avg_stated_price=sum(prices) / (100 * len(prices)) if prices else None,
                estimated_lost_revenue=amount / 100 if priced else None,
                pricing_basis=tuple(basis),
                stated_price_count=len(prices),
                category_fallback_count=fallback_count,
                unpriced_count=unpriced,
                fallback_category_price=fallback / 100
                if fallback_count and fallback is not None
                else None,
                quotes=tuple(
                    dict.fromkeys(
                        quote for item in items for quote in item.buyer_quotes
                    )
                ),
            )
        )
    return result, estimated_total / 100 if priced_total else None


def analyze_demand(
    storage: Storage, *, fallback_category_price: str | None = None
) -> AnalyticsReport:
    fallback = (
        price_kopecks(fallback_category_price)
        if fallback_category_price is not None
        else None
    )
    fields: dict[tuple[str, str], dict[str, Field]] = defaultdict(dict)
    buyer_messages: dict[tuple[str, str], list[str]] = defaultdict(list)
    requests: dict[tuple[str, str], dict[str, MissingRequest]] = defaultdict(dict)
    with storage.connect() as db:
        db.execute("BEGIN")
        threads = db.execute(
            "SELECT account_id, thread_id, bitrix_deal_id FROM threads ORDER BY account_id, thread_id"
        ).fetchall()
        for (
            account,
            thread,
            name,
            value,
            source,
            locked,
            evidence,
            updated,
            quote,
            author,
        ) in db.execute(
            """SELECT f.account_id, f.thread_id, f.name, f.value, f.source,
                      f.manual_locked, f.evidence_message_id, f.updated_at, m.body, m.author
               FROM field_states AS f LEFT JOIN messages AS m
               ON (m.account_id, m.thread_id, m.message_id) =
                  (f.account_id, f.thread_id, f.evidence_message_id)
               ORDER BY f.account_id, f.thread_id, f.name"""
        ):
            fields[account, thread][name] = Field(
                value=value,
                source=source,
                manual_locked=bool(locked),
                evidence_message_id=evidence,
                quote=quote,
                buyer_evidence=author == "buyer",
                updated_at=updated,
            )
        for account, thread, body in db.execute(
            """SELECT m.account_id, m.thread_id, m.body FROM messages AS m
               WHERE m.author = 'buyer' AND EXISTS (
                   SELECT 1 FROM missing_products AS p
                   WHERE (p.account_id, p.thread_id) = (m.account_id, m.thread_id)
               ) ORDER BY m.account_id, m.thread_id, m.sent_at, m.message_id"""
        ):
            buyer_messages[account, thread].append(body)
        for account, thread, key, position, price in db.execute(
            """SELECT account_id, thread_id, product_key, product_name, estimated_price_kopecks
               FROM missing_products ORDER BY account_id, thread_id, requested_at, product_key"""
        ):
            normalized = normalize_product(key) or key
            card = fields[account, thread]
            part = card.get("part")
            position_text = normalize_product(position)
            part_words = set(normalize_product(part.value).split()) if part else set()
            part_quote = (
                part.quote
                if part is not None
                and part.buyer_evidence
                and bool(part_words)
                and part_words.issubset(position_text.split())
                else None
            )
            quotes = tuple(
                body
                for body in buyer_messages[account, thread]
                if (position_text and position_text in normalize_product(body))
                or normalized in normalize_product(body)
                or body == part_quote
            )
            previous = requests[account, thread].get(normalized)
            if previous is None or (
                previous.stated_kopecks is None and price is not None
            ):
                requests[account, thread][normalized] = MissingRequest(
                    product_key=normalized,
                    position=position,
                    stated_kopecks=price,
                    buyer_quotes=quotes,
                )

    deals = []
    feedback = []
    by_account: dict[str, list[Deal]] = defaultdict(list)
    requests_by_account: dict[str, list[MissingRequest]] = defaultdict(list)
    for account, thread, deal_id in threads:
        card = fields[account, thread]
        outcome = card.get("outcome")
        missing = requests[account, thread]
        status = (
            outcome.value
            if outcome and outcome.value in get_args(Outcome)
            else ("new_product_request" if missing else "in_progress")
        )
        deal = Deal(
            account=account,
            thread_id=thread,
            bitrix_deal_id=deal_id,
            status=status,
            fields=card,
        )
        deals.append(deal)
        by_account[account].append(deal)
        requests_by_account[account].extend(missing.values())
        if signal := _feedback(deal):
            feedback.append(signal)

    metrics = []
    loss_reasons = []
    missed_demand = []
    avito_accounts = {
        account for account in get_args(AccountId) if account.startswith("avito_")
    }
    for account in ("total", *sorted(avito_accounts | by_account.keys())):
        scope = deals if account == "total" else by_account[account]
        scope_requests = (
            [item for items in requests_by_account.values() for item in items]
            if account == "total"
            else requests_by_account[account]
        )
        missed, estimate = _missed(account, scope_requests, fallback)
        missed_demand.extend(missed)
        counts = Counter(deal.status for deal in scope)
        reasons: dict[str, list[str | None]] = defaultdict(list)
        revenue = 0
        for deal in scope:
            if deal.status == "won":
                budget = deal.fields.get("budget_rub")
                if budget:
                    normalized_budget = budget_rubles(budget.value)
                    stated = (
                        stated_budget_rubles(budget.quote or "")
                        if budget.buyer_evidence
                        else None
                    )
                    if normalized_budget is not None and (
                        budget.source == "manual"
                        or (
                            stated is not None
                            and price_kopecks(stated)
                            == price_kopecks(normalized_budget)
                        )
                    ):
                        revenue += price_kopecks(normalized_budget)
            if deal.status == "lost":
                reason = deal.fields.get("reason")
                key = reason.value.casefold().strip() if reason else "unspecified"
                reasons[key].append(reason.quote if reason else None)
        for reason_key, reason_quotes in sorted(
            reasons.items(), key=lambda pair: (-len(pair[1]), pair[0])
        ):
            loss_reasons.append(
                LossReason(
                    account=account,
                    reason=reason_key,
                    count=len(reason_quotes),
                    share_pct=100 * len(reason_quotes) / counts["lost"],
                    quotes=tuple(
                        dict.fromkeys(quote for quote in reason_quotes if quote)
                    ),
                )
            )
        metrics.append(
            ChannelMetrics(
                account=account,
                total=len(scope),
                won=counts["won"],
                lost=counts["lost"],
                in_progress=counts["in_progress"],
                new_product_request=counts["new_product_request"],
                conversion=counts["won"] / len(scope) if scope else 0.0,
                confirmed_revenue=revenue / 100,
                missed_requests=len(scope_requests),
                estimated_lost_revenue=estimate,
            )
        )
    return AnalyticsReport(
        channels=tuple(metrics),
        loss_reasons=tuple(loss_reasons),
        missed_demand=tuple(missed_demand),
        feedback=tuple(feedback),
        deals=tuple(deals),
    )
