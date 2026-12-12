"""Build the Ping Atlas 3D view data for one area (West Vancouver to start).

Outputs, under <out>/3d/<slug>/:
  terrain/{z}/{x}/{y}.png  ground elevation tiles (Terrarium encoding), z10-15
  buildings.json           building outlines (GeoJSON) with a measured height "h" in metres
  area.json                bounds, centre, zoom range, sources and build date

Sources (all open, free):
  Ground: NRCan HRDEM 1 m LiDAR terrain model (bare earth), filled with
          NRCan MRDEM 30 m where there is no LiDAR (upper mountain).
          Open Government Licence - Canada.
  Buildings: Overture Maps buildings (OpenStreetMap + Microsoft ML footprints), ODbL.
  Heights: roof surface (HRDEM 1 m surface model) minus bare ground, inside each
           outline. LiDAR is from 2016, so a building built since then falls back to
           the height Overture/OpenStreetMap records, or an estimate from its floors.

Usage: python build_3d.py areas3d.json <out-dir> [--slug west-vancouver]
"""
import argparse, datetime, io, json, math, os, re, sys, time

import duckdb
import numpy as np
import rasterio
from PIL import Image
from pyproj import Transformer
from rasterio.enums import Resampling
from rasterio.features import rasterize
from rasterio.transform import from_bounds
from rasterio.warp import reproject, transform_bounds
from rasterio.windows import from_bounds as window_from_bounds
from shapely import wkb
from shapely.geometry import box, mapping, shape
from shapely.ops import transform as shp_transform
import warnings
warnings.filterwarnings('ignore', category=DeprecationWarning)
warnings.filterwarnings('ignore', message='Mean of empty slice')

S3 = 'https://canelevation-dem.s3.ca-central-1.amazonaws.com'
OVERTURE = 's3://overturemaps-us-west-2/release/{release}/theme=buildings/type=building/*'
GDAL_ENV = dict(GDAL_DISABLE_READDIR_ON_OPEN='EMPTY_DIR', GDAL_HTTP_MAX_RETRY='4',
                GDAL_HTTP_RETRY_DELAY='3', VSI_CACHE='TRUE', VSI_CACHE_SIZE='200000000')
CA = os.environ.get('CURL_CA_BUNDLE') or os.environ.get('SSL_CERT_FILE')
if CA:
    GDAL_ENV.update(GDAL_CURL_CA_BUNDLE=CA, CURL_CA_BUNDLE=CA)

TILE = 256
MERC = 20037508.342789244


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


# ---------- tiles ----------
def lonlat_to_tile(lon, lat, z):
    n = 2 ** z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


def tile_bounds_3857(z, x, y):
    size = 2 * MERC / 2 ** z
    return (-MERC + x * size, MERC - (y + 1) * size, -MERC + (x + 1) * size, MERC - y * size)


def tiles_for(bounds, z):
    w, s, e, n = bounds
    x0, y0 = lonlat_to_tile(w, n, z)
    x1, y1 = lonlat_to_tile(e, s, z)
    return [(x, y) for x in range(int(x0), int(x1) + 1) for y in range(int(y0), int(y1) + 1)]


def terrarium(h):
    v = np.clip(np.nan_to_num(h, nan=0.0), -32768, 32767) + 32768.0
    r = np.floor(v / 256)
    g = np.floor(v - r * 256)
    b = np.floor((v - np.floor(v)) * 256)
    return np.dstack([r, g, b]).astype(np.uint8)


# ---------- rasters ----------
def read_window(url, bounds_ll, resolution=None):
    """Read a lon/lat box from a cloud-optimised GeoTIFF; returns (array, transform, crs)."""
    with rasterio.Env(**GDAL_ENV):
        with rasterio.open('/vsicurl/' + url) as ds:
            b = transform_bounds('EPSG:4326', ds.crs, *bounds_ll, densify_pts=21)
            win = window_from_bounds(*b, transform=ds.transform).round_offsets().round_lengths()
            if resolution and resolution > ds.res[0]:
                f = resolution / ds.res[0]
                shape_ = (max(1, int(win.height / f)), max(1, int(win.width / f)))
                arr = ds.read(1, window=win, out_shape=shape_, resampling=Resampling.average,
                              boundless=True, fill_value=ds.nodata).astype('float32')
                tr = ds.window_transform(win) * rasterio.Affine.scale(win.width / shape_[1], win.height / shape_[0])
            else:
                arr = ds.read(1, window=win, boundless=True, fill_value=ds.nodata).astype('float32')
                tr = ds.window_transform(win)
            if ds.nodata is not None:
                arr[arr == ds.nodata] = np.nan
            arr[arr < -1000] = np.nan
            return arr, tr, ds.crs


def to_tile(arr, tr, crs, bounds3857, resampling):
    dst = np.full((TILE, TILE), np.nan, dtype='float32')
    reproject(arr, dst, src_transform=tr, src_crs=crs, src_nodata=np.nan,
              dst_transform=from_bounds(*bounds3857, TILE, TILE), dst_crs='EPSG:3857',
              dst_nodata=np.nan, resampling=resampling)
    return dst


# ---------- buildings ----------
def load_buildings(release, bounds, area_shape):
    con = duckdb.connect()
    con.execute('INSTALL httpfs; LOAD httpfs;')
    con.execute("SET s3_region='us-west-2';")
    if CA:
        con.execute(f"SET ca_cert_file='{CA}';")
    w, s, e, n = bounds
    rows = con.execute(f"""
        SELECT id, height, num_floors, sources[1].dataset AS src, geometry
        FROM read_parquet('{OVERTURE.format(release=release)}', hive_partitioning=1)
        WHERE bbox.xmin > {w} AND bbox.xmax < {e} AND bbox.ymin > {s} AND bbox.ymax < {n}
    """).fetchall()
    out = []
    for oid, height, floors, src, geom in rows:
        g = wkb.loads(bytes(geom))
        if g.is_empty or not g.intersects(area_shape):
            continue
        out.append({'id': oid, 'tag_h': height, 'floors': floors, 'src': src, 'geom': g})
    return out


def measure_heights(buildings, dtm, dsm, tr, crs):
    to_r = Transformer.from_crs('EPSG:4326', crs, always_xy=True).transform
    inv = ~tr
    H, W = dtm.shape
    measured = 0
    for b in buildings:
        g = shp_transform(to_r, b['geom'])
        minx, miny, maxx, maxy = g.bounds
        c0, r0 = inv * (minx, maxy)
        c1, r1 = inv * (maxx, miny)
        c0, r0 = max(0, int(c0) - 1), max(0, int(r0) - 1)
        c1, r1 = min(W, int(c1) + 2), min(H, int(r1) + 2)
        lidar = None
        if c1 - c0 > 1 and r1 - r0 > 1:
            sub_tr = tr * rasterio.Affine.translation(c0, r0)
            inner = g.buffer(-0.75) if g.area > 40 else g
            if inner.is_empty:
                inner = g
            mask = rasterize([mapping(inner)], out_shape=(r1 - r0, c1 - c0), transform=sub_tr,
                             fill=0, default_value=1, all_touched=False, dtype='uint8').astype(bool)
            diff = (dsm[r0:r1, c0:c1] - dtm[r0:r1, c0:c1])[mask]
            diff = diff[np.isfinite(diff)]
            if diff.size >= 4:
                lidar = float(np.percentile(diff, 75))
        if lidar is not None and lidar >= 2.5:
            b['h'], b['hs'] = lidar, 'lidar'
            measured += 1
        elif b['tag_h']:
            b['h'], b['hs'] = float(b['tag_h']), 'tag'
        elif b['floors']:
            b['h'], b['hs'] = float(b['floors']) * 3.2, 'floors'
        else:
            b['h'], b['hs'] = 6.0, 'guess'
        b['h'] = round(min(max(b['h'], 2.5), 250.0), 1)
    return measured


def round_coords(geom):
    def rnd(o):
        if isinstance(o, (list, tuple)) and o and isinstance(o[0], (int, float)):
            return [round(o[0], 6), round(o[1], 6)]
        return [rnd(i) for i in o]
    m = mapping(geom.simplify(0.0000015, preserve_topology=True))
    return {'type': m['type'], 'coordinates': rnd(m['coordinates'])}


# ---------- main ----------
def latest_overture_release():
    """Newest Overture release folder, read from the public bucket listing."""
    import re, urllib.request
    url = 'https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/?list-type=2&prefix=release/&delimiter=/'
    text = urllib.request.urlopen(url, timeout=60).read().decode()
    releases = sorted(re.findall(r'<Prefix>release/([0-9][^/<]*)/</Prefix>', text))
    if not releases:
        raise SystemExit('No Overture releases found')
    return releases[-1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('areas')
    ap.add_argument('out')
    ap.add_argument('--slug')
    ap.add_argument('--skip-terrain', action='store_true')
    a = ap.parse_args()
    cfg = json.load(open(a.areas))
    if cfg.get('overture_release', 'latest') == 'latest':
        cfg['overture_release'] = latest_overture_release()
        log('Overture release', cfg['overture_release'])
    for area in cfg['areas']:
        if a.slug and area['slug'] != a.slug:
            continue
        build_area(cfg, area, a.out, a.skip_terrain)
    write_index(cfg, a.out)


def write_index(cfg, out_root):
    """3d/areas.json: what the app loads first, to know where 3D data exists."""
    listed = []
    for area in cfg['areas']:
        meta_path = os.path.join(out_root, '3d', area['slug'], 'area.json')
        if not os.path.exists(meta_path):
            continue
        m = json.load(open(meta_path))
        listed.append({'slug': m['slug'], 'name': m['name'], 'short': area.get('short', m['name']),
                       'bounds': m['bounds'], 'center': m['center'], 'minzoom': m['minzoom'],
                       'maxzoom': m['maxzoom'], 'built': m['built'],
                       'lidar_year': m.get('lidar_year'), 'buildings_release': m.get('buildings_release')})
    with open(os.path.join(out_root, '3d', 'areas.json'), 'w') as f:
        json.dump({'v': 1, 'areas': listed}, f, indent=1)


def build_area(cfg, area, out_root, skip_terrain):
    slug = area['slug']
    out = os.path.join(out_root, '3d', slug)
    os.makedirs(out, exist_ok=True)
    bounds = tuple(area['bounds'])
    area_shape = box(*bounds)
    zmin, zmax = area.get('minzoom', 10), area.get('maxzoom', 15)
    lidar = area['lidar']

    log(slug, 'reading LiDAR ground and surface models (1 m)')
    dtm, tr, crs = read_window(f'{S3}/hrdem-lidar/{lidar}-dtm.tif', bounds)
    dsm, tr2, _ = read_window(f'{S3}/hrdem-lidar/{lidar}-dsm.tif', bounds)
    assert dtm.shape == dsm.shape and tr == tr2, 'DTM/DSM grids differ'
    log('LiDAR grid', dtm.shape, 'coverage %.0f%%' % (100 * np.isfinite(dtm).mean()))

    log('loading buildings from Overture', cfg['overture_release'])
    buildings = load_buildings(cfg['overture_release'], bounds, area_shape)
    log('buildings', len(buildings))
    measured = measure_heights(buildings, dtm, dsm, tr, crs)
    del dsm
    log('heights measured from LiDAR', measured)

    feats = [{'type': 'Feature', 'properties': {'h': b['h'], 's': b['hs']}, 'geometry': round_coords(b['geom'])}
             for b in buildings]
    with open(os.path.join(out, 'buildings.json'), 'w') as f:
        json.dump({'type': 'FeatureCollection', 'features': feats}, f, separators=(',', ':'))

    tiles_written = 0
    if not skip_terrain:
        # Wider box so low-zoom tiles are complete; 30 m fill for everything outside LiDAR.
        outer = []
        for z in (zmin,):
            for x, y in tiles_for(bounds, z):
                outer.append(transform_bounds('EPSG:3857', 'EPSG:4326', *tile_bounds_3857(z, x, y)))
        wide = (min(b[0] for b in outer), min(b[1] for b in outer), max(b[2] for b in outer), max(b[3] for b in outer))
        log('reading 30 m fill model for', [round(v, 3) for v in wide])
        mr, mtr, mcrs = read_window(f'{S3}/mrdem-30/mrdem-30-dtm.tif', wide)
        # Average the 1 m ground down to 2 m for tiling (z15 tiles are ~3 m per pixel).
        dtm2 = dtm[: dtm.shape[0] // 2 * 2, : dtm.shape[1] // 2 * 2]
        with np.errstate(invalid='ignore'):
            dtm2 = np.nanmean(dtm2.reshape(dtm2.shape[0] // 2, 2, dtm2.shape[1] // 2, 2), axis=(1, 3))
        tr2m = tr * rasterio.Affine.scale(2)
        for z in range(zmin, zmax + 1):
            for x, y in tiles_for(bounds, z):
                tb = tile_bounds_3857(z, x, y)
                h = to_tile(mr, mtr, mcrs, tb, Resampling.bilinear)
                fine = to_tile(dtm2, tr2m, crs, tb, Resampling.bilinear if z >= 14 else Resampling.average)
                h = np.where(np.isfinite(fine), fine, h)
                h = np.where(np.isfinite(h), h, 0.0)
                h = np.maximum(h, -5.0)  # sea and lake surfaces
                d = os.path.join(out, 'terrain', str(z), str(x))
                os.makedirs(d, exist_ok=True)
                Image.fromarray(terrarium(h)).save(os.path.join(d, f'{y}.png'))
                tiles_written += 1
        log('terrain tiles', tiles_written)

    meta = {
        'slug': slug, 'name': area['name'], 'bounds': list(bounds), 'center': area['center'],
        'minzoom': zmin, 'maxzoom': zmax, 'encoding': 'terrarium',
        'lidar_year': int(re.search(r'(19|20)\d\d', lidar).group(0)) if re.search(r'(19|20)\d\d', lidar) else None,
        'buildings_release': cfg['overture_release'],
        'buildings': len(feats), 'measured_from_lidar': measured,
        'built': datetime.date.today().isoformat(),
        'sources': {
            'terrain': f'NRCan HRDEM {lidar} (1 m LiDAR) + MRDEM-30, Open Government Licence - Canada',
            'buildings': f"Overture Maps {cfg['overture_release']} (OpenStreetMap, Microsoft), ODbL",
            'heights': f'Roof minus ground from NRCan HRDEM {lidar} LiDAR surface and terrain models',
        },
    }
    with open(os.path.join(out, 'area.json'), 'w') as f:
        json.dump(meta, f, indent=1)
    log('done', slug)


if __name__ == '__main__':
    main()
