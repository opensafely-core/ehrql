import textwrap

from scripts.parse_logs import parse_logs


def make_log(text):
    """
    Add Docker-style timestamps to each line of `text`, one second apart starting from
    15:00:00, to match the format of the log files we parse

    Returns an iterator, to mimic the `fileinput.input()` that's passed to the parser
    """
    lines = textwrap.dedent(text).strip().splitlines()
    return iter(
        [
            f"2026-12-03T15:{i // 60:02d}:{i % 60:02d}.000000000Z {line}\n"
            for i, line in enumerate(lines)
        ]
    )


def summarise(records):
    return [
        (
            record["name"],
            record["start"][11:19],
            record["end"][11:19] if record["end"] else None,
            record.get("id"),
            record.get("parent_id"),
        )
        for record in records
    ]


# Example log from a generate-dataset command run against MSSQL: two temporary tables,
# a results table built from them and its index, a batched fetch of the results (with
# a retry) and cleanup.
#
# Note that the IO stats for the results query (query 003) include a table named "-1";
# we sometimes see these in real logs (see `get_io_stats_attributes()`)
DATASET_LOG = """
    [info   ] Compiling dataset definition from dataset.py
    [info   ] Running query 001 / 006
    [info   ] SQL:
              SELECT * INTO #tmp_1 FROM (SELECT patients.patient_id AS patient_id
              FROM patients) AS anon_1
    [info   ] scans logical physical read_ahead lob_logical lob_physical lob_read_ahead table
              1     20      0        0          0           0            0              patients
              0     5       0        0          0           0            0              #tmp_1
    [info   ] timings: exec_cpu_ms=30 exec_elapsed_ms=60 exec_cpu_ratio=0.5 parse_cpu_ms=1 parse_elapsed_ms=2 query_id=query 001 / 006
    [info   ] Finished running query 001 / 006 (duration=2.40)


    [info   ] Running query 002 / 006
    [info   ] SQL:
              SELECT * INTO #tmp_2 FROM (SELECT clinical_events.patient_id AS patient_id, count(*) AS value
              FROM clinical_events GROUP BY clinical_events.patient_id) AS anon_1
    [info   ] scans logical physical read_ahead lob_logical lob_physical lob_read_ahead table
              1     40      0        0          0           0            0              clinical_events
              0     6       0        0          0           0            0              #tmp_2
    [info   ] timings: exec_cpu_ms=20 exec_elapsed_ms=40 exec_cpu_ratio=0.5 parse_cpu_ms=1 parse_elapsed_ms=1 query_id=query 002 / 006
    [info   ] Finished running query 002 / 006 (duration=1.20)


    [info   ] Running query 003 / 006
    [info   ] SQL:
              SELECT * INTO [##results_abc_1] FROM (SELECT #tmp_1.patient_id AS patient_id, #tmp_2.value AS n
              FROM #tmp_1 LEFT OUTER JOIN #tmp_2 ON #tmp_2.patient_id = #tmp_1.patient_id) AS anon_1
    [info   ] scans logical physical read_ahead lob_logical lob_physical lob_read_ahead table
              1     5       0        0          0           0            0              #tmp_1
              1     6       0        0          0           0            0              #tmp_2
              0     3       0        0          0           0            0              ##results_abc_1
              0     7       0        0          0           0            0              -1
    [info   ] timings: exec_cpu_ms=10 exec_elapsed_ms=10 exec_cpu_ratio=1.0 parse_cpu_ms=0 parse_elapsed_ms=0 query_id=query 003 / 006
    [info   ] Finished running query 003 / 006 (duration=0.50)


    [info   ] Running query 004 / 006
    [info   ] SQL:
              CREATE CLUSTERED INDEX [ix_##results_abc_1_patient_id] ON [##results_abc_1] (patient_id)
    [info   ] timings: exec_cpu_ms=3 exec_elapsed_ms=4 exec_cpu_ratio=0.75 parse_cpu_ms=0 parse_elapsed_ms=0 query_id=query 004 / 006
    [info   ] Finished running query 004 / 006 (duration=0.10)


    [info   ] Fetching results from query 005 / 006
    [info   ] SQL:
              SELECT [##results_abc_1].patient_id, [##results_abc_1].n
              FROM [##results_abc_1]
    [info   ] Fetching rows from '##results_abc_1' in batches of 32000 using unique column 'patient_id'
    [info   ] Fetching batch 1
    [info   ] Fetching batch 2
    [info   ] Retrying query (attempt 1 / 4)
    [info   ] Fetching batch 3
    [info   ] Fetch complete, total rows: 64001
    [info   ] Finished fetching results from query 005 / 006 (duration=5.00)


    [info   ] Running query 006 / 006
    [info   ] SQL:
              DROP TABLE IF EXISTS [##results_abc_1]
    [info   ] timings: exec_cpu_ms=1 exec_elapsed_ms=1 exec_cpu_ratio=1.0 parse_cpu_ms=0 parse_elapsed_ms=0 query_id=query 006 / 006
    [info   ] Finished running query 006 / 006 (duration=0.01)
"""


def test_parse_logs_dataset():
    records = list(parse_logs(make_log(DATASET_LOG)))

    assert summarise(records) == [
        ("compile", "15:00:00", "15:00:01", None, None),
        # Queries end when their timings are logged
        ("select_into", "15:00:01", "15:00:08", None, None),
        ("select_into", "15:00:12", "15:00:19", None, None),
        ("select_into_results", "15:00:23", "15:00:32", None, None),
        ("create_index", "15:00:36", "15:00:39", None, None),
        # Fetches end when they're logged as complete
        ("fetch", "15:00:43", "15:00:52", None, None),
        ("drop_table", "15:00:56", "15:00:59", None, None),
    ]

    assert records[0]["attributes"] == {
        "compile.success": True,
        "compile.filename": "dataset.py",
        "compile.definition_type": "dataset",
    }

    select_into_attrs = records[1]["attributes"]
    assert select_into_attrs["query.sql"] == (
        "SELECT * INTO #tmp_1 FROM (SELECT patients.patient_id AS patient_id\n"
        "FROM patients) AS anon_1"
    )
    assert select_into_attrs["query.io_stats"].startswith("scans logical physical")
    assert {
        k: v
        for k, v in select_into_attrs.items()
        if k not in ("query.sql", "query.io_stats")
    } == {
        "query.success": True,
        "query.seq": 1,
        "query.total_count": 6,
        "query.exec_cpu_ms": 30,
        "query.exec_elapsed_ms": 60,
        "query.exec_cpu_ratio": 0.5,
        "query.parse_cpu_ms": 1,
        "query.parse_elapsed_ms": 2,
        "query.elapsed_s": 2,
        # Zero-valued stats are omitted (physical, read_ahead, lob_* columns)
        "query.table.patients.scans": 1,
        "query.table.patients.logical": 20,
        # Temporary table stats are reported under "tmp" rather than their own names
        "query.table.tmp.logical": 5,
        "query.total_io.scans": 1,
        "query.total_io.logical": 25,
        "query.tables_used": ["patients", "#tmp_1"],
        "query.tables_used.count": 2,
    }

    results_attrs = records[3]["attributes"]
    assert {
        k: v
        for k, v in results_attrs.items()
        if k.startswith(("query.table", "query.total_io"))
    } == {
        # Stats for #tmp_1 (1 scan, 5 logical) and #tmp_2 (1 scan, 6 logical) are
        # summed together
        "query.table.tmp.scans": 2,
        "query.table.tmp.logical": 11,
        # The global temporary results table is reported separately
        "query.table.results_tmp.logical": 3,
        # The table named "-1" is ignored entirely
        "query.total_io.scans": 2,
        "query.total_io.logical": 14,
        "query.tables_used": ["#tmp_1", "#tmp_2", "##results_abc_1"],
        "query.tables_used.count": 3,
    }

    assert records[5]["attributes"] == {
        "fetch.success": True,
        "fetch.batch_count": 3,
        "fetch.retry_count": 1,
        "query.seq": 5,
        "query.total_count": 6,
    }

    # Nothing in a dataset log is wrapped in or tagged with a measures iteration
    assert not any(
        k.startswith("iteration.") for record in records for k in record["attributes"]
    )
    assert all(record["events"] == [] for record in records)


# Two measure groups which share the same single interval, so there are two iterations,
# each with one query and one fetch
MEASURES_LOG = """
    [info   ] Compiling measure definitions from measures.py
    [info   ] Generating measures data
    [info   ] Calculating measures: 2 measure group(s); 2 total iterations
    [info   ] Starting iteration 1 / 2; group 1 / 2; interval 1 / 1; start 2020-01-01; end 2020-01-31
    [info   ] Running query 001 / 002
    [info   ] SQL:
              CREATE TABLE #tmp_1 (patient_id BIGINT)
    [info   ] Finished running query 001 / 002 (duration=0.01)


    [info   ] Fetching results from query 002 / 002
    [info   ] SQL:
              SELECT sum(#tmp_1.column_0) AS den FROM #tmp_1
    [info   ] Finished fetching results from query 002 / 002 (duration=0.01)


    [info   ] Finished iteration 1 / 2; group 1 / 2; interval 1 / 1; start 2020-01-01; end 2020-01-31; total time 13.0s
    [info   ] Projected completion: 2026-12-03T15:00:30+00:00


    [info   ] Starting iteration 2 / 2; group 2 / 2; interval 1 / 1; start 2020-01-01; end 2020-01-31
    [info   ] Running query 001 / 002
    [info   ] SQL:
              CREATE TABLE #tmp_2 (patient_id BIGINT)
    [info   ] Finished running query 001 / 002 (duration=0.01)


    [info   ] Fetching results from query 002 / 002
    [info   ] SQL:
              SELECT sum(#tmp_2.column_0) AS den FROM #tmp_2
    [info   ] Finished fetching results from query 002 / 002 (duration=0.01)


    [info   ] Finished iteration 2 / 2; group 2 / 2; interval 1 / 1; start 2020-01-01; end 2020-01-31; total time 13.0s
"""


def test_parse_logs_measures_iterations():
    records = list(parse_logs(make_log(MEASURES_LOG)))

    assert summarise(records) == [
        # Compilation ends when the first iteration starts
        ("compile", "15:00:00", "15:00:03", None, None),
        # Each iteration is emitted before its children, starting and ending when it's
        # logged as starting and complete
        ("measures_iteration", "15:00:03", "15:00:16", "iteration.1", None),
        ("create_table", "15:00:04", "15:00:10", None, "iteration.1"),
        ("fetch", "15:00:10", "15:00:16", None, "iteration.1"),
        ("measures_iteration", "15:00:20", "15:00:33", "iteration.2", None),
        ("create_table", "15:00:21", "15:00:27", None, "iteration.2"),
        ("fetch", "15:00:27", "15:00:33", None, "iteration.2"),
    ]

    assert records[0]["attributes"] == {
        "compile.success": True,
        "compile.filename": "measures.py",
        "compile.definition_type": "measure",
        "compile.measure_group_count": 2,
    }

    assert records[1]["attributes"] == {
        "iteration.success": True,
        "iteration.seq": 1,
        "iteration.total_count": 2,
        "iteration.measure_group": 1,
        "iteration.measure_group_count": 2,
        "iteration.interval": 1,
        "iteration.interval_count": 1,
        "iteration.interval_start": "2020-01-01",
        "iteration.interval_end": "2020-01-31",
        "iteration.duration_s": 13.0,
        "iteration.projected_completion": "2026-12-03T15:00:30+00:00",
    }
    # No projected completion is logged after the final iteration
    assert "iteration.projected_completion" not in records[4]["attributes"]

    # Children are also tagged with the iteration they belong to
    assert {
        k: v for k, v in records[6]["attributes"].items() if k.startswith("iteration.")
    } == {
        "iteration.seq": 2,
        "iteration.measure_group": 2,
        "iteration.interval": 1,
        "iteration.interval_start": "2020-01-01",
        "iteration.interval_end": "2020-01-31",
    }


def test_parse_logs_measures_error_mid_iteration():
    log = make_log(
        """
        [info   ] Compiling measure definitions from measures.py
        [info   ] Calculating measures: 1 measure group(s); 2 total iterations
        [info   ] Starting iteration 1 / 2; group 1 / 1; interval 1 / 2; start 2020-01-01; end 2020-01-31
        [info   ] Running query 001 / 001
        [info   ] SQL:
                  CREATE TABLE #tmp_1 (patient_id BIGINT)
        [info   ] Finished running query 001 / 001 (duration=0.01)
        [info   ] Finished iteration 1 / 2; group 1 / 1; interval 1 / 2; start 2020-01-01; end 2020-01-31; total time 5.0s
        [info   ] Projected completion: 2026-12-03T15:00:10+00:00
        [info   ] Starting iteration 2 / 2; group 1 / 1; interval 2 / 2; start 2020-02-01; end 2020-02-29
        [info   ] Running query 001 / 001
        [info   ] SQL:
                  CREATE TABLE #tmp_2 (patient_id BIGINT)
        Traceback (most recent call last):
          File "ehrql/main.py", line 1, in <module>
        sqlalchemy.exc.OperationalError: database went away
        """
    )
    records = list(parse_logs(log))

    assert summarise(records) == [
        ("compile", "15:00:00", "15:00:02", None, None),
        ("measures_iteration", "15:00:02", "15:00:07", "iteration.1", None),
        ("create_table", "15:00:03", "15:00:07", None, "iteration.1"),
        # The unfinished iteration ends when its last child does
        ("measures_iteration", "15:00:09", "15:00:13", "iteration.2", None),
        ("create_table", "15:00:10", "15:00:13", None, "iteration.2"),
    ]
    # We have all the details of the unfinished iteration from its start log, but no
    # duration
    assert records[3]["attributes"] == {
        "iteration.success": False,
        "iteration.seq": 2,
        "iteration.total_count": 2,
        "iteration.measure_group": 1,
        "iteration.measure_group_count": 1,
        "iteration.interval": 2,
        "iteration.interval_count": 2,
        "iteration.interval_start": "2020-02-01",
        "iteration.interval_end": "2020-02-29",
    }
    # The exception belongs to the query that was running when it was raised
    assert records[3]["events"] == []
    assert records[4]["attributes"]["query.success"] is False
    assert records[4]["events"][0]["attributes"]["exception.type"] == (
        "sqlalchemy.exc.OperationalError"
    )


def test_parse_logs_measures_error_before_first_query_in_iteration():
    log = make_log(
        """
        [info   ] Compiling measure definitions from measures.py
        [info   ] Calculating measures: 1 measure group(s); 1 total iterations
        [info   ] Starting iteration 1 / 1; group 1 / 1; interval 1 / 1; start 2020-01-01; end 2020-01-31
        Traceback (most recent call last):
          File "ehrql/main.py", line 1, in <module>
        ValueError: something went wrong
        """
    )
    records = list(parse_logs(log))

    # With no queries in the iteration, the exception belongs to the iteration itself,
    # which ends when the exception is raised
    assert summarise(records) == [
        ("compile", "15:00:00", "15:00:02", None, None),
        ("measures_iteration", "15:00:02", "15:00:03", "iteration.1", None),
    ]
    iteration = records[1]
    assert iteration["attributes"]["iteration.success"] is False
    assert iteration["events"][0]["attributes"]["exception.type"] == "ValueError"


def test_parse_logs_measures_timeout():
    log = make_log(
        """
        [info   ] Compiling measure definitions from measures.py
        [info   ] Calculating measures: 1 measure group(s); 100 total iterations
        [info   ] Starting iteration 12 / 100; group 1 / 1; interval 12 / 100; start 2020-12-01; end 2020-12-31
        [info   ] Running query 001 / 001
        [info   ] SQL:
                  CREATE TABLE #tmp_1 (patient_id BIGINT)
        [info   ] Finished running query 001 / 001 (duration=0.01)
        [info   ] Finished iteration 12 / 100; group 1 / 1; interval 12 / 100; start 2020-12-01; end 2020-12-31; total time 5.0s
        [info   ] Projected completion: 2026-12-04T15:00:00+00:00
        Traceback (most recent call last):
          File "ehrql/main.py", line 1, in <module>
        ehrql.exceptions.MeasuresTimeout: Generating measures exceeded 259200.0s time limit.
        """
    )
    records = list(parse_logs(log))

    assert summarise(records) == [
        ("compile", "15:00:00", "15:00:02", None, None),
        ("measures_iteration", "15:00:02", "15:00:07", "iteration.12", None),
        ("create_table", "15:00:03", "15:00:07", None, "iteration.12"),
    ]
    # A timeout is raised at the end of an iteration, so it belongs to that iteration
    iteration = records[1]
    assert iteration["attributes"]["iteration.success"] is False
    assert iteration["events"][0]["attributes"]["exception.type"] == (
        "ehrql.exceptions.MeasuresTimeout"
    )


def test_parse_logs_measures_from_older_ehrql_version():
    # Older versions of ehrQL don't log the start and end of each iteration, so the
    # queries are left as they are rather than wrapped in iterations
    log = make_log(
        """
        [info   ] Compiling measure definitions from measures.py
        [info   ] Generating measures data
        [info   ] Running query 001 / 002
        [info   ] SQL:
                  CREATE TABLE #tmp_1 (patient_id BIGINT)
        [info   ] Finished running query 001 / 002 (duration=0.01)
        [info   ] Running query 001 / 002
        [info   ] SQL:
                  CREATE TABLE #tmp_2 (patient_id BIGINT)
        [info   ] Finished running query 001 / 002 (duration=0.01)
        """
    )

    records = list(parse_logs(log))

    assert [(r["name"], r.get("id"), r.get("parent_id")) for r in records] == [
        ("compile", None, None),
        ("create_table", None, None),
        ("create_table", None, None),
    ]
    assert "compile.measure_group_count" not in records[0]["attributes"]
