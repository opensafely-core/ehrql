import random
from collections import defaultdict
from datetime import date, timedelta
from unittest import mock

import pytest

from ehrql import months, years
from ehrql.measures import INTERVAL, Measures, get_measure_queries, get_measure_results
from ehrql.measures.calculate import MeasuresTimeout
from ehrql.tables import EventFrame, PatientFrame, Series, table


@table
class patients(PatientFrame):
    sex = Series(str)


@table
class addresses(EventFrame):
    date = Series(date)
    region = Series(str)


@table
class events(EventFrame):
    date = Series(date)
    code = Series(str)
    value = Series(int)


def test_get_measure_results(engine):
    events_in_interval = events.where(events.date.is_during(INTERVAL))
    event_count = events_in_interval.count_for_patient()
    foo_event_count = events_in_interval.where(events.code == "foo").count_for_patient()
    had_event = events_in_interval.exists_for_patient()
    event_value = events_in_interval.value.sum_for_patient()
    region = addresses.sort_by(addresses.date).last_for_patient().region

    intervals = years(3).starting_on("2020-01-01")
    measures = Measures()

    measures.define_measure(
        "foo_events_by_sex",
        numerator=foo_event_count,
        denominator=event_count,
        group_by={"sex": patients.sex},
        intervals=intervals,
    )
    measures.define_measure(
        "foo_events_by_region",
        numerator=foo_event_count,
        denominator=event_count,
        group_by={"region": region},
        intervals=intervals,
    )
    measures.define_measure(
        "had_event_by_sex",
        numerator=had_event,
        denominator=patients.exists_for_patient(),
        group_by={"sex": patients.sex},
        intervals=intervals,
    )
    measures.define_measure(
        "event_value_by_region",
        numerator=event_value,
        denominator=patients.exists_for_patient(),
        group_by={"region": region},
        intervals=intervals,
    )
    measures.define_measure(
        "had_event_by_sex_and_region",
        numerator=had_event,
        denominator=patients.exists_for_patient(),
        group_by={
            "sex": patients.sex,
            "region": region,
        },
        intervals=intervals,
    )
    measures.define_measure(
        "foo_events",
        numerator=foo_event_count,
        denominator=event_count,
        intervals=intervals,
    )

    patient_data, address_data, event_data = generate_data(intervals)
    engine.populate(
        {patients: patient_data, addresses: address_data, events: event_data}
    )

    results = get_measure_results(engine.query_engine(), measures)
    results = list(results)
    # Verify that we don't get any duplicate rows in the results
    assert len(results) == len(set(results))

    expected = calculate_measure_results(
        intervals, patient_data, address_data, event_data
    )
    expected = list(expected)
    # We don't care about the order of the results
    assert set(results) == set(expected)


def test_get_measures_interval_dependent_denominator(engine):
    # Test results when an interval denominator is dependent on the specific interval
    # (i.e. values in other intervals affect the inclusion in this interval population)
    # i.e. the union of all measure denominators will exclude some patients
    intervals = years(2).starting_on("2020-01-01")
    measures = Measures()

    is_female = patients.sex == "female"
    had_event_in_interval = events.where(
        events.date.is_during(INTERVAL)
    ).exists_for_patient()
    had_event_outside_interval = events.where(
        events.date.is_before(INTERVAL.start_date)
        | events.date.is_after(INTERVAL.end_date)
    ).exists_for_patient()
    measures.define_measure(
        "female_by_events_outside_interval_only",
        numerator=is_female,
        denominator=had_event_outside_interval & ~(had_event_in_interval),
        intervals=intervals,
    )

    patient_data = [
        {"patient_id": 1, "sex": "male"},
        {"patient_id": 2, "sex": "female"},
        {"patient_id": 3, "sex": "male"},
        {"patient_id": 4, "sex": "female"},
    ]
    event_data = [
        # Interval 1 includes only patient 2 (female) in the population (has an event in interval 2 only)
        # Interval 2 includes only patient 1 (male) in the population (has an event in interval 1 only)
        {"patient_id": 1, "code": "abc", "date": date(2020, 2, 1)},
        {"patient_id": 2, "code": "abc", "date": date(2021, 2, 1)},
        # Patient 3 and 4 have events in both intervals, so aren't included in the population for
        # either
        {"patient_id": 3, "code": "abc", "date": date(2020, 2, 1)},
        {"patient_id": 4, "code": "abc", "date": date(2020, 2, 1)},
        {"patient_id": 3, "code": "abc", "date": date(2021, 2, 1)},
        {"patient_id": 4, "code": "abc", "date": date(2021, 2, 1)},
    ]
    engine.populate({patients: patient_data, events: event_data})
    results = get_measure_results(engine.query_engine(), measures)

    expected = [
        # interval 1 has 1 female patient in the population - numerator 1, denominator 1
        (
            "female_by_events_outside_interval_only",
            date(2020, 1, 1),
            date(2020, 12, 31),
            1.0,
            1,
            1,
        ),
        # interval 2 has 1 male patient in the population - numerator 0, denominator 1
        (
            "female_by_events_outside_interval_only",
            date(2021, 1, 1),
            date(2021, 12, 31),
            0.0,
            0,
            1,
        ),
    ]

    assert set(results) == set(expected)


def test_get_measures_same_numerator_and_denominator(engine):
    # Ensure that calculations are handled correctly when the same column
    # is used as both numerator and denominator
    intervals = years(2).starting_on("2020-01-01")
    measures = Measures()
    measures.define_measure(
        "test",
        numerator=patients.exists_for_patient(),
        denominator=patients.exists_for_patient(),
        intervals=intervals,
    )
    patient_data = [{"patient_id": 1}, {"patient_id": 2}]
    engine.populate({patients: patient_data})
    results = set(get_measure_results(engine.query_engine(), measures))
    expected = {
        ("test", date(2020, 1, 1), date(2020, 12, 31), 1.0, 2, 2),
        ("test", date(2021, 1, 1), date(2021, 12, 31), 1.0, 2, 2),
    }
    assert results == expected


def test_get_measures_duplicate_group_bys(engine):
    # Ensure that calculations are handled correctly when there are measures
    # in the same group (sharing a denominator and intervals) with the same
    # group bys. These can be handled by a single grouping set in the SQL
    # query; duplicate grouping sets in the query result in duplicate
    # rows in the result
    events_in_interval = events.where(events.date.is_during(INTERVAL))
    event_count = events_in_interval.count_for_patient()
    foo_event_count = events_in_interval.where(events.code == "foo").count_for_patient()
    bar_event_count = events_in_interval.where(events.code == "bar").count_for_patient()

    intervals = years(1).starting_on("2020-01-01")
    measures = Measures()

    measures.define_measure(
        "foo_events",
        numerator=foo_event_count,
        denominator=event_count,
        intervals=intervals,
    )
    measures.define_measure(
        "foo_events_by_sex",
        numerator=foo_event_count,
        denominator=event_count,
        group_by={"sex": patients.sex},
        intervals=intervals,
    )
    measures.define_measure(
        "bar_events",
        numerator=bar_event_count,
        denominator=event_count,
        intervals=intervals,
    )
    measures.define_measure(
        "bar_events_by_sex",
        numerator=bar_event_count,
        denominator=event_count,
        group_by={"sex": patients.sex},
        intervals=intervals,
    )

    patient_data = [
        {"patient_id": 1, "sex": "male"},
        {"patient_id": 2, "sex": "female"},
    ]
    address_data = [
        {"patient_id": 1, "date": date(2020, 1, 1), "region": "London"},
        {"patient_id": 1, "date": date(2020, 1, 1), "region": "The North"},
    ]
    event_data = [
        {"patient_id": 1, "date": date(2020, 2, 1), "code": "foo"},
        {"patient_id": 1, "date": date(2020, 2, 1), "code": "bar"},
        {"patient_id": 2, "date": date(2020, 2, 1), "code": "foo"},
        {"patient_id": 2, "date": date(2020, 2, 1), "code": "bar"},
    ]
    engine.populate(
        {patients: patient_data, addresses: address_data, events: event_data}
    )
    results = list(get_measure_results(engine.query_engine(), measures))
    # Verify that we don't get any duplicate rows in the results
    assert len(results) == len(set(results))

    expected = {
        ("foo_events", date(2020, 1, 1), date(2020, 12, 31), 0.5, 2, 4, None),
        ("foo_events_by_sex", date(2020, 1, 1), date(2020, 12, 31), 0.5, 1, 2, "male"),
        (
            "foo_events_by_sex",
            date(2020, 1, 1),
            date(2020, 12, 31),
            0.5,
            1,
            2,
            "female",
        ),
        ("bar_events", date(2020, 1, 1), date(2020, 12, 31), 0.5, 2, 4, None),
        ("bar_events_by_sex", date(2020, 1, 1), date(2020, 12, 31), 0.5, 1, 2, "male"),
        (
            "bar_events_by_sex",
            date(2020, 1, 1),
            date(2020, 12, 31),
            0.5,
            1,
            2,
            "female",
        ),
    }
    assert set(results) == expected


def test_get_measure_results_with_empty_numerators_and_denominators(engine):
    events_in_interval = events.where(events.date.is_during(INTERVAL))
    last_x_event_in_interval = (
        events_in_interval.where(events.code == "x")
        .sort_by(events.date)
        .last_for_patient()
    )

    measures = Measures()
    measures.define_measure(
        "zeros_by_sex",
        numerator=last_x_event_in_interval.value == 0,
        denominator=events_in_interval.exists_for_patient(),
        group_by={"sex": patients.sex},
        intervals=years(3).starting_on("2020-01-01"),
    )

    engine.populate(
        {
            patients: [
                {"patient_id": 1, "sex": "male"},
                {"patient_id": 2, "sex": "female"},
            ],
            events: [
                {"patient_id": 1, "date": date(2020, 1, 1), "code": "x", "value": 0.0},
                {"patient_id": 1, "date": date(2020, 2, 1), "code": "x", "value": 1.0},
                {"patient_id": 2, "date": date(2020, 1, 1), "code": "x", "value": 1.0},
                {"patient_id": 2, "date": date(2020, 2, 1), "code": "x", "value": 0.0},
                # No male X events in 2021 to give empty numerator
                {"patient_id": 1, "date": date(2021, 1, 1), "code": "y"},
                {"patient_id": 2, "date": date(2021, 1, 1), "code": "x", "value": 1.0},
                # No female events at all in 2022 to give empty denominator
                {"patient_id": 1, "date": date(2022, 1, 1), "code": "x", "value": 0.0},
            ],
        }
    )

    expected = [
        ("zeros_by_sex", date(2020, 1, 1), date(2020, 12, 31), 0.0, 0, 1, "male"),
        ("zeros_by_sex", date(2020, 1, 1), date(2020, 12, 31), 1.0, 1, 1, "female"),
        # Empty numerator should be treated as zero
        ("zeros_by_sex", date(2021, 1, 1), date(2021, 12, 31), 0.0, 0, 1, "male"),
        ("zeros_by_sex", date(2021, 1, 1), date(2021, 12, 31), 0.0, 0, 1, "female"),
        ("zeros_by_sex", date(2022, 1, 1), date(2022, 12, 31), 1.0, 1, 1, "male"),
        # No results at all for female-2022 because nothing matches the denominator
    ]

    results = get_measure_results(engine.query_engine(), measures)
    results = list(results)
    # We don't care about the order of the results
    assert set(results) == set(expected)
    # But we do care that there are no duplicates
    assert len(results) == len(expected)


@pytest.mark.parametrize(
    "with_grouped_measure,expected",
    [
        (
            False,
            [
                # One ungrouped measure; no results at all for 2021 because nothing matches
                # the denominator
                ("had_x", date(2020, 1, 1), date(2020, 12, 31), 0.5, 1, 2),
            ],
        ),
        (
            True,
            [
                # One ungrouped and one grouped measure; again, results for 2020 only
                ("had_x", date(2020, 1, 1), date(2020, 12, 31), 0.5, 1, 2, None),
                (
                    "had_x_by_sex",
                    date(2020, 1, 1),
                    date(2020, 12, 31),
                    1.0,
                    1,
                    1,
                    "male",
                ),
                (
                    "had_x_by_sex",
                    date(2020, 1, 1),
                    date(2020, 12, 31),
                    0.0,
                    0,
                    1,
                    "female",
                ),
            ],
        ),
    ],
)
def test_get_measure_results_with_empty_denominator_and_no_group_by(
    engine, with_grouped_measure, expected
):
    # Regression test: for the assertion in get_measures_results() that a
    # denominator will never be null or 0 (as we expect there to be no results
    # if nothing matches the denominator).
    # In SQL, aggregating over an empty table without a GROUP BY still returns a single
    # row (with NULL sums)
    # MSSQL and Trino use grouping sets when there are groups, so we also test the
    # case where there's a grouped measure and at least one interval with no patients
    # in the denominator.
    #
    # Pre-fix, the engines pass/fail this test on the `assert denominator` in the
    # following ways:
    # ┌───────────┬────────────────┬───────────────────────────────┐
    # │  Engine   │ Ungrouped only │ Mixed (grouping sets with ()) │
    # ├───────────┼────────────────┼───────────────────────────────┤
    # │ in-memory │ pass           │ pass                          │
    # ├───────────┼────────────────┼───────────────────────────────┤
    # │ SQLite    │ fail           │ fail                          │
    # ├───────────┼────────────────┼───────────────────────────────┤
    # │ MSSQL     │ fail           │ pass                          │
    # ├───────────┼────────────────┼───────────────────────────────┤
    # │ Trino     │ fail           │ fail                          │
    # └───────────┴────────────────┴───────────────────────────────┘
    #
    # All SQL engines fail with an ungrouped query with null denominator.
    # With a grouping set with null denominator, Trino returns the total row from the empty
    # set; MSSQL returns no rows at all (as we asserted, and so passes).

    events_in_interval = events.where(events.date.is_during(INTERVAL))
    had_event = events_in_interval.exists_for_patient()
    had_x_event = events_in_interval.where(events.code == "x").exists_for_patient()

    measures = Measures()
    # 2 years, but we will only set up data for the first year
    intervals = years(2).starting_on("2020-01-01")
    measures.define_measure(
        "had_x",
        numerator=had_x_event,
        denominator=had_event,
        intervals=intervals,
    )
    if with_grouped_measure:
        # Sharing the denominator puts both measures in the same query;
        # we then have an empty grouping set alongside the "sex" grouping set
        measures.define_measure(
            "had_x_by_sex",
            numerator=had_x_event,
            denominator=had_event,
            group_by={"sex": patients.sex},
            intervals=intervals,
        )

    engine.populate(
        {
            patients: [
                {"patient_id": 1, "sex": "male"},
                {"patient_id": 2, "sex": "female"},
            ],
            events: [
                {"patient_id": 1, "date": date(2020, 1, 1), "code": "x"},
                {"patient_id": 2, "date": date(2020, 1, 1), "code": "y"},
                # No events at all in 2021 to give an empty denominator
            ],
        }
    )

    results = list(get_measure_results(engine.query_engine(), measures))
    assert set(results) == set(expected)
    assert len(results) == len(expected)


@mock.patch("ehrql.measures.calculate.time")
def test_get_measure_results_with_timeout(patched_time, in_memory_engine):
    events_in_interval = events.where(events.date.is_during(INTERVAL))
    event_count = events_in_interval.count_for_patient()
    foo_event_count = events_in_interval.where(events.code == "foo").count_for_patient()

    intervals = months(60).starting_on("2000-01-01")
    measures = Measures()

    measures.define_measure(
        "foo_events",
        numerator=foo_event_count,
        denominator=event_count,
        intervals=intervals,
        group_by={
            "sex": patients.sex,
        },
    )

    patient_data, _, event_data = generate_data(intervals)
    in_memory_engine.populate({patients: patient_data, events: event_data})

    # time.time() is called when the timer starts, and to record the start and end of each of 12 iterations
    patched_time.time.side_effect = [
        0.0,
        1.0,
        1.5,
        2.0,
        2.5,
        3.0,
        3.5,
        4.0,
        4.5,
        5.0,
        5.5,
        6.0,
        6.5,
        7.0,
        7.5,
        8.0,
        8.5,
        9.0,
        9.5,
        10.0,
        10.5,
        11.0,
        11.5,
        12.0,
        1000000.0,
    ]
    results = get_measure_results(in_memory_engine.query_engine(), measures)
    with pytest.raises(
        MeasuresTimeout,
        match="time limit.+12 / 60 iterations run.+max 999988.0s.+min 0.5s.+mean 83332.8s",
    ):
        results = list(results)


@mock.patch("ehrql.measures.calculate.time")
def test_get_measure_results_timing_logs(patched_time, in_memory_engine, caplog):
    caplog.set_level("INFO")
    events_in_interval = events.where(events.date.is_during(INTERVAL))
    event_count = events_in_interval.count_for_patient()
    foo_event_count = events_in_interval.where(events.code == "foo").count_for_patient()

    intervals = months(3).starting_on("2000-01-01")
    measures = Measures()

    measures.define_measure(
        "foo_events",
        numerator=foo_event_count,
        denominator=event_count,
        intervals=intervals,
        group_by={
            "sex": patients.sex,
        },
    )

    patient_data, _, event_data = generate_data(intervals)
    in_memory_engine.populate({patients: patient_data, events: event_data})

    # time.time() is called when the timer starts, and to record the start and end of each of 3 iterations
    patched_time.time.side_effect = [
        1796310000.0,  # start (2026-12-03 15:00)
        1796310000.0,
        1796310005.0,  # iteration 1 takes 5s, projected total time 15s, projected end 15:00:15
        1796310005.0,
        1796310015.0,  # iteration 2 takes 10s, projected total time 22.5s, projected end 15:00:22
        1796310015.0,
        1796310020.0,  # iteration 3 takes 5s
    ]
    _results = list(get_measure_results(in_memory_engine.query_engine(), measures))

    # 9 logs; initial log, start and completion of each iteration, and projected completion for the first 2 iterations
    assert len(caplog.records) == 9

    all_log_messages = [rec.getMessage() for rec in caplog.records]
    assert all_log_messages == [
        "Calculating measures: 1 measure group(s); 3 total iterations",
        "Starting iteration 1 / 3; group 1 / 1; interval 1 / 3; start 2000-01-01; end 2000-01-31",
        "Finished iteration 1 / 3; group 1 / 1; interval 1 / 3; start 2000-01-01; end 2000-01-31; total time 5.0s",
        "Projected completion: 2026-12-03T15:00:15+00:00\n\n",
        "Starting iteration 2 / 3; group 1 / 1; interval 2 / 3; start 2000-02-01; end 2000-02-29",
        "Finished iteration 2 / 3; group 1 / 1; interval 2 / 3; start 2000-02-01; end 2000-02-29; total time 10.0s",
        "Projected completion: 2026-12-03T15:00:22+00:00\n\n",
        "Starting iteration 3 / 3; group 1 / 1; interval 3 / 3; start 2000-03-01; end 2000-03-31",
        "Finished iteration 3 / 3; group 1 / 1; interval 3 / 3; start 2000-03-01; end 2000-03-31; total time 5.0s",
    ]


def test_get_measure_results_bigint(engine):
    # test that all engines can handle a big denominator, which can happen in real studies;
    # e.g. the count of all medications as a denominator is >10 billion, and will result in an
    # arithmetic overflow error for the mssql engine unless cast to bigint type
    # https://learn.microsoft.com/en-us/sql/t-sql/data-types/int-bigint-smallint-and-tinyint-transact-sql?view=sql-server-ver17
    event_count = events.count_for_patient()
    foo_event_count = event_count * 1_000_000_000

    intervals = years(1).starting_on("2020-01-01")
    measures = Measures()

    measures.define_measure(
        "events",
        numerator=event_count,
        denominator=foo_event_count,
        intervals=intervals,
    )

    engine.populate(
        {
            patients: [
                {"patient_id": 1, "sex": "male"},
                {"patient_id": 2, "sex": "female"},
            ],
            events: [
                {"patient_id": 1, "date": date(2020, 1, 1), "code": "x", "value": 0.0},
                {"patient_id": 1, "date": date(2020, 2, 1), "code": "x", "value": 1.0},
                {"patient_id": 2, "date": date(2020, 1, 1), "code": "x", "value": 1.0},
            ],
        }
    )
    results = get_measure_results(engine.query_engine(), measures)
    expected = {
        (
            "events",
            date(2020, 1, 1),
            date(2020, 12, 31),
            3 / 3_000_000_000,
            3,
            3_000_000_000,
        )
    }
    assert set(results) == expected


def test_get_measure_queries(engine):
    if engine.name == "in_memory":
        pytest.skip("doesn't apply to non-SQL engines")

    events_in_interval = events.where(events.date.is_during(INTERVAL))
    event_count = events_in_interval.count_for_patient()
    foo_event_count = events_in_interval.where(events.code == "foo").count_for_patient()

    intervals = months(3).starting_on("2000-01-01")
    measures = Measures()

    measures.define_measure(
        "foo_events",
        numerator=foo_event_count,
        denominator=event_count,
        intervals=intervals,
        group_by={"sex": patients.sex},
    )

    patient_data, _, event_data = generate_data(intervals)
    engine.populate({patients: patient_data, events: event_data})

    query_engine = engine.query_engine()
    queries = get_measure_queries(query_engine, measures)
    result_tables = []
    with query_engine.engine.connect() as conn:
        for has_results, query in queries:
            cursor = conn.execute(query)
            if has_results:
                result_tables.append(list(cursor))

    # We're not asserting on the exact contents of the results here. The queries
    # themselves are tested elsewhere. We just want to make sure we're returning valid
    # SQL which produces results of the expected shape.

    # One table for each interval
    assert len(result_tables) == 3
    for results in result_tables:
        # One row each for male/female
        assert len(results) == 2
        # Rows have approximately the right shape
        assert all(isinstance(row[0], int) for row in results)
        assert all(isinstance(row[1], int) for row in results)
        assert all(row[2] in {"male", "female"} for row in results)


def generate_data(intervals):
    rnd = random.Random(20230518)
    # Generate some random patients
    patient_data = [
        {
            "patient_id": patient_id,
            "sex": rnd.choice(["male", "female"]),
        }
        for patient_id in range(1, 50)
    ]
    # Generate some addresses (at least one) for each patient
    # Make sure that address dates for the same patient are different; otherwise
    # we can't be sure which region will be returned as the last
    address_data = []
    interval_range = (intervals[0][0], intervals[-1][1])
    for patient in patient_data:
        address_dates = set()
        for _ in range(rnd.randint(1, 3)):
            address_dates.add(random_date_in_interval(rnd, interval_range))

        for address_date in address_dates:
            address_data.append(
                {
                    "patient_id": patient["patient_id"],
                    "date": address_date,
                    "region": rnd.choice(["London", "The North", "The Countryside"]),
                }
            )
    # For each interval and patient, generate some events (possibly zero)
    event_data = []
    for interval in intervals:
        for patient in patient_data:
            # Choose a number of events, biased towards zero
            event_count = max(rnd.randint(-10, 10), 0)
            event_data.extend(
                {
                    "patient_id": patient["patient_id"],
                    "code": rnd.choice(["abc", "def", "foo"]),
                    "date": random_date_in_interval(rnd, interval),
                    "value": rnd.randint(0, 10),
                }
                for _ in range(event_count)
            )
    return patient_data, address_data, event_data


def random_date_in_interval(rnd, interval):
    days_in_interval = (interval[1] - interval[0]).days
    offset = rnd.randint(0, days_in_interval)
    return interval[0] + timedelta(days=offset)


def calculate_measure_results(intervals, patient_data, address_data, event_data):
    nums = defaultdict(int)
    dens = defaultdict(int)

    for interval, patient, address, events in group_events(
        intervals, patient_data, address_data, event_data
    ):
        event_count = len(events)
        foo_count = len([e for e in events if e["code"] == "foo"])
        had_event = 1 if events else 0
        event_value = sum([e["value"] for e in events], start=0)

        nums[("foo_events_by_sex", interval, patient["sex"], None)] += foo_count
        dens[("foo_events_by_sex", interval, patient["sex"], None)] += event_count
        nums[("foo_events_by_region", interval, None, address["region"])] += foo_count
        dens[("foo_events_by_region", interval, None, address["region"])] += event_count
        nums[("had_event_by_sex", interval, patient["sex"], None)] += had_event
        dens[("had_event_by_sex", interval, patient["sex"], None)] += 1
        nums[("event_value_by_region", interval, None, address["region"])] += (
            event_value
        )
        dens[("event_value_by_region", interval, None, address["region"])] += 1
        nums[
            ("had_event_by_sex_and_region", interval, patient["sex"], address["region"])
        ] += had_event
        dens[
            ("had_event_by_sex_and_region", interval, patient["sex"], address["region"])
        ] += 1
        nums[("foo_events", interval, None, None)] += foo_count
        dens[("foo_events", interval, None, None)] += event_count

    for key, numerator in nums.items():
        measure, interval, sex, region = key
        denominator = dens[key]
        ratio = numerator / denominator
        yield (
            measure,
            interval[0],
            interval[1],
            ratio,
            numerator,
            denominator,
            sex,
            region,
        )


def group_events(intervals, patient_data, address_data, event_data):
    "Group events by interval and patient"
    for patient in patient_data:
        patient_events = [
            e for e in event_data if e["patient_id"] == patient["patient_id"]
        ]
        patient_addresses = sorted(
            [a for a in address_data if a["patient_id"] == patient["patient_id"]],
            key=lambda a: a["date"],
        )
        address = patient_addresses[-1]
        for interval in intervals:
            interval_events = [
                e for e in patient_events if interval[0] <= e["date"] <= interval[1]
            ]
            yield interval, patient, address, interval_events
