"""Usage accounting and the daily ledger summary (review §4.4 "最小账本").

The ledger already knows *what* happened; this module adds the money question:
one model call produced how many tokens, at which price version, for which
ticket.  Three rules from the review are encoded here, not in a prompt:

* **No usage means no amount.**  ``amount`` is ``None`` (SQL ``NULL``), never
  ``0``.  A zero-token call is a different fact from a call nobody measured.
* **A price is a versioned table entry.**  Tokens are multiplied by the entry
  selected for ``(provider, model_revision)``; a missing entry stays
  ``unknown`` instead of inventing a number.
* **One request settles once.**  ``request_id`` is the idempotency key.  The
  adapter enforces it with a unique index; :func:`settle_final_usage` refuses
  non-final stream chunks so a streaming response cannot book a partial bill.

The module is pure: no clock, no SQLite, no I/O.  The adapter stores the
returned :class:`Usage` and the daily report is built from those rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Sequence

#: One million tokens is the unit the price tables quote.
PER_MILLION = Decimal(1_000_000)
#: The stored amount is an integer number of millionths of a currency unit,
#: which makes sums exact and keeps ``NULL`` free for "unknown".
MICROS_PER_UNIT = 1_000_000
MICRO = Decimal("0.000001")

COST_PROVIDER = "provider"  # the provider itself settled the bill
COST_PRICED = "priced"      # real usage x a versioned price-table entry
COST_UNKNOWN = "unknown"    # no usage, or no price entry: amount stays NULL
COST_SOURCES = frozenset({COST_PROVIDER, COST_PRICED, COST_UNKNOWN})

#: Review §4.4: "时间用 UTC，展示用上海时间".  A fixed +08:00 offset is used
#: deliberately: the report must not change shape because a tzdata package is
#: missing on the host, and mainland China has no DST.
SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")


class UsageError(ValueError):
    """A usage report cannot be trusted or interpreted."""


def _decimal(value: Any, *, where: str) -> Decimal:
    if isinstance(value, bool):
        raise UsageError(f"{where} must be a number, got a bool")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise UsageError(f"{where} is not a decimal: {value!r}") from exc
    if not result.is_finite():
        raise UsageError(f"{where} must be finite, got {value!r}")
    return result


def _optional_tokens(value: Any, *, where: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise UsageError(f"{where} must be an integer or None, got {value!r}")
    if value < 0:
        raise UsageError(f"{where} must be >= 0, got {value}")
    return value


def amount_micros_for(amount: Any, *, where: str = "amount") -> int:
    """Turn a currency amount into exact integer micro-units."""

    micros = (_decimal(amount, where=where) * MICROS_PER_UNIT).quantize(
        Decimal(1), rounding=ROUND_HALF_UP
    )
    return int(micros)


def format_micros(micros: int | None) -> str:
    """Render an integer micro amount as a fixed-point string."""

    if micros is None:
        return "未知"
    return str((Decimal(micros) / MICROS_PER_UNIT).quantize(MICRO))


@dataclass(frozen=True)
class Price:
    """One versioned entry of the price table (currency per million tokens)."""

    provider: str
    model: str
    currency: str
    input_per_million: Decimal
    output_per_million: Decimal
    cache_read_per_million: Decimal = Decimal(0)
    cache_write_per_million: Decimal = Decimal(0)
    version: str = ""

    def __post_init__(self) -> None:
        for name in ("provider", "model", "currency"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise UsageError(f"price.{name} must be a non-empty string")
        for name in (
            "input_per_million",
            "output_per_million",
            "cache_read_per_million",
            "cache_write_per_million",
        ):
            value = _decimal(getattr(self, name), where=f"price.{name}")
            if value < 0:
                raise UsageError(f"price.{name} must be >= 0")
            object.__setattr__(self, name, value)


@dataclass(frozen=True)
class PriceBook:
    """The price table a settlement is allowed to use, plus its version."""

    prices: tuple[Price, ...] = ()
    version: str = ""

    def lookup(self, provider: str, model_revision: str) -> Price | None:
        for price in self.prices:
            if price.provider == provider and price.model == model_revision:
                return price
        return None


DEFAULT_PRICE_BOOK = PriceBook()


@dataclass(frozen=True)
class Usage:
    """One settled model request.

    ``amount_micros is None`` is the only representation of "unknown cost";
    it must never be written as a numeric zero.  ``cost_source`` says *why*
    the amount is known (provider settlement or a priced token count) and
    ``price_version`` records which table produced it.
    """

    provider: str
    request_id: str
    model_revision: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    amount_micros: int | None = None
    currency: str = ""
    price_version: str = ""
    cost_source: str = COST_UNKNOWN
    ticket_id: str | None = None
    attempt_id: str | None = None
    #: Retries and subtasks point at the ticket whose budget they consume.
    #: The daily report rolls them up by this id, so three attempts of one
    #: ticket stay one line and one cost total.
    parent_ticket_id: str | None = None
    occurred_at: float = 0.0
    received_at: float = 0.0

    def __post_init__(self) -> None:
        for name in ("provider", "request_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise UsageError(f"usage.{name} must be a non-empty string")
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
        ):
            object.__setattr__(
                self, name, _optional_tokens(getattr(self, name), where=f"usage.{name}")
            )
        if self.amount_micros is not None:
            if isinstance(self.amount_micros, bool) or not isinstance(
                self.amount_micros, int
            ):
                raise UsageError("usage.amount_micros must be an integer or None")
            if self.amount_micros < 0:
                raise UsageError("usage.amount_micros must be >= 0")
        if self.cost_source not in COST_SOURCES:
            raise UsageError(f"unknown cost source: {self.cost_source!r}")
        if self.amount_micros is None and self.currency:
            # A currency without an amount would print as "USD 未知" and
            # invite a reader to treat it as zero; drop it instead.
            object.__setattr__(self, "currency", "")
        if self.amount_micros is not None and not self.currency:
            raise UsageError("a known amount needs a currency")
        for name in ("ticket_id", "attempt_id", "parent_ticket_id"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                object.__setattr__(self, name, None)

    # -- views -------------------------------------------------------------

    @property
    def amount(self) -> Decimal | None:
        if self.amount_micros is None:
            return None
        return (Decimal(self.amount_micros) / MICROS_PER_UNIT).quantize(MICRO)

    @property
    def root_ticket_id(self) -> str | None:
        """The ticket whose budget this row consumes (subtask -> parent)."""

        return self.parent_ticket_id or self.ticket_id

    @property
    def has_usage(self) -> bool:
        """True when at least one real counter (or a provider amount) exists."""

        if self.amount_micros is not None:
            return True
        return any(
            value is not None
            for value in (
                self.input_tokens,
                self.output_tokens,
                self.cache_read_tokens,
                self.cache_write_tokens,
            )
        )

    @property
    def settled_at(self) -> float:
        return self.occurred_at or self.received_at

    # -- constructors ------------------------------------------------------

    @classmethod
    def from_tokens(
        cls,
        *,
        provider: str,
        request_id: str,
        model_revision: str = "",
        input_tokens: int | None = 0,
        output_tokens: int | None = 0,
        cache_read_tokens: int | None = 0,
        cache_write_tokens: int | None = 0,
        price_book: PriceBook = DEFAULT_PRICE_BOOK,
        ticket_id: str | None = None,
        attempt_id: str | None = None,
        parent_ticket_id: str | None = None,
        occurred_at: float = 0.0,
    ) -> "Usage":
        """Settle real token counts against a versioned price table.

        A token counter of ``None`` means "not reported"; ``0`` means "reported
        as zero".  Only the latter is billable as a known zero.
        """

        price = price_book.lookup(provider, model_revision)
        if price is None:
            return cls(
                provider=provider,
                request_id=request_id,
                model_revision=model_revision,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                amount_micros=None,
                currency="",
                price_version=price_book.version,
                cost_source=COST_UNKNOWN,
                ticket_id=ticket_id,
                attempt_id=attempt_id,
                parent_ticket_id=parent_ticket_id,
                occurred_at=occurred_at,
            )
        # amount(micros) = tokens * price(currency per million tokens)
        micros = (
            Decimal(input_tokens or 0) * price.input_per_million
            + Decimal(output_tokens or 0) * price.output_per_million
            + Decimal(cache_read_tokens or 0) * price.cache_read_per_million
            + Decimal(cache_write_tokens or 0) * price.cache_write_per_million
        ).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        return cls(
            provider=provider,
            request_id=request_id,
            model_revision=model_revision,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            amount_micros=int(micros),
            currency=price.currency,
            price_version=price.version or price_book.version,
            cost_source=COST_PRICED,
            ticket_id=ticket_id,
            attempt_id=attempt_id,
            parent_ticket_id=parent_ticket_id,
            occurred_at=occurred_at,
        )

    @classmethod
    def from_provider(
        cls,
        *,
        provider: str,
        request_id: str,
        amount: Any,
        currency: str,
        model_revision: str = "",
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        ticket_id: str | None = None,
        attempt_id: str | None = None,
        parent_ticket_id: str | None = None,
        occurred_at: float = 0.0,
    ) -> "Usage":
        """A provider's own settlement; no local price table is consulted."""

        return cls(
            provider=provider,
            request_id=request_id,
            model_revision=model_revision,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            amount_micros=amount_micros_for(amount),
            currency=currency,
            price_version="",
            cost_source=COST_PROVIDER,
            ticket_id=ticket_id,
            attempt_id=attempt_id,
            parent_ticket_id=parent_ticket_id,
            occurred_at=occurred_at,
        )

    @classmethod
    def unknown(
        cls,
        *,
        provider: str,
        request_id: str,
        model_revision: str = "",
        ticket_id: str | None = None,
        attempt_id: str | None = None,
        parent_ticket_id: str | None = None,
        occurred_at: float = 0.0,
    ) -> "Usage":
        """A request whose usage the client never received.

        This is the "无 usage" case: ``amount`` is ``None`` and the daily
        report lists it under 未知费用 instead of adding a zero.
        """

        return cls(
            provider=provider,
            request_id=request_id,
            model_revision=model_revision,
            amount_micros=None,
            cost_source=COST_UNKNOWN,
            ticket_id=ticket_id,
            attempt_id=attempt_id,
            parent_ticket_id=parent_ticket_id,
            occurred_at=occurred_at,
        )

    # -- serialisation -----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "request_id": self.request_id,
            "model_revision": self.model_revision,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "amount_micros": self.amount_micros,
            "currency": self.currency,
            "price_version": self.price_version,
            "cost_source": self.cost_source,
            "ticket_id": self.ticket_id,
            "attempt_id": self.attempt_id,
            "parent_ticket_id": self.parent_ticket_id,
            "occurred_at": self.occurred_at,
            "received_at": self.received_at,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Usage":
        return cls(
            provider=str(row["provider"]),
            request_id=str(row["request_id"]),
            model_revision=str(row.get("model_revision") or ""),
            input_tokens=row.get("input_tokens"),
            output_tokens=row.get("output_tokens"),
            cache_read_tokens=row.get("cache_read_tokens"),
            cache_write_tokens=row.get("cache_write_tokens"),
            amount_micros=row.get("amount_micros"),
            currency=str(row.get("currency") or ""),
            price_version=str(row.get("price_version") or ""),
            cost_source=str(row.get("cost_source") or COST_UNKNOWN),
            ticket_id=row.get("ticket_id"),
            attempt_id=row.get("attempt_id"),
            parent_ticket_id=row.get("parent_ticket_id"),
            occurred_at=float(row.get("occurred_at") or 0.0),
            received_at=float(row.get("received_at") or 0.0),
        )


def price_book_from_config(data: Any) -> PriceBook:
    """Read ``[pricing]`` from the config, refusing malformed entries.

    ``[pricing]`` is optional.  Its absence yields an empty book: a token
    count is still recorded, but the amount stays ``None`` instead of being
    guessed.  Adding a price later means a new ``version`` and a new row, not
    a silent rewrite of history.
    """

    if data is None:
        return DEFAULT_PRICE_BOOK
    if not isinstance(data, Mapping):
        raise UsageError("[pricing] must be a table")
    version = str(data.get("version") or "").strip()
    raw_models = data.get("models", ())
    if not isinstance(raw_models, (list, tuple)):
        raise UsageError("[pricing].models must be an array of tables")
    prices: list[Price] = []
    for index, item in enumerate(raw_models):
        if not isinstance(item, Mapping):
            raise UsageError(f"[pricing].models[{index}] must be a table")
        prices.append(
            Price(
                provider=str(item.get("provider") or ""),
                model=str(item.get("model") or ""),
                currency=str(item.get("currency") or ""),
                input_per_million=item.get("input_per_million", 0),
                output_per_million=item.get("output_per_million", 0),
                cache_read_per_million=item.get("cache_read_per_million", 0),
                cache_write_per_million=item.get("cache_write_per_million", 0),
                version=str(item.get("version") or version),
            )
        )
    return PriceBook(tuple(prices), version)


def settle_final_usage(
    report: Mapping[str, Any],
    *,
    price_book: PriceBook = DEFAULT_PRICE_BOOK,
    ticket_id: str | None = None,
    attempt_id: str | None = None,
    parent_ticket_id: str | None = None,
    now: float = 0.0,
) -> Usage | None:
    """Turn one executor usage report into a :class:`Usage`, or ``None``.

    The model client reports usage while streaming; only the chunk marked
    ``final`` settles the bill.  ``None`` therefore means "nothing to book
    yet", never "booked zero".  Repeated finals are safe: the adapter's unique
    ``(provider, request_id)`` index keeps exactly one row.
    """

    if not isinstance(report, Mapping):
        raise UsageError(f"usage report must be an object, got {type(report).__name__}")
    if report.get("final") is False:
        return None
    provider = str(report.get("provider") or "").strip()
    request_id = str(report.get("request_id") or "").strip()
    if not provider or not request_id:
        raise UsageError("usage report needs a non-empty provider and request_id")
    try:
        occurred_at = float(report.get("occurred_at") or now or 0.0)
    except (TypeError, ValueError) as exc:
        raise UsageError(f"usage.occurred_at is not a number: {report.get('occurred_at')!r}") from exc
    tokens = {
        name: report.get(name)
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
        )
    }
    amount = report.get("amount")
    if amount is not None:
        return Usage.from_provider(
            provider=provider,
            request_id=request_id,
            amount=amount,
            currency=str(report.get("currency") or ""),
            model_revision=str(report.get("model_revision") or ""),
            input_tokens=tokens["input_tokens"],
            output_tokens=tokens["output_tokens"],
            ticket_id=ticket_id,
            attempt_id=attempt_id,
            parent_ticket_id=parent_ticket_id,
            occurred_at=occurred_at,
        )
    if any(value is not None for value in tokens.values()):
        return Usage.from_tokens(
            provider=provider,
            request_id=request_id,
            model_revision=str(report.get("model_revision") or ""),
            input_tokens=tokens["input_tokens"],
            output_tokens=tokens["output_tokens"],
            cache_read_tokens=tokens["cache_read_tokens"],
            cache_write_tokens=tokens["cache_write_tokens"],
            price_book=price_book,
            ticket_id=ticket_id,
            attempt_id=attempt_id,
            parent_ticket_id=parent_ticket_id,
            occurred_at=occurred_at,
        )
    return Usage.unknown(
        provider=provider,
        request_id=request_id,
        model_revision=str(report.get("model_revision") or ""),
        ticket_id=ticket_id,
        attempt_id=attempt_id,
        parent_ticket_id=parent_ticket_id,
        occurred_at=occurred_at,
    )


# -- daily report -----------------------------------------------------------

@dataclass(frozen=True)
class CurrencyTotal:
    currency: str
    amount_micros: int
    requests: int

    @property
    def amount(self) -> Decimal:
        return (Decimal(self.amount_micros) / MICROS_PER_UNIT).quantize(MICRO)


@dataclass(frozen=True)
class TicketCost:
    ticket_id: str
    currency: str
    amount_micros: int
    requests: int

    @property
    def amount(self) -> Decimal:
        return (Decimal(self.amount_micros) / MICROS_PER_UNIT).quantize(MICRO)


@dataclass(frozen=True)
class DailyReport:
    day: str
    timezone_name: str
    new_tickets: int
    active_tickets: int
    backlog: int
    accepted: int
    blocked: int
    waiting_answer: int
    waiting_review: int
    requests: int
    billed_requests: int
    attempt_count: int
    costs: tuple[CurrencyTotal, ...]
    unknown: tuple[Usage, ...]
    top_ticket: TicketCost | None

    @property
    def coverage(self) -> Decimal | None:
        if self.requests == 0:
            return None
        return (Decimal(self.billed_requests) / Decimal(self.requests)).quantize(
            Decimal("0.0001")
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "timezone": self.timezone_name,
            "new_tickets": self.new_tickets,
            "active_tickets": self.active_tickets,
            "backlog": self.backlog,
            "accepted": self.accepted,
            "blocked": self.blocked,
            "waiting_answer": self.waiting_answer,
            "waiting_review": self.waiting_review,
            "requests": self.requests,
            "billed_requests": self.billed_requests,
            "attempt_count": self.attempt_count,
            "coverage": None if self.coverage is None else str(self.coverage),
            "costs": [
                {
                    "currency": item.currency,
                    "amount": str(item.amount),
                    "requests": item.requests,
                }
                for item in self.costs
            ],
            "unknown_requests": len(self.unknown),
            "unknown": [
                {
                    "provider": usage.provider,
                    "request_id": usage.request_id,
                    "ticket_id": usage.root_ticket_id,
                }
                for usage in self.unknown
            ],
            "top_ticket": (
                None
                if self.top_ticket is None
                else {
                    "ticket_id": self.top_ticket.ticket_id,
                    "currency": self.top_ticket.currency,
                    "amount": str(self.top_ticket.amount),
                    "requests": self.top_ticket.requests,
                }
            ),
        }


def day_bounds(day: str | None = None, *, now: datetime | None = None) -> tuple[str, float, float]:
    """Return ``(YYYY-MM-DD, start_epoch, end_epoch)`` for one Shanghai day."""

    if day is None:
        local = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI).date()
    else:
        try:
            local = date.fromisoformat(day)
        except ValueError as exc:
            raise UsageError(f"day must be YYYY-MM-DD, got {day!r}") from exc
    start = datetime(local.year, local.month, local.day, tzinfo=SHANGHAI)
    end = start + timedelta(days=1)
    return local.isoformat(), start.timestamp(), end.timestamp()


def _ticket_accepted(ticket: Mapping[str, Any], start: float, end: float) -> bool:
    """Best available proxy until a real acceptance record exists.

    The prototype has no acceptance writer (``Ticket.done`` is never set by
    the loop), so this counts a *done* ticket whose last report falls in the
    day.  The report label says 验收通过; an operator can tell from the zero
    that no acceptance was recorded.
    """

    if not ticket.get("done"):
        return False
    report = ticket.get("last_report") or {}
    at = float(report.get("at") or 0.0)
    return start <= at < end


def build_daily_report(
    *,
    day: str | None = None,
    usage: Sequence[Usage],
    tickets: Iterable[Mapping[str, Any]] = (),
    now: datetime | None = None,
) -> DailyReport:
    """Aggregate one Shanghai day, deduplicated by ``ticket_id``.

    The same request is counted once even if a caller passes it twice, and
    three attempts of one ticket contribute one ticket row: retries and
    subtasks roll up to ``parent_ticket_id or ticket_id``.
    """

    day_text, start, end = day_bounds(day, now=now)
    ticket_list = [ticket for ticket in tickets if isinstance(ticket, Mapping)]

    deduped: dict[tuple[str, str], Usage] = {}
    for item in usage:
        if start <= item.settled_at < end:
            key = (item.provider, item.request_id)
            if key not in deduped or deduped[key].received_at > item.received_at:
                deduped[key] = item

    today_usage = list(deduped.values())
    roots: set[str] = set()
    per_ticket: dict[str, dict[str, Any]] = {}
    costs: dict[str, list[int]] = {}
    unknown: list[Usage] = []
    billed = 0
    for item in today_usage:
        root = item.root_ticket_id
        if root:
            roots.add(root)
            bucket = per_ticket.setdefault(root, {"requests": 0, "micros": {}})
            bucket["requests"] += 1
        if item.amount_micros is None:
            unknown.append(item)
            continue
        billed += 1
        entry = costs.setdefault(item.currency, [0, 0])
        entry[0] += item.amount_micros
        entry[1] += 1
        if root:
            bucket = per_ticket[root]["micros"]
            bucket[item.currency] = bucket.get(item.currency, 0) + item.amount_micros

    new_ids: set[str] = set()
    backlog = accepted = blocked = waiting_answer = waiting_review = 0
    for ticket in ticket_list:
        created_at = float(ticket.get("created_at") or 0.0)
        if start <= created_at < end:
            ticket_id = str(ticket.get("id") or "").strip()
            if ticket_id:
                new_ids.add(ticket_id)
        if not ticket.get("done"):
            backlog += 1
        if _ticket_accepted(ticket, start, end):
            accepted += 1
        stage = str(ticket.get("stage") or "")
        if stage == "blocked":
            blocked += 1
        elif stage == "waiting_answer":
            waiting_answer += 1
        elif stage == "waiting_review":
            waiting_review += 1

    currency_totals = tuple(
        CurrencyTotal(currency=currency.strip() or "?", amount_micros=values[0], requests=values[1])
        for currency, values in sorted(costs.items())
    )

    top_ticket: TicketCost | None = None
    if currency_totals:
        # Cross-currency amounts are not comparable; pick the currency with the
        # largest known spend, then the most expensive ticket inside it.
        lead = max(currency_totals, key=lambda item: (item.amount_micros, item.currency))
        best_id = ""
        best_micros = -1
        best_requests = 0
        for ticket_id, bucket in per_ticket.items():
            micros = bucket["micros"].get(lead.currency, 0)
            if micros > best_micros:
                best_id = ticket_id
                best_micros = micros
                best_requests = bucket["requests"]
        if best_micros > 0:
            top_ticket = TicketCost(
                ticket_id=best_id,
                currency=lead.currency,
                amount_micros=best_micros,
                requests=best_requests,
            )

    return DailyReport(
        day=day_text,
        timezone_name="Asia/Shanghai",
        new_tickets=len(new_ids),
        active_tickets=len(roots | new_ids),
        backlog=backlog,
        accepted=accepted,
        blocked=blocked,
        waiting_answer=waiting_answer,
        waiting_review=waiting_review,
        requests=len(today_usage),
        billed_requests=billed,
        attempt_count=len(today_usage),
        costs=currency_totals,
        unknown=tuple(unknown),
        top_ticket=top_ticket,
    )


def render_daily_report(report: DailyReport) -> str:
    """The human-readable daily summary (Markdown, stable for tests)."""

    coverage = "—" if report.coverage is None else f"{report.coverage * 100:.1f}%"
    lines = [
        f"# 日报 {report.day}（{report.timezone_name}）",
        "",
        "| 口径 | 数量 |",
        "|---|---|",
        f"| 本日新增任务 | {report.new_tickets} |",
        f"| 本日有记录任务（按 ticket 去重） | {report.active_tickets} |",
        f"| 当前积压 | {report.backlog} |",
        f"| 当日验收通过 | {report.accepted} |",
        f"| 当前阻塞 | {report.blocked} |",
        f"| 待回答 | {report.waiting_answer} |",
        f"| 待验收 | {report.waiting_review} |",
        f"| 请求数（按 request_id 去重） | {report.requests} |",
        f"| 计费请求 / 总请求 | {report.billed_requests} / {report.requests} |",
        f"| 计费覆盖率 | {coverage} |",
        "",
        f"- 去重口径：{report.attempt_count} 次尝试记录 → {report.active_tickets} 件任务",
        "",
        "## 已知费用（按币种分列）",
        "",
    ]
    if report.costs:
        lines.extend(["| 币种 | 金额 | 计费请求 |", "|---|---|---|"])
        for item in report.costs:
            lines.append(f"| {item.currency} | {item.amount} | {item.requests} |")
    else:
        lines.append("无（没有可计价的 usage）")
    lines.extend(
        [
            "",
            "## 未知费用（金额为空，不按 0 计入）",
            "",
        ]
    )
    if report.unknown:
        for usage in report.unknown[:20]:
            lines.append(
                f"- {usage.provider}/{usage.request_id}"
                f"（ticket {usage.root_ticket_id or '未关联'}）"
            )
        if len(report.unknown) > 20:
            lines.append(f"- … 另有 {len(report.unknown) - 20} 条")
    else:
        lines.append("无")
    lines.extend(["", "## 最贵任务", ""])
    if report.top_ticket is None:
        lines.append("无（没有已知费用）")
    else:
        top = report.top_ticket
        lines.append(f"- {top.ticket_id}：{top.currency} {top.amount}")
    return "\n".join(lines) + "\n"
