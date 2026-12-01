"""Project confirmed buyer payment promises against exact open invoices."""

from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, select

from core.domain.installation import PlatformInstallation
from core.domain.models import OutboxEvent
from modules.accounting.trade_settlement_report import invoice_receivables
from modules.finance.schemas import money_str
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.invoice_issuance import InvoiceIssuanceReceipt
from modules.sales.invoice_settlements import collectible_receivable
from modules.sales.models import DealDocument, DealNextStepTaskReceipt, SalesWorkContactReversal
from modules.sales.next_step_command import verify_next_step_task_receipt
from modules.sales.reservation_source import SalesReservationSource
from modules.sales.schemas import SalesWorkContactReceiptOut, SalesWorkPaymentPromise
from modules.sales.work_undo import work_undo_available


async def _latest_promises(session, organization_id, installation_revision, known_before):
    receipt = DealNextStepTaskReceipt
    contact = receipt.command["contact"]
    document_id = contact["document_id"].as_integer()
    version = contact["document_version"].as_integer()
    currency = contact["currency"].as_string()
    reversed_at_cutoff = select(SalesWorkContactReversal.request_key).where(
        SalesWorkContactReversal.request_key == receipt.request_key,
        SalesWorkContactReversal.undone_at < known_before,
    ).exists()
    ranked = select(
        receipt.request_key, document_id.label("document_id"),
        func.row_number().over(
            partition_by=(receipt.deal_id, document_id, version, currency), order_by=receipt.task_id.desc(),
        ).label("rank"),
    ).where(
        receipt.organization_id == organization_id, receipt.installation_revision == installation_revision,
        receipt.created_at < known_before, receipt.command["version"].as_integer() == 4,
        contact["outcome"].as_string() == "promise", ~reversed_at_cutoff,
    ).subquery()
    return (await session.execute(
        select(receipt, OutboxEvent, DealDocument, InvoiceIssuanceReceipt)
        .join(ranked, ranked.c.request_key == receipt.request_key)
        .outerjoin(OutboxEvent, OutboxEvent.id == receipt.event_id)
        .join(DealDocument, (DealDocument.id == ranked.c.document_id) & (DealDocument.deal_id == receipt.deal_id))
        .join(DealOwnership, DealOwnership.deal_id == DealDocument.deal_id)
        .outerjoin(InvoiceIssuanceReceipt, InvoiceIssuanceReceipt.document_id == DealDocument.id)
        .where(ranked.c.rank == 1, DealDocument.kind == "invoice", DealOwnership.organization_id == organization_id)
        .order_by(receipt.task_id)
    )).all()


def _expectation(stored, event, document, issuance, organization_id, known_before):
    row = {"deal_id": document.deal_id, "document_id": document.id, "task_id": stored.task_id}
    try:
        receipt = verify_next_step_task_receipt(stored, event)
        if not isinstance(receipt, SalesWorkContactReceiptOut) or not isinstance(receipt.contact, SalesWorkPaymentPromise):
            raise ValueError("Invalid payment promise")
        if issuance is None or issuance.created_at >= known_before:
            raise ValueError("Issuance not verified at the cutoff")
        source = SalesReservationSource.financial_source_values(document, organization_id, issuance)
        promise = receipt.contact
        if (receipt.deal_id, promise.document_id, promise.document_version, promise.currency) != (
            source["deal_id"], source["document_id"], source["version"], source["currency"],
        ):
            raise ValueError("Payment promise and invoice differ")
    except (HTTPException, ValueError):
        return {**row, "status": "reconciliation_required", "expected_amount": None}, None
    return {
        **row, "document_number": source["number"], "document_version": source["version"],
        "currency": promise.currency, "promised_amount": promise.amount, "promised_on": promise.promised_on.isoformat(),
        "recorded_at": stored.created_at.isoformat(),
        "contract_due_on": source.get("fixed_payment_term", {}).get("due_on"),
        "expected_amount": None,
    }, source


async def customer_expectations(session, organization_id, as_of, start, end, known_before):
    installation = await session.get(PlatformInstallation, 1)
    if (installation is None or installation.organization_id != organization_id
            or installation.updated_at >= known_before):
        return {"coverage": "unavailable", "items": []}
    if not await work_undo_available(session):
        return {"coverage": "unavailable", "items": []}

    promises = await _latest_promises(session, organization_id, installation.revision, known_before)
    results = []
    sources = {}
    reductions_since = {}
    for stored, event, document, issuance in promises:
        row, source = _expectation(stored, event, document, issuance, organization_id, known_before)
        results.append(row)
        if source is None:
            continue
        due = row["contract_due_on"]
        row["overdue_days"] = max(0, (as_of - date.fromisoformat(due)).days) if due else None
        if not source["collectible"]:
            row["status"] = "invoice_unavailable"
        elif row["currency"] != "BYN":
            row["status"] = "cash_currency_unconfirmed"
        else:
            sources[document.id] = source
            reductions_since[document.id] = (stored.created_at, as_of)

    if not sources:
        return {"coverage": "recorded_promises", "items": results}
    targets = dict.fromkeys(sources, "BYN")
    current = await invoice_receivables(session, organization_id, targets, as_of, known_before=known_before)
    # Registered payments cover the promise even if their posting date falls
    # beyond the displayed buckets. The information cutoff still bounds evidence.
    registered = await invoice_receivables(
        session, organization_id, targets, date.max, known_before=known_before, reductions_since=reductions_since,
    )
    for row in results:
        if "status" in row:
            continue
        key = row["document_id"]
        open_now = collectible_receivable(sources[key], current[key])
        after_registered = collectible_receivable(sources[key], registered[key])
        row["confirmed_open_amount"] = open_now["amount"]
        row["status"] = open_now["status"]
        if open_now["status"] == "settled" and row["contract_due_on"] is not None:
            row["overdue_days"] = 0
        if open_now["status"] != "open":
            continue
        if after_registered["status"] not in {"open", "settled"}:
            row["status"] = "reconciliation_required"
            continue
        remaining = Decimal(row["promised_amount"]) - Decimal(after_registered["net_reductions_since"])
        amount = max(Decimal(0), min(remaining, Decimal(open_now["amount"]), Decimal(after_registered["amount"])))
        row["remaining_promise_amount"] = money_str(amount)
        promised_on = date.fromisoformat(row["promised_on"])
        if amount == 0:
            row["status"] = "fulfilled_or_reduced_to_zero"
        elif promised_on <= as_of:
            row["status"] = "at_or_before_cutoff"
        elif promised_on < start:
            row["status"] = "before_period"
        elif promised_on > end:
            row["status"] = "beyond_horizon"
        else:
            row.update(status="expected", expected_amount=money_str(amount))
    return {"coverage": "recorded_promises", "items": results}
