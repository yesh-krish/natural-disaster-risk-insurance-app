# Natural Disaster Risk Analysis App

Since last week

This week the app moved off my laptop. It now runs on NSF's Jetstream2 research cloud under an ACCESS allocation, with a permanent HTTPS address. I also extended the nearby-fire frequency so it accounts for fire size and can drive triggers and payouts, and set up a way for other people to use the API with their own keys.

## Changes since the previous update

Last week's update covered the MCP risk agent, the standalone API, the annual nearby-fire frequency (the share of years with a reported wildfire within 5, 10 or 20 km) and the NASA satellite fire detections, and I asked about hosting options. The main additions since then are listed below.

| Area | What changed | Current status |
| --- | --- | --- |
| Hosting | Requested an ACCESS allocation with Dr. Damnjanovic as principal investigator, exchanged credits for Jetstream2 time and deployed the app | Live, password-protected |
| Nearby-fire frequency | Added size-aware results and connected the trigger and payout controls | Implemented |
| Sharing the API | Made the API usable by other people on the hosted site, each with their own key | Live |
| Flood coverage | Reviewed why flood depth is limited to San Antonio, and found and tested a FEMA service that gives depth at any point in Texas and Oklahoma | Research and live tests; no change to the app yet |

The flood, earthquake, rainfall, Wind and Heat calculations are unchanged. The displayed annual contributions are still illustrative amounts rather than validated insurance prices.

<!-- pagebreak -->

## Hosting on Jetstream2

### Why Jetstream2

NDApp needs a running Python server and about 2.2 GB of flood and fire rasters, so static hosting sites can't run it. Free tiers of general hosting services usually put the app to sleep when it's idle, and their limited memory may not handle the raster files. Sharing straight from my laptop through a Cloudflare tunnel also failed: the connection dropped about every minute on my home Wi-Fi. Jetstream2 avoids all three problems. It's free for academic work through an ACCESS **Explore** allocation, it runs a normal Linux server around the clock, and it doesn't depend on my laptop.

### The allocation

Dr. Damnjanovic requested the allocation as PI. It was approved as **CIV260076, "Natural Hazard Risk assessment"**, with **200,000 ACCESS Credits** from **November 16, 2026 to November 15, 2027**. He added me as **Allocation Manager**, so I can handle exchanges and renewals without taking more of his time.

ACCESS Credits are not tied to a particular system and must be exchanged before use. I exchanged **25,000 credits for 25,000 service units (SUs) on Indiana Jetstream2 CPU**, Jetstream2's standard computing resource (the rate is 1 credit per SU; one SU is roughly one processor core for one hour). The exchange was approved on November 17. I chose the standard CPU resource because the app doesn't need graphics processors (GPUs) or large memory, and those cost far more per hour. The amount covers the full year: the server uses 2 SUs per hour, which is about 17,500 SUs a year running nonstop. The remaining 7,500 cover short test servers or a larger size if needed. **175,000 credits remain** unexchanged for later needs such as storage.

### The server

| Setting | Choice | Reason |
| --- | --- | --- |
| Size | `m3.small`: 2 CPUs, 6 GB RAM | Enough for the web server and raster lookups; smaller sizes use fewer SUs |
| System | Ubuntu 24.04 | Jetstream2's featured image, officially supported by its Exosphere interface |
| Disk | 20 GB default | After the system image, about 7 GB was free; the app and its data need about 2.2 GB plus temporary downloads |
| Address | `https://ndapp.civ260076.projects.jetstream-cloud.org` | Jetstream2 provides this hostname at no cost |

### How it's set up

I wrote one setup script (`deploy/setup_vm.sh`) that installs everything. Two reasons for scripting it rather than doing it by hand: the server can be rebuilt in about 30 minutes if something breaks, and future updates follow the same steps. Three parts matter most:

- **The app runs as a system service.** It starts when the server boots and restarts if it crashes. It runs under its own restricted user that can only write to the data folder.
- **Caddy handles HTTPS.** It gets and renews a free Let's Encrypt certificate automatically and forwards traffic to the app. Plain `http://` visits are redirected to `https://`.
- **The server downloads the data itself.** The flood rasters (one Texas Water Development Board tile, four flood frequencies, 1.84 GB) and the USFS wildfire rasters (0.34 GB) come straight from the agencies. That was faster than uploading them over my home Wi-Fi.

The site is **password-protected** for now. We haven't decided yet who should have access. The app also calls several government data services live, so unrestricted public use could overload them or get the server blocked.

The setup script ran without errors on the first try. From outside the server, I confirmed that the site answers over HTTPS with a valid certificate and asks for the password. [Deployment guide](deploy-jetstream2.md).

<!-- pagebreak -->

## Nearby-fire frequency: fire size and triggers

### Why fire size matters

Last week's frequency counts a year when **any** reported fire falls within the radius, whatever its size. My email asked whether very small fires should be left out. Removing them would hide useful information, so I kept the headline frequency and added results that use the burned area recorded for each fire in the Forest Service's Fire Program Analysis fire-occurrence database (FPA FOD). A town with many 1-acre grass fires now scores high on the headline frequency but low on the size-based results.

### Four size-aware results

All four use the same FPA FOD records (1992–2024, 33 years) and the same coverage assumptions as the headline frequency.

| Result | What it measures |
| --- | --- |
| Burned-area exceedance curve | For each radius and size threshold (0.1, 0.3, 1, 3, 10 … acres): fires per year, the share of years with at least one, and the matching Poisson probability |
| Size thresholds | Share of years with a fire of at least 10, 100, 1,000 or 5,000 acres, with a Wilson 95% interval |
| Footprint reach | Treats each fire as a circle of its reported area around its reported point, and counts years in which a circle covered the selected point |
| Burned-area share | The average share of the 5 or 10 km circle covered by reported fires each year |

Example, 601 Luther St W, College Station (live, November 2026): 1,139 records within 20 km. Years with a 10+ acre fire were 6.1% within 5 km, 21.2% within 10 km and 63.6% within 20 km. No fire footprint reached the point; the closest edge was 0.56 km away. Reported fires covered about 0.051% of the 5 km circle per year, roughly once in 2,000 years.

**Limits.** Real fire perimeters are irregular, and a reported point may be the ignition point rather than the center. Points can also be off by up to about 1.6 km. For small fires that location error is larger than the fire itself, so footprint reach only means something for large fires. None of these results is a property-loss estimate.

### Triggers and payouts

The trigger and payout controls now work for this hazard. A trigger is **a reported wildfire of at least N acres within the chosen radius in a calendar year**. Its probability is the **observed share of years** with such a fire, the same basis as Wind and Heat.

I chose not to price from the Poisson probability because fires cluster in some years. That makes the Poisson value overstate the chance of at least one fire. Near 601 Luther St W, small fires average about 7 per year within 5 km. The Poisson probability is about 99.9%, but only 52% of years actually had one. Sizes never reported within the radius are not offered, rather than being priced at 0%, because no reports does not mean no risk.

Contribution = observed % ÷ 100 × payout. Example: 601 Luther St W, 10 km, 10+ acres: 21.2% × $10,000 = $2,120 per year. This is a historical illustration, not a forward-looking price. [Fire frequency method](fire-history.md).

<!-- pagebreak -->

## Sharing the API with other people

Other students or collaborators may want the data without using the map, so I set up access with **one API key per person**. Each person sends their key in an `X-API-Key` header with every data request. The health check and API documentation stay open, so people can test the connection and read the documentation first.

**How keys are protected.** The API refuses to accept network connections unless at least one key is set (or open access is switched on deliberately), so it can't be left open by accident. Keys must be at least 20 characters, so a short typo can't become a key. The server runs at most four lookups at once, which limits how hard any user can push the government data services behind it. [Sharing guide](share-api.md).

**On Jetstream2 (live since November 18).** The hosted site runs the key-checked API as a second service next to the map:

- Requests that include a key go to the API.
- Everything else, including the map, still needs the site password.

API users therefore never need the map password, and I never have to hand it out. A small script adds, lists or revokes keys. Revoking one person's key doesn't affect anyone else. The API service also refuses to start with no keys, so the hosted API can't become public by mistake. Documentation: `https://ndapp.civ260076.projects.jetstream-cloud.org/api/docs`.

<!-- pagebreak -->

## Flood depth coverage

Flood depths and the damage estimate currently work only around **San Antonio**, in one map tile of about 110 by 97 km. Everywhere else those fields stay blank, while flood zones, wildfire, earthquake and weather results work across the country. The limit is storage. The Texas Water Development Board's flood depth maps have a value every 3 meters, so this one area takes 1.84 GB for its four flood frequencies (the 20%, 10%, 1% and 0.2% annual-chance floods). The Board only offers the maps as large downloads, so every area we add has to be stored on our server. I checked the Board's published online map layers, and none of them can be asked for the depth at a single location.

The Federal Emergency Management Agency (FEMA) does offer this. Its Base Level Engineering flood studies, hosted online by the U.S. Geological Survey, give the estimated depth of the 1% and 0.2% annual-chance floods at any location the studies cover, with no files to store. At four flooded locations in San Antonio it returned depths between 0.4 and 6.6 ft. It also covered Houston, Austin, Dallas, El Paso and Oklahoma City, but not New Orleans, Denver, Sacramento or Atlanta. That could extend flood depths across most of Texas.

FEMA's results can't simply replace the Texas Water Development Board's, though. The two come from different flood models, and at the same four locations their 1% depths differed by up to about 4 ft. FEMA also gives only two flood frequencies instead of four. At one location, FEMA's 0.2% depth (1.01 ft) came out slightly lower than its 1% depth (1.08 ft), which should not happen physically and needs explaining before the values are relied on. If we use FEMA's data, I would show it as a separate, clearly labeled estimate rather than mixing it into the existing curve. Other options are adding more Texas Water Development Board areas (about 1.8 GB each, with free extra storage under the allocation) or a paid national model such as Fathom or First Street.

### What I checked

| Check | Result | What it tells us |
| --- | --- | --- |
| Full Python test suite | 231 tests passed | The current code passed its automated checks, including the new fire-size and API-key tests |
| JavaScript tests | All 8 test files passed | Chart, trigger, area-selection, fire and satellite panel checks passed |
| Live site from outside the server | HTTPS with a valid certificate; password required; `http://` redirects to `https://` | The deployment is reachable and protected as intended |
| API key script | Add, remove, list, duplicate and invalid names, file permissions, kept settings | Key management behaves as documented |
| Hosted API routing, from outside the server | Docs, OpenAPI and health open; map and keyless data requests ask for the password; a wrong key gets the API's own 401 error | Requests reach the right service, and keys are checked |
| FEMA flood depth lookup | Depths returned at 4 flooded San Antonio locations; coverage checked in 9 cities | Flood depths for most of Texas are available without storing files, with the limits described above |
| Hosted API with a valid key | Flood request for downtown San Antonio returned Texas Water Development Board data: 0.20 m at the 0.2% event, no mapped depth at 1%, 10% and 20% | The full path works: key check, API service and the flood rasters on the server |
| Size-aware fire example | 601 Luther St W, recorded from a live FPA FOD query in the method notes | The new results run end to end on real records |

Passing these checks does not establish scientific accuracy. The test count includes tests added in earlier weeks, so it should not be compared directly with last report's 147. The server was also paused for a little over an hour on the evening of November 17, most likely by an accidental click in the Jetstream2 dashboard. It was unpaused with nothing lost.

<!-- pagebreak -->

## Next steps and questions

1. **Decide who the site is for.** Our group, students using the API, or the public? That decides whether the password stays, how many API keys to issue and whether the server needs to be larger.
2. **Decide on flood coverage.** Options: stay with San Antonio; use FEMA's Base Level Engineering depths for the rest of Texas (no storage, two flood frequencies); add more Texas Water Development Board areas with extra storage; or consider a paid national model. Before using FEMA's depths, I would compare them with the Texas Water Development Board's at more locations and find out why the 0.2% depth can come out below the 1% depth.
3. **Issue API keys** once we agree who should have them.
4. **Keep checking the fire results.** Compare the size-aware frequencies with fire perimeter data for a few locations, and review how much reporting gaps in the 1990s affect them.
5. **Watch the allocation.** Track the SU balance, shelve the server during long breaks, and request an extension before November 15, 2027.

### Project evidence

- [Jetstream2 deployment guide](deploy-jetstream2.md) and [API sharing guide](share-api.md).
- [Fire frequency, size-aware results and triggers](fire-history.md).
- [API contract](api.md).
- [Previous weekly update](weekly-update.md).

### Selected primary references

- [ACCESS allocations](https://allocations.access-ci.org/) and [Jetstream2 documentation](https://docs.jetstream-cloud.org/).
- [USFS Fire Program Analysis Fire-Occurrence Database (FPA FOD), seventh edition](https://doi.org/10.2737/RDS-2013-0009.7).
- [Texas Water Development Board 2025 cursory floodplain data](https://twdb-flood-planning-resources-twdb.hub.arcgis.com/pages/cursory-floodplain-data-2025) and [OpenFEMA](https://www.fema.gov/about/openfema).
- [FEMA Base Level Engineering estimated flood depths, hosted by the U.S. Geological Survey](https://txgeo.usgs.gov/arcgis/rest/services/FEMA_EBFE/EBFE/MapServer) and [estimated base flood elevation viewer](https://webapps.usgs.gov/infrm/estbfe/).
- [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https).
