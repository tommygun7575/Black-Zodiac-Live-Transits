#!/usr/bin/env python3
"""Nine-month transit feed generator (legacy import path retained)."""

from __future__ import annotations

import datetime
import json
import math
import os
import socket
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np
import pytz
import requests
from astroquery.jplhorizons import Horizons
from dateutil import parser as date_parser
from dateutil.relativedelta import relativedelta

from scripts.utils.coords import ra_dec_to_ecl
from scripts.utils.frames import (
    HORIZONS_APPARENT_DEC_KEYS,
    HORIZONS_APPARENT_RA_KEYS,
    HORIZONS_GEOCENTRIC_LAT_KEYS,
    HORIZONS_GEOCENTRIC_LON_KEYS,
    MIRIADE_APPARENT_OF_DATE_PARAMS,
    apparent_radec_to_ecliptic_of_date,
    fixed_star_of_date,
    jd_ut,
    miriade_row_lon_lat,
    true_obliquity_deg,
)

try:
    import swisseph as swe
except ImportError:  # pragma: no cover
    import pyswisseph as swe  # type: ignore

from scripts.utils.celestial_math import (
    compute_aether_longitudes,
    ecliptic_to_equatorial,
    normalize as normalize_shared,
)


ROOT = Path(__file__).resolve().parents[1]

CATALOG_PATH = ROOT / "config" / "celestial_catalog.json"

FIXED_STARS_PRIMARY = ROOT / "data" / "fixed_star_catalog.json"
FIXED_STARS_FALLBACK = ROOT / "data" / "fixed_stars.json"

EPHE_PATH = ROOT / "ephe"
swe.set_ephe_path(str(EPHE_PATH))

HORIZON_MONTHS = 9
SAMPLE_STEP_DAYS = 2

HORIZONS_LOCATION = "500@399"

MIRIADE_BASE = (
    "https://ssp.imcce.fr/webservices/miriade/api/ephemcc.php"
)

REQUEST_TIMEOUT_HORIZONS = 30
REQUEST_TIMEOUT_MIRIADE = 20

RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 1.5

# JPL requests operate at RANGE level.
# Initial attempt + one retry maximum.
JPL_RETRY_ATTEMPTS = 2
JPL_RETRY_BACKOFF_SECONDS = 2.0


PROVIDER_LABELS = {
    "jpl": "JPL",
    "miriade": "Miriade",
    "swiss": "Swiss",
}


SWISS_IDS = {
    "sun": swe.SUN,
    "moon": swe.MOON,
    "mercury": swe.MERCURY,
    "venus": swe.VENUS,
    "mars": swe.MARS,
    "jupiter": swe.JUPITER,
    "saturn": swe.SATURN,
    "uranus": swe.URANUS,
    "neptune": swe.NEPTUNE,
    "pluto": swe.PLUTO,
    "chiron": swe.CHIRON,
    "ceres": swe.CERES,
    "pallas": swe.PALLAS,
    "juno": swe.JUNO,
    "vesta": swe.VESTA,
    "true_node": swe.TRUE_NODE,
    "mean_node": swe.MEAN_NODE,
    "north_node": swe.TRUE_NODE,
}


# ---------------------------------------------------------------------------
# BASIC HELPERS
# ---------------------------------------------------------------------------


def _is_valid_number(value: Any) -> bool:
    """Return True only for finite, unmasked numeric values."""

    if value is None:
        return False

    # Astropy tables can contain masked values for unavailable ephemeris
    # fields. Detect these BEFORE converting to float.
    try:
        if np.ma.is_masked(value):
            return False
    except Exception:
        pass

    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False

    return math.isfinite(number)


def _normalize_lon(lon: float) -> float:
    return float(lon) % 360.0


def _iso_utc(dt: datetime.datetime) -> str:
    return (
        dt.astimezone(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _date_key(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%d")


def _returned_utc(raw: Any) -> Optional[datetime.datetime]:
    """Parse an explicit provider epoch. No indexed timestamp substitution."""
    if raw is None or np.ma.is_masked(raw):
        return None
    try:
        stamp = date_parser.parse(str(raw).replace("A.D. ", "").strip())
    except (ValueError, TypeError, OverflowError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=datetime.timezone.utc)
    return stamp.astimezone(datetime.timezone.utc)


def _miriade_optional(point: Dict[str, Any], row: Dict[str, Any], payload: Dict[str, Any]) -> None:
    """Only take physical fields whose returned quantity, unit and frame are explicit."""
    unit = {str(k).lower(): str(v).lower() for k,v in (payload.get("unit") or {}).items()}
    ephem = payload.get("ephemeris") or {}
    frame = ephem.get("reference_frame") or {}
    accepted = (str(ephem.get("time_scale")).lower() == "utc" and frame.get("plane") == "ecliptic"
                and frame.get("center") == "geocenter" and "of the date" in str(frame.get("type")).lower()
                and "apparent" in str(frame.get("type")).lower())
    if not accepted:
        return
    if unit.get("dobs") == "au" and _is_valid_number(row.get("dobs")) and float(row["dobs"]) > 0:
        point["distance_au"] = float(row["dobs"])
        point["distance_source"] = "miriade_dobs"
    mu_lat, mu_lon = row.get("mulat"), row.get("muloncoslat")
    cos_lat = math.cos(math.radians(point["ecl_lat_deg"]))
    if unit.get("mulat") == "arcsec/min" and _is_valid_number(mu_lat):
        point["latitude_speed"] = float(mu_lat) * 0.4
        point["latitude_speed_source"] = "miriade_native_ecliptic_muLat"
    if unit.get("muloncoslat") == "arcsec/min" and _is_valid_number(mu_lon) and abs(cos_lat) > 1e-6:
        lon_rate = float(mu_lon) * 0.4 / cos_lat
        point["longitude_speed"] = lon_rate
        point["longitude_speed_source"] = "miriade_native_ecliptic_muLoncosLat_div_cosLat"
        if lon_rate:
            point["retrograde"] = lon_rate < 0


def _forecast_samples(
    start_dt: datetime.datetime,
    days: Optional[int] = None,
) -> List[datetime.datetime]:
    """Sample every other day within the unchanged `days`-day UTC horizon."""

    start = start_dt.astimezone(datetime.timezone.utc)
    if days is None:
        days = ((start + relativedelta(months=HORIZON_MONTHS)).date() - start.date()).days

    return [
        start + datetime.timedelta(days=offset)
        for offset in range(0, days, SAMPLE_STEP_DAYS)
    ]


# ---------------------------------------------------------------------------
# PROVIDER / CATALOG ROUTING
# ---------------------------------------------------------------------------


def _normalize_provider(provider: str) -> str:
    lowered = provider.lower().strip()

    if lowered in {"horizons", "jpl"}:
        return "jpl"

    if lowered in {"miriade", "imcce"}:
        return "miriade"

    if lowered in {
        "swiss",
        "swisseph",
        "swiss_ephemeris",
    }:
        return "swiss"

    if lowered in {"fixed_star_catalog", "fixed"}:
        return "fixed"

    if lowered == "calculated":
        return "calculated"

    return lowered


def _is_moving_entry(
    category: str,
    body: Dict[str, Any],
) -> bool:
    if category in {"fixed_stars", "aether_points"}:
        return False

    providers = [
        _normalize_provider(p)
        for p in body.get("provider_priority", [])
    ]

    if "calculated" in providers:
        return False

    if "fixed" in providers:
        return False

    return True


def _normalize_horizons_id(
    body: Dict[str, Any],
) -> Optional[str]:
    """Normalize Horizons identifiers.

    Numeric small-body identifiers receive a trailing semicolon so Horizons
    treats them as small-body identifiers rather than major-body IDs.
    """

    raw = body.get("horizons_id")

    if raw is None:
        return body.get("name")

    text = str(raw).strip()

    if not text:
        return body.get("name")

    id_type = str(
        body.get("horizons_id_type") or ""
    ).lower()

    category = str(
        body.get("category") or ""
    ).lower()

    if (
        id_type != "majorbody"
        and category != "core_bodies"
        and not text.endswith(";")
    ):
        return f"{text};"

    return text


def _has_valid_jpl_mapping(
    body: Dict[str, Any],
) -> bool:
    """Return True only when the body has a configured Horizons ID."""

    raw = body.get("horizons_id")

    if raw is None:
        return False

    return bool(str(raw).strip())


def _has_valid_miriade_mapping(
    body: Dict[str, Any],
) -> bool:
    """Return True when the body can be addressed through Miriade."""

    explicit = body.get("miriade_name")

    if explicit and str(explicit).strip():
        return True

    # Existing repository convention:
    # Miriade may be addressed using a:<Name>.
    return bool(body.get("name"))


def _has_valid_swiss_mapping(
    body: Dict[str, Any],
) -> bool:
    """Return True only when Swiss has an actual local mapping."""

    code = body.get("swiss_code")

    if code is not None:
        return True

    name = body.get("name")

    if not name:
        return False

    return (
        SWISS_IDS.get(str(name).lower())
        is not None
    )


def _provider_chain(
    body: Dict[str, Any],
) -> List[str]:
    """Build the mandatory 6-month provider chain.

    Provider priority is ALWAYS:

        JPL Horizons -> Miriade -> Swiss Ephemeris

    Unsupported providers are skipped.

    The celestial catalog supplies body/provider capability information,
    but it does not override this mandatory 6-month priority.
    """

    # Lunar nodes: Swiss is authoritative (no Horizons major-body id).
    category = str(body.get("category") or "").lower()
    if category == "lunar_nodes" or str(body.get("name") or "") in {
        "True_Node",
        "Mean_Node",
    }:
        if _has_valid_swiss_mapping(body):
            return ["swiss"]
        return []

    chain: List[str] = []

    # PRIMARY
    if _has_valid_jpl_mapping(body):
        chain.append("jpl")

    # SECONDARY
    if _has_valid_miriade_mapping(body):
        chain.append("miriade")

    # FINAL LOCAL FALLBACK
    if _has_valid_swiss_mapping(body):
        chain.append("swiss")

    return chain


def load_catalog_targets(
    path: Path = CATALOG_PATH,
) -> Tuple[
    List[Dict[str, Any]],
    List[str],
    List[str],
]:
    """Load moving bodies, fixed stars, and Aether points."""

    with path.open(
        "r",
        encoding="utf-8",
    ) as f:
        catalog = json.load(f)

    categories = catalog.get(
        "categories",
        {},
    )

    moving: List[Dict[str, Any]] = []
    fixed_star_names: List[str] = []
    aether_names: List[str] = []

    for category, bodies in categories.items():

        for body in bodies:

            entry = dict(body)

            entry.setdefault(
                "category",
                category,
            )

            if category == "fixed_stars":

                fixed_star_names.append(
                    entry["name"]
                )

                continue

            if category == "aether_points":

                aether_names.append(
                    entry["name"]
                )

                continue

            if not _is_moving_entry(
                category,
                entry,
            ):
                continue

            # Provider capability is determined once per body.
            # Mandatory 6-month priority:
            # JPL -> Miriade -> Swiss.
            entry["_provider_chain"] = (
                _provider_chain(entry)
            )

            entry["_horizons_id"] = (
                _normalize_horizons_id(entry)
            )

            moving.append(entry)

    return (
        moving,
        fixed_star_names,
        aether_names,
    )


# ---------------------------------------------------------------------------
# COORDINATE / DATE PARSING
# ---------------------------------------------------------------------------


def _extract_lon_lat(
    row: Any,
    colnames: Sequence[str],
    dt: datetime.datetime,
) -> Optional[Tuple[float, float]]:

    def _first(keys: Sequence[str]) -> Optional[float]:
        for key in keys:
            if key not in colnames:
                continue
            try:
                value = row[key]
            except Exception:
                continue
            if _is_valid_number(value):
                return float(value)
        return None

    # GEOCENTRIC apparent ecliptic of date = Horizons quantity 31
    # (astroquery ObsEclLon/ObsEclLat). astroquery "EclLon"/"EclLat" are
    # quantity 18 = HELIOCENTRIC and must never be used (root cause of the
    # Sun-centred 6-month feed).
    lon = _first(HORIZONS_GEOCENTRIC_LON_KEYS)
    lat = _first(HORIZONS_GEOCENTRIC_LAT_KEYS)

    # Fallback: apparent RA/DEC of date -> ecliptic of date (true obliquity).
    if lon is None or lat is None:
        ra = _first(HORIZONS_APPARENT_RA_KEYS)
        dec = _first(HORIZONS_APPARENT_DEC_KEYS)
        if ra is None or dec is None:
            return None
        try:
            lon, lat = apparent_radec_to_ecliptic_of_date(
                ra, dec, jd_ut(dt)
            )
        except Exception:
            return None

    if (
        not _is_valid_number(lon)
        or not _is_valid_number(lat)
    ):
        return None

    return (
        _normalize_lon(float(lon)),
        float(lat),
    )


def _parse_row_date(
    row: Any,
    colnames: Sequence[str],
    fallback_dt: Optional[
        datetime.datetime
    ],
) -> Optional[datetime.date]:

    if "datetime_str" in colnames:

        raw = row["datetime_str"]

        if not np.ma.is_masked(raw):

            try:

                parsed = date_parser.parse(
                    str(raw).strip()
                )

                if parsed.tzinfo is None:
                    parsed = parsed.replace(
                        tzinfo=datetime.timezone.utc
                    )

                return (
                    parsed.astimezone(
                        datetime.timezone.utc
                    ).date()
                )

            except Exception:
                pass

    if "datetime_jd" in colnames:

        raw_jd = row["datetime_jd"]

        if _is_valid_number(raw_jd):

            try:

                jd = float(raw_jd)

                year, month, day, ut = (
                    swe.revjul(
                        jd,
                        swe.GREG_CAL,
                    )
                )

                hour = int(ut)

                minute_float = (
                    (ut - hour) * 60
                )

                minute = int(
                    minute_float
                )

                second = int(
                    round(
                        (
                            minute_float
                            - minute
                        )
                        * 60
                    )
                )

                if second >= 60:
                    second = 59

                parsed = datetime.datetime(
                    year,
                    month,
                    day,
                    hour,
                    minute,
                    second,
                    tzinfo=datetime.timezone.utc,
                )

                return parsed.date()

            except Exception:
                pass

    if fallback_dt is None:
        return None

    return fallback_dt.date()


def _parse_miriade_row_date(
    row: Dict[str, Any],
    fallback_dt: Optional[
        datetime.datetime
    ],
) -> Optional[datetime.date]:

    raw = (
        row.get("datetime_str")
        or row.get("date")
        or row.get("epoch")
    )

    if raw is not None:

        try:

            parsed = date_parser.parse(
                str(raw).strip()
            )

            if parsed.tzinfo is None:
                parsed = parsed.replace(
                    tzinfo=datetime.timezone.utc
                )

            return (
                parsed.astimezone(
                    datetime.timezone.utc
                ).date()
            )

        except Exception:
            pass

    raw_jd = row.get(
        "datetime_jd"
    )

    if _is_valid_number(raw_jd):

        try:

            jd = float(raw_jd)

            year, month, day, ut = (
                swe.revjul(
                    jd,
                    swe.GREG_CAL,
                )
            )

            hour = int(ut)

            minute_float = (
                (ut - hour) * 60
            )

            minute = int(
                minute_float
            )

            second = int(
                round(
                    (
                        minute_float
                        - minute
                    )
                    * 60
                )
            )

            if second >= 60:
                second = 59

            parsed = datetime.datetime(
                year,
                month,
                day,
                hour,
                minute,
                second,
                tzinfo=datetime.timezone.utc,
            )

            return parsed.date()

        except Exception:
            pass

    if fallback_dt is None:
        return None

    return fallback_dt.date()


# ---------------------------------------------------------------------------
# RETRY HELPERS
# ---------------------------------------------------------------------------


def _call_with_retries(
    fn,
    attempts: int = RETRY_ATTEMPTS,
):
    last_exc = None

    for idx in range(attempts):

        try:
            return fn()

        except Exception as exc:

            last_exc = exc

            if idx < attempts - 1:

                time.sleep(
                    RETRY_BACKOFF_SECONDS
                    * (idx + 1)
                )

    if last_exc:
        raise last_exc

    raise RuntimeError(
        "retry helper failed without exception"
    )


def _is_timeout_exception(
    exc: Exception,
) -> bool:

    if isinstance(
        exc,
        (
            socket.timeout,
            TimeoutError,
        ),
    ):
        return True

    if isinstance(
        exc,
        requests.exceptions.Timeout,
    ):
        return True

    text = str(exc).lower()

    return (
        "timed out" in text
        or "timeout" in text
    )


# ---------------------------------------------------------------------------
# JPL HORIZONS RANGE RESOLUTION
# ---------------------------------------------------------------------------


def fetch_horizons_range(
    body: Dict[str, Any],
    dt_list: Sequence[
        datetime.datetime
    ],
    stats: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:

    if not dt_list:
        return {}

    ordered = sorted(
        dt_list
    )

    start_dt = ordered[0]
    stop_dt = ordered[-1]

    body_id = (
        body.get("_horizons_id")
        or body["name"]
    )

    body_name = body.get(
        "name",
        "unknown",
    )

    def _request():

        # Apply timeout to Horizons requests.
        Horizons.TIMEOUT = (
            REQUEST_TIMEOUT_HORIZONS
        )

        # One range request returns the contiguous sampled interval.
        return Horizons(
            id=body_id,
            location=HORIZONS_LOCATION,
            epochs={
                "start": start_dt.strftime(
                    "%Y-%m-%d %H:%M"
                ),
                "stop": stop_dt.strftime(
                    "%Y-%m-%d %H:%M"
                ),
                "step": f"{(ordered[1] - ordered[0]).days if len(ordered) > 1 else 1}d",
            },
        ).ephemerides(cache=False)  # Do not replay cached HTTP-200 server errors.

    eph = None

    for attempt in range(
        JPL_RETRY_ATTEMPTS
    ):

        stats["jpl_range_requests"] = (
            stats.get(
                "jpl_range_requests",
                0,
            )
            + 1
        )

        try:

            eph = _request()

            break

        except Exception as exc:

            if _is_timeout_exception(exc):

                stats["jpl_timeouts"] = (
                    stats.get(
                        "jpl_timeouts",
                        0,
                    )
                    + 1
                )

                print(
                    f"[9M] {body_name}: "
                    f"JPL range request timed out "
                    f"after "
                    f"{REQUEST_TIMEOUT_HORIZONS}s"
                )

            else:

                print(
                    f"[9M] {body_name}: "
                    f"JPL range request failed: "
                    f"{exc}"
                )

            if (
                attempt
                < JPL_RETRY_ATTEMPTS - 1
            ):

                stats["jpl_retries"] = (
                    stats.get(
                        "jpl_retries",
                        0,
                    )
                    + 1
                )

                print(
                    f"[9M] {body_name}: "
                    f"retry "
                    f"{attempt + 1}/"
                    f"{JPL_RETRY_ATTEMPTS - 1}"
                )

                time.sleep(
                    JPL_RETRY_BACKOFF_SECONDS
                )

    if eph is None:

        stats["jpl_range_failures"] = (
            stats.get(
                "jpl_range_failures",
                0,
            )
            + 1
        )

        print(
            f"[9M] {body_name}: "
            "JPL unresolved; "
            "continuing to next provider"
        )

        return {}

    results: Dict[
        str,
        Dict[str, Any],
    ] = {}

    colnames = list(
        getattr(
            eph,
            "colnames",
            [],
        )
    )

    expected_dates = {
        dt.date()
        for dt in ordered
    }

    dt_by_date = {
        dt.date(): dt
        for dt in ordered
    }

    for idx in range(
        len(eph)
    ):

        row = eph[idx]

        fallback_dt = (
            ordered[idx]
            if idx < len(ordered)
            else None
        )

        row_date = (
            _parse_row_date(
                row,
                colnames,
                None,  # require an explicit provider date/JD
            )
        )

        if row_date is None:
            continue

        if row_date not in expected_dates:
            continue

        expected_dt = (
            dt_by_date[
                row_date
            ]
        )

        lonlat = (
            _extract_lon_lat(
                row,
                colnames,
                expected_dt,
            )
        )

        if lonlat is None:
            continue

        lon, lat = lonlat

        key = (
            row_date.strftime(
                "%Y-%m-%d"
            )
        )

        results[key] = {
            "ecl_lon_deg": lon,
            "ecl_lat_deg": lat,
            "source": "jpl",
        }
        stamp = _returned_utc(row["datetime_str"]) if "datetime_str" in colnames else None
        if stamp is None and "datetime_jd" in colnames and _is_valid_number(row["datetime_jd"]):
            stamp = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(days=float(row["datetime_jd"]) - 2440587.5)
        if stamp is not None and abs((stamp - expected_dt).total_seconds()) <= 61:
            results[key]["epoch_utc"] = stamp.isoformat()
            results[key]["epoch_source"] = "jpl_returned_observer_epoch"
        if stamp is not None and abs((stamp - expected_dt).total_seconds()) > 61:
            del results[key]
            continue
        # JPL observer range (delta) is geocentric AU; r would be heliocentric.
        if "delta" in colnames and _is_valid_number(row["delta"]) and float(row["delta"]) > 0:
            results[key]["distance_au"] = float(row["delta"])
            results[key]["distance_source"] = "jpl_observer_delta"

    print(
        f"[9M] {body_name}: "
        f"JPL resolved "
        f"{len(results)}/"
        f"{len(ordered)} points"
    )

    return results


# ---------------------------------------------------------------------------
# MIRIADE RANGE RESOLUTION
# ---------------------------------------------------------------------------


def _miriade_name(
    body: Dict[str, Any],
) -> str:

    if body.get(
        "miriade_name"
    ):
        return str(
            body[
                "miriade_name"
            ]
        )

    return (
        f"a:{body['name']}"
    )


def _group_contiguous_dates(
    sorted_dts: Sequence[
        datetime.datetime
    ],
    step_days: int = 1,
) -> List[
    List[
        datetime.datetime
    ]
]:

    if not sorted_dts:
        return []

    ordered = sorted(
        sorted_dts
    )

    groups: List[
        List[
            datetime.datetime
        ]
    ] = []

    current: List[
        datetime.datetime
    ] = []

    prev_date: Optional[
        datetime.date
    ] = None

    for dt in ordered:

        if (
            prev_date is not None
            and (
                dt.date()
                - prev_date
            ).days
            == step_days
        ):

            current.append(
                dt
            )

        else:

            if current:
                groups.append(
                    current
                )

            current = [dt]

        prev_date = (
            dt.date()
        )

    if current:

        groups.append(
            current
        )

    return groups


def fetch_miriade_range(
    body: Dict[str, Any],
    missing_dates: Sequence[
        datetime.datetime
    ],
    stats: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Resolve one contiguous date range with a single Miriade request."""

    if not missing_dates:
        return {}

    ordered = sorted(
        missing_dates
    )

    start_dt = ordered[0]

    nbd = len(
        ordered
    )

    body_name = body.get(
        "name",
        "unknown",
    )

    params = {
        "-name": _miriade_name(
            body
        ),
        "-ep": _iso_utc(
            start_dt
        ),
        "-theory": "DE431",
        # Geocentric APPARENT ecliptic of date (-teph=2). -teph=1 would be
        # astrometric J2000 (~0.37 deg low in 2026).
        **MIRIADE_APPARENT_OF_DATE_PARAMS,
        "-nbd": str(nbd),
        "-step": f"{(ordered[1] - ordered[0]).days if len(ordered) > 1 else 1}d",
        "-mime": "json",
    }

    def _request_json():

        response = requests.get(
            MIRIADE_BASE,
            params=params,
            timeout=(
                REQUEST_TIMEOUT_MIRIADE
            ),
        )

        response.raise_for_status()

        raw_payload = (
            response.json()
        )

        # Miriade JSON carries "data" at top level; older wrappers nest it
        # under "result" (sometimes as a JSON string).
        if isinstance(raw_payload, dict) and "data" in raw_payload:
            payload = raw_payload
        else:
            payload = (
                raw_payload.get(
                    "result",
                    {},
                )
            )

        if isinstance(
            payload,
            str,
        ):

            payload = (
                json.loads(
                    payload
                )
            )

        if not isinstance(
            payload,
            dict,
        ):

            return {}

        return payload

    stats[
        "miriade_range_requests"
    ] = (
        stats.get(
            "miriade_range_requests",
            0,
        )
        + 1
    )

    stats[
        "miriade_fallback_requests"
    ] = (
        stats.get(
            "miriade_fallback_requests",
            0,
        )
        + 1
    )

    try:

        payload = (
            _call_with_retries(
                _request_json
            )
        )

    except Exception as exc:

        print(
            f"[9M] {body_name}: "
            f"Miriade range failed: "
            f"{exc}"
        )

        return {}

    rows = payload.get(
        "data",
        [],
    )

    if not isinstance(
        rows,
        list,
    ):
        return {}

    if not rows:
        return {}

    results: Dict[
        str,
        Dict[str, Any],
    ] = {}

    expected_dates = {
        dt.date()
        for dt in ordered
    }

    dt_by_date = {
        dt.date(): dt
        for dt in ordered
    }

    for idx, raw_row in enumerate(
        rows
    ):

        if not isinstance(
            raw_row,
            dict,
        ):
            continue

        row = {
            str(k).lower(): v
            for k, v
            in raw_row.items()
        }

        fallback_dt = (
            ordered[idx]
            if idx < len(ordered)
            else None
        )

        row_date = (
            _parse_miriade_row_date(
                row,
                None,  # require an explicit provider date/JD
            )
        )

        if row_date is None:
            continue

        if (
            row_date
            not in expected_dates
        ):
            continue

        expected_dt = (
            dt_by_date[
                row_date
            ]
        )

        # Miriade returns ecliptic "Longitude"/"Latitude" as sexagesimal
        # strings (e.g. "+218:47:55.13"); 0.0 is valid, so no "or" chaining.
        lon, lat = miriade_row_lon_lat(row)

        if (
            not _is_valid_number(
                lon
            )
            or not _is_valid_number(
                lat
            )
        ):
            continue

        key = (
            row_date.strftime(
                "%Y-%m-%d"
            )
        )

        results[key] = {
            "ecl_lon_deg":
                _normalize_lon(
                    float(lon)
                ),

            "ecl_lat_deg":
                float(lat),

            "source":
                "miriade",
        }
        stamp = _returned_utc(row.get("date") or row.get("datetime_str") or row.get("epoch"))
        if stamp is not None and abs((stamp - expected_dt).total_seconds()) <= 1 and str((payload.get("ephemeris") or {}).get("time_scale")).upper() == "UTC":
            results[key]["epoch_utc"] = stamp.isoformat()
            results[key]["epoch_source"] = "miriade_returned_utc_epoch"
            _miriade_optional(results[key], row, payload)
        if stamp is not None and abs((stamp - expected_dt).total_seconds()) > 1:
            del results[key]
            continue

        stats[
            "miriade_points_resolved"
        ] = (
            stats.get(
                "miriade_points_resolved",
                0,
            )
            + 1
        )

    print(
        f"[9M] {body_name}: "
        f"Miriade resolved "
        f"{len(results)}/"
        f"{len(ordered)} points"
    )

    return results


# ---------------------------------------------------------------------------
# SWISS LOCAL FALLBACK
# ---------------------------------------------------------------------------


def fetch_swiss_point(
    body: Dict[str, Any],
    dt: datetime.datetime,
    stats: Dict[str, Any],
) -> Optional[
    Dict[str, Any]
]:

    stats[
        "swiss_fallback_requests"
    ] = (
        stats.get(
            "swiss_fallback_requests",
            0,
        )
        + 1
    )

    code = body.get(
        "swiss_code"
    )

    if code is None:

        code = (
            SWISS_IDS.get(
                body[
                    "name"
                ].lower()
            )
        )

    if code is None:
        return None

    jd = swe.julday(
        dt.year,
        dt.month,
        dt.day,
        (
            dt.hour
            + dt.minute / 60.0
            + dt.second / 3600.0
        ),
    )

    try:

        result = swe.calc_ut(
            jd,
            int(code),
            swe.FLG_SWIEPH | swe.FLG_SPEED,
        )

    except Exception:
        return None

    values = (
        result[0]
        if (
            isinstance(
                result,
                tuple,
            )
            and len(result) == 2
        )
        else result
    )

    if (
        not isinstance(
            values,
            (list, tuple),
        )
        or len(values) < 2
    ):
        return None

    lon = values[0]
    lat = values[1]

    if (
        not _is_valid_number(
            lon
        )
        or not _is_valid_number(
            lat
        )
    ):
        return None

    point = {
        "ecl_lon_deg":
            _normalize_lon(
                float(lon)
            ),

        "ecl_lat_deg":
            float(lat),

        "source":
            "swiss",
    }
    # Node distances are mathematical outputs, not physical ranges.
    if body.get("category") not in ("lunar_nodes", "lunar_apsides") and str(body.get("name", "")).lower() not in ("true_node", "mean_node", "north_node", "lilith"):
        if len(values) > 2 and _is_valid_number(values[2]) and float(values[2]) > 0:
            point["distance_au"] = float(values[2])
            point["distance_source"] = "swiss_geocentric_range"
    flags = result[1] if isinstance(result, tuple) and len(result) == 2 else 0
    if isinstance(flags, int) and flags & swe.FLG_SPEED and len(values) >= 5:
        for field, value in (("longitude_speed", values[3]), ("latitude_speed", values[4])):
            if _is_valid_number(value):
                point[field] = float(value)
                point[field + "_source"] = "swiss_direct_ecliptic_rate"
        if "longitude_speed" in point and point["longitude_speed"] != 0.0:
            point["retrograde"] = point["longitude_speed"] < 0.0
    return point



# ---------------------------------------------------------------------------
# FIXED STARS
# ---------------------------------------------------------------------------


def load_fixed_stars_for_catalog(
    names: Iterable[str],
    reference_dt: Optional[
        datetime.datetime
    ] = None,
) -> Dict[
    str,
    Dict[str, float],
]:

    selected = set(
        names
    )

    if not selected:
        return {}

    path = (
        FIXED_STARS_PRIMARY
        if FIXED_STARS_PRIMARY.exists()
        else FIXED_STARS_FALLBACK
    )

    if not path.exists():
        return {}

    epoch = (
        reference_dt
        or datetime.datetime.now(
            datetime.timezone.utc
        )
    )

    with path.open(
        "r",
        encoding="utf-8",
    ) as f:

        payload = (
            json.load(f)
        )

    stars = payload.get(
        "stars",
        [],
    )

    output: Dict[
        str,
        Dict[str, float],
    ] = {}

    for star in stars:

        star_id = (
            star.get("id")
        )

        if (
            star_id
            not in selected
        ):
            continue

        # Catalog RA/Dec are J2000: publish the apparent position OF DATE.
        try:
            star_pos = fixed_star_of_date(
                star_id,
                star.get("ra_deg"),
                star.get("dec_deg"),
                jd_ut(epoch),
            )
        except Exception:
            star_pos = None

        if not star_pos:
            continue

        lon = star_pos.get("longitude")
        lat = star_pos.get("latitude")

        if (
            _is_valid_number(
                lon
            )
            and _is_valid_number(
                lat
            )
        ):

            output[
                star_id
            ] = {
                "ecl_lon_deg":
                    _normalize_lon(
                        float(lon)
                    ),

                "ecl_lat_deg":
                    float(lat),

                "source":
                    "fixed",

                "right_ascension":
                    float(star_pos["right_ascension"]),

                "declination":
                    float(star_pos["declination"]),
            }

    return output


# ---------------------------------------------------------------------------
# AETHER POINTS
# ---------------------------------------------------------------------------


def _lon_from_day(
    day_transits: Dict[
        str,
        Dict[str, Any],
    ],
    name: str,
) -> Optional[float]:

    entry = (
        day_transits.get(
            name
        )
    )

    if not entry:
        return None

    lon = entry.get(
        "ecl_lon_deg"
    )

    if not _is_valid_number(
        lon
    ):
        return None

    return float(
        lon
    )


def add_aether_points(
    day_transits: Dict[
        str,
        Dict[str, Any],
    ],
    aether_names: Sequence[str],
) -> None:

    sun = _lon_from_day(
        day_transits,
        "Sun",
    )

    moon = _lon_from_day(
        day_transits,
        "Moon",
    )

    mars = _lon_from_day(
        day_transits,
        "Mars",
    )

    jupiter = _lon_from_day(
        day_transits,
        "Jupiter",
    )

    saturn = _lon_from_day(
        day_transits,
        "Saturn",
    )

    venus = _lon_from_day(
        day_transits,
        "Venus",
    )

    formulas = compute_aether_longitudes(
        sun=sun,
        moon=moon,
        venus=venus,
        mars=mars,
        jupiter=jupiter,
        saturn=saturn,
    )

    for name in aether_names:

        value = (
            formulas.get(
                name
            )
        )

        day_transits[
            name
        ] = {
            "ecl_lon_deg":
                (
                    None
                    if value is None
                    else float(value)
                ),

            "ecl_lat_deg":
                (
                    None
                    if value is None
                    else 0.0
                ),

            "source":
                "calculated",
        }



def add_south_node(
    day_transits: Dict[
        str,
        Dict[str, Any],
    ],
    obliquity_deg: Optional[float] = None,
) -> None:
    """South_Node = normalize(True_Node + 180)."""
    true_node = day_transits.get("True_Node")
    if not true_node:
        return
    lon = true_node.get("ecl_lon_deg")
    if not _is_valid_number(lon):
        day_transits["South_Node"] = {
            "ecl_lon_deg": None,
            "ecl_lat_deg": None,
            "source": "unresolved",
            "errors": ["South_Node requires resolved True_Node"],
        }
        return
    south = normalize_shared(float(lon) + 180.0)
    ra, dec = (
        ecliptic_to_equatorial(south, 0.0, obliquity_deg)
        if obliquity_deg is not None
        else ecliptic_to_equatorial(south, 0.0)
    )
    day_transits["South_Node"] = {
        "ecl_lon_deg": south,
        "ecl_lat_deg": 0.0,
        "declination": dec,
        "right_ascension": ra,
        "source": "calculated",
    }


def enrich_day_equatorial_fields(
    day_transits: Dict[str, Dict[str, Any]],
    obliquity_deg: Optional[float] = None,
) -> None:
    """Add declination/RA from ecliptic lon/lat for daily/6mo field parity."""
    for name, entry in list(day_transits.items()):
        if not isinstance(entry, dict):
            continue
        if entry.get("declination") is not None:
            continue
        lon = entry.get("ecl_lon_deg")
        lat = entry.get("ecl_lat_deg")
        if not _is_valid_number(lon) or not _is_valid_number(lat):
            continue
        ra, dec = (
            ecliptic_to_equatorial(float(lon), float(lat), obliquity_deg)
            if obliquity_deg is not None
            else ecliptic_to_equatorial(float(lon), float(lat))
        )
        entry["right_ascension"] = ra
        entry["declination"] = dec

# ---------------------------------------------------------------------------
# BODY RESOLUTION
# ---------------------------------------------------------------------------


def _classify_provider_route(
    chain: Sequence[str],
) -> str:

    if not chain:
        return "no_valid_provider"

    primary = chain[0]

    if primary == "jpl":
        return "jpl_primary"

    if primary == "miriade":
        return "miriade_primary"

    if primary == "swiss":
        return "swiss_primary"

    return "no_valid_provider"


def resolve_moving_body(
    body: Dict[str, Any],
    dt_list: Sequence[
        datetime.datetime
    ],
    stats: Dict[str, Any],
) -> Tuple[
    Dict[
        str,
        Dict[str, Any],
    ],
    List[
        Dict[str, Any]
    ],
]:
    """Resolve one body across the complete supplied forecast grid.

    Mandatory provider priority:

        1. JPL Horizons
        2. Miriade
        3. Swiss Ephemeris

    Unsupported providers are skipped.

    Each subsequent provider receives only dates not resolved by the
    previous provider.

    JPL and Miriade operate using range requests.
    Swiss is local and resolves only remaining dates.
    """

    date_keys = [
        _date_key(dt)
        for dt in dt_list
    ]

    dt_lookup = {
        _date_key(dt):
            dt
        for dt in dt_list
    }

    missing: Set[str] = (
        set(date_keys)
    )

    resolved: Dict[
        str,
        Dict[str, Any],
    ] = {}

    attempted: Dict[
        str,
        List[str],
    ] = {
        key: []
        for key in date_keys
    }

    body_name = body.get(
        "name",
        "unknown",
    )

    # Chain is already ordered:
    #
    # JPL -> Miriade -> Swiss
    #
    # Unsupported providers are absent.
    chain = list(
        body.get(
            "_provider_chain",
            [],
        )
    )

    route = (
        _classify_provider_route(
            chain
        )
    )

    stats.setdefault(
        "provider_route_counts",
        {
            "jpl_primary": 0,
            "miriade_primary": 0,
            "swiss_primary": 0,
            "no_valid_provider": 0,
        },
    )

    stats[
        "provider_route_counts"
    ][route] = (
        stats[
            "provider_route_counts"
        ].get(
            route,
            0,
        )
        + 1
    )

    if not chain:

        print(
            f"[9M] WARNING: "
            f"{body_name} has no "
            "valid provider"
        )

        missing_entries = [
            {
                "date": key,
                "body":
                    body_name,

                "providers_attempted":
                    [],

                "reason":
                    "no_valid_provider_configured",
            }

            for key
            in sorted(
                missing
            )
        ]

        return (
            resolved,
            missing_entries,
        )

    chain_labels = (
        " -> ".join(
            PROVIDER_LABELS.get(
                provider,
                provider,
            )
            for provider
            in chain
        )
    )

    print(
        f"[9M] {body_name} providers: "
        f"{chain_labels}"
    )

    # Execute provider chain exactly as built:
    #
    # JPL -> Miriade -> Swiss
    #
    # Only unresolved dates continue downstream.

    for provider in chain:

        if not missing:
            break

        # ===============================================================
        # JPL HORIZONS — PRIMARY
        # ===============================================================

        if provider == "jpl":

            missing_keys = sorted(
                missing,
                key=lambda key:
                    dt_lookup[key],
            )

            for key in missing_keys:

                attempted[
                    key
                ].append(
                    "JPL"
                )

            missing_dts = [
                dt_lookup[key]
                for key in missing_keys
            ]

            groups = (
                _group_contiguous_dates(
                    missing_dts,
                    (dt_list[1] - dt_list[0]).days if len(dt_list) > 1 else 1,
                )
            )

            for group in groups:

                if not group:
                    continue

                try:

                    jpl_results = (
                        fetch_horizons_range(
                            body,
                            group,
                            stats,
                        )
                    )

                except Exception as exc:

                    print(
                        f"[9M] "
                        f"{body_name}: "
                        f"JPL range failure: "
                        f"{exc}"
                    )

                    jpl_results = {}

                for (
                    key,
                    point,
                ) in (
                    jpl_results.items()
                ):

                    if (
                        key
                        not in missing
                    ):
                        continue

                    resolved[
                        key
                    ] = point

                    missing.discard(
                        key
                    )

        # ===============================================================
        # MIRIADE — SECONDARY
        # ===============================================================

        elif provider == "miriade":

            missing_keys = sorted(
                missing,
                key=lambda key:
                    dt_lookup[key],
            )

            for key in missing_keys:

                attempted[
                    key
                ].append(
                    "Miriade"
                )

            missing_dts = [
                dt_lookup[key]
                for key
                in missing_keys
            ]

            groups = (
                _group_contiguous_dates(
                    missing_dts,
                    (dt_list[1] - dt_list[0]).days if len(dt_list) > 1 else 1,
                )
            )

            for group in groups:

                if not group:
                    continue

                try:

                    miriade_results = (
                        fetch_miriade_range(
                            body,
                            group,
                            stats,
                        )
                    )

                except Exception as exc:

                    print(
                        f"[9M] "
                        f"{body_name}: "
                        f"Miriade range failure: "
                        f"{exc}"
                    )

                    miriade_results = {}

                for (
                    key,
                    point,
                ) in (
                    miriade_results.items()
                ):

                    if (
                        key
                        not in missing
                    ):
                        continue

                    resolved[
                        key
                    ] = point

                    missing.discard(
                        key
                    )

        # ===============================================================
        # SWISS EPHEMERIS — FINAL LOCAL FALLBACK
        # ===============================================================

        elif provider == "swiss":

            for key in sorted(
                list(
                    missing
                )
            ):

                attempted[
                    key
                ].append(
                    "Swiss"
                )

                point = (
                    fetch_swiss_point(
                        body,
                        dt_lookup[key],
                        stats,
                    )
                )

                if point is None:
                    continue

                resolved[
                    key
                ] = point

                missing.discard(
                    key
                )

    missing_entries = [
        {
            "date":
                key,

            "body":
                body_name,

            "providers_attempted":
                attempted[key],
        }

        for key
        in sorted(
            missing
        )
    ]

    print(
        f"[9M] "
        f"{body_name}: "
        f"resolved "
        f"{len(resolved)}/"
        f"{len(date_keys)}"
    )

    return (
        resolved,
        missing_entries,
    )


# ---------------------------------------------------------------------------
# ATOMIC OUTPUT
# ---------------------------------------------------------------------------


def write_output_atomic(
    path: Path,
    payload: Dict[str, Any],
) -> None:

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    fd, tmp_name = (
        tempfile.mkstemp(
            dir=str(
                path.parent
            ),
            suffix=".tmp.json",
        )
    )

    try:

        try:

            fh = os.fdopen(
                fd,
                "w",
                encoding="utf-8",
            )

        except Exception:

            os.close(
                fd
            )

            raise

        with fh:

            json.dump(
                payload,
                fh,
                indent=2,
            )

        os.replace(
            tmp_name,
            path,
        )

    except Exception:

        try:

            os.unlink(
                tmp_name
            )

        except OSError:
            pass

        raise


# ---------------------------------------------------------------------------
# COMPLETE SIX-MONTH GENERATION
# ---------------------------------------------------------------------------


def generate_six_month_feed(
    start_dt: Optional[
        datetime.datetime
    ] = None,
) -> Tuple[
    Dict[str, Any],
    Dict[str, Any],
]:

    started = (
        time.perf_counter()
    )

    utc_now = (
        start_dt.astimezone(
            datetime.timezone.utc
        )
        if start_dt
        else datetime.datetime.now(
            datetime.timezone.utc
        )
    )

    dt_list = _forecast_samples(utc_now)

    date_keys = [
        _date_key(dt)
        for dt
        in dt_list
    ]

    (
        moving_bodies,
        fixed_star_names,
        aether_names,
    ) = (
        load_catalog_targets()
    )

    fixed_star_positions = (
        load_fixed_stars_for_catalog(
            fixed_star_names,
            reference_dt=(
                dt_list[0]
            ),
        )
    )

    transits: Dict[
        str,
        Dict[
            str,
            Dict[str, Any],
        ],
    ] = {
        day: {}
        for day
        in date_keys
    }

    total_points = (
        len(moving_bodies)
        * len(dt_list)
    )

    stats: Dict[
        str,
        Any,
    ] = {
        "jpl_range_requests":
            0,

        "jpl_range_failures":
            0,

        "jpl_retries":
            0,

        "jpl_timeouts":
            0,

        "miriade_fallback_requests":
            0,

        "miriade_range_requests":
            0,

        "miriade_points_resolved":
            0,

        "swiss_fallback_requests":
            0,

        "provider_route_counts": {
            "jpl_primary":
                0,

            "miriade_primary":
                0,

            "swiss_primary":
                0,

            "no_valid_provider":
                0,
        },
    }

    missing: List[
        Dict[str, Any]
    ] = []

    resolved_points = 0

    for body in moving_bodies:

        (
            body_points,
            body_missing,
        ) = (
            resolve_moving_body(
                body,
                dt_list,
                stats,
            )
        )

        for day in date_keys:

            point = (
                body_points.get(
                    day
                )
            )

            if point is None:
                continue

            transits[
                day
            ][
                body["name"]
            ] = point

            resolved_points += 1

        missing.extend(
            body_missing
        )

    # Fixed stars and Aether points are added after moving-body resolution.
    # They do not affect moving-body coverage.
    dt_by_key = {
        _date_key(dt): dt
        for dt in dt_list
    }

    for day in date_keys:

        day_transits = (
            transits[day]
        )

        day_dt = dt_by_key[day]

        # Fixed stars: apparent of date for THIS sample instant.
        day_star_positions = (
            load_fixed_stars_for_catalog(
                fixed_star_names,
                reference_dt=day_dt,
            )
        )

        day_obliquity = true_obliquity_deg(
            jd_ut(day_dt)
        )

        for (
            star_name,
            star_data,
        ) in (
            day_star_positions.items()
        ):

            day_transits[
                star_name
            ] = dict(
                star_data
            )

        add_aether_points(
            day_transits,
            aether_names,
        )

        add_south_node(
            day_transits,
            day_obliquity,
        )

        enrich_day_equatorial_fields(
            day_transits,
            day_obliquity,
        )

        for name, point in day_transits.items():
            if point["source"] in ("swiss","fixed","calculated"):
                point["epoch_utc"] = day_dt.isoformat()
                point["epoch_source"] = {
                    "swiss": "swiss_calculation_input",
                    "fixed": "fixed_star_of_date_calculation_input",
                    "calculated": "derived_grid_epoch_not_provider_observation",
                }[point["source"]]
            point["point_kind"] = ("lunar_node" if name in ("True_Node","Mean_Node","South_Node")
                else "derived_aether" if name in aether_names else "fixed_star" if point["source"]=="fixed"
                else "physical_body")

    supplemental_apogees = {}
    for day, epoch in zip(date_keys, dt_list):
        points = {}
        for name, definition, code in (
            ("Lilith_Mean_Apogee", "SE_MEAN_APOG", swe.MEAN_APOG),
            ("Lilith_Osculating_Apogee", "SE_OSCU_APOG", swe.OSCU_APOG),
        ):
            try:
                vals, flags = swe.calc_ut(jd_ut(epoch), code, swe.FLG_SWIEPH | swe.FLG_SPEED)
            except swe.Error:
                continue
            if len(vals) < 2 or not all(_is_valid_number(v) for v in vals[:2]):
                continue
            lon, lat = _normalize_lon(float(vals[0])), float(vals[1])
            ra, dec = ecliptic_to_equatorial(lon, lat, true_obliquity_deg(jd_ut(epoch)))
            point = {"ecl_lon_deg":lon,"ecl_lat_deg":lat,"right_ascension":ra,"declination":dec,
                     "source":"swiss","point_kind":"calculated_lunar_apogee","definition":definition,
                     "epoch_utc":epoch.isoformat(),"epoch_source":"swiss_calculation_input"}
            if flags & swe.FLG_SPEED and len(vals) >= 5:
                for field,val in (("longitude_speed", vals[3]), ("latitude_speed", vals[4])):
                    if _is_valid_number(val):
                        point[field] = float(val)
                        point[field+"_source"] = "swiss_direct_ecliptic_rate"
            points[name] = point
        supplemental_apogees[day] = points
    duration = (
        time.perf_counter()
        - started
    )

    coverage = (
        resolved_points
        / total_points
        if total_points
        else 0.0
    )

    start_range = (
        dt_list[0]
    )

    end_range = start_range + relativedelta(months=HORIZON_MONTHS) - datetime.timedelta(days=1)

    generated = datetime.datetime.now(datetime.timezone.utc)
    pacific_zone = pytz.timezone("America/Los_Angeles")
    data: Dict[
        str,
        Any,
    ] = {
        "engine_version":
            "ZodiacOracle.NineMonthTransit.v1",

        "provenance": {
            "catalog_path": "config/celestial_catalog.json",
            "provider_order": ["horizons", "miriade", "swiss", "fixed_star_catalog", "calculated"],
            "aether_formulas": [
                "Aetheric_SunMoon_Midpoint",
                "Aetheric_Jovian_Arc",
                "Aetheric_Elemental_Balance",
            ],
            "no_fabricated_positions": True,
            "houses_policy": "user_specific_downstream",
        },

        "meta": {
            "generated_at_utc":
                generated.isoformat(),

            "generated_at_pacific":
                generated.astimezone(pacific_zone).isoformat(),

            "type":
                "9-month overlay",

            "forecast_start_date": start_range.date().isoformat(),
            "forecast_end_date": end_range.date().isoformat(),
            "sample_interval_days": SAMPLE_STEP_DAYS,
            "snapshot_count": len(dt_list),
            "nominal_sample_timestamps_utc": {day: dt.isoformat() for day, dt in zip(date_keys, dt_list)},
            "nominal_sample_timestamps_pacific": {day: dt.astimezone(pacific_zone).isoformat() for day, dt in zip(date_keys, dt_list)},
            "range_pacific": [dt.astimezone(pacific_zone).isoformat() for dt in (start_range,end_range)],
            "pacific_zone": "America/Los_Angeles",
            "coordinate_epoch": "of each sample date",
            "field_units": {"ecl_lon_deg": "deg", "ecl_lat_deg": "deg", "right_ascension": "deg", "declination": "deg",
                            "distance_au": "AU", "longitude_speed": "deg/day", "latitude_speed": "deg/day"},
            "time_basis": "Nominal grid preserves UTC time of day. JPL range queries use minute precision; do not infer sub-minute source precision.",
            "motion_basis": "Swiss direct and unit-verified Miriade ecliptic rates only where returned. Sampled finite differences and station estimates are separate; not raw observations.",

            "range_utc": [
                start_range.isoformat(),
                end_range.isoformat(),
            ],

            "range":
                (
                    f"{start_range.strftime('%Y-%m-%d')} "
                    f"to "
                    f"{end_range.strftime('%Y-%m-%d')}"
                ),

            "source_order": [
                "jpl",
                "miriade",
                "swiss",
                "fixed",
                "calculated",
            ],
        },

        "coordinate_frame": "GEOCENTRIC_APPARENT_ECLIPTIC_TRUE_EQUINOX_OF_DATE",
        "transits":
            transits,
        "supplemental_calculated_points": {
            "note": "Not included in the fixed 78-target roster. Lunar apogee definitions are distinct and not physical bodies.",
            "transits": supplemental_apogees,
        },

        "coverage":
            coverage,

        "resolved_points":
            resolved_points,

        "total_points":
            total_points,

        "missing":
            missing,

        "moving_body_count":
            len(
                moving_bodies
            ),

        "runtime": {
            "duration_seconds":
                duration,

            "jpl_range_requests":
                stats[
                    "jpl_range_requests"
                ],

            "jpl_range_failures":
                stats[
                    "jpl_range_failures"
                ],

            "jpl_retries":
                stats[
                    "jpl_retries"
                ],

            "jpl_timeouts":
                stats[
                    "jpl_timeouts"
                ],

            "miriade_fallback_requests":
                stats[
                    "miriade_fallback_requests"
                ],

            "miriade_range_requests":
                stats[
                    "miriade_range_requests"
                ],

            "miriade_points_resolved":
                stats[
                    "miriade_points_resolved"
                ],

            "swiss_fallback_requests":
                stats[
                    "swiss_fallback_requests"
                ],

            "provider_route_counts":
                stats[
                    "provider_route_counts"
                ],

            "missing_points":
                len(
                    missing
                ),

            "resolved_points":
                resolved_points,
        },
    }

    return (
        data,
        stats,
    )


# ---------------------------------------------------------------------------
# CLI ENTRY
# ---------------------------------------------------------------------------


def main() -> None:

    data, _stats = (
        generate_six_month_feed()
    )

    pacific = datetime.datetime.fromisoformat(data["meta"]["generated_at_pacific"])

    filename = (
        "feed_overlay_9month_"
        f"{pacific.strftime('%b-%d-%Y_%I-%M%p')}"
        "_Pacific.json"
    )

    outpath = (
        ROOT
        / "docs"
        / filename
    )

    if outpath.exists():
        raise FileExistsError(f"Refusing to overwrite timestamped archive: {outpath}")
    write_output_atomic(outpath, data)
    if github_output := os.environ.get("GITHUB_OUTPUT"):
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write(f"archive={outpath.relative_to(ROOT)}\n")

    # Derived layer (separate files under docs/derived/; raw feed untouched):
    # finite-difference speeds, authoritative true stations and the reference
    # transit-to-natal report (embedded daily-feed natal = test data only).
    try:
        from scripts.sixmonth_derived import latest_daily_feed, run as run_derived

        derived_paths = run_derived(outpath, latest_daily_feed())
        for label, path in derived_paths.items():
            print(f"   derived {label:<18}: {path}")
    except Exception as exc:  # raw feed is still written; CI validates derived separately
        print(f"[WARN] nine-month derived layer failed: {exc}")

    print(
        "✅ 9-month feed generation complete"
    )

    print(
        f"   moving bodies             : "
        f"{data['moving_body_count']}"
    )

    print(
        f"   date samples              : "
        f"{len(data['transits'])}"
    )

    print(
        f"   total_points              : "
        f"{data['total_points']}"
    )

    print(
        f"   resolved_points           : "
        f"{data['resolved_points']}"
    )

    print(
        f"   coverage                  : "
        f"{data['coverage']:.6f}"
    )

    print(
        f"   missing points            : "
        f"{len(data['missing'])}"
    )

    print(
        f"   jpl range requests        : "
        f"{data['runtime']['jpl_range_requests']}"
    )

    print(
        f"   jpl range failures        : "
        f"{data['runtime']['jpl_range_failures']}"
    )

    print(
        f"   jpl retries               : "
        f"{data['runtime']['jpl_retries']}"
    )

    print(
        f"   jpl timeouts              : "
        f"{data['runtime']['jpl_timeouts']}"
    )

    print(
        f"   miriade range requests    : "
        f"{data['runtime']['miriade_range_requests']}"
    )

    print(
        f"   miriade points resolved   : "
        f"{data['runtime']['miriade_points_resolved']}"
    )

    print(
        f"   miriade fallback requests : "
        f"{data['runtime']['miriade_fallback_requests']}"
    )

    print(
        f"   swiss fallback requests   : "
        f"{data['runtime']['swiss_fallback_requests']}"
    )

    print(
        f"   provider route counts     : "
        f"{data['runtime']['provider_route_counts']}"
    )

    print(
        f"   duration_seconds          : "
        f"{data['runtime']['duration_seconds']:.2f}"
    )

    print(
        f"   output                    : "
        f"{outpath}"
    )


if __name__ == "__main__":
    main()

