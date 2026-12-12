# Road map for Ping Atlas

OpenStreetMap road data cut into small tiles for the Ping Atlas app (Pulse Rate Studios).
A GitHub Action rebuilds it monthly and publishes it on GitHub Pages; the app downloads
the tiles it needs from there instead of asking the public OpenStreetMap servers.

- `regions.json`: the areas covered. Elsewhere the app falls back to the public servers.
- `scripts/build_tiles.py`: the tile cutter (same format as the app's `services/roadTiles.ts`).
- Tiles: `https://<user>.github.io/road-maps/roads/<x>_<y>.json` and `.../paths/<x>_<y>.json`,
  where x = floor(longitude / 0.025) and y = floor(latitude / 0.025). A missing tile inside a
  covered region has no roads.

Map data © OpenStreetMap contributors, available under the Open Database Licence (ODbL).

## 3D ground and buildings

`scripts/build_3d.py` builds the data for the app's 3D map, for each area in `areas3d.json`
(West Vancouver to start). It runs in the same monthly Action.

- Ground: `3d/<area>/terrain/{z}/{x}/{y}.png`, elevation tiles (Terrarium encoding), zoom 10–15.
  1 m LiDAR bare-earth model (NRCan HRDEM, Lower Mainland 2016) where it exists, filled with the
  30 m national model (NRCan MRDEM-30) on the upper mountain.
- Buildings: `3d/<area>/buildings.json`, outlines from the newest Overture Maps release
  (OpenStreetMap plus Microsoft's machine-traced footprints, which fill the many West Van houses
  missing from OpenStreetMap). Each has `h`, its height in metres, and `s`, where the height
  came from: `lidar` (roof surface minus bare ground from the same LiDAR, 75th percentile inside
  the outline), `tag` (recorded in OpenStreetMap), `floors` (floors × 3.2 m) or `guess` (6 m).
  The LiDAR is from 2016, so a building built since then uses the recorded height or a guess.
- `3d/areas.json` lists the areas; the app reads it first.

To add an area, add it to `areas3d.json` with the HRDEM LiDAR project that covers it
(search the `hrdem-lidar` collection at https://datacube.services.geo.ca/stac/api).

Contains information licensed under the Open Government Licence – Canada (NRCan elevation data).
Buildings © Overture Maps Foundation, OpenStreetMap contributors and Microsoft, ODbL.
