"""Strict boundary for AD's source-scoped, date-level corporate schedules.

This module neither retrieves observations nor infers an absent event. The full
owner response is retained in the frozen input, including lineage and coverage.
"""

from datetime import date
from decimal import Decimal, InvalidOperation

from ashare_quant.core.validation import digest, require

MODEL = {
    "schema": "aq.corporate-date-model.v1",
    "cash_availability": "before_open_on_payment_session",
    "share_credit": "before_open_on_credit_session",
    "share_tradability": "before_open_on_tradable_session",
    "fractional_shares": "reject_nonintegral_entitlement",
    "tax": "gross_cash_no_tax",
    "corrections": "immutable_run_reject_changed_source",
    "record_basis": "native_quantity_at_record_close",
}

POLICY = (
    "Source-scoped distributions with fixed record-close holdings; cash payment, "
    "share credit and tradability use their separate before-open session dates; "
    "gross cash without withholding; nonintegral share entitlements rejected."
)
STAGES = ("record", "cash", "stock_credit", "stock_tradable")


def number(value, field):
    if value is None or value == "":
        value = "0"
    try:
        require(isinstance(value, str), f"CORPORATE_DECIMAL_STRING_REQUIRED:{field}")
        result = Decimal(value)
        require(result.is_finite() and result >= 0, f"CORPORATE_INVALID_NUMBER:{field}")
        return result
    except InvalidOperation as exc:
        raise ValueError(f"CORPORATE_INVALID_NUMBER:{field}") from exc


def iso(value, field, fallback=None):
    if value is None or value == "":
        value = fallback
    require(isinstance(value, str), f"CORPORATE_DATE_REQUIRED:{field}")
    require(str(date.fromisoformat(value)) == value, f"CORPORATE_INVALID_DATE:{field}")
    return value


SETTLEMENT_DATE_POLICY = "distribution_missing_dates_v1"
SETTLEMENT_FIELDS = {"payment_date", "share_credit_date", "new_shares_tradable_date"}


def _settlement_gap(issue):
    return (isinstance(issue, dict) and issue.get("reason") == "missing" and issue.get("field") in SETTLEMENT_FIELDS
            and bool(issue.get("event_id")))


def _model_date(row, key, fallback, basis, *, assume):
    if not row.get(key) and assume:
        row.setdefault("settlement_date_assumptions", {})[key] = {
            "assumed_date": fallback, "source_date": None, "basis": basis,
        }
    return iso(row.get(key), key, fallback=fallback)


def settlement_date_assumptions(rows):
    return [
        {"event_id": row["event_id"], "security": row["security"], "ex_date": row["ex_date"],
         "dates": row["settlement_date_assumptions"]}
        for row in rows if row.get("settlement_date_assumptions")
    ]


def schedule_rows(doc, ids, window, calendar):
    """Validate source evidence, then select without assuming account ownership.

    A selected payment/credit may have a record date before this run. Keep that
    source event; Inputs separately checks whether the starting account can own
    it. Only record-close quantities captured inside the run create entitlements.
    """
    schedule = doc.get("corporate_schedule")
    if schedule is None:
        return None
    require(not doc.get("actions"), "CORPORATE_LEGACY_ACTIONS_MUST_NOT_MIX")
    require(doc.get("corporate_account_model") == MODEL, "CORPORATE_DATE_MODEL_NOT_ACCEPTED")
    require(doc.get("research_model") != "price_only_no_actions", "CORPORATE_PRICE_ONLY_CONFLICT")
    require(schedule.get("schema") == "ad.aq-corporate-actions.v1", "CORPORATE_SCHEMA")
    require(schedule.get("event_identity_version") == 2, "CORPORATE_IDENTITY_VERSION")
    require(schedule.get("source_scoped_coverage_accepted") is True, "CORPORATE_SCOPE_NOT_ACCEPTED")
    require(schedule.get("tax_model") == "gross_cash_no_tax", "CORPORATE_TAX_MODEL_UNSUPPORTED")
    assume = doc.get("corporate_settlement_date_policy") == SETTLEMENT_DATE_POLICY
    issues = schedule.get("issues")
    require(
        (schedule.get("ready_for_declared_date_model") is True and issues == [])
        or (assume and issues and all(_settlement_gap(issue) for issue in issues)),
        "CORPORATE_SOURCE_ISSUES_BLOCK_EXECUTION",
    )
    for flag in (
        "historical_pit",
        "strategy_visible",
        "execution_permission",
        "economic_result_certified",
    ):
        require(schedule.get(flag) is False, f"CORPORATE_UNSUPPORTED_CERTIFICATION:{flag}")
    coverage = schedule["coverage"]
    pin = schedule.get("binding_sha256")
    require(
        isinstance(pin, str) and len(pin) == 64 and all(c in "0123456789abcdef" for c in pin),
        "CORPORATE_BINDING_PIN",
    )
    require(coverage.get("binding_sha256") == pin, "CORPORATE_COVERAGE_BINDING_MISMATCH")
    require(
        iso(coverage["start"], "coverage.start")
        <= window["start"]
        <= window["end"]
        <= iso(coverage["end"], "coverage.end"),
        "CORPORATE_WINDOW_NOT_COVERED",
    )
    by_security = {r["security"]: r for r in coverage["rows"]}
    require(len(by_security) == len(coverage["rows"]), "CORPORATE_DUPLICATE_COVERAGE")
    for sid in ids:
        row = by_security.get(sid, {})
        require(
            row.get("provider_tables_captured") is True
            and (
                row.get("economic_schedule_fields_complete") is True
                or (assume and row.get("events", 0) > 0 and row.get("event_field_gaps")
                    and all(_settlement_gap(gap) for gap in row["event_field_gaps"]))
                or (
                    row.get("events") == 0
                    and row.get("interval_state") == "empty_source_scoped_interval"
                )
            )
            and row.get("source_gaps") == []
            and (row.get("event_field_gaps") == [] or (
                assume and all(_settlement_gap(gap) for gap in row.get("event_field_gaps", [None]))
            ))
            and row.get("identity_boundaries") == []
            and row.get("interval_state") in {"events_observed", "empty_source_scoped_interval"},
            f"CORPORATE_COVERAGE_GAP:{sid}",
        )
    selected, seen, dates = [], {}, set()
    for sid in ids:
        require(
            len({r["entitlement_key"] for r in schedule["rows"] if r["security"] == sid})
            == by_security[sid].get("events"),
            "CORPORATE_COVERAGE_EVENT_COUNT",
        )
    for source_row in schedule["rows"]:
        row = dict(source_row)
        sid, key = row["security"], row["entitlement_key"]
        require(row.get("type") == "distribution", "CORPORATE_EVENT_TYPE_UNSUPPORTED")
        require(
            isinstance(row.get("conflicts"), list) and row.get("identity_issues") == [],
            "CORPORATE_EVENT_CONFLICT",
        )
        for conflict in row["conflicts"]:
            require(isinstance(conflict, dict), "CORPORATE_EVENT_CONFLICT")
            field = conflict.get("field")
            lineage = row.get("field_lineage", {}).get(field, {})
            require(
                conflict.get("status") == "document_resolved_conflict"
                and lineage == {k: v for k, v in conflict.items() if k != "field"}
                and conflict.get("value") is not None
                and row.get(field) == conflict["value"]
                and conflict.get("resolution")
                and conflict.get("observations"),
                "CORPORATE_EVENT_CONFLICT",
            )
        require(key and row.get("event_id") == key, "CORPORATE_ENTITLEMENT_KEY")
        require(
            row.get("settlement_keys") == {s: key + ":" + s for s in STAGES},
            "CORPORATE_SETTLEMENT_KEYS",
        )
        require(
            row.get("revision_observation_ids")
            and len(set(row["revision_observation_ids"])) == len(row["revision_observation_ids"]),
            "CORPORATE_REVISION_EVIDENCE_REQUIRED",
        )
        for num_field in ("cash_per_share", "bonus_share_ratio", "capitalization_share_ratio"):
            if row.get(num_field) is None or row.get(num_field) == "":
                row[num_field] = "0"
        ex = iso(row.get("ex_date"), "ex_date")
        default_record = (
            calendar[calendar.index(ex) - 1]
            if ex in calendar and calendar.index(ex) > 0
            else ex
        )
        record = iso(row.get("record_date"), "record_date", fallback=default_record)
        row["record_date"] = record
        cash = number(row["cash_per_share"], "cash_per_share")
        stock = number(row["bonus_share_ratio"], "bonus_share_ratio") + number(
            row["capitalization_share_ratio"], "capitalization_share_ratio"
        )
        if cash == 0 and stock == 0:
            if key not in seen:
                seen[key] = digest(row)
            continue
        if key in seen:
            require(seen[key] == digest(row), "CORPORATE_REVISION_RECONCILIATION_REQUIRED")
            continue  # Exact duplicates are one entitlement, including after recovery.
        seen[key] = digest(row)
        require(record < ex or record == default_record == ex, "CORPORATE_INVALID_CHRONOLOGY")
        active_dates = [record, ex]
        if cash:
            pay = _model_date(row, "payment_date", ex, "ex_date", assume=assume)
            row["payment_date"] = pay
            require(ex <= pay, "CORPORATE_INVALID_CHRONOLOGY")
            active_dates.append(pay)
        if stock:
            tradable_observed = row.get("new_shares_tradable_date") if assume else None
            credit = _model_date(row, "share_credit_date", tradable_observed or ex,
                                 "new_shares_tradable_date" if tradable_observed else "ex_date", assume=assume)
            tradable = _model_date(row, "new_shares_tradable_date", credit, "share_credit_date", assume=assume)
            row["share_credit_date"] = credit
            row["new_shares_tradable_date"] = tradable
            require(ex <= credit <= tradable, "CORPORATE_INVALID_CHRONOLOGY")
            active_dates += [credit, tradable]
        if sid not in ids or record > window["end"] or max(active_dates) < window["start"]:
            continue
        for day in active_dates:
            if window["start"] <= day <= window["end"]:
                require(day in calendar, f"CORPORATE_STAGE_NOT_SESSION:{day}")
        # Only an in-run record can create an old-share cost allocation. Earlier
        # ex dates may be outside even the warmup calendar for delayed payments.
        if window["start"] <= record and ex <= window["end"]:
            require(
                calendar[calendar.index(ex) - 1] == record,
                "CORPORATE_NONADJACENT_RECORD_EX_UNSUPPORTED",
            )
        marker = (sid, record)
        require(
            marker not in dates,
            f"CORPORATE_SAME_RECORD_DISTRIBUTIONS_UNSUPPORTED:{sid}:{record}",
        )
        dates.add(marker)
        selected.append(row)
    return sorted(selected, key=lambda r: (r["record_date"], r["security"], r["entitlement_key"]))


def new_account_assumption(rows, start):
    """Describe the public cash-only task, using validated source events only."""
    return {
        "id": "corporate_initial_entitlements",
        "initial_account": "cash_only_no_positions_or_entitlements",
        "text": (
            "Each new task starts with cash only, no positions or inherited receivables. "
            "Warmup prices do not establish holdings. Events recorded before the run "
            "create no entitlement for this account; in-run record-close holdings "
            "determine subsequent cash and share entitlements."
        ),
        "prior_record_events": [
            {field: row.get(field) for field in (
                "security", "entitlement_key", "record_date", "ex_date", "payment_date",
                "share_credit_date", "new_shares_tradable_date",
            )}
            for row in rows if row["record_date"] < start
        ],
    }
