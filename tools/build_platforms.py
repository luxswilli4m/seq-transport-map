#!/usr/bin/env python3
"""Build data/platforms.json: platform areas and numbers for the BAU stations.

Usage: build_platforms.py <gtfs_dir> <repo>

Platform areas are the platform shapes in the base map (OpenStreetMap, tiles/seq.pmtiles), plus
OpenStreetMap platform outlines from Overture Maps for platforms the base map leaves out (underground
busway platforms); where neither has a shape, a small square marks the platform at Translink's position;
platform numbers are the positions of each platform / bay in Translink's stop list.
Stations are listed in BAU below (same as the BAU menu in index.html).
"""
import sys, os, json, math, gzip, re, csv
from shapely.geometry import Polygon, Point, shape
from shapely.ops import unary_union, transform

G, REPO = sys.argv[1], sys.argv[2]
CFG_BAU = json.load(open(os.path.join(REPO, "tools", "bau.json")))["stations"]   # the one list to edit
RADIUS = 0.35
MATCH = float(os.environ.get("PLAT_MATCH", 25))  # metres  # km around the station to look for platform areas

from pmtiles.reader import Reader, MmapSource
import mapbox_vector_tile
rd = Reader(MmapSource(open(os.path.join(REPO, "tiles", "seq.pmtiles"), "rb")))
Z = 14; N = 2 ** Z
def tx(lon): return int((lon + 180) / 360 * N)
def ty(lat): r = math.radians(lat); return int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * N)
def lonlat(x, y, px, py, ext):
    lon = (x + px / ext) / N * 360 - 180
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1 - py / ext) / N))))
    return lon, lat

stops = {r["stop_id"]: r for r in csv.DictReader(open(os.path.join(G, "stops.txt"), encoding="utf-8-sig"))}

# ---------- BAU stations from tools/bau.json (names), plus companion stations: another station with the same
# core name within 400 m (e.g. Roma Street busway beside Roma Street train station). Companions get their
# platforms drawn as squares, so they never borrow the main station's platform shapes.
def base_name(n):
    return re.sub(r"\s+(busway |bus |train |ferry )?(station|terminal|interchange)\b.*$", "", n.lower()).strip()

parents = {k: s for k, s in stops.items() if s.get("location_type") == "1"}
def near_km(a, b):
    return math.hypot((float(a["stop_lon"]) - float(b["stop_lon"])) * 98.7, (float(a["stop_lat"]) - float(b["stop_lat"])) * 110.6)
BAU, EXTRA, MENU, missing = [], [], [], []
for nm in CFG_BAU:
    hit = [k for k, s in parents.items() if s["stop_name"].lower() == nm.lower()] or \
          [k for k, s in stops.items() if s["stop_name"].lower() == nm.lower()]
    if not hit:
        # Loose match: the same core name, ignoring "station / bus station / busway station / interchange /
        # ferry terminal" and "shopping centre" (e.g. "King George Square station" → "King George Square bus
        # station", "Carindale bus station" → "Carindale Shopping Centre interchange"). If that finds several,
        # prefer the one with the same kind of word (bus, busway, train, ferry) as the name in bau.json.
        core = lambda n: re.sub(r"\s+shopping centre$", "", base_name(n))
        hit = [k for k, s in parents.items() if core(s["stop_name"]) == core(nm)]
        if len(hit) > 1:
            kind = re.search(r"\b(busway|bus|train|ferry)\b", nm, re.I)
            same = [k for k in hit if kind and re.search(r"\b" + kind.group(1) + r"\b", parents[k]["stop_name"], re.I)]
            plain = [k for k in hit if not re.search(r"\b(busway|bus)\b", parents[k]["stop_name"], re.I)]
            hit = same or plain or hit
        kind = re.search(r"\b(ferry|train)\b", nm, re.I)      # a ferry or train name must not land on a bus station
        if kind: hit = [k for k in hit if re.search(kind.group(1), parents[k]["stop_name"], re.I) or "ferry" not in kind.group(1).lower() and not re.search(r"\b(bus|busway|interchange)\b", parents[k]["stop_name"], re.I)]
        if hit: print(f'BAU "{nm}" matched to "{parents[hit[0]]["stop_name"]}"')
    if not hit:
        missing.append(nm); continue
    sid = hit[0]; BAU.append(sid)
    comp = [k for k, s in parents.items() if k != sid and base_name(s["stop_name"]) == base_name(stops[sid]["stop_name"]) and near_km(s, stops[sid]) <= 0.4]
    EXTRA += [k for k in comp if k not in EXTRA]
    MENU.append({"id": sid, "name": stops[sid]["stop_name"], "with": comp})
def sug(m):
    import difflib
    pn = sorted({s["stop_name"] for s in parents.values()})
    return difflib.get_close_matches(m, pn, 2, 0.6) or [n for n in pn if base_name(n) and base_name(n) in m.lower()][:2]
if missing:
    for m in missing: print(f'BAU "{m}" not found; closest: {sug(m)}')
    with open(os.path.join(REPO, "zone_check.txt"), "a") as f:
        f.write("\n### BAU stations\n\n" + "\n".join(f"- \"{m}\" in tools/bau.json doesn't match a station name in Translink's data." + (" Did you mean " + " or ".join(f'"{x}"' for x in sug(m)) + "?" if sug(m) else " Check the spelling against the station card on the map.") for m in missing) + "\n")
    print("BAU names not found:", missing)
# ---------- every other train, busway and bus station (from data/network.json), drawn the same way as the BAU
# stations. BAU stations go first, so where two stations share an outline the BAU one keeps it.
try:
    _NET0 = json.load(open(os.path.join(REPO, "data", "network.json")))["data"]["stops"]
except Exception:
    _NET0 = {}
ALL = sorted(k for k, s in _NET0.items() if s[3] in ("train", "busway", "busstn", "tram") and k in stops and k not in BAU and k not in EXTRA)
def plabel(name, code):
    m = re.search(r",\s*platform\s+(\w+)\s*$", name, re.I)
    if m: return m.group(1)
    m = re.search(r"\bstop\s+(\w{1,4})\b", name, re.I)
    if m: return m.group(1)
    m = re.search(r",\s*(\w{1,3})\s*$", name)
    if m: return m.group(1)
    if code and re.fullmatch(r"\w{1,3}", code.strip()): return code.strip()   # e.g. "Chermside Shopping Centre interchange B" (bay B)
    return None

# ---------- platform outlines from Overture Maps (OpenStreetMap platforms the base map leaves out, such as
# the underground Queen Street bus station and Cultural Centre busway platforms). Kept in
# tools/platform_shapes.json and re-downloaded only when Overture publishes a new release.
def overture_platforms():
    cache_p = os.path.join(REPO, "tools", "platform_shapes.json")
    cache = json.load(open(cache_p)) if os.path.exists(cache_p) else {}
    ids = BAU + EXTRA + ALL
    pts_ = [(float(stops[i]["stop_lon"]), float(stops[i]["stop_lat"])) for i in ids if i in stops]
    bb = (min(p[0] for p in pts_) - 0.01, min(p[1] for p in pts_) - 0.01, max(p[0] for p in pts_) + 0.01, max(p[1] for p in pts_) + 0.01)
    try:
        import io, requests, pyarrow.parquet as pq, pyarrow.compute as pc
        from shapely import wkb
        sys.path.insert(0, os.path.join(REPO, "tools"))
        from od_places import _HTTPRangeFile
        stac = "https://stac.overturemaps.org"
        rel = requests.get(f"{stac}/catalog.json", timeout=60).json()["latest"]
        if cache.get("release") == rel and cache.get("bbox") == [round(v, 4) for v in bb]:
            return cache["polys"]
        n = int(requests.get(f"{stac}/{rel}/base/infrastructure/collection.json", timeout=60).json()["partition:file_count"])
        polys = []
        for i in range(n):
            it = requests.get(f"{stac}/{rel}/base/infrastructure/{i:05d}/{i:05d}.json", timeout=60).json(); b = it["bbox"]
            if not (b[0] <= bb[2] and b[2] >= bb[0] and b[1] <= bb[3] and b[3] >= bb[1]):
                continue
            url = [a["href"] for a in it["assets"].values() if "amazonaws.com" in a["href"]][0]
            f = pq.ParquetFile(io.BufferedReader(_HTTPRangeFile(url), buffer_size=8 << 20)); md = f.metadata
            cols = [md.schema.column(k).path for k in range(md.num_columns)]; ix = {c: k for k, c in enumerate(cols)}
            keep = []
            for r in range(md.num_row_groups):
                stt = lambda c: md.row_group(r).column(ix[c]).statistics
                if stt("bbox.xmin").max >= bb[0] and stt("bbox.xmax").min <= bb[2] and stt("bbox.ymin").max >= bb[1] and stt("bbox.ymax").min <= bb[3]:
                    keep.append(r)
            if not keep:
                continue
            tb = f.read_row_groups(keep, columns=["geometry", "bbox", "class", "names"])
            bx = tb.column("bbox").combine_chunks(); x = pc.struct_field(bx, "xmin"); y = pc.struct_field(bx, "ymin")
            tb = tb.filter(pc.and_(pc.and_(pc.greater_equal(x, bb[0]), pc.less_equal(x, bb[2])), pc.and_(pc.greater_equal(y, bb[1]), pc.less_equal(y, bb[3]))))
            tb = tb.filter(pc.equal(tb.column("class"), "platform"))
            for r in tb.to_pylist():
                g = wkb.loads(r["geometry"])
                for gg in getattr(g, "geoms", [g]):
                    if gg.geom_type == "Polygon" and gg.area > 0:
                        polys.append({"n": (r["names"] or {}).get("primary") or "", "c": [[round(a, 6), round(c, 6)] for a, c in gg.exterior.coords]})
        if len(polys) < 5:
            raise RuntimeError(f"only {len(polys)} platform outlines found")
        json.dump({"release": rel, "bbox": [round(v, 4) for v in bb], "polys": polys}, open(cache_p, "w"), separators=(",", ":"))
        print(f"Overture {rel}: {len(polys)} platform outlines")
        return polys
    except Exception as e:      # unreachable: use the last download (or the base map alone)
        print("Overture platform outlines not updated:", e)
        return cache.get("polys", [])

OV_RAW = overture_platforms()
OV_POLYS = [Polygon(p["c"]).buffer(0) for p in OV_RAW]
OV_NAMED = [(re.sub(r"\s+", " ", p["n"].lower()).strip(), Polygon(p["c"]).buffer(0)) for p in OV_RAW if p.get("n")]

out = []
CLAIMED = []
for sid in BAU + EXTRA + ALL:
    st = stops.get(sid)
    if not st: print("missing", sid); continue
    lo0, la0 = float(st["stop_lon"]), float(st["stop_lat"])
    kx = 111.32 * math.cos(math.radians(la0)); ky = 110.57
    dlo, dla = RADIUS / kx, RADIUS / ky
    polys = []
    for x in range(tx(lo0 - dlo), tx(lo0 + dlo) + 1):
        for y in range(ty(la0 + dla), ty(la0 - dla) + 1):
            d = rd.get(Z, x, y)
            if not d: continue
            try: d = gzip.decompress(d)
            except OSError: pass
            lay = mapbox_vector_tile.decode(d).get("landuse")
            if not lay: continue
            ext = lay.get("extent", 4096)
            for f in lay["features"]:
                if f["properties"].get("kind") != "platform": continue
                g = shape(f["geometry"])
                g = transform(lambda px, py, z=None, x=x, y=y: tuple(zip(*[lonlat(x, y, a, b, ext) for a, b in zip(px, py)])), g)
                polys.append(g.buffer(0))
    polys += [g for g in OV_POLYS if g.distance(Point(lo0, la0)) * 111000 < RADIUS * 1000]
    area = unary_union(polys) if polys else None
    pts = []
    for k, s in stops.items():
        if s.get("parent_station") != sid: continue
        lb = None if re.search(r"\bstop\s+\d{3}\b", s["stop_name"], re.I) else plabel(s["stop_name"], s.get("platform_code"))
        if lb and not any(p["n"] == lb for p in pts):   # one number per platform (a station entry can repeat platform 1)
            pts.append({"n": lb, "sn": s["stop_name"], "ll": [round(float(s["stop_lon"]), 6), round(float(s["stop_lat"]), 6)]})
    # Helensvale's platforms 1, 2, 4 and 5 are listed without a parent; add same-named platforms within 300 m
    base = st["stop_name"].lower().replace(" busway station", "").replace(" bus station", "").replace(" station", "")
    for k, s in stops.items():
        if s.get("parent_station") or k == sid or not s["stop_name"].lower().startswith(base): continue
        if math.hypot((float(s["stop_lon"]) - lo0) * kx, (float(s["stop_lat"]) - la0) * ky) > 0.3: continue
        lb = plabel(s["stop_name"], s.get("platform_code")) if re.search(r"platform", s["stop_name"], re.I) else None
        if lb and not any(p["n"] == lb for p in pts): pts.append({"n": lb, "sn": s["stop_name"], "ll": [round(float(s["stop_lon"]), 6), round(float(s["stop_lat"]), 6)]})
    # Outlines, from the base map and Overture (OpenStreetMap). A square is only drawn when no outline qualifies,
    # so a platform that gets mapped later switches over by itself.
    #   1. every outline a BAU station's platform sits on (within 25 m), as before;
    #   2. for a platform still without one: an outline named exactly like it ("Roma Street busway, platform 1",
    #      up to 150 m away), or named for the station and its number ("Cultural Centre Platform 1", up to 60 m);
    #   3. a station drawn beside a BAU station: an unnamed outline within 15 m that isn't one of the BAU station's.
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    stem = norm(base_name(st["stop_name"]))
    cands = [(norm(n_), g) for n_, g in OV_NAMED if g.distance(Point(lo0, la0)) * 111000 < RADIUS * 1000]
    unnamed = [g for g in getattr(area, "geoms", [area]) if g.area > 0] if area is not None else []
    keep, used = [], []
    def take(g):
        if not any(g.equals(u) for u in used):
            used.append(g); keep.append([[round(a, 6), round(b, 6)] for a, b in g.exterior.coords])
    if sid not in EXTRA:
        for g in unnamed:
            if sid in ALL and any(g.intersects(c) for c in CLAIMED): continue   # already drawn for a station before it
            if any(g.distance(Point(p["ll"])) * 111000 < MATCH for p in pts):
                take(g)
    base_set = list(used)
    for p in pts:
        P = Point(p["ll"])
        if any(g.distance(P) * 111000 < MATCH for g in base_set):
            p["got"] = 1; continue
        sn = norm(p.get("sn"))
        exact = [g for n_, g in cands if n_ == sn and g.distance(P) * 111000 < 150]
        numbered = [g for n_, g in cands if stem and n_.startswith(stem) and re.search(r"\bplatform " + re.escape(p["n"].lower()) + r"\b", n_) and g.distance(P) * 111000 < 60]
        if exact or numbered:
            take(min(exact or numbered, key=lambda g: g.distance(P))); p["got"] = 1; continue
        if sid in EXTRA:
            near = [g for g in unnamed if g.distance(P) * 111000 < 15 and not any(g.intersects(c) for c in CLAIMED)]
            if near:
                take(min(near, key=lambda g: g.distance(P))); p["got"] = 1
    if sid not in EXTRA:
        CLAIMED.extend(used)
    # where the base map has no platform shape, mark the platform/bay with a small box (about 12 m square)
    from shapely.affinity import scale
    shapes_ = [Polygon(a) for a in keep]
    for p in pts:
        P = Point(p["ll"])
        if p.get("got") or any(g.distance(P) * 111000 < MATCH for g in shapes_): continue
        b = scale(P.buffer(6 / 111000, cap_style=3), xfact=111.32 / kx, yfact=1)
        keep.append([[round(a, 6), round(c, 6)] for a, c in b.exterior.coords]); p["box"] = 1
    for p in pts:
        p.pop("sn", None); p.pop("got", None)
    if sid in ALL and not pts and not keep: continue   # turnbacks, relief points: nothing to draw
    out.append({"id": sid, "name": st["stop_name"], "areas": keep, "pts": sorted(pts, key=lambda p: (int(re.match(r"\d*", p["n"]).group() or 999), p["n"]))})
    if area is not None and sid not in ALL: print("  nearest area to each number (m):", [round(min(g.distance(Point(p["ll"])) for g in getattr(area,"geoms",[area]))*111000) for p in pts])
    if sid not in ALL or not pts: print(st["stop_name"], "areas", len(keep), "numbers", [p["n"] for p in pts])
# menu labels: what kinds of service stop there ("Train and G:link station")
MODE = {"train": "Train", "busway": "Busway", "busstn": "Bus", "tram": "G:link", "ferry": "Ferry"}
try:
    NET = json.load(open(os.path.join(REPO, "data", "network.json")))["data"]["stops"]
except Exception:
    NET = {}
for m in MENU:
    kinds = []
    ids = [m["id"]] + m["with"]
    for k, s in NET.items():
        if k in ids or (s[3] in MODE and base_name(s[0]) == base_name(m["name"]) and math.hypot((s[2] - float(stops[m["id"]]["stop_lon"])) * 98.7, (s[1] - float(stops[m["id"]]["stop_lat"])) * 110.6) <= 0.4):
            lab = MODE.get(s[3])
            if lab and lab not in kinds:
                kinds.append(lab)
    order = ["Train", "Busway", "Bus", "G:link", "Ferry"]
    kinds = sorted(kinds, key=order.index)
    kinds = [k if i == 0 or k == "G:link" else k.lower() for i, k in enumerate(kinds)]
    m["sub"] = (" and ".join(kinds) + " station") if kinds else "Station"
    m.pop("with")
MENU.sort(key=lambda m: m["name"].lower())   # the BAU menu is alphabetical, whatever order tools/bau.json lists them in
json.dump({"stations": out, "bau": MENU}, open(os.path.join(REPO, "data", "platforms.json"), "w"), separators=(",", ":"))
