"""Bring the Michelin stars in data/seed/restaurants_full.csv up to date from Wikipedia's lists,
in place. Unlike build_full_list.py, which rebuilds the file, this keeps every existing row, its
slug and its website, so nothing found or reviewed since the first build is lost.

    uv run python scripts/update_michelin.py --cache <new dir> --fetch           # report only
    uv run python scripts/update_michelin.py --cache <dir> --fetch --apply

Use a new cache directory for each update: pages already in it aren't downloaded again.
Only the newest guide year on each page counts. For each restaurant on a page:
  - starred and known: this year's entry is added to `lists` (michelin:2027:1);
  - on the page without a star this year, but starred in our list: michelin:<year>:0, which the
    site reads as no stars;
  - starred and not known: a new row, with a website and coordinates from Wikidata or
    OpenStreetMap where they match;
  - not known, but close to the name of a restaurant in the same country and city: listed as
    similar and left out, since it's usually the same place renamed. Settle each in
    data/seed/michelin_aliases.csv (name, country, slug; slug empty = a different restaurant).
Prints names, slugs and counts.
"""

import argparse
import csv
import math
import re
import sys
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from build_full_list import (  # noqa: E402
    PAGE_COUNTRY, SUMMARY_PAGES, Http, city_center, clean_site, country_center, nominatim, norm_name,
    parse_wiki, slugify, wiki_page, wiki_titles, wikidata_restaurants)

ROOT = Path(__file__).resolve().parents[1]
FULL = ROOT / "data/seed/restaurants_full.csv"
ALIASES = ROOT / "data/seed/michelin_aliases.csv"
# parts of district names that many places share
NOT_PLACES = set("new old san santa saint the city town district road street north south east west central "
                 "centro area region les hotel restaurant".split())
# city pages that give only the district: Chaoyang alone is a city in Liaoning
DISTRICTS_OF = ("Beijing", "Shanghai")
STALE = 3  # a page whose newest guide is this many years behind the others adds no restaurants
PREFIX = "List of Michelin-starred restaurants in "


def places(location: str) -> set[str]:
    """Words of a city or district, for telling whether two locations overlap."""
    return {w for w in slugify(location).split("-") if len(w) >= 3} - NOT_PLACES


def newest(lists: str) -> tuple[int, int] | None:
    """(year, stars) of a row's most recent Michelin entry."""
    found = [(int(y), int(n)) for y, n in re.findall(r"michelin:(\d{4}):(\d)", lists)]
    return max(found) if found else None


def set_stars(lists: str, year: int, stars: int) -> str:
    """`lists` with this year's stars; an entry already there for the year is replaced."""
    keep = [x for x in lists.split(";") if x and not x.startswith(f"michelin:{year}:")]
    return ";".join([f"michelin:{year}:{stars}", *keep])


def current_rows(pages: list[dict]) -> list[dict]:
    """Every restaurant in the newest-year tables of the given {title, country, revid, html}
    pages, with `current` None where it holds no star this year."""
    out = []
    for p in pages:
        rows = parse_wiki(p["html"])
        latest = max((r["year"] for r in rows), default=0)
        seen = {}
        for r in rows:
            if r["year"] != latest or r["name"] == "Reference":
                continue
            r = {**r, "country": p["country"], "page": p["title"].removeprefix(PREFIX), "source": f"wikipedia:{p['title']}@{p['revid']}"}
            key = (norm_name(r["name"]), r["location"])
            if key not in seen or (r["current"] or 0) > (seen[key]["current"] or 0):
                seen[key] = r
        out += seen.values()
    return out


def match(r: dict, by_name: dict[str, list[dict]], twins: set[tuple[str, str]]) -> dict | None:
    """The existing row for a restaurant: same name and country, and the same place or, where the
    name is the page's only one, the same page (restaurants of one name in two cities are common)."""
    key = norm_name(r["name"])
    rows = [x for x in by_name.get(key, []) if x["country"] in ("", r["country"])
            or {x["country"], r["country"]} == {"HK", "MO"}]
    # a row may say New York where the page says Manhattan; the page's own title covers that
    near = [x for x in rows if places(x["city"]) & places(r["location"])] or [
        x for x in rows if places(x["city"]) & places(r["page"])]
    if len(near) == 1:
        return near[0]
    page = r["source"].split("@")[0]
    listed = [x for x in rows if page in {s.split("@")[0] for s in x["list_sources"].split(";")}]
    if not near and len(listed) == 1 and (r["country"], key) not in twins:
        return listed[0]
    if not near and len(rows) == 1 and not rows[0]["country"]:  # 50 Best rows have no country
        return rows[0]
    exact = [x for x in near or rows if slugify(x["city"]) == slugify(r["location"])]
    return exact[0] if len(exact) == 1 else None


def similar(r: dict, rows: list[dict]) -> dict | None:
    """An existing restaurant in the same country and place whose name is nearly this one."""
    name, best = norm_name(r["name"]), (0.0, None)
    for x in rows:
        if x["country"] != r["country"] or not places(x["city"]) & places(r["location"]):
            continue
        other = norm_name(x["name"])
        a, b = set(name.split("-")), set(other.split("-"))
        score = SequenceMatcher(None, name, other).ratio()
        if min(len(name), len(other)) >= 4 and (a <= b or b <= a):
            score = max(score, 0.9)
        best = max(best, (score, x), key=lambda s: s[0])
    return best[1] if best[0] >= 0.8 else None


def update(rows: list[dict], listed: list[dict], aliases: dict[tuple[str, str], str]) -> dict[str, list]:
    """Update `rows` in place and append new ones. Returns what happened, by kind."""
    by_name, by_slug = defaultdict(list), {x["slug"]: x for x in rows}
    for x in rows:
        by_name[norm_name(x["name"])].append(x)
    known = list(rows)
    names = defaultdict(set)
    for r in listed:
        names[(r["country"], norm_name(r["name"]))].add(r["location"])
    twins = {k for k, v in names.items() if len(v) > 1}
    newest_guide = max((r["year"] for r in listed), default=0)
    done: dict[str, list] = {k: [] for k in ("new", "up", "down", "lost", "kept", "similar", "stale")}
    starred: set[str] = set()

    def find(r):
        alias = aliases.get((r["name"], r["country"]))
        return by_slug[alias] if alias else match(r, by_name, twins)

    for r in (r for r in listed if r["current"]):
        x = find(r)
        if x is None and (r["name"], r["country"]) not in aliases and (near := similar(r, known)):
            done["similar"].append((r, near))
            starred.add(near["slug"])  # not a loss until settled
            continue
        if x is None and r["year"] <= newest_guide - STALE:
            done["stale"].append((r, None))
            continue
        if x is None:
            slug = base = slugify(r["name"])
            if slug in by_slug:
                slug = base = f"{base}-{slugify(r['location'])[:20].strip('-') or r['country'].lower()}"
            n = 2
            while slug in by_slug:
                slug, n = f"{base}-{n}", n + 1
            x = by_slug[slug] = {"slug": slug, "name": r["name"], "city": r["location"], "country": r["country"],
                                 "lat": "", "lon": "", "website": "", "publishes_menu": "", "lists": "",
                                 "list_sources": "", "website_source": "", "coord_precision": ""}
            rows.append(x)
            by_name[norm_name(r["name"])].append(x)
            kind = "new"
        else:
            old = newest(x["lists"])
            if x["slug"] in starred and old and old[0] == r["year"]:  # on two pages
                continue
            if old and old[0] > r["year"]:  # a page that lags the guide says nothing new
                starred.add(x["slug"])
                continue
            before = old[1] if old else 0
            kind = "up" if r["current"] > before else "down" if r["current"] < before else "kept"
        starred.add(x["slug"])
        x["lists"] = set_stars(x["lists"], r["year"], r["current"])
        page = r["source"].split("@")[0]
        x["list_sources"] = ";".join([r["source"], *(
            s for s in x["list_sources"].split(";") if s and s.split("@")[0] != page)])
        done[kind].append((r, x))

    for r in (r for r in listed if not r["current"]):
        x = find(r)
        old = newest(x["lists"]) if x else None
        if old and old[1] and old[0] <= r["year"] and x["slug"] not in starred:
            x["lists"] = set_stars(x["lists"], r["year"], 0)
            starred.add(x["slug"])
            done["lost"].append((r, x))
    return done


def locate(http: Http, rows: list[dict]) -> None:
    """Website and coordinates for new rows, the way build_full_list.py finds them. A row whose
    lookup fails stays without coordinates, and the next run tries it again."""
    try:
        wd = wikidata_restaurants(http)
    except httpx.HTTPError as e:  # one heavy query, which Wikidata often refuses
        print(f"Wikidata unavailable ({type(e).__name__}); OpenStreetMap only")
        wd = {}
    for x in rows:
        try:
            _locate(http, x, wd)
        except httpx.HTTPError as e:
            print(f"lookup failed, left for the next run: {x['slug']} ({type(e).__name__})")


def near_city(found: dict, center: tuple | None, km: float = 50) -> bool:
    if found.get("lat") is None or not center:
        return False
    dy = (found["lat"] - center[0]) * 111
    dx = (found["lon"] - center[1]) * 111 * math.cos(math.radians(center[0]))
    return math.hypot(dx, dy) <= km


def _locate(http: Http, x: dict, wd: dict) -> None:
    items = wd.get((norm_name(x["name"]), x["country"]), {})
    d = next(iter(items.values())) if len(items) == 1 else {}
    # Wikidata is asked by name alone: its only Racines in France is in Rennes, not Nice
    page = next((c for c in DISTRICTS_OF if f"{PREFIX}{c}@" in x["list_sources"]), None)
    # "Landes – Magescq" is a department and a town, "Manhattan – Midtown" a borough and a part
    towns = [page] if page else re.split(r"\s*[–—]\s*", x["city"])
    if d and not any(near_city(d, city_center(http, t, x["country"])) for t in towns if t):
        d = {}
    osm = nominatim(http, x["name"], x["city"], x["country"]) or {}
    for found, source in ((d, "wikidata-name"), (osm, "osm")):
        if not x["website"] and clean_site(found.get("website", "")):
            x["website"], x["website_source"] = clean_site(found["website"]), source
        if not x["lat"] and found.get("lat") is not None:
            x["lat"], x["lon"], x["coord_precision"] = round(found["lat"], 4), round(found["lon"], 4), "exact"
    for precision, hit in (("city", lambda: page and city_center(http, f"{x['city']}, {page}", x["country"])),
                           ("city", lambda: x["city"] and city_center(http, x["city"], x["country"])),
                           ("country", lambda: country_center(http, x["country"]))):
        if not x["lat"] and (c := hit()):
            x["lat"], x["lon"], x["coord_precision"] = round(c[0], 4), round(c[1], 4), precision


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cache", type=Path, required=True, help="directory for this update's downloaded pages")
    ap.add_argument("--fetch", action="store_true", help="download what isn't cached yet")
    ap.add_argument("--apply", action="store_true", help="write restaurants_full.csv")
    args = ap.parse_args()
    http = Http(args.cache, args.fetch)

    pages = []
    for title in wiki_titles(http):
        if title.startswith(SUMMARY_PAGES):
            continue
        country, page = PAGE_COUNTRY.get(title.removeprefix(PREFIX)), wiki_page(http, title)
        if not country or not page:
            print(f"skipped {title}: {'not cached' if country else 'add it to PAGE_COUNTRY'}")
            continue
        pages.append({**page, "country": country})

    with FULL.open(newline="") as f:
        reader = csv.DictReader(f)
        fields, rows = reader.fieldnames, list(reader)
    aliases = {}
    if ALIASES.exists():
        with ALIASES.open(newline="") as f:
            aliases = {(a["name"], a["country"]): a["slug"] for a in csv.DictReader(f)}
    done = update(rows, current_rows(pages), aliases)
    for kind in ("new", "up", "down", "lost"):
        for r, x in done[kind]:
            print(f"{kind}: {x['slug']} | {r['name']} | {r['location']} | {r['country']} {r['year']} {r['current'] or 0}")
    for r, x in done["similar"]:
        print(f"similar: {r['name']} | {r['location']} | {r['country']} ~ {x['slug']} | {x['name']} | {x['city']}")
    print({k: len(v) for k, v in done.items()})
    if args.apply:
        locate(http, [x for x in rows if not x["coord_precision"]])
        with FULL.open("w", newline="") as f:
            w = csv.DictWriter(f, fields)
            w.writeheader()
            w.writerows(rows)
        print(f"{len(rows)} restaurants -> {FULL.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
