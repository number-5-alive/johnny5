"""Butterfly-only shelf branches (task 035). Both are UNVERIFIED sources and both are off by default.

  LAYA_MAPS_SHELF=1             maps shelf (OpenStreetMap data via the local shelf API) for owned geography kinds
  LAYA_CODE_SHELF_BUTTERFLY=1   code shelf, the task 031b mechanism ported into butterfly's single draft

Flags and the shelf base URL (LAYA_SHELF_API_URL, default code_shelf.SHELF_URL) are read on every request.
Neither shelf is certified or gate-approved; the maps gate (008) has not been run and the code shelf's 030b verdict
(DO NOT WIRE) stands under the commissioner's override. Any shelf error, timeout or empty result returns None so the
caller continues on the normal butterfly path; the reason is recorded in the log entry. A shelf never fails a request.
"""

import concurrent.futures
import json
import math
import os
import time

import httpx

from . import code_shelf, ollama

TIMEOUT = 10.0  # seconds, wall clock, per shelf call
MAPS_SOURCE = "the maps shelf, OpenStreetMap data via the local shelf API"
EARTH_RADIUS_KM = 6371.0088
_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="butterfly-shelf")


def shelf_url() -> str:
    return (os.environ.get("LAYA_SHELF_API_URL") or code_shelf.SHELF_URL).rstrip("/")


def maps_enabled() -> bool:
    return os.environ.get("LAYA_MAPS_SHELF") == "1"


def code_enabled() -> bool:
    return os.environ.get("LAYA_CODE_SHELF_BUTTERFLY") == "1"


class ShelfFallback(Exception):
    def __init__(self, reason: str, error: str):
        super().__init__(f"{reason}: {error}")
        self.reason, self.error = reason, error


def _fetch(path: str, params: dict) -> dict:
    r = httpx.get(f"{shelf_url()}{path}", params=params, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def _call(path: str, params: dict) -> dict:
    """One attempt, hard wall-clock limit of TIMEOUT seconds, no retries."""
    fut = _pool.submit(_fetch, path, params)
    try:
        return fut.result(timeout=TIMEOUT)
    except concurrent.futures.TimeoutError:
        raise ShelfFallback("timeout", f"no shelf response within {TIMEOUT:g} s from {path}") from None
    except httpx.TimeoutException as e:
        raise ShelfFallback("timeout", f"{type(e).__name__}: {e}") from None
    except httpx.HTTPStatusError as e:
        reason = "empty" if e.response.status_code in (404, 422) else "shelf_error"
        raise ShelfFallback(reason, f"HTTP {e.response.status_code} from {path}") from None
    except Exception as e:
        raise ShelfFallback("shelf_error", f"{type(e).__name__}: {e}") from None


# --- maps: classify --------------------------------------------------------------------------------------------

MAPS_KINDS = ["containment", "geocode", "reverse", "straight_line", "road", "distance", "direction", "names",
              "not_owned", "other"]

MAPS_PROMPT = """Classify a user's question for a map lookup service. Reply with JSON only.

kind, choose one:
- "containment": which county, state or country a named place is in (not county seats, capitals or borders).
- "geocode": the coordinates or location of a named place or address.
- "reverse": what place is at given latitude/longitude coordinates.
- "straight_line": straight-line / as-the-crow-flies distance between two places.
- "road": driving or road distance, or driving time, between two places.
- "distance": distance between two places without saying road or straight-line.
- "direction": compass direction between two places, or which of two places is farther north/south/east/west.
- "names": what OpenStreetMap calls a specific named place or feature (its recorded name and type).
- "not_owned": anything needing live or non-map facts, even in part: traffic, road closures or conditions, weather, business hours, open now, phone numbers, prices, schedules, ferries or transit times, population, history, events.
- "other": everything else (county seats, capitals, borders, neighbours, largest/highest, area, elevation, renamed places, non-geography questions).

places: the places named, in this order: for direction questions the reference place first and the place being located second; for distances the start first. Each has "name" (the place name only), "state" (US state if the question states one, else ""), "country" (country if the question states or clearly implies one, else "").
lat, lon: coordinates given in the question (reverse only), else null.

Question: {question}"""

MAPS_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": MAPS_KINDS},
        "places": {"type": "array", "maxItems": 2, "items": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "state": {"type": "string"}, "country": {"type": "string"}},
            "required": ["name", "state", "country"]}},
        "lat": {"type": ["number", "null"]},
        "lon": {"type": ["number", "null"]},
    },
    "required": ["kind", "places", "lat", "lon"],
}

US_NAMES = {"", "us", "usa", "u.s.", "u.s.a.", "united states", "united states of america", "america"}
TWO_PLACE = {"straight_line", "road", "distance", "direction"}


def classify_maps(question: str) -> dict:
    r = ollama.chat([{"role": "user", "content": MAPS_PROMPT.format(question=question)}], think=False,
                    options={"temperature": 0.0, "num_predict": 300}, format=MAPS_SCHEMA)
    c = json.loads(r.content)
    if c.get("kind") not in MAPS_KINDS:
        raise ValueError(f"unexpected kind {c.get('kind')!r}")
    return c


def _in_us_box(lat: float, lon: float) -> bool:
    """Rough coverage box of the US-only extract (lower 48, Alaska, Hawaii, Puerto Rico)."""
    return (17.5 <= lat <= 72.0) and (-180.0 <= lon <= -64.0)


# --- maps: lookups ---------------------------------------------------------------------------------------------

PLACE_RANK = {"place=city": 0, "place=town": 1, "place=village": 2}


def _county(r: dict) -> str | None:
    c = r.get("county")
    if not c:
        return None
    suffixes = ("county", "parish", "borough", "census area", "planning region", "municipality", "city")
    if c.lower().endswith(suffixes):
        return c
    return f"{c} Parish" if r.get("state_code") == "LA" else f"{c} County"  # task 046: all 64 LA county-equivalents are parishes


def _where(r: dict) -> str:
    return ", ".join(x for x in (r.get("name"), _county(r), r.get("state"), r.get("country")) if x)


def _readings(place: dict) -> tuple[list[dict], list[dict]]:
    """Geocode one place. Returns (readings, others): readings are the distinct same-name populated places in
    different states (one if the question named a state or only one exists); others are smaller same-name places
    that are named but not expanded, so no reading is hidden."""
    params = {"q": place["name"], "limit": 10}
    if place.get("state"):
        params["state"] = place["state"]
    results = _call("/geocode", params).get("results") or []
    if not results:
        raise ShelfFallback("empty", f"no geocoder result for {place['name']!r}")
    results = [r for r in results if (r.get("country_code") or "US").upper() == "US"]
    if not results:
        raise ShelfFallback("empty", f"no US result for {place['name']!r}")
    name = place["name"].strip().lower()
    same = [r for r in results if (r.get("name") or "").lower() == name and r.get("osm_tag") in PLACE_RANK]
    if place.get("state") or not same:
        return [same[0] if same else results[0]], []
    seen, distinct = set(), []
    for r in sorted(same, key=lambda r: PLACE_RANK[r["osm_tag"]]):  # stable: keeps the geocoder's order inside a rank
        if r.get("state_code") not in seen:
            seen.add(r.get("state_code"))
            distinct.append(r)
    best = PLACE_RANK[distinct[0]["osm_tag"]]
    major = [r for r in distinct if PLACE_RANK[r["osm_tag"]] == best] or distinct[:1]
    others = [r for r in distinct if r not in major]
    home = (os.environ.get("LAYA_MAPS_HOME_STATE") or "").upper()
    if home:  # a home-region hint may order the readings; it never removes one
        major.sort(key=lambda r: (r.get("state_code") or "").upper() != home)
    return major, others


def _label(r: dict) -> str:
    return ", ".join(x for x in (r.get("name"), r.get("state")) if x)


def _others_line(name: str, others: list[dict]) -> str:
    if not others:
        return ""
    states = ", ".join(sorted({o.get("state_code") or "?" for o in others}))
    return f"\n\nSmaller places named {name} also appear in the shelf's results ({states}); say which one you mean."


def haversine_km(a: dict, b: dict) -> float:
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dp, dl = p2 - p1, math.radians(b["lon"] - a["lon"])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


def bearing_deg(a: dict, b: dict) -> float:
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dl = math.radians(b["lon"] - a["lon"])
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


COMPASS = ["north", "north-northeast", "northeast", "east-northeast", "east", "east-southeast", "southeast",
           "south-southeast", "south", "south-southwest", "southwest", "west-southwest", "west", "west-northwest",
           "northwest", "north-northwest"]


def _km_mi(km: float) -> str:
    return f"{km:,.1f} km ({km / 1.609344:,.1f} mi)"


def _pair_text(kind: str, a: dict, b: dict) -> str:
    la, lb = _label(a), _label(b)
    lines = []
    if kind in ("straight_line", "distance"):
        lines.append(f"Straight-line distance (great-circle, not by road) from {la} to {lb}: "
                     f"{_km_mi(haversine_km(a, b))}.")
    if kind in ("road", "distance"):
        rt = _call("/route", {"from": f"{a['lat']},{a['lon']}", "to": f"{b['lat']},{b['lon']}", "profile": "car"})
        if rt.get("distance_km") is None:
            raise ShelfFallback("empty", "route returned no distance")
        dur = rt.get("duration") or ""
        lines.append(f"Road distance by car from {la} to {lb}: {_km_mi(float(rt['distance_km']))}, "
                     f"mainly via {rt.get('corridor_summary') or 'the road network'}.")
        lines.append(f"Driving time: about {rt.get('duration_minutes')} minutes ({dur}), computed from the road "
                     f"network's typical speeds; no live traffic.")
    if kind == "direction":
        brg = bearing_deg(a, b)
        ns = "north" if b["lat"] > a["lat"] else "south"
        ew = "east" if b["lon"] > a["lon"] else "west"
        lines.append(f"From {la}, {lb} lies to the {COMPASS[int((brg + 11.25) // 22.5) % 16]} "
                     f"(initial bearing {brg:.0f}°).")
        lines.append(f"{lb} is {ns} of {la} (latitude {b['lat']:.2f} vs {a['lat']:.2f}) and {ew} of it "
                     f"(longitude {b['lon']:.2f} vs {a['lon']:.2f}).")
    return "\n".join(lines)


def _point_line(r: dict) -> str:
    return f"{_where(r)}: {r['lat']:.4f}, {r['lon']:.4f} (OpenStreetMap {r.get('osm_tag')})"


def maps_compose(question: str, c: dict) -> tuple[str, dict]:
    """Shelf lookups and a fixed-form answer for an owned kind. Raises ShelfFallback."""
    kind, places = c["kind"], c.get("places") or []
    meta = {"kind": kind, "places": places}
    for p in places:
        if (p.get("country") or "").strip().lower() not in US_NAMES:
            raise ShelfFallback("outside_coverage", f"{p['name']!r} is outside the US-only extract")

    if kind == "reverse":
        lat, lon = c.get("lat"), c.get("lon")
        if lat is None or lon is None:
            raise ShelfFallback("not_parsed", "no coordinates in the question")
        if not _in_us_box(lat, lon):
            raise ShelfFallback("outside_coverage", f"{lat},{lon} is outside the US-only extract")
        d = _call("/reverse", {"lat": lat, "lon": lon})
        area = d.get("area") or {}
        if not (area.get("locality") or area.get("nearest_locality") or area.get("state")):
            raise ShelfFallback("empty", "reverse geocode returned no area")
        town = area.get("locality") or area.get("nearest_locality")
        near = area.get("nearest_locality")
        county = _county({"county": area.get("county"), "state_code": area.get("state_code")})
        text = f"{lat}, {lon} is in {', '.join(x for x in (town, county, area.get('state')) if x)}."
        if near and near != town:
            text += f" The nearest named locality is {near} (about {area.get('nearest_locality_distance_m')} m away)."
        meta["reverse"] = area
        return text, meta

    need = 2 if kind in TWO_PLACE else 1
    if len(places) < need:
        raise ShelfFallback("not_parsed", f"{kind} needs {need} place(s), got {len(places)}")
    looked = [_readings(p) for p in places[:need]]
    meta["readings"] = [[_where(r) for r in major] for major, _ in looked]

    if need == 1:
        (major, others), name = looked[0], places[0]["name"]
        intro = "" if len(major) == 1 else f"\"{name}\" has {len(major)} major readings; each is given below.\n\n"
        lines = []
        for r in major:
            if kind == "containment":
                lines.append(f"- {r.get('name')} ({r.get('osm_tag')}) is in " +
                             ", ".join(x for x in (_county(r), r.get("state"), r.get("country")) if x) + ".")
            elif kind == "geocode":
                lines.append(f"- {_point_line(r)}")
            else:  # names
                lines.append(f"- OpenStreetMap records the name \"{r.get('name')}\" ({r.get('osm_tag')}) "
                             f"in {', '.join(x for x in (_county(r), r.get('state')) if x)}. "
                             f"Former or alternative names are not covered by the maps shelf.")
        return intro + "\n".join(lines) + _others_line(name, others), meta

    (ma, oa), (mb, ob) = looked
    note = ""
    for (major, others), p in zip(looked, places):
        if len(major) > 1 or others:
            alts = "; ".join(_label(r) for r in major[1:] + others)
            note += f"\n\n\"{p['name']}\" has more than one reading. This answer uses {_label(major[0])}. " \
                    f"Other readings: {alts}. Say which one you mean if that is not it."
    return _pair_text(kind, ma[0], mb[0]) + note, meta


def maps_answer(question: str, say, entry: dict) -> str | None:
    """Butterfly over the maps shelf. Returns None to continue on the normal butterfly path."""
    t = time.monotonic()
    try:
        c = classify_maps(question)
    except Exception as e:
        entry["maps_shelf_fallback"] = {"reason": "classify_error", "error": f"{type(e).__name__}: {e}"}
        return None
    entry["maps_shelf_kind"] = c["kind"]
    if c["kind"] in ("not_owned", "other"):
        return None
    say("Geography question: asking the maps shelf (unverified source)")
    try:
        text, meta = maps_compose(question, c)
    except ShelfFallback as e:
        entry["maps_shelf_fallback"] = {"reason": e.reason, "error": e.error, "kind": c["kind"]}
        say("Maps shelf unavailable for this question: using the usual path")
        return None
    except Exception as e:  # never let the shelf fail the request
        entry["maps_shelf_fallback"] = {"reason": "shelf_error", "error": f"{type(e).__name__}: {e}",
                                        "kind": c["kind"]}
        say("Maps shelf unavailable for this question: using the usual path")
        return None
    meta["shelf_seconds"] = round(time.monotonic() - t, 2)
    meta["shelf_url"] = shelf_url()
    entry.update(route="maps", maps_shelf="unverified", maps_shelf_meta=meta, decision="fast")
    return (text + f"\n\nSource: {MAPS_SOURCE} (geocoder snapshot 2026-10-10, road network extract 2026-10-15). "
            "Unverified source: the maps shelf has not been through its gate.")


# --- code: the 031b mechanism in butterfly's single draft ----------------------------------------------------------


def _code_search(question: str) -> list[dict]:
    """Shelf top 15 from LAYA_SHELF_API_URL (read now), shrunk query, one attempt, TIMEOUT wall clock."""
    try:
        data = _call("/code/search", {"q": code_shelf._query_terms(question), "source": "all",
                                      "limit": code_shelf.SHELF_K})
    except ShelfFallback as e:
        raise code_shelf.CodeShelfFallback(e.reason, e.error) from None
    results = data.get("results") or []
    if not results:
        raise code_shelf.CodeShelfFallback("empty", "shelf returned no passages")
    return results[:code_shelf.SHELF_K]


def code_select(question: str, question_kind: str) -> tuple[list[dict], dict]:
    """Shelf top 15 -> librarian top 3 -> precedence order (code_shelf.select, with this module's search)."""
    t = time.monotonic()
    results = _code_search(question)
    shelf_seconds = round(time.monotonic() - t, 2)
    try:
        idx, lib = code_shelf.librarian(question, results)
    except Exception as e:
        raise code_shelf.CodeShelfFallback("librarian_error", f"{type(e).__name__}: {e}") from None
    if not idx:
        raise code_shelf.CodeShelfFallback("librarian_error", f"no usable picks in {lib['raw']!r}")
    chosen = code_shelf.precedence([results[i] for i in idx], question_kind)
    meta = {"kind": question_kind, "shelf_seconds": shelf_seconds, "shelf_url": shelf_url(), "librarian": lib,
            "query": code_shelf._query_terms(question),
            "top15": [{"doc": p.get("doc"), "source": p.get("source"), "bm25": p.get("bm25")} for p in results],
            "librarian_picks": [results[i].get("doc") for i in idx],
            "used": [{"doc": p.get("doc"), "source": p.get("source"), "kind": code_shelf.kind_of(p)} for p in chosen]}
    return chosen, meta


def code_passages(question: str, say, entry: dict) -> list[dict] | None:
    """Returns the passages for butterfly's single draft, or None to continue on the normal butterfly path."""
    try:
        kind = code_shelf.classify(question)
    except Exception as e:
        entry["code_shelf_fallback"] = {"reason": "classify_error", "error": f"{type(e).__name__}: {e}"}
        return None
    if kind == "none":
        return None
    say("Programming question: searching the code shelf (unverified source)")
    try:
        passages, meta = code_select(question, kind)
    except code_shelf.CodeShelfFallback as e:
        entry["code_shelf_fallback"] = {"reason": e.reason, "error": e.error, "kind": kind}
        say("Code shelf unavailable: using the usual path")
        return None
    except Exception as e:  # never let the shelf fail the request
        entry["code_shelf_fallback"] = {"reason": "shelf_error", "error": f"{type(e).__name__}: {e}", "kind": kind}
        say("Code shelf unavailable: using the usual path")
        return None
    entry.update(route="code", code_shelf="unverified", code_shelf_meta=meta)
    say(f"Using {len(passages)} code-shelf passages chosen by the librarian from the shelf's top {len(meta['top15'])}")
    return passages
