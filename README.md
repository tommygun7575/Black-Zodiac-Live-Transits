# Black Zodiac Live Transits

Deterministic daily transit pipeline with tiered ephemeris sourcing:
1. NASA JPL Horizons
2. IMCCE Miriade fallback
3. Swiss Ephemeris local fallback

## Pipeline layout

```text
repo/
  scripts/
    fetch_ephemeris.py
    generate_transits.py
    calculate_aspects.py
    overlay_engine.py
  config/
    celestial_catalog.json
    natal_profiles.json
  output/
    daily_overlays/
  .github/workflows/
    generate_daily_transits.yml
```

## Run locally

```bash
pip install -r requirements.txt
PYTHONPATH=$(pwd) python scripts/generate_transits.py --date 2026-03-11
latest=$(ls -t output/daily_overlays/daily_overlay_*.json | head -n 1)
PYTHONPATH=$(pwd) python scripts/validate_output_schema.py "$latest"
```

## Provider outages and retries

Live Horizons requests bypass astroquery's response cache. Horizons can return
HTTP 200 containing a server error; caching that body would make retries replay
the outage even after the service recovers. Daily and six-month requests contact
Horizons again on each attempt. Existing bounded retries and the daily circuit
breaker remain in place.

This does not replace upstream ephemeris availability. When Horizons, Miriade,
and the installed Swiss files cannot resolve a target, it remains explicitly
unresolved and the daily completeness gate must fail. No old positions are
relabeled as current, and no targets are removed to pass the gate. The read-only
`ephemeris-regression-tests` workflow tests outages and recovery without
publishing a dataset or deploying the site.

## Motion, station and derived-layer rules (2026-10-08)

- **Daily (`ZodiacOracle.DailyTransit.v3`)** — current activation. Motion uses `longitude_speed` only (`velocity` is provider-native and never zodiac speed). Fixed stars: `station=false`, `motion_status="fixed"`. Aether points, Sun, Moon and lunar nodes never produce station events. Null `longitude_speed` stays `motion_status="unresolved"` with `motion_fallback_available=["weekly_6h_difference","six_month_series"]`. The daily feed is not the authoritative station source. `calculated_harmonics` rows are `scope="transit_to_transit_sky_geometry"`; the embedded natal/houses/Arabic Parts blocks are `data_role=reference_test_data`. CI: `scripts/validate_daily_motion.py` writes `docs/derived/daily_motion_validation_YYYY_MM_DD.json`.
- **Six-month (`ZodiacOracle.SixMonthTransit.v3`)** — raw feed untouched. `scripts/sixmonth_derived.py` writes `docs/derived/sixmonth_derived_<stamp>.json`: sample instants = `meta.range_utc[0] + i days` (actual time of day, not midnight), speeds `wrap180(L[i+1]-L[i-1])/2` (one-sided at edges, `speed_source="six_month_central_difference"`), and authoritative true stations (physical bodies only, quadratic-vertex refinement, Swiss cross-check). `scripts/transit_to_natal.py` is a generic transit-to-natal engine (any natal chart). The reference report against the daily-feed embedded natal is test data only: `docs/derived/sixmonth_transit_to_natal_reference_<stamp>.json`. Orbs and rules: `config/transit_to_natal_rules.json` (copied from the Luminous Gate `aspects_orbs`). Workflow `sixmonth_derived.yml` derives the layer for an existing raw feed without regenerating it.


## Active extended forecast (nine months)

- [Latest validated raw feed](docs/feed_overlay_9month.json)
- [Coverage and checksum](docs/nine_month_coverage.json)
- Original timestamped archives remain under `docs/feed_overlay_9month_*.json`; the stable raw file is an exact byte copy of its named archive. The coverage report is separate, not an upload substitute for the raw feed.

The 78 canonical targets are checked at each two-calendar-day UTC sample across
the rolling horizon. Time metadata distinguishes the UTC grid, Pacific
representation, provider-returned epochs and local computation/derived epochs.
Supplemental Swiss mean/osculating lunar apogees are nonphysical and separate
from that inventory; True/Mean Nodes are distinct and South derives from True.
Only explicit ecliptic rates appear in the raw feed. Separate station and motion
reports are estimates, not exact events or an alias for provider-native rates.
Archived six-month data and legacy Python/schema compatibility names remain.
Daily publishing, downstream apps, and private project inputs are not changed.
