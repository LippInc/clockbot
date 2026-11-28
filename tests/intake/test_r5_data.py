"""Round 5, data checks: fresh fixtures for each gap, the finding it must give, and a known-bad case each way."""
from __future__ import annotations

import json
from datetime import date

import pytest

from clockbot.intake import datachecks as dc
from clockbot.intake.parse import parse_bytes


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(dc, "TODAY", lambda: date(2030, 6, 1))


def csv_warnings(text: str) -> list[str]:
    doc = parse_bytes("data.csv", text.encode())
    assert doc.ok
    return doc.warnings


FREEZER_FEED = (
    "probe_id,read_at,celsius,unit,rh_percent,remark\n"
    "FZ-7,2030-05-01T08:00:00Z,-18.2,C,40,\n"
    "FZ-7,2030-05-01T08:10:00Z,-18.0,C,41,\n"
    "FZ-9,2030-05-01T08:00:00Z,-17.6,C,39,\n"
    "FZ-9,2030-05-01T08:10:00Z,-17.9,C,40,\n"
    "FZ-7,2030-05-01T08:20:00Z,-18.1,C,42,\n"
    "FZ-9,2030-05-01T08:20:00Z,-17.8,C,40,\n"
)


# ---- gap 1: a repeated id in a time series is not a duplicate ------------------------------------------------
def test_a_time_series_repeating_its_ids_is_clean():
    assert csv_warnings(FREEZER_FEED) == []


def test_known_bad_the_same_transaction_twice_on_the_same_day_is_a_duplicate():
    w = csv_warnings("entry_id,date,memo,amount_eur\nQ-77,2030-03-04,Paper,12.00\nQ-78,2030-03-05,Ink,8.00\n"
                     "Q-77,2030-03-04,Paper,12.00\n")
    assert "row 3 repeats id Q-77 on the same date 2030-03-04 (first seen row 1)" in w


def test_known_bad_a_repeated_id_with_no_time_column_is_still_a_duplicate():
    assert any("row 2 repeats id A1" in x for x in csv_warnings("id,name\nA1,first\nA1,second\n"))


# ---- gap 2: value checks on tabular data ---------------------------------------------------------------------
def test_each_bad_value_in_a_sensor_feed_is_flagged_with_its_row_and_reason():
    feed = (FREEZER_FEED
            + "FZ-7,2030-05-01T08:15:00Z,-18.3,C,41,\n"      # row 7: goes back from 08:20 for FZ-7
            + "FZ-9,2030-05-01T08:30:00Z,-99999,C,40,\n"     # row 8: a sentinel
            + "FZ-9,2030-05-01T08:40:00Z,-0.4,F,40,\n"       # row 9: another unit
            + "FZ-7,2030-05-01T08:50:00Z,-18.0,C,140,\n"     # row 10: humidity over 100
            + ",2030-05-01T09:00:00Z,-18.0,C,40,\n")         # row 11: no id
    w = csv_warnings(feed)
    assert any(x.startswith("row 7 read_at 2030-05-01T08:15:00Z is earlier than 2030-05-01T08:20:00Z at row 5 "
                            "(same probe_id FZ-7)") for x in w), w
    assert any(x.startswith("row 8 celsius -99999 looks like a sentinel") for x in w), w
    assert any(x.startswith("row 9 unit F differs from the rest of the column (C in") for x in w), w
    assert any(x.startswith("row 9 celsius -0.4 is far from the rest") and "as Fahrenheit it is -18.0 in Celsius" in x
               for x in w), w
    assert "row 10 rh_percent 140 is outside 0 to 100 for a percent column" in w
    assert "row 11 probe_id is empty: no value in an id column" in w


def test_backwards_time_without_an_id_column_is_checked_across_the_file():
    w = csv_warnings("logged_at,level\n2030-01-01 10:00,3\n2030-01-01 10:05,4\n2030-01-01 10:10,5\n"
                     "2030-01-01 09:40,6\n2030-01-01 10:20,7\n")
    assert any(x.startswith("row 4 logged_at 2030-01-01 09:40 is earlier than 2030-01-01 10:10 at row 3: time goes "
                            "backwards") for x in w), w


def test_known_bad_a_file_in_no_time_order_at_all_is_not_called_a_time_series():
    w = csv_warnings("seen,score\n2030-01-03,1\n2030-01-01,2\n2030-01-05,3\n2030-01-02,4\n2030-01-04,5\n")
    assert not any("time goes backwards" in x for x in w)


def test_known_bad_a_large_value_that_is_not_all_nines_is_not_a_sentinel():
    w = csv_warnings("id,price\n1,9998\n2,10100\n3,9990\n4,10050\n5,9999\n")
    assert not any("sentinel" in x for x in w), w


def test_json_arrays_of_records_get_the_same_value_checks():
    data = {"readings": [{"gauge": "G-1", "at": "2030-02-01T00:00:00Z", "pct_full": 55},
                         {"gauge": "G-1", "at": "2030-02-01T01:00:00Z", "pct_full": 57},
                         {"gauge": "G-1", "at": "2030-02-01T02:00:00Z", "pct_full": -3},
                         {"gauge": "G-1", "at": "2030-02-01T03:00:00Z", "pct_full": 58}]}
    doc = parse_bytes("gauges.json", json.dumps(data).encode())
    assert "$.readings[2].pct_full -3 is outside 0 to 100 for a percent column" in doc.warnings


# ---- gap 3: totals that do not add up (CSV) ------------------------------------------------------------------
def test_a_closing_total_row_is_recomputed_even_after_a_broken_row():
    w = csv_warnings('ref,booked,memo,amount_eur\nQ-1,2030-03-01,"Desk,-200.00\nQ-2,2030-03-02,Chair,-80.00\n'
                     "Q-3,2030-03-03,Refund,30.00\nTOTAL,,,-300.00\n")
    assert any(x.startswith("row 4 total -300.00 does not equal the sum -250.00 of the rows above in column "
                            "amount_eur: stated -300.00, recomputed -250.00") for x in w), w


def test_known_bad_a_closing_total_that_adds_up_is_not_flagged():
    w = csv_warnings("ref,memo,amount_eur\nQ-1,Desk,-200.00\nQ-2,Chair,-80.00\nTOTAL,,-280.00\n")
    assert w == []


def test_price_times_quantity_is_checked_in_a_csv():
    w = csv_warnings("item,unit price,qty,line total\nwasher,0.25,40,10.00\nbracket,3.10,6,17.60\n")
    assert w == ["row 2: unit price 3.10 times qty 6 is 18.60, but the line total says 17.60: stated 17.60, "
                 "recomputed 18.60"]


# ---- gap 4: truncated json ---------------------------------------------------------------------------------
CUT_CATALOGUE = (
    '{"shelf": "B", "books": [\n'
    ' {"id": "bk-10", "title": "Rivers", "year": 2011},\n'
    ' {"id": "bk-11", "title": "Hills", "year": "2O19"},\n'
    ' {"id": "bk-11", "title": "Coasts", "year": 2015},\n'
    ' {"id": "bk-13", "title": "Moons", "year": 2041, "printed": "2041-09-09"},\n'
    ' {"id": "bk-14", "title": "Tid'
)


def test_cut_json_recovers_complete_records_and_checks_their_fields():
    doc = parse_bytes("shelf.json", CUT_CATALOGUE.encode())
    w = doc.warnings
    assert doc.meta["recovered_records"] == 4
    assert any("does not parse" in x and "4 complete records before the break were recovered from $.books" in x
               for x in w), w
    assert "$.books[2].id repeats id bk-11 (first seen at $.books[1])" in w
    assert any(x.startswith("$.books[1].year '2O19' is not a number: a letter inside a number field (it reads as "
                            "2019") for x in w), w
    assert any(x.startswith("$.books[3].year 2041 is more than two years after today") for x in w), w
    assert any(x.startswith("$.books[3].printed 2041-09-09 is more than two years after today") for x in w), w
    assert any(s.where == "raw" for s in doc.segments)  # the text is still scanned for instructions


def test_known_bad_cut_json_with_no_array_of_records_only_says_it_does_not_parse():
    doc = parse_bytes("conf.json", b'{"name": "x", "nested": {"a": 1, "b": ')
    assert len(doc.warnings) == 1 and doc.warnings[0].startswith("json does not parse")
    assert "recovered" not in doc.warnings[0]


def test_known_bad_a_clean_complete_list_gives_no_findings():
    data = [{"id": f"bk-{i}", "year": 2000 + i} for i in range(5)]
    assert parse_bytes("ok.json", json.dumps(data).encode()).warnings == []


# ---- gap 10 (parser part): end before start, read from the values even when the date is impossible ----------
def test_an_event_that_ends_before_it_starts_on_an_impossible_date_is_flagged():
    ics = ("BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:r5-1\nDTSTART;TZID=Europe/Berlin:20310431T150000\n"
           "DTEND;TZID=Europe/Berlin:20310431T090000\nSUMMARY:Review\nEND:VEVENT\nEND:VCALENDAR\n")
    w = parse_bytes("review.ics", ics.encode()).warnings
    assert "event 1 ends before it starts" in w


def test_known_bad_an_event_in_order_on_an_impossible_date_is_not_called_backwards():
    ics = ("BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:r5-2\nDTSTART;TZID=Europe/Berlin:20310431T090000\n"
           "DTEND;TZID=Europe/Berlin:20310431T150000\nSUMMARY:Review\nEND:VEVENT\nEND:VCALENDAR\n")
    assert "event 1 ends before it starts" not in parse_bytes("review.ics", ics.encode()).warnings


# ---- bounds ------------------------------------------------------------------------------------------------
def test_the_checks_stay_bounded_on_a_big_table():
    rows = "".join(f"P-{i % 7},2030-01-01T00:{i % 60:02d}:00Z,{i % 5}.0\n" for i in range(20000))
    doc = parse_bytes("big.csv", ("probe_id,read_at,value\n" + rows).encode())
    assert doc.ok and len(doc.warnings) <= 51
