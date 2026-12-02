# Flood depth sources

Flood depth used to work only in the one installed Texas Water Development Board
(TWDB) tile around San Antonio. Each point now uses **one** depth source: the most
detailed one that maps a depth there. The code is in `flood_sources.py`.

| Order | Source | Coverage | Floods | Cell size | What it models |
| --- | --- | --- | --- | --- | --- |
| 1 | TWDB 2025 existing conditions, scenario 5 | Installed Texas tiles (now `n29w99`) | 20%, 10%, 1%, 0.2% | 3 m | Rain and river flooding combined |
| 2 | FEMA Base Level Engineering (BLE), USGS-hosted service | BLE study areas, mostly Texas and Oklahoma | 1%, 0.2% | 10 ft | River flooding |
| 3 | JRC global river flood hazard maps v2.1 (Copernicus GloFAS) | All land tiles, read from JRC's server (installed tiles are used first) | 10%, 5%, 2%, 1.33%, 1%, 0.5%, 0.2% (10- to 500-year) | ~90 m | Larger rivers only |
| 4 | FEMA flood zone (National Flood Hazard Layer), last resort | FEMA's digital flood maps | One level: 1% (zones A, AE, AH, AO, V, VE…) or 0.2% (shaded Zone X) | Map polygons | Which flood reaches the point, usually not how deep |

The flood zone is not a depth model. In a high-risk zone it says the 1%-a-year flood
reaches the point, so the level is 0 m (any flooding) at 1%; Zone AO adds FEMA's own
mapped 1% depth. Shaded Zone X means the 0.2% flood reaches the point but the 1% one
does not, so the chance of any flooding is between 0.2% and 1% (0.2% is shown). A
typed depth then gets a bound ("at most 1%" for a deeper flood), never an
extrapolation. Unshaded Zone X (minimal hazard), Zone D (not determined) and
unmapped areas give no level. Ground elevation is not subtracted from FEMA's base
flood elevation: the two use reference heights the app cannot confirm match, and
the elevation service takes 11–29 s.

When no source has a level, the maps still rule something out, so the point gets an
upper bound (shown as "< x%", never as an estimate), most informative map first:

| What the maps say | Bound |
| --- | --- |
| TWDB covers the point and shows no flooding in its 500-year flood | < 0.2% (rain and river) |
| FEMA Zone X behind a levee | < 1% (levees are accredited for the 100-year flood) |
| FEMA Zone X, minimal hazard | < 0.2% |
| JRC covers the point and shows no flooding in its 500-year flood | < 0.2% (rivers only) |

Only points outside every map (no TWDB tile, no FEMA BLE depth, no JRC tile, no
digital FEMA map or Zone D) stay unavailable, and the reason lists every source
checked. With JRC read remotely, that is now mainly ocean, and times when a
service is down. A bound is not a statement
of no flood risk: the maps can miss flooding.

## Why one source per point

The sources come from different models and disagree. The tests below compared them
at the same San Antonio points. A curve built from two sources (say TWDB's 1% depth
and FEMA's 0.2% depth) would get its slope from that disagreement rather than from
the flood, so an estimate for a typed depth would be mostly noise. Each result
names its source (`flood_source`, `source_name`, and the map's flood panel).

Areas follow the same rule. A 5×5 area grid keeps only the most detailed source
present, and grid points that have depths only from another source are left out,
with a note, rather than averaged in.

## Comparison tests (San Antonio tile, November 29, 2026)

**TWDB vs FEMA BLE**, 50 random points (40 flooded in TWDB's 1% flood, 10 flooded
only in its 0.2% flood):

- FEMA had no depth at 13 of the 40 points TWDB floods at 1%. A likely reason,
  not confirmed, is TWDB's rain ponding, which FEMA's river model leaves out. FEMA
  flooded 6 of the 10 points TWDB floods only at 0.2%.
- Where both had a 1% depth (27 points), the median difference was about 1 ft and
  14 were within 1 ft. The FEMA/TWDB ratio's middle half ran from 0.5 to 1.2, with
  outliers near channels (35 ft vs 4 ft).
- For a typed depth of 3 ft, the two sources' annual chances often differed 10× to
  1000×.
- None of FEMA's 46 readings had a 0.2% depth below its 1% depth. FEMA's service
  returns smoothed values unless the request is zoomed in (1.68 ft from a wide
  request, 2.69 ft at full detail at one point). The out-of-order depths in the
  November 18 update most likely came from this. The app now asks for a ~100 m
  window.

**TWDB vs JRC**, 400 random points flooded in TWDB's 1% flood:

- JRC flooded only 29 of them (7%). JRC models larger rivers, not creeks or rain
  ponding. In the other direction, 82% of a sample of JRC-flooded cells were
  flooded in TWDB's 1% flood and 97% in its 0.2% flood.
- Where both flood, 100-year depths differed by a median of 4.5 ft, but annual
  chances for a typed depth were closer: at 1 ft, 16 of 25 were within 2× of TWDB;
  at 3 ft the median ratio was 1.0, and 16 of 25 were within 10×.
- JRC's curves were well formed: no rarer flood came out shallower than a more
  common one, and 24 of the 29 points were flooded in all seven floods.

These are checks in one tile with steep creeks and flash flooding, the hardest case
for a river-only map. They are not a validation of any source.

## Extrapolating a typed depth

The intensity box uses the existing method (`custom_trigger.py` and
`hazard_trigger.js`). Between two known floods it interpolates in log-probability.
Beyond them it extends the nearest segment's slope (an exponential tail). Two
changes made with this work:

- **Floor at 0.01% a year.** An extended slope can produce values such as 1e-21%.
  Above the data, any estimate below 0.01% (rarer than once in 10,000 years) is
  shown as 0.01% and flagged (`floored`), because none of these sources supports
  smaller odds.
- **No overflow.** Two known depths that are almost equal but have very different
  odds (14.44 ft at 20% and 14.47 ft at 0.2% at one TWDB point) made the Python
  estimate raise `OverflowError`, which the API would turn into a server error.
  The exponent is now capped.

How much to trust an extrapolation depends on the source. TWDB and JRC give
several floods, so the slope comes from real neighbouring data. FEMA gives two, so
one line sets the whole tail. At the edge of a floodplain, a point may flood in
only one of the floods. Then there is no slope, and the app shows a bound
("at most X%"), not an estimate.

## Levees: JRC is screened with the FEMA zone

JRC's model spreads water over the ground surface and does not know where levees
are. Behind them it floods land that rarely floods. At 2000 Bayou Rd, New Orleans,
it gave 10 ft in a 10-year flood and 21 ft in a 500-year flood, and a nearby
Metairie point priced 2 ft at about 15% a year. FEMA maps both points as Zone X,
"area with reduced flood risk due to levee".

So before JRC is used, the app reads FEMA's flood zone at the point:

- **Zone X behind a levee, Zone X minimal hazard, or shaded Zone X:** FEMA's map
  contradicts JRC's frequent flooding, so JRC is not used. Shaded Zone X falls back
  to its 0.2% level. Levee and minimal Zone X give no level, and the reason says why.
  FEMA gives no annual chance behind levees; risk there is lower but not zero.
- **High-risk zones (A, AE, V, VE…):** JRC is used.
- **Zone D or no digital map:** JRC is used, with a note that it was not checked
  against a determined zone.
- **FEMA's service down:** JRC is used, with a note that it was not screened for
  levees. FEMA's zone service drops many connections (6 of 6 plain requests failed
  in one test on 2026-11-30), so the lookup tries 5 times.

High-risk zones inside a levee system (some AE areas in New Orleans) still use JRC,
which may overstate flooding there.

## JRC data handling

- **Read in place, no download (December 1, 2026).** JRC's files are internally
  tiled GeoTIFFs on a server that answers HTTP range requests, so GDAL reads only
  the 256 × 256 block around a point (`/vsicurl/`). The app lists JRC's folders
  once per process, then reads all seven floods and the spurious-depth mask in
  parallel. Measured: about 4–5 s for the first lookup after a restart, 1–2 s for a
  new tile, under 0.1 s for nearby points in a tile already read. Remote values
  matched the installed `N30_W100` tile exactly at five test points.
- **Installed tiles still come first.** `prepare_jrc_data.py` remains useful for
  speed or offline use; set `NDAPP_JRC_REMOTE=0` to use installed tiles only.
- **Only the exact depth files are read.** Each JRC folder also lists
  `_depth_reclass.tif` files, with depths rounded into classes (2.0 m where the real
  depth was 1.61 m). The file-list parser accepts only `_RP<years>_depth.tif` and
  `_spurious_depth_areas.tif`.
- **An outage is not "no flooding".** If any of the seven reads fails, the lookup
  says "JRC: server unavailable", nothing is cached, and the next lookup tries
  again. A failed mask read only drops the spurious-depth caution.
- Tiles are 10° × 10°, named by their north-west corner (`ID38_N30_W100` covers
  20–30°N, 100–90°W). The lower 48 is 11 tiles, about 1.1 GB for all seven floods
  if installed.
- JRC fills permanent water (lakes, wide river channels) with a constant 1 m in
  every flood. A cell that is exactly 1 m in all seven is treated as permanent
  water, not as a flat flood curve.
- JRC's spurious-depth mask (depths over 10 m predicted in small channels) adds a
  caution note.
- Licence: Open Data Commons Open Database License v1.0. Citation: Baugh, C. et
  al. (2024), *Modelled flood inundation for different return period scenarios at
  the global scale*, European Commission, Joint Research Centre.

## Limits and next step

JRC leaves out heavy-rain, small-stream and coastal flooding, so outside TWDB and
FEMA coverage the chance of flooding can be higher than shown. The FEMA flood zone
stays on the map as context. The only nationwide sources that model all three kinds
of flooding with annual chances are commercial (Fathom, First Street). The
provider interface lets one replace the free sources later.

Sources: [JRC data store and README](https://jeodpp.jrc.ec.europa.eu/ftp/jrc-opendata/CEMS-GLOFAS/flood_hazard/README.txt),
[FEMA BLE depths (USGS)](https://txgeo.usgs.gov/arcgis/rest/services/FEMA_EBFE/EBFE/MapServer),
[TWDB 2025 cursory floodplain data](https://twdb-flood-planning-resources-twdb.hub.arcgis.com/pages/cursory-floodplain-data-2025).
