"""Posted customer receivables that still need an expected payment date."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import func, or_, select

from modules.accounting.documents import bank_settlement_fact
from modules.accounting.invoice_fulfillment import correction_chain
from modules.accounting.models import Entry, Line
from modules.accounting.schemas import LineInput
from modules.accounting.trade_settlement_report import invoice_receivables
from modules.finance.schemas import money_str
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.invoice_issuance import InvoiceIssuanceReceipt
from modules.sales.invoice_settlements import collectible_receivable, foreign_receivable_dimensions
from modules.sales.models import DealDocument
from modules.sales.reservation_source import SalesReservationSource


def _journal_references(groups):
    return [
        {key: move[key] for key in ("entry_id", "line_id", "date", "side", "amount_byn")}
        for group in groups for move in group["movements"]
    ]


def _debt_source(groups):
    row = groups[0]
    return {
        "position_keys": [group["key"] for group in groups],
        "document_reference": row["document"],
        "counterparty": row["counterparty"],
        "contract": row["contract"],
        "book_amount_byn": money_str(sum((Decimal(group["closing_byn"]) for group in groups), Decimal(0))),
        "source_movements": _journal_references(groups),
    }


async def _future_unassigned_credits(session, org_id, as_of, known_before, accounts):
    """Find booked bank credits with incomplete invoice analytics at the information cutoff."""
    if not accounts:
        return []
    party, contract, document = (
        func.nullif(func.trim(Line.dimensions[field].as_string()), "")
        for field in ("counterparty", "contract", "settlement_document")
    )
    rows = (await session.execute(
        select(Entry.id, Line.id, Entry.posting_date, Line.account_code, Line.amount, party, contract, document)
        .join(Line, Line.entry_id == Entry.id)
        .where(
            Entry.organization_id == org_id, Entry.posting_date > as_of, Entry.created_at < known_before,
            Entry.operation == "bank_settlement", Line.account_code.in_(accounts),
            Line.category == "asset", Line.cash.is_(False), Line.side == "credit",
            or_(party.is_(None), contract.is_(None), document.is_(None)),
        ).order_by(Entry.posting_date, Entry.id, Line.id)
    )).all()
    return [{
        "account": account, "counterparty": buyer, "contract": agreement, "document": reference,
        "movements": [{"entry_id": entry_id, "line_id": line_id, "date": on.isoformat(),
                       "side": "credit", "amount_byn": money_str(amount)}],
    } for entry_id, line_id, on, account, amount, buyer, agreement, reference in rows]


def _mirrored_bank_lines(original, reversal):
    if len(original) != 2 or len(reversal) != 2:
        return False
    fields = {"account_id", "account_code", "category", "cash"} | (LineInput.model_fields.keys() - {"account", "side"})
    return all(left.side != right.side and all(getattr(left, field) == getattr(right, field) for field in fields)
               for left, right in zip(sorted(original, key=lambda line: line.cash),
                                      sorted(reversal, key=lambda line: line.cash), strict=True))


async def _fully_reversed_receipts(session, org_id, as_of, known_before, candidates):
    """A known, exact and still-effective reversal removes only the matching ambiguity."""
    if not candidates:
        return set()
    originals = (await session.scalars(select(Entry).where(
        Entry.organization_id == org_id, Entry.id.in_(candidates), Entry.created_at < known_before,
        Entry.operation == "bank_settlement", Entry.rule_version == "bank-byn-v1", Entry.correction_of.is_(None),
    ))).all()
    entries, _ = await correction_chain(session, org_id, originals, known_before=known_before)
    children = defaultdict(list)
    for entry in entries.values():
        if entry.correction_of is not None:
            children[entry.correction_of].append(entry)
    pairs = []
    for original in originals:
        if len(children[original.id]) != 1:
            continue
        correction, = children[original.id]
        if (children[correction.id] or correction.opening or correction.posting_date < original.posting_date
                or original.posting_date <= as_of < correction.posting_date):
            continue
        pairs.append((original, correction))
    if not pairs:
        return set()
    lines = defaultdict(list)
    for line in await session.scalars(select(Line).where(Line.entry_id.in_({entry.id for pair in pairs for entry in pair}))):
        lines[line.entry_id].append(line)
    cancelled_ids = set()
    for original, correction in pairs:
        fact = bank_settlement_fact(original, lines[original.id])
        if fact and fact["direction"] == "receipt" and _mirrored_bank_lines(lines[original.id], lines[correction.id]):
            cancelled_ids.update((original.id, correction.id))
    return cancelled_ids


def _partition_positions(rows, unassigned):
    invoices = defaultdict(list)
    legacy, review = [], []
    for row in rows:
        if Decimal(row["closing_byn"]) <= 0 or row["classification"] in {"customer_advance", "customer_return_credit"}:
            continue
        ambiguous = [
            credit for credit in unassigned[row["account"]]
            if all(not row[field] or not credit[field] or row[field] == credit[field]
                   for field in ("counterparty", "contract", "document"))
        ]
        if row["balance_kind"] != "receivable" or ambiguous:
            review.append({
                **_debt_source([row]), "reason": "settlement_analytics_require_review",
                "unassigned_credit_movements": _journal_references(ambiguous),
            })
            continue
        reference = row["document"]
        if reference.startswith("sales:document:"):
            suffix = reference.removeprefix("sales:document:")
            if len(suffix) <= 10 and suffix.isascii() and suffix.isdecimal() and 0 < int(suffix) < 2**31:
                invoices[int(suffix)].append(row)
            else:
                review.append({**_debt_source([row]), "reason": "invoice_source_unverified"})
        elif row["currencies"] == ["BYN"]:
            legacy.append({
                **_debt_source([row]), "currency": "BYN", "confirmed_open_amount": row["closing_byn"],
                "undated_amount": row["closing_byn"], "contract_due_on": None, "overdue_days": None,
                "reason": "ledger_only_customer_debt",
            })
        else:
            review.append({**_debt_source([row]), "reason": "cash_currency_unconfirmed"})
    # Never count an invoice whose other account position was sent to review.
    blocked = {row["document_reference"] for row in review}
    for key in list(invoices):
        if invoices[key][0]["document"] in blocked:
            review.append({**_debt_source(invoices.pop(key)), "reason": "settlement_analytics_require_review"})
    return invoices, legacy, review


async def _verified_sources(session, org_id, ids, known_before):
    if not ids:
        return {}, {}
    documents = (await session.execute(
        select(DealDocument, InvoiceIssuanceReceipt).join(DealOwnership, DealOwnership.deal_id == DealDocument.deal_id)
        .join(InvoiceIssuanceReceipt, InvoiceIssuanceReceipt.document_id == DealDocument.id)
        .where(DealOwnership.organization_id == org_id, DealDocument.kind == "invoice",
               DealDocument.id.in_(ids), InvoiceIssuanceReceipt.created_at < known_before)
    )).all()
    sources, dimensions = {}, {}
    for document, issuance in documents:
        try:
            source = SalesReservationSource.financial_source_values(document, org_id, issuance)
        except ValueError:
            continue
        sources[document.id] = source
        if source["currency"] != "BYN":
            dimensions[document.id] = await foreign_receivable_dimensions(session, document)
    return sources, dimensions


async def open_invoice_terms(session, org_id, groups, as_of, known_before):
    """Attach terms only to open ledger positions with an authenticated invoice."""
    invoices, _, _ = _partition_positions(groups, defaultdict(list))
    sources, dimensions = await _verified_sources(session, org_id, invoices, known_before)
    if not sources:
        return {}
    positions = await invoice_receivables(
        session, org_id, {key: source["currency"] for key, source in sources.items()},
        as_of, known_before=known_before, exact_dimensions=dimensions,
    )
    terms = {}
    for key, source in sources.items():
        verified = _confirmed_row(source, positions[key], invoices[key], as_of)
        if "reason" not in verified:
            for group in invoices[key]:
                terms[group["key"]] = {field: verified[field] for field in (
                    "deal_id", "document_id", "document_number", "contract_due_on", "overdue_days",
                )}
    return terms


def _confirmed_row(source, position, groups, as_of):
    row = _debt_source(groups)
    if source is None:
        return {**row, "reason": "invoice_source_unverified"}
    due = (source.get("fixed_payment_term") or {}).get("due_on")
    row.update(
        deal_id=source["deal_id"], document_id=source["document_id"], document_number=source["number"],
        document_version=source["version"], currency=source["currency"], contract_due_on=due,
        overdue_days=max(0, (as_of - date.fromisoformat(due)).days) if due else None,
    )
    basis = collectible_receivable(source, position)
    if basis["status"] != "open" or (source["currency"] == "BYN" and basis["amount"] != row["book_amount_byn"]):
        return {**row, "reason": "invoice_balance_requires_review"}
    return {**row, "confirmed_open_amount": basis["amount"]}


async def customer_debts(session, org_id, as_of, known_before, groups, expectations):
    accounts = {group["account"] for group in groups if Decimal(group["closing_byn"]) > 0}
    future_credits = await _future_unassigned_credits(session, org_id, as_of, known_before, accounts)
    candidates = [group for group in groups if not group["analytics_complete"] and Decimal(group["closing_byn"]) < 0]
    candidates.extend(future_credits)
    reversed_ids = await _fully_reversed_receipts(
        session, org_id, as_of, known_before,
        {move["entry_id"] for group in candidates for move in group["movements"]},
    )
    unassigned = defaultdict(list)
    for group in candidates:
        if any(move["entry_id"] not in reversed_ids for move in group["movements"]):
            unassigned[group["account"]].append(group)
    active_groups = [group for group in groups if group["analytics_complete"]
                     or any(move["entry_id"] not in reversed_ids for move in group["movements"])]
    invoices, undated, review = _partition_positions(active_groups, unassigned)
    sources, dimensions = await _verified_sources(session, org_id, invoices, known_before)
    targets = {key: source["currency"] for key, source in sources.items()}
    current = await invoice_receivables(
        session, org_id, targets, as_of, known_before=known_before, exact_dimensions=dimensions,
    ) if targets else {}
    byn = {key: currency for key, currency in targets.items() if currency == "BYN" and current[key]["status"] == "open"}
    future = await invoice_receivables(
        session, org_id, byn, date.max, known_before=known_before,
        reductions_since=dict.fromkeys(byn, (known_before, as_of)),
    ) if byn else {}
    promises = {row["document_id"]: row for row in expectations["items"] if "document_version" in row}
    # Unverified latest contacts cannot be silently reclassified as missing dates.
    unverified = {row["document_id"] for row in expectations["items"] if "document_version" not in row}
    for key, basis_groups in invoices.items():
        row = _confirmed_row(sources.get(key), current.get(key), basis_groups, as_of)
        promise = promises.get(key, {})
        if "reason" in row:
            review.append(row)
        elif row["currency"] != "BYN":
            review.append({**row, "reason": "cash_currency_unconfirmed", "promised_on": promise.get("promised_on")})
        elif expectations["coverage"] == "unavailable" or key in unverified:
            review.append({**row, "reason": "promise_history_requires_review"})
        elif future[key]["status"] not in {"open", "settled"}:
            review.append({**row, "reason": "future_balance_requires_review"})
        else:
            confirmed = Decimal(row["confirmed_open_amount"])
            registered = min(confirmed, Decimal(future[key]["net_reductions_since"]))
            still_due = max(Decimal(0), min(confirmed - registered, Decimal(future[key]["amount"])))
            scheduled = Decimal(promise["remaining_promise_amount"]) if promise.get("status") in {
                "expected", "before_period", "beyond_horizon",
            } else Decimal(0)
            if still_due > scheduled:
                undated.append({
                    **row, "undated_amount": money_str(still_due - scheduled),
                    "registered_future_reductions": money_str(registered),
                    "valid_promise_amount": money_str(scheduled),
                    "last_promised_on": promise.get("promised_on"),
                    "reason": "promise_expired" if promise.get("status") == "at_or_before_cutoff" else "no_expected_date",
                })

    totals = defaultdict(Decimal)
    for row in undated:
        totals[row["currency"]] += Decimal(row["undated_amount"])
    return {
        "basis": "posted_trade_receivables_known_at_cutoff",
        "coverage": "requires_review" if review else "confirmed",
        "undated": undated,
        "review": review,
        "undated_totals_by_currency": {currency: money_str(total) for currency, total in sorted(totals.items())},
    }
