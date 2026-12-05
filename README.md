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
