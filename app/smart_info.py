"""What smartctl reports about a disk, reduced to what Lintask shows and records.

Free of Qt, because the headless server reads with it as well. A server's values cross
the network, so whoever displays them runs them through clean() first.
"""
from __future__ import annotations

import math

from app.i18n import N_, current_language, format_decimal, tr

# Numbers of one reading; a value smartctl does not report stays None.
NUMBERS = (
    "temp_c", "power_cycles", "power_on_hours", "read_bytes_total", "write_bytes_total",
    "total_sectors", "reallocated_sectors", "pending_sectors", "uncorrectable_sectors",
    "reallocated_events", "reported_uncorrectable", "crc_errors", "life_used_percent",
    "available_spare_percent", "available_spare_threshold", "media_errors",
    "error_log_entries", "unsafe_shutdowns", "critical_warning", "self_test_hours",
)
FLAGS = ("health_passed", "self_test_passed")
MAX_ATTRIBUTES = 100
_MAX_TEXT = 48
_MAX_NUMBER = 1e18

# ATA attributes by their number; the names differ between vendors, these numbers don't.
_ATA_BY_ID = {
    5: "reallocated_sectors",
    187: "reported_uncorrectable",
    196: "reallocated_events",
    197: "pending_sectors",
    198: "uncorrectable_sectors",
    199: "crc_errors",
}
# SSD attributes whose normalised value counts the remaining life down from 100.
_LIFE_LEFT_NAMES = {
    "SSD_Life_Left", "Media_Wearout_Indicator", "Wear_Leveling_Count",
    "Percent_Lifetime_Remain", "Remaining_Lifetime_Perc", "Percent_Life_Remaining",
}
_UNSAFE_SHUTDOWN_NAMES = {"Unsafe_Shutdown_Count", "Unexpect_Power_Loss_Ct",
                          "Unexpected_Power_Loss", "POR_Recovery_Count"}
# (key in the NVMe health log, label, unit)
_NVME_ROWS = (
    ("critical_warning", N_("Critical warning"), ""),
    ("temperature", N_("Temperature"), " °C"),
    ("available_spare", N_("Available spare"), " %"),
    ("available_spare_threshold", N_("Available spare threshold"), " %"),
    ("percentage_used", N_("Life used"), " %"),
    ("data_units_read", N_("Data units read"), ""),
    ("data_units_written", N_("Data units written"), ""),
    ("host_reads", N_("Host read commands"), ""),
    ("host_writes", N_("Host write commands"), ""),
    ("controller_busy_time", N_("Controller busy time"), " min"),
    ("power_cycles", N_("Power cycles"), ""),
    ("power_on_hours", N_("Power-on hours"), " h"),
    ("unsafe_shutdowns", N_("Unsafe shutdowns"), ""),
    ("media_errors", N_("Media errors"), ""),
    ("num_err_log_entries", N_("Error log entries"), ""),
    ("warning_temp_time", N_("Time above the warning temperature"), " min"),
    ("critical_comp_time", N_("Time above the critical temperature"), " min"),
)


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and abs(value) <= _MAX_NUMBER else None


def _text(value, limit: int = _MAX_TEXT) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(character if character.isprintable() else " " for character in value)[:limit]


def value_of(data, *keys: str) -> float | None:
    """The number stored under one of `keys`, directly or one level below it."""
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = data.get(key)
        if isinstance(value, dict):
            for nested_key in ("value", "hours", "current", "temperature"):
                if _number(value.get(nested_key)) is not None:
                    value = value[nested_key]
                    break
        if _number(value) is not None:
            return float(value)
    return None


def _dict(data, key: str) -> dict:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else {}


def _rows(data, key: str) -> list:
    value = data.get(key) if isinstance(data, dict) else None
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _whole(value: float) -> str:
    return f"{value:.0f}"


def parse_smartctl(data: dict) -> dict:
    """One reading from the JSON of `smartctl --all --json`, for ATA, NVMe and SCSI."""
    reading: dict = dict.fromkeys(NUMBERS + FLAGS)
    reading["temp_c"] = value_of(_dict(data, "temperature"), "current", "drive_temperature")
    reading["power_cycles"] = value_of(data, "power_cycle_count", "power_cycles")
    reading["power_on_hours"] = value_of(data, "power_on_time", "power_on_hours")
    reading["total_sectors"] = value_of(_dict(data, "user_capacity"), "blocks")
    passed = _dict(data, "smart_status").get("passed")
    reading["health_passed"] = passed if isinstance(passed, bool) else None
    # Newer smartctl versions sum up the wear of ATA SSDs themselves.
    reading["life_used_percent"] = value_of(_dict(data, "endurance_used"), "current_percent")
    reading["available_spare_percent"] = value_of(
        _dict(data, "spare_available"), "current_percent")
    reading["available_spare_threshold"] = value_of(
        _dict(data, "spare_available"), "threshold_percent")
    # SAS disks: the sectors replaced since the factory.
    reading["reallocated_sectors"] = value_of(data, "scsi_grown_defect_list")
    attributes: list[dict] = []

    nvme = _dict(data, "nvme_smart_health_information_log")
    if nvme:
        # NVMe data units are defined as 512,000 bytes by the NVMe specification.
        for key, units in (("read_bytes_total", "data_units_read"),
                           ("write_bytes_total", "data_units_written")):
            count = value_of(nvme, units)
            reading[key] = None if count is None else count * 512_000
        for key, source in (
            ("power_cycles", ("power_cycles",)),
            ("power_on_hours", ("power_on_hours",)),
            ("temp_c", ("temperature", "composite_temperature")),
            ("life_used_percent", ("percentage_used",)),
            ("available_spare_percent", ("available_spare",)),
            ("available_spare_threshold", ("available_spare_threshold",)),
        ):
            if reading[key] is None:
                reading[key] = value_of(nvme, *source)
        for key, source in (("media_errors", "media_errors"),
                            ("error_log_entries", "num_err_log_entries"),
                            ("unsafe_shutdowns", "unsafe_shutdowns"),
                            ("critical_warning", "critical_warning")):
            reading[key] = value_of(nvme, source)
        for key, label, unit in _NVME_ROWS:
            count = value_of(nvme, key)
            if count is not None:
                attributes.append({"id": None, "name": label, "value": None, "worst": None,
                                   "thresh": None, "raw": _whole(count) + unit, "failed": ""})

    read_bytes = write_bytes = None
    for attribute in _rows(_dict(data, "ata_smart_attributes"), "table"):
        name = _text(attribute.get("name"))
        number = _number(attribute.get("id"))
        raw = value_of(_dict(attribute, "raw"), "value")
        current = _number(attribute.get("value"))
        attributes.append({
            "id": None if number is None else int(number), "name": name,
            "value": current, "worst": _number(attribute.get("worst")),
            "thresh": _number(attribute.get("thresh")),
            "raw": _text(_dict(attribute, "raw").get("string")) or (
                "" if raw is None else _whole(raw)),
            "failed": _text(attribute.get("when_failed"), 8),
        })
        if name in _LIFE_LEFT_NAMES and current is not None \
                and reading["life_used_percent"] is None:
            reading["life_used_percent"] = max(0.0, min(100.0, 100.0 - current))
        if raw is None:
            continue
        key = _ATA_BY_ID.get(number)
        if key and reading[key] is None:
            reading[key] = raw
        elif name == "Power_Cycle_Count" and reading["power_cycles"] is None:
            reading["power_cycles"] = raw
        elif name == "Power_On_Hours" and reading["power_on_hours"] is None:
            reading["power_on_hours"] = raw
        elif name == "Temperature_Celsius" and reading["temp_c"] is None:
            reading["temp_c"] = raw
        elif name in _UNSAFE_SHUTDOWN_NAMES and reading["unsafe_shutdowns"] is None:
            reading["unsafe_shutdowns"] = raw
        elif name in ("Total_LBAs_Read", "Host_Reads_32MiB") and read_bytes is None:
            read_bytes = raw * (32 * 1024 * 1024 if name == "Host_Reads_32MiB" else 512)
        elif name in ("Total_LBAs_Written", "Host_Writes_32MiB") and write_bytes is None:
            write_bytes = raw * (32 * 1024 * 1024 if name == "Host_Writes_32MiB" else 512)
    if reading["read_bytes_total"] is None:
        reading["read_bytes_total"] = read_bytes
    if reading["write_bytes_total"] is None:
        reading["write_bytes_total"] = write_bytes

    if reading["error_log_entries"] is None:
        error_log = _dict(data, "ata_smart_error_log")
        reading["error_log_entries"] = value_of(_dict(error_log, "summary"), "count")
        if reading["error_log_entries"] is None:
            reading["error_log_entries"] = value_of(_dict(error_log, "extended"), "count")

    # The newest entry comes first in both logs.
    ata_tests = _rows(_dict(_dict(data, "ata_smart_self_test_log"), "standard"), "table")
    nvme_tests = _rows(_dict(data, "nvme_self_test_log"), "table")
    if ata_tests:
        passed = _dict(ata_tests[0], "status").get("passed")
        reading["self_test_passed"] = passed if isinstance(passed, bool) else None
        reading["self_test_hours"] = value_of(ata_tests[0], "lifetime_hours")
    elif nvme_tests:
        result = value_of(_dict(nvme_tests[0], "self_test_result"), "value")
        reading["self_test_passed"] = None if result is None else result == 0
        reading["self_test_hours"] = value_of(nvme_tests[0], "power_on_hours")

    reading["attributes"] = attributes[:MAX_ATTRIBUTES]
    # Names the disk in the stored history; it stays on the computer the disk is in.
    reading["serial"] = _text(data.get("serial_number"), 64)
    return reading


def clean(smart) -> dict:
    """A reading with nothing but checked numbers and short texts in it: what a server
    sent may be anything."""
    if not isinstance(smart, dict):
        return {}
    reading: dict = {key: _number(smart.get(key)) for key in NUMBERS}
    for key in FLAGS:
        reading[key] = smart[key] if isinstance(smart.get(key), bool) else None
    attributes = []
    rows = smart.get("attributes")
    for row in rows[:MAX_ATTRIBUTES] if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        number = _number(row.get("id"))
        attributes.append({
            "id": None if number is None else int(number), "name": _text(row.get("name")),
            "value": _number(row.get("value")), "worst": _number(row.get("worst")),
            "thresh": _number(row.get("thresh")), "raw": _text(row.get("raw")),
            "failed": _text(row.get("failed"), 8),
        })
    reading["attributes"] = attributes
    return reading


def history_key(device: str, smart: dict) -> str:
    """What the history files a disk under: its serial number, because sda and sdb may
    swap places at the next start."""
    return (smart.get("serial") if isinstance(smart.get("serial"), str) else "") or device


# What says something about the health of a disk. Temperature and the lifetime totals
# don't: an older server sends only those, and that is no reason to call a disk good.
_HEALTH_KEYS = (
    "health_passed", "reallocated_sectors", "pending_sectors", "uncorrectable_sectors",
    "reported_uncorrectable", "media_errors", "error_log_entries", "life_used_percent",
    "available_spare_percent", "critical_warning", "self_test_passed",
)


def has_data(smart: dict) -> bool:
    """Whether the reading says anything about the disk's health."""
    return bool(smart.get("attributes")) or any(
        smart.get(key) is not None for key in _HEALTH_KEYS)


def defective_sectors(smart: dict) -> float | None:
    """Replaced sectors plus those the disk can't read at the moment. The pending and the
    uncorrectable ones are mostly the same sectors, so the larger count stands for both."""
    reallocated = smart.get("reallocated_sectors")
    unreadable = [count for count in (smart.get("pending_sectors"),
                                      smart.get("uncorrectable_sectors")) if count is not None]
    if reallocated is None and not unreadable:
        return None
    return (reallocated or 0) + max(unreadable, default=0)


def healthy_sectors(smart: dict) -> float | None:
    total, defective = smart.get("total_sectors"), defective_sectors(smart)
    if total is None or defective is None or not 0 <= defective <= total:
        return None
    return total - defective


def health_level(smart: dict) -> str | None:
    """"bad", "warning" or "ok"; None while nothing could be read."""
    if not has_data(smart):
        return None
    failed = {row.get("failed") for row in smart.get("attributes") or []}
    if smart.get("health_passed") is False or "now" in failed \
            or (smart.get("critical_warning") or 0) > 0:
        return "bad"
    spare, threshold = smart.get("available_spare_percent"), smart.get("available_spare_threshold")
    if (defective_sectors(smart) or 0) > 0 or (smart.get("media_errors") or 0) > 0 \
            or (smart.get("reported_uncorrectable") or 0) > 0 \
            or (smart.get("life_used_percent") or 0) >= 90 \
            or (spare is not None and threshold is not None and spare <= threshold) \
            or smart.get("self_test_passed") is False or "past" in failed:
        return "warning"
    return "ok"


_LEVEL_TEXT = {"ok": N_("Good"), "warning": N_("Warning"), "bad": N_("Failing")}


def format_count(value: float) -> str:
    """Whole number with the thousands separator of the current language."""
    text = f"{value:,.0f}"
    return text.replace(",", ".") if current_language() == "de" else text


def _percent(value: float) -> str:
    return f"{value:.0f} %"


def headline(smart: dict) -> str:
    """The line beside the fold: the verdict and the one number behind it."""
    level = health_level(smart)
    if level is None:
        return tr("Not available")
    parts = [tr(_LEVEL_TEXT[level])]
    defective = defective_sectors(smart)
    if defective is not None:
        parts.append(tr("{count} defective sectors", count=format_count(defective)))
    elif smart.get("media_errors") is not None:
        parts.append(tr("{count} media errors", count=format_count(smart["media_errors"])))
    if smart.get("life_used_percent") is not None:
        parts.append(tr("{percent} life used", percent=_percent(smart["life_used_percent"])))
    return " · ".join(parts)


def summary_rows(smart: dict) -> list[tuple[str, str]]:
    """(label, value) of everything known about the disk's health, already translated."""
    rows: list[tuple[str, str]] = []
    level = health_level(smart)
    if level is None:
        return rows
    rows.append((tr("Health"), tr(_LEVEL_TEXT[level])))
    if smart.get("health_passed") is not None:
        # The disk's own verdict, which only turns bad shortly before it fails.
        rows.append((tr("SMART status"),
                     tr("Passed") if smart["health_passed"] else tr("FAILED")))

    defective, healthy = defective_sectors(smart), healthy_sectors(smart)
    if defective is not None:
        rows.append((tr("Defective sectors"), format_count(defective)))
    if healthy is not None:
        # Rounded down, so that one defective sector in billions is not shown as 100 %.
        share = "100" if healthy == smart["total_sectors"] else format_decimal(
            math.floor(healthy / smart["total_sectors"] * 1e6) / 1e4, 4)
        rows.append((tr("Healthy sectors"), tr("{count} ({percent} %)",
                                               count=format_count(healthy), percent=share)))
    for key, label in (
        ("reallocated_sectors", N_("Reallocated sectors")),
        ("pending_sectors", N_("Pending sectors")),
        ("uncorrectable_sectors", N_("Uncorrectable sectors")),
        ("reallocated_events", N_("Reallocation events")),
        ("reported_uncorrectable", N_("Uncorrectable errors")),
        ("media_errors", N_("Media errors")),
        ("crc_errors", N_("CRC errors (cable)")),
        ("error_log_entries", N_("Error log entries")),
        ("unsafe_shutdowns", N_("Unsafe shutdowns")),
    ):
        if smart.get(key) is not None:
            rows.append((tr(label), format_count(smart[key])))
    if smart.get("life_used_percent") is not None:
        rows.append((tr("Life used"), _percent(smart["life_used_percent"])))
    spare, threshold = smart.get("available_spare_percent"), smart.get("available_spare_threshold")
    if spare is not None:
        rows.append((tr("Available spare"), _percent(spare) if threshold is None else tr(
            "{percent} (critical below {threshold})",
            percent=_percent(spare), threshold=_percent(threshold))))
    if smart.get("self_test_passed") is not None:
        result = tr("Passed") if smart["self_test_passed"] else tr("Failed")
        if smart.get("self_test_hours") is not None:
            result = tr("{result} (at {hours} power-on hours)", result=result,
                        hours=format_count(smart["self_test_hours"]))
        rows.append((tr("Last self-test"), result))
    return rows


def attribute_status(failed: str) -> str:
    """The "when_failed" of smartctl: empty, "now" or "past"."""
    if failed == "now":
        return tr("Failing now")
    if failed == "past":
        return tr("Failed in the past")
    return tr("OK")
