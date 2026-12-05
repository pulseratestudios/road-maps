"""
Cut an OpenStreetMap extract into the small road tiles Ping Atlas reads.

Same tiles as the app's on-demand downloads (services/roadTiles.ts):
  - a 0.025-degree grid, tile x = floor(lon / 0.025), y = floor(lat / 0.025)
  - two layers: "roads" (vehicle roads) and "paths" (footpaths, steps, cycleways)
  - a way goes in every tile that holds at least one of its nodes (as Overpass does)
  - compact JSON: {"v":1,"t":<ms>,"w":[[id, highway, name, ref, service, dNodes, dLat, dLon], ...]}
    with node ids and micro-degree coordinates delta-coded

Usage: python build_tiles.py <extract.osm.pbf> <out_dir> [--regions regions.json] [--built-at ms]
Only tiles inside the listed regions are written (all tiles when no regions file).
Writes <out_dir>/roads/<x>_<y>.json, <out_dir>/paths/<x>_<y>.json and <out_dir>/manifest.json.
Map data (c) OpenStreetMap contributors, ODbL.
"""
import json
import math
import sys
import time
from collections import defaultdict
from pathlib import Path

import osmium

TILE_DEG = 0.025
VEHICLE = {
    'motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'unclassified', 'residential',
    'living_street', 'service', 'road', 'track',
    'motorway_link', 'trunk_link', 'primary_link', 'secondary_link', 'tertiary_link',
}
FOOT = {'footway', 'path', 'pedestrian', 'steps', 'cycleway', 'bridleway', 'corridor'}
KEPT = ('highway', 'name', 'ref', 'service')


def encode_way(way_id, tags, nodes):
    dn, da, do = [], [], []
    pn = pa = po = 0
    for node_id, lat, lon in nodes:
        a = round(lat * 1e6)
        o = round(lon * 1e6)
        dn.append(node_id - pn)
        da.append(a - pa)
        do.append(o - po)
        pn, pa, po = node_id, a, o
    return [way_id, *[tags.get(k, '') for k in KEPT], dn, da, do]


def load_regions(path):
    regions = json.loads(Path(path).read_text())['regions']
    return [(r['name'], r['west'], r['south'], r['east'], r['north']) for r in regions]


def tile_in_regions(x, y, regions):
    if not regions:
        return True
    w, s = x * TILE_DEG, y * TILE_DEG
    e, n = w + TILE_DEG, s + TILE_DEG
    return any(w < rw_e and e > rw_w and s < rn and n > rs for _, rw_w, rs, rw_e, rn in regions)


class Roads(osmium.SimpleHandler):
    def __init__(self, regions):
        super().__init__()
        self.regions = regions
        self.keep = {}
        self.tiles = {'roads': defaultdict(list), 'paths': defaultdict(list)}
        self.ways = 0

    def way(self, w):
        highway = w.tags.get('highway')
        if highway in VEHICLE:
            layer = 'roads'
        elif highway in FOOT:
            layer = 'paths'
        else:
            return
        if w.tags.get('area') == 'yes':
            return
        nodes = []
        for n in w.nodes:
            if not n.location.valid():
                return
            nodes.append((n.ref, n.location.lat, n.location.lon))
        if len(nodes) < 2:
            return
        tags = {k: w.tags.get(k) for k in KEPT if w.tags.get(k)}
        row = encode_way(w.id, tags, nodes)
        cells = {(math.floor(lon / TILE_DEG), math.floor(lat / TILE_DEG)) for _, lat, lon in nodes}
        kept = False
        for cell in cells:
            inside = self.keep.get(cell)
            if inside is None:
                inside = self.keep[cell] = tile_in_regions(*cell, self.regions)
            if inside:
                self.tiles[layer][cell].append(row)
                kept = True
        if kept:
            self.ways += 1


def main():
    args = sys.argv[1:]
    src, out = args[0], Path(args[1])
    regions = load_regions(args[args.index('--regions') + 1]) if '--regions' in args else []
    fetched_at = int(args[args.index('--built-at') + 1]) if '--built-at' in args else int(time.time() * 1000)
    handler = Roads(regions)
    handler.apply_file(src, locations=True, idx='flex_mem')
    total_bytes = 0
    counts = {}
    for layer, tiles in handler.tiles.items():
        folder = out / layer
        folder.mkdir(parents=True, exist_ok=True)
        for (x, y), rows in tiles.items():
            text = json.dumps({'v': 1, 't': fetched_at, 'w': rows}, separators=(',', ':'))
            (folder / f'{x}_{y}.json').write_text(text)
            total_bytes += len(text)
        counts[layer] = len(tiles)
    xs = [x for tiles in handler.tiles.values() for x, _ in tiles]
    ys = [y for tiles in handler.tiles.values() for _, y in tiles]
    manifest = {
        'format': 1,
        'tileDeg': TILE_DEG,
        'builtAt': fetched_at,
        'source': src.rsplit('/', 1)[-1],
        'attribution': '© OpenStreetMap contributors (ODbL)',
        'tiles': counts,
        'regions': [{'name': n, 'west': w, 'south': s, 'east': e, 'north': no} for n, w, s, e, no in regions],
        'bounds': {'west': min(xs) * TILE_DEG, 'east': (max(xs) + 1) * TILE_DEG,
                   'south': min(ys) * TILE_DEG, 'north': (max(ys) + 1) * TILE_DEG} if xs else None,
        'ways': handler.ways,
        'bytes': total_bytes,
    }
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2))
    print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    main()
