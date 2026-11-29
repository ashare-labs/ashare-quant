"""Prepare bounded, source-labelled research input from one pinned formal release.

Originals are read-only. Time intervals and daily replay remain explicit models;
source labels outside those model sessions are counted, never deleted upstream.
"""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from ashare_data import export_minute_research
from ashare_data.product.market_release import ReleasedDailyProduct, minute_prices
from ashare_data.product.released_corporate import ReleasedCorporateView
from ashare_data.product.released_references import ReleasedReferences
from ashare_data.storage.market_release import MarketRelease

from ashare_quant.backtests.minute.research import (
    CORPORATE_ASSUMPTIONS,
    CORPORATE_PROFILE,
    LIMIT_MODEL,
    digest,
)
from ashare_quant.contracts import DomainError
from ashare_quant.portfolio.corporate import MODEL, SETTLEMENT_DATE_POLICY
from ashare_quant.storage.artifacts import atomic
from ashare_quant.tasks.minute.snapshot import IndexedQueries


def require(condition, code, message, details=None):
    if not condition:
        raise DomainError(code, message, 422, details=details)


def scope(pin, ids, start, end, frequency="1m", warmup_sessions=20, *, release=None):
    release = release or MarketRelease(
        pin["root"], pin["release_id"], expected_manifest_sha256=pin["manifest_sha256"]
    )
    with release.metadata() as db:
        calendar = [r[0] for r in db.execute("SELECT date FROM calendar ORDER BY date")]
    days = [d for d in calendar if start <= d <= end]
    require(
        days and calendar.index(days[0]) > 0 and calendar.index(days[-1]) < len(calendar) - 1,
        "PYTHON_CALENDAR_GAP",
        "Requested dates need trading days, a previous and a following session",
    )
    if frequency == "1d":
        require(
            calendar.index(days[0]) >= warmup_sessions,
            "PYTHON_WARMUP_GAP",
            "The release has insufficient requested daily warmup sessions",
        )
        return days, calendar[
            calendar.index(days[0]) - warmup_sessions : calendar.index(days[-1]) + 2
        ]
    return days, calendar[calendar.index(days[0]) - 1 : calendar.index(days[-1]) + 2]


def cmes_facts(release):
    """Select the pin-bound partial reader only for a CMES publication."""
    if not release.manifest.get("cmes"):
        return None
    from ashare_data.product.released_cmes_facts import ReleasedCmesFacts

    return ReleasedCmesFacts(release)


def query_cmes_fact(reader, method, *arguments):
    from ashare_data.core.model import DataError

    try:
        return getattr(reader, method)(*arguments)
    except DataError as exc:
        raise DomainError(exc.code, exc.message, 422, details=exc.details,
                          origin="ashare-data") from exc


def _symbol(sid):
    if sid.startswith("BJ."):
        return "bj" + sid.split(".")[1]
    prefix = (
        "bj"
        if sid.endswith((".XBSE", ".XBEI", ".BJ"))
        else ("sh" if sid.endswith("XSHG") else "sz")
    )
    return prefix + sid[:6]


def first_observed_date(release, sid):
    """A price coverage date is useful context, not an IPO date."""
    if hasattr(release, "selected_files"):
        instrument = release.identifiers.get(sid)
        files = release.selected_files("bars_1d", instrument, "0001-01-01", "9999-12-31")
        return min((item["first_date"] for item in files), default=None)
    if hasattr(release, "metadata"):
        with release.metadata() as db:
            return db.execute("SELECT MIN(date) FROM bars WHERE symbol=?", (_symbol(sid),)).fetchone()[0]
    return None


# These are retrospective model inputs read from the pinned release, not a PIT entitlement.
REPLAY_CUTOFF = "9999-12-30T00:00:00+00:00"


def scheduled_reader(release):
    return release.scheduled_facts() if release is not None and release.manifest.get("scheduled_facts") else None


def scheduled_listings(release, listings):
    reader = scheduled_reader(release)
    if reader:
        for sid, record in reader.security_lifetimes(list(listings), as_of=REPLAY_CUTOFF).items():
            ipo = record["body"].get("listed_on")
            if not ipo:
                continue
            prior = listings[sid]["ipo"]
            require(not prior or prior == ipo, "PYTHON_LISTING_CONFLICT",
                    f"Conflicting published listing dates for {sid}: {prior} and {ipo}")
            if not prior:
                listings[sid] = {**listings[sid], "ipo": ipo, "status": "source_observed", "source_fact": record}
    return listings


def observed_st(cmes, scheduled, raw=None):
    facts = []
    if cmes is not None and cmes.get("status") == "derived" and type(cmes.get("value")) is bool:
        facts.append(cmes["value"])
    if scheduled and type(scheduled["body"].get("st")) is bool:
        facts.append(scheduled["body"]["st"])
    if raw in {"0", "1"}:
        facts.append(raw == "1")
    require(len(set(facts)) <= 1, "PYTHON_STATE_CONFLICT", "Published sources disagree on daily ST status")
    return facts[0] if facts else None


def listing_facts(release, ids, *, facts=None, fact_query=None, on_date=None):
    """Keep unknown IPO dates unknown; report price coverage separately."""
    facts = facts if facts is not None else cmes_facts(release)
    if facts is not None:
        query = fact_query or (lambda method, *args: query_cmes_fact(facts, method, *args))
        listings = {}
        for sid in ids:
            fact = query("listing_date", sid)
            value = fact.get("value")
            try:
                valid = isinstance(value, str) and date.fromisoformat(value).isoformat() == value
            except ValueError:
                valid = False
            known = valid and fact.get("status") == "source_observed"
            listings[sid] = {
                "ipo": value if known else None,
                "status": "source_observed" if known else "unknown",
                "first_observed_date": None if known else first_observed_date(release, sid),
                "source_fact": fact,
            }
        return scheduled_listings(release, listings)
    listings = {}
    with release.metadata() as db:
        for sid in ids:
            symbol = _symbol(sid)
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM listing_facts WHERE symbol=? ORDER BY observed_at DESC",
                    (symbol,),
                )
            ]
            dated = [r for r in rows if r.get("ipo")]
            if dated and len({r["ipo"] for r in dated}) == 1:
                listings[sid] = {**dated[0], "status": "source_observed"}
            else:
                listings[sid] = {
                    "symbol": symbol, "ipo": None, "status": "unknown",
                    "first_observed_date": first_observed_date(release, sid),
                }
    return scheduled_listings(release, listings)


def carry_daily(previous, day):
    """Value an unobserved session from a past close, without creating tradable bars."""
    require(previous["date"] < day, "PYTHON_DAILY_GAP", "Carry-forward requires an earlier price")
    assumption = previous.get("assumption", {})
    return {
        "security": previous["security"], "date": day,
        **dict.fromkeys(("open", "high", "low", "close", "preclose"), previous["close"]),
        "volume": "0", "amount": "0", "tradestatus": "0", "is_st": None,
        "source": "research_carry_forward", "observed_at": previous["observed_at"],
        "assumption": {
            "rule": "previous_observed_close_untradable",
            "reference_date": assumption.get("reference_date", previous["date"]),
            "reference_source": assumption.get("reference_source", previous.get("source")),
            "reason": "missing_daily_observation",
        },
    }


def _positive_trading_bar(row):
    if not isinstance(row, dict):
        return False
    try:
        op, hi, lo, cl = (Decimal(str(row[k])) for k in ("open", "high", "low", "close"))
        vol, amt = Decimal(str(row["volume"])), Decimal(str(row["amount"]))
        return (
            all(v.is_finite() and v > 0 for v in (op, hi, lo, cl))
            and lo <= min(op, cl) <= max(op, cl) <= hi
            and vol.is_finite()
            and amt.is_finite()
            and vol > 0
            and amt > 0
        )
    except (InvalidOperation, TypeError, ValueError, KeyError):
        return False


def require_dated_states(rows, days, *, facts=None, fact_query=None, release=None):
    """Reconcile explicit frozen states first, retaining the model's labelled fallbacks."""
    rows = [row for row in rows if row["date"] in days]
    reader = scheduled_reader(release)
    states = (reader.security_statuses(sorted({row["security"] for row in rows}), min(days), max(days),
                                       as_of=REPLAY_CUTOFF) if reader and rows else {})
    resolved = {}
    for row in rows:
        key = (row["security"], row["date"])
        daily = states.get(key)
        cmes = None
        if facts is not None:
            query = fact_query or (lambda method, *args: query_cmes_fact(facts, method, *args))
            cmes = query("st_status", *key)
        st = observed_st(cmes, daily, row.get("is_st"))
        halted = daily["body"].get("suspended") if daily else None
        has_raw_status = row.get("tradestatus") in {"0", "1"}
        if has_raw_status and type(halted) is bool and not row.get("assumption"):
            require((row["tradestatus"] == "0") == halted, "PYTHON_STATE_CONFLICT",
                    f"Published sources disagree on suspension: {key}")
        if row.get("assumption") or has_raw_status:
            tradestatus = row["tradestatus"]
        elif type(halted) is bool:
            tradestatus = "0" if halted else "1"
        else:
            tradestatus = "1" if _positive_trading_bar(row) else "0"
        resolved[key] = {
            "tradestatus": tradestatus,
            "is_st": "1" if st else "0",
            "state_provenance": {
                "suspended": "assumed" if row.get("assumption") else (
                    "source_observed" if has_raw_status or type(halted) is bool else "derived"),
                "is_st": "source_observed" if row.get("is_st") in {"0", "1"} or (
                    daily and type(daily["body"].get("st")) is bool) else "derived" if st is not None else "assumed",
            },
        }
    return resolved


def require_listing_window(release, ids, days, *, listings=None, rows=None):
    """No-op: missing K-line or zero-volume days are naturally treated as suspended."""
    return None


def prepare_market(
    pin,
    request,
    *,
    owner=None,
    daily=None,
    corporate=None,
    facts=None,
    listings=None,
    resolved_states=None,
):
    """Shared source observations for both Python frequencies; no execution or collection."""
    ids = list(request.securities)
    owner = owner or ReleasedDailyProduct({"market_release": pin})
    days, cal = scope(
        pin,
        ids,
        str(request.start_date),
        str(request.end_date),
        request.frequency,
        request.warmup_sessions,
        release=owner.release,
    )
    calendar = cal
    release = owner.release
    if listings is None or resolved_states is None:
        facts = facts if facts is not None else cmes_facts(release)
    daily = daily if daily is not None else owner.prices(ids, cal[0], days[-1])
    daily = {**daily, "rows": [dict(row) for row in daily["rows"]]}
    bykey = {(r["security"], r["date"]): dict(r) for r in daily["rows"]}
    for sid in ids:
        last_row = None
        for day in cal[:-1]:
            if (sid, day) in bykey:
                last_row = bykey[sid, day]
            elif last_row is not None:
                synth = carry_daily(last_row, day)
                bykey[sid, day] = synth
                daily["rows"].append(synth)
    missing = [
        {"security": sid, "date": day} for sid in ids for day in cal[:-1] if (sid, day) not in bykey
    ]
    require(
        not missing,
        "PYTHON_DAILY_GAPS",
        "Daily observations are missing",
        {"missing": missing[:50]},
    )
    if listings is None:
        listings = listing_facts(release, ids, facts=facts, on_date=days[0])
    if resolved_states is None:
        resolved_states = require_dated_states(bykey.values(), days, facts=facts, release=release)
    require_listing_window(release, ids, days, listings=listings, rows=bykey.values())
    for (sid, day), row in bykey.items():
        if day not in days:
            continue  # Only execution days contribute state observations.
        if (sid, day) in resolved_states:
            row["tradestatus"] = resolved_states[sid, day]["tradestatus"]
            row["is_st"] = resolved_states[sid, day]["is_st"]
        row["suspended"] = row["tradestatus"] == "0"
    daily = {
        **daily,
        "rows": [
            {**r, **resolved_states.get((r["security"], r["date"]), {})}
            for r in daily["rows"]
        ],
    }
    reader = ReleasedReferences(pin, pin) if corporate is None else None
    try:
        corporate_start = days[0] if request.frequency == "1d" else cal[0]
        view = ReleasedCorporateView(reader, ids, corporate_start, days[-1]) if reader else None
        corp = corporate if corporate is not None else view.export_aq(
            ids,
            start=corporate_start,
            end=days[-1],
            tax_model="gross_cash_no_tax",
            accept_source_scoped_coverage=True,
        )
    finally:
        if reader:
            reader.close()
    refs = {
        "market": {"source": "Frozen AD MarketRelease", "sha256": release.sha256},
        "daily": {
            "source": "FrozenDailyStore raw daily response, dated states and explicit preclose model",
            "sha256": digest(daily),
        },
        "listing": {
            "source": "Frozen release listing_facts",
            "sha256": digest(listings),
        },
        "corporate": {
            "source": "Frozen release source-observed corporate schedule",
            "sha256": digest(corp),
        },
    }
    start, end = map(date.fromisoformat, (cal[0], cal[-1]))
    dates = {
        (start + timedelta(days=n)).isoformat(): (start + timedelta(days=n)).isoformat() in cal
        for n in range((end - start).days + 1)
    }
    sessions = {
        d: [
            [d + "T09:30:00+08:00", d + "T11:30:00+08:00"],
            [d + "T13:00:00+08:00", d + "T15:00:00+08:00"],
        ]
        for d in days
    }
    metadata = dict(
        real_market_data=True,
        securities=ids,
        calendar=cal,
        days=days,
        sessions=sessions,
        price_basis="raw",
        volume_unit="share",
        amount_unit="CNY",
        visibility="assumed_closed",
        state_visibility="posthoc_daily_replay",
        limitations=[
            "Continuous native account; source labels under explicit retrospective clock, non-PIT",
            "5%/10% daily-preclose model is not certified exchange limits",
            "Source-scoped gross cash dividends, no investor tax or all-type action completeness claim",
            "Frozen original universe, no selection or tuning on returns",
            "Missing daily sessions use a prior observed close for valuation and cannot trade; this does not prove suspension",
        ],
        state_replay=dict(
            model="dated-daily-state-0900.v1",
            purpose="retrospective_research",
            evidence=["daily"],
            limitations=["Daily source states replayed at 09:00; availability unknown"],
        ),
        source_refs={"evidence": refs},
        gap_policy="explicit_unavailable",
        daily_gap_policy="previous_observed_close_untradable",
        daily_assumptions=[
            {"security": r["security"], "date": r["date"], **r["assumption"]}
            for r in daily["rows"] if r.get("assumption")
        ],
        states=[],
        actions=[],
        research=dict(
            profile=CORPORATE_PROFILE,
            purpose="retrospective_research",
            assumptions=CORPORATE_ASSUMPTIONS,
            strict_execution_admitted=False,
            interval_verified=False,
            price_limit_verified=False,
            historical_pit=False,
            envelope=LIMIT_MODEL,
            capabilities=dict(
                matching="next_open",
                lifecycle="closed_bars",
                capacity_policy="strict_minute",
                initial_positions="flat",
                terminal_positions="flat",
                corporate_actions="source_scoped_cash_dates",
            ),
            calendars={
                x: dict(days=dates, source_refs=["market"]) for x in {s.split(".")[1] for s in ids}
            },
        ),
        corporate_schedule=corp,
        corporate_account_model=MODEL,
        corporate_settlement_date_policy=SETTLEMENT_DATE_POLICY,
        action_coverage=dict(
            status="source_scoped_corporate_date_model",
            complete=False,
            absence_proved=False,
            historical_pit=False,
            binding_sha256=corp["binding_sha256"],
            response_sha256=digest(corp),
            evidence=["corporate"],
        ),
    )
    for sid in ids:
        for day in days:
            previous = calendar[calendar.index(day) - 1]
            row, prev = bykey[sid, day], bykey[sid, previous]
            raw = {
                k: v
                for k, v in row.items()
                if k
                not in {
                    "security",
                    "suspended",
                    "upper_limit",
                    "lower_limit",
                    "limit_origin",
                }
            }
            raw["symbol"] = _symbol(sid)
            facts = dict(
                listed=True,
                suspended=row["suspended"],
                is_st={"0": False, "1": True}.get(row["is_st"]),
                previous_close=prev["close"],
                first_listing_date=listings[sid]["ipo"],
            )
            provenance = {
                "listed": "assumed",
                "first_listing_date": listings[sid].get("status", "source_observed"),
                "previous_close": "assumed" if prev.get("assumption") else "source_observed",
                **resolved_states.get((sid, day), {}).get("state_provenance", {}),
            }
            metadata["states"].append(
                dict(
                    security=sid,
                    date=day,
                    **facts,
                    first_observed_date=listings[sid].get("first_observed_date"),
                    reference_price=None,
                    upper_limit=None,
                    lower_limit=None,
                    available_at=None,
                    historical_available_at=None,
                    observed_at=row["observed_at"],
                    replay_effective_at=day + "T09:00:00+08:00",
                    evidence={"source_refs": ["daily", "listing"]},
                    source_observation=dict(
                        security=sid,
                        date=day,
                        historical_available_at=None,
                        intraday_halts_verified=False,
                        dependency_conflicts=[],
                        source_quality=dict(
                            execution_permission=False,
                            limitations=["Uncertified dated source observations"],
                        ),
                        previous_session=previous,
                        **{
                            k: dict(
                                value=v,
                                status=provenance.get(k, "source_observed"),
                                source_refs=[
                                    "listing" if k in {"listed", "first_listing_date"} else "daily"
                                ],
                            )
                            for k, v in facts.items()
                        },
                        **{
                            k: dict(value=None)
                            for k in ("reference_price", "upper_limit", "lower_limit")
                        },
                    ),
                    previous_close_observation=dict(
                        security=sid,
                        date=previous,
                        close=prev["close"],
                        price_basis="raw",
                        source_refs=["daily"],
                        **({"assumption": prev["assumption"]} if prev.get("assumption") else {}),
                    ),
                    daily_limit_model=dict(
                        schema=LIMIT_MODEL,
                        source_row=raw,
                        source_row_sha256=digest(raw),
                        source_refs=["daily"],
                        exchange_limits_verified=False,
                    ),
                )
            )
    return metadata, daily, release


def prepare(
    pin,
    request,
    root,
    history_factors=None,
    *,
    owner=None,
    daily=None,
    corporate=None,
    facts=None,
    listings=None,
    resolved_states=None,
):
    metadata, daily, release = prepare_market(
        pin,
        request,
        owner=owner,
        daily=daily,
        corporate=corporate,
        facts=facts,
        listings=listings,
        resolved_states=resolved_states,
    )
    if request.frequency == "1d":
        from ashare_quant.backtests.daily.python_inputs import prepare_daily

        return prepare_daily(metadata, daily, release, request, root, history_factors)
    ids, days, sessions = metadata["securities"], metadata["days"], metadata["sessions"]
    bykey = {(r["security"], r["date"]): r for r in daily["rows"]}
    cfg = {"market_release": pin}
    bundles, reads = [], []
    excluded, unavailable = [], []
    annotations = {}
    for sid in ids:
        for offset in range(0, len(days), 50):
            query_days = days[offset : offset + 50]
            response = minute_prices(
                cfg,
                sid,
                query_days[0] + "T09:30:00+08:00",
                query_days[-1] + "T15:00:00+08:00",
                release=release,
            )
            sha = digest(response)
            source = dict(
                id=f"release-{release.release_id}-{sid}-{query_days[0]}-{query_days[-1]}",
                kind="local_observation",
                location="immutable bounded market release query",
                observed_at=max(bykey[sid, d]["observed_at"] for d in days),
                label="end",
                time_semantics="unverified",
                time_evidence="Source label retained; declared closed-bar interval is a model",
                volume_unit="shares",
                amount_unit="CNY",
                price_unit="CNY",
                price_basis="unadjusted",
                unit_evidence="Unmodified release values and quality denials",
                source_sha256=sha,
            )
            rows, missing = [], []
            for index, original in enumerate(response["rows"]):
                r = dict(original)
                r["release_label_at"] = r["source_label"]
                r["source_label"] = (
                    datetime.fromisoformat(r["source_label"])
                    .astimezone(ZoneInfo("Asia/Shanghai"))
                    .isoformat()
                )
                if r["trade_date"] not in days or not any(
                    x < r["source_label"] <= y for x, y in sessions[r["trade_date"]]
                ):
                    excluded.append(
                        {
                            "security": sid,
                            "source_label": r["source_label"],
                            "reason": "outside_declared_closed_bar_sessions",
                        }
                    )
                    continue
                if bykey.get((sid, r["trade_date"]), {}).get("tradestatus") == "0":
                    excluded.append(
                        {
                            "security": sid,
                            "source_label": r["source_label"],
                            "reason": "suspended_session",
                        }
                    )
                    continue
                if r.get("missing_fields"):
                    require(
                        r.get("missing_reason") == "confirmed_invalid_price"
                        and set(r["missing_fields"])
                        == {"open", "high", "low", "close", "volume", "amount"}
                        and all(r[k] is None for k in r["missing_fields"]),
                        "PYTHON_PARTIAL_MINUTE_UNAVAILABLE",
                        "This minute has missing activity fields; the current engine cannot accept a partial bar",
                        {
                            "security": sid,
                            "source_label": r["source_label"],
                            "missing_fields": r["missing_fields"],
                            "reason": r.get("missing_reason"),
                        },
                    )
                    missing.append(r)
                    unavailable.append(r)
                    continue
                native = dict(
                    r,
                    source_file_sha256=sha,
                    source_row=index,
                    source_path="bounded-api-response:" + source["id"],
                )
                bar = dict(
                    symbol=sid,
                    timestamp=r["source_label"],
                    **{k: r[k] for k in ("open", "high", "low", "close", "volume", "amount")},
                    quality="unverified",
                    quality_reason="Native source value retained",
                    available_at=None,
                    native_observation=native,
                )
                rows.append(bar)
                if (
                    r["volume"] == 0
                    and r["amount"] == 0
                    and "14:57" < r["source_label"][11:16] <= "15:00"
                ):
                    annotations[sid + "|" + r["source_label"]] = dict(
                        session_phase="closing_auction",
                        phase_evidence=dict(
                            model="source-labelled-closing-stage.v1",
                            source_label=r["source_label"],
                            source_row_sha256=digest(IndexedQueries.project(bar, source)),
                            historical_phase_verified=False,
                            source_refs=["market"],
                        ),
                    )
            bundles.append(dict(source=source, bars=rows, unavailable=missing))
            reads.append(
                dict(
                    security=sid,
                    response_sha256=sha,
                    rows=len(rows),
                    unavailable_rows=len(missing),
                    binding=response["binding"],
                )
            )
            print(json.dumps(reads[-1]), flush=True)
    metadata["bar_annotations"] = annotations
    snapshot = IndexedQueries(
        release.receipt(), bundles,
        suspended_sessions={(r["security"], r["date"]) for r in metadata["states"] if r["suspended"]},
    )
    document = export_minute_research(snapshot, metadata)
    atomic(root / "input.json", document)
    report = {
        "release": release.receipt(),
        "securities": ids,
        "trading_dates": days,
        "minute_rows": len(document["minute"]),
        "unavailable_minutes": unavailable,
        "unavailable_rows": len(unavailable),
        "excluded_model_labels": excluded,
        "reads": reads,
        "input_sha256": digest(document),
        "limitations": metadata["limitations"],
    }
    atomic(root / "preparation.json", report)
    return report
