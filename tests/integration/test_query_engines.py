import csv
import random
import re
from datetime import date, timedelta

import pytest
import sqlalchemy

from ehrql import create_dataset, maximum_of, minimum_of, when
from ehrql.backends.base import DefaultSQLBackend
from ehrql.binary_types import BinaryId128
from ehrql.query_model.nodes import AggregateByPatient, Dataset, Function, Value
from ehrql.tables import (
    EventFrame,
    PatientFrame,
    Series,
    table,
    table_from_file,
    table_from_rows,
)


@table
class patients(PatientFrame):
    date_of_birth = Series(date)
    sex = Series(str)
    i = Series(int)
    code = Series(str)


@table
class events(EventFrame):
    date = Series(date)
    code = Series(str)
    i = Series(int)
    binary_id = Series(BinaryId128)


def test_handles_degenerate_population(engine):
    # Specifying a population of "False" is obviously silly, but it's more work to
    # identify and reject just this kind of silliness than it is to handle it gracefully
    engine.setup(metadata=sqlalchemy.MetaData())
    dataset = build_dataset(
        population=Value(False),
        variables={"v": Value(1)},
    )
    assert engine.extract(dataset) == []


def test_year_equality_includes_year_bounds_and_leap_day(engine):
    engine.populate(
        {
            patients: [
                {"patient_id": 1, "date_of_birth": date(2019, 12, 31)},
                {"patient_id": 2, "date_of_birth": date(2020, 1, 1)},
                {"patient_id": 3, "date_of_birth": date(2020, 2, 29)},
                {"patient_id": 4, "date_of_birth": date(2020, 12, 31)},
                {"patient_id": 5, "date_of_birth": date(2021, 1, 1)},
            ]
        }
    )

    dataset = create_dataset()
    dataset.define_population(patients.date_of_birth.year == 2020)

    results = engine.extract(dataset)

    assert [row["patient_id"] for row in results] == [2, 3, 4]


@pytest.mark.parametrize(
    ("comparison_method", "expected_patient_ids"),
    [
        ("__lt__", [1]),
        ("__le__", [1, 2, 3, 4]),
        ("__gt__", [5]),
        ("__ge__", [2, 3, 4, 5]),
    ],
)
def test_ordered_year_comparisons_include_year_boundaries_and_leap_day(
    engine, comparison_method, expected_patient_ids
):
    engine.populate(
        {
            patients: [
                {"patient_id": 1, "date_of_birth": date(2019, 12, 31)},
                {"patient_id": 2, "date_of_birth": date(2020, 1, 1)},
                {"patient_id": 3, "date_of_birth": date(2020, 2, 29)},
                {"patient_id": 4, "date_of_birth": date(2020, 12, 31)},
                {"patient_id": 5, "date_of_birth": date(2021, 1, 1)},
            ]
        }
    )

    dataset = create_dataset()
    year = patients.date_of_birth.year
    dataset.define_population(getattr(year, comparison_method)(2020))

    results = engine.extract(dataset)

    assert [row["patient_id"] for row in results] == expected_patient_ids


def test_handles_inline_patient_table(engine, tmp_path):
    # Test that a temporary inline patient table, as used by table_from_rows and
    # table_from_file decorators is created and is correctly acessible

    engine.populate(
        {
            patients: [
                {"patient_id": 1, "date_of_birth": date(1980, 1, 1)},
                {"patient_id": 2, "date_of_birth": date(1990, 2, 2)},
                {"patient_id": 3, "date_of_birth": date(2000, 3, 3)},
                {"patient_id": 4, "date_of_birth": date(2010, 4, 4)},
            ]
        }
    )

    file_rows = [
        ("patient_id", "i", "s", "d"),
        (1, 10, "a", date(2021, 1, 1)),
        (2, 20, "b", date(2022, 2, 2)),
        (3, None, "c", date(2023, 3, 3)),
        (4, 40, "d", None),
    ]

    file_path = tmp_path / "test.csv"
    with file_path.open("w") as f:
        writer = csv.writer(f)
        writer.writerows(file_rows)

    test_table = table_from_file(file_path, columns={"i": int, "s": str, "d": date})

    dataset = create_dataset()
    dataset.define_population(
        patients.exists_for_patient() & test_table.exists_for_patient()
    )

    dataset.n = test_table.i + (test_table.i * 10)
    dataset.age = (test_table.d - patients.date_of_birth).years
    dataset.s = test_table.s

    results = engine.extract(dataset)

    assert results == [
        {"patient_id": 1, "age": 41, "n": 110, "s": "a"},
        {"patient_id": 2, "age": 32, "n": 220, "s": "b"},
        {"patient_id": 3, "age": 23, "n": None, "s": "c"},
        {"patient_id": 4, "age": None, "n": 440, "s": "d"},
    ]


def test_handles_inline_patient_table_with_different_patients(engine):
    engine.populate(
        {
            patients: [
                {"patient_id": 1, "sex": "female"},
            ]
        }
    )

    # This inline table contains patients which are not in the patients table
    @table_from_rows(
        [
            (1, 10),
            (2, 20),
            (3, 30),
        ]
    )
    class test_table(PatientFrame):
        i = Series(int)

    dataset = create_dataset()
    dataset.define_population(test_table.exists_for_patient())
    dataset.n = test_table.i + 100
    dataset.sex = patients.sex

    results = engine.extract(dataset)

    assert results == [
        {"patient_id": 1, "n": 110, "sex": "female"},
        {"patient_id": 2, "n": 120, "sex": None},
        {"patient_id": 3, "n": 130, "sex": None},
    ]


def test_cleans_up_temporary_tables(engine):
    # Cleanup doesn't apply to the in-memory engine
    if engine.name == "in_memory":
        pytest.skip()

    engine.populate(
        {
            events: [
                {"patient_id": 1, "date": date(2000, 1, 1)},
                {"patient_id": 1, "date": date(2001, 1, 1)},
                {"patient_id": 2, "date": date(2002, 1, 1)},
            ]
        }
    )
    original_tables = _get_tables(engine)

    @table_from_rows(
        [
            (1, 10),
            (2, 20),
        ]
    )
    class inline_table(PatientFrame):
        i = Series(int)

    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())
    dataset.n = events.count_for_patient()
    dataset.i = inline_table.i

    results = engine.extract(dataset)

    assert results == [
        {"patient_id": 1, "n": 2, "i": 10},
        {"patient_id": 2, "n": 1, "i": 20},
    ]

    # Check that the tables we're left with match those we started with
    final_tables = _get_tables(engine)
    assert final_tables == original_tables


def _get_tables(engine):
    inspector = sqlalchemy.inspect(engine.sqlalchemy_engine())
    return sorted(inspector.get_table_names())


# Supplying only a single series to the min/max functions is valid in the query model so
# Hypothesis will generate examples like this which we want to handle correctly. But we
# deliberately make these unconstructable in ehrQL so we can't write standard spec tests
# to cover them.
@pytest.mark.parametrize(
    "operation",
    [
        Function.MinimumOf,
        Function.MaximumOf,
    ],
)
def test_minimum_maximum_of_single_series(engine, operation):
    engine.populate(
        {
            patients: [
                {"patient_id": 1, "date_of_birth": date(1980, 1, 1)},
                {"patient_id": 2, "date_of_birth": date(1990, 2, 2)},
            ]
        }
    )

    dataset = build_dataset(
        population=as_query_model(patients.exists_for_patient()),
        variables={
            "v": operation(
                (as_query_model(patients.date_of_birth),),
            )
        },
    )
    assert engine.extract(dataset) == [
        {"patient_id": 1, "v": date(1980, 1, 1)},
        {"patient_id": 2, "v": date(1990, 2, 2)},
    ]


def test_is_in_using_temporary_table_with_string(engine):
    # Test an "is_in" query, but with the engine configured to break out even tiny lists
    # of values into temporary tables so we can exercise that code path
    engine.populate(
        {
            events: [
                # Patient 1
                {"patient_id": 1, "code": "123000"},
                {"patient_id": 1, "code": "456000"},
                # Patient 2
                {"patient_id": 2, "code": "123001"},
                {"patient_id": 2, "code": "456001"},
                {"patient_id": 2, "code": "123002"},
            ]
        }
    )

    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())
    matching = events.code.is_in(
        ["123000", "123001", "123002", "123004"],
    )
    dataset.n = events.where(matching).count_for_patient()

    results = engine.extract(
        dataset,
        environ={"EHRQL_MAX_MULTIVALUE_PARAM_LENGTH": 1},
    )

    assert results == [
        {"patient_id": 1, "n": 1},
        {"patient_id": 2, "n": 2},
    ]


def test_is_in_using_temporary_table_with_bytes(engine):
    # Test an "is_in" query, but with the engine configured to break out even tiny lists
    # of values into temporary tables so we can exercise that code path
    engine.populate(
        {
            events: [
                # Patient 1
                dict(patient_id=1, binary_id=b"\x01" * 16),
                dict(patient_id=1, binary_id=b"\xab" * 16),
                # Patient 2
                dict(patient_id=2, binary_id=b"\x02" * 16),
                dict(patient_id=2, binary_id=b"\xcd" * 16),
                dict(patient_id=2, binary_id=b"\x03" * 16),
            ]
        }
    )

    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())
    matching = events.binary_id.is_in(
        [b"\x01" * 16, b"\x02" * 16, b"\x03" * 16, b"\x04" * 16],
    )
    dataset.n = events.where(matching).count_for_patient()

    results = engine.extract(
        dataset,
        environ={"EHRQL_MAX_MULTIVALUE_PARAM_LENGTH": 1},
    )

    assert results == [
        {"patient_id": 1, "n": 1},
        {"patient_id": 2, "n": 2},
    ]


def as_query_model(query_lang_expr):
    return query_lang_expr._qm_node


def test_sqlalchemy_compilation_edge_case(engine):
    # This tests an edge case in the interaction of SQLAlchemy's `replacement_traverse`
    # function and our approach to query building. By default, `replacement_traverse`
    # clones the objects it walks over, unless they belong to the class of immutable
    # objects such as Tables. CTEs act a bit like tables, but are not immutable. This
    # means its possible to construct a sequence of queries at the end of which we have
    # duplicated clones of the same CTE. When we attempt to execute the query we get an
    # error like:
    #
    #     sqlalchemy.exc.CompileError: Multiple, unrelated CTEs found with the same name: 'cte_1'
    #
    # Naturally, this was discovered by the gentests. Below is the simplest example I
    # can construct which triggers the bug.
    #
    # Note: now that the SQLite engine no longer uses CTEs this no longer requires a
    # workaround, but we leave the test in place to avoid regressions.

    dataset = create_dataset()
    # Weird as it seems, we need at least three references below to create the
    # problematic sort of object graph.
    dataset.define_population(patients.i + patients.i + patients.i == 0)
    dataset.has_event = events.exists_for_patient()

    engine.populate(
        {
            patients: [{"patient_id": 1}],
            events: [{"patient_id": 1}],
        }
    )
    assert engine.extract(dataset) == []


def test_population_is_correctly_evaluated_for_containment_queries(engine):
    dataset = create_dataset()
    # Patients which exist in the `events` table but not the `patients` table still need
    # to be considered when evaluating the population condition
    dataset.define_population(patients.count_for_patient().is_in(events.i))

    engine.populate(
        {
            patients: [{"patient_id": 1}],
            events: [{"patient_id": 2, "i": 0}],
        }
    )
    assert engine.extract(dataset) == [
        {"patient_id": 2},
    ]


def test_horizontal_aggregation_wrapping_a_series_containment_query_works(engine):
    # Horizontal aggregations in the MSSQL engine are a little odd, and the gentests
    # exposed a couple of bugs here which we don't want to reoccur
    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())
    dataset.match = minimum_of(
        when(patients.i.is_in(events.i)).then("T").otherwise("F"), "X"
    )

    engine.populate(
        {
            patients: [
                # This patient should match because i=3 occurs in their events
                {"patient_id": 1, "i": 3},
                # This patient should not match
                {"patient_id": 2, "i": 3},
            ],
            events: [
                {"patient_id": 1, "i": 3},
                {"patient_id": 2, "i": 0},
            ],
        }
    )

    assert engine.extract(dataset) == [
        {"patient_id": 1, "match": "T"},
        {"patient_id": 2, "match": "F"},
    ]


def test_population_which_uses_combine_as_set_and_no_patient_frame(engine):
    # A population definition must be patient-level and therefore, if it only references
    # event frames, it must involve an aggregation somewhere. Most aggregations result
    # in a new patient-level SQL table being created but CombineAsSet is unusual here and
    # so it's possible to use it to create a population SQL expression which references
    # just a single event-level SQL table. This falsifies a previous assumption we made
    # and so we need to test that we handle it correctly.
    dataset = build_dataset(
        population=Function.In(
            Value(1),
            AggregateByPatient.CombineAsSet(as_query_model(events.i)),
        ),
        variables={"v": Value(True)},
    )

    engine.populate(
        {
            events: [
                {"patient_id": 1, "i": 1},
                {"patient_id": 1, "i": 1},
            ],
        }
    )

    assert engine.extract(dataset) == [
        {"patient_id": 1, "v": True},
    ]


def test_picking_row_doesnt_cause_filtered_rows_to_reappear(engine):
    # Regression test for a bug we introduced in the in-memory engine
    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())

    rows = events.where(events.i < 0).sort_by(events.i).first_for_patient()
    dataset.has_row = rows.exists_for_patient()
    dataset.row_count = rows.count_for_patient()

    engine.populate(
        {
            events: [{"patient_id": 1, "i": 2}],
        }
    )

    assert engine.extract(dataset) == [
        {"patient_id": 1, "has_row": False, "row_count": 0},
    ]


def test_cast_to_int_on_minimum_of_float(engine):
    # Regression test for a bug we introduced in the CastToInt operation for the Trino
    # engine
    @table
    class p(PatientFrame):
        f = Series(float)

    engine.populate(
        {
            p: [{"patient_id": 1, "f": 1.5}],
        }
    )
    dataset = create_dataset()
    dataset.define_population(p.exists_for_patient())
    # Applying the minimum_of operation first caused the Trino engine to lose track
    # of the type and therefore not apply the correct rounding when casting to int
    dataset.i = minimum_of(p.f, p.f).as_int()

    assert engine.extract(dataset) == [
        {"patient_id": 1, "i": 1},
    ]


def test_basic_event_level_data_support(engine):
    engine.populate(
        {
            patients: [
                {"patient_id": 1, "i": 100},
                {"patient_id": 2, "i": 200},
                {"patient_id": 3, "i": 300},
                {"patient_id": 4, "i": 400},
            ],
            events: [
                {"patient_id": 1, "code": "a"},
                {"patient_id": 1, "code": "b"},
                {"patient_id": 1, "code": "c"},
                {"patient_id": 2, "code": "d"},
                {"patient_id": 3, "code": "e"},
                {"patient_id": 3, "code": "f"},
                {"patient_id": 4, "code": "g"},
                {"patient_id": 4, "code": "h"},
                {"patient_id": 5, "code": "i"},
            ],
        }
    )
    dataset = create_dataset()
    dataset.define_population(patients.i != 300)
    dataset.i = patients.i
    dataset.add_event_table("events", c=events.code)

    assert engine.get_results_tables(dataset) == [
        [
            {"patient_id": 1, "i": 100},
            {"patient_id": 2, "i": 200},
            {"patient_id": 4, "i": 400},
        ],
        [
            {"patient_id": 1, "c": "a"},
            {"patient_id": 1, "c": "b"},
            {"patient_id": 1, "c": "c"},
            {"patient_id": 2, "c": "d"},
            {"patient_id": 4, "c": "g"},
            {"patient_id": 4, "c": "h"},
        ],
    ]


def test_max_join_count(engine, in_memory_engine):
    if engine.name == in_memory_engine.name:
        pytest.skip("test does not apply to in-memory engine")

    dataset = create_dataset()
    dataset.define_population(patients.i != 3)
    dataset.date_of_birth = patients.date_of_birth
    dataset.sex = patients.sex

    DRUG_COUNT = 8

    # Create a pair of columns each of which is derived from the same (largish) set of
    # underlying variables
    code_dates = [
        events.where(events.code == f"AB{drug_id}").date.minimum_for_patient()
        for drug_id in range(DRUG_COUNT)
    ]
    dataset.code_dates_min = minimum_of(*code_dates)
    dataset.code_dates_max = maximum_of(*code_dates)

    # Add a load more columns, each of which requires different temporary tables
    for drug_id in range(DRUG_COUNT):
        drug_events = events.where(events.code == f"AB{drug_id}").sort_by(events.date)
        dataset.add_column(f"drug_{drug_id}_first", drug_events.first_for_patient().i)
        dataset.add_column(f"drug_{drug_id}_last", drug_events.last_for_patient().i)

    # Generate some random data (consistently)
    rnd = random.Random("20250708")
    data = {patients: [], events: []}
    for pid in range(1, 5):
        data[patients].append(
            {
                "patient_id": pid,
                "sex": rnd.choice(["M", "F", ""]),
                "date_of_birth": date(2000, 1, 1)
                + timedelta(weeks=rnd.randrange(-1000, 1000)),
                "i": pid,
            }
        )
        for drug_id in range(DRUG_COUNT):
            for _ in range(max(0, rnd.randrange(-3, 3))):
                data[events].append(
                    {
                        "patient_id": pid,
                        "date": date(2010, 1, 1)
                        + timedelta(weeks=rnd.randrange(-1000, 1000)),
                        "code": f"AB{drug_id}",
                        "i": rnd.randrange(100),
                    }
                )

    # Use the in-memory engine as "ground truth"
    in_memory_engine.populate(data)
    expected_results = in_memory_engine.extract(dataset)

    engine.populate(data)

    # Engine configurations which control whether or not joins will get split
    split_config = {"environ": {"EHRQL_MAX_JOIN_COUNT": "5"}}
    nosplit_config = {"environ": {"EHRQL_MAX_JOIN_COUNT": "10000"}}

    results_split = engine.extract(dataset, **split_config)
    queries_split = engine.generate_sql(dataset, **split_config)

    results_nosplit = engine.extract(dataset, **nosplit_config)
    queries_nosplit = engine.generate_sql(dataset, **nosplit_config)

    assert results_split == expected_results
    assert results_nosplit == expected_results

    # Check that splitting the joins results in more queries
    assert len(queries_split) > len(queries_nosplit)


def test_sql_logging(engine, caplog):
    if engine.name == "in_memory":
        pytest.skip("test does not apply to in-memory engine")

    # We don't care about the data or the results here; we just need the minimum to
    # allow us to execute some SQL withot error
    engine.populate({events: [{"patient_id": 1}]})
    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())
    dataset.event_count = events.count_for_patient()

    caplog.set_level("INFO")
    engine.extract(dataset)

    regexes = [
        r"Running",
        r"Finished running.*duration=\d",
        r"Fetching",
        r"Finished fetching.*duration=\d",
        r"SQL:\s*SELECT",
    ]
    counts = {r: 0 for r in regexes}
    for record in caplog.records:
        for r in regexes:
            if re.match(r, record.message):
                counts[r] += 1

    for r in regexes:
        assert counts[r] > 0, f"No logs matching {r!r}"


def test_sql_comments(engine, caplog):
    if engine.name == "in_memory":
        pytest.skip("test does not apply to in-memory engine")

    # As with test_sql_logging above, we don't care about the data or results, just
    # that we execute some SQL involving both a results query and some setup/cleanup
    # DDL (CREATE/DROP TABLE) without error
    engine.populate({events: [{"patient_id": 1}]})
    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())
    dataset.event_count = events.count_for_patient()

    # Go via EHRQL_METADATA / DefaultSQLBackend's environ parsing, rather than setting
    # `.metadata` directly, so this exercises the real production code path
    environ = {"EHRQL_METADATA": '{"user": "test-user", "job-id": "job-1234"}'}
    backend = DefaultSQLBackend(engine.query_engine_class, environ=environ)

    caplog.set_level("INFO")
    engine.extract(dataset, backend=backend)

    sql_logs = [r.message for r in caplog.records if r.message.startswith("SQL:")]
    assert sql_logs, "No SQL logged"
    for sql_log in sql_logs:
        assert "-- user=test-user job-id=job-1234" in sql_log, sql_log


def test_sql_comments_on_insert_many(engine, caplog):
    if engine.name == "in_memory":
        pytest.skip("test does not apply to in-memory engine")

    # table_from_rows/table_from_file inline patient tables are populated via
    # InsertMany, which isn't a ClauseElement and so is commented differently from
    # everything else get_queries() returns (see BaseSQLQueryEngine.get_queries())
    @table_from_rows([(1, 10), (2, 20)])
    class test_table(PatientFrame):
        i = Series(int)

    dataset = create_dataset()
    dataset.define_population(test_table.exists_for_patient())
    dataset.n = test_table.i

    environ = {"EHRQL_METADATA": '{"workspace": "my-workspace"}'}
    backend = DefaultSQLBackend(engine.query_engine_class, environ=environ)

    caplog.set_level("INFO")
    results = engine.extract(dataset, backend=backend)

    assert results == [
        {"patient_id": 1, "n": 10},
        {"patient_id": 2, "n": 20},
    ]

    insert_logs = [
        r.message
        for r in caplog.records
        if r.message.startswith("SQL:") and "INSERT" in r.message
    ]
    assert insert_logs, "No INSERT statement logged"
    for sql_log in insert_logs:
        assert "-- workspace=my-workspace" in sql_log, sql_log


def test_sort_tiebreaker_semantics(engine):
    @table
    class events(EventFrame):
        a = Series(int)
        b = Series(int)
        c = Series(int)
        d = Series(int)

    engine.populate(
        {
            events: [
                # Check we get the first row ordered by `a`
                {"patient_id": 1, "a": 1, "b": 0, "c": 3, "d": 4},
                {"patient_id": 1, "a": 0, "b": 0, "c": 5, "d": 6},
                # When multiple rows are tied for first place, check that we sort by `c`
                # and then `d`, in that specific order
                {"patient_id": 2, "a": 0, "b": 0, "c": 3, "d": 2},
                {"patient_id": 2, "a": 0, "b": 0, "c": 2, "d": 5},
                {"patient_id": 2, "a": 0, "b": 0, "c": 2, "d": 4},
                # Check that we don't sort by `b`: even though it's the lexically
                # smallest column it doesn't appear in our query and so it shouldn't be
                # used
                {"patient_id": 3, "a": 0, "b": 0, "c": 2, "d": 2},
                {"patient_id": 3, "a": 0, "b": 1, "c": 1, "d": 1},
            ]
        }
    )
    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())
    # Sort by `a` and then use columns `c` and `d` but ignore `b`
    first_by_a = events.sort_by(events.a).first_for_patient()
    dataset.c = first_by_a.c
    dataset.d = first_by_a.d

    assert engine.extract(dataset) == [
        {"patient_id": 1, "c": 5, "d": 6},
        {"patient_id": 2, "c": 2, "d": 4},
        {"patient_id": 3, "c": 1, "d": 1},
    ]


def test_implicit_sort_on_boolean(engine):
    # We don't allow explicit sorting on booleans in ehrQL, but sometimes our
    # tiebreaking semantics requires this. We want to ensure all engines return the same
    # ordering.

    @table
    class events(EventFrame):
        a = Series(int)
        b = Series(bool)

    engine.populate(
        {
            events: [
                {"patient_id": 1, "a": 0, "b": True},
                {"patient_id": 1, "a": 0, "b": False},
                {"patient_id": 1, "a": 0, "b": None},
                {"patient_id": 2, "a": 0, "b": True},
                {"patient_id": 2, "a": 0, "b": False},
                {"patient_id": 2, "a": 1, "b": None},
                {"patient_id": 3, "a": 0, "b": True},
                {"patient_id": 3, "a": 1, "b": False},
                {"patient_id": 3, "a": 1, "b": None},
            ]
        }
    )
    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())
    first_by_a = events.sort_by(events.a).first_for_patient()
    dataset.b = first_by_a.b

    assert engine.extract(dataset) == [
        {"patient_id": 1, "b": None},
        {"patient_id": 2, "b": False},
        {"patient_id": 3, "b": True},
    ]


def test_sort_edge_case(engine):
    # Regression test for a weird edge case in our sort transformation code identified,
    # as you'd expect, by Hypothesis. See:
    # https://github.com/opensafely-core/ehrql/issues/2437

    @table
    class events(EventFrame):
        a = Series(int)
        b = Series(int)
        c = Series(int)

    engine.populate(
        {
            events: [
                {
                    "patient_id": 1,
                    "a": 0,
                    "b": 0,
                    "c": 0,
                },
                {
                    "patient_id": 1,
                    "a": 0,
                    "b": 0,
                    "c": 1,
                },
            ]
        }
    )

    sorted_by_b = events.sort_by(events.b)
    first_by_b = sorted_by_b.first_for_patient()
    last_by_b = sorted_by_b.last_for_patient()

    dataset = create_dataset()
    dataset.define_population(first_by_b.a == 0)
    # We're sorting by `b` but both rows have the same value for `b` so our
    # deterministic sort semantics require that we break the tie by sorting on `c`,
    # which is the only other column we're selecting here.
    dataset.c = last_by_b.c
    # So the above should be equivalent to explicitly sorting by `c` and then by `b`
    dataset.expected_c = events.sort_by(events.c).sort_by(events.b).last_for_patient().c

    assert engine.extract(dataset) == [
        {"patient_id": 1, "c": 1, "expected_c": 1},
    ]


def test_remove_redundant_order_clauses(engine):
    if engine.name == "in_memory":
        pytest.skip("test does not apply to in-memory engine")

    @table
    class events(EventFrame):
        col_a = Series(int)
        col_b = Series(int)

    dataset = create_dataset()
    dataset.define_population(events.exists_for_patient())
    # We sort by columns A and B and also use them in our results. This is the situation
    # which can lead to redundant order clauses.
    first_row = events.sort_by(events.col_a, events.col_b).first_for_patient()
    dataset.col_a = first_row.col_a
    dataset.col_b = first_row.col_b

    queries = engine.generate_sql(dataset)

    partition_clauses = [
        match[0] for q in queries if (match := re.search(r"\(PARTITION BY .+\)", q))
    ]
    assert len(partition_clauses) == 1
    partition_clause = partition_clauses[0]

    # Check that we only reference each column once
    assert partition_clause.count("col_a") == 1
    assert partition_clause.count("col_b") == 1


# Different paths are taken when there are explict NULLs in the mapping, and when the
# default value is non-NULL so we exercise all of these
@pytest.mark.parametrize("extra_category", [3, None])
@pytest.mark.parametrize("default", [9, None])
def test_fixed_value_mapping_with_subquery(engine, default, extra_category):
    # We exercise the fixed_value_map_with_subquery code by setting the limit to 1 so we
    # always use the subquery approach rather than a CASE expression
    environ = {"EHRQL_MIN_MAPPING_TABLE_LENGTH": 1}

    engine.populate(
        {
            patients: [
                {"patient_id": 1, "code": "abc"},
                {"patient_id": 2, "code": "ghi"},
                {"patient_id": 3, "code": "jkl"},
                {"patient_id": 4, "code": "def"},
                {"patient_id": 5, "code": "zzz"},
                {"patient_id": 6, "code": "xxx"},
            ]
        }
    )

    dataset = create_dataset()
    dataset.define_population(patients.exists_for_patient())
    dataset.category = patients.code.map_values(
        {
            "abc": 1,
            "def": 2,
            "ghi": 1,
            "jkl": 2,
            "zzz": extra_category,
        },
        default=default,
    )

    results = engine.extract(dataset, environ=environ)

    assert results == [
        {"patient_id": 1, "category": 1},
        {"patient_id": 2, "category": 1},
        {"patient_id": 3, "category": 2},
        {"patient_id": 4, "category": 2},
        {"patient_id": 5, "category": extra_category},
        {"patient_id": 6, "category": default},
    ]


def build_dataset(*, population, variables=None, events=None):
    return Dataset(
        population=population,
        variables=variables or {},
        events=events or {},
        measures=None,
    )
