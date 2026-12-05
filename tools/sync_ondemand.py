#!/usr/bin/env python3
"""Keep on-demand hours and key locations in step with Translink's pages.

Usage: sync_ondemand.py <repo>

Every week, for each on-demand service on the map (tools/ondemand.json, plus any added automatically in
tools/ondemand_auto.json), this reads its Translink page and picks out:

  - the hours ("When you can travel" / "Operating hours"), for each roam zone where the page lists them
    separately (Ipswich zones C and D);
  - the key locations (the list after "...key locations..." or "Service area"), for services whose areas
    are traced from map pictures. Gold Coast and Logan key locations come from Translink's map files and
    destinations table, which tools/build_ondemand.py already reads every week.

What it read last time is kept in tools/ondemand_sync.json. When Translink changes the page:
  - new or changed hours replace the ones on the map;
  - a key location Translink adds is added (and pinned by tools/build_ondemand.py); one it removes is removed.
    A renamed one counts as removed plus added, so it gets pinned afresh.
If the page can't be read, or the hours or key locations can no longer be found on it, or it lists a roam
zone the map doesn't have, nothing is changed: an amber note goes on that service's card and the weekly run
opens an issue, until the page reads cleanly again.
"""
import sys, os, re, json, html, hashlib, datetime, difflib, subprocess

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
CFGP = os.path.join(REPO, "tools", "ondemand.json")
AUTOP = os.path.join(REPO, "tools", "ondemand_auto.json")
STATEP = os.path.join(REPO, "tools", "ondemand_sync.json")
TODAY = datetime.date.today()


def fetch(url):
    r = subprocess.run(["curl", "-sSL", "-m", "90", "--fail", "-A", "Mozilla/5.0 seq-transport-map", url], capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"could not download {url}")
    return r.stdout.decode("utf-8", "replace")


def page_text(h):
    t = re.sub(r"<script.*?</script>|<style.*?</style>|<nav.*?</nav>|<footer.*?</footer>|<header.*?</header>", "", h, flags=re.S)
    t = re.sub(r"<li[^>]*>", "\n• ", t)
    t = re.sub(r"<(br|/p|/li|/h\d|/div|/td|/tr|/ul|/ol)[^>]*>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    return [re.sub(r"\s+", " ", html.unescape(l)).strip() for l in t.split("\n") if l.strip() and l.strip() != "•"]


STOP = ("make a booking", "booking", "how to book", "fares", "service area", "roam zone", "where you can travel",
        "feedback", "changes and cancellations", "your pickup point", "community drop-in", "when you can travel", "operating hours")
bullet = lambda l: l.startswith("• ")


def hours_in(block):
    i = next((k for k, l in enumerate(block) if re.fullmatch(r"(when you can travel|operating hours)\W*", l.lower())), None)
    if i is None:
        return None
    out, intro = [], ""
    for l in block[i + 1:]:
        if bullet(l):
            out.append(l[2:])
        elif out or (len(l) < 40 and any(l.lower().startswith(w) for w in STOP)):
            break
        else:
            intro = l
    out = [re.sub(r"\s+from\s+(?=\d)", " ", re.sub(r":\s+", " ", l)).rstrip(".;: ") for l in out if re.search(r"\d", l)]
    if not out:
        return None
    if re.search(r"\bdaily\b", intro, re.I):
        out = ["Daily"] + out
    return "; ".join(out)


def keys_in(block):
    i = next((k for k, l in enumerate(block) if not bullet(l) and (re.search(r"key locations?\b.*:\s*$", l, re.I) or l.lower() == "service area")), None)
    if i is None:
        return None
    out = []
    for l in block[i + 1:]:
        if not bullet(l):
            break
        out.append(l[2:])
    out = [x for x in out if not re.match(r"(from|between) ", x, re.I)]
    res = []
    for x in out:
        m = re.search(r"\s+[-–]\s+stop IDs?\s+([\d ,and]+)", x, re.I)
        stops = re.findall(r"\d{5,7}", m.group(1)) if m else []
        n = re.split(r"\s+[-–]\s+", x)[0].strip().rstrip(".")
        res.append({"n": n, "stops": stops} if stops else {"n": n})
    return res or None


def zkey(name):
    m = re.match(r"(roam zone \w+)\b", name, re.I)
    return m.group(1).lower() if m else None


def blocks(lines, groups):
    """One block of page lines per group. Groups named "Roam zone C..." get their own part of the page."""
    keys = [zkey(g["name"]) for g in groups]
    if len(groups) < 2 or not all(keys):
        return {g["name"]: lines for g in groups}, []
    starts = {k: next((i for i, l in enumerate(lines) if l.lower().startswith(k)), None) for k in keys}
    heads = sorted(i for i in starts.values() if i is not None)
    out = {}
    for g, k in zip(groups, keys):
        s = starts[k]
        if s is None:
            out[g["name"]] = None
            continue
        e = next((i for i in heads if i > s), len(lines))
        e = min(e, next((i for i, l in enumerate(lines) if i > s and l.lower().startswith("make a booking")), len(lines)))
        out[g["name"]] = lines[s:e]
    extra = sorted({zkey(l) for l in lines if re.match(r"roam zone \w+\s*[-–:]", l, re.I)} - set(keys))
    return out, [next(l for l in lines if zkey(l) == x) for x in extra]


norm = lambda s: re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def suburbs_in(lines):
    """'You can catch the service from Tamborine Mountain, North Tamborine and Eagle Heights.' -> the names"""
    for l in lines:
        m = re.search(r"(?:catch the service|pick you up|picks you up|pick-?up area[^:]*?)\s+(?:from|in|includes?)\s+(.+?)(?:\.|\s+before\b|\s+then\b|$)", l, re.I)
        if m:
            parts = [p.strip() for p in re.split(r",\s*|\s+and\s+|\s+or\s+", m.group(1)) if p.strip()]
            if parts and all(re.fullmatch(r"[A-Z][A-Za-z' -]{2,40}", p) for p in parts):
                return parts
    return None


def timetable_in(h):
    """Timetables given as tables under headings ("From Tamborine Mountain", "To Tamborine Mountain").
    Returns (text for the card, place names in the tables)."""
    out, places = [], []
    for head, body in re.findall(r"<h\d[^>]*>(.*?)</h\d>(.*?)(?=<h\d|$)", h, re.S):
        head = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", head))).strip()
        t = re.search(r"<table.*?</table>", body, re.S)
        if not t or not re.match(r"(from|to)\b", head, re.I):
            continue
        rows = []
        for tr in re.findall(r"<tr.*?</tr>", t.group(0), re.S):
            cells = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", c))).strip() for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S)]
            if cells:
                rows.append(cells)
        if not rows:
            continue
        places += [r[0] for r in rows if r[0] not in places]
        note = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body.split("<table")[0]))).strip()
        trips = []
        for c in range(1, max(len(r) for r in rows)):
            stops = [(r[0], r[c]) for r in rows if c < len(r) and re.search(r"\d", r[c])]
            if len(stops) >= 2:
                if re.match(r"from\b", head, re.I):
                    trips.append(f"{stops[0][1]} to {stops[-1][0]} (arrives {stops[-1][1]})")
                else:
                    trips.append(f"{stops[0][1]} from {stops[0][0]} (arrives {stops[-1][1]})")
            elif len(stops) == 1:
                trips.append(f"{stops[0][1]} {stops[0][0]}")
        if trips:
            days = "Monday to Friday" if re.search(r"monday to friday", note, re.I) else ""
            out.append(f"{head}{' (' + days + ')' if days else ''}: " + "; ".join(trips))
    if out and re.search(r"not (currently )?operate on weekends", h, re.I):
        out.append("No service on weekends or public holidays")
    return (". ".join(out) or None), places
dname = lambda d: d if isinstance(d, str) else d["n"]


def similar(a, b):
    a, b = norm(a), norm(b)
    ta, tb = set(a.split()), set(b.split())
    return max(difflib.SequenceMatcher(None, a, b).ratio(), len(ta & tb) / max(1, min(len(ta), len(tb))))


def main():
    cfg = json.load(open(CFGP))
    auto = json.load(open(AUTOP)) if os.path.exists(AUTOP) else {"areas": []}
    state = json.load(open(STATEP)) if os.path.exists(STATEP) else {}
    state.setdefault("_help", "What tools/sync_ondemand.py last read from each on-demand page (hours and key locations), "
                               "so it can tell when Translink changes them. 'notes' are shown on the On demand cards.")
    seen, notes = state.setdefault("pages", {}), {}
    changed = {"cfg": False, "auto": False}
    log = []
    for src, conf in (("cfg", cfg), ("auto", auto)):
        for a in conf.get("areas", []):
            aid, prev = a["id"], seen.get(a["id"], {})
            first = not prev
            try:
                raw = fetch(a["page"])
                lines = page_text(raw)
            except Exception as e:
                notes.setdefault(aid, []).append(f"Translink's page for this service couldn't be read on {TODAY.day} {TODAY:%B %Y}, "
                                                 "so its hours and key locations may be out of date. Check Translink's page.")
                log.append(f"{a['name']}: {e}")
                continue
            now = {"read": TODAY.isoformat(), "groups": {}}
            if a.get("suburbs"):
                # area described by suburb names (Tamborine Mountain): the names, the timetable and the stations
                # it runs to are all read from the page; the borders themselves come from tools/od_suburbs.py
                g = a["groups"][0]
                subs, (tt, places) = suburbs_in(lines), timetable_in(raw)
                now.update({"suburbs": subs or prev.get("suburbs"), "hours": tt or prev.get("hours")})
                if subs is None:
                    notes.setdefault(aid, []).append("The list of pick-up suburbs couldn't be found on Translink's page any more; the area shown may be out of date.")
                elif subs != a["suburbs"]:
                    log.append(f"{a['name']}: pick-up suburbs {a['suburbs']} -> {subs}")
                    a["suburbs"] = subs; changed[src] = True
                    g["name"] = "Pick-up area: " + (", ".join(subs[:-1]) + " and " + subs[-1] if len(subs) > 1 else subs[0])
                if tt is None:
                    notes.setdefault(aid, []).append("The timetable couldn't be found on Translink's page any more; the times shown may be out of date.")
                elif tt != g.get("hours"):
                    log.append(f"{a['name']}: times {g.get('hours')!r} -> {tt!r}")
                    g["hours"] = tt; changed[src] = True
                stations = [p for p in places if subs and norm(p) not in {norm(x) for x in subs}]
                if stations and [dname(d) for d in g["dests"]] != stations:
                    log.append(f"{a['name']}: runs to {[dname(d) for d in g['dests']]} -> {stations}")
                    g["dests"] = stations; changed[src] = True
                seen[aid] = now
                continue
            if a.get("traced"):
                parts, extra = blocks(lines, a["groups"])
                for z in extra:
                    notes.setdefault(aid, []).append(f"Translink now lists \"{z}\", which isn't on this map yet. Check Translink's page.")
                for g in a["groups"]:
                    blk = parts.get(g["name"])
                    pg = prev.get("groups", {}).get(g["name"], {})
                    if blk is None:
                        notes.setdefault(aid, []).append(f"{g['name']} is no longer listed on Translink's page; it may have changed or ended. Check Translink's page.")
                        now["groups"][g["name"]] = pg
                        continue
                    h, ks = hours_in(blk), keys_in(blk)
                    now["groups"][g["name"]] = {"hours": h or pg.get("hours"), "keys": [k["n"] for k in ks] if ks else pg.get("keys")}
                    if h is None and pg.get("hours"):
                        notes.setdefault(aid, []).append(f"The hours for {g['name']} couldn't be found on Translink's page any more; the hours shown may be out of date.")
                    elif h and not first and h != pg.get("hours"):
                        log.append(f"{a['name']} / {g['name']}: hours {g.get('hours')!r} -> {h!r}")
                        g["hours"] = h; changed[src] = True
                    if ks is None and pg.get("keys"):
                        notes.setdefault(aid, []).append(f"The key locations for {g['name']} couldn't be found on Translink's page any more; the list shown may be out of date.")
                    elif ks and not first and pg.get("keys") is not None:
                        names = [k["n"] for k in ks]
                        gone = [n for n in pg["keys"] if n not in names]
                        new = [k for k in ks if k["n"] not in pg["keys"]]
                        for n in gone:
                            best = max(g["dests"], key=lambda d: similar(dname(d), n), default=None)
                            if best is not None and similar(dname(best), n) >= 0.5:
                                g["dests"].remove(best); changed[src] = True
                                log.append(f"{a['name']} / {g['name']}: key location removed: {dname(best)} (Translink: {n})")
                        for k in new:
                            if not any(norm(dname(d)) == norm(k["n"]) for d in g["dests"]):
                                g["dests"].append(k if k.get("stops") else k["n"]); changed[src] = True
                                log.append(f"{a['name']} / {g['name']}: key location added: {k['n']}")
            else:
                # Gold Coast, Logan and other services drawn from map files: areas and key locations come from those
                # files; the hours come from the page and are shown on the card
                h = hours_in(lines)
                now["hours"] = h or prev.get("hours")
                if h is None and prev.get("hours"):
                    notes.setdefault(aid, []).append("The hours couldn't be found on Translink's page any more; the hours shown may be out of date.")
                elif h and h != a.get("hours"):
                    log.append(f"{a['name']}: hours {a.get('hours')!r} -> {h!r}")
                    a["hours"] = h; changed[src] = True
            seen[aid] = now
    state["notes"] = notes
    json.dump(state, open(STATEP, "w"), indent=1, ensure_ascii=False)
    if changed["cfg"]:
        json.dump(cfg, open(CFGP, "w"), indent=1, ensure_ascii=False)
    if changed["auto"]:
        json.dump(auto, open(AUTOP, "w"), indent=1, ensure_ascii=False)
    print("\n".join(log) or "on-demand hours and key locations: no changes on Translink's pages")
    if notes:
        with open(os.path.join(REPO, "zone_check.txt"), "a") as f:
            f.write("\n### On-demand hours and key locations\n\n" + "\n".join(f"- {aid}: {n}" for aid, ns in notes.items() for n in ns) +
                    "\n\nThese are shown as amber notes on the On demand cards until Translink's page reads cleanly again.\n")
        print("notes:", json.dumps(notes, indent=1))


if __name__ == "__main__":
    main()
