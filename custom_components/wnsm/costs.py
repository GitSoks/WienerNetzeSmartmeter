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
    CONF_COST_START_DATE,
    CONF_COST_TRACKING_ENABLED,
    DEFAULT_COST_CURRENCY,
    DEFAULT_COST_DISCOUNT_THRESHOLD_KWH,
    DEFAULT_COST_INCLUDE_BASE_FEE_IN_STATS,
    DEFAULT_COST_MONTHLY_BASE_FEE,
    DEFAULT_COST_PRICE_DISCOUNTED,
    DEFAULT_COST_PRICE_STANDARD,
    DEFAULT_COST_SOLAR_MONTHLY_BASE_FEE,
    DEFAULT_COST_SOLAR_PRICE,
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


@dataclass(frozen=True)
class TariffConfig:
    """Normalized tariff parameters for tiered grid + optional solar + fixed monthly base fee billing."""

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
            currency=DEFAULT_COST_CURRENCY,
        )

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


def _split_energy_cost(
    kwh: Decimal,
    ytd_kwh_before: Decimal,
    tariff: TariffConfig,
) -> tuple[Decimal, Decimal, Decimal]:
    """Split a grid energy delta across discounted and standard annual tariff tiers."""
    if kwh <= 0:
        return Decimal("0"), Decimal("0"), Decimal("0")

    if tariff.discount_threshold_kwh > 0:
        remaining = max(Decimal("0"), tariff.discount_threshold_kwh - ytd_kwh_before)
        disc_kwh = min(kwh, remaining)
        std_kwh = kwh - disc_kwh
        cost = (
            disc_kwh * tariff.discounted_price_eur_per_kwh
            + std_kwh * tariff.standard_price_eur_per_kwh
        )
        return cost, disc_kwh, std_kwh

    unit_price = (
        tariff.standard_price_eur_per_kwh
        if tariff.standard_price_eur_per_kwh > 0
        else tariff.discounted_price_eur_per_kwh
    )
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
    daily_grid_base = tariff.monthly_base_fee_eur / Decimal(days_in_month)
    daily_solar_base = (
        tariff.solar_monthly_base_fee_eur / Decimal(days_in_month)
        if has_solar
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
) -> dict[str, float]:
    """Compute current-month totals, trailing 30-day totals, and monthly estimate."""
    cm_total_kwh, cm_grid_kwh, cm_solar_kwh, cm_grid_cost, cm_solar_cost = by_month.get(
        (now_local.year, now_local.month),
        (Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")),
    )
    cm_energy_cost = cm_grid_cost + cm_solar_cost
    active_month = cm_total_kwh > 0 or tariff.start_date <= now_local.date()
    cm_grid_base = tariff.monthly_base_fee_eur if active_month else Decimal("0")
    cm_solar_base = (
        tariff.solar_monthly_base_fee_eur if (active_month and has_solar) else Decimal("0")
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
        projected_grid_cost, _, _ = _split_energy_cost(projected_grid_kwh, ytd_grid_kwh, tariff)
        projected_solar_cost = projected_solar_kwh * tariff.solar_price_eur_per_kwh
        projected_energy_cost = projected_grid_cost + projected_solar_cost

    monthly_base_total = tariff.monthly_base_fee_eur + (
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
    tariff: TariffConfig,
) -> tuple[Decimal, str, Decimal | None, Decimal | None]:
    """Return (current_price, current_tier, remaining_discount_kwh, discount_used_pct)."""
    if tariff.discount_threshold_kwh > 0:
        remaining = max(Decimal("0"), tariff.discount_threshold_kwh - ytd_grid_kwh)
        in_discount = remaining > 0
        price = (
            tariff.discounted_price_eur_per_kwh
            if in_discount
            else tariff.standard_price_eur_per_kwh
        )
        tier = "discounted" if in_discount else "standard"
        used_pct = min(
            Decimal("100"),
            (ytd_grid_kwh / tariff.discount_threshold_kwh) * Decimal("100"),
        )
        return price, tier, remaining, used_pct

    price = (
        tariff.standard_price_eur_per_kwh
        if tariff.standard_price_eur_per_kwh > 0
        else tariff.discounted_price_eur_per_kwh
    )
    return price, "standard", None, None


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

    ytd_total_by_year: dict[int, Decimal] = {}
    ytd_grid_by_year: dict[int, Decimal] = {}
    ytd_solar_by_year: dict[int, Decimal] = {}
    disc_kwh_by_year: dict[int, Decimal] = {}
    std_kwh_by_year: dict[int, Decimal] = {}
    grid_cost_by_year: dict[int, Decimal] = {}
    solar_cost_by_year: dict[int, Decimal] = {}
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
    latest_billed_date_in_active_year: date | None = None
    active_year = now_local.year

    for utc_ts, raw_total_kwh in sorted(hourly_usage_utc.items(), key=lambda item: item[0]):
        total_kwh = max(Decimal("0"), raw_total_kwh)
        solar_kwh = min(total_kwh, max(Decimal("0"), solar_map.get(utc_ts, Decimal("0"))))
        grid_kwh = max(Decimal("0"), total_kwh - solar_kwh)

        local_dt = utc_ts.astimezone(tz)
        yr = local_dt.year
        local_date = local_dt.date()

        ytd_grid_before = ytd_grid_by_year.get(yr, Decimal("0"))
        grid_energy_cost, disc_part, std_part = _split_energy_cost(grid_kwh, ytd_grid_before, tariff)
        ytd_grid_by_year[yr] = ytd_grid_before + grid_kwh
        ytd_total_by_year[yr] = ytd_total_by_year.get(yr, Decimal("0")) + total_kwh
        ytd_solar_by_year[yr] = ytd_solar_by_year.get(yr, Decimal("0")) + solar_kwh

        hyp_before = hypothetical_ytd_by_year.get(yr, Decimal("0"))
        hyp_cost, _, _ = _split_energy_cost(total_kwh, hyp_before, tariff)
        hypothetical_ytd_by_year[yr] = hyp_before + total_kwh

        solar_energy_cost = solar_kwh * tariff.solar_price_eur_per_kwh

        if local_date < tariff.start_date:
            continue

        if first_billed_date is None:
            first_billed_date = local_date
        latest_billed_date = local_date
        if yr == active_year:
            latest_billed_date_in_active_year = local_date

        disc_kwh_by_year[yr] = disc_kwh_by_year.get(yr, Decimal("0")) + disc_part
        std_kwh_by_year[yr] = std_kwh_by_year.get(yr, Decimal("0")) + std_part
        grid_cost_by_year[yr] = grid_cost_by_year.get(yr, Decimal("0")) + grid_energy_cost
        solar_cost_by_year[yr] = solar_cost_by_year.get(yr, Decimal("0")) + solar_energy_cost
        hypothetical_total_cost_by_year[yr] = (
            hypothetical_total_cost_by_year.get(yr, Decimal("0")) + hyp_cost
        )

        p_tot, p_grid, p_sol, p_g_cost, p_s_cost = by_day.get(
            local_date, (Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"))
        )
        by_day[local_date] = (
            p_tot + total_kwh,
            p_grid + grid_kwh,
            p_sol + solar_kwh,
            p_g_cost + grid_energy_cost,
            p_s_cost + solar_energy_cost,
        )

        ym_key = (yr, local_dt.month)
        m_tot, m_grid, m_sol, m_g_cost, m_s_cost = by_month.get(
            ym_key, (Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"))
        )
        by_month[ym_key] = (
            m_tot + total_kwh,
            m_grid + grid_kwh,
            m_sol + solar_kwh,
            m_g_cost + grid_energy_cost,
            m_s_cost + solar_energy_cost,
        )

        hour_grid_base = Decimal("0")
        hour_solar_base = Decimal("0")
        if tariff.include_base_fee_in_stats and (
            tariff.monthly_base_fee_eur > 0 or (has_solar and tariff.solar_monthly_base_fee_eur > 0)
        ):
            hours_in_month = month_hours_cache.get(ym_key)
            if hours_in_month is None:
                hours_in_month = _hours_in_local_month(yr, local_dt.month, tz)
                month_hours_cache[ym_key] = hours_in_month
            if tariff.monthly_base_fee_eur > 0:
                hour_grid_base = tariff.monthly_base_fee_eur / Decimal(hours_in_month)
            if has_solar and tariff.solar_monthly_base_fee_eur > 0:
                hour_solar_base = tariff.solar_monthly_base_fee_eur / Decimal(hours_in_month)

        hour_grid_total = grid_energy_cost + hour_grid_base
        cumulative_grid_cost += hour_grid_total
        grid_hourly_points.append((utc_ts, hour_grid_total, cumulative_grid_cost))

        if has_solar:
            hour_solar_total = solar_energy_cost + hour_solar_base
            cumulative_solar_cost += hour_solar_total
            solar_hourly_points.append((utc_ts, hour_solar_total, cumulative_solar_cost))

    ytd_total_kwh = ytd_total_by_year.get(active_year, Decimal("0"))
    ytd_grid_kwh = ytd_grid_by_year.get(active_year, Decimal("0"))
    ytd_solar_kwh = ytd_solar_by_year.get(active_year, Decimal("0"))
    disc_used = disc_kwh_by_year.get(active_year, Decimal("0"))
    std_used = std_kwh_by_year.get(active_year, Decimal("0"))
    grid_energy_cost_ytd = grid_cost_by_year.get(active_year, Decimal("0"))
    solar_energy_cost_ytd = solar_cost_by_year.get(active_year, Decimal("0"))
    energy_cost_ytd = grid_energy_cost_ytd + solar_energy_cost_ytd

    grid_base_fee_ytd = _calculate_ytd_base_fee(
        active_year,
        tariff.start_date,
        latest_billed_date_in_active_year,
        tariff.monthly_base_fee_eur,
    )
    solar_base_fee_ytd = (
        _calculate_ytd_base_fee(
            active_year,
            tariff.start_date,
            latest_billed_date_in_active_year,
            tariff.solar_monthly_base_fee_eur,
        )
        if has_solar
        else Decimal("0")
    )
    base_fee_ytd = grid_base_fee_ytd + solar_base_fee_ytd
    total_cost_ytd = energy_cost_ytd + base_fee_ytd

    hyp_grid_only_ytd = hypothetical_total_cost_by_year.get(active_year, Decimal("0")) + grid_base_fee_ytd
    solar_savings_ytd = hyp_grid_only_ytd - total_cost_ytd if has_solar else Decimal("0")

    current_price, current_tier, remaining_discount, discount_used_pct = _resolve_tier_state(
        ytd_grid_kwh, tariff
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
    )

    summary = CostSummary(
        **daily_fields,
        current_price_eur_per_kwh=round(float(current_price), 4),
        current_tier=current_tier,
        discounted_price_eur_per_kwh=round(float(tariff.discounted_price_eur_per_kwh), 4),
        standard_price_eur_per_kwh=round(float(tariff.standard_price_eur_per_kwh), 4),
        discount_threshold_kwh=round(float(tariff.discount_threshold_kwh), 3),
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
        monthly_base_fee_eur=round(float(tariff.monthly_base_fee_eur), 2),
        **proj_fields,
        cost_statistic_id=cost_statistic_id,
        solar_cost_statistic_id=solar_cost_statistic_id if has_solar else None,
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

    query_year = min(tariff.start_date.year, now_local.year)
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
    if not grid_points:
        return summary

    store = cost_store or Store(hass, COST_STATE_STORAGE_VERSION, COST_STATE_STORAGE_KEY)
    store_data: dict[str, Any] = dict((await store.async_load()) or {})
    saved_entry = store_data.get(zaehlpunkt) or {}
    current_sig = tariff.signature(has_solar=has_solar)
    signature_matches = saved_entry.get("signature") == current_sig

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

    existing_cost_rows = stats_by_id.get(cost_stat_id, [])
    if signature_matches and db_last_cost_ts is not None:
        if existing_cost_rows:
            lookback_cutoff = db_last_cost_ts - timedelta(days=COST_ROLLING_LOOKBACK_DAYS)
            points_to_write = _points_changed_since(
                grid_points, existing_cost_rows, lookback_cutoff
            )
        else:
            points_to_write = [pt for pt in grid_points if pt[0] > db_last_cost_ts]
    else:
        points_to_write = grid_points

    written = False
    if points_to_write:
        metadata = _cost_statistics_metadata(zaehlpunkt, cost_stat_id, tariff.currency, label="Cost")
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
        if signature_matches and existing_solar_cost_rows and db_last_cost_ts is not None:
            lookback_cutoff = db_last_cost_ts - timedelta(days=COST_ROLLING_LOOKBACK_DAYS)
            solar_to_write = _points_changed_since(
                solar_points, existing_solar_cost_rows, lookback_cutoff
            )
        else:
            solar_to_write = solar_points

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
        store_data[zaehlpunkt] = {
            "signature": current_sig,
            "last_ts": grid_points[-1][0].isoformat(),
        }
        await store.async_save(store_data)

    return summary
