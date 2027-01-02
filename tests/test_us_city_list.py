"""
cities/selected_cities.txt is the record of ONE unseeded draw, so a deleted
line cannot be regenerated. Commit 95c081f dropped the first 122 of its 1,008
lines and nothing failed for almost two years; these tests pin the whole list.
"""

from collections import Counter
from pathlib import Path

CITY_LIST = Path(__file__).resolve().parents[1] / "cities" / "selected_cities.txt"

# Four states have fewer than the 22 places the selection needs.
SKIPPED_STATES = {"Hawaii", "Nevada", "New Hampshire", "Rhode Island"}
# The capital lookup missed in these four, so they hold 21 cities rather than 22.
STATES_WITH_21 = {"Alaska", "Idaho", "Indiana", "Tennessee"}
ALL_STATES = {
    state.strip()
    for state in """Alabama,Alaska,Arizona,Arkansas,California,Colorado,Connecticut,Delaware,Florida,Georgia,
    Hawaii,Idaho,Illinois,Indiana,Iowa,Kansas,Kentucky,Louisiana,Maine,Maryland,Massachusetts,
    Michigan,Minnesota,Mississippi,Missouri,Montana,Nebraska,Nevada,New Hampshire,New Jersey,
    New Mexico,New York,North Carolina,North Dakota,Ohio,Oklahoma,Oregon,Pennsylvania,Rhode Island,
    South Carolina,South Dakota,Tennessee,Texas,Utah,Vermont,Virginia,Washington,West Virginia,
    Wisconsin,Wyoming""".split(",")
}


def _drawn_cities():
    """Every drawn city, the commented-out one (Anchorage) included."""
    return [line.removeprefix("# ") for line in CITY_LIST.read_text(encoding="utf-8").splitlines()]


def test_the_list_holds_the_whole_draw_once():
    cities = _drawn_cities()
    assert len(cities) == 1008
    assert [city for city, n in Counter(cities).items() if n > 1] == []


def test_every_sampled_state_keeps_its_full_quota():
    assert len(ALL_STATES) == 50
    per_state = Counter(city.rsplit(", ", 1)[1] for city in _drawn_cities())
    assert per_state == {
        state: 21 if state in STATES_WITH_21 else 22 for state in ALL_STATES - SKIPPED_STATES
    }
