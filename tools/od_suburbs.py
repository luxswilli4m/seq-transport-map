#!/usr/bin/env python3
"""Suburb borders for on-demand services whose area Translink describes only by suburb names
(e.g. Tamborine Mountain: "Tamborine Mountain, North Tamborine and Eagle Heights").

Borders come from Overture Maps' divisions data (OpenStreetMap and official locality boundaries), read
over the web in small pieces. They're kept in tools/ondemand_suburbs.json and fetched again only when
Overture publishes a new release (about monthly) or the list of suburb names changes, so a border that's
redrawn upstream reaches the map by itself.

A name that isn't a separate locality (North Tamborine and Eagle Heights are parts of the official
Tamborine Mountain locality) is accepted when Overture's place point for it lies inside a border that
was found; otherwise it's reported back so the card can say the area may be incomplete.
"""
import os, io, re, json, sys

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "ondemand_suburbs.json")
STAC = "https://stac.overturemaps.org"
SEQ = (151.8, -28.5, 153.7, -25.8)     # south east Queensland, roughly
norm = lambda s: re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _read(rel, theme, cols):
    import requests, pyarrow.parquet as pq, pyarrow.compute as pc
    sys.path.insert(0, HERE)
    from od_places import _HTTPRangeFile
    n = int(requests.get(f"{STAC}/{rel}/divisions/{theme}/collection.json", timeout=60).json()["partition:file_count"])
    bb = SEQ
    for i in range(n):
        it = requests.get(f"{STAC}/{rel}/divisions/{theme}/{i:05d}/{i:05d}.json", timeout=60).json(); b = it["bbox"]
        if not (b[0] <= bb[2] and b[2] >= bb[0] and b[1] <= bb[3] and b[3] >= bb[1]):
            continue
        url = [a["href"] for a in it["assets"].values() if "amazonaws.com" in a["href"]][0]
        f = pq.ParquetFile(io.BufferedReader(_HTTPRangeFile(url), buffer_size=8 << 20)); md = f.metadata
        ix = {md.schema.column(k).path: k for k in range(md.num_columns)}
        keep = []
        for r in range(md.num_row_groups):
            st = lambda c: md.row_group(r).column(ix[c]).statistics
            if st("bbox.xmin").max >= bb[0] and st("bbox.xmax").min <= bb[2] and st("bbox.ymin").max >= bb[1] and st("bbox.ymax").min <= bb[3]:
                keep.append(r)
        if not keep:
            continue
        tb = f.read_row_groups(keep, columns=cols + ["bbox"])
        bx = tb.column("bbox").combine_chunks(); x = pc.struct_field(bx, "xmin"); y = pc.struct_field(bx, "ymin")
        tb = tb.filter(pc.and_(pc.and_(pc.greater_equal(x, bb[0]), pc.less_equal(x, bb[2])), pc.and_(pc.greater_equal(y, bb[1]), pc.less_equal(y, bb[3]))))
        yield from tb.to_pylist()


def borders(names):
    """{"zone": [[lon,lat],...] outer ring of the combined area, "found": [...], "inside": [...], "missing": [...], "release": ...}
    Uses the cache unless Overture has a new release or the names changed. Raises if nothing can be read and
    there's no cached copy."""
    import requests
    from shapely.geometry import shape, Point
    from shapely.ops import unary_union
    from shapely import wkb
    cache = json.load(open(CACHE)) if os.path.exists(CACHE) else {}
    key = "|".join(sorted(norm(n) for n in names))
    try:
        rel = requests.get(f"{STAC}/catalog.json", timeout=60).json()["latest"]
    except Exception:
        rel = None
    hit = cache.get(key)
    if hit and (rel is None or hit.get("release") == rel):
        return hit
    if rel is None:
        if hit:
            return hit
        raise RuntimeError("Overture Maps couldn't be reached and there's no saved copy of these borders")
    want = {norm(n): n for n in names}
    areas = {}
    for r in _read(rel, "division_area", ["names", "subtype", "region", "geometry"]):
        nm = norm((r["names"] or {}).get("primary"))
        if nm in want and r.get("region") == "AU-QLD" and r["subtype"] in ("locality", "neighborhood", "macrohood", "microhood"):
            g = wkb.loads(r["geometry"]).buffer(0)
            areas[nm] = unary_union([areas[nm], g]) if nm in areas else g
    found = [want[k] for k in want if k in areas]
    inside, missing = [], []
    rest = [k for k in want if k not in areas]
    if rest and areas:
        allg = unary_union(list(areas.values()))
        pts = {}
        for r in _read(rel, "division", ["names", "subtype", "region", "geometry"]):
            nm = norm((r["names"] or {}).get("primary"))
            if nm in rest and r.get("region") == "AU-QLD":
                pts.setdefault(nm, []).append(wkb.loads(r["geometry"]))
        for k in rest:
            (inside if any(allg.contains(p) for p in pts.get(k, [])) else missing).append(want[k])
    else:
        missing = [want[k] for k in rest]
    if not areas:
        if hit:
            return hit
        raise RuntimeError("none of these suburbs were found in Overture Maps: " + ", ".join(names))
    u = unary_union(list(areas.values())).simplify(0.0003)
    big = max(getattr(u, "geoms", [u]), key=lambda g: g.area)
    out = {"release": rel, "names": names, "found": found, "inside": inside, "missing": missing,
           "zone": [[round(a, 5), round(b, 5)] for a, b in big.exterior.coords]}
    cache["_help"] = "Suburb borders for on-demand areas described by suburb names (tools/od_suburbs.py). Rebuilt when Overture Maps publishes a new release or the names change."
    cache[key] = out
    json.dump(cache, open(CACHE, "w"), indent=0)
    return out


if __name__ == "__main__":
    r = borders(sys.argv[1:] or ["Tamborine Mountain", "North Tamborine", "Eagle Heights"])
    print({k: v for k, v in r.items() if k != "zone"}, len(r["zone"]), "points")
