import datetime
import logging
import operator
import time
from collections import defaultdict
from dataclasses import dataclass

from ehrql.exceptions import MeasuresTimeout
from ehrql.measures.measures import Measure, get_all_group_by_columns
from ehrql.query_model.column_specs import ColumnSpec, get_column_spec_from_series
from ehrql.query_model.nodes import (
    Dataset,
    Function,
    GroupedSum,
    Value,
    get_series_type,
)
from ehrql.query_model.transforms import substitute_parameters
from ehrql.utils.itertools_utils import iter_flatten
from ehrql.utils.math_utils import get_grouping_level_as_int
from ehrql.utils.sequence_utils import ordered_set


logger = logging.getLogger(__name__)


def get_measure_results(query_engine, measures, timeout=259200.0):
    # Group measures by denominator and intervals as we'll handle them together
    grouped = defaultdict(list)
    for measure in measures:
        group_id = (measure.denominator, measure.intervals)
        grouped[group_id].append(measure)
    all_group_by_columns = get_all_group_by_columns(measures).keys()

    measure_timer = MeasureTimer.from_grouped(timeout, grouped)
    logger.info(
        "Calculating measures: %i measure group(s); %i total iterations",
        len(grouped),
        measure_timer.num_iterations,
    )
    for measure_group_id, measure_group in enumerate(grouped.values(), start=1):
        calculator = MeasureCalculator(measure_group)
        num_intervals = len(calculator.intervals)
        for interval_id, interval in enumerate(calculator.intervals, start=1):
            measure_timer.start_iteration(
                measure_group_id, interval_id, num_intervals, interval
            )
            results = calculator.get_results_for_interval(query_engine, interval)
            for measure, numerator, denominator, group_dict in results:
                # Given the way results are constructed we should never get a zero-valued or
                # NULL denominator: we should just get no results at all for that measure
                # row
                assert denominator, (
                    f"{denominator!r} denominator in {measure.name} at {interval}"
                )
                if numerator is None:
                    numerator = 0
                ratio = numerator / denominator
                yield (
                    measure.name,
                    interval[0],
                    interval[1],
                    ratio,
                    numerator,
                    denominator,
                    # Return a column for every group used across all measures, even if this
                    # particular measure doesn't use that group
                    *(group_dict.get(name) for name in all_group_by_columns),
                )
            measure_timer.end_iteration()


def get_measure_queries(query_engine, measures):
    """
    Yield all the queries that would be run by `get_measure_results()` above.

    There's almost certainly a better factoring we could do here, but this works for
    now.
    """
    grouped = defaultdict(list)
    for measure in measures:
        group_id = (measure.denominator, measure.intervals)
        grouped[group_id].append(measure)

    for measure_group in grouped.values():
        calculator = MeasureCalculator(measure_group)
        for interval in calculator.intervals:
            dataset = substitute_interval_parameters(
                calculator.placeholder_dataset, interval
            )
            yield from query_engine.get_queries(dataset)


def get_column_specs_for_measures(measures):
    """
    Return the column specifications for a single file containing all measure results
    combined
    """
    return {
        "measure": ColumnSpec(
            str,
            categories=tuple(measure.name for measure in measures),
            nullable=False,
        ),
        "interval_start": ColumnSpec(datetime.date, nullable=False),
        "interval_end": ColumnSpec(datetime.date, nullable=False),
        "ratio": ColumnSpec(float),
        "numerator": ColumnSpec(int),
        "denominator": ColumnSpec(int),
        **{
            name: get_column_spec_from_series(column)
            for name, column in get_all_group_by_columns(measures).items()
        },
    }


def get_table_specs_for_measures(measures):
    """
    Return the table specifications for a collection of files, one per measure,
    containing the measure results
    """
    return {
        measure.name: {
            "interval_start": ColumnSpec(datetime.date, nullable=False),
            "interval_end": ColumnSpec(datetime.date, nullable=False),
            "ratio": ColumnSpec(float),
            "numerator": ColumnSpec(int),
            "denominator": ColumnSpec(int),
            **{
                name: get_column_spec_from_series(column)
                for name, column in measure.group_by.items()
            },
        }
        for measure in measures
    }


class MeasureTimer:
    def __init__(self, timeout, num_iterations, num_measure_groups):
        self.timeout = timeout
        self.num_iterations = num_iterations
        self.num_measure_groups = num_measure_groups
        self.iteration_times = []

    @classmethod
    def from_grouped(cls, timeout, grouped):
        num_iterations = sum([len(intervals) for denominator, intervals in grouped])
        timer = MeasureTimer(timeout, num_iterations, len(grouped))
        timer.start()
        return timer

    @property
    def completed_iterations(self):
        return len(self.iteration_times)

    def start(self):
        self.start_time = time.time()

    def start_iteration(self, measure_group_id, interval_id, num_intervals, interval):
        self.current_iteration_start_time = time.time()
        # Each iteration calculates the measures in one group for one of its intervals
        self.current_iteration_description = (
            f"iteration {len(self.iteration_times) + 1} / {self.num_iterations}; "
            f"group {measure_group_id} / {self.num_measure_groups}; "
            f"interval {interval_id} / {num_intervals}; "
            f"start {interval[0]}; end {interval[1]}"
        )
        logger.info(
            "Starting %s",
            self.current_iteration_description,
        )

    def end_iteration(self):
        now = time.time()
        iteration_time = now - self.current_iteration_start_time
        self.iteration_times.append(iteration_time)
        logger.info(
            "Finished %s; total time %.1fs",
            self.current_iteration_description,
            iteration_time,
        )

        # No need to check timeout if we're done
        if self.completed_iterations == self.num_iterations:
            return

        elapsed_time = now - self.start_time
        projected_time = (
            elapsed_time / self.completed_iterations
        ) * self.num_iterations
        projected_completion_at = datetime.datetime.fromtimestamp(
            self.start_time + projected_time, tz=datetime.UTC
        )
        # This will be the last log before the next iteration, so add linebreaks to
        # help make the log files more readable
        logger.info(
            "Projected completion: %s\n\n",
            projected_completion_at.isoformat(timespec="seconds"),
        )

        self.check_timeout(projected_time)

    def check_timeout(self, projected_time):
        completed_iterations = self.completed_iterations
        if completed_iterations >= 12 and projected_time > self.timeout:
            raise MeasuresTimeout(
                f"Generating measures exceeded {self.timeout}s time limit. "
                f"{completed_iterations} / {self.num_iterations} iterations run; "
                f"max {max(self.iteration_times)}s; "
                f"min {min(self.iteration_times)}s; "
                f"mean {sum(self.iteration_times) / completed_iterations:.1f}s"
            )


@dataclass
class MeasureFetcher:
    measure: Measure
    numerator_index: int
    grouping_level: int


class MeasureCalculator:
    def __init__(self, measures):
        self.denominator = None
        self.intervals = None
        self.population = None
        # column definitions from each measure, keyed in order defined
        # column_0 will always be the denominator
        self.variables = {}
        # lists of numerators, as the column keys in self.variables, in order
        self.numerator_keys = []
        # mapping of group by columns (a tuple of column keys) to numerator keys
        # If there are measures that share group by columns, they can be
        # handled together
        self.group_bys = {}
        # A list of MeasureFetcher instances, holding each measure, plus
        # additional information required for fetching results
        self.measure_fetchers = []

        # All group-by names from the measure definitions, in order (this is the
        # order that values will be returned in each results row)
        self.all_groups = ordered_set(iter_flatten(list(m.group_by) for m in measures))

        for measure in measures:
            self.add_measure(measure)

        grouped_sum = GroupedSum(
            numerators=tuple(self.numerator_keys),
            denominator=list(self.variables.keys())[0],
            group_bys={k: tuple(v) for k, v in self.group_bys.items()},
        )

        self.placeholder_dataset = Dataset(
            population=self.population,
            variables=self.variables,
            events={},
            measures=grouped_sum,
        )

    def get_results_for_interval(self, query_engine, interval):
        # Build the query for this interval by replacing the interval start/end
        # placeholders with actual dates
        dataset = substitute_interval_parameters(self.placeholder_dataset, interval)
        groups_count = len(self.all_groups)

        for table in query_engine.get_results_tables(dataset):
            for row in table:
                # Each row contains values in the order:
                # [denominator, *all_numerators, *all_group_by_columns, grouping_id]
                denominator = row[0]
                if groups_count == 0:
                    grouping_level = 0
                    row = row[1:]
                else:
                    grouping_level = row[-1]
                    row = row[1:-1]

                for fetcher in self.measure_fetchers:
                    # To determine which measure(s) this row applies to, we look at its
                    # grouping level which is a numeric representation of the subset of
                    # all group_bys that are applied to this measure
                    # If its level matches the row's grouping level, values for this measure
                    # should be extracted from the row
                    if fetcher.grouping_level != grouping_level:
                        continue
                    # Extract the numerator for this measure
                    numerator = row[fetcher.numerator_index]
                    groups = row[(len(row) - groups_count) :]
                    group_dict = dict(zip(self.all_groups, groups))
                    yield (fetcher.measure, numerator, denominator, group_dict)

    def add_measure(self, measure):
        # Record denominator and intervals from first measure
        if self.denominator is None:
            self.denominator = measure.denominator
            self.intervals = measure.intervals
            self.population = series_as_bool(self.denominator)
            assert not self.variables
            self.add_variable(series_as_int(measure.denominator))
        else:
            assert measure.denominator == self.denominator
            assert measure.intervals == self.intervals

        numerator_key = self.add_variable(series_as_int(measure.numerator))
        if numerator_key not in self.numerator_keys:
            self.numerator_keys.append(numerator_key)
        group_keys = tuple(
            [self.add_variable(column) for column in measure.group_by.values()]
        )
        self.group_bys.setdefault(group_keys, set()).add(numerator_key)

        self.measure_fetchers.append(
            MeasureFetcher(
                measure=measure,
                numerator_index=self.numerator_keys.index(numerator_key),
                grouping_level=get_grouping_level_as_int(
                    self.all_groups, measure.group_by
                ),
            )
        )

    def add_variable(self, variable):
        # Return the name for `variable` in the variables dict, adding it if not
        # already present
        try:
            return next(k for k, v in self.variables.items() if v == variable)
        except StopIteration:
            index = len(self.variables)
            key = f"column_{index}"
            self.variables[key] = variable
            return key


def series_as_bool(series):
    series_type = get_series_type(series)
    if series_type is bool:
        return series
    elif series_type is int:
        return Function.GT(series, Value(0))
    else:
        assert False


def series_as_int(series):
    series_type = get_series_type(series)
    if series_type is int:
        return series
    elif series_type is bool:
        return Function.CastToInt(series)
    else:
        assert False


def substitute_interval_parameters(dataset, interval):
    return substitute_parameters(
        dataset,
        interval_start_date=interval[0],
        interval_end_date=interval[1],
    )


def split_measure_results_into_tables(results, column_specs, table_specs):
    """
    Takes an interable of combined measure results and splits them into separate
    iterables, one for each measure.

    `column_specs` specifies the format of the data we _have_: the columns used by the
    combined results iterable (we're only interested in the names here, which are given
    by the keys).

    `table_specs` specifies the format of the output we _want_: it's a dict mapping
    output table names (one for each measure) to the column specs which describe them.
    """
    column_indices = {column: i for i, column in enumerate(column_specs.keys())}
    row_fetchers = {}
    for measure_name, measure_column_specs in table_specs.items():
        # Fetch just the columns from the results which are relevant to this measure
        fetcher = operator.itemgetter(
            *(column_indices[column] for column in measure_column_specs)
        )
        # Pair each fetcher with a new empty list to accumulate the rows for that
        # measure
        row_fetchers[measure_name] = (fetcher, [])

    measure_col_index = column_indices["measure"]
    for row in results:
        measure_name = row[measure_col_index]
        fetcher, table = row_fetchers[measure_name]
        table.append(fetcher(row))

    return [table for _, table in row_fetchers.values()]


def combine_measure_tables_as_results(tables, column_specs, table_specs):
    """
    The inverse of `split_measure_results_into_tables`.

    `tables` is an iterable of iterables, one for each measure, whose structure is
    described by `table_specs`.

    The keys of `column_specs` gives us the column names of the output we want to
    produce.
    """
    for table, (table_name, table_spec) in zip(tables, table_specs.items()):
        column_indexes = {column: i for i, column in enumerate(table_spec.keys())}
        column_fetchers = []
        for column_name in column_specs:
            if column_name in column_indexes:
                fetcher = operator.itemgetter(column_indexes[column_name])
            elif column_name == "measure":
                fetcher = lambda _: table_name  # NOQA: E731
            else:
                fetcher = lambda _: None  # NOQA: E731
            column_fetchers.append(fetcher)
        for row in table:
            yield tuple(fetcher(row) for fetcher in column_fetchers)
