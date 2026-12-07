#!/usr/bin/env python3
"""Validate the full nine-month archive before writing stable raw and coverage."""
from __future__ import annotations
import argparse,hashlib,json,math,os,tempfile
from collections import Counter
from datetime import datetime,timedelta,timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from dateutil.relativedelta import relativedelta

ROOT=Path(__file__).resolve().parents[1]
FRAME="GEOCENTRIC_APPARENT_ECLIPTIC_TRUE_EQUINOX_OF_DATE"
PAC=ZoneInfo("America/Los_Angeles")
ALLOWED={"jpl","miriade","swiss","fixed","calculated"}
NODES={"True_Node","Mean_Node","South_Node"}
AETHER={"Aetheric_SunMoon_Midpoint","Aetheric_Jovian_Arc","Aetheric_Elemental_Balance"}
SOURCES={
 "jpl":{"epoch":{"jpl_returned_observer_epoch"},"range":{"jpl_observer_delta"},"lon":set(),"lat":set()},
 "miriade":{"epoch":{"miriade_returned_utc_epoch"},"range":{"miriade_dobs"},"lon":{"miriade_native_ecliptic_muLoncosLat_div_cosLat"},"lat":{"miriade_native_ecliptic_muLat"}},
 "swiss":{"epoch":{"swiss_calculation_input"},"range":{"swiss_geocentric_range"},"lon":{"swiss_direct_ecliptic_rate"},"lat":{"swiss_direct_ecliptic_rate"}},
 "fixed":{"epoch":{"fixed_star_of_date_calculation_input"},"range":set(),"lon":set(),"lat":set()},
 "calculated":{"epoch":{"derived_grid_epoch_not_provider_observation"},"range":set(),"lon":set(),"lat":set()},
}
def strict_json(data):
    def pairs(items):
        result={}
        for k,v in items:
            if k in result:raise ValueError(f"Duplicate JSON key: {k}")
            result[k]=v
        return result
    def invalid(k):raise ValueError(f"Non-finite JSON number: {k}")
    return json.loads(data,object_pairs_hook=pairs,parse_constant=invalid)

def require(test,why):
    if not test:raise ValueError(why)

def instant(raw):
    x=datetime.fromisoformat(raw.replace("Z","+00:00"))
    require(x.tzinfo is not None,"Timestamp needs an explicit offset")
    return x

def numeric(x,lo,hi,upper=True):
    return (type(x) in (float,int) and math.isfinite(x) and lo<=x and (x<=hi if upper else x<hi))

def kind(body,source):
    if body in NODES:return "lunar_node"
    if body in AETHER:return "derived_aether"
    if source=="fixed":return "fixed_star"
    return "physical_body"

def validate(raw,expected,require_current=True):
    p=strict_json(raw); meta=p["meta"]; days=p["transits"]
    require(p.get("coordinate_frame")==FRAME,"Wrong or absent coordinate frame")
    require(p.get("provenance",{}).get("no_fabricated_positions") is True,"Missing no-fabrication declaration")
    require(meta["type"]=="9-month overlay" and meta["sample_interval_days"]==2,"Wrong horizon or cadence")
    start,end=map(instant,meta["range_utc"])
    require(start.utcoffset()==end.utcoffset()==timedelta(0),"Expected UTC schedule")
    wanted_end=start+relativedelta(months=9)-timedelta(days=1)
    require(end==wanted_end,"Incorrect rolling 9-calendar-month date boundary")
    require(meta["forecast_start_date"]==str(start.date()) and meta["forecast_end_date"]==str(end.date()),"Range labels disagree")
    schedule={str(x.date()):x for i in range(0,(end-start).days+1,2) for x in [start+timedelta(days=i)]}
    require(list(days)==list(schedule) and meta["snapshot_count"]==len(schedule),"Gaps, count, order or cadence mismatch")
    require(136<=len(schedule)<=139,"Unexpected nine-month snapshot count")
    require(len(expected)==78 and len(set(expected))==78 and NODES|AETHER<=set(expected),"Pinned roster invalid")
    generated=instant(meta["generated_at_utc"])
    generated_local=instant(meta["generated_at_pacific"])
    require(generated.utcoffset()==timedelta(0),"Expected generated_at_utc")
    # Older generator emitted the UTC/Pacific views as consecutive calls; permit <1 s in explicit archive mode.
    require(abs((generated-generated_local).total_seconds())<(0.000001 if require_current else 1),"Generation clock disagreement")
    require(generated_local.utcoffset()==generated.astimezone(PAC).utcoffset(),"Pacific zone offset disagreement")
    require(generated.date()==start.date(),"Publication must begin on generation date")
    require(not p["missing"] and p["coverage"]==1 and p["resolved_points"]==p["total_points"],"Unresolved moving-body positions")
    nom=meta["nominal_sample_timestamps_utc"]
    require(set(nom)==set(schedule),"UTC timestamp roster")
    local=meta.get("nominal_sample_timestamps_pacific")
    if require_current:
        require(meta.get("pacific_zone")=="America/Los_Angeles" and set(local or {})==set(schedule),"Missing Pacific clock metadata")
        require([instant(t) for t in meta.get("range_pacific",())]==[start,end],"Pacific range mismatch")
    providers=Counter(); types=Counter(); available=Counter(); per_provider={}; row_sources=Counter()
    for d,slot in schedule.items():
        require(instant(nom[d])==slot and instant(nom[d]).utcoffset()==timedelta(0),f"{d}: nominal UTC slot mismatch")
        if local is not None:
            lt=instant(local[d]); require(lt==slot and lt.utcoffset()==slot.astimezone(PAC).utcoffset(),f"{d}: Pacific slot mismatch")
        rows=days[d]
        require(set(rows)==set(expected),f"{d}: missing {sorted(set(expected)-set(rows))}; extra {sorted(set(rows)-set(expected))}")
        for obj,row in rows.items():
            ident=f"{d}/{obj}"
            for name,lo,hi,closed in (("ecl_lon_deg",0,360,False),("ecl_lat_deg",-90,90,True),("right_ascension",0,360,False),("declination",-90,90,True)):
                require(numeric(row.get(name),lo,hi,closed),f"{ident}: invalid {name}")
                available[name]+=1
            source=row.get("source"); require(source in ALLOWED,f"{ident}: source missing or invalid")
            obj_kind=kind(obj,source)
            if require_current:
                require(row.get("point_kind")==obj_kind,f"{ident}: point-kind mismatch")
            require((obj_kind=="derived_aether" or obj=="South_Node")== (source=="calculated"),f"{ident}: source-kind mismatch")
            if obj in ("True_Node","Mean_Node"):require(source=="swiss",f"{ident}: distinct node definition must come from Swiss")
            providers[source]+=1;types[obj_kind]+=1; counts=per_provider.setdefault(source,Counter()); counts["rows"]+=1
            if "epoch_utc" in row:
                epoch=instant(row["epoch_utc"])
                require(epoch.utcoffset()==timedelta(0) and abs((epoch-slot).total_seconds())<=(61 if source=="jpl" else 1),f"{ident}: incompatible row epoch")
                require(row.get("epoch_source") in SOURCES[source]["epoch"],f"{ident}: unverified row epoch provenance")
                available["epoch_utc"]+=1;counts["epoch_utc"]+=1;row_sources[row["epoch_source"]]+=1
            elif require_current and source in {"swiss","fixed","calculated"}:
                raise ValueError(f"{ident}: local source calculation epoch required")
            for value,src,typ in (("distance_au","distance_source","range"),("longitude_speed","longitude_speed_source","lon"),("latitude_speed","latitude_speed_source","lat")):
                if value in row:
                    require(obj_kind not in {"derived_aether","fixed_star"} and (typ!="range" or obj_kind=="physical_body"),f"{ident}: {value} is not applicable")
                    require(row.get(src) in SOURCES[source][typ] and numeric(row[value],0 if typ=="range" else -math.inf,math.inf) and (typ!="range" or row[value]>0),f"{ident}: invalid {value} or provenance")
                    available[value]+=1;counts[value]+=1
            require(not any(k in row for k in ("station","station_time","exact_event_time","applying_state")),f"{ident}: inferred/exact station data is not part of raw positions")
        delta=(rows["South_Node"]["ecl_lon_deg"]-rows["True_Node"]["ecl_lon_deg"])%360
        require(abs(delta-180)<1e-7,f"{d}: incorrect true-axis South Node")
    supplemental=p.get("supplemental_calculated_points",{}).get("transits",{})
    if require_current:
        require(set(supplemental)==set(schedule),"Supplemental apogee schedule missing")
    apogee_counts=Counter()
    apogee_defs={"Lilith_Mean_Apogee":"SE_MEAN_APOG","Lilith_Osculating_Apogee":"SE_OSCU_APOG"}
    for day,records in supplemental.items():
        for name,row in records.items():
            require(name in apogee_defs and row.get("definition")==apogee_defs[name] and row.get("source")=="swiss"
              and row.get("point_kind")=="calculated_lunar_apogee" and row.get("epoch_source")=="swiss_calculation_input"
              and instant(row.get("epoch_utc",""))==schedule[day],f"{day}: unverified apogee definition")
            require(numeric(row.get("ecl_lon_deg"),0,360,False) and numeric(row.get("ecl_lat_deg"),-90,90)
              and numeric(row.get("right_ascension"),0,360,False) and numeric(row.get("declination"),-90,90),f"{day}: invalid apogee coordinates")
            require("distance_au" not in row and "station" not in row,"Apogee physical range or station unsupported")
            for rate in ("longitude_speed","latitude_speed"):
                if rate in row:
                    require(row.get(rate+"_source")=="swiss_direct_ecliptic_rate" and numeric(row[rate],-math.inf,math.inf),"Invalid apogee rate")
            apogee_counts[name]+=1
    rows=len(days)*len(expected)
    return {"status":"PASS","start_date":meta["forecast_start_date"],"end_date_inclusive":meta["forecast_end_date"],
        "sample_count":len(days),"calendar_days_between_samples":2,"objects_per_sample":len(expected),"rows":rows,
        "generated_at_utc":meta["generated_at_utc"],"generated_at_pacific":meta["generated_at_pacific"],"frame":FRAME,
        "sha256":hashlib.sha256(raw).hexdigest(),"raw_bytes":len(raw),"source_counts":dict(providers),
        "source_field_counts":{k:dict(v) for k,v in per_provider.items()},"point_kind_counts":dict(types),
        "field_counts":dict(available),"row_epoch_basis_counts":dict(row_sources),
        "validation_checks":["duplicate keys and non-finite values rejected","nine calendar months and two-day UTC grid","exact reviewed 78-name roster each day","coordinate ranges and provider provenance","unresolved moving positions rejected","true-axis South geometry","byte-identical stable raw and archive"],
        "supplemental_apogee_counts":{k:apogee_counts[k] for k in apogee_defs},
        "limits":{"lilith":"No core roster change. Supplemental Swiss mean and osculating lunar apogees, where calculated, are separate nonphysical points and require explicit downstream support.",
        "nodes":"True and Mean are separate Swiss definitions; South derives from True +180 degrees. No separate Mean South invented.",
        "motion":"Provider-native rates only where verified (Swiss/matching Miriade). JPL observer q31 supplies angles, not their ecliptic derivatives. Derived finite differences and station estimates are separate; none in raw.",
        "time":"Nominal grid is not provider epoch. JPL may be minute precision; local calculation/derived epochs are explicitly labeled. No unsupplied row time is copied from nominal grid.",
        "distance":"Positive geocentric AU where verified; JPL delta, Miriade Dobs, or Swiss range. No synthetic range for nodes or derived points.",
        "coordinate_note":"Right ascension and declination may be derived from of-date ecliptic coordinates; raw ephemeris sweep is not independently reproduced for every body.",
        "catalog_sources":{"jpl":"https://ssd.jpl.nasa.gov/horizons/manual.html","miriade":"https://vo.imcce.fr/webservices/miriade/","swiss":"https://www.astro.com/swisseph/swephprg.htm"}}}

def atomic(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        tmp=Path(f.name); f.write(data)
    try:os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)

def main():
    ap=argparse.ArgumentParser(description=__doc__); ap.add_argument("archive",type=Path)
    ap.add_argument("--target",type=Path,default=ROOT/"docs")
    ap.add_argument("--archive-compatibility",action="store_true",help="Validate a pre-contract immutable archival file; no fields are added.")
    a=ap.parse_args()
    raw=a.archive.read_bytes()
    report=validate(raw,strict_json((ROOT/"config/nine_month_expected_roster.json").read_bytes()),not a.archive_compatibility)
    report["timestamped_archive"]=a.archive.name
    report["prior_archive_compatibility"]=a.archive_compatibility
    coverage=(json.dumps(report,indent=2,ensure_ascii=False,sort_keys=True)+"\n").encode()
    # Validate everything before stable aliases are prepared; Git publishes all outputs in one commit.
    atomic(a.target/"nine_month_coverage.json",coverage)
    atomic(a.target/"feed_overlay_9month.json",raw)
    require((a.target/"feed_overlay_9month.json").read_bytes()==raw,"Stable bytes altered")
    print(f"9-month release validated: {report['sample_count']}×{report['objects_per_sample']}, SHA-256 {report['sha256']}")
if __name__=="__main__":main()
