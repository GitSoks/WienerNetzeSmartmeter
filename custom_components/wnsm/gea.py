"""Community solar / Energiegemeinschaft (GEA) discovery, statistics sync, and summary."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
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
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .AsyncSmartmeter import AsyncSmartmeter
from .api.constants import RoleType, ValueType
from .api.errors import SmartmeterError
from .const import DOMAIN
from .importer import _unit_factor

_LOGGER = logging.getLogger(__name__)

GEA_ROLLING_LOOKBACK_DAYS = 14
GEA_INITIAL_CHUNK_DAYS = 365


@dataclass(frozen=True)
class GEAParticipation:
    """Normalized active community solar / Energiegemeinschaft metadata."""

    eg_id: str
    eg_name: str
    participation_from: date
    factor: str | None = None
    has_g002: bool = True
    has_g003: bool = True


@dataclass(frozen=True)
class GEASummary:
    """Computed GEA community solar summary exposed by coordinator and sensors."""

    eg_id: str
    eg_name: str
    participation_from: str
    daily_date: str | None
    daily_solar_kwh: float | None
    daily_allocated_kwh: float | None
    daily_grid_net_kwh: float | None
    daily_total_kwh: float | None
    daily_solar_share_pct: float | None
    daily_solar_pending: bool
    latest_nonzero_solar_date: str | None
    latest_nonzero_solar_kwh: float | None
    current_month_solar_kwh: float
    current_month_grid_net_kwh: float
    current_month_total_kwh: float
    current_month_solar_share_pct: float
    ytd_solar_kwh: float
    ytd_allocated_kwh: float
    ytd_grid_net_kwh: float
    ytd_total_kwh: float
    ytd_solar_share_pct: float
    ytd_solar_utilization_pct: float | None
    year: int
    solar_statistic_id: str
    solar_allocated_statistic_id: str
    grid_net_statistic_id: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize summary to a plain dict for coordinator snapshots."""
        return asdict(self)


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


def _extract_hourly_map(rows: list[dict[str, Any]]) -> tuple[dict[datetime, Decimal], dict[datetime, Decimal]]:
    """Convert recorder StatisticsRow sequence into ({utc_hour: kwh}, {utc_hour: sum})."""
    usage: dict[datetime, Decimal] = {}
    sums: dict[datetime, Decimal] = {}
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
            sum_dec = Decimal(str(raw_sum))
            prev_sum = sum_dec
            sums[ts_utc] = sum_dec
        usage[ts_utc] = kwh
    return usage, sums


def parse_gea_participations(raw_list: list[dict[str, Any]]) -> list[GEAParticipation]:
    """Extract active GEA participations from /energiegemeinschaften payload."""
    participations: list[GEAParticipation] = []
    today_iso = date.today().isoformat()

    for eg in raw_list:
        if not isinstance(eg, dict) or not eg.get("egId"):
            continue
        eg_id = str(eg["egId"])
        eg_name = str(eg.get("egName") or "Energiegemeinschaft")
        parts = eg.get("participations") or []
        active_parts = [
            p for p in parts
            if isinstance(p, dict)
            and (not p.get("participationTo") or str(p["participationTo"]) >= today_iso)
        ] or [p for p in parts if isinstance(p, dict)]
        if not active_parts:
            continue

        earliest_from: date | None = None
        latest_factor: str | None = None
        roles: set[str] = set()
        for p in active_parts:
            raw_from = p.get("participationFrom")
            if raw_from:
                try:
                    parsed_from = date.fromisoformat(str(raw_from)[:10])
                    if earliest_from is None or parsed_from < earliest_from:
                        earliest_from = parsed_from
                except ValueError:
                    pass
            for f in p.get("factors") or []:
                if isinstance(f, dict) and f.get("factor") is not None:
                    if f.get("status") == "A" or latest_factor is None:
                        latest_factor = str(f["factor"])
            for prof in p.get("profiles") or []:
                if isinstance(prof, dict) and prof.get("profileRole"):
                    roles.add(str(prof["profileRole"]))

        participations.append(
            GEAParticipation(
                eg_id=eg_id,
                eg_name=eg_name,
                participation_from=earliest_from or (date.today() - timedelta(days=365 * 3)),
                factor=latest_factor,
                has_g002=(RoleType.GEA_ALLOCATED.value in roles) if roles else True,
                has_g003=(
                    RoleType.GEA_SELF_CONSUMPTION.value in roles
                    or RoleType.GEA_RENEWABLE_SELF_CONSUMPTION.value in roles
                ) if roles else True,
            )
        )
    return participations


async def async_discover_gea_participations(
    async_smartmeter: AsyncSmartmeter,
    zp_response: dict[str, Any] | None,
    zaehlpunkt: str,
) -> list[GEAParticipation]:
    """Return active GEA participations if meter participates in an Energiegemeinschaft."""
    if not zp_response:
        return []
    eg_status = zp_response.get("energiegemeinschaft")
    if not eg_status or str(eg_status).upper() not in {
        "TEILNEHMEND",
        "PARTICIPATING",
        "ACTIVE",
        "TRUE",
    }:
        return []

    customer_id = zp_response.get("customerId") or zp_response.get("geschaeftspartner")
    try:
        raw = await async_smartmeter.get_energiegemeinschaften(customer_id, zaehlpunkt)
    except (TimeoutError, RuntimeError, SmartmeterError) as exc:
        _LOGGER.debug("Failed to query energiegemeinschaften for %s: %s", zaehlpunkt, exc)
        return []
    return parse_gea_participations(raw)


def _bucket_gea_bewegungsdaten(
    payload: dict[str, Any],
    tz: tzinfo,
) -> tuple[dict[datetime, Decimal], dict[str, Decimal], set[date]]:
    """Bucket GEA bewegungsdaten into UTC hours, exact QH ISO timestamps, and pending local dates."""
    unit = payload.get("unitOfMeasurement")
    values = payload.get("values") or []
    if unit is None or not values:
        return {}, {}, set()
    try:
        factor = Decimal(str(_unit_factor(unit)))
    except NotImplementedError:
        return {}, {}, set()

    hourly: dict[datetime, Decimal] = {}
    qh_by_start: dict[str, Decimal] = {}
    seen_qh: dict[str, tuple[datetime, Decimal]] = {}
    pending_dates: set[date] = set()

    for item in values:
        if not isinstance(item, dict) or item.get("wert") is None or not item.get("zeitpunktVon"):
            continue
        start_str = item["zeitpunktVon"]
        parsed = dt_util.parse_datetime(start_str)
        if parsed is None:
            continue
        ts_utc = parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        val_kwh = max(Decimal("0"), Decimal(str(item["wert"])) * factor)

        if start_str in seen_qh:
            prev_ts, prev_val = seen_qh[start_str]
            prev_hour = prev_ts.replace(minute=0, second=0, microsecond=0)
            hourly[prev_hour] = max(Decimal("0"), hourly.get(prev_hour, Decimal("0")) - prev_val)

        hour_ts = ts_utc.replace(minute=0, second=0, microsecond=0)
        hourly[hour_ts] = hourly.get(hour_ts, Decimal("0")) + val_kwh
        seen_qh[start_str] = (ts_utc, val_kwh)
        qh_by_start[start_str] = val_kwh

        if item.get("geschaetzt") is True:
            pending_dates.add(ts_utc.astimezone(tz).date())

    return hourly, qh_by_start, pending_dates


async def _fetch_gea_role_range(
    async_smartmeter: AsyncSmartmeter,
    zaehlpunkt: str,
    rolle: str,
    eg_id: str,
    start_utc: datetime,
    end_utc: datetime,
    tz: tzinfo,
) -> tuple[dict[datetime, Decimal], dict[str, Decimal], set[date]]:
    """Fetch GEA role data across [start_utc, end_utc] in bounded chunks."""
    merged_hourly: dict[datetime, Decimal] = {}
    merged_qh: dict[str, Decimal] = {}
    merged_pending: set[date] = set()

    chunk_start = start_utc
    while chunk_start <= end_utc:
        chunk_end = min(end_utc, chunk_start + timedelta(days=GEA_INITIAL_CHUNK_DAYS))
        payload = await async_smartmeter.get_bewegungsdaten(
            zaehlpunkt,
            chunk_start,
            chunk_end,
            ValueType.QUARTER_HOUR,
            rolle=rolle,
            eg_id=eg_id,
        )
        hourly, qh_map, pending = _bucket_gea_bewegungsdaten(payload, tz)
        merged_hourly.update(hourly)
        merged_qh.update(qh_map)
        merged_pending.update(pending)
        chunk_start = chunk_end + timedelta(days=1)

    return merged_hourly, merged_qh, merged_pending


def _energy_stat_metadata(stat_id: str, name: str) -> StatisticMetaData:
    """Build StatisticMetaData for an external WNSM energy statistic."""
    return StatisticMetaData(
        source=DOMAIN,
        statistic_id=stat_id,
        name=name,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        mean_type=StatisticMeanType.NONE,
        unit_class=EnergyConverter.UNIT_CLASS,
        has_sum=True,
    )


def _compute_upsert_points(
    desired_hourly: Mapping[datetime, Decimal],
    existing_usage: Mapping[datetime, Decimal],
    existing_sums: Mapping[datetime, Decimal],
    window_start: datetime,
) -> list[StatisticData]:
    """Compute StatisticData rows from window_start onward, only when changed or new."""
    prior_timestamps = [ts for ts in existing_sums if ts < window_start]
    anchor_sum = existing_sums[max(prior_timestamps)] if prior_timestamps else Decimal("0")

    target_hours = sorted(ts for ts in desired_hourly if ts >= window_start)
    if not target_hours:
        return []

    changed = False
    max_existing_ts = max(existing_usage.keys()) if existing_usage else None
    running_sum = anchor_sum
    rows: list[StatisticData] = []
    for ts in target_hours:
        kwh = max(Decimal("0"), desired_hourly[ts])
        running_sum += kwh
        if max_existing_ts is None or ts > max_existing_ts or ts not in existing_usage:
            changed = True
        else:
            prev_kwh = existing_usage.get(ts, Decimal("0"))
            prev_sum = existing_sums.get(ts)
            if abs(prev_kwh - kwh) > Decimal("0.00005") or (
                prev_sum is not None and abs(prev_sum - running_sum) > Decimal("0.0001")
            ):
                changed = True
        rows.append(
            StatisticData(
                start=ts,
                sum=float(round(running_sum, 6)),
                state=float(round(kwh, 6)),
            )
        )

    return rows if changed else []


async def async_sync_gea_statistics(
    hass: HomeAssistant,
    async_smartmeter: AsyncSmartmeter,
    zaehlpunkt: str,
    participations: list[GEAParticipation],
    recent_total_hourly_usage: Mapping[datetime, Decimal] | None = None,
    target_daily_date: str | None = None,
) -> tuple[GEASummary | None, dict[datetime, Decimal], dict[str, Decimal]]:
    """Sync GEA solar, allocated share, and net grid statistics; return summary + hourly solar."""
    if not participations:
        return None, {}, {}

    primary = participations[0]
    tz = dt_util.get_default_time_zone() or timezone.utc
    now_local = dt_util.now().astimezone(tz)
    now_utc = datetime.now(timezone.utc)

    base_id = f"{DOMAIN}:{zaehlpunkt.lower()}"
    solar_stat_id = f"{base_id}_solar"
    alloc_stat_id = f"{base_id}_solar_allocated"
    grid_net_stat_id = f"{base_id}_grid_net"

    recorder = get_instance(hass)
    last_solar_map = await recorder.async_add_executor_job(
        get_last_statistics,
        hass,
        1,
        solar_stat_id,
        True,
        {"sum", "state"},
    )
    last_solar_rows = last_solar_map.get(solar_stat_id) or []
    last_solar_ts = (
        _parse_stat_start(last_solar_rows[0].get("start")) if last_solar_rows else None
    )

    earliest_participation = min(p.participation_from for p in participations)
    earliest_utc = datetime(
        earliest_participation.year,
        earliest_participation.month,
        earliest_participation.day,
        tzinfo=tz,
    ).astimezone(timezone.utc) - timedelta(days=1)
    three_years_ago = now_utc.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=365 * 3)
    backfill_start = max(earliest_utc, three_years_ago)

    if last_solar_ts is None:
        fetch_start = backfill_start
    else:
        rolling_start = (last_solar_ts - timedelta(days=GEA_ROLLING_LOOKBACK_DAYS)).replace(
            minute=0, second=0, microsecond=0
        )
        fetch_start = max(backfill_start, rolling_start)

    fetched_solar: dict[datetime, Decimal] = {}
    fetched_alloc: dict[datetime, Decimal] = {}
    fetched_qh_solar: dict[str, Decimal] = {}
    pending_dates: set[date] = set()

    for part in participations:
        if part.has_g003:
            s_hr, s_qh, s_pending = await _fetch_gea_role_range(
                async_smartmeter,
                zaehlpunkt,
                RoleType.GEA_SELF_CONSUMPTION.value,
                part.eg_id,
                fetch_start,
                now_utc,
                tz,
            )
            for ts, val in s_hr.items():
                fetched_solar[ts] = fetched_solar.get(ts, Decimal("0")) + val
            for start_key, val in s_qh.items():
                fetched_qh_solar[start_key] = fetched_qh_solar.get(start_key, Decimal("0")) + val
            pending_dates.update(s_pending)

        if part.has_g002:
            a_hr, _, _ = await _fetch_gea_role_range(
                async_smartmeter,
                zaehlpunkt,
                RoleType.GEA_ALLOCATED.value,
                part.eg_id,
                fetch_start,
                now_utc,
                tz,
            )
            for ts, val in a_hr.items():
                fetched_alloc[ts] = fetched_alloc.get(ts, Decimal("0")) + val

    query_start_utc = min(
        backfill_start,
        datetime(now_local.year, 1, 1, 0, 0, tzinfo=tz).astimezone(timezone.utc),
    ) - timedelta(hours=24)

    stats_by_id = await recorder.async_add_executor_job(
        statistics_during_period,
        hass,
        query_start_utc,
        None,
        {base_id, solar_stat_id, alloc_stat_id, grid_net_stat_id},
        "hour",
        None,
        {"state", "sum"},
    )

    total_hourly, _ = _extract_hourly_map(stats_by_id.get(base_id, []))
    if recent_total_hourly_usage:
        for raw_ts, raw_kwh in recent_total_hourly_usage.items():
            utc_ts = _parse_stat_start(raw_ts)
            if utc_ts is not None:
                total_hourly[utc_ts] = max(Decimal("0"), raw_kwh)

    existing_solar, existing_solar_sums = _extract_hourly_map(stats_by_id.get(solar_stat_id, []))
    merged_solar = dict(existing_solar)
    merged_solar.update(fetched_solar)

    existing_alloc, existing_alloc_sums = _extract_hourly_map(stats_by_id.get(alloc_stat_id, []))
    merged_alloc = dict(existing_alloc)
    merged_alloc.update(fetched_alloc)

    existing_grid_net, existing_grid_net_sums = _extract_hourly_map(
        stats_by_id.get(grid_net_stat_id, [])
    )

    # Cap solar per hour at total metered consumption (protects against rounding/lag edge cases)
    capped_solar: dict[datetime, Decimal] = {}
    grid_net_hourly: dict[datetime, Decimal] = {}
    for ts, tot_kwh in total_hourly.items():
        sol_raw = merged_solar.get(ts, Decimal("0"))
        sol_kwh = min(tot_kwh, max(Decimal("0"), sol_raw))
        capped_solar[ts] = sol_kwh
        grid_net_hourly[ts] = max(Decimal("0"), tot_kwh - sol_kwh)
    for ts, sol_raw in merged_solar.items():
        if ts not in capped_solar:
            capped_solar[ts] = max(Decimal("0"), sol_raw)

    window_start = fetch_start.replace(minute=0, second=0, microsecond=0)
    if not existing_grid_net and grid_net_hourly:
        grid_window_start = min(grid_net_hourly.keys())
    else:
        grid_window_start = window_start

    solar_rows = _compute_upsert_points(
        capped_solar, existing_solar, existing_solar_sums, window_start
    )
    if solar_rows:
        _LOGGER.debug("Syncing %d GEA solar rows for %s", len(solar_rows), solar_stat_id)
        async_add_external_statistics(
            hass,
            _energy_stat_metadata(solar_stat_id, f"{zaehlpunkt} Solar"),
            solar_rows,
        )

    alloc_rows = _compute_upsert_points(
        merged_alloc, existing_alloc, existing_alloc_sums, window_start
    )
    if alloc_rows:
        _LOGGER.debug("Syncing %d GEA allocated rows for %s", len(alloc_rows), alloc_stat_id)
        async_add_external_statistics(
            hass,
            _energy_stat_metadata(alloc_stat_id, f"{zaehlpunkt} Solar Share"),
            alloc_rows,
        )

    grid_rows = _compute_upsert_points(
        grid_net_hourly, existing_grid_net, existing_grid_net_sums, grid_window_start
    )
    if grid_rows:
        _LOGGER.debug("Syncing %d net grid rows for %s", len(grid_rows), grid_net_stat_id)
        async_add_external_statistics(
            hass,
            _energy_stat_metadata(grid_net_stat_id, f"{zaehlpunkt} Grid Net"),
            grid_rows,
        )

    summary = build_gea_summary(
        participation=primary,
        total_hourly=total_hourly,
        solar_hourly=capped_solar,
        alloc_hourly=merged_alloc,
        pending_dates=pending_dates,
        tz=tz,
        active_year=now_local.year,
        active_month=now_local.month,
        target_daily_date=target_daily_date,
        solar_stat_id=solar_stat_id,
        alloc_stat_id=alloc_stat_id,
        grid_net_stat_id=grid_net_stat_id,
    )
    return summary, capped_solar, fetched_qh_solar


def build_gea_summary(
    participation: GEAParticipation,
    total_hourly: Mapping[datetime, Decimal],
    solar_hourly: Mapping[datetime, Decimal],
    alloc_hourly: Mapping[datetime, Decimal],
    pending_dates: set[date],
    tz: tzinfo,
    active_year: int,
    active_month: int,
    target_daily_date: str | None,
    solar_stat_id: str,
    alloc_stat_id: str,
    grid_net_stat_id: str,
) -> GEASummary:
    """Compute daily, monthly, and YTD GEA solar metrics from hourly maps."""
    by_day_total: dict[date, Decimal] = {}
    by_day_solar: dict[date, Decimal] = {}
    by_day_alloc: dict[date, Decimal] = {}

    ytd_total = Decimal("0")
    ytd_solar = Decimal("0")
    ytd_alloc = Decimal("0")
    cm_total = Decimal("0")
    cm_solar = Decimal("0")

    all_ts = sorted(set(total_hourly.keys()) | set(solar_hourly.keys()) | set(alloc_hourly.keys()))
    for ts_utc in all_ts:
        local_dt = ts_utc.astimezone(tz)
        local_day = local_dt.date()
        tot = total_hourly.get(ts_utc, Decimal("0"))
        sol = min(tot, solar_hourly.get(ts_utc, Decimal("0"))) if ts_utc in total_hourly else solar_hourly.get(ts_utc, Decimal("0"))
        alloc = alloc_hourly.get(ts_utc, Decimal("0"))

        by_day_total[local_day] = by_day_total.get(local_day, Decimal("0")) + tot
        by_day_solar[local_day] = by_day_solar.get(local_day, Decimal("0")) + sol
        by_day_alloc[local_day] = by_day_alloc.get(local_day, Decimal("0")) + alloc

        if local_dt.year == active_year:
            ytd_total += tot
            ytd_solar += sol
            ytd_alloc += alloc
            if local_dt.month == active_month:
                cm_total += tot
                cm_solar += sol

    chosen_day: date | None = None
    if target_daily_date:
        try:
            parsed_day = date.fromisoformat(target_daily_date)
            if parsed_day in by_day_total or parsed_day in by_day_solar:
                chosen_day = parsed_day
        except ValueError:
            chosen_day = None
    if chosen_day is None and by_day_total:
        chosen_day = max(by_day_total.keys())

    if chosen_day is not None:
        d_total = by_day_total.get(chosen_day, Decimal("0"))
        d_solar = by_day_solar.get(chosen_day, Decimal("0"))
        d_alloc = by_day_alloc.get(chosen_day, Decimal("0"))
        d_grid = max(Decimal("0"), d_total - d_solar)
        d_share = float(round((d_solar / d_total) * Decimal("100"), 1)) if d_total > 0 else 0.0
        d_pending = chosen_day in pending_dates
    else:
        d_total = d_solar = d_alloc = d_grid = None
        d_share = None
        d_pending = False

    nonzero_days = [d for d, val in by_day_solar.items() if val > Decimal("0.0005")]
    latest_nz_day = max(nonzero_days) if nonzero_days else None
    latest_nz_kwh = round(float(by_day_solar[latest_nz_day]), 3) if latest_nz_day else None

    ytd_grid_net = max(Decimal("0"), ytd_total - ytd_solar)
    cm_grid_net = max(Decimal("0"), cm_total - cm_solar)
    ytd_share = float(round((ytd_solar / ytd_total) * Decimal("100"), 1)) if ytd_total > 0 else 0.0
    cm_share = float(round((cm_solar / cm_total) * Decimal("100"), 1)) if cm_total > 0 else 0.0
    ytd_util = float(round((ytd_solar / ytd_alloc) * Decimal("100"), 1)) if ytd_alloc > 0 else None

    return GEASummary(
        eg_id=participation.eg_id,
        eg_name=participation.eg_name,
        participation_from=participation.participation_from.isoformat(),
        daily_date=chosen_day.isoformat() if chosen_day else target_daily_date,
        daily_solar_kwh=round(float(d_solar), 3) if d_solar is not None else None,
        daily_allocated_kwh=round(float(d_alloc), 3) if d_alloc is not None else None,
        daily_grid_net_kwh=round(float(d_grid), 3) if d_grid is not None else None,
        daily_total_kwh=round(float(d_total), 3) if d_total is not None else None,
        daily_solar_share_pct=d_share,
        daily_solar_pending=d_pending,
        latest_nonzero_solar_date=latest_nz_day.isoformat() if latest_nz_day else None,
        latest_nonzero_solar_kwh=latest_nz_kwh,
        current_month_solar_kwh=round(float(cm_solar), 3),
        current_month_grid_net_kwh=round(float(cm_grid_net), 3),
        current_month_total_kwh=round(float(cm_total), 3),
        current_month_solar_share_pct=cm_share,
        ytd_solar_kwh=round(float(ytd_solar), 3),
        ytd_allocated_kwh=round(float(ytd_alloc), 3),
        ytd_grid_net_kwh=round(float(ytd_grid_net), 3),
        ytd_total_kwh=round(float(ytd_total), 3),
        ytd_solar_share_pct=ytd_share,
        ytd_solar_utilization_pct=ytd_util,
        year=active_year,
        solar_statistic_id=solar_stat_id,
        solar_allocated_statistic_id=alloc_stat_id,
        grid_net_statistic_id=grid_net_stat_id,
    )
