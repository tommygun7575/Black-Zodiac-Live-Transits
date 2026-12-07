import json,math,unittest
from pathlib import Path
from scripts.generate_feed_6month import _miriade_optional,_returned_utc
from scripts.publish_nine_month import ROOT,strict_json,validate

class NineMonthPublicationTests(unittest.TestCase):
    def test_native_miriade_fixture_stays_in_correct_quantity_and_units(self):
        p={"ecl_lat_deg":2+29/60+40.535/3600}
        row={"dobs":1.1206651445494424,"muloncoslat":.80691910559827928,"mulat":.065535311957862621,"rv":-15.124864242280077}
        payload={"ephemeris":{"time_scale":"UTC","reference_frame":{"type":"apparent (true equator; equinoxe of the date)","plane":"ecliptic","center":"geocenter"}},
                 "unit":{"Dobs":"au","muLoncosLat":"arcsec/min","muLat":"arcsec/min","RV":"km/s"}}
        _miriade_optional(p,row,payload)
        self.assertAlmostEqual(p["longitude_speed"],.323073808480608)
        self.assertAlmostEqual(p["latitude_speed"],.026214124783145)
        self.assertEqual(p["distance_au"],row["dobs"])
        self.assertNotIn("rv",p)
        bad={"ecl_lat_deg":0}
        payload["ephemeris"]["reference_frame"]["plane"]="equator"
        _miriade_optional(bad,row,payload)
        self.assertEqual({"ecl_lat_deg":0},bad)

    def test_no_fabricated_time_or_ambiguous_json(self):
        self.assertIsNone(_returned_utc(None))
        self.assertIsNone(_returned_utc("not-a-provider-timestamp"))
        self.assertEqual(_returned_utc("2026-Dec-07 12:00").isoformat(),"2026-12-07T12:00:00+00:00")
        for invalid in ('{"x":1,"x":2}','{"x":NaN}'):
            with self.assertRaises(ValueError): strict_json(invalid)

    def test_pinned_archive_exact_inventory(self):
        path=ROOT/"docs/feed_overlay_9month_Dec-07-2026_10-51AM_Pacific.json"
        data=path.read_bytes(); roster=strict_json((ROOT/"config/nine_month_expected_roster.json").read_bytes())
        r=validate(data,roster,False)
        self.assertEqual((137,78,10686),(r["sample_count"],r["objects_per_sample"],r["rows"]))
        p=json.loads(data); p["transits"][next(iter(p["transits"]))].pop("Sun")
        with self.assertRaises(ValueError):validate(json.dumps(p).encode(),roster,False)
        with self.assertRaises(ValueError):validate(data,roster,True)

if __name__=="__main__": unittest.main()
