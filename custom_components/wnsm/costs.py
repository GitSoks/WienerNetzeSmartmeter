"""Electricity tariff cost calculation and recorder statistics sync for WNSM."""
from __future__ import annotations

import calendar
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
import json
import logging
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_COST_DISCOUNT_THRESHOLD_KWH,
    CONF_COST_INCLUDE_BASE_FEE_IN_STATS,
    CONF_COST_MONTHLY_BASE_FEE,
    CONF_COST_PRICE_DISCOUNTED,
    CONF_COST_PRICE_STANDARD,
    CONF_COST_SOLAR_MONTHLY_BASE_FEE,
    CONF_COST_SOLAR_PRICE,
    CONF_COST_SOLAR_START_DATE,
    CONF_COST_SOMMER_SNAP_DISCOUNT,
    CONF_COST_START_DATE,
    CONF_COST_TARIFF_PERIODS,
    CONF_COST_TRACKING_ENABLED,
    DEFAULT_COST_CURRENCY,
    DEFAULT_COST_DISCOUNT_THRESHOLD_KWH,
    DEFAULT_COST_INCLUDE_BASE_FEE_IN_STATS,
    DEFAULT_COST_MONTHLY_BASE_FEE,
    DEFAULT_COST_PRICE_DISCOUNTED,
    DEFAULT_COST_PRICE_STANDARD,
    DEFAULT_COST_SOLAR_MONTHLY_BASE_FEE,
    DEFAULT_COST_SOLAR_PRICE,
    DEFAULT_COST_SOLAR_START_DATE,
    DEFAULT_COST_SOMMER_SNAP_DISCOUNT,
    DEFAULT_COST_TARIFF_PERIODS,
    DEFAULT_COST_TRACKING_ENABLED,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)
COST_STATE_STORAGE_VERSION = 1
COST_STATE_STORAGE_KEY = f"{DOMAIN}_cost_state"
COST_ROLLING_LOOKBACK_DAYS = 14


def default_cost_start_date(now_local: datetime | None = None) -> str:
    """Return Jan 1 of the current local year as ISO date string."""
    ref = now_local or dt_util.now()
    return ref.date().replace(month=1, day=1).isoformat()


def _to_non_negative_decimal(value: Any, default: float = 0.0) -> Decimal:
    """Convert raw config value into a non-negative Decimal."""
    if value is None or value == "":
        return Decimal(str(default))
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(str(default))
    return dec if dec > 0 else Decimal("0")


def _parse_start_date(raw: Any, now_local: datetime | None = None) -> date:
    """Parse an ISO date string with fallback to Jan 1 of the current local year."""
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, str) and raw.strip():
        try:
            return date.fromisoformat(raw.strip())
        except ValueError:
            _LOGGER.warning("Invalid %s value %r; falling back to Jan 1", CONF_COST_START_DATE, raw)
    return date.fromisoformat(default_cost_start_date(now_local))


def _parse_optional_date(raw: Any, strict: bool = False) -> date | None:
    """Parse an optional ISO date string; return None if empty."""
    if raw is None:
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text)
        except ValueError as err:
            if strict:
                raise ValueError(f"Invalid date {raw!r}") from err
            _LOGGER.warning("Ignoring invalid date %r", raw)
            return None
    if strict:
        raise ValueError(f"Invalid date {raw!r}")
    return None


@dataclass(frozen=True)
class TariffPeriod:
    """Single chronological tariff schedule entry."""

    start_date: date
    end_date: date | None = None
    label: str = ""
    discounted_price_eur_per_kwh: Decimal = Decimal("0")
    standard_price_eur_per_kwh: Decimal = Decimal("0")
    discount_threshold_kwh: Decimal = Decimal("0")
    monthly_base_fee_eur: Decimal = Decimal("0")
    sommer_snap_discount_eur_per_kwh: Decimal = Decimal("0")

    def covers(self, target_date: date) -> bool:
        """Return True if this period applies on target_date."""
        if target_date < self.start_date:
            return False
        return self.end_date is None or target_date <= self.end_date

    def signature_dict(self) -> dict[str, Any]:
        """Return canonical dict for tariff signature hashing."""
        return {
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat() if self.end_date else None,
            "label": self.label,
            "discounted": str(self.discounted_price_eur_per_kwh),
            "standard": str(self.standard_price_eur_per_kwh),
            "threshold": str(self.discount_threshold_kwh),
            "base_fee": str(self.monthly_base_fee_eur),
            "sommer_snap": str(self.sommer_snap_discount_eur_per_kwh),
        }


def parse_tariff_periods(raw: Any, strict: bool = False) -> tuple[TariffPeriod, ...]:
    """Parse tariff periods JSON/sequence into chronologically sorted TariffPeriod entries."""
    if raw is None or raw == "":
        return ()
    data: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        try:
            data = json.loads(text)
        except json.JSONDecodeError as err:
            if strict:
                raise ValueError("Invalid tariff periods JSON") from err
            _LOGGER.warning("Invalid %s JSON; ignoring: %s", CONF_COST_TARIFF_PERIODS, err)
            return ()
    if not isinstance(data, list):
        if strict:
            raise ValueError("Tariff periods must be a JSON array")
        _LOGGER.warning("Invalid %s payload type %s; ignoring", CONF_COST_TARIFF_PERIODS, type(data).__name__)
        return ()

    periods: list[TariffPeriod] = []
    for idx, item in enumerate(data):
        if not isinstance(item, Mapping):
            if strict:
                raise ValueError(f"Period entry #{idx + 1} must be an object")
            continue
        start_d = _parse_optional_date(item.get("start_date"), strict=strict)
        if start_d is None:
            if strict:
                raise ValueError(f"Period entry #{idx + 1} missing start_date")
            continue
        end_d = _parse_optional_date(item.get("end_date"), strict=strict)
        if end_d is not None and end_d < start_d:
            if strict:
                raise ValueError(f"Period entry #{idx + 1} has end_date before start_date")
            _LOGGER.warning("Ignoring tariff period #%d with end_date < start_date", idx + 1)
            continue

        disc_raw = item.get("discounted_price", item.get("discounted_price_eur_per_kwh"))
        std_raw = item.get("standard_price", item.get("standard_price_eur_per_kwh"))
        thresh_raw = item.get("discount_threshold_kwh", 0)
        base_raw = item.get("monthly_base_fee", item.get("monthly_base_fee_eur"))
        snap_raw = item.get("sommer_snap_discount", item.get("sommer_snap_discount_eur_per_kwh"))

        periods.append(
            TariffPeriod(
                start_date=start_d,
                end_date=end_d,
                label=str(item.get("label") or "").strip(),
                discounted_price_eur_per_kwh=_to_non_negative_decimal(disc_raw),
                standard_price_eur_per_kwh=_to_non_negative_decimal(std_raw),
                discount_threshold_kwh=_to_non_negative_decimal(thresh_raw),
                monthly_base_fee_eur=_to_non_negative_decimal(base_raw),
                sommer_snap_discount_eur_per_kwh=_to_non_negative_decimal(snap_raw),
            )
        )

    periods.sort(key=lambda p: (p.start_date, p.end_date or date.max))
    return tuple(periods)


@dataclass(frozen=True)
class TariffConfig:
    """Normalized tariff parameters for tiered/multi-period grid + solar + base fee billing."""

    enabled: bool = DEFAULT_COST_TRACKING_ENABLED
    discounted_price_eur_per_kwh: Decimal = Decimal("0")
    standard_price_eur_per_kwh: Decimal = Decimal("0")
    discount_threshold_kwh: Decimal = Decimal("0")
    monthly_base_fee_eur: Decimal = Decimal("0")
    solar_price_eur_per_kwh: Decimal = Decimal("0")
    solar_monthly_base_fee_eur: Decimal = Decimal("0")
    include_base_fee_in_stats: bool = DEFAULT_COST_INCLUDE_BASE_FEE_IN_STATS
    start_date: date = field(
        default_factory=lambda: date.fromisoformat(default_cost_start_date())
    )
    sommer_snap_discount_eur_per_kwh: Decimal = Decimal("0")
    solar_start_date: date | None = None
    tariff_periods: tuple[TariffPeriod, ...] = ()
    currency: str = DEFAULT_COST_CURRENCY

    @classmethod
    def from_options(cls, options: Mapping[str, Any] | None) -> TariffConfig:
        """Build a TariffConfig from a ConfigEntry options mapping."""
        opts = options or {}
        return cls(
            enabled=bool(opts.get(CONF_COST_TRACKING_ENABLED, DEFAULT_COST_TRACKING_ENABLED)),
            discounted_price_eur_per_kwh=_to_non_negative_decimal(
                opts.get(CONF_COST_PRICE_DISCOUNTED, DEFAULT_COST_PRICE_DISCOUNTED)
            ),
            standard_price_eur_per_kwh=_to_non_negative_decimal(
                opts.get(CONF_COST_PRICE_STANDARD, DEFAULT_COST_PRICE_STANDARD)
            ),
            discount_threshold_kwh=_to_non_negative_decimal(
                opts.get(CONF_COST_DISCOUNT_THRESHOLD_KWH, DEFAULT_COST_DISCOUNT_THRESHOLD_KWH)
            ),
            monthly_base_fee_eur=_to_non_negative_decimal(
                opts.get(CONF_COST_MONTHLY_BASE_FEE, DEFAULT_COST_MONTHLY_BASE_FEE)
            ),
            solar_price_eur_per_kwh=_to_non_negative_decimal(
                opts.get(CONF_COST_SOLAR_PRICE, DEFAULT_COST_SOLAR_PRICE)
            ),
            solar_monthly_base_fee_eur=_to_non_negative_decimal(
                opts.get(CONF_COST_SOLAR_MONTHLY_BASE_FEE, DEFAULT_COST_SOLAR_MONTHLY_BASE_FEE)
            ),
            include_base_fee_in_stats=bool(
                opts.get(
                    CONF_COST_INCLUDE_BASE_FEE_IN_STATS,
                    DEFAULT_COST_INCLUDE_BASE_FEE_IN_STATS,
                )
            ),
            start_date=_parse_start_date(opts.get(CONF_COST_START_DATE)),
            sommer_snap_discount_eur_per_kwh=_to_non_negative_decimal(
                opts.get(CONF_COST_SOMMER_SNAP_DISCOUNT, DEFAULT_COST_SOMMER_SNAP_DISCOUNT)
            ),
            solar_start_date=_parse_optional_date(
                opts.get(CONF_COST_SOLAR_START_DATE, DEFAULT_COST_SOLAR_START_DATE)
            ),
            tariff_periods=parse_tariff_periods(
                opts.get(CONF_COST_TARIFF_PERIODS, DEFAULT_COST_TARIFF_PERIODS)
            ),
            currency=DEFAULT_COST_CURRENCY,
        )

    def effective_solar_start_date(self) -> date:
        """Return start date for solar contract billing (defaults to grid start_date)."""
        return self.solar_start_date or self.start_date

    def effective_periods(self) -> tuple[TariffPeriod, ...]:
        """Return explicit chronological tariff periods or synthesize a single fallback period."""
        if self.tariff_periods:
            return self.tariff_periods
        return (
            TariffPeriod(
                start_date=self.start_date,
                end_date=None,
                label="",
                discounted_price_eur_per_kwh=self.discounted_price_eur_per_kwh,
                standard_price_eur_per_kwh=self.standard_price_eur_per_kwh,
                discount_threshold_kwh=self.discount_threshold_kwh,
                monthly_base_fee_eur=self.monthly_base_fee_eur,
                sommer_snap_discount_eur_per_kwh=self.sommer_snap_discount_eur_per_kwh,
            ),
        )

    def period_for_date(self, target_date: date) -> TariffPeriod | None:
        """Return active TariffPeriod for target_date, or None before start_date / uncovered."""
        if target_date < self.start_date:
            return None
        for period in reversed(self.effective_periods()):
            if period.covers(target_date):
                return period
        return None

    def active_period_for_display(self, reference_date: date) -> TariffPeriod:
        """Return the period to display for sensors at reference_date."""
        direct = self.period_for_date(reference_date)
        if direct is not None:
            return direct
        periods = self.effective_periods()
        if reference_date < periods[0].start_date:
            return periods[0]
        return periods[-1]

    def next_period_after(self, reference_date: date) -> TariffPeriod | None:
        """Return the next chronological TariffPeriod starting after reference_date."""
        for period in self.effective_periods():
            if period.start_date > reference_date:
                return period
        return None

    def signature(self, has_solar: bool = False) -> str:
        """Return a canonical signature that changes whenever billing parameters change."""
        payload = {
            "enabled": self.enabled,
            "discounted": str(self.discounted_price_eur_per_kwh),
            "standard": str(self.standard_price_eur_per_kwh),
            "threshold": str(self.discount_threshold_kwh),
            "base_fee": str(self.monthly_base_fee_eur),
            "solar_price": str(self.solar_price_eur_per_kwh),
            "solar_base_fee": str(self.solar_monthly_base_fee_eur),
            "has_solar": bool(has_solar),
            "base_in_stats": self.include_base_fee_in_stats,
            "start_date": self.start_date.isoformat(),
            "sommer_snap": str(self.sommer_snap_discount_eur_per_kwh),
            "solar_start_date": (
                self.solar_start_date.isoformat() if self.solar_start_date else None
            ),
            "tariff_periods": [p.signature_dict() for p in self.tariff_periods],
            "currency": self.currency,
        }
        return json.dumps(payload, sort_keys=True)


@dataclass(frozen=True)
class CostSummary:
    """Computed electricity cost summary exposed by coordinator and sensors."""

    daily_cost_eur: float | None
    daily_consumption_date: str | None
    daily_consumption_kwh: float | None
    daily_grid_net_kwh: float | None
    daily_solar_kwh: float | None
    daily_energy_cost_eur: float | None
    daily_grid_energy_cost_eur: float | None
    daily_solar_energy_cost_eur: float | None
    daily_base_fee_eur: float | None
    daily_solar_base_fee_eur: float | None
    daily_total_with_base_fee_eur: float | None
    effective_price_eur_per_kwh: float | None
    current_price_eur_per_kwh: float
    current_tier: str
    discounted_price_eur_per_kwh: float
    standard_price_eur_per_kwh: float
    discount_threshold_kwh: float
    solar_price_eur_per_kwh: float
    solar_monthly_base_fee_eur: float
    ytd_consumption_kwh: float
    ytd_grid_net_kwh: float
    ytd_solar_kwh: float
    remaining_discount_kwh: float | None
    discount_used_percent: float | None
    discounted_kwh_used: float
    standard_kwh_used: float
    energy_cost_ytd_eur: float
    grid_energy_cost_ytd_eur: float
    solar_energy_cost_ytd_eur: float
    base_fee_ytd_eur: float
    grid_base_fee_ytd_eur: float
    solar_base_fee_ytd_eur: float
    total_cost_ytd_eur: float
    solar_savings_ytd_eur: float
    year: int
    monthly_base_fee_eur: float
    current_month_kwh: float
    current_month_grid_net_kwh: float
    current_month_solar_kwh: float
    current_month_energy_cost_eur: float
    current_month_solar_cost_eur: float
    current_month_total_with_base_fee_eur: float
    last_30d_kwh: float
    last_30d_grid_net_kwh: float
    last_30d_solar_kwh: float
    last_30d_energy_cost_eur: float
    projected_monthly_kwh: float
    projected_energy_cost_eur: float
    monthly_cost_estimate_eur: float
    cost_statistic_id: str
    solar_cost_statistic_id: str | None = None
    current_tariff_label: str = ""
    sommer_snap_active: bool = False
    sommer_snap_discount_eur_per_kwh: float = 0.0
    next_tariff_change_date: str | None = None
    next_tariff_label: str | None = None
    next_tariff_price_eur_per_kwh: float | None = None
    cost_start_date: str | None = None
    solar_start_date: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize summary to a plain dict for coordinator snapshots."""
        return asdict(self)


def _hours_in_local_month(year: int, month: int, tz: tzinfo) -> int:
    """Return exact DST-aware hour count for a local calendar month."""
    start_local = datetime(year, month, 1, 0, 0, tzinfo=tz)
    next_year = year + 1 if month == 12 else year
    next_month = 1 if month == 12 else month + 1
    end_local = datetime(next_year, next_month, 1, 0, 0, tzinfo=tz)
    seconds = (end_local.astimezone(timezone.utc) - start_local.astimezone(timezone.utc)).total_seconds()
    return max(1, round(seconds / 3600))


def _is_sommer_snap_hour(local_dt: datetime, snap_discount: Decimal) -> bool:
    """Return True during Wiener Netze Sommer-SNAP hours (Apr 1 - Sep 30, 10:00 - 16:00 local)."""
    return snap_discount > 0 and 4 <= local_dt.month <= 9 and 10 <= local_dt.hour < 16


def _split_energy_cost(
    kwh: Decimal,
    ytd_kwh_before: Decimal,
    tariff: TariffConfig | TariffPeriod,
    local_dt: datetime | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """Split a grid energy delta across discounted and standard annual tariff tiers."""
    if kwh <= 0:
        return Decimal("0"), Decimal("0"), Decimal("0")

    snap_discount = (
        tariff.sommer_snap_discount_eur_per_kwh
        if (local_dt is not None and _is_sommer_snap_hour(local_dt, tariff.sommer_snap_discount_eur_per_kwh))
        else Decimal("0")
    )

    if tariff.discount_threshold_kwh > 0:
        remaining = max(Decimal("0"), tariff.discount_threshold_kwh - ytd_kwh_before)
        disc_kwh = min(kwh, remaining)
        std_kwh = kwh - disc_kwh
        disc_price = max(Decimal("0"), tariff.discounted_price_eur_per_kwh - snap_discount)
        std_price = max(Decimal("0"), tariff.standard_price_eur_per_kwh - snap_discount)
        cost = disc_kwh * disc_price + std_kwh * std_price
        return cost, disc_kwh, std_kwh

    base_unit = (
        tariff.standard_price_eur_per_kwh
        if tariff.standard_price_eur_per_kwh > 0
        else tariff.discounted_price_eur_per_kwh
    )
    unit_price = max(Decimal("0"), base_unit - snap_discount)
    return kwh * unit_price, Decimal("0"), kwh


def _calculate_ytd_base_fee(
    year: int,
    billing_start: date,
    reference_date: date | None,
    monthly_base_fee: Decimal,
) -> Decimal:
    """Calculate YTD base fee prorated by calendar month coverage up to reference_date."""
    if monthly_base_fee <= 0 or reference_date is None or reference_date < date(year, 1, 1):
        return Decimal("0")
    effective_start = max(date(year, 1, 1), billing_start)
    effective_end = min(date(year, 12, 31), reference_date)
    if effective_end < effective_start:
        return Decimal("0")

    total = Decimal("0")
    for month in range(effective_start.month, effective_end.month + 1):
        days_in_month = calendar.monthrange(year, month)[1]
        m_start = date(year, month, 1)
        m_end = date(year, month, days_in_month)
        cov_days = (min(m_end, effective_end) - max(m_start, effective_start)).days + 1
        total += monthly_base_fee * Decimal(cov_days) / Decimal(days_in_month)
    return total


def _calculate_ytd_grid_base_fee(
    year: int,
    tariff: TariffConfig,
    reference_date: date | None,
) -> Decimal:
    """Calculate YTD grid base fee across chronological TariffPeriod entries."""
    if reference_date is None or reference_date < date(year, 1, 1):
        return Decimal("0")
    effective_start = max(date(year, 1, 1), tariff.start_date)
    effective_end = min(date(year, 12, 31), reference_date)
    if effective_end < effective_start:
        return Decimal("0")

    total = Decimal("0")
    cur = effective_start
    while cur <= effective_end:
        period = tariff.period_for_date(cur)
        if period is not None and period.monthly_base_fee_eur > 0:
            days_in_month = calendar.monthrange(cur.year, cur.month)[1]
            total += period.monthly_base_fee_eur / Decimal(days_in_month)
        cur += timedelta(days=1)
    return total


def _resolve_daily_summary(
    by_day: Mapping[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]],
    latest_billed_date: date | None,
    target_daily_date: str | None,
    tariff: TariffConfig,
    has_solar: bool,
) -> dict[str, Any]:
    """Compute daily cost fields matching the target daily consumption date."""
    chosen_date: date | None = None
    if target_daily_date:
        try:
            chosen_date = date.fromisoformat(target_daily_date)
        except ValueError:
            chosen_date = None
    if chosen_date is None or chosen_date not in by_day:
        chosen_date = latest_billed_date

    if chosen_date is None or chosen_date not in by_day:
        return {
            "daily_cost_eur": None,
            "daily_consumption_date": target_daily_date,
            "daily_consumption_kwh": None,
            "daily_grid_net_kwh": None,
            "daily_solar_kwh": None,
            "daily_energy_cost_eur": None,
            "daily_grid_energy_cost_eur": None,
            "daily_solar_energy_cost_eur": None,
            "daily_base_fee_eur": None,
            "daily_solar_base_fee_eur": None,
            "daily_total_with_base_fee_eur": None,
            "effective_price_eur_per_kwh": None,
        }

    daily_total_kwh, daily_grid_kwh, daily_solar_kwh, daily_grid_cost, daily_solar_cost = by_day[chosen_date]
    daily_energy_cost = daily_grid_cost + daily_solar_cost
    days_in_month = calendar.monthrange(chosen_date.year, chosen_date.month)[1]
    grid_period = tariff.period_for_date(chosen_date)
    daily_grid_base = (
        grid_period.monthly_base_fee_eur / Decimal(days_in_month)
        if grid_period is not None
        else Decimal("0")
    )
    solar_active = has_solar and chosen_date >= tariff.effective_solar_start_date()
    daily_solar_base = (
        tariff.solar_monthly_base_fee_eur / Decimal(days_in_month)
        if solar_active
        else Decimal("0")
    )
    daily_base_fee = daily_grid_base + daily_solar_base
    daily_total = daily_energy_cost + daily_base_fee
    daily_stat_cost = daily_total if tariff.include_base_fee_in_stats else daily_energy_cost
    effective_price = (
        round(float(daily_energy_cost / daily_total_kwh), 4) if daily_total_kwh > 0 else None
    )
    return {
        "daily_cost_eur": round(float(daily_stat_cost), 4),
        "daily_consumption_date": chosen_date.isoformat(),
        "daily_consumption_kwh": round(float(daily_total_kwh), 3),
        "daily_grid_net_kwh": round(float(daily_grid_kwh), 3),
        "daily_solar_kwh": round(float(daily_solar_kwh), 3),
        "daily_energy_cost_eur": round(float(daily_energy_cost), 4),
        "daily_grid_energy_cost_eur": round(float(daily_grid_cost), 4),
        "daily_solar_energy_cost_eur": round(float(daily_solar_cost), 4),
        "daily_base_fee_eur": round(float(daily_base_fee), 4),
        "daily_solar_base_fee_eur": round(float(daily_solar_base), 4),
        "daily_total_with_base_fee_eur": round(float(daily_total), 4),
        "effective_price_eur_per_kwh": effective_price,
    }


def _resolve_projection_summary(
    by_day: Mapping[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]],
    by_month: Mapping[tuple[int, int], tuple[Decimal, Decimal, Decimal, Decimal, Decimal]],
    first_billed_date: date | None,
    latest_billed_date: date | None,
    ytd_grid_kwh: Decimal,
    tariff: TariffConfig,
    now_local: datetime,
    has_solar: bool,
    active_period: TariffPeriod,
) -> dict[str, float]:
    """Compute current-month totals, trailing 30-day totals, and monthly estimate."""
    cm_total_kwh, cm_grid_kwh, cm_solar_kwh, cm_grid_cost, cm_solar_cost = by_month.get(
        (now_local.year, now_local.month),
        (Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")),
    )
    cm_energy_cost = cm_grid_cost + cm_solar_cost

    days_in_cm = calendar.monthrange(now_local.year, now_local.month)[1]
    cm_month_start = date(now_local.year, now_local.month, 1)
    cm_month_end = date(now_local.year, now_local.month, days_in_cm)
    cm_grid_base = _calculate_ytd_grid_base_fee(now_local.year, tariff, cm_month_end) - _calculate_ytd_grid_base_fee(
        now_local.year, tariff, cm_month_start - timedelta(days=1)
    )
    solar_start = tariff.effective_solar_start_date()
    cm_solar_base = (
        _calculate_ytd_base_fee(
            now_local.year, solar_start, cm_month_end, tariff.solar_monthly_base_fee_eur
        )
        - _calculate_ytd_base_fee(
            now_local.year,
            solar_start,
            cm_month_start - timedelta(days=1),
            tariff.solar_monthly_base_fee_eur,
        )
        if has_solar
        else Decimal("0")
    )
    cm_total = cm_energy_cost + cm_grid_base + cm_solar_base

    last_30d_total_kwh = Decimal("0")
    last_30d_grid_kwh = Decimal("0")
    last_30d_solar_kwh = Decimal("0")
    last_30d_energy_cost = Decimal("0")
    projected_total_kwh = Decimal("0")
    projected_energy_cost = Decimal("0")

    if latest_billed_date is not None and first_billed_date is not None:
        window_start = max(first_billed_date, latest_billed_date - timedelta(days=29))
        for day_key, (d_tot, d_grid, d_sol, d_g_cost, d_s_cost) in by_day.items():
            if window_start <= day_key <= latest_billed_date:
                last_30d_total_kwh += d_tot
                last_30d_grid_kwh += d_grid
                last_30d_solar_kwh += d_sol
                last_30d_energy_cost += d_g_cost + d_s_cost
        span_days = max(1, (latest_billed_date - window_start).days + 1)
        avg_daily_total = last_30d_total_kwh / Decimal(span_days)
        avg_daily_grid = last_30d_grid_kwh / Decimal(span_days)
        avg_daily_solar = last_30d_solar_kwh / Decimal(span_days)
        projected_total_kwh = avg_daily_total * Decimal("30.4375")
        projected_grid_kwh = avg_daily_grid * Decimal("30.4375")
        projected_solar_kwh = avg_daily_solar * Decimal("30.4375")
        projected_grid_cost, _, _ = _split_energy_cost(
            projected_grid_kwh, ytd_grid_kwh, active_period
        )
        projected_solar_cost = projected_solar_kwh * tariff.solar_price_eur_per_kwh
        projected_energy_cost = projected_grid_cost + projected_solar_cost

    monthly_base_total = active_period.monthly_base_fee_eur + (
        tariff.solar_monthly_base_fee_eur if has_solar else Decimal("0")
    )
    monthly_estimate = projected_energy_cost + monthly_base_total
    return {
        "current_month_kwh": round(float(cm_total_kwh), 3),
        "current_month_grid_net_kwh": round(float(cm_grid_kwh), 3),
        "current_month_solar_kwh": round(float(cm_solar_kwh), 3),
        "current_month_energy_cost_eur": round(float(cm_energy_cost), 2),
        "current_month_solar_cost_eur": round(float(cm_solar_cost), 2),
        "current_month_total_with_base_fee_eur": round(float(cm_total), 2),
        "last_30d_kwh": round(float(last_30d_total_kwh), 3),
        "last_30d_grid_net_kwh": round(float(last_30d_grid_kwh), 3),
        "last_30d_solar_kwh": round(float(last_30d_solar_kwh), 3),
        "last_30d_energy_cost_eur": round(float(last_30d_energy_cost), 2),
        "projected_monthly_kwh": round(float(projected_total_kwh), 2),
        "projected_energy_cost_eur": round(float(projected_energy_cost), 2),
        "monthly_cost_estimate_eur": round(float(monthly_estimate), 2),
    }


def _resolve_tier_state(
    ytd_grid_kwh: Decimal,
    period: TariffConfig | TariffPeriod,
    now_local: datetime | None = None,
) -> tuple[Decimal, str, Decimal | None, Decimal | None, bool]:
    """Return (current_price, current_tier, remaining_discount_kwh, discount_used_pct, snap_active)."""
    snap_discount = (
        period.sommer_snap_discount_eur_per_kwh
        if (now_local is not None and _is_sommer_snap_hour(now_local, period.sommer_snap_discount_eur_per_kwh))
        else Decimal("0")
    )
    snap_active = snap_discount > 0

    if period.discount_threshold_kwh > 0:
        remaining = max(Decimal("0"), period.discount_threshold_kwh - ytd_grid_kwh)
        in_discount = remaining > 0
        base_price = (
            period.discounted_price_eur_per_kwh
            if in_discount
            else period.standard_price_eur_per_kwh
        )
        price = max(Decimal("0"), base_price - snap_discount)
        tier = "discounted" if in_discount else "standard"
        used_pct = min(
            Decimal("100"),
            (ytd_grid_kwh / period.discount_threshold_kwh) * Decimal("100"),
        )
        return price, tier, remaining, used_pct, snap_active

    base_unit = (
        period.standard_price_eur_per_kwh
        if period.standard_price_eur_per_kwh > 0
        else period.discounted_price_eur_per_kwh
    )
    price = max(Decimal("0"), base_unit - snap_discount)
    return price, "standard", None, None, snap_active


def calculate_hourly_costs_and_summary(
    hourly_usage_utc: Mapping[datetime, Decimal],
    tariff: TariffConfig,
    tz: tzinfo,
    now_local: datetime,
    cost_statistic_id: str,
    target_daily_date: str | None = None,
    hourly_solar_usage_utc: Mapping[datetime, Decimal] | None = None,
    solar_cost_statistic_id: str | None = None,
) -> tuple[list[tuple[datetime, Decimal, Decimal]], CostSummary]:
    """Calculate hourly grid cost statistic series and combined CostSummary."""
    hourly_points, _, summary = calculate_hourly_costs_breakdown_and_summary(
        hourly_usage_utc=hourly_usage_utc,
        tariff=tariff,
        tz=tz,
        now_local=now_local,
        cost_statistic_id=cost_statistic_id,
        target_daily_date=target_daily_date,
        hourly_solar_usage_utc=hourly_solar_usage_utc,
        solar_cost_statistic_id=solar_cost_statistic_id,
    )
    return hourly_points, summary


def calculate_hourly_costs_breakdown_and_summary(
    hourly_usage_utc: Mapping[datetime, Decimal],
    tariff: TariffConfig,
    tz: tzinfo,
    now_local: datetime,
    cost_statistic_id: str,
    target_daily_date: str | None = None,
    hourly_solar_usage_utc: Mapping[datetime, Decimal] | None = None,
    solar_cost_statistic_id: str | None = None,
) -> tuple[
    list[tuple[datetime, Decimal, Decimal]],
    list[tuple[datetime, Decimal, Decimal]],
    CostSummary,
]:
    """Calculate hourly grid & solar cost statistic series and combined CostSummary."""
    has_solar = hourly_solar_usage_utc is not None and (
        bool(hourly_solar_usage_utc)
        or tariff.solar_price_eur_per_kwh > 0
        or tariff.solar_monthly_base_fee_eur > 0
    )
    solar_map = hourly_solar_usage_utc or {}
    solar_start = tariff.effective_solar_start_date()

    ytd_total_by_year: dict[int, Decimal] = {}
    ytd_grid_by_year: dict[int, Decimal] = {}
    ytd_solar_by_year: dict[int, Decimal] = {}
    disc_kwh_by_year: dict[int, Decimal] = {}
    std_kwh_by_year: dict[int, Decimal] = {}
    grid_cost_by_year: dict[int, Decimal] = {}
    solar_cost_by_year: dict[int, Decimal] = {}
    overlap_solar_cost_by_year: dict[int, Decimal] = {}
    hypothetical_total_cost_by_year: dict[int, Decimal] = {}
    hypothetical_ytd_by_year: dict[int, Decimal] = {}

    by_day: dict[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = {}
    by_month: dict[tuple[int, int], tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = {}
    month_hours_cache: dict[tuple[int, int], int] = {}

    grid_hourly_points: list[tuple[datetime, Decimal, Decimal]] = []
    solar_hourly_points: list[tuple[datetime, Decimal, Decimal]] = []
    cumulative_grid_cost = Decimal("0")
    cumulative_solar_cost = Decimal("0")
    first_billed_date: date | None = None
    latest_billed_date: date | None = None
    latest_grid_date_in_active_year: date | None = None
    latest_solar_date_in_active_year: date | None = None
    active_year = now_local.year

    all_ts = sorted(set(hourly_usage_utc.keys()) | set(solar_map.keys()))
    for utc_ts in all_ts:
        raw_total_kwh = hourly_usage_utc.get(utc_ts, Decimal("0"))
        total_kwh = max(Decimal("0"), raw_total_kwh)
        raw_solar_kwh = max(Decimal("0"), solar_map.get(utc_ts, Decimal("0")))
        solar_kwh = min(total_kwh, raw_solar_kwh) if utc_ts in hourly_usage_utc else raw_solar_kwh
        grid_kwh = max(Decimal("0"), total_kwh - solar_kwh)

        local_dt = utc_ts.astimezone(tz)
        yr = local_dt.year
        local_date = local_dt.date()
        ym_key = (yr, local_dt.month)

        grid_period = tariff.period_for_date(local_date)
        solar_billed = has_solar and local_date >= solar_start
        if grid_period is None and not solar_billed:
            continue

        grid_energy_cost = Decimal("0")
        billed_grid_hr = Decimal("0")
        if grid_period is not None:
            billed_grid_hr = grid_kwh
            ytd_grid_before = ytd_grid_by_year.get(yr, Decimal("0"))
            grid_energy_cost, disc_part, std_part = _split_energy_cost(
                grid_kwh, ytd_grid_before, grid_period, local_dt
            )
            ytd_grid_by_year[yr] = ytd_grid_before + grid_kwh
            disc_kwh_by_year[yr] = disc_kwh_by_year.get(yr, Decimal("0")) + disc_part
            std_kwh_by_year[yr] = std_kwh_by_year.get(yr, Decimal("0")) + std_part
            grid_cost_by_year[yr] = grid_cost_by_year.get(yr, Decimal("0")) + grid_energy_cost

            hyp_input_kwh = grid_kwh + solar_kwh if solar_billed else total_kwh
            hyp_before = hypothetical_ytd_by_year.get(yr, Decimal("0"))
            hyp_cost, _, _ = _split_energy_cost(hyp_input_kwh, hyp_before, grid_period, local_dt)
            hypothetical_ytd_by_year[yr] = hyp_before + hyp_input_kwh
            hypothetical_total_cost_by_year[yr] = (
                hypothetical_total_cost_by_year.get(yr, Decimal("0")) + hyp_cost
            )

            hour_grid_base = Decimal("0")
            if tariff.include_base_fee_in_stats and grid_period.monthly_base_fee_eur > 0:
                hours_in_month = month_hours_cache.get(ym_key)
                if hours_in_month is None:
                    hours_in_month = _hours_in_local_month(yr, local_dt.month, tz)
                    month_hours_cache[ym_key] = hours_in_month
                hour_grid_base = grid_period.monthly_base_fee_eur / Decimal(hours_in_month)

            hour_grid_total = grid_energy_cost + hour_grid_base
            cumulative_grid_cost += hour_grid_total
            grid_hourly_points.append((utc_ts, hour_grid_total, cumulative_grid_cost))

            if yr == active_year:
                latest_grid_date_in_active_year = local_date

        solar_energy_cost = Decimal("0")
        billed_solar_hr = Decimal("0")
        if solar_billed:
            billed_solar_hr = solar_kwh
            solar_energy_cost = solar_kwh * tariff.solar_price_eur_per_kwh
            ytd_solar_by_year[yr] = ytd_solar_by_year.get(yr, Decimal("0")) + solar_kwh
            solar_cost_by_year[yr] = solar_cost_by_year.get(yr, Decimal("0")) + solar_energy_cost
            if grid_period is not None:
                overlap_solar_cost_by_year[yr] = (
                    overlap_solar_cost_by_year.get(yr, Decimal("0")) + solar_energy_cost
                )

            hour_solar_base = Decimal("0")
            if tariff.include_base_fee_in_stats and tariff.solar_monthly_base_fee_eur > 0:
                hours_in_month = month_hours_cache.get(ym_key)
                if hours_in_month is None:
                    hours_in_month = _hours_in_local_month(yr, local_dt.month, tz)
                    month_hours_cache[ym_key] = hours_in_month
                hour_solar_base = tariff.solar_monthly_base_fee_eur / Decimal(hours_in_month)

            hour_solar_total = solar_energy_cost + hour_solar_base
            cumulative_solar_cost += hour_solar_total
            solar_hourly_points.append((utc_ts, hour_solar_total, cumulative_solar_cost))

            if yr == active_year:
                latest_solar_date_in_active_year = local_date

        billed_total_hr = billed_grid_hr + billed_solar_hr
        ytd_total_by_year[yr] = ytd_total_by_year.get(yr, Decimal("0")) + billed_total_hr

        if first_billed_date is None and grid_period is not None:
            first_billed_date = local_date
        if grid_period is not None or solar_billed:
            latest_billed_date = local_date

        p_tot, p_grid, p_sol, p_g_cost, p_s_cost = by_day.get(
            local_date, (Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"))
        )
        by_day[local_date] = (
            p_tot + billed_total_hr,
            p_grid + billed_grid_hr,
            p_sol + billed_solar_hr,
            p_g_cost + grid_energy_cost,
            p_s_cost + solar_energy_cost,
        )

        m_tot, m_grid, m_sol, m_g_cost, m_s_cost = by_month.get(
            ym_key, (Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"))
        )
        by_month[ym_key] = (
            m_tot + billed_total_hr,
            m_grid + billed_grid_hr,
            m_sol + billed_solar_hr,
            m_g_cost + grid_energy_cost,
            m_s_cost + solar_energy_cost,
        )

    if first_billed_date is None and by_day:
        first_billed_date = min(by_day.keys())

    ytd_total_kwh = ytd_total_by_year.get(active_year, Decimal("0"))
    ytd_grid_kwh = ytd_grid_by_year.get(active_year, Decimal("0"))
    ytd_solar_kwh = ytd_solar_by_year.get(active_year, Decimal("0"))
    disc_used = disc_kwh_by_year.get(active_year, Decimal("0"))
    std_used = std_kwh_by_year.get(active_year, Decimal("0"))
    grid_energy_cost_ytd = grid_cost_by_year.get(active_year, Decimal("0"))
    solar_energy_cost_ytd = solar_cost_by_year.get(active_year, Decimal("0"))
    energy_cost_ytd = grid_energy_cost_ytd + solar_energy_cost_ytd

    grid_base_fee_ytd = _calculate_ytd_grid_base_fee(
        active_year,
        tariff,
        latest_grid_date_in_active_year,
    )
    solar_base_fee_ytd = (
        _calculate_ytd_base_fee(
            active_year,
            solar_start,
            latest_solar_date_in_active_year,
            tariff.solar_monthly_base_fee_eur,
        )
        if has_solar
        else Decimal("0")
    )
    base_fee_ytd = grid_base_fee_ytd + solar_base_fee_ytd
    total_cost_ytd = energy_cost_ytd + base_fee_ytd

    if has_solar:
        overlap_start = max(tariff.start_date, solar_start)
        solar_base_overlap = _calculate_ytd_base_fee(
            active_year,
            overlap_start,
            latest_grid_date_in_active_year,
            tariff.solar_monthly_base_fee_eur,
        )
        hyp_grid_overlap = hypothetical_total_cost_by_year.get(active_year, Decimal("0"))
        actual_overlap = (
            grid_energy_cost_ytd
            + overlap_solar_cost_by_year.get(active_year, Decimal("0"))
            + solar_base_overlap
        )
        solar_savings_ytd = hyp_grid_overlap - actual_overlap
    else:
        solar_savings_ytd = Decimal("0")

    active_period = tariff.active_period_for_display(now_local.date())
    next_period = tariff.next_period_after(now_local.date())
    next_period_price: float | None = None
    if next_period is not None:
        raw_next_price = (
            next_period.discounted_price_eur_per_kwh
            if next_period.discount_threshold_kwh > 0
            else (
                next_period.standard_price_eur_per_kwh
                if next_period.standard_price_eur_per_kwh > 0
                else next_period.discounted_price_eur_per_kwh
            )
        )
        next_period_price = round(float(raw_next_price), 4)

    current_price, current_tier, remaining_discount, discount_used_pct, snap_active = (
        _resolve_tier_state(ytd_grid_kwh, active_period, now_local)
    )
    daily_fields = _resolve_daily_summary(
        by_day, latest_billed_date, target_daily_date, tariff, has_solar=has_solar
    )
    proj_fields = _resolve_projection_summary(
        by_day,
        by_month,
        first_billed_date,
        latest_billed_date,
        ytd_grid_kwh,
        tariff,
        now_local,
        has_solar=has_solar,
        active_period=active_period,
    )

    summary = CostSummary(
        **daily_fields,
        current_price_eur_per_kwh=round(float(current_price), 4),
        current_tier=current_tier,
        discounted_price_eur_per_kwh=round(float(active_period.discounted_price_eur_per_kwh), 4),
        standard_price_eur_per_kwh=round(float(active_period.standard_price_eur_per_kwh), 4),
        discount_threshold_kwh=round(float(active_period.discount_threshold_kwh), 3),
        solar_price_eur_per_kwh=round(float(tariff.solar_price_eur_per_kwh), 4),
        solar_monthly_base_fee_eur=round(
            float(tariff.solar_monthly_base_fee_eur if has_solar else Decimal("0")), 2
        ),
        ytd_consumption_kwh=round(float(ytd_total_kwh), 3),
        ytd_grid_net_kwh=round(float(ytd_grid_kwh), 3),
        ytd_solar_kwh=round(float(ytd_solar_kwh), 3),
        remaining_discount_kwh=(
            round(float(remaining_discount), 3) if remaining_discount is not None else None
        ),
        discount_used_percent=(
            round(float(discount_used_pct), 1) if discount_used_pct is not None else None
        ),
        discounted_kwh_used=round(float(disc_used), 3),
        standard_kwh_used=round(float(std_used), 3),
        energy_cost_ytd_eur=round(float(energy_cost_ytd), 2),
        grid_energy_cost_ytd_eur=round(float(grid_energy_cost_ytd), 2),
        solar_energy_cost_ytd_eur=round(float(solar_energy_cost_ytd), 2),
        base_fee_ytd_eur=round(float(base_fee_ytd), 2),
        grid_base_fee_ytd_eur=round(float(grid_base_fee_ytd), 2),
        solar_base_fee_ytd_eur=round(float(solar_base_fee_ytd), 2),
        total_cost_ytd_eur=round(float(total_cost_ytd), 2),
        solar_savings_ytd_eur=round(float(solar_savings_ytd), 2),
        year=active_year,
        monthly_base_fee_eur=round(float(active_period.monthly_base_fee_eur), 2),
        **proj_fields,
        cost_statistic_id=cost_statistic_id,
        solar_cost_statistic_id=solar_cost_statistic_id if has_solar else None,
        current_tariff_label=active_period.label,
        sommer_snap_active=snap_active,
        sommer_snap_discount_eur_per_kwh=round(
            float(active_period.sommer_snap_discount_eur_per_kwh), 4
        ),
        next_tariff_change_date=(
            next_period.start_date.isoformat() if next_period is not None else None
        ),
        next_tariff_label=next_period.label if next_period is not None else None,
        next_tariff_price_eur_per_kwh=next_period_price,
        cost_start_date=tariff.start_date.isoformat(),
        solar_start_date=solar_start.isoformat() if has_solar else None,
    )
    return grid_hourly_points, solar_hourly_points, summary


def _parse_stat_start(raw: Any) -> datetime | None:
    """Normalize statistics row 'start' field into a UTC top-of-hour datetime."""
    parsed: datetime | None
    if isinstance(raw, (int, float)):
        parsed = dt_util.utc_from_timestamp(raw)
    elif isinstance(raw, datetime):
        parsed = raw if raw.tzinfo is not None else dt_util.as_utc(raw)
    elif isinstance(raw, str):
        parsed = dt_util.parse_datetime(raw)
        if parsed is not None and parsed.tzinfo is None:
            parsed = dt_util.as_utc(parsed)
    else:
        parsed = None

    if parsed is None:
        return None
    return parsed.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def _extract_hourly_usage_from_rows(rows: list[dict[str, Any]]) -> dict[datetime, Decimal]:
    """Convert recorder StatisticsRow sequence into {utc_hour: kwh} mapping."""
    usage: dict[datetime, Decimal] = {}
    prev_sum: Decimal | None = None
    for row in rows:
        ts_utc = _parse_stat_start(row.get("start"))
        if ts_utc is None:
            continue
        raw_state = row.get("state")
        raw_sum = row.get("sum")
        if raw_state is not None:
            kwh = max(Decimal("0"), Decimal(str(raw_state)))
        elif raw_sum is not None and prev_sum is not None:
            kwh = max(Decimal("0"), Decimal(str(raw_sum)) - prev_sum)
        else:
            kwh = Decimal("0")
        if raw_sum is not None:
            prev_sum = Decimal(str(raw_sum))
        usage[ts_utc] = kwh
    return usage


def _overlay_recent_usage(
    hourly_usage: dict[datetime, Decimal],
    recent_hourly_usage: Mapping[datetime, Decimal] | None,
) -> None:
    """Overlay newly imported hourly usage before recorder async queue flushes to DB."""
    if not recent_hourly_usage:
        return
    for raw_ts, raw_kwh in recent_hourly_usage.items():
        utc_ts = _parse_stat_start(raw_ts)
        if utc_ts is not None:
            hourly_usage[utc_ts] = max(Decimal("0"), raw_kwh)


def _cost_statistics_metadata(
    zaehlpunkt: str,
    cost_stat_id: str,
    currency: str,
    label: str = "Cost",
) -> StatisticMetaData:
    """Build StatisticMetaData for an external WNSM electricity cost statistic."""
    return StatisticMetaData(
        source=DOMAIN,
        statistic_id=cost_stat_id,
        name=f"{zaehlpunkt} {label}",
        unit_of_measurement=currency,
        mean_type=StatisticMeanType.NONE,
        unit_class=None,
        has_sum=True,
    )


def _prepend_zero_rows_for_existing(
    points: list[tuple[datetime, Decimal, Decimal]],
    existing_rows: list[dict[str, Any]],
) -> list[tuple[datetime, Decimal, Decimal]]:
    """Zero existing pre-start statistics rows so cumulative sums stay monotonic."""
    if not points or not existing_rows:
        return points
    first_point_ts = points[0][0]
    zero_ts = sorted(
        {
            ts
            for row in existing_rows
            if (ts := _parse_stat_start(row.get("start"))) is not None and ts < first_point_ts
        }
    )
    if not zero_ts:
        return points
    return [(ts, Decimal("0"), Decimal("0")) for ts in zero_ts] + points


def _points_changed_since(
    points: list[tuple[datetime, Decimal, Decimal]],
    existing_rows: list[dict[str, Any]],
    lookback_cutoff: datetime,
) -> list[tuple[datetime, Decimal, Decimal]]:
    """Return subset of points to write (rolling lookback if changed, or new rows only)."""
    existing_by_ts: dict[datetime, tuple[Decimal, Decimal]] = {}
    for row in existing_rows:
        ts = _parse_stat_start(row.get("start"))
        if ts is None:
            continue
        st = Decimal(str(row.get("state") or 0))
        sm = Decimal(str(row.get("sum") or 0))
        existing_by_ts[ts] = (st, sm)

    if not existing_by_ts:
        return points

    max_existing_ts = max(existing_by_ts.keys())
    dirty = False
    for ts, hour_cost, cum_cost in points:
        if ts < lookback_cutoff:
            continue
        if ts > max_existing_ts or ts not in existing_by_ts:
            dirty = True
            break
        prev_st, prev_sm = existing_by_ts[ts]
        if abs(prev_st - hour_cost) > Decimal("0.00005") or abs(prev_sm - cum_cost) > Decimal("0.0001"):
            dirty = True
            break

    if not dirty:
        return []
    return [pt for pt in points if pt[0] >= lookback_cutoff or pt[0] > max_existing_ts]


async def async_sync_cost_statistics(
    hass: HomeAssistant,
    zaehlpunkt: str,
    tariff: TariffConfig,
    recent_hourly_usage: Mapping[datetime, Decimal] | None = None,
    target_daily_date: str | None = None,
    cost_store: Store | None = None,
    hourly_solar_usage: Mapping[datetime, Decimal] | None = None,
) -> CostSummary | None:
    """Backfill or incrementally update external EUR statistics and compute CostSummary."""
    if not tariff.enabled:
        return None

    tz = dt_util.get_default_time_zone() or timezone.utc
    now_local = dt_util.now().astimezone(tz)
    energy_stat_id = f"{DOMAIN}:{zaehlpunkt.lower()}"
    solar_stat_id = f"{DOMAIN}:{zaehlpunkt.lower()}_solar"
    cost_stat_id = f"{DOMAIN}:{zaehlpunkt.lower()}_cost"
    solar_cost_stat_id = f"{DOMAIN}:{zaehlpunkt.lower()}_solar_cost"

    solar_start = tariff.effective_solar_start_date()
    query_year = min(tariff.start_date.year, solar_start.year, now_local.year)
    query_start_local = datetime(query_year, 1, 1, 0, 0, tzinfo=tz)
    query_start_utc = query_start_local.astimezone(timezone.utc) - timedelta(hours=1)

    stat_ids_to_query = {energy_stat_id, cost_stat_id}
    if hourly_solar_usage is None:
        stat_ids_to_query.add(solar_stat_id)
    if tariff.solar_price_eur_per_kwh > 0 or tariff.solar_monthly_base_fee_eur > 0:
        stat_ids_to_query.add(solar_cost_stat_id)

    recorder = get_instance(hass)
    stats_by_id = await recorder.async_add_executor_job(
        statistics_during_period,
        hass,
        query_start_utc,
        None,
        stat_ids_to_query,
        "hour",
        None,
        {"state", "sum"},
    )
    hourly_usage = _extract_hourly_usage_from_rows(stats_by_id.get(energy_stat_id, []))
    _overlay_recent_usage(hourly_usage, recent_hourly_usage)

    resolved_solar: dict[datetime, Decimal] | None
    if hourly_solar_usage is not None:
        resolved_solar = dict(hourly_solar_usage)
    else:
        solar_rows = stats_by_id.get(solar_stat_id, [])
        resolved_solar = _extract_hourly_usage_from_rows(solar_rows) if solar_rows else None

    has_solar = resolved_solar is not None

    grid_points, solar_points, summary = calculate_hourly_costs_breakdown_and_summary(
        hourly_usage_utc=hourly_usage,
        tariff=tariff,
        tz=tz,
        now_local=now_local,
        cost_statistic_id=cost_stat_id,
        target_daily_date=target_daily_date,
        hourly_solar_usage_utc=resolved_solar,
        solar_cost_statistic_id=solar_cost_stat_id if has_solar else None,
    )
    if not grid_points and not solar_points:
        return summary

    store = cost_store or Store(hass, COST_STATE_STORAGE_VERSION, COST_STATE_STORAGE_KEY)
    store_data: dict[str, Any] = dict((await store.async_load()) or {})
    saved_entry = store_data.get(zaehlpunkt) or {}
    current_sig = tariff.signature(has_solar=has_solar)
    signature_matches = saved_entry.get("signature") == current_sig

    written = False
    existing_cost_rows = stats_by_id.get(cost_stat_id, [])
    if grid_points:
        grid_points_sync = _prepend_zero_rows_for_existing(grid_points, existing_cost_rows)
        last_cost = await recorder.async_add_executor_job(
            get_last_statistics,
            hass,
            1,
            cost_stat_id,
            True,
            {"sum", "state"},
        )
        last_cost_rows = last_cost.get(cost_stat_id) or []
        db_last_cost_ts = (
            _parse_stat_start(last_cost_rows[0].get("start")) if last_cost_rows else None
        )

        if signature_matches and db_last_cost_ts is not None:
            if existing_cost_rows:
                lookback_cutoff = db_last_cost_ts - timedelta(days=COST_ROLLING_LOOKBACK_DAYS)
                points_to_write = _points_changed_since(
                    grid_points_sync, existing_cost_rows, lookback_cutoff
                )
            else:
                points_to_write = [pt for pt in grid_points_sync if pt[0] > db_last_cost_ts]
        else:
            points_to_write = grid_points_sync

        if points_to_write:
            metadata = _cost_statistics_metadata(
                zaehlpunkt, cost_stat_id, tariff.currency, label="Cost"
            )
            payload = [
                StatisticData(
                    start=ts,
                    sum=float(round(cum_cost, 6)),
                    state=float(round(hour_cost, 6)),
                )
                for ts, hour_cost, cum_cost in points_to_write
            ]
            _LOGGER.debug(
                "Syncing %d cost statistics rows for %s (%s -> %s)",
                len(payload),
                cost_stat_id,
                points_to_write[0][0].isoformat(),
                points_to_write[-1][0].isoformat(),
            )
            async_add_external_statistics(hass, metadata, payload)
            written = True

    if has_solar and solar_points and (
        tariff.solar_price_eur_per_kwh > 0 or tariff.solar_monthly_base_fee_eur > 0
    ):
        existing_solar_cost_rows = stats_by_id.get(solar_cost_stat_id, [])
        solar_points_sync = _prepend_zero_rows_for_existing(
            solar_points, existing_solar_cost_rows
        )
        last_solar_cost = await recorder.async_add_executor_job(
            get_last_statistics,
            hass,
            1,
            solar_cost_stat_id,
            True,
            {"sum", "state"},
        )
        last_solar_cost_rows = last_solar_cost.get(solar_cost_stat_id) or []
        db_last_solar_ts = (
            _parse_stat_start(last_solar_cost_rows[0].get("start"))
            if last_solar_cost_rows
            else None
        )
        if signature_matches and existing_solar_cost_rows and db_last_solar_ts is not None:
            lookback_cutoff = db_last_solar_ts - timedelta(days=COST_ROLLING_LOOKBACK_DAYS)
            solar_to_write = _points_changed_since(
                solar_points_sync, existing_solar_cost_rows, lookback_cutoff
            )
        else:
            solar_to_write = solar_points_sync

        if solar_to_write:
            solar_meta = _cost_statistics_metadata(
                zaehlpunkt, solar_cost_stat_id, tariff.currency, label="Solar Cost"
            )
            solar_payload = [
                StatisticData(
                    start=ts,
                    sum=float(round(cum_cost, 6)),
                    state=float(round(hour_cost, 6)),
                )
                for ts, hour_cost, cum_cost in solar_to_write
            ]
            async_add_external_statistics(hass, solar_meta, solar_payload)
            written = True

    if written or not signature_matches:
        last_pt_ts = (grid_points or solar_points)[-1][0].isoformat()
        store_data[zaehlpunkt] = {
            "signature": current_sig,
            "last_ts": last_pt_ts,
        }
        await store.async_save(store_data)

    return summary
