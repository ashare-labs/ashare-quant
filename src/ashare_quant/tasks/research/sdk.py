"""Runtime SDK (`aquant.research` / `aquant`) for one-shot research scripts."""

from __future__ import annotations

import base64
import builtins
import io
import math
import re
import sys
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from ashare_data import DataError
from ashare_data.product.market_release import ReleasedDailyProduct, minute_prices
from ashare_data.product.released_corporate import ReleasedCorporateView
from ashare_data.product.released_references import ReleasedReferences

from ashare_quant.contracts import DomainError
from ashare_quant.providers.daily.history import frozen_factors, history_prices
from ashare_quant.storage.artifacts import digest
from ashare_quant.strategies.imports import strategy_import
from ashare_quant.tasks.benchmark_comparison import release_security_names
from ashare_quant.tasks.research.contracts import (
    ResearchChartBlock,
    ResearchChartSeries,
    ResearchFigureBlock,
    ResearchLogEntry,
    ResearchMetricItem,
    ResearchMetricsBlock,
    ResearchTableBlock,
    ResearchTableColumn,
    ResearchTextBlock,
)

SECURITY_PATTERN = re.compile(r"^(?:[0-9]{6}\.(?:XSHG|XSHE|XBSE|XBEI|BJ)|BJ\.[0-9]{6})$")
DAILY_FIELDS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "money",
    "amount",
    "preclose",
    "tradestatus",
    "is_st",
)
MINUTE_FIELDS = ("open", "high", "low", "close", "volume", "money", "amount")
CORPORATE_COLUMNS = [
    "security",
    "name",
    "event_id",
    "event_type",
    "announcement_date",
    "record_date",
    "ex_date",
    "payment_date",
    "share_credit_date",
    "new_shares_tradable_date",
    "cash_per_share",
    "cash_per_10_shares",
    "bonus_share_ratio",
    "capitalization_share_ratio",
    "window_placement",
]
BACKTEST_ONLY_APIS = (
    "order",
    "order_target",
    "order_value",
    "order_target_value",
    "cancel_order",
    "get_orders",
    "get_open_orders",
    "get_trades",
    "run_daily",
    "run_weekly",
    "run_monthly",
    "set_benchmark",
    "set_order_cost",
    "set_slippage",
    "set_universe",
    "set_subportfolios",
    "get_current_data",
)

MAX_BLOCKS = 64
MAX_TABLE_ROWS = 50_000
MAX_CHART_POINTS = 20_000
MAX_FIGURE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_FIGURE_BYTES = 16 * 1024 * 1024
MAX_LOG_ENTRIES = 500


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso_date(value: object, *, label: str = "date") -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, pd.Timestamp):
        return value.date().isoformat()
    if isinstance(value, str):
        text = value.strip()[:10]
        try:
            parsed = date.fromisoformat(text)
            if len(value.strip()) == 10 and parsed.isoformat() == text:
                return text
        except ValueError:
            pass
    raise DomainError(
        "RESEARCH_INVALID_DATE",
        f"{label} 须为 YYYY-MM-DD 日期格式（收到 {value!r}）",
        422,
        details={"field": label, "value": str(value)},
    )


def _iso_timestamp(value: object, *, end_of_day: bool) -> datetime:
    if isinstance(value, pd.Timestamp):
        value = value.to_pydatetime()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        return value
    if isinstance(value, date):
        value = value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 10:
            day_str = _iso_date(text)
            suffix = "T15:00:00+08:00" if end_of_day else "T09:30:00+08:00"
            return datetime.fromisoformat(day_str + suffix)
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        return parsed
    raise DomainError("RESEARCH_INVALID_DATETIME", f"无法解析时间参数 {value!r}", 422)


def _is_na(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    try:
        res = pd.isna(value)
        if isinstance(res, (bool, np.bool_)):
            return bool(res)
    except Exception:
        pass
    return False


def _json_cell(value: object) -> str | int | float | bool | None:
    if _is_na(value):
        return None
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating, Decimal)):
        num = float(value)
        if not math.isfinite(num):
            raise DomainError("RESEARCH_NONFINITE_VALUE", "表格单元格包含非有限数值（Inf/NaN）", 422)
        return num
    if isinstance(value, pd.Timestamp):
        if value.hour == 0 and value.minute == 0 and value.second == 0 and value.nanosecond == 0:
            return value.strftime("%Y-%m-%d")
        return value.isoformat()
    if isinstance(value, datetime):
        if value.hour == 0 and value.minute == 0 and value.second == 0 and value.microsecond == 0:
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _infer_column_dtype(series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_numeric_dtype(series):
        return "number"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "date"
    non_null = [v for v in series.tolist() if not _is_na(v)]
    if non_null and all(isinstance(v, (date, datetime, pd.Timestamp)) for v in non_null[:50]):
        return "date"
    if non_null and all(
        isinstance(v, str) and len(v) == 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)
        for v in non_null[:50]
    ):
        return "date"
    return "string"


def xirr(
    cashflows: Sequence[tuple[object, float]] | Mapping[object, float],
    *,
    day_count: float = 365.0,
) -> float:
    """Compute annualized internal rate of return (XIRR) as a decimal (e.g. 0.1079 for 10.79%).

    `cashflows` is a sequence of `(date, amount)` pairs where outflows are negative
    (initial purchase) and inflows are positive (cash dividends on payment_date + terminal value).
    """
    items = list(cashflows.items()) if isinstance(cashflows, Mapping) else list(cashflows)
    if len(items) < 2:
        raise DomainError("RESEARCH_XIRR_INPUT", "XIRR 至少需要两笔现金流", 422)
    by_day: dict[date, float] = {}
    for raw_dt, raw_amt in items:
        d = date.fromisoformat(_iso_date(raw_dt, label="cashflow_date"))
        amt = float(raw_amt)
        if not math.isfinite(amt):
            raise DomainError("RESEARCH_XIRR_INPUT", "XIRR 现金流金额必须为有限数值", 422)
        by_day[d] = by_day.get(d, 0.0) + amt
    ordered = [(d, amt) for d, amt in sorted(by_day.items()) if abs(amt) > 1e-12]
    if not any(amt < 0 for _, amt in ordered) or not any(amt > 0 for _, amt in ordered):
        raise DomainError("RESEARCH_XIRR_INPUT", "XIRR 需要同时包含现金流出（负值）与现金流入（正值）", 422)
    d0 = ordered[0][0]
    years = [((d - d0).days) / float(day_count) for d, _ in ordered]
    amounts = [amt for _, amt in ordered]

    def npv(rate: float) -> float:
        base = 1.0 + rate
        return sum(amt / (base**t) for amt, t in zip(amounts, years))

    low, high = -0.9999, 10.0
    f_low = npv(low)
    f_high = npv(high)
    while f_low * f_high > 0 and high < 1e6:
        high *= 2.0
        f_high = npv(high)
    if f_low * f_high > 0:
        raise DomainError("RESEARCH_XIRR_NO_ROOT", "现金流无法收敛出有效内部收益率", 422)
    for _ in range(120):
        mid = 0.5 * (low + high)
        f_mid = npv(mid)
        if abs(f_mid) <= 1e-11 or (high - low) <= 1e-12:
            return mid
        if f_low * f_mid <= 0:
            high, f_high = mid, f_mid
        else:
            low, f_low = mid, f_mid
    return 0.5 * (low + high)


class _StreamCapture(io.TextIOBase):
    def __init__(self, host: ResearchSession, stream: str):
        self._host = host
        self._stream = stream
        self._buffer = ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if not isinstance(text, str):
            text = str(text)
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._host.record_log(
                self._stream,
                "error" if self._stream == "stderr" else "info",
                line.rstrip("\r"),
            )
        return len(text)

    def flush(self) -> None:
        if self._buffer:
            self._host.record_log(
                self._stream,
                "error" if self._stream == "stderr" else "info",
                self._buffer.rstrip("\r"),
            )
            self._buffer = ""


class ResearchSession:
    """Isolated runtime session reading a single pinned MarketRelease and collecting blocks."""

    def __init__(self, root: Path, pin: dict, parameters: dict, history_factors: dict | None = None):
        self.root = Path(root)
        self.pin = deepcopy(pin)
        self._parameters = deepcopy(parameters or {})
        self.owner = ReleasedDailyProduct({"market_release": pin})
        self.factors = frozen_factors(self.root, history_factors)
        self._references: ReleasedReferences | None = None
        with self.owner.release.metadata() as db:
            self.calendar: list[str] = [
                r[0] for r in db.execute("SELECT date FROM calendar ORDER BY date")
            ]
        self.blocks: list[object] = []
        self.logs: list[ResearchLogEntry] = []
        self.truncated_logs = 0
        self.queries: list[dict] = []
        self._total_figure_bytes = 0

    def close(self) -> None:
        if self._references is not None:
            self._references.close()
            self._references = None

    def _refs(self) -> ReleasedReferences:
        if self._references is None:
            self._references = ReleasedReferences(
                self.pin, self.pin, release=self.owner.release
            )
        return self._references

    def record_log(self, stream: str, level: str, message: str) -> None:
        if len(self.logs) >= MAX_LOG_ENTRIES:
            self.truncated_logs += 1
            return
        self.logs.append(
            ResearchLogEntry(
                sequence=len(self.logs) + 1,
                at=_now_iso(),
                stream=stream,  # type: ignore[arg-type]
                level=level,
                message=message[:4000],
            )
        )

    def get_parameters(self) -> dict:
        return deepcopy(self._parameters)

    def get_param(self, key: str, default: object = None) -> object:
        return deepcopy(self._parameters.get(key, default))

    def normalize_code(self, code: str) -> str:
        if not isinstance(code, str) or not code.strip():
            raise DomainError("RESEARCH_INVALID_SECURITY", f"无效证券代码：{code!r}", 422)
        text = code.strip().upper()
        if SECURITY_PATTERN.fullmatch(text):
            return text
        m = re.fullmatch(r"(?:(SH|SZ|BJ)[._-]?)?([0-9]{6})(?:\.(SH|SZ|BJ|SS))?", text)
        if m:
            prefix, digits, suffix = m.group(1), m.group(2), m.group(3)
            hint = prefix or suffix
            identifiers = self.owner.release.identifiers
            if hint in {"SH", "SS"}:
                return f"{digits}.XSHG"
            if hint == "SZ":
                return f"{digits}.XSHE"
            if hint == "BJ":
                for cand in (f"BJ.{digits}", f"{digits}.BJ", f"{digits}.XBSE", f"{digits}.XBEI"):
                    if cand in identifiers:
                        return cand
                return f"BJ.{digits}"
            matches = [
                cand
                for cand in (
                    f"{digits}.XSHG",
                    f"{digits}.XSHE",
                    f"BJ.{digits}",
                    f"{digits}.BJ",
                    f"{digits}.XBSE",
                )
                if cand in identifiers
            ]
            if len(matches) == 1:
                return matches[0]
            if digits.startswith(("6", "9", "5")):
                return f"{digits}.XSHG"
            if digits.startswith(("0", "1", "2", "3")):
                return f"{digits}.XSHE"
            if digits.startswith(("4", "8")):
                return f"BJ.{digits}"
        raise DomainError(
            "RESEARCH_INVALID_SECURITY",
            f"无法识别证券代码 {code!r}，请使用如 600900.XSHG / 000001.XSHE 的标准代码",
            422,
            details={"security": code},
        )

    def _validate_securities(self, security: str | Sequence[str]) -> tuple[list[str], bool]:
        single = isinstance(security, str)
        raw_list = [security] if single else list(security)
        if not raw_list:
            raise DomainError("RESEARCH_SECURITIES_EMPTY", "至少需指定一只证券代码", 422)
        ids: list[str] = []
        seen: set[str] = set()
        identifiers = self.owner.release.identifiers
        for item in raw_list:
            if not isinstance(item, str) or not SECURITY_PATTERN.fullmatch(item):
                raise DomainError(
                    "RESEARCH_INVALID_SECURITY",
                    f"证券代码 {item!r} 格式不符合标准（示例：600900.XSHG、000001.XSHE），可调用 normalize_code 转换",
                    422,
                    details={"security": str(item)},
                )
            if item not in identifiers:
                raise DomainError(
                    "RESEARCH_UNKNOWN_SECURITY",
                    f"正式数据版本 {self.owner.release.release_id} 未收录标的 {item}",
                    422,
                    details={"security": item, "release_id": self.owner.release.release_id},
                )
            if item not in seen:
                seen.add(item)
                ids.append(item)
        return ids, single

    def get_trade_days(
        self,
        start_date: object = None,
        end_date: object = None,
        count: int | None = None,
    ) -> list[str]:
        if count is not None and start_date is not None:
            raise DomainError(
                "RESEARCH_CALENDAR_ARGUMENTS",
                "get_trade_days 请勿同时传入 start_date 与 count",
                422,
            )
        start = _iso_date(start_date, label="start_date") if start_date is not None else None
        end = _iso_date(end_date, label="end_date") if end_date is not None else None
        if start is not None and end is not None and start > end:
            raise DomainError(
                "RESEARCH_DATE_ORDER",
                f"起始日期 {start} 不能晚于结束日期 {end}",
                422,
            )
        days = [
            d
            for d in self.calendar
            if (start is None or d >= start) and (end is None or d <= end)
        ]
        if count is not None:
            if type(count) is not int or count <= 0:
                raise DomainError("RESEARCH_INVALID_COUNT", "count 必须为正整数", 422)
            days = days[-count:]
        self.queries.append(
            {
                "api": "get_trade_days",
                "start_date": start,
                "end_date": end,
                "count": count,
                "returned_days": len(days),
                "first_day": days[0] if days else None,
                "last_day": days[-1] if days else None,
            }
        )
        return list(days)

    def _membership(self, kind, code, date, as_of):
        from ashare_quant.providers.membership import member_codes

        day = _iso_date(date)
        at = as_of.isoformat() if isinstance(as_of, datetime) else as_of
        at = at or day + "T23:59:59.999999+08:00"
        members, receipt = member_codes(self.owner.release, kind, code, day=day, at=at)
        self.queries.append({"api": "membership", "as_of": at, "rows": len(members),
                             "rows_sha256": digest(members), **receipt})
        return members

    def get_index_stocks(self, index_symbol, date, *, as_of=None):
        return self._membership("csi_index", index_symbol, date, as_of)

    def get_industry_stocks(self, industry_code, date, *, as_of=None):
        return self._membership("sw_industry", industry_code, date, as_of)

    def get_all_securities(
        self,
        types: Sequence[str] | str | None = ("stock",),
        date: object = None,
        query: str = "",
    ) -> pd.DataFrame:
        if isinstance(types, str):
            wanted_types = None if types == "all" else {types}
        elif types is None or list(types) == []:
            wanted_types = None
        else:
            wanted_types = set(types)
        allowed_classes: set[str] | None = None
        if wanted_types is not None and "all" not in wanted_types:
            mapping = {
                "stock": "equity",
                "equity": "equity",
                "index": "index",
                "etf": "fund",
                "fund": "fund",
            }
            unknown = wanted_types - mapping.keys()
            if unknown:
                raise DomainError(
                    "RESEARCH_SECURITY_TYPES_UNSUPPORTED",
                    f"不支持的证券类别筛选：{sorted(unknown)}",
                    422,
                )
            allowed_classes = {mapping[t] for t in wanted_types}
            if "fund" in allowed_classes:
                allowed_classes.add("etf")

        as_of = _iso_date(date, label="date") if date is not None else None
        rows: list[dict] = []
        if as_of is not None:
            offset = 0
            while True:
                page = self.owner.catalogue(query=query, limit=500, offset=offset, as_of=as_of)
                batch = page["securities"]
                rows.extend(batch)
                offset += len(batch)
                if not batch or offset >= page["total"]:
                    break
            records = [
                {
                    "code": r["security"],
                    "display_name": r.get("name") or "",
                    "asset_class": r.get("asset_class", "equity"),
                    "start_date": r.get("start_date"),
                    "end_date": None,
                    "name_is_historical": False,
                }
                for r in rows
            ]
        else:
            needle = (
                query.strip()
                .replace(".XSHG", "")
                .replace(".XSHE", "")
                .replace(".XBEI", "")
                .replace(".BJ", "")
                .replace(".XBSE", "")
            )
            file_bounds = self._instrument_bar_bounds()
            with self.owner.release.metadata() as db:
                has_summary = bool(
                    db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='release_daily_summary'"
                    ).fetchone()
                )
                if has_summary:
                    raw_rows = db.execute(
                        """SELECT r.instrument_id, r.security, i.name, min(s.first) AS first_bar, max(s.last) AS last_bar
                           FROM release_identifiers r
                           LEFT JOIN release_instruments i USING(instrument_id)
                           LEFT JOIN release_daily_summary s USING(instrument_id)
                           GROUP BY r.instrument_id, r.security, i.name
                           ORDER BY r.security"""
                    ).fetchall()
                else:
                    raw_rows = [
                        (
                            inst_id,
                            sid,
                            name,
                            file_bounds.get(inst_id, (None, None))[0],
                            file_bounds.get(inst_id, (None, None))[1],
                        )
                        for inst_id, sid, name in db.execute(
                            """SELECT r.instrument_id, r.security, i.name
                               FROM release_identifiers r
                               LEFT JOIN release_instruments i USING(instrument_id)
                               ORDER BY r.security"""
                        ).fetchall()
                    ]
            records = []
            for _inst_id, sid, name, first_bar, last_bar in raw_rows:
                if needle and needle not in sid and needle not in (name or ""):
                    continue
                asset_class = self.owner.release.instruments.get(sid, {}).get("asset_class", "equity")
                records.append(
                    {
                        "code": sid,
                        "display_name": name or "",
                        "asset_class": asset_class,
                        "start_date": first_bar,
                        "end_date": last_bar,
                        "name_is_historical": False,
                    }
                )

        if allowed_classes is not None:
            records = [r for r in records if r["asset_class"] in allowed_classes]
        frame = pd.DataFrame(
            records,
            columns=["code", "display_name", "asset_class", "start_date", "end_date", "name_is_historical"],
        ).set_index("code")
        self.queries.append(
            {
                "api": "get_all_securities",
                "as_of": as_of,
                "query": query,
                "returned_rows": len(frame),
            }
        )
        return frame

    def _instrument_bar_bounds(self) -> dict[int, tuple[str | None, str | None]]:
        bounds: dict[int, tuple[str | None, str | None]] = {}
        for item in self.owner.release.manifest.get("files", []):
            if item.get("table") != "bars_1d" or item.get("instrument_id") is None:
                continue
            inst_id = int(item["instrument_id"])
            first_d = item.get("first_date")
            last_d = item.get("last_date")
            prev = bounds.get(inst_id)
            if prev is None:
                bounds[inst_id] = (first_d, last_d)
            else:
                f_min = min(x for x in (prev[0], first_d) if x) if (prev[0] or first_d) else None
                l_max = max(x for x in (prev[1], last_d) if x) if (prev[1] or last_d) else None
                bounds[inst_id] = (f_min, l_max)
        return bounds

    def get_security_info(self, security: str) -> dict:
        ids, _ = self._validate_securities(security)
        sid = ids[0]
        names = release_security_names(self.owner.release, [sid])
        inst_id = self.owner.release.identifiers[sid]
        first_bar, last_bar = self._instrument_bar_bounds().get(inst_id, (None, None))
        with self.owner.release.metadata() as db:
            has_summary = bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='release_daily_summary'"
                ).fetchone()
            )
            if has_summary:
                row = db.execute(
                    "SELECT min(first), max(last) FROM release_daily_summary WHERE instrument_id=?",
                    (inst_id,),
                ).fetchone()
                if row and (row[0] or row[1]):
                    first_bar, last_bar = row[0], row[1]
        asset_class = self.owner.release.instruments.get(sid, {}).get("asset_class", "equity")
        return {
            "code": sid,
            "display_name": names.get(sid, ""),
            "asset_class": asset_class,
            "start_date": first_bar,
            "end_date": last_bar,
        }

    def get_price(
        self,
        security: str | Sequence[str],
        start_date: object = None,
        end_date: object = None,
        frequency: str = "1d",
        fields: Sequence[str] | str | None = None,
        skip_paused: bool = False,
        fq: str | None = None,
        count: int | None = None,
        basis_date: object = None,
    ) -> pd.DataFrame:
        ids, single = self._validate_securities(security)
        if count is not None and start_date is not None:
            raise DomainError(
                "RESEARCH_PRICE_ARGUMENTS",
                "get_price 请勿同时传入 start_date 与 count",
                422,
            )
        if type(skip_paused) is not bool:
            raise DomainError("RESEARCH_INVALID_ARGUMENT", "skip_paused 必须为布尔值", 422)
        if fq not in {None, "pre", "post"}:
            raise DomainError(
                "RESEARCH_ADJUSTMENT_UNSUPPORTED",
                "fq 仅支持 None（不复权原始行情）、'pre'（前复权）或 'post'（后复权）",
                422,
            )

        if frequency in {"1m", "minute"}:
            if fq is not None:
                raise DomainError(
                    "RESEARCH_MINUTE_ADJUSTMENT_UNSUPPORTED",
                    "分钟线查询仅支持 fq=None（原始价格）",
                    422,
                )
            return self._minute_price(ids, single, start_date, end_date, fields, count)
        if frequency not in {"1d", "daily"}:
            raise DomainError(
                "RESEARCH_FREQUENCY_UNSUPPORTED",
                f"frequency 仅支持 '1d'/'daily' 或 '1m'/'minute'（收到 {frequency!r}）",
                422,
            )

        wanted_fields = (
            [fields]
            if isinstance(fields, str)
            else list(fields or ("open", "high", "low", "close", "volume", "money"))
        )
        if not wanted_fields or any(f not in DAILY_FIELDS for f in wanted_fields):
            raise DomainError(
                "RESEARCH_FIELDS_UNSUPPORTED",
                f"日线字段仅支持 {DAILY_FIELDS}（收到 {wanted_fields!r}）",
                422,
            )
        if fq is not None and "preclose" in wanted_fields:
            raise DomainError(
                "RESEARCH_ADJUSTED_PRECLOSE_UNSUPPORTED",
                "复权模式下不支持同时请求原始 preclose，请使用 fq=None 或移除 preclose",
                422,
            )

        if not self.calendar:
            raise DomainError("RESEARCH_CALENDAR_EMPTY", "当前正式数据版本无交易日历", 422)

        end = _iso_date(end_date, label="end_date") if end_date is not None else self.calendar[-1]
        if count is not None:
            if type(count) is not int or count <= 0:
                raise DomainError("RESEARCH_INVALID_COUNT", "count 必须为正整数", 422)
            eligible = [d for d in self.calendar if d <= end]
            if not eligible:
                start = end
            else:
                # Over-fetch slightly when skip_paused=True to absorb suspended days.
                lookback = count * 2 + 30 if skip_paused else count
                start = eligible[max(0, len(eligible) - lookback)]
        else:
            start = (
                _iso_date(start_date, label="start_date")
                if start_date is not None
                else self.calendar[0]
            )
        if start > end:
            raise DomainError(
                "RESEARCH_DATE_ORDER",
                f"起始日期 {start} 不能晚于结束日期 {end}",
                422,
            )

        resolved_basis = (
            _iso_date(basis_date, label="basis_date") if basis_date is not None else end
        )
        by_sid: dict[str, list[dict]] = {sid: [] for sid in ids}
        receipt_hashes: list[str] = []
        for index in range(0, len(ids), 200):
            chunk = ids[index : index + 200]
            try:
                raw_result = self.owner.prices(chunk, start=start, end=end)
            except DataError as exc:
                raise DomainError(
                    exc.code, exc.message, 422, details=exc.details, origin="ashare-data"
                ) from exc
            receipt = raw_result.get("receipt", {})
            if receipt.get("receipt_sha256"):
                receipt_hashes.append(receipt["receipt_sha256"])
            for row in raw_result["rows"]:
                by_sid[row["security"]].append(row)

        frames: dict[str, pd.DataFrame] = {}
        total_rows = 0
        for sid in ids:
            rows = sorted(by_sid[sid], key=lambda r: r["date"])
            if skip_paused:
                rows = [
                    r
                    for r in rows
                    if r.get("tradestatus") != "0"
                    and not (
                        r.get("tradestatus") is None
                        and r.get("volume") is not None
                        and float(r["volume"]) == 0.0
                    )
                ]
            if count is not None:
                rows = rows[-count:]
            if rows and fq is not None:
                adjusted = history_prices(
                    rows,
                    {"release": self.pin, "rows_sha256": digest(rows)},
                    self.factors,
                    fq,
                    resolved_basis,
                    release=self.owner.release,
                    calendar=self.calendar,
                    as_of=_iso_timestamp(resolved_basis + "T23:59:59.999999+08:00", end_of_day=True),
                )
                rows = adjusted["rows"]
                receipt_hashes.append(adjusted["receipt"]["receipt_sha256"])
            records = []
            for r in rows:
                rec: dict[str, object] = {}
                for f in wanted_fields:
                    if f in {"open", "high", "low", "close", "volume"}:
                        val = r.get(f)
                        rec[f] = float(val) if val is not None else float("nan")
                    elif f in {"money", "amount"}:
                        val = r.get("amount")
                        rec[f] = float(val) if val is not None else float("nan")
                    elif f == "preclose":
                        val = r.get("preclose")
                        rec[f] = float(val) if val is not None else float("nan")
                    elif f == "tradestatus":
                        rec[f] = r.get("tradestatus")
                    elif f == "is_st":
                        raw_st = r.get("is_st")
                        rec[f] = {"1": True, "0": False}.get(raw_st) if raw_st is not None else None
                records.append(rec)
            total_rows += len(records)
            frame = pd.DataFrame(
                records,
                columns=wanted_fields,
                index=pd.DatetimeIndex([r["date"] for r in rows], name="date"),
            )
            frame.attrs["price_basis"] = fq or "raw"
            frame.attrs["release_id"] = self.owner.release.release_id
            frames[sid] = frame

        self.queries.append(
            {
                "api": "get_price",
                "frequency": "1d",
                "securities": ids,
                "start_date": start,
                "end_date": end,
                "count": count,
                "fields": wanted_fields,
                "price_basis": fq or "raw",
                "basis_date": resolved_basis if fq else None,
                "skip_paused": skip_paused,
                "returned_rows": total_rows,
                "receipt_sha256": receipt_hashes,
            }
        )
        if single:
            return frames[ids[0]]
        if not frames or all(f.empty for f in frames.values()):
            return pd.DataFrame(columns=["date", "code", *wanted_fields])
        combined = (
            pd.concat(
                [
                    f.reset_index().assign(
                        date=lambda df: df["date"].dt.strftime("%Y-%m-%d"),
                        code=sid,
                    )
                    for sid, f in frames.items()
                    if not f.empty
                ],
                ignore_index=True,
            )[["date", "code", *wanted_fields]]
            .sort_values(["date", "code"])
            .reset_index(drop=True)
        )
        combined.attrs["price_basis"] = fq or "raw"
        combined.attrs["release_id"] = self.owner.release.release_id
        return combined

    def _minute_price(
        self,
        ids: list[str],
        single: bool,
        start_date: object,
        end_date: object,
        fields: Sequence[str] | str | None,
        count: int | None,
    ) -> pd.DataFrame:
        wanted_fields = (
            [fields]
            if isinstance(fields, str)
            else list(fields or ("open", "high", "low", "close", "volume", "money"))
        )
        if not wanted_fields or any(f not in MINUTE_FIELDS for f in wanted_fields):
            raise DomainError(
                "RESEARCH_FIELDS_UNSUPPORTED",
                f"分钟线字段仅支持 {MINUTE_FIELDS}（收到 {wanted_fields!r}）",
                422,
            )
        end_dt = (
            _iso_timestamp(end_date, end_of_day=True)
            if end_date is not None
            else _iso_timestamp(self.calendar[-1], end_of_day=True)
        )
        if count is not None:
            if type(count) is not int or count <= 0:
                raise DomainError("RESEARCH_INVALID_COUNT", "count 必须为正整数", 422)
            end_day = end_dt.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
            eligible_days = [d for d in self.calendar if d <= end_day]
            need_days = max(2, math.ceil(count / 240) + 5)
            start_day = eligible_days[max(0, len(eligible_days) - need_days)] if eligible_days else end_day
            start_dt = _iso_timestamp(start_day, end_of_day=False)
        else:
            start_dt = (
                _iso_timestamp(start_date, end_of_day=False)
                if start_date is not None
                else _iso_timestamp(self.calendar[0], end_of_day=False)
            )
        try:
            by_sid = {
                sid: minute_prices({"market_release": self.pin}, sid, start_dt, end_dt, release=self.owner.release)["rows"]
                for sid in ids
            }
        except DataError as exc:
            raise DomainError(
                exc.code, exc.message, 422, details=exc.details, origin="ashare-data"
            ) from exc
        frames: dict[str, pd.DataFrame] = {}
        total_rows = 0
        for sid in ids:
            rows = sorted(by_sid[sid], key=lambda r: r["source_label"])
            if count is not None:
                rows = rows[-count:]
            records = []
            for r in rows:
                rec = {}
                for f in wanted_fields:
                    key = "amount" if f == "money" else f
                    val = r.get(key)
                    rec[f] = float(val) if val is not None else float("nan")
                records.append(rec)
            total_rows += len(records)
            frames[sid] = pd.DataFrame(
                records,
                columns=wanted_fields,
                index=pd.DatetimeIndex(pd.to_datetime([r["source_label"] for r in rows], utc=True),
                                       name="time").tz_convert("Asia/Shanghai"),
            )
        self.queries.append(
            {
                "api": "get_price",
                "frequency": "1m",
                "securities": ids,
                "start": start_dt.isoformat(),
                "end": end_dt.isoformat(),
                "count": count,
                "fields": wanted_fields,
                "price_basis": "raw",
                "returned_rows": total_rows,
            }
        )
        if single:
            return frames[ids[0]]
        if not frames or all(f.empty for f in frames.values()):
            return pd.DataFrame(columns=["time", "code", *wanted_fields])
        return (
            pd.concat(
                [f.reset_index().assign(code=sid) for sid, f in frames.items() if not f.empty],
                ignore_index=True,
            )[["time", "code", *wanted_fields]]
            .sort_values(["time", "code"])
            .reset_index(drop=True)
        )

    def get_bars(
        self,
        security: str,
        count: int,
        unit: str = "1d",
        fields: Sequence[str] = ("date", "open", "high", "low", "close", "volume", "money"),
        end_dt: object = None,
        fq: str | None = None,
        df: bool = True,
    ):
        wanted = list(fields)
        price_fields = [f for f in wanted if f != "date"]
        frame = self.get_price(
            security,
            end_date=end_dt,
            frequency=unit,
            fields=price_fields or ["close"],
            fq=fq,
            count=count,
        )
        out = frame.copy()
        if "date" in wanted:
            if unit in {"1d", "daily"}:
                out.insert(0, "date", [ts.strftime("%Y-%m-%d") for ts in out.index])
            else:
                out.insert(0, "date", out.index)
        out = out[wanted]
        return out if df else out.to_records(index=False)

    def get_corporate_actions(
        self,
        securities: str | Sequence[str],
        start_date: object = None,
        end_date: object = None,
        *,
        date_field: str = "any",
        event_type: str | None = None,
        allow_conflicts: bool = False,
    ) -> pd.DataFrame:
        ids, _ = self._validate_securities(securities)
        start = _iso_date(start_date, label="start_date") if start_date is not None else "1990-01-01"
        end = (
            _iso_date(end_date, label="end_date")
            if end_date is not None
            else max("2099-12-31", self.calendar[-1] if self.calendar else "2099-12-31")
        )
        if start > end:
            raise DomainError(
                "RESEARCH_DATE_ORDER",
                f"起始日期 {start} 不能晚于结束日期 {end}",
                422,
            )
        refs = self._refs()
        names = release_security_names(self.owner.release, ids)
        records: list[dict] = []
        coverage_diagnostics: list[dict] = []
        for index in range(0, len(ids), 200):
            chunk = ids[index : index + 200]
            try:
                view = ReleasedCorporateView(refs, chunk, start, end)
                response = view.events(
                    chunk, start=start, end=end, date_role=date_field, visibility="posthoc"
                )
                for item in view.coverage(chunk, start=start, end=end)["rows"]:
                    coverage_diagnostics.append({k: item[k] for k in (
                        "security", "interval_state", "provider_tables_captured",
                        "covered_table_roles", "source_gaps", "event_field_gaps",
                    )})
            except DataError as exc:
                raise DomainError(
                    exc.code, exc.message, 422, details=exc.details, origin="ashare-data"
                ) from exc
            for event in response["rows"]:
                if event_type is not None and event["type"] != event_type:
                    continue
                if event.get("conflicts") and not allow_conflicts:
                    conflict_fields = [c["field"] for c in event["conflicts"]]
                    raise DomainError(
                        "RESEARCH_CORPORATE_CONFLICT",
                        f"标的 {event['security']} 的公司行为事件 {event['event_id']} 存在跨源字段冲突：{conflict_fields}",
                        422,
                        details={
                            "security": event["security"],
                            "event_id": event["event_id"],
                            "conflict_fields": conflict_fields,
                        },
                    )
                ef = event["fields"]

                def field_val(fname: str) -> str | None:
                    item = ef.get(fname)
                    return item.get("value") if isinstance(item, dict) else None

                def num_val(fname: str) -> float | None:
                    raw_v = field_val(fname)
                    return float(Decimal(raw_v)) if raw_v is not None else None

                cash_ps = num_val("cash_per_share")
                records.append(
                    {
                        "security": event["security"],
                        "name": names.get(event["security"], ""),
                        "event_id": event["event_id"],
                        "event_type": event["type"],
                        "announcement_date": field_val("announcement_date"),
                        "record_date": field_val("record_date"),
                        "ex_date": field_val("ex_date"),
                        "payment_date": field_val("payment_date"),
                        "share_credit_date": field_val("share_credit_date"),
                        "new_shares_tradable_date": field_val("new_shares_tradable_date"),
                        "cash_per_share": cash_ps,
                        "cash_per_10_shares": (
                            float(Decimal(field_val("cash_per_share")) * Decimal(10))  # type: ignore[arg-type]
                            if field_val("cash_per_share") is not None
                            else None
                        ),
                        "bonus_share_ratio": num_val("bonus_share_ratio"),
                        "capitalization_share_ratio": num_val("capitalization_share_ratio"),
                        "window_placement": event.get("window_placement", "inside"),
                    }
                )

        records.sort(
            key=lambda r: (
                r["ex_date"]
                or r["record_date"]
                or r["payment_date"]
                or r["announcement_date"]
                or "",
                r["security"],
                r["event_id"],
            )
        )
        self.queries.append(
            {
                "api": "get_corporate_actions",
                "securities": ids,
                "start_date": start_date and start,
                "end_date": end_date and end,
                "date_field": date_field,
                "event_type": event_type,
                "returned_rows": len(records),
                "binding_sha256": self.owner.release.sha256,
                "coverage": coverage_diagnostics,
            }
        )
        frame = pd.DataFrame(records, columns=CORPORATE_COLUMNS)
        frame.attrs["corporate_coverage"] = coverage_diagnostics
        return frame

    def get_dividends(
        self,
        securities: str | Sequence[str],
        start_date: object = None,
        end_date: object = None,
        *,
        date_field: str = "any",
        cash_only: bool = False,
    ) -> pd.DataFrame:
        frame = self.get_corporate_actions(
            securities,
            start_date=start_date,
            end_date=end_date,
            date_field=date_field,
            event_type="distribution",
        )
        if cash_only and not frame.empty:
            frame = frame.loc[frame["cash_per_share"].fillna(0.0) > 0.0].reset_index(drop=True)
        return frame

    def get_financial_report(self, security, statement, period, *, as_of):
        """Read the latest actually observed filing version visible at this cutoff."""
        ids, _ = self._validate_securities(security)
        if len(ids) != 1 or statement not in {"fzb", "lrb", "llb"}:
            raise DomainError("RESEARCH_FINANCIAL_QUERY", "指定一个标的及 fzb/lrb/llb 报表类型", 422)
        period = _iso_date(period, label="period")
        cutoff = _iso_timestamp(as_of, end_of_day=True).isoformat()
        try:
            return self.owner.release.scheduled_facts().financial_report(ids[0], statement, period,
                                                                          as_of=cutoff)
        except DataError as exc:
            raise DomainError(exc.code, exc.message, 422, details=exc.details, origin="ashare-data") from exc

    def get_security_status(self, security, session, *, as_of):
        """Explicit ST/suspension and dated listing facts, never latest-universe substitution."""
        ids, _ = self._validate_securities(security)
        if len(ids) != 1:
            raise DomainError("RESEARCH_SECURITY_STATUS", "指定一个标的", 422)
        day = _iso_date(session, label="session")
        cutoff = _iso_timestamp(as_of, end_of_day=True).isoformat()
        facts = self.owner.release.scheduled_facts()
        try:
            return {"daily": facts.security_status(ids[0], day, as_of=cutoff),
                    "lifetime": facts.security_lifetime(ids[0], day, as_of=cutoff)}
        except DataError as exc:
            raise DomainError(exc.code, exc.message, 422, details=exc.details, origin="ashare-data") from exc

    def get_adjustment_factor_event(self, security, session, *, as_of):
        """Read explicit BaoStock native factors; never rebase the formal raw price data."""
        ids, _ = self._validate_securities(security)
        if len(ids) != 1:
            raise DomainError("RESEARCH_ADJUSTMENT_FACTOR", "指定一个标的", 422)
        day = _iso_date(session, label="session")
        cutoff = _iso_timestamp(as_of, end_of_day=True).isoformat()
        try:
            return self.owner.release.scheduled_facts().factor_event(ids[0], day, as_of=cutoff)
        except DataError as exc:
            raise DomainError(exc.code, exc.message, 422, details=exc.details, origin="ashare-data") from exc

    # ── Structured Output Primitives ─────────────────────────────────────────

    def _check_block_budget(self) -> None:
        if len(self.blocks) >= MAX_BLOCKS:
            raise DomainError(
                "RESEARCH_OUTPUT_LIMIT",
                f"单次研究最多输出 {MAX_BLOCKS} 个结构化内容块",
                422,
            )

    def emit_text(self, content: str, *, title: str | None = None) -> None:
        self._check_block_budget()
        if not isinstance(content, str) or not content.strip():
            raise DomainError("RESEARCH_EMPTY_TEXT", "文本结论内容不能为空", 422)
        block = ResearchTextBlock(
            title=title.strip() if isinstance(title, str) and title.strip() else None,
            content=content.strip(),
        )
        self.blocks.append(block)

    def emit_metric(
        self,
        name: str,
        value: str | int | float,
        *,
        note: str | None = None,
        unit: str | None = None,
    ) -> None:
        if isinstance(value, (np.integer,)):
            value = int(value)
        elif isinstance(value, (np.floating, Decimal)):
            value = float(value)
        if isinstance(value, float) and not math.isfinite(value):
            raise DomainError(
                "RESEARCH_NONFINITE_METRIC",
                f"指标 {name!r} 的数值不能为 Inf 或 NaN",
                422,
            )
        item = ResearchMetricItem(
            name=str(name).strip(),
            value=value,
            unit=unit.strip() if isinstance(unit, str) and unit.strip() else None,
            note=note.strip() if isinstance(note, str) and note.strip() else None,
        )
        if (
            self.blocks
            and isinstance(self.blocks[-1], ResearchMetricsBlock)
            and self.blocks[-1].title is None
            and len(self.blocks[-1].items) < 64
        ):
            prev = self.blocks[-1]
            self.blocks[-1] = ResearchMetricsBlock(title=None, items=(*prev.items, item))
            return
        self._check_block_budget()
        self.blocks.append(ResearchMetricsBlock(title=None, items=(item,)))

    def emit_metrics(
        self,
        items: Sequence[Mapping[str, object] | tuple],
        *,
        title: str | None = None,
    ) -> None:
        self._check_block_budget()
        parsed: list[ResearchMetricItem] = []
        for entry in items:
            if isinstance(entry, Mapping):
                raw_val = entry["value"]
                if isinstance(raw_val, (np.integer,)):
                    raw_val = int(raw_val)
                elif isinstance(raw_val, (np.floating, Decimal)):
                    raw_val = float(raw_val)
                parsed.append(
                    ResearchMetricItem(
                        name=str(entry["name"]).strip(),
                        value=raw_val,  # type: ignore[arg-type]
                        unit=str(entry["unit"]).strip() if entry.get("unit") else None,
                        note=str(entry["note"]).strip() if entry.get("note") else None,
                    )
                )
            elif isinstance(entry, tuple) and 2 <= len(entry) <= 4:
                name = str(entry[0]).strip()
                raw_val = entry[1]
                if isinstance(raw_val, (np.integer,)):
                    raw_val = int(raw_val)
                elif isinstance(raw_val, (np.floating, Decimal)):
                    raw_val = float(raw_val)
                note = str(entry[2]).strip() if len(entry) >= 3 and entry[2] else None
                unit = str(entry[3]).strip() if len(entry) >= 4 and entry[3] else None
                parsed.append(ResearchMetricItem(name=name, value=raw_val, note=note, unit=unit))
            else:
                raise DomainError(
                    "RESEARCH_INVALID_METRIC",
                    "emit_metrics 元素须为包含 name/value 的字典或 (name, value[, note[, unit]]) 元组",
                    422,
                )
        self.blocks.append(
            ResearchMetricsBlock(
                title=title.strip() if isinstance(title, str) and title.strip() else None,
                items=tuple(parsed),
            )
        )

    def emit_table(
        self,
        data: pd.DataFrame | Sequence[Mapping[str, object]],
        *,
        title: str | None = None,
        note: str | None = None,
        include_index: bool | None = None,
    ) -> None:
        self._check_block_budget()
        if isinstance(data, pd.DataFrame):
            frame = data.copy()
            has_meaningful_index = not (
                isinstance(frame.index, pd.RangeIndex)
                and frame.index.name is None
                and frame.index.start == 0
                and frame.index.step == 1
            )
            if include_index is True or (include_index is None and has_meaningful_index):
                if frame.index.name is None:
                    frame = frame.rename_axis("index").reset_index()
                else:
                    frame = frame.reset_index()
        elif isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
            frame = pd.DataFrame(list(data))
        else:
            raise DomainError(
                "RESEARCH_INVALID_TABLE",
                "emit_table 需要传入 pandas.DataFrame 或字典列表",
                422,
            )

        if len(frame) > MAX_TABLE_ROWS:
            raise DomainError(
                "RESEARCH_OUTPUT_LIMIT",
                f"单张数据表最多支持 {MAX_TABLE_ROWS} 行（当前 {len(frame)} 行），请先聚合或筛选",
                422,
            )

        seen_keys: set[str] = set()
        columns: list[ResearchTableColumn] = []
        col_keys: list[str] = []
        for idx, col in enumerate(frame.columns):
            label = str(col).strip() or f"col_{idx + 1}"
            key = label
            suffix = 2
            while key in seen_keys:
                key = f"{label}_{suffix}"
                suffix += 1
            seen_keys.add(key)
            col_keys.append(key)
            columns.append(
                ResearchTableColumn(
                    key=key,
                    label=label,
                    dtype=_infer_column_dtype(frame.iloc[:, idx]),  # type: ignore[arg-type]
                )
            )

        rows: list[dict[str, str | int | float | bool | None]] = []
        for row_tuple in frame.itertuples(index=False, name=None):
            rows.append({key: _json_cell(val) for key, val in zip(col_keys, row_tuple)})

        self.blocks.append(
            ResearchTableBlock(
                title=title.strip() if isinstance(title, str) and title.strip() else None,
                note=note.strip() if isinstance(note, str) and note.strip() else None,
                columns=tuple(columns),
                rows=tuple(rows),
                row_count=len(rows),
            )
        )

    def emit_chart(
        self,
        data: pd.DataFrame | pd.Series | Mapping[str, object],
        *,
        chart_type: str = "line",
        x: str | None = None,
        y: str | Sequence[str] | None = None,
        title: str | None = None,
        note: str | None = None,
        x_label: str | None = None,
        y_label: str | None = None,
        y_unit: str | None = None,
    ) -> None:
        self._check_block_budget()
        if chart_type not in {"line", "bar"}:
            raise DomainError(
                "RESEARCH_INVALID_CHART",
                f"结构化图表类型仅支持 'line' 或 'bar'（收到 {chart_type!r}）",
                422,
            )

        categories: list[str]
        series_list: list[ResearchChartSeries] = []

        if isinstance(data, pd.Series):
            categories = [str(_json_cell(v) or "") for v in data.index.tolist()]
            vals = [_chart_point(v) for v in data.tolist()]
            series_list.append(
                ResearchChartSeries(name=str(data.name or title or "数值"), values=tuple(vals))
            )
        elif isinstance(data, pd.DataFrame):
            frame = data.copy()
            if x is not None:
                if x not in frame.columns:
                    raise DomainError("RESEARCH_INVALID_CHART", f"图表横轴列 {x!r} 不存在", 422)
                categories = [str(_json_cell(v) or "") for v in frame[x].tolist()]
            else:
                categories = [str(_json_cell(v) or "") for v in frame.index.tolist()]
                if x_label is None and frame.index.name:
                    x_label = str(frame.index.name)

            if y is not None:
                y_cols = [y] if isinstance(y, str) else list(y)
                missing = [c for c in y_cols if c not in frame.columns]
                if missing:
                    raise DomainError("RESEARCH_INVALID_CHART", f"图表纵轴列不存在：{missing}", 422)
            else:
                y_cols = [
                    c
                    for c in frame.columns
                    if c != x and pd.api.types.is_numeric_dtype(frame[c])
                ]
            if not y_cols:
                raise DomainError(
                    "RESEARCH_INVALID_CHART",
                    "未找到可绘制的数值序列列，请通过 y=... 指定列名",
                    422,
                )
            for col in y_cols:
                vals = [_chart_point(v) for v in frame[col].tolist()]
                series_list.append(ResearchChartSeries(name=str(col), values=tuple(vals)))
        elif isinstance(data, Mapping):
            if "categories" in data and "series" in data:
                categories = [str(v) for v in data["categories"]]  # type: ignore[index]
                for s in data["series"]:  # type: ignore[index]
                    series_list.append(
                        ResearchChartSeries(
                            name=str(s["name"]),
                            values=tuple(_chart_point(v) for v in s["values"]),
                        )
                    )
            else:
                x_key = x or ("x" if "x" in data else ("date" if "date" in data else None))
                if x_key is None or x_key not in data:
                    raise DomainError(
                        "RESEARCH_INVALID_CHART",
                        "字典格式图表数据须包含 categories+series，或指定横轴键 x",
                        422,
                    )
                categories = [str(_json_cell(v) or "") for v in data[x_key]]  # type: ignore[index]
                keys = [y] if isinstance(y, str) else (list(y) if y is not None else [k for k in data if k != x_key])
                for k in keys:
                    series_list.append(
                        ResearchChartSeries(
                            name=str(k),
                            values=tuple(_chart_point(v) for v in data[k]),  # type: ignore[index]
                        )
                    )
        else:
            raise DomainError(
                "RESEARCH_INVALID_CHART",
                "emit_chart 需要传入 pandas.DataFrame、Series 或结构化字典",
                422,
            )

        if len(categories) > MAX_CHART_POINTS:
            raise DomainError(
                "RESEARCH_OUTPUT_LIMIT",
                f"单个图表横轴点数最多支持 {MAX_CHART_POINTS}（当前 {len(categories)}）",
                422,
            )
        for s in series_list:
            if len(s.values) != len(categories):
                raise DomainError(
                    "RESEARCH_INVALID_CHART",
                    f"序列 {s.name!r} 长度（{len(s.values)}）与横轴长度（{len(categories)}）不一致",
                    422,
                )

        self.blocks.append(
            ResearchChartBlock(
                chart_type=chart_type,  # type: ignore[arg-type]
                title=title.strip() if isinstance(title, str) and title.strip() else None,
                note=note.strip() if isinstance(note, str) and note.strip() else None,
                x_label=x_label.strip() if isinstance(x_label, str) and x_label.strip() else None,
                y_label=y_label.strip() if isinstance(y_label, str) and y_label.strip() else None,
                y_unit=y_unit.strip() if isinstance(y_unit, str) and y_unit.strip() else None,
                categories=tuple(categories),
                series=tuple(series_list),
            )
        )

    def emit_line_chart(self, data, **kwargs) -> None:
        self.emit_chart(data, chart_type="line", **kwargs)

    def emit_bar_chart(self, data, **kwargs) -> None:
        self.emit_chart(data, chart_type="bar", **kwargs)

    def emit_figure(
        self,
        figure_or_data: object,
        *,
        title: str | None = None,
        note: str | None = None,
        fmt: str | None = None,
        dpi: int = 144,
    ) -> None:
        self._check_block_budget()
        raw_bytes: bytes
        media_type: str

        chosen_fmt = fmt.lower().lstrip(".") if isinstance(fmt, str) and fmt.strip() else None
        if chosen_fmt not in {None, "png", "svg"}:
            raise DomainError("RESEARCH_INVALID_FIGURE", "图片格式仅支持 'png' 或 'svg'", 422)

        # Support matplotlib Figure, Axes, or pyplot module directly.
        target = figure_or_data
        if hasattr(target, "figure") and hasattr(getattr(target, "figure"), "savefig"):
            target = getattr(target, "figure")
        elif isinstance(target, ModuleType) and hasattr(target, "gcf"):
            target = target.gcf()

        if hasattr(target, "savefig"):
            export_fmt = chosen_fmt or "png"
            buf = io.BytesIO()
            target.savefig(buf, format=export_fmt, dpi=dpi, bbox_inches="tight")
            raw_bytes = buf.getvalue()
            media_type = "image/svg+xml" if export_fmt == "svg" else "image/png"
        elif isinstance(target, Path) or (
            isinstance(target, str)
            and not target.lstrip().startswith(("<svg", "<?xml"))
            and len(target) < 512
            and Path(target).is_file()
        ):
            file_path = Path(target).resolve()
            if not file_path.is_relative_to(self.root.resolve()):
                raise DomainError(
                    "RESEARCH_FIGURE_PATH_FORBIDDEN",
                    "仅允许读取当前研究运行工作目录内生成的图片文件",
                    422,
                )
            raw_bytes = file_path.read_bytes()
            ext = chosen_fmt or file_path.suffix.lower().lstrip(".")
            media_type = "image/svg+xml" if ext == "svg" else "image/png"
        elif isinstance(target, str):
            text = target.strip()
            if "<svg" not in text[:1000].lower():
                raise DomainError(
                    "RESEARCH_INVALID_FIGURE",
                    "字符串图形输入须为有效 SVG 内容（包含 <svg>）",
                    422,
                )
            raw_bytes = text.encode("utf-8")
            media_type = "image/svg+xml"
        elif isinstance(target, (bytes, bytearray)):
            raw_bytes = bytes(target)
            if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                media_type = "image/png"
            elif b"<svg" in raw_bytes[:1000].lower():
                media_type = "image/svg+xml"
            elif chosen_fmt == "svg":
                media_type = "image/svg+xml"
            else:
                raise DomainError(
                    "RESEARCH_INVALID_FIGURE",
                    "二进制图片须为有效的 PNG 或 SVG 数据",
                    422,
                )
        else:
            raise DomainError(
                "RESEARCH_INVALID_FIGURE",
                "emit_figure 支持传入 matplotlib Figure/Axes、SVG 文本、PNG/SVG 字节流或工作目录内图片路径",
                422,
            )

        if media_type == "image/png" and not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise DomainError("RESEARCH_INVALID_FIGURE", "PNG 数据头校验失败", 422)
        if media_type == "image/svg+xml":
            svg_head = raw_bytes.decode("utf-8", errors="strict")
            if "<svg" not in svg_head.lower():
                raise DomainError("RESEARCH_INVALID_FIGURE", "SVG 内容缺少 <svg> 根节点", 422)
            if "<script" in svg_head.lower():
                raise DomainError("RESEARCH_SVG_SCRIPT_FORBIDDEN", "SVG 图表不允许内嵌 <script>", 422)

        if not raw_bytes or len(raw_bytes) > MAX_FIGURE_BYTES:
            raise DomainError(
                "RESEARCH_OUTPUT_LIMIT",
                f"单张图片大小须在 1B–{MAX_FIGURE_BYTES // (1024 * 1024)}MiB 之间",
                422,
            )
        if self._total_figure_bytes + len(raw_bytes) > MAX_TOTAL_FIGURE_BYTES:
            raise DomainError(
                "RESEARCH_OUTPUT_LIMIT",
                f"研究输出图片总大小超过 {MAX_TOTAL_FIGURE_BYTES // (1024 * 1024)}MiB 上限",
                422,
            )
        self._total_figure_bytes += len(raw_bytes)
        self.blocks.append(
            ResearchFigureBlock(
                title=title.strip() if isinstance(title, str) and title.strip() else None,
                note=note.strip() if isinstance(note, str) and note.strip() else None,
                media_type=media_type,  # type: ignore[arg-type]
                data_base64=base64.b64encode(raw_bytes).decode("ascii"),
                byte_length=len(raw_bytes),
            )
        )

    def bind_modules(self) -> dict[str, object]:
        def unsupported_backtest_api(name: str):
            def fail(*_args, **_kwargs):
                raise DomainError(
                    "RESEARCH_BACKTEST_API_UNSUPPORTED",
                    f"'{name}' 属于模拟撮合与虚拟账户回测接口；研究运行无虚拟账户与逐日撮合循环，涉及模拟买卖、税费和账户净值请改用策略回测（run_backtest）。",
                    422,
                    details={"api": name},
                )

            return fail

        def logger(level: str):
            def write(*values: object) -> None:
                self.record_log("log", level, " ".join(map(str, values)))

            return write

        log_ns = SimpleNamespace(
            debug=logger("debug"),
            info=logger("info"),
            warning=logger("warning"),
            warn=logger("warning"),
            error=logger("error"),
        )

        research_exports: dict[str, object] = {
            "parameters": self.get_parameters(),
            "get_parameters": self.get_parameters,
            "get_param": self.get_param,
            "param": self.get_param,
            "normalize_code": self.normalize_code,
            "get_trade_days": self.get_trade_days,
            "get_all_securities": self.get_all_securities,
            "get_index_stocks": self.get_index_stocks,
            "get_industry_stocks": self.get_industry_stocks,
            "get_security_info": self.get_security_info,
            "get_price": self.get_price,
            "get_bars": self.get_bars,
            "get_corporate_actions": self.get_corporate_actions,
            "get_dividends": self.get_dividends,
            "get_financial_report": self.get_financial_report,
            "get_security_status": self.get_security_status,
            "get_adjustment_factor_event": self.get_adjustment_factor_event,
            "xirr": xirr,
            # Canonical structured output functions + concise aliases
            "emit_text": self.emit_text,
            "add_text": self.emit_text,
            "text": self.emit_text,
            "emit_metric": self.emit_metric,
            "add_metric": self.emit_metric,
            "metric": self.emit_metric,
            "emit_metrics": self.emit_metrics,
            "add_metrics": self.emit_metrics,
            "emit_table": self.emit_table,
            "add_table": self.emit_table,
            "table": self.emit_table,
            "emit_chart": self.emit_chart,
            "add_chart": self.emit_chart,
            "emit_line_chart": self.emit_line_chart,
            "add_line_chart": self.emit_line_chart,
            "line_chart": self.emit_line_chart,
            "emit_bar_chart": self.emit_bar_chart,
            "add_bar_chart": self.emit_bar_chart,
            "bar_chart": self.emit_bar_chart,
            "emit_figure": self.emit_figure,
            "add_figure": self.emit_figure,
            "figure": self.emit_figure,
            "log": log_ns,
        }

        research_With_guards = dict(research_exports)
        for name in BACKTEST_ONLY_APIS:
            research_With_guards[name] = unsupported_backtest_api(name)

        research_mod = ModuleType("aquant.research")
        research_mod.__dict__.update(research_With_guards)
        research_mod.__all__ = list(research_With_guards)

        aquant_mod = ModuleType("aquant")
        aquant_mod.__path__ = []  # type: ignore[attr-defined]
        aquant_mod.__dict__.update(research_With_guards)
        aquant_mod.research = research_mod  # type: ignore[attr-defined]
        aquant_mod.__all__ = list(research_With_guards)

        def missing_attr(name: str):
            if name.startswith("__"):
                raise AttributeError(name)
            if name in BACKTEST_ONLY_APIS:
                return unsupported_backtest_api(name)
            raise AttributeError(f"module 'aquant' has no attribute {name!r}")

        aquant_mod.__getattr__ = missing_attr  # type: ignore[attr-defined]
        research_mod.__getattr__ = missing_attr  # type: ignore[attr-defined]
        sys.modules["aquant"] = aquant_mod
        sys.modules["aquant.research"] = research_mod
        return {"__builtins__": {**vars(builtins), "__import__": strategy_import}}

    def summary(self) -> dict[str, object]:
        text_count = sum(isinstance(b, ResearchTextBlock) for b in self.blocks)
        metric_items = [
            item
            for b in self.blocks
            if isinstance(b, ResearchMetricsBlock)
            for item in b.items
        ]
        tables = [b for b in self.blocks if isinstance(b, ResearchTableBlock)]
        charts = [
            b
            for b in self.blocks
            if isinstance(b, (ResearchChartBlock, ResearchFigureBlock))
        ]
        first_text = next(
            (b.content for b in self.blocks if isinstance(b, ResearchTextBlock)),
            None,
        )
        return {
            "block_count": len(self.blocks),
            "text_count": text_count,
            "metric_count": len(metric_items),
            "table_count": len(tables),
            "chart_count": len(charts),
            "total_table_rows": sum(t.row_count for t in tables),
            "log_count": len(self.logs),
            "headline_text": first_text[:200] if first_text else None,
            "headline_metrics": [
                {
                    "name": m.name,
                    "value": m.value,
                    **({"unit": m.unit} if m.unit else {}),
                }
                for m in metric_items[:4]
            ],
        }


def _chart_point(value: object) -> float | int | None:
    if _is_na(value):
        return None
    if isinstance(value, (bool, np.bool_)):
        return int(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating, Decimal)):
        num = float(value)
        return num if math.isfinite(num) else None
    num = float(value)  # type: ignore[arg-type]
    return num if math.isfinite(num) else None


def capture_streams(session: ResearchSession):
    class _Context:
        def __enter__(self_inner):
            self_inner.old_out = sys.stdout
            self_inner.old_err = sys.stderr
            self_inner.out = _StreamCapture(session, "stdout")
            self_inner.err = _StreamCapture(session, "stderr")
            sys.stdout = self_inner.out
            sys.stderr = self_inner.err
            return self_inner

        def __exit__(self_inner, exc_type, exc, tb):
            self_inner.out.flush()
            self_inner.err.flush()
            sys.stdout = self_inner.old_out
            sys.stderr = self_inner.old_err
            return False

    return _Context()
