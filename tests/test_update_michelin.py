import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from update_michelin import near_city, set_stars, update  # noqa: E402


def row(slug, name, city, country, lists, page="Italy"):
    return {"slug": slug, "name": name, "city": city, "country": country, "lists": lists,
            "list_sources": f"wikipedia:{page}@1" if page else "", "website": "https://x.example/"}


def listed(name, location, stars, year=2027, country="IT", page="Italy"):
    return {"name": name, "location": location, "current": stars, "year": year, "country": country,
            "page": page, "source": f"wikipedia:{page}@2"}


def test_set_stars_replaces_only_that_year():
    assert set_stars("michelin:2026:1;w50b:2025:8", 2027, 2) == "michelin:2027:2;michelin:2026:1;w50b:2025:8"
    assert set_stars("michelin:2027:1", 2027, 0) == "michelin:2027:0"


def test_stars_change_in_place_and_keep_the_website():
    rows = [row("uliassi", "Uliassi", "Senigallia", "IT", "michelin:2026:3"),
            row("casamatta", "Casamatta", "Manduria", "IT", "michelin:2026:1")]
    done = update(rows, [listed("Uliassi", "Senigallia", 2), listed("Casamatta", "Manduria", None)], {})
    assert [x["lists"] for x in rows] == ["michelin:2027:2;michelin:2026:3", "michelin:2027:0;michelin:2026:1"]
    assert rows[0]["website"] and rows[0]["list_sources"] == "wikipedia:Italy@2"
    assert (len(done["down"]), len(done["lost"]), len(done["new"])) == (1, 1, 0)


def test_same_name_in_another_city_is_another_restaurant():
    rows = [row("song", "Song", "Tianhe", "CN", "michelin:2026:1", "Guangzhou")]
    done = update(rows, [listed("Song", "Hangzhou", 1, 2026, "CN", "Hangzhou")], {})
    assert [x["slug"] for x in rows] == ["song", "song-hangzhou"] and len(done["new"]) == 1


def test_district_matches_a_row_that_names_the_city():
    rows = [row("jungsik", "Jungsik", "New York", "US", "michelin:2025:3", "")]
    done = update(rows, [listed("Jungsik", "Manhattan – Tribeca", 3, 2026, "US", "New York City")], {})
    assert len(rows) == 1 and len(done["kept"]) == 1


def test_a_near_name_is_left_for_review_until_aliased():
    rows = [row("gellius", "Gellius", "Oderzo", "IT", "michelin:2026:1")]
    r = [listed("Gellivs", "Oderzo", 1)]
    assert len(update(rows, r, {})["similar"]) == 1 and rows[0]["lists"] == "michelin:2026:1"
    update(rows, r, {("Gellivs", "IT"): "gellius"})
    assert len(rows) == 1 and rows[0]["lists"].startswith("michelin:2027:1")


def test_old_pages_neither_add_nor_overwrite():
    rows = [row("kadowaki", "Kadowaki", "Tokyo", "JP", "michelin:2026:3", "Hokkaido")]
    page = {"year": 2017, "country": "JP", "page": "Hokkaido"}
    done = update(rows, [listed("Kadowaki", "Tokyo", 1, **page), listed("Hassun", "Obihiro", 1, **page),
                         listed("Akoya", "Turin", 1)], {})
    assert rows[0]["lists"] == "michelin:2026:3"
    assert [x["slug"] for _, x in done["new"]] == ["akoya"] and len(done["stale"]) == 1


def test_a_wikidata_match_in_another_city_is_refused():
    rennes, nice = (48.11, -1.68), (43.70, 7.27)
    assert not near_city({"lat": rennes[0], "lon": rennes[1]}, nice)
    assert near_city({"lat": 43.72, "lon": 7.30}, nice)
    assert not near_city({"lat": 43.72, "lon": 7.30}, None)
