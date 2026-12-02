"""
    component constants
"""
DOMAIN = "wnsm"
PLATFORMS = ["sensor", "button", "binary_sensor"]

CONF_ZAEHLPUNKTE = "zaehlpunkte"
CONF_SCAN_INTERVAL_HOURS = "scan_interval_hours"
CONF_EXPOSE_QUARTER_HOUR_VALUES = "expose_quarter_hour_values"
CONF_SMART_POLLING = "smart_polling"

DEFAULT_SCAN_INTERVAL_HOURS = 6
DEFAULT_EXPOSE_QUARTER_HOUR_VALUES = True
DEFAULT_SMART_POLLING = True
DEFAULT_STALE_THRESHOLD_HOURS = 72

CONF_COST_TRACKING_ENABLED = "cost_tracking_enabled"
CONF_COST_PRICE_DISCOUNTED = "cost_energy_price_discounted"
CONF_COST_PRICE_STANDARD = "cost_energy_price_standard"
CONF_COST_DISCOUNT_THRESHOLD_KWH = "cost_discount_threshold_kwh"
CONF_COST_MONTHLY_BASE_FEE = "cost_monthly_base_fee"
CONF_COST_SOLAR_PRICE = "cost_solar_price"
CONF_COST_SOLAR_MONTHLY_BASE_FEE = "cost_solar_monthly_base_fee"
CONF_COST_INCLUDE_BASE_FEE_IN_STATS = "cost_include_base_fee_in_statistics"
CONF_COST_START_DATE = "cost_start_date"
CONF_COST_SOMMER_SNAP_DISCOUNT = "cost_sommer_snap_discount"
CONF_COST_SOLAR_START_DATE = "cost_solar_start_date"
CONF_COST_TARIFF_PERIODS = "cost_tariff_periods"

DEFAULT_COST_TRACKING_ENABLED = False
DEFAULT_COST_PRICE_DISCOUNTED = 0.0
DEFAULT_COST_PRICE_STANDARD = 0.0
DEFAULT_COST_DISCOUNT_THRESHOLD_KWH = 0.0
DEFAULT_COST_MONTHLY_BASE_FEE = 0.0
DEFAULT_COST_SOLAR_PRICE = 0.0
DEFAULT_COST_SOLAR_MONTHLY_BASE_FEE = 0.0
DEFAULT_COST_INCLUDE_BASE_FEE_IN_STATS = False
DEFAULT_COST_SOMMER_SNAP_DISCOUNT = 0.0
DEFAULT_COST_SOLAR_START_DATE = ""
DEFAULT_COST_TARIFF_PERIODS = ""
DEFAULT_COST_CURRENCY = "EUR"

ATTRS_ZAEHLPUNKT_CALL = [
    ("zaehlpunktnummer", "zaehlpunktnummer"),
    ("customLabel", "label"),
    ("equipmentNumber", "equipmentNumber"),
    ("dailyConsumption", "dailyConsumption"),
    ("geraetNumber", "deviceId"),
    ("customerId", "geschaeftspartner"),
    ("verbrauchsstelle.strasse", "street"),
    ("verbrauchsstelle.hausnummer", "streetNumber"),
    ("verbrauchsstelle.postleitzahl", "zip"),
    ("verbrauchsstelle.ort", "city"),
    ("verbrauchsstelle.laengengrad", "longitude"),
    ("verbrauchsstelle.breitengrad", "latitude"),
    ("anlage.typ", "type"),
]

ATTRS_ZAEHLPUNKTE_CALL = [
    ("geschaeftspartner", "customerId"),
    ("zaehlpunktnummer", "zaehlpunktnummer"),
    ("customLabel", "label"),
    ("equipmentNumber", "equipmentNumber"),
    ("geraetNumber", "deviceId"),
    ("verbrauchsstelle.strasse", "street"),
    ("verbrauchsstelle.anlageHausnummer", "streetNumber"),
    ("verbrauchsstelle.postleitzahl", "zip"),
    ("verbrauchsstelle.ort", "city"),
    ("verbrauchsstelle.laengengrad", "longitude"),
    ("verbrauchsstelle.breitengrad", "latitude"),
    ("anlage.typ", "type"),
    ("isDefault", "default"),
    ("isActive", "active"),
    ("isSmartMeterMarketReady", "smartMeterReady"),
    ("idexStatus.granularity.status", "granularity"),
    ("energiegemeinschaft", "energiegemeinschaft"),
]

ATTRS_CONSUMPTIONS_CALL = [
    ("consumptionYesterday.value", "consumptionYesterdayValue"),
    ("consumptionYesterday.validated", "consumptionYesterdayValidated"),
    ("consumptionYesterday.date", "consumptionYesterdayTimestamp"),
    ("consumptionDayBeforeYesterday.value", "consumptionDayBeforeYesterdayValue"),
    ("consumptionDayBeforeYesterday.validated", "consumptionDayBeforeYesterdayValidated"),
    ("consumptionDayBeforeYesterday.date", "consumptionDayBeforeYesterdayTimestamp"),
]

ATTRS_BASEINFORMATION_CALL = [
    ("hasSmartMeter", "hasSmartMeter"),
    ("isDataDeleted", "isDataDeleted"),
    ("dataDeletionTimestampUTC", "dataDeletionAt"),
    ("zaehlpunkt.zaehlpunktName", "name"),
    ("zaehlpunkt.zaehlpunktnummer", "zaehlpunkt"),
    ("zaehlpunkt.zaehlpunktAnlagentyp", "type"),
    ("zaehlpunkt.adresse", "address"),
    ("zaehlpunkt.postleitzahl", "zip"),
]

ATTRS_METERREADINGS_CALL = [
    ("meterReadings.0.value", "lastValue"),
    ("meterReadings.0.date", "lastReading"),
    ("meterReadings.0.validated", "lastValidated"),
    ("meterReadings.0.type", "lastType")
]

ATTRS_VERBRAUCH_CALL = [
    ("quarter-hour-opt-in", "optIn"),
    ("statistics.average", "consumptionAverage"),
    ("statistics.minimum", "consumptionMinimum"),
    ("statistics.maximum", "consumptionMaximum"),
    ("values", "values"),
]

ATTRS_HISTORIC_DATA = [
    ('obisCode', 'obisCode'),
    ('einheit', 'unitOfMeasurement'),
    ('messwerte', 'values'),
]

ATTRS_BEWEGUNGSDATEN = [
    ('descriptor.geschaeftspartnernummer', 'customerId'),
    ('descriptor.zaehlpunktnummer', 'zaehlpunkt'),
    ('descriptor.rolle', 'role'),
    ('descriptor.aggregat', 'aggregator'),
    ('descriptor.granularitaet', 'granularity'),
    ('descriptor.einheit', 'unitOfMeasurement'),
    ('values', 'values'),
]

ATTRS_HISTORIC_MEASUREMENT = [
]
