"""Organization-scoped cash forecast from posted cash and approved supplier plans."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import and_, select

from modules.accounting import (
    fx_revaluation,
    service,
    supplier_expense_calendar,
    supplier_expense_claims,
    supplier_expense_payment_plans,
)
from modules.accounting.models import BankAccountMapping, BankImportReceipt, Entry, Line
from modules.finance.schemas import money_str

EXTERNAL = {"operating", "investing", "financing"}


async def ledger_cash(
    session, org_id, as_of, actual_from, end, known_before, *,
    include_opening_balance=True, include_opening_adjustments=False,
):
    valuation = await fx_revaluation.valuation_currencies(session, org_id, end, known_before=known_before)
    receipt = BankImportReceipt
    receipt_scope = [receipt.entry_id == Entry.id, receipt.organization_id == Entry.organization_id,
                     receipt.bank_account == Line.account_code, receipt.digest == Entry.digest,
                     receipt.source == Entry.source]
    if known_before is not None:
        receipt_scope.append(receipt.created_at < known_before)
    query = select(Entry, Line, receipt.source_transaction_id, receipt.snapshot["mapping"]).join(
        Line, Line.entry_id == Entry.id,
    ).outerjoin(receipt, and_(*receipt_scope)).where(
        Entry.organization_id == org_id, Entry.posting_date <= end, Line.cash.is_(True),
    )
    if known_before is not None:
        query = query.where(Entry.created_at < known_before)
    if not include_opening_balance:
        query = query.where(Entry.posting_date >= actual_from)
    query = query.order_by(Entry.posting_date, Entry.id, Line.id)
    totals = defaultdict(lambda: defaultdict(Decimal))
    evidence = set()
    unknown = set()
    actual = []
    future = []
    for entry, line, bank_source_id, bank_mapping in (await session.execute(query)).all():
        if line.id in valuation:
            continue
        currency = line.currency
        amount = line.amount if currency == "BYN" else line.original_amount
        activity = line.cash_activity or "unclassified"
        movement = {
            "entry_id": entry.id, "line_id": line.id, "source": entry.source, "account": line.account_code,
            "operation": entry.operation, "posting_date": entry.posting_date.isoformat(),
            "currency": currency, "direction": line.side,
            "amount": money_str(amount) if amount is not None else None,
            "book_value_byn": money_str(line.amount), "activity": activity, "opening_adjustment": entry.opening,
        }
        if bank_source_id is not None and isinstance(bank_mapping, dict):
            mapping_id, version = bank_mapping.get("mapping_id"), bank_mapping.get("version")
            if type(mapping_id) is int and mapping_id > 0 and type(version) is int and version > 0:
                movement.update(bank_source_id=bank_source_id, bank_mapping_id=mapping_id, bank_mapping_version=version)
        if entry.posting_date > as_of:
            future.append(movement)
            continue
        if amount is None:
            unknown.add(currency)
        else:
            evidence.add(currency)
            signed = amount if line.side == "debit" else -amount
            totals[currency]["opening"] += signed
            if not entry.opening and entry.posting_date >= actual_from:
                if activity in EXTERNAL:
                    totals[currency]["inflow" if line.side == "debit" else "outflow"] += amount
                else:
                    totals[currency][activity + "_net"] += signed
        if (include_opening_adjustments or not entry.opening) and entry.posting_date >= actual_from:
            actual.append(movement)
    return totals, evidence, unknown, actual, future


def _payment_item(plan, cash_currency):
    posted = plan.get("fulfillment")
    if posted:
        cash_currency = posted["cash_currency"]
        amount = posted["cash_amount"]
        on = posted["posting_date"]
    else:
        amount = (plan["amount"] if cash_currency == plan["currency"] else
                  plan["estimate_byn"] if cash_currency == "BYN" else None)
        on = plan["planned_on"]
    return {
        "plan_id": plan["plan_id"], "revision": plan["revision"], "status": plan["status"],
        "expense_entry_id": plan["expense_entry_id"], "bank_mapping_id": plan["bank_mapping_id"],
        "currency": plan["currency"], "nominal": plan["amount"], "cash_currency": cash_currency,
        "cash_amount": amount, "cash_on": on, "planned_on": plan["planned_on"],
        "estimate_byn": plan["estimate_byn"], "contract_due_on": (plan["contract_term"] or {}).get("due_on"),
        "expense_source": plan["expense_source"],
        "fx_estimate": posted is None and plan["fx_estimate"], "fulfillment": posted,
        **({"payment_return": plan["payment_return"]} if "payment_return" in plan else {}),
        **({"reconciliation_bank_payments": plan["reconciliation_bank_payments"]}
           if "reconciliation_bank_payments" in plan else {}),
    }


async def payment_items(session, org_id, plans, known_before):
    ids = {row["bank_mapping_id"] for row in plans}
    mappings = dict((await session.execute(select(BankAccountMapping.id, BankAccountMapping.currency).where(
        BankAccountMapping.organization_id == org_id, BankAccountMapping.id.in_(ids),
        BankAccountMapping.created_at < known_before,
    ))).all()) if ids else {}
    return [_payment_item(plan, mappings.get(plan["bank_mapping_id"])) for plan in plans]


def _projection(totals, evidence, unknown, items, future, start, end, size, *, unknown_actual=(), expected=None):
    expected = None if expected is None else [row for row in expected if row["status"] == "expected"]
    currencies = sorted(evidence | unknown | {item["cash_currency"] for item in items if item["cash_currency"]}
                        | {movement["currency"] for movement in future}
                        | {row["currency"] for row in expected or ()})
    daily = defaultdict(lambda: defaultdict(Decimal))
    incomplete = set()
    recorded = {movement["entry_id"] for movement in future}
    overdue = defaultdict(Decimal)
    excluded = []
    for item in items:
        currency = item["cash_currency"]
        cash_amount = item["cash_amount"]
        status = item["status"]
        if status in {"fulfilled", "cancelled"}:
            continue
        if cash_amount is None or status not in {"approved", "statement_recorded"}:
            excluded.append({**item, "reason": "unapproved" if status == "planned" else "reconciliation"})
            continue
        on = date.fromisoformat(item["cash_on"])
        if on < start:
            if on == start - timedelta(days=1):
                excluded.append({**item, "reason": "due_at_cutoff"})
            else:
                overdue[currency] += Decimal(cash_amount)
                excluded.append({**item, "reason": "overdue", "included_in_overdue_stress": True})
        elif on > end:
            excluded.append({**item, "reason": "beyond_horizon"})
        elif status == "approved":
            daily[currency, on]["approved_outflow"] += Decimal(cash_amount)
            item["included_in_projection"] = True
        elif item["fulfillment"]["entry_id"] in recorded:
            item["included_in_projection"] = True
        else:
            excluded.append({**item, "reason": "reconciliation"})

    for movement in future:
        on = date.fromisoformat(movement["posting_date"])
        key = (movement["currency"], on)
        if movement["amount"] is None:
            incomplete.add(key)
            continue
        amount = Decimal(movement["amount"])
        debit = movement["direction"] == "debit"
        activity = movement["activity"]
        if movement["opening_adjustment"]:
            daily[key]["recorded_opening_adjustment_net"] += amount if debit else -amount
        elif activity in EXTERNAL:
            daily[key]["recorded_inflow" if debit else "recorded_outflow"] += amount
        else:
            daily[key]["recorded_" + activity + "_net"] += amount if debit else -amount

    for row in expected or ():
        key = (row["currency"], date.fromisoformat(row["promised_on"]))
        daily[key]["expected_customer_inflow"] += Decimal(row["expected_amount"])

    projections = []
    for currency in currencies:
        ledger = totals[currency]
        known_opening = currency in evidence and currency not in unknown
        known_actual = currency in evidence and currency not in unknown_actual
        known_balance = known_opening
        amount = ledger["opening"]
        horizon_minimum = None
        first_shortfall = None
        balance_known_through = None
        rows = []
        for offset in range(0, (end - start).days + 1, size):
            first = start + timedelta(days=offset)
            last = min(first + timedelta(days=size - 1), end)
            parts = defaultdict(Decimal)
            complete_bucket = True
            bucket_minimum = None
            bucket_shortfall = None
            for day_offset in range((last - first).days + 1):
                on = first + timedelta(days=day_offset)
                key = (currency, on)
                complete_bucket = complete_bucket and key not in incomplete
                known_balance = known_balance and key not in incomplete
                day = daily[key]
                for field, value in day.items():
                    parts[field] += value
                amount += day["recorded_inflow"] - day["recorded_outflow"] - day["approved_outflow"]
                amount += day["recorded_opening_adjustment_net"] + day["recorded_internal_net"] + day["recorded_unclassified_net"]
                amount += day["expected_customer_inflow"]
                if known_balance:
                    balance_known_through = on
                    if bucket_minimum is None or amount < bucket_minimum[0]:
                        bucket_minimum = (amount, on)
                    if amount < 0 and bucket_shortfall is None:
                        bucket_shortfall = on
            if bucket_minimum is not None and (horizon_minimum is None or bucket_minimum[0] < horizon_minimum[0]):
                horizon_minimum = bucket_minimum
            first_shortfall = first_shortfall or bucket_shortfall
            rows.append({
                "from": first.isoformat(), "to": last.isoformat(),
                "approved_outflow": money_str(parts["approved_outflow"]),
                **({"expected_customer_inflow": money_str(parts["expected_customer_inflow"])}
                   if expected is not None else {}),
                "overdue_stress_outflow": money_str(overdue[currency] if offset == 0 else Decimal(0)),
                **{f"recorded_{key}": money_str(parts[f"recorded_{key}"]) if complete_bucket else None
                   for key in ("inflow", "outflow", "internal_net", "unclassified_net", "opening_adjustment_net")},
                "outflow": money_str(parts["recorded_outflow"] + parts["approved_outflow"]) if complete_bucket else None,
                "projected_balance": money_str(amount) if known_balance else None,
                "minimum_projected_balance": money_str(bucket_minimum[0]) if known_balance else None,
                "minimum_on": bucket_minimum[1].isoformat() if known_balance else None,
                "first_shortfall_on": bucket_shortfall.isoformat() if bucket_shortfall else None,
                "balance_after_overdue_stress": money_str(amount - overdue[currency]) if known_balance else None,
            })
        projections.append({
            "currency": currency, "opening_balance": money_str(ledger["opening"]) if known_opening else None,
            "opening_evidence": "posted_ledger" if known_opening else "unknown",
            "actual": {key: money_str(ledger[key]) if known_actual else None
                       for key in ("inflow", "outflow", "internal_net", "unclassified_net")},
            "minimum_projected_balance": money_str(horizon_minimum[0]) if known_balance else None,
            "minimum_on": horizon_minimum[1].isoformat() if known_balance else None,
            "first_shortfall_on": first_shortfall.isoformat() if first_shortfall else None,
            "balance_known_through": balance_known_through.isoformat() if balance_known_through else None,
            "buckets": rows,
        })
    return projections, excluded


async def link_direct_bank_payments(session, org_id, movements, *, as_of, known_before):
    """Attach verified supplier documents or mark disputed transfers for reconciliation."""
    candidates = {}
    duplicates = set()
    for row in movements:
        entry_id = row["entry_id"]
        if row["operation"] != "bank_settlement" or row["direction"] != "credit" or "supplier_plan_id" in row:
            continue
        if entry_id in candidates:
            duplicates.add(entry_id)
        candidates[entry_id] = row
    for entry_id in duplicates:
        candidates.pop(entry_id)
    if not candidates or not await supplier_expense_calendar.schema_ready(session):
        return {}
    calendar = await supplier_expense_calendar.calendar(
        session, org_id, as_of, known_before=known_before, include_settled=True,
    )
    payables = calendar["payables"]
    disputed = {row["entry_id"] for payable in payables for row in payable.get("reconciliation_bank_payments", ())}
    for entry_id in disputed.intersection(candidates):
        candidates[entry_id]["supplier_reconciliation_required"] = True
    matches = supplier_expense_calendar.direct_bank_payment_matches(payables, candidates)
    for entry_id, (source, settlement) in matches.items():
        candidates[entry_id]["supplier_expense_source"] = source
        candidates[entry_id]["supplier_settlement"] = settlement
    return matches


def _unscheduled_payables(payables, items, booked):
    scheduled = defaultdict(Decimal)
    for item in items:
        if item["status"] == "statement_recorded" and item.get("payment_return"):
            # The verified return reverses the entire payment, leaving the payable uncovered.
            continue
        if item["status"] in {"planned", "approved", "statement_recorded"}:
            scheduled[item["expense_entry_id"]] += Decimal(item["nominal"])
    result = []
    for payable in payables:
        source = payable["source"]
        conflict_rows = payable.get("reconciliation_bank_payments")
        if source is None or conflict_rows:
            # Several verified charges can share a known balance while still needing payment reconciliation.
            result.append({
                "reason": "reconciliation", "source_candidates": payable["source_candidates"],
                "currency": payable["currency"] if not conflict_rows else None,
                "amount": payable["outstanding"] if not conflict_rows else None,
                "book_amount_byn": payable["book_amount_byn"],
                **({"reconciliation_bank_payments": conflict_rows} if conflict_rows else {}),
            })
            continue
        entry_id = source["entry_id"]
        remainder = Decimal(payable["outstanding"]) - scheduled[entry_id] - booked[entry_id]
        if remainder > 0:
            result.append({
                "reason": "unscheduled", "source": source, "currency": payable["currency"],
                "amount": money_str(remainder), "supplier": payable["supplier"],
                "contract_due_on": (payable["term"] or {}).get("due_on"), "term_status": payable["status"],
            })
    return result


async def confirmed_customer_projection(session, org_id, as_of, start, end, known_before, groups):
    from modules.finance.customer_debts import customer_debts
    from modules.finance.customer_expectations import customer_expectations

    expectations = await customer_expectations(session, org_id, as_of, start, end, known_before)
    debts = await customer_debts(session, org_id, as_of, known_before, groups, expectations)
    review_references = {row["document_reference"] for row in debts["review"]}
    for row in expectations["items"]:
        if (row["status"] in {"expected", "before_period", "beyond_horizon"}
                and f"sales:document:{row['document_id']}" in review_references):
            row.update(status="reconciliation_required", expected_amount=None)
    return expectations, debts


async def forecast(session, org_id, *, as_of, actual_from, mode, periods, include_customer_expectations=False):
    if as_of > supplier_expense_calendar.today() or actual_from > as_of:
        raise service.AccountingError("Choose an actual period ending no later than today")
    known_before = supplier_expense_calendar.day_cutoff(as_of)
    size = 7 if mode == "week" else 1
    start = as_of + timedelta(days=1)
    end = as_of + timedelta(days=periods * size)
    snapshot = await supplier_expense_payment_plans.plan_snapshot(
        session, org_id, as_of, known_before=known_before, include_customer_groups=include_customer_expectations,
        include_direct=True,
    )
    items = await payment_items(session, org_id, snapshot["payment_plans"], known_before)
    totals, evidence, unknown, actual, future = await ledger_cash(
        session, org_id, as_of, actual_from, end, known_before,
    )
    unknown_actual = {row["currency"] for row in actual if row["amount"] is None}
    projections, excluded = _projection(
        totals, evidence, unknown, items, future, start, end, size, unknown_actual=unknown_actual,
    )
    plan_links = {item["fulfillment"]["entry_id"]: item for item in items if item["fulfillment"]}
    return_links = {item["payment_return"]["entry_id"]: item
                    for item in items if item.get("payment_return")}
    for movement in [*actual, *future]:
        entry_id = movement["entry_id"]
        returned = return_links.get(entry_id)
        item = plan_links.get(entry_id) or returned
        if item is not None:
            movement["supplier_plan_id"] = item["plan_id"]
            movement["supplier_expense_source"] = item["expense_source"]
        if returned is not None:
            movement["supplier_original_payment_entry_id"] = returned["payment_return"]["original_entry_id"]
    await link_direct_bank_payments(session, org_id, actual, as_of=as_of, known_before=known_before)
    await link_direct_bank_payments(session, org_id, future, as_of=end, known_before=known_before)
    await supplier_expense_claims.link_cash_movements(
        session, org_id, actual, first=actual_from, last=as_of, known_before=known_before,
    )
    await supplier_expense_claims.link_cash_movements(
        session, org_id, future, first=start, last=end, known_before=known_before,
    )
    booked = defaultdict(Decimal)
    for entry_id, (source, settlement) in snapshot["future_direct_payments"].items():
        if entry_id not in plan_links:
            booked[source["entry_id"]] += Decimal(settlement["amount"])
    result = {
        "organization_id": org_id, "scope": "supplier_payment_plan_liquidity", "as_of": as_of.isoformat(),
        "actual_from": actual_from.isoformat(), "actual_basis": "posted_ledger_known_at_cutoff",
        "projected_from": start.isoformat(), "projected_to": end.isoformat(),
        "projected_basis": "approved_supplier_plans_and_registered_future_payments",
        "mode": mode, "bucket_size_days": size,
        "currencies": projections, "supplier_payments": items, "excluded_payments": excluded,
        "actual_movements": actual, "recorded_future_movements": future,
        "unscheduled_payables": [*_unscheduled_payables(snapshot["payables"], items, booked),
                                 *snapshot["uncovered_supplier_positions"]],
    }
    if include_customer_expectations:
        expectations, debts = await confirmed_customer_projection(
            session, org_id, as_of, start, end, known_before, snapshot["customer_groups"],
        )
        result["customer_expectations"] = expectations
        result["customer_debts"] = debts
        if expectations["coverage"] != "unavailable":
            with_expected, _ = _projection(
                totals, evidence, unknown, items, future, start, end, size,
                unknown_actual=unknown_actual, expected=expectations["items"],
            )
            result["with_customer_expectations"] = {"currencies": with_expected}
    return result
