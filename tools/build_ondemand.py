#!/usr/bin/env python3
"""Build data/ondemand.json: Translink on-demand service areas and key destinations.

Usage: build_ondemand.py <gtfs_dir> <repo>

Reads Translink's on-demand web pages, downloads the map files (KML) they link to,
and reads Logan's destinations table. Destinations without their own map file are
pinned automatically when their name confidently matches a Translink stop or a named
place in the base map (tiles/seq.pmtiles); the rest are listed as "not marked on map".

Areas are configured in tools/ondemand.json. If a page or file can't be read, the
previous data/ondemand.json is kept and a message is added to zone_check.txt (the
weekly refresh turns that into a GitHub issue).
"""
import sys, os, re, json, csv, math, gzip, html, subprocess, datetime, urllib.parse
import xml.etree.ElementTree as ET

GTFS, REPO = sys.argv[1], sys.argv[2]
CFG = json.load(open(os.path.join(REPO, "tools", "ondemand.json")))
_AUTO = os.path.join(REPO, "tools", "ondemand_auto.json")
if os.path.exists(_AUTO):   # services added automatically by tools/discover_ondemand.py
    CFG["areas"] = CFG["areas"] + json.load(open(_AUTO)).get("areas", [])
_SYNC = os.path.join(REPO, "tools", "ondemand_sync.json")   # notes from tools/sync_ondemand.py (hours / key locations)
SYNC_NOTES = json.load(open(_SYNC)).get("notes", {}) if os.path.exists(_SYNC) else {}
OUT = os.path.join(REPO, "data", "ondemand.json")
BASE = "https://translink.com.au"
problems = []


def fetch(url):
    r = subprocess.run(["curl", "-sSL", "-m", "60", "--fail", "-A", "Mozilla/5.0 seq-transport-map", url],
                       capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"could not download {url}")
    return r.stdout


def kml_links(page_html):
    return sorted(set(urllib.parse.urljoin(BASE, h) for h in re.findall(r'href="([^"]+\.km[lz])"', page_html, re.I)))


def parse_kml(data):
    """Return list of (name, kind, coords) where kind is 'poly' or 'pt'."""
    s = data.decode("utf-8", "replace")
    s = re.sub(r'xmlns(:\w+)?="[^"]*"', "", s)
    s = re.sub(r"<(/?)\w+:", r"<\1", s)
    root = ET.fromstring(s.encode())
    out = []
    for pm in root.iter("Placemark"):
        nm = (pm.findtext("name") or "").strip()
        for poly in pm.iter("Polygon"):
            ring = poly.find(".//outerBoundaryIs//coordinates")
            if ring is not None:
                pts = [[round(float(a), 5), round(float(b), 5)] for a, b, *_ in
                       (c.split(",") for c in ring.text.split())]
                out.append((nm, "poly", pts))
        for pt in pm.iter("Point"):
            c = pt.findtext("coordinates").strip().split(",")
            out.append((nm, "pt", [round(float(c[0]), 5), round(float(c[1]), 5)]))
    return out


def table_rows(page_html):
    """Logan-style table: each row = (list of suburbs, list of destinations)."""
    rows = []
    for tr in re.findall(r"<tr>(.*?)</tr>", page_html, re.S):
        tds = re.findall(r"<td>(.*?)</td>", tr, re.S)
        if len(tds) == 2:
            li = lambda t: [html.unescape(re.sub(r"<[^>]+>", "", x)).strip() for x in re.findall(r"<li>(.*?)</li>", t, re.S)]
            rows.append((li(tds[0]), li(tds[1])))
    return rows


# ---------- automatic place matching
GENERIC = {"shopping", "centre", "center", "station", "bus", "train", "busway", "the", "and", "of", "stop", "platform"}


def toks(s):
    s = s.lower().replace("'n'", "n").replace("&", " and ")
    return [t for t in re.split(r"[^a-z0-9]+", s) if t]


def dist(a, b):
    kx = 111.32 * math.cos(math.radians(b[1]))
    return math.hypot((a[0] - b[0]) * kx, (a[1] - b[1]) * 110.57)


def centroid(pts):
    return [round(sum(p[0] for p in pts) / len(pts), 5), round(sum(p[1] for p in pts) / len(pts), 5)]


STOP_LL = {}


def load_stops():
    out = []
    with open(os.path.join(GTFS, "stops.txt"), encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            ll = [float(r["stop_lon"]), float(r["stop_lat"])]
            out.append((r["stop_name"], ll))
            STOP_LL[r["stop_id"]] = ll
            if r.get("stop_code"):
                STOP_LL.setdefault(r["stop_code"], ll)
    return out


PLACES = None
SUBURBS = {}


def suburb_centres():
    """Suburb -> middle of its stops, from the ', Suburb' ending of Translink's stop descriptions."""
    acc = {}
    with open(os.path.join(GTFS, "stops.txt"), encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            m = re.search(r",\s*([A-Z][A-Za-z' -]+)$", r.get("stop_desc") or "")
            if m:
                acc.setdefault(m.group(1).strip(), []).append((float(r["stop_lon"]), float(r["stop_lat"])))
    return {k: [sum(p[0] for p in v) / len(v), sum(p[1] for p in v) / len(v)] for k, v in acc.items()}


def pin(name, stops, pois, near, zones, maxkm):
    """Translink stop or base-map place first; then OpenStreetMap's place search (marked approximate)."""
    ll = match(name, stops, pois, near)
    if ll:
        return {"n": name, "ll": ll}
    if PLACES and zones:
        ll, src = PLACES.find(name, zones, maxkm)
        if ll:
            return {"n": name, "ll": ll, "approx": src == "osm"}
    return {"n": name, "ll": None}


def dest_pin(d, stops, pois, near, zones=None, maxkm=2.0):
    """A destination is a name (matched automatically) or {"n": name, "stops": [stop ids Translink gives]}."""
    if isinstance(d, dict):
        lls = [STOP_LL[s] for s in d.get("stops", []) if s in STOP_LL]
        if lls:
            return {"n": d["n"], "ll": [round(sum(p[0] for p in lls) / len(lls), 6), round(sum(p[1] for p in lls) / len(lls), 6)]}
        if d.get("stops"):
            problems.append(f"{d['n']}: stop {', '.join(d['stops'])} isn't in Translink's stop list any more.")
        return pin(d["n"], stops, pois, near, zones, maxkm)
    return pin(d, stops, pois, near, zones, maxkm)


def load_pois(bbox):
    try:
        from pmtiles.reader import Reader, MmapSource
        import mapbox_vector_tile
    except ImportError:
        print("pmtiles/mapbox-vector-tile not installed: base-map places skipped")
        return []
    z = 14
    n = 2 ** z
    def tx(lon): return int((lon + 180) / 360 * n)
    def ty(lat):
        r = math.radians(lat)
        return int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n)
    rd = Reader(MmapSource(open(os.path.join(REPO, "tiles", "seq.pmtiles"), "rb")))
    out = []
    for x in range(tx(bbox[0]), tx(bbox[2]) + 1):
        for y in range(ty(bbox[3]), ty(bbox[1]) + 1):
            d = rd.get(z, x, y)
            if not d:
                continue
            try:
                d = gzip.decompress(d)
            except OSError:
                pass
            t = mapbox_vector_tile.decode(d)
            lay = t.get("pois")
            if not lay:
                continue
            ext = lay.get("extent", 4096)
            for f in lay["features"]:
                nm = f["properties"].get("name")
                g = f["geometry"]
                if not nm or g["type"] != "Point":
                    continue
                px, py = g["coordinates"]
                lon = (x + px / ext) / n * 360 - 180
                lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1 - py / ext) / n))))
                out.append((nm, [lon, lat]))
    return out


def match(dest, stops, pois, near):
    """Return [lon,lat] if the destination confidently matches, else None."""
    dt = toks(dest)
    key = [t for t in dt if t not in GENERIC]
    if not key:
        return None
    is_stn = "station" in dt or ("park" in dt and "ride" in dt)
    hits = []
    if is_stn:
        phrase = " ".join(key)
        for nm, ll in stops:
            ct = toks(nm)
            head = " ".join(t for t in ct[:len(key) + 2] if t not in GENERIC)
            # e.g. "Browns Plains station, stop 3A"  /  "Greenbank RSL park 'n' ride"
            if (" ".join(ct).startswith(phrase) and ("station" in ct or "ride" in ct)) and head.startswith(phrase):
                hits.append(ll)
    else:
        for nm, ll in pois + stops:
            ct = set(toks(nm))
            if all(k in ct for k in key):
                hits.append(ll)
    hits = [h for h in hits if dist(h, near) < 12]
    if not hits:
        return None
    c = centroid(hits)
    if max(dist(h, c) for h in hits) > 0.5:   # matches spread out: ambiguous, don't guess
        return None
    return c


def picture_pins(g, dests):
    """Key locations Translink marks on its own map picture: read the labels next to the icons (OCR) and
    place the ones not pinned exactly by a stop or base-map match. The picture is lined up using the key
    locations whose position is known; failing that, with the road alignment saved when it was traced.
    Re-read whenever the picture or the list of names changes."""
    zid = g["zone"]
    meta = TRACED.get("_pictures", {}).get(zid)
    if not g.get("picture") or not meta or not meta.get("url"):
        return
    names = [d["n"] for d in dests]
    key = meta.get("sha", "") + "|" + "|".join(names)
    try:
        sys.path.insert(0, os.path.join(REPO, "tools"))
        import trace_ondemand as T
        if meta.get("labels_key") != key:
            px = T.read_labels(fetch(meta["url"]), names)
            # Translink published a new picture: key locations that were on the old one and aren't on the new
            # one have been removed, so they come off the map. (Only if the new picture was read about as well
            # as the old one, so a poor read can't remove things; anything that reappears comes back.)
            before, now = set(meta.get("labels", {})), set(px)
            dropped = set(meta.get("dropped", []))
            if meta.get("labels_key") and meta["labels_key"].split("|")[0] != meta.get("sha") and before and len(before & now) >= 0.5 * len(before):
                gone = before - now
                if gone:
                    print(f"{g['name']}: removed from Translink's updated map: {', '.join(sorted(gone))}")
                dropped |= gone
            meta["dropped"] = sorted(dropped - now)
            meta["labels"] = {n: list(v) for n, v in px.items()}; meta["labels_key"] = key
            TRACED_CHANGED[0] = True
        px = {n: tuple(v) for n, v in meta.get("labels", {}).items()}
        if meta.get("dropped"):
            dests[:] = [d for d in dests if d["n"] not in set(meta["dropped"])]
        known = {d["n"]: d["ll"] for d in dests if d["ll"] and not d.get("approx")}
        to_ll = T.fit_labels(px, known)
        if not to_ll and meta.get("affine"):
            a = meta["affine"]
            f = lambda x, y: [round((x - a["bx"]) / a["ax"] + a["lon0"], 6), round((y - a["by"]) / a["ay"] + a["lat0"], 6)]
            if all(math.dist(f(*px[n]), known[n]) * 100000 <= 250 for n in px if n in known):
                to_ll = f
        if not to_ll:
            return
        # Translink's icon says roughly where each key location is. Use the most precise record near it:
        # a Translink stop given by ID always stands; otherwise the base-map / OpenStreetMap / Overture
        # record nearest the icon (within 600 m); otherwise the icon's own position.
        exact_ids = {x["n"] for x in g["dests"] if isinstance(x, dict) and x.get("stops")}
        for d in dests:
            if d["n"] not in px or d["n"] in exact_ids:
                continue
            icon = to_ll(*px[d["n"]])
            cands = []
            if d["ll"] and not d.get("approx"):
                cands.append({"name": d["n"], "ll": d["ll"], "src": "stops/base map"})
            if PLACES:
                cands += PLACES.candidates(d["n"], [TRACED[zid]], 2.0)
            # same place = most of the words in common, both ways ("Redbank Plains Shopping Village" yes,
            # "Redbank Plains Soccer Field" no); then the most trusted source, then the nearest to the icon
            tk = lambda t: set(re.split(r"[^a-z0-9]+", t.lower().replace(".", ""))) - {""}
            sim = lambda c: len(tk(c["name"]) & tk(d["n"])) / max(1, len(tk(c["name"]) | tk(d["n"])))
            rank = {"stops/base map": 0, "osm": 1, "overture": 2}
            near = [c for c in cands if math.dist(c["ll"], icon) * 100000 <= 600 and sim(c) >= 0.6]
            if near:
                best = min(near, key=lambda c: (-round(sim(c), 2), rank.get(c["src"], 3), math.dist(c["ll"], icon)))
                d["ll"], d["approx"] = best["ll"], best["src"] != "stops/base map"
                how = f"{best['src']} record '{best['name']}', {round(math.dist(best['ll'], icon) * 100000)} m from Translink's icon"
            else:
                d["ll"], d["approx"] = icon, True
                how = "Translink's map icon" + (f" (nearest database record was {round(min(math.dist(c['ll'], icon) for c in cands) * 100000)} m away)" if cands else "")
            print(f"   {d['n']}: {how}")
    except Exception as e:
        print(f"{g['name']}: key locations not read from the map picture ({e})")


TRACED_CHANGED = [False]

# ---------- build
try:
    stops = load_stops()
    try:
        sys.path.insert(0, os.path.join(REPO, "tools"))
        from od_places import Places
        SUBURBS = suburb_centres()
        PLACES = Places(REPO, SUBURBS)
    except Exception as e:
        print("OpenStreetMap place search not used:", e)
    areas = []
    TRACED = json.load(open(os.path.join(REPO, "tools", "ondemand_traced.json")))
    for a in CFG["areas"]:
        if a.get("suburbs"):
            # area Translink describes only by suburb names (Tamborine Mountain): official suburb borders from
            # tools/od_suburbs.py, rechecked each Overture release; the names and timetable are kept up to date
            # from Translink's page by tools/sync_ondemand.py
            sys.path.insert(0, os.path.join(REPO, "tools"))
            from od_suburbs import borders
            g = a["groups"][0]
            bd = borders(a["suburbs"])
            exact = {n.lower(): ll for n, ll in stops}
            dl = []
            for d in g["dests"]:
                n = d if isinstance(d, str) else d["n"]
                ll = exact.get(n.lower())
                dl.append({"n": n, "ll": ll} if ll else dest_pin(d, stops, [], centroid(bd["zone"]), None, 60.0))
            out = {k: a[k] for k in ("id", "name", "page", "how")}
            out.update({"groups": [{"name": g["name"], "zones": [bd["zone"]], "hours": g.get("hours"), "dests": dl}],
                        "suburbs": True, "dlabel": "Runs to"})
            notes = list(SYNC_NOTES.get(a["id"], []))
            if bd.get("missing"):
                notes.append("No border could be found for " + ", ".join(bd["missing"]) + ", so the area shown may be smaller than the real one.")
            if notes:
                out["notes"] = notes
            areas.append(out)
            print(f"{a['name']}: suburb borders for {bd['found']} (inside them: {bd['inside']}; not found: {bd['missing']})")
            for d in dl:
                print(f"   {'pin ' if d['ll'] else '----'} {d['n']}")
            continue
        if a.get("traced"):
            # shapes traced from Translink's map pictures (tools/ondemand_traced.json); pins matched by name
            groups = []
            for g in a["groups"]:
                z = TRACED[g["zone"]]
                b = [min(p[0] for p in z) - 0.08, min(p[1] for p in z) - 0.08, max(p[0] for p in z) + 0.08, max(p[1] for p in z) + 0.08]
                pois = load_pois(b)
                dl = [dest_pin(d, stops, pois, centroid(z), [z], 2.0) for d in g["dests"]]
                picture_pins(g, dl)
                groups.append({"name": g["name"], "zones": [z], "hours": g.get("hours"), "dests": dl})
            out = {k: a[k] for k in ("id", "name", "page", "how")}
            out.update({"groups": groups, "traced": True, "dlabel": "Key locations"})
            notes = []
            for g in a["groups"]:
                m = TRACED.get("_pictures", {}).get(g["zone"], {})
                if m.get("pending_sha"):
                    d_ = datetime.date.fromisoformat(m.get("pending_since", datetime.date.today().isoformat()))
                    notes.append(f"Translink updated the map for {g['name']} around {d_.day} {d_:%B %Y}, but {m.get('pending_why', 'it could not be traced confidently')}. "
                                 f"The area shown is from Translink's previous map, so check Translink's page for the latest.")
            notes += SYNC_NOTES.get(a["id"], [])
            if notes:
                out["notes"] = notes
            if a.get("auto"):
                out["auto"] = True
            if a.get("starts"):
                out["starts"] = a["starts"]
            areas.append(out)
            print(f"{a['name']}: traced, {len(groups)} groups")
            for g in groups:
                for d in g["dests"]:
                    print(f"   {('appx' if d.get('approx') else 'pin ') if d['ll'] else '----'} {d['n']}")
            continue
        page = fetch(BASE + a["map_page"]).decode("utf-8", "replace")
        feats = []
        for u in kml_links(page):
            feats += parse_kml(fetch(u))
        polys = [(n, c) for n, k, c in feats if k == "poly"]
        pts = [(n, c) for n, k, c in feats if k == "pt"]
        if not polys:
            raise RuntimeError(f"no service areas found on {BASE + a['map_page']}")
        allpts = [p for _, c in polys for p in c]
        bbox = [min(p[0] for p in allpts) - 0.08, min(p[1] for p in allpts) - 0.08,
                max(p[0] for p in allpts) + 0.08, max(p[1] for p in allpts) + 0.08]
        groups = []
        if a.get("destinations_page"):
            pois = load_pois(bbox)
            rows = table_rows(fetch(BASE + a["destinations_page"]).decode("utf-8", "replace"))
            if not rows:
                raise RuntimeError(f"destinations table not found on {BASE + a['destinations_page']}")
            byname = {n.strip().lower(): c for n, c in polys}
            for subs, dests in rows:
                zs = [byname[s.lower()] for s in subs if s.lower() in byname]
                missing = [s for s in subs if s.lower() not in byname]
                if missing:
                    problems.append(f"{a['name']}: no map file found for {', '.join(missing)}.")
                near = centroid([p for z in zs for p in z]) if zs else centroid(allpts)
                groups.append({"name": ", ".join(subs), "zones": zs, "pickup": ", ".join(subs),
                               "dests": [pin(d, stops, pois, near, zs, 8.0) for d in dests]})
        else:
            for n, c in sorted(polys, key=lambda x: a.get("zone_names", {}).get(x[0], x[0])):
                nice = a.get("zone_names", {}).get(n) or (re.sub(r"(?<=[a-z])(?=[A-Z])", " ", re.sub(r"_[A-Z]{1,3}$", "", n)).replace("_", " ").strip() or n)
                groups.append({"name": nice, "zones": [c], "dests": None})
            a_dests = [{"n": n, "ll": c} for n, c in pts]
        out = {k: a[k] for k in ("id", "name", "page", "how")}
        out["groups"] = groups
        if a.get("hours"):          # read from Translink's page each week by tools/sync_ondemand.py
            out["hours"] = a["hours"]
        if SYNC_NOTES.get(a["id"]):
            out["notes"] = SYNC_NOTES[a["id"]]
        if a.get("starts"):
            out["starts"] = a["starts"]
        if a.get("auto"):
            out["auto"] = True
        if not a.get("destinations_page"):
            out["dests"] = a_dests
        areas.append(out)
        print(f"{a['name']}: {len(polys)} areas, {len(groups)} groups")
        for g in groups:
            for d in (g["dests"] or []):
                print(f"   {('appx' if d.get('approx') else 'pin ') if d['ll'] else '----'} {d['n']}")
        for d in out.get("dests", []):
            print(f"   pin  {d['n']}")
except Exception as e:
    problems.append(f"On-demand areas could not be updated: {e}. The map keeps showing the previous version.")
    areas = None

# (new services on Translink's hub page are found and added by tools/discover_ondemand.py)

if problems:
    with open(os.path.join(REPO, "zone_check.txt"), "a") as f:
        f.write("\n### On-demand service areas\n\n" + "\n".join("- " + p for p in problems) +
                "\n\nCheck Translink's on-demand pages (translink.com.au/ondemand) and update tools/ondemand.json if a page has moved.\n")
    print("\n".join(problems))

# last resort for anything still unmarked: Overture Maps' open places database (see tools/od_places.py)
if areas is not None and PLACES:
    for ar in areas:
        for g in ar["groups"]:
            for d in (g.get("dests") or []):
                if not d["ll"] and g.get("zones"):
                    ll, src = PLACES.find(d["n"], g["zones"], 2.0 if ar.get("traced") else 8.0, sources=("osm", "overture"))
                    if ll:
                        d["ll"], d["approx"] = ll, src != "manual"
                        print(f"   found with {src}: {d['n']}")

if TRACED_CHANGED[0]:
    json.dump(TRACED, open(os.path.join(REPO, "tools", "ondemand_traced.json"), "w"), indent=0)

if PLACES:
    PLACES.save()
    for l in PLACES.log:
        print("place search:", l)

top_notes = []
# services Translink runs in SEQ that aren't drawn because there's no map of their area (e.g. Tamborine Mountain);
# shown as a sentence on the On demand overview, so it stays right when one is drawn or a new one appears
_nm = lambda p: re.sub(r"^Mt (\w+)$", r"\1 Mountain", p.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title())   # mt-tamborine -> Tamborine Mountain
undrawn = [{"page": BASE + p, "name": _nm(p), "why": why} for p, why in CFG.get("not_drawn", {}).items() if "outside seq" not in why.lower()]
if os.path.exists(_AUTO):
    for path, why in json.load(open(_AUTO)).get("failed", {}).items():
        top_notes.append(f"Translink lists an on-demand service that isn't drawn here yet ({BASE + path}): {why}.")

if areas is not None:
    json.dump({"updated": datetime.date.today().isoformat(), "areas": areas, "notes": top_notes, "undrawn": undrawn}, open(OUT, "w"), separators=(",", ":"))
    print("wrote", OUT, os.path.getsize(OUT), "bytes")
