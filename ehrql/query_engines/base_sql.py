import datetime
import enum
import logging
import secrets
import time
from functools import cached_property
from types import NoneType

import sqlalchemy
import sqlalchemy.engine.interfaces
from sqlalchemy import distinct
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BindParameter
from sqlalchemy.sql.functions import Function as SQLFunction
from sqlalchemy.sql.visitors import replacement_traverse

from ehrql.backends.base import DefaultSQLBackend, MappedTable, QueryTable
from ehrql.metadata import metadata_to_list
from ehrql.query_model.nodes import (
    AggregateByPatient,
    Case,
    Dataset,
    Filter,
    Function,
    InlinePatientTable,
    Position,
    SelectColumn,
    SelectPatientTable,
    SelectTable,
    Sort,
    Value,
    get_domain,
    get_series_type,
    get_sorts,
    get_table_and_filters,
    has_many_rows_per_patient,
)
from ehrql.query_model.transforms import (
    Coalesce,
    FixedValueMap,
    PickOneRowPerPatientWithColumns,
    apply_transforms,
)
from ehrql.sqlalchemy_types import type_from_python_type
from ehrql.utils import log_utils
from ehrql.utils.functools_utils import singledispatchmethod_with_cache
from ehrql.utils.itertools_utils import iter_flatten
from ehrql.utils.sequence_utils import ordered_set
from ehrql.utils.sqlalchemy_query_utils import (
    CorrelatedScalarSelect,
    GeneratedTable,
    InsertMany,
    add_comment_to_query,
    add_setup_and_cleanup_queries,
    clause_as_str,
    format_as_sql_comment,
    get_comment,
    is_predicate,
    iterate_unique,
)

from .base import BaseQueryEngine


log = logging.getLogger()


PLACEHOLDER_PATIENT_ID = sqlalchemy.column("PLACEHOLDER_PATIENT_ID")


class BaseSQLQueryEngine(BaseQueryEngine):
    # We annotate results queries with their "query_type" which serves as a hint to the
    # fetching code as to how best to fetch these results
    class QueryType(enum.Enum):
        PATIENT_LEVEL = "patient_level"
        EVENT_LEVEL = "event_level"
        AGGREGATED = "aggregated"

    sqlalchemy_dialect: sqlalchemy.engine.interfaces.Dialect

    global_unique_id: str
    counter = 0
    population_table = None
    # The maximum length of a multi-valued parameter (as used in `x IN (y)` queries)
    # before we restructure the query to use a temporary table to hold the parameters.
    # The default is chosen pretty much arbitrarily: Cohort Extractor _always_ used
    # temporary tables for these kinds of query but that seems a bit unncessary for
    # small lists.
    max_multivalue_param_length = 32
    # Where we have a mapping of one set of fixed values to another (say clinical codes
    # to categories) we have choice whether to use a CASE expression or break the
    # mapping into a temporary table. The former is faster for small mappings and the
    # latter for large. This cutoff was chosen after some back-and-forth with an LLM. It
    # doesn't have to be perfect and anything between 10 and 50 is probably reasonable.
    min_mapping_table_length = 20
    # Attempt to split results queries which join across more than this number of tables
    # into multiple smaller joins of no more than this size. On MSSQL at least, this
    # seems to result in a massive performance improvement in some cases. The current
    # value was picked as being sort-of-vaguely-sensible-looking.
    max_join_count = 16
    # Name of the database schema in which to create temporary tables (may not be
    # relevant to all query engines)
    temp_table_schema = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.backend:
            self.backend = DefaultSQLBackend(self.__class__, environ=self.environ)
        # Set a unique ID to support generating globally unique names, usually for
        # temporary tables. For debugging purposes it's useful to be able to set a
        # predictable value here so we allow an override.
        if unique_id := self.environ.get("EHRQL_GLOBAL_UNIQUE_ID"):
            # The "x" prefix here means custom values can never match generated ones,
            # which feels like good hygiene
            self.global_unique_id = f"x{unique_id}"
        else:
            # Otherwise generate our own unique value – the timestamp is not strictly
            # necessary but can help with debugging and manual cleanup
            self.global_unique_id = (
                f"{datetime.datetime.now(datetime.UTC):%Y%m%d_%H%M}"
                f"_{secrets.token_hex(6)}"
            )
        self.max_multivalue_param_length = int(
            self.environ.get(
                "EHRQL_MAX_MULTIVALUE_PARAM_LENGTH", self.max_multivalue_param_length
            )
        )
        self.min_mapping_table_length = int(
            self.environ.get(
                "EHRQL_MIN_MAPPING_TABLE_LENGTH", self.min_mapping_table_length
            )
        )
        self.max_join_count = int(
            self.environ.get("EHRQL_MAX_JOIN_COUNT", self.max_join_count)
        )
        self.temp_table_schema = self.backend.modify_temp_table_schema(
            self.temp_table_schema, self.dsn, self.environ
        )

    def get_next_id(self):
        # Support generating names unique within this session
        self.counter += 1
        return self.counter

    def grouping_id(self, *columns):
        return sqlalchemy.func.grouping_id(*columns).label("grp_id")

    def get_measure_queries(self, grouped_sum, results_query):
        """
        Return the SQL queries to fetch the results for a GroupedSum representing
        a collection of measures that share a denominator.
        A GroupedSum contains:
        - denominator: a single column to sum over
        - numerator: a tuple of columns to sum over, grouped by their respective
        - group_bys: a tuple of tuples of columns to group each numerator by

        results_query is the result of calling get_results_queries on the dataset that
        the measures will aggregate over.

        Uses GROUPING SETS to combine multiple group by clauses into one
        GROUP BY, meaning that we can query all the measures in one go.
        We add the numerator and denominator queries for all measures,
        and then group by the grouping set for each measure.
        A GROUPING ID on all the group by columns allows us to identify which
        grouping level applies to each row.
        https://learn.microsoft.com/en-us/sql/t-sql/queries/select-group-by-transact-sql?view=sql-server-ver16
        """
        # build the sum queries for all sum over columns, with the (shared) denominator first
        # Denominators can be large, so cast to bigint to avoid overflow errors in SUM
        all_sum_overs = [
            sqlalchemy.func.sum(
                results_query.c[grouped_sum.denominator].cast(sqlalchemy.BigInteger)
            ).label("den"),
            *[
                sqlalchemy.func.sum(results_query.c[numerator]).label(
                    f"num_{numerator}"
                )
                for numerator in grouped_sum.numerators
            ],
        ]
        # dict of column name to column select query for each group by column,
        # maintaining the order of the columns
        all_group_by_cols = {
            col_name: results_query.c[col_name]
            for col_name in ordered_set(iter_flatten(grouped_sum.group_bys.keys()))
        }
        grouping_sets = [
            sqlalchemy.tuple_(*[all_group_by_cols[col_name] for col_name in group_by])
            for group_by in grouped_sum.group_bys
        ]

        if not all_group_by_cols:
            measures_query = sqlalchemy.select(
                *all_sum_overs,
            )
        else:
            measures_query = sqlalchemy.select(
                *all_sum_overs,
                *all_group_by_cols.values(),
                self.grouping_id(*all_group_by_cols.values()),
            ).group_by(sqlalchemy.func.grouping_sets(*grouping_sets))

        # Aggregating over an empty population still returns a single row of NULL sums
        # if there's no GROUP BY, or (on some databases) for the empty grouping set.
        # Exclude those so if the population is empty, we never return any rows.
        measures_query = measures_query.having(sqlalchemy.func.count() > 0)

        return [measures_query._annotate({"query_type": self.QueryType.AGGREGATED})]

    def get_results_queries(self, dataset):
        """
        Return the SQL queries to fetch the results for `dataset`

        Note that these queries might make use of intermediate tables. The SQL queries
        needed to create these tables and clean them up can be retrieved by passing the
        list of queries through `add_setup_and_cleanup_queries`.
        """
        assert isinstance(dataset, Dataset)
        dataset = self.backend.modify_dataset(dataset)
        dataset = apply_transforms(dataset)

        # Generate a table containing the IDs all of patients matching the population
        # definition
        population_expression = self.get_predicate(dataset.population)
        select_patient_id = self.select_patient_id_for_population(population_expression)
        population_query = select_patient_id.where(population_expression)
        population_query = apply_patient_joins(population_query)
        population_table = self.reify_query(population_query)
        # Store a reference to the population table so that we can use it while
        # generating the variable expressions below
        self.population_table = population_table

        dataset_query = self.add_variables_to_query(
            sqlalchemy.select(population_table.c.patient_id),
            dataset.variables,
            query_type=self.QueryType.PATIENT_LEVEL,
        )

        # Attempt to address performance issues with very large joins by splitting them
        # into multiple smaller ones
        dataset_query = self.replace_single_join_with_multiple(
            dataset_query, self.max_join_count
        )

        other_queries = [
            self.add_variables_to_query(
                self.get_select_query_for_node_domain(frame),
                frame.members,
                query_type=self.QueryType.EVENT_LEVEL,
            )
            for frame in dataset.events.values()
        ]

        # We use an instance variable to store the population table in order to avoid
        # having to thread it through all our `get_sql`/`get_table` method calls. But
        # this means that we can't safely re-use cached values across different calls to
        # `get_query()` because the same query node may now generate different SQL
        # depending on the population of the query to which it belongs. So we have to
        # reset the caches and the population table reference.
        self.population_table = None
        self.get_sql.cache_clear()
        self.get_table.cache_clear()

        if dataset.measures:
            assert not other_queries, (
                "Measures queries can only be applied to a single results table"
            )
            return self.get_measure_queries(
                dataset.measures, self.reify_query(dataset_query)
            )
        return [dataset_query, *other_queries]

    def add_variables_to_query(self, query, variables, query_type):
        # We're relying on this shared population table reference to apply the
        # population condition to any event-level queries below. If this ever changes
        # we'll need to do something else to ensure that event-level queries only
        # include patients in the population.
        assert self.population_table is not None

        variable_expressions = {
            name: self.get_expr(definition) for name, definition in variables.items()
        }
        query = query.add_columns(
            *[expr.label(name) for name, expr in variable_expressions.items()]
        )
        query = apply_patient_joins(query)
        query = query._annotate({"query_type": query_type})
        return query

    def replace_single_join_with_multiple(self, query, target_join_count):
        """
        Given a results query (which often involve joining over a large number of
        temporary tables) restructure it into a series of smaller joins, each written to
        a temporary table, and then a final join to bring the results together.
        Empirically, this performs significantly better on MSSQL than trying to do a
        single large join.
        """
        sub_joins = split_joins(query, target_join_count)
        if len(sub_joins) == 1:
            # If there's only a single sub-join then there's no point adding the
            # indirection: we may as well use the original query unchanged
            return query

        sub_tables = [self.reify_query(sub_join) for sub_join in sub_joins]
        key_to_column = {
            column.key: column
            for sub_table in sub_tables
            for column in sub_table.columns
        }
        combined_query = sqlalchemy.select(
            *[key_to_column[col.key] for col in query.selected_columns]
        )
        # Note that it's possible for the combined query to itself exceed the target
        # join count. We _could_ recursively split it up, but I don't think it's worth
        # it because the combined query is so simple (it's just directly selecting
        # pre-calculated values with no other logic) that even a largish one will
        # hopefully be OK.
        combined_query = apply_patient_joins(combined_query)
        # Copy over any annotations on the original query
        combined_query = combined_query._annotate(query._annotations)
        return combined_query

    def select_patient_id_for_population(self, population_expression):
        """
        Return a SELECT query which selects all the patient_ids that _might_ be included
        in the population (the WHERE clause later will filter this down to just those which
        should actually be included)

        This needs to cover, at a minimum, all patient_ids included in all tables
        referenced in the population expression. But including more won't affect the
        correctness of the result, so the only consideration here is performance.

        TODO: Give backends a mechanism for marking certain tables as containing all
        available patient_ids. We could then use such tables if available rather than
        messing around with UNIONS.
        """
        # Get all the tables needed to evaluate the population expression and select
        # patients IDs from each one
        tables = get_patient_id_tables(population_expression)
        id_selects = [
            sqlalchemy.select(table.c.patient_id.label("patient_id"))
            for table in tables
        ]
        if len(id_selects) > 1:
            # Create a table which contains the union of all these IDs. (Note UNION
            # rather than UNION ALL so we don't get duplicates.)
            all_ids_table = self.reify_query(sqlalchemy.union(*id_selects))
            return sqlalchemy.select(all_ids_table.c.patient_id)
        elif len(id_selects) == 1:
            # If there's only one table then we have to use DISTINCT rather than UNION
            # to remove duplicates
            distinct_ids_table = self.reify_query(id_selects[0].distinct())
            return sqlalchemy.select(distinct_ids_table.c.patient_id)
        else:
            # Gracefully handle the degenerate case where the population expression
            # doesn't reference any tables at all. Our validation rules ensure that such
            # an expression will never evaluate True so the population will always be
            # empty. But we can at least return an empty result, rather than blowing up.
            return sqlalchemy.select(sqlalchemy.literal(0).label("patient_id"))

    # Some databases care about the distinction between "predicates" (expressions which
    # are guaranteed boolean-typed by virtue of their syntax) and other forms of
    # expression. As these are semantically equivalent we can transform from one to the
    # other, we just need to know which one we're expecting in a context.
    def get_expr(self, node):
        sql = self.get_sql(node)
        return self.predicate_to_expression(sql) if is_predicate(sql) else sql

    def get_predicate(self, node):
        sql = self.get_sql(node)
        return self.expression_to_predicate(sql) if not is_predicate(sql) else sql

    def predicate_to_expression(self, sql):
        # Using the expression twice in the CASE statement is a bit inelegant, but I
        # can't immediately think of another way of doing this which preserves the
        # nullability of the expression (which `case((sql, True), else_=False)` doesnt'
        # do).
        return sqlalchemy.case((sql, True), (~sql, False))

    def expression_to_predicate(self, sql):
        return operators.eq(sql, True)

    # Without caching here we emit unnecessarily verbose and duplicative SQL because any
    # nodes which generate CTEs or temporary tables end up generating new ones each time
    # they're referenced — we want to generate them only once and then reuse them
    @singledispatchmethod_with_cache
    def get_sql(self, node):
        assert False, f"Unhandled node: {node}"

    @get_sql.register(NoneType)
    def get_sql_null(self, node):
        return None

    @get_sql.register(Value)
    def get_sql_value(self, node):
        if isinstance(node.value, frozenset):
            value = tuple(self.convert_value(v) for v in node.value)
        else:
            value = self.convert_value(node.value)
        return sqlalchemy.literal(value)

    def convert_value(self, value):
        if hasattr(value, "_to_primitive_type"):
            return value._to_primitive_type()
        else:
            return value

    @get_sql.register(Function.EQ)
    def get_sql_eq(self, node):
        return operators.eq(self.get_expr(node.lhs), self.get_expr(node.rhs))

    @get_sql.register(Function.NE)
    def get_sql_ne(self, node):
        return operators.ne(self.get_expr(node.lhs), self.get_expr(node.rhs))

    @get_sql.register(Function.IsNull)
    def get_sql_is_null(self, node):
        return operators.is_(self.get_expr(node.source), None)

    @get_sql.register(Function.In)
    def get_sql_in(self, node):
        if isinstance(node.rhs, Value):
            return self.get_sql_in_value(node)
        elif isinstance(node.rhs, AggregateByPatient.CombineAsSet):
            return self.get_sql_in_combine_as_set(node)
        else:
            assert False, f"Unhandled node type {type(node.rhs)}: {node.rhs}"

    def get_sql_in_value(self, node):
        lhs = self.get_expr(node.lhs)
        if len(node.rhs.value) == 0:
            # Special case handling for empty lists: ehrQL (like SQL) considers the
            # expression `x IN (<empty list)` to be FALSE under all circumstances, even
            # when `x` is NULL. Empty list expressions aren't valid in all databases and
            # although SQLAlchemy works around this for us it's cleaner just to return
            # constant FALSE here.
            return sqlalchemy.literal(False)
        else:
            rhs = self.get_expr_for_multivalued_param(node.rhs)
            return lhs.in_(rhs)

    def get_expr_for_multivalued_param(self, node):
        assert isinstance(node.value, frozenset)
        if len(node.value) <= self.max_multivalue_param_length:
            return self.get_expr(node)
        else:
            rows = frozenset((value,) for value in node.value)
            table = self.get_table(rows)
            return sqlalchemy.select(table.columns[0])

    def get_sql_in_combine_as_set(self, node):
        # Start by constructing a query for the RHS series
        query = self.get_select_query_for_node_domain(node.rhs.source)
        value_expr = self.get_expr(node.rhs.source).label("value")
        query = query.add_columns(value_expr)
        # ehrQL's semantics require that we filter out any NULL values here
        query = query.where(value_expr.is_not(None))
        query = apply_patient_joins(query)
        # TODO: This is the first time we're reifying a query which isn't one-row-per-
        # patient and this means that our assumptions about the best indexing strategy here
        # (e.g. creating an MSSQL clustered index on `patient_id`) no longer hold. This
        # isn't a disaster performance-wise, but we should think about how to make
        # things more efficient here.
        table = self.reify_query(query)
        # Create a correlated subquery which means that each patient's row is compared
        # with just the values for that patient, not all the values in the table.  This
        # requires referencing the patient_id column of the outer query, but we don't
        # yet know what this is so we use a placeholder column reference which can get
        # replaced later (see `replace_placeholder_references()`).
        rhs = (
            sqlalchemy.select(table.c.value)
            .where(table.c.patient_id == PLACEHOLDER_PATIENT_ID)
            # Tell SQLAlchemy that the patient ID table should be correlated (because we
            # don't yet have a reference to this table we have to do this backwards by
            # telling to correlate everything _except_ the other table).
            .correlate_except(table)
        )
        lhs = self.get_expr(node.lhs)
        return lhs.in_(rhs)

    @get_sql.register(Function.Not)
    def get_sql_not(self, node):
        return sqlalchemy.not_(self.get_predicate(node.source))

    @get_sql.register(Function.And)
    def get_sql_and(self, node):
        return sqlalchemy.and_(
            self.get_predicate(node.lhs), self.get_predicate(node.rhs)
        )

    @get_sql.register(Function.Or)
    def get_sql_or(self, node):
        return sqlalchemy.or_(
            self.get_predicate(node.lhs), self.get_predicate(node.rhs)
        )

    @get_sql.register(Function.LT)
    def get_sql_lt(self, node):
        return operators.lt(self.get_expr(node.lhs), self.get_expr(node.rhs))

    @get_sql.register(Function.LE)
    def get_sql_le(self, node):
        return operators.le(self.get_expr(node.lhs), self.get_expr(node.rhs))

    @get_sql.register(Function.GT)
    def get_sql_gt(self, node):
        return operators.gt(self.get_expr(node.lhs), self.get_expr(node.rhs))

    @get_sql.register(Function.GE)
    def get_sql_ge(self, node):
        return operators.ge(self.get_expr(node.lhs), self.get_expr(node.rhs))

    @get_sql.register(Function.Negate)
    def get_sql_negate(self, node):
        return operators.neg(self.get_expr(node.source))

    @get_sql.register(Function.Absolute)
    def get_sql_absolute(self, node):
        source_expr = self.get_expr(node.source)
        return SQLFunction("ABS", source_expr, type_=source_expr.type)

    @get_sql.register(Function.Add)
    def get_sql_add(self, node):
        return operators.add(self.get_expr(node.lhs), self.get_expr(node.rhs))

    @get_sql.register(Function.Subtract)
    def get_sql_subtract(self, node):
        return operators.sub(self.get_expr(node.lhs), self.get_expr(node.rhs))

    @get_sql.register(Function.Multiply)
    def get_sql_multiply(self, node):
        return operators.mul(self.get_expr(node.lhs), self.get_expr(node.rhs))

    @get_sql.register(Function.TrueDivide)
    def get_sql_truedivide(self, node):
        lhs = self.get_expr(node.lhs)
        rhs = self.get_expr(node.rhs)
        # To ensure TrueDiv behaviour cast one to float if both args are ints
        if not isinstance(lhs.type, sqlalchemy.Float) and not isinstance(
            rhs.type, sqlalchemy.Float
        ):
            lhs = sqlalchemy.cast(lhs, sqlalchemy.Float)
        return self.truedivide(lhs, rhs)

    def truedivide(self, lhs, rhs):
        return lhs / rhs

    @get_sql.register(Function.FloorDivide)
    def get_sql_floordivide(self, node):
        float_result = self.get_sql_truedivide(node)
        return sqlalchemy.cast(SQLFunction("FLOOR", float_result), sqlalchemy.Integer)

    @get_sql.register(Function.Power)
    def get_sql_power(self, node):
        lhs = self.get_expr(node.lhs)
        rhs = self.get_expr(node.rhs)
        return self.power(lhs, rhs)

    def power(self, lhs, rhs):
        return sqlalchemy.case(
            (sqlalchemy.and_(lhs == 0, rhs < 0), None),
            (sqlalchemy.and_(lhs < 0, rhs % 1 != 0), None),
            else_=sqlalchemy.cast(SQLFunction("POW", lhs, rhs), sqlalchemy.Float),
        )

    def cast_numeric_to_int(self, value):
        return sqlalchemy.cast(value, sqlalchemy.Integer)

    def cast_bool_to_int(self, value):
        return sqlalchemy.cast(value, sqlalchemy.Integer)

    @get_sql.register(Function.CastToInt)
    def get_sql_cast_to_int(self, node):
        source_type = get_series_type(node.source)
        source_expr = self.get_expr(node.source)
        if source_type is bool:
            return self.cast_bool_to_int(source_expr)
        else:
            return self.cast_numeric_to_int(source_expr)

    @get_sql.register(Function.CastToFloat)
    def get_sql_cast_to_float(self, node):
        return sqlalchemy.cast(self.get_expr(node.source), sqlalchemy.Float)

    @get_sql.register(Function.StringContains)
    def get_sql_string_contains(self, node):
        # Note: SQLAlchemy uses forward slash rather than backslash as its default
        # escape character (perhaps to avoid complications with nested escaping?) so we
        # follow its lead here
        haystack = self.get_expr(node.lhs)
        needle = self.get_expr(node.rhs)
        # Where the needle is a string literal (as it most often will be) we can avoid
        # some convoluted SQL by doing the escaping and wildcard wrapping in Python
        if isinstance(needle, BindParameter):
            escaped_needle = (
                needle.value.replace("/", "//").replace("%", "/%").replace("_", "/_")
            )
            return haystack.like(f"%{escaped_needle}%", escape="/")
        else:
            escaped_needle = self.string_replace(needle, "/", "//")
            escaped_needle = self.string_replace(escaped_needle, "%", "/%")
            escaped_needle = self.string_replace(escaped_needle, "_", "/_")
            return haystack.contains(escaped_needle, escape="/")

    def string_replace(self, value, pattern, replacement):
        return SQLFunction(
            "REPLACE", value, pattern, replacement, type_=sqlalchemy.String
        )

    @get_sql.register(Function.YearFromDate)
    def get_sql_year_from_date(self, node):
        return self.get_date_part(self.get_expr(node.source), "YEAR")

    @get_sql.register(Function.MonthFromDate)
    def get_sql_month_from_date(self, node):
        return self.get_date_part(self.get_expr(node.source), "MONTH")

    @get_sql.register(Function.DayFromDate)
    def get_sql_day_from_date(self, node):
        return self.get_date_part(self.get_expr(node.source), "DAY")

    @get_sql.register(Function.DateDifferenceInDays)
    def get_sql_date_difference_in_days(self, node):
        return self.date_difference_in_days(
            self.get_expr(node.lhs), self.get_expr(node.rhs)
        )

    def date_difference_in_days(self, end, start):
        raise NotImplementedError()

    @get_sql.register(Function.DateDifferenceInYears)
    def get_sql_date_difference_in_years(self, node):
        return self.date_difference_in_years(
            self.get_expr(node.lhs), self.get_expr(node.rhs)
        )

    def date_difference_in_years(self, end, start):
        year_diff = self.get_date_part(end, "YEAR") - self.get_date_part(start, "YEAR")
        month_diff = self.get_date_part(end, "MONTH") - self.get_date_part(
            start, "MONTH"
        )
        day_diff = self.get_date_part(end, "DAY") - self.get_date_part(start, "DAY")
        # The CASE condition below detects the situation where the end day-of-year is
        # earlier than the start day-of-year. In such cases we need to subtract one from
        # the year delta to give the number of whole years that has elapsed between the
        # two dates.
        #
        # The most obvious way to determine this duplicates calls to the "get month"
        # function:
        #
        #     end_month < start_month OR (end_month == start_month AND end_day < start_day)
        #
        # or equivalently:
        #
        #     month_diff < 0 OR (month_diff == 0 AND day_diff < 0)
        #
        # However this expression has a simplified form that takes advantage of the fact
        # that `day_diff` has a maximum magnitude of `30`:
        #
        #     month_diff * -31 > day_diff
        #
        # To satisfy yourself that these expressions are equivalent, consider this truth
        # table:
        #
        #      month_diff | day_diff | result
        #     ============|==========|========
        #          +ve    |    any   | false
        #     ------------|----------|--------
        #                 |    +ve   | false
        #                 |----------|--------
        #           0     |     0    | false
        #                 |----------|--------
        #                 |    -ve   | true
        #     ------------|----------|--------
        #          -ve    |    any   | true
        #
        # By inspection, this truth table is correct for both expressions and therefore
        # they are equivalent.
        return year_diff - sqlalchemy.case((month_diff * -31 > day_diff, 1), else_=0)

    @get_sql.register(Function.DateDifferenceInMonths)
    def get_sql_date_difference_in_months(self, node):
        return self.date_difference_in_months(
            self.get_expr(node.lhs), self.get_expr(node.rhs)
        )

    def date_difference_in_months(self, end, start):
        year_diff = self.get_date_part(end, "YEAR") - self.get_date_part(start, "YEAR")
        month_diff = self.get_date_part(end, "MONTH") - self.get_date_part(
            start, "MONTH"
        )
        part_month = self.get_date_part(end, "DAY") < self.get_date_part(start, "DAY")
        return year_diff * 12 + month_diff - sqlalchemy.case((part_month, 1), else_=0)

    def get_date_part(self, date, part):
        raise NotImplementedError()

    @get_sql.register(Function.DateAddDays)
    def get_sql_date_add_days(self, node):
        return self.date_add_days(self.get_expr(node.lhs), self.get_expr(node.rhs))

    def date_add_days(self, date, num_days):
        raise NotImplementedError()

    @get_sql.register(Function.DateAddMonths)
    def get_sql_date_add_months(self, node):
        return self.date_add_months(self.get_expr(node.lhs), self.get_expr(node.rhs))

    def date_add_months(self, date, num_months):
        raise NotImplementedError()

    @get_sql.register(Function.DateAddYears)
    def get_sql_date_add_years(self, node):
        return self.date_add_years(self.get_expr(node.lhs), self.get_expr(node.rhs))

    def date_add_years(self, date, num_years):
        raise NotImplementedError()

    @get_sql.register(Function.ToFirstOfYear)
    def get_sql_to_first_of_year(self, node):
        return self.to_first_of_year(self.get_expr(node.source))

    def to_first_of_year(self, date):
        raise NotImplementedError()

    @get_sql.register(Function.ToFirstOfMonth)
    def get_sql_to_first_of_month(self, node):
        return self.to_first_of_month(self.get_expr(node.source))

    def to_first_of_month(self, date):
        raise NotImplementedError()

    @get_sql.register(Function.MaximumOf)
    def get_sql_maximum_of(self, node):
        aggregate_function = self.aggregate_functions["maximum_of"]
        args = self.get_nary_function_args(node)
        return self.get_aggregate_subquery(aggregate_function, *args).label("greatest")

    @get_sql.register(Function.MinimumOf)
    def get_sql_minimum_of(self, node):
        aggregate_function = self.aggregate_functions["minimum_of"]
        args = self.get_nary_function_args(node)
        return self.get_aggregate_subquery(aggregate_function, *args).label("least")

    @property
    def aggregate_functions(self):
        return {
            "minimum_of": sqlalchemy.func.min,
            "maximum_of": sqlalchemy.func.max,
        }

    def get_aggregate_subquery(self, aggregate_function, columns, return_type):
        raise NotImplementedError()

    def get_nary_function_args(self, node):
        sources = [*node.sources]
        columns = [self.get_expr(s) for s in sources]
        types = {c.type for c in columns}
        return (columns, types.pop())

    @get_sql.register(SelectColumn)
    def get_sql_select_column(self, node):
        table = self.get_table(node.source)
        return table.c[node.name]

    @get_sql.register(Case)
    def get_sql_case(self, node):
        cases = [
            (
                self.get_predicate(condition),
                self.get_expr(value),
            )
            for (condition, value) in node.cases.items()
        ]
        default = self.get_expr(node.default)
        return sqlalchemy.case(*cases, else_=default)

    @get_sql.register(FixedValueMap)
    def get_sql_fixed_value_map(self, node):
        # We can't currently handle explicit NULLs using the subquery approach.
        # Fortunately these don't tend to occur in very large mappings so it shouldn't
        # be too much of a problem in practice.
        if len(node.mapping) < self.min_mapping_table_length or any(
            value is None for value in node.mapping.values()
        ):
            return self.get_sql_fixed_value_map_with_case(node)
        else:
            return self.get_sql_fixed_value_map_with_subquery(node)

    def get_sql_fixed_value_map_with_case(self, node):
        source = self.get_expr(node.source)
        mapping = {
            self.get_expr(key): self.get_expr(value)
            for key, value in node.mapping.items()
        }
        default = self.get_expr(node.default)
        return sqlalchemy.case(mapping, value=source, else_=default)

    def get_sql_fixed_value_map_with_subquery(self, node):
        rows = frozenset(
            (key.value, value.value) for key, value in node.mapping.items()
        )
        mapping_table = self.get_table(rows)
        source = self.get_expr(node.source)
        lookup_query = CorrelatedScalarSelect(
            sqlalchemy.select(mapping_table.c[1])
            .where(mapping_table.c[0] == source)
            .correlate(*source._from_objects)
        )
        if node.default is not None:
            lookup_query = self.coalesce(lookup_query, self.get_expr(node.default))
        return lookup_query

    @get_sql.register(Coalesce)
    def get_sql_coalesce(self, node):
        # The query transform code which constructs Coalesce nodes should ensure that
        # there is always more than one argument
        return self.coalesce(*[self.get_expr(s) for s in node.sources])

    def coalesce(self, value_1, value_2, *other_values):
        # Not all databases support the pointless single-argument coalesce and we want
        # to make it impossible to ever construct these
        return sqlalchemy.func.coalesce(value_1, value_2, *other_values)

    @get_sql.register(AggregateByPatient.Sum)
    def get_sql_sum(self, node):
        return self.aggregate_series_by_patient(node.source, sqlalchemy.func.sum)

    @get_sql.register(AggregateByPatient.Min)
    def get_sql_min(self, node):
        return self.aggregate_series_by_patient(node.source, sqlalchemy.func.min)

    @get_sql.register(AggregateByPatient.Max)
    def get_sql_max(self, node):
        return self.aggregate_series_by_patient(node.source, sqlalchemy.func.max)

    @get_sql.register(AggregateByPatient.Mean)
    def get_sql_mean(self, node):
        return self.aggregate_series_by_patient(node.source, self.calculate_mean)

    def calculate_mean(self, sql_expr):
        return SQLFunction("AVG", sql_expr, type_=sqlalchemy.Float)

    @get_sql.register(AggregateByPatient.CountDistinct)
    def get_sql_count_distinct(self, node):
        return self.coalesce(
            self.aggregate_series_by_patient(node.source, self.count_distinct),
            0,
        )

    @get_sql.register(AggregateByPatient.CountEpisodes)
    def get_sql_count_episodes(self, node):
        query = self.get_select_query_for_node_domain(node.source)
        date_expr = self.get_expr(node.source)
        query = query.where(date_expr.is_not(None))
        # Use a LAG window function to get the previous date to the current one
        previous_date_expr = sqlalchemy.func.lag(date_expr).over(
            partition_by=query.selected_columns.patient_id,
            order_by=date_expr,
        )
        # Get the difference between the two in days
        query = query.add_columns(
            self.date_difference_in_days(date_expr, previous_date_expr).label(
                "date_delta_days"
            )
        )
        query = apply_patient_joins(query)
        subquery = query.alias()
        # Filter the subquery to contain just those deltas which exceed the threshold
        outer_query = sqlalchemy.select(subquery.c.patient_id).where(
            (subquery.c.date_delta_days > node.maximum_gap_days)
            # We also need to include the first row (which has no previous row and hence
            # a delta of NULL) to avoid an off-by-one error
            | subquery.c.date_delta_days.is_(None)
        )
        # Count the number of threshold-exceeding rows for each patient
        return self.coalesce(
            self.apply_sql_aggregation(outer_query, sqlalchemy.func.count("*")),
            0,
        )

    def count_distinct(self, sql_expr):
        return SQLFunction("COUNT", distinct(sql_expr), type_=sqlalchemy.Integer)

    # `Exists` and `Count` are Frame-level (rather than Series-level) aggregations and
    # so have a different implementation. They can operate on both many- and
    # one-row-per-patient frames, and they are never NULL valued.
    @get_sql.register(AggregateByPatient.Exists)
    def get_sql_exists(self, node):
        if has_many_rows_per_patient(node.source):
            query = self.get_select_query_for_node_domain(node.source)
            # We don't need an aggregation function here: we just need all distinct
            # patient_ids
            query = query.distinct()
            query = apply_patient_joins(query)
            table = self.reify_query(query)
        else:
            table = self.get_table(node.source)
        return table.c.patient_id.is_not(None)

    @get_sql.register(AggregateByPatient.Count)
    def get_sql_count(self, node):
        if has_many_rows_per_patient(node.source):
            query = self.get_select_query_for_node_domain(node.source)
            count = self.apply_sql_aggregation(query, sqlalchemy.func.count("*"))
            return self.coalesce(count, 0)
        else:
            table = self.get_table(node.source)
            has_row = table.c.patient_id.is_not(None)
            return sqlalchemy.case((has_row, 1), else_=0)

    def aggregate_series_by_patient(self, source_node, aggregation_func):
        query = self.get_select_query_for_node_domain(source_node)
        aggregation_expr = aggregation_func(self.get_expr(source_node))
        return self.apply_sql_aggregation(query, aggregation_expr)

    def apply_sql_aggregation(self, query, aggregation_expression):
        query = query.add_columns(aggregation_expression.label("value"))
        query = query.group_by(query.selected_columns[0])
        query = apply_patient_joins(query)
        aggregated_table = self.reify_query(query)
        return aggregated_table.c.value

    # The caching here is required for correctness: without it we can generate distinct
    # objects representing the same table and this confuses SQLAlchemy into generating
    # queries with ambiguous table references
    @singledispatchmethod_with_cache
    def get_table(self, node):
        assert False, f"Unhandled node: {node}"

    @get_table.register(SelectTable)
    @get_table.register(SelectPatientTable)
    def get_table_select_table(self, node):
        table_def = self.backend.get_table_definition(node)
        if isinstance(table_def, MappedTable):
            return self.get_table_expression_for_mapped_table(node, table_def)
        elif isinstance(table_def, QueryTable):
            return self.get_table_expression_for_query_table(node, table_def)
        else:
            assert False, f"Unhandled table definition: {table_def!r}"

    def get_table_expression_for_mapped_table(self, node, mapped_table):
        columns = [
            sqlalchemy.Column(
                mapped_table.get_db_column_name("patient_id"),
                key="patient_id",
            ),
        ]
        columns.extend(
            [
                sqlalchemy.Column(
                    mapped_table.get_db_column_name(name),
                    key=name,
                    **self.column_kwargs_for_type(type_),
                )
                for (name, type_) in node.schema.column_types
            ]
        )
        return sqlalchemy.table(
            mapped_table.source_table_name,
            *columns,
            schema=mapped_table.db_schema_name,
        )

    def get_table_expression_for_query_table(self, node, query_table):
        # It's the QueryTable's job to alias the underlying patient join column to
        # `patient_id` (as enforced by tests) so we can always assume that's the column
        # name here
        columns = [sqlalchemy.Column("patient_id")]
        columns.extend(
            sqlalchemy.Column(
                name,
                **self.column_kwargs_for_type(type_),
            )
            for (name, type_) in node.schema.column_types
        )
        query_text = query_table.get_query(self.backend)
        query = sqlalchemy.text(query_text).columns(*columns)
        if query_table.materialize:
            # This looks pointless: we're wrapping a query in a subquery and then
            # selecting from it to get back the original query; however this is what the
            # previous implementation ended up doing and without it we get a mysterious
            # warning from Trino:
            #   SAWarning: Number of columns in textual SQL (2) is smaller than number
            #   of columns requested (1)
            query = sqlalchemy.select(*query.subquery().columns)
            return self.reify_query(query)
        else:
            return query.alias(node.name)

    # We ignore Filter and Sort operations completely at this point in the code and just
    # pass the underlying table reference through. It's only later, when building the
    # SELECT query for a given Frame, that we make use of these. This is in order to
    # mirror the semantics of SQL whereby columns are selected directly from the
    # underlying table and filters and sorts are handled separately using WHERE/ORDER BY
    # clauses.
    @get_table.register(Sort)
    @get_table.register(Filter)
    def get_table_sort_and_filter(self, node):
        return self.get_table(node.source)

    @get_table.register(PickOneRowPerPatientWithColumns)
    def get_table_pick_one_row_per_patient(self, node):
        # The order here is arbitrary but it needs to be stable so that we generate
        # stable SQL and so that the tiebreaker conditions below are consistent
        selected_columns = sorted(node.selected_columns, key=lambda c: c.name)
        selected_column_exprs = [self.get_expr(c) for c in selected_columns]

        sort_conditions = get_sort_conditions(node.source)
        # Add the selected columns as tiebreaker sort conditions to ensure a unique
        # deterministic result in the case of any ties
        # See: ehrql.query_model.transforms.apply_sort_rewrites()
        all_sort_conditions = sort_conditions + selected_columns
        order_clauses = self.get_order_clauses(all_sort_conditions, node.position)
        # Some tiebreakers may have already been included in the sort conditions so
        # remove any duplicates
        order_clauses = remove_redundant_order_clauses(order_clauses)

        query = self.get_select_query_for_node_domain(node.source)
        query = query.add_columns(*selected_column_exprs)
        # Add an extra "row number" column to the query which gives the position of each
        # row within its patient_id partition as implied by the order clauses
        query = query.add_columns(
            sqlalchemy.func.row_number().over(
                partition_by=query.selected_columns[0], order_by=order_clauses
            )
        )

        query = apply_patient_joins(query)

        # Make the above into a subquery and pull out the relevant columns. Note, we're
        # deliberately using a subquery rather than `reify_query()` here as we want the
        # database to have the chance to spot that we're just fetching the first row
        # from each partition and optimise the query.
        subquery = query.alias()
        subquery_columns = list(subquery.columns)
        output_columns = subquery_columns[:-1]
        row_number = subquery_columns[-1]

        # Select the first row for each patient according to the above row numbering
        partitioned_query = sqlalchemy.select(*output_columns).where(row_number == 1)

        return self.reify_query(partitioned_query)

    def get_order_clauses(self, sort_conditions, position):
        order_clauses = [self.get_expr(c) for c in sort_conditions]
        if position == Position.LAST:
            order_clauses = [c.desc() for c in order_clauses]
        return order_clauses

    @get_table.register(InlinePatientTable)
    def get_table_inline_patient_table(self, node):
        # All tables have an implied `patient_id` column which is not explicitly
        # included in the schema
        column_types = [("patient_id", int)] + node.schema.column_types
        columns = [
            sqlalchemy.Column(name, **self.column_kwargs_for_type(col_type))
            for name, col_type in column_types
        ]
        return self.create_inline_table(columns, node.rows)

    @get_table.register(frozenset)
    def get_table_from_rows(self, rows):
        assert rows, "`rows` should never be empty"

        first_row = next(iter(rows))
        column_count = len(first_row)
        column_types = [type(value) for value in first_row]

        converted_rows = [[self.convert_value(value) for value in row] for row in rows]

        values_by_column = [[] for _ in range(column_count)]
        for row in converted_rows:
            assert len(row) == column_count, "Rows must have the same length"
            for i, value in enumerate(row):
                values_by_column[i].append(value)

        columns = [
            sqlalchemy.Column(
                f"col_{i}",
                **self.column_kwargs_for_type(column_type, values=column_values),
            )
            for i, (column_type, column_values) in enumerate(
                zip(column_types, values_by_column)
            )
        ]

        return self.create_inline_table(columns, converted_rows)

    def create_inline_table(self, columns, rows):
        table_name = f"inline_data_{self.get_next_id()}"
        table = GeneratedTable(
            table_name,
            sqlalchemy.MetaData(),
            *columns,
            prefixes=["TEMPORARY"],
            schema=self.temp_table_schema,
        )
        table.setup_queries = [
            sqlalchemy.schema.CreateTable(table),
            InsertMany(table, rows),
            sqlalchemy.schema.CreateIndex(
                sqlalchemy.Index(None, table.c[0], unique=True)
            ),
        ]
        return table

    def column_kwargs_for_type(self, type_, values=None):
        """
        Given a Python type return the arguments needed to configure the corresponding
        SQLAlchemy `Column`

        By default, this is just the `type_` argument but subclasses may need to do
        something more sophisticated here.

        Subclasses may use `_values` (the column's values, if known upfront) to set
        additional constraints.
        E.g., the MSSQL engine uses them to set column lengths in inline tables.
        """
        column_kwargs = {"type_": type_from_python_type(type_)()}
        column_kwargs = self.backend.modify_column_kwargs_for_type(type_, column_kwargs)
        return column_kwargs

    def reify_query(self, query):
        """
        By "reify" we just mean turning a SELECT query into something that can function
        as a table in other SQLAlchemy constructs. There are various ways to do this
        e.g. using `.alias()` to make a sub-query, using `.cte()` to make a Common Table
        Expression, or writing the results of the query to a temporary table.
        """
        raise NotImplementedError()

    def get_select_query_for_node_domain(self, node):
        """
        Given a many-rows-per-patient node, return the SELECT query corresponding to
        domain of that node
        """
        frame = get_domain(node).get_node()
        table_node, conditions = get_table_and_filter_conditions(frame)
        table = self.get_table(table_node)
        where_clauses = [self.get_predicate(condition) for condition in conditions]
        query = sqlalchemy.select(table.c.patient_id.label("patient_id"))
        # If we've already defined the population table (which we will have, other than
        # when we're still in the middle of compiling the population query) then we can
        # add an extra condition to our query which restricts it to just those
        # patient_ids present in the population. Where the query population is a small
        # fraction of the total population in the database this can result in some
        # dramatic speedups. As the fraction of the population increases this
        # improvement diminishes and where the population includes all (or almost all)
        # possible patients including this condition will make things slower. Initial
        # testing seems to show that the speedups are so significant, and the slowdowns
        # rare and mild enough, that this is still a net benefit but we'll need to keep
        # this under review.
        if self.population_table is not None:
            where_clauses.append(
                table.c.patient_id.in_(
                    sqlalchemy.select(self.population_table.c.patient_id)
                )
            )
        if where_clauses:
            query = query.where(sqlalchemy.and_(*where_clauses))
        return query

    def get_queries(self, dataset) -> list[tuple[bool, sqlalchemy.ClauseElement]]:
        """
        Return a sequence of SQLAlchemy queries, each paired with a boolean indicating
        whether that query is expected to return any results e.g

            False, sqlalchemy.text("CREATE TABLE ...")
            False, sqlalchemy.text("INSERT INTO ...")
            True,  sqlalchemy.text("SELECT * FROM ...")
            False, sqlalchemy.text("DROP TABLE ...")

        These are the all the queries required to get the results for the supplied
        dataset definition.
        """
        results_queries = self.get_results_queries(dataset)
        all_queries = add_setup_and_cleanup_queries(results_queries)

        comment = " ".join(metadata_to_list(self.backend.metadata))
        is_results_query = set(results_queries).__contains__
        return [
            (is_results_query(query), add_comment_to_query(query, comment))
            for query in all_queries
        ]

    def get_results_stream(self, dataset):
        queries = self.get_queries(dataset)

        with self.engine.connect() as connection:
            for i, (has_results, query) in enumerate(queries, start=1):
                query_id = f"query {i:03} / {len(queries):03}"
                # Compile the SQL (with any annotated comments) so we can log it.
                # literal_binds=False since we want to log what's actually about to
                # be executed (parameterised), not a display-only literal rendering.
                sql_string = clause_as_str(
                    query, self.engine.dialect, literal_binds=False
                )
                sql_log = log_utils.indent(f"SQL:\n{sql_string.strip()}")

                start_time = time.monotonic()
                if has_results:
                    log.info(f"Fetching results from {query_id}")
                    log.info(sql_log)
                    yield self.RESULTS_START
                    yield from self.execute_query_with_results(
                        connection, query, query_id
                    )
                    duration = time.monotonic() - start_time
                    # Append newlines to make the logs visually parseable
                    log.info(
                        f"Finished fetching results from {query_id} (duration={duration:.2f})\n\n"
                    )
                else:
                    log.info(f"Running {query_id}")
                    log.info(sql_log)
                    self.execute_query_no_results(connection, query, query_id)
                    duration = time.monotonic() - start_time
                    # Append newlines to make the logs visually parseable
                    log.info(
                        f"Finished running {query_id} (duration={duration:.2f})\n\n"
                    )

    def execute_query(self, connection, query, query_id=None):
        return connection.execute(query)

    def execute_query_no_results(self, connection, query, query_id=None):
        self.execute_query(connection, query, query_id=query_id)

    def execute_query_with_results(self, connection, query, query_id=None):
        cursor_result = self.execute_query(connection, query, query_id=query_id)
        try:
            yield from cursor_result
        except Exception:  # pragma: no cover
            # If we hit an error part way through fetching results then we should
            # close the cursor to make it clear we're not going to be fetching any
            # more (only really relevant for the in-memory SQLite tests, but good
            # hygiene in any case)
            cursor_result.close()
            # Make sure the cleanup happens before raising the error
            raise

    @cached_property
    def engine(self):
        # Insert the specific SQLAlchemy dialect we want to use into the dialect
        # registry: this is the dialect the query engine will have been written for and
        # tested with and we don't want to allow global config changes to alter this
        dialect_name = self.sqlalchemy_dialect.__name__
        sqlalchemy.dialects.registry.impls[dialect_name] = self.sqlalchemy_dialect
        engine_url = sqlalchemy.engine.make_url(self.dsn).set(drivername=dialect_name)
        engine = sqlalchemy.create_engine(
            engine_url,
            **self.get_sqlalchemy_execution_options(),
        )
        # The above relies on abusing SQLAlchemy internals so it's possible it will
        # break in future — we want to know immediately if it does
        assert isinstance(engine.dialect, self.sqlalchemy_dialect)
        # Register listener for before_cursor_execute on this specific engine instance,
        # (rather than with the listens_for decorator), so this only affects queries this
        # instance constructs and runs. A normal ehrql invocation only ever builds one query
        # engine (and hence one engine instance), so this is unlikely to matter in production,
        # but tests and local/notebook usage can have several engines coexisting in one
        # process, where a global listener would affect all of them, not just this one, and
        # could result in unexpected behaviour when every engine's queries get sent through
        # the add_comment code.
        sqlalchemy.event.listen(
            engine,
            "before_cursor_execute",
            before_cursor_execute_add_comment,
            retval=True,
        )
        return engine

    def get_sqlalchemy_execution_options(self):
        return {}  # pragma: no cover


def before_cursor_execute_add_comment(
    connection, cursor, statement, parameters, context, executemany
):
    """
    SQLAlchemy `before_cursor_execute` event hook which prepends any comment
    annotated onto the query (via `add_comment_to_query()`) to the compiled SQL text,
    immediately before it's sent to the DBAPI cursor
    """
    comment = get_comment(context.compiled.statement) if context.compiled else None
    if comment:
        # DDL statements are compiled with their own leading newline, so strip it
        # here to avoid a blank line between the comment and the statement
        statement = f"{format_as_sql_comment(comment)}\n{statement.strip()}"
    return statement, parameters


def apply_patient_joins(query):
    """
    Find any table references in `query` which aren't yet part of an explicit JOIN and
    LEFT OUTER JOIN them into the query using the first selected column as the join key

    A core feature of the Query Model/Engine is that we can arbitrarily include data
    from patient-level tables in a query because, in effect, there is always an implicit
    join on `patient_id`. This function makes those implicit joins explicit.
    """
    # Now that we've assembled a complete query we can replace any "placeholder" column
    # references with actual column references
    query = replace_placeholder_references(query)
    # We use the convention that the column to be joined on is always the first selected
    # column. This avoids having to hardcode, or pass around, the name of the column.
    join_key = query.selected_columns[0]
    join_key_name = join_key.key
    # The table referenced by `join_key`, and any tables already explicitly joined with
    # it, will be returned as the first value from the `get_final_froms()` method
    # (because `join_key` is the first column). Any remaining tables which aren't yet
    # explicitly joined on will be returned as additional clauses in the list. The best
    # explanation of SQLAlchemy's behaviour here is probably this:
    # https://docs.sqlalchemy.org/en/14/changelog/migration_14.html#change-4737
    implicit_joins = query.get_final_froms()[1:]
    for table in implicit_joins:
        query = query.join(table, table.c[join_key_name] == join_key, isouter=True)
    return query


def split_joins(query, target_join_count):
    """
    Given a SELECT query in "standard ehrQL form" (i.e. an ID column followed by a
    series of columns drawn from different tables and all joined on ID) split it up into
    a list of smaller queries where each query aims to have no more than the target
    number of tables in its join. Note that it might not always be possible to achieve
    this if a single column is derived from more than the target number of tables.
    """
    # Build a list of all columns, each paired with the set of tables it needs
    column_tables = [
        (column, {t.name for t in sqlalchemy.select(column).get_final_froms()})
        for column in query.selected_columns
    ]
    if len(column_tables) <= 1:
        # If there's nothing in the query but an ID column then there's nothing for the
        # batching code to work on
        return [query]

    # Queries are structured so that the ID column is always the first
    id_column, id_tables = column_tables.pop(0)

    # NOTE: It's possible to improve the efficiency of the batching below (i.e. do the
    # same thing in a smaller number of batches) by re-ordering the columns. However
    # doing so optimally involes a combination of the Bin Packing and Travelling
    # Salesman problems. Given that the way ehrQL is usually written results in columns
    # which share underlying temporary tables being adjacent in the column ordering I
    # think we can get away with doing nothing special at all here. And in any case, the
    # performance wins from splitting the joins up are so huge that it doesn't matter
    # much if we don't split them optimally.

    first_column, first_tables = column_tables.pop(0)
    # Every query batch will need the ID column so we always include that
    current_batch = [id_column, first_column]
    current_tables = id_tables | first_tables

    column_batches = [current_batch]

    for next_column, next_tables in column_tables:
        if (
            # If the next column uses no new tables then always include it in the
            # current batch
            next_tables <= current_tables
            # If it uses some new tables but the total is still within target then
            # include it in the current batch
            or len(next_tables | current_tables) <= target_join_count
        ):
            current_batch.append(next_column)
            current_tables.update(next_tables)
        else:
            # Otherwise start a new batch and put it in that
            current_batch = [id_column, next_column]
            current_tables = id_tables | next_tables
            column_batches.append(current_batch)

    return [
        apply_patient_joins(sqlalchemy.select(*columns)) for columns in column_batches
    ]


def replace_placeholder_references(query):
    # We use the convention that the column to be joined on is always the first selected
    # column. This avoids having to hardcode, or pass around, the name of the column.
    patient_id_column = query.selected_columns[0]

    # Replace any "placeholder" column references with the target column
    def replace(obj):
        if obj is PLACEHOLDER_PATIENT_ID:
            return patient_id_column

    return replacement_traverse(query, {}, replace=replace)


def get_table_and_filter_conditions(frame):
    """
    Given a ManyRowsPerPatientFrame, return a base SelectTable operation and a list of
    filter conditions (or predicates) to be applied
    """
    filters, root_frame = get_table_and_filters(frame)
    return root_frame, [f.condition for f in filters]


def get_sort_conditions(frame):
    """
    Given a sorted frame, return a list of Series which gives the sort order
    """
    # Sort operations are given to us in order of application which is the reverse of
    # order of priority (i.e. the most recently applied sort gives us the primary sort
    # condition) so we reverse them here
    return [s.sort_by for s in reversed(get_sorts(frame))]


def remove_redundant_order_clauses(clauses):
    """
    In a list of clauses like:

        ORDER BY a, b, a, c

    The second `a` is redundant and cannot affect the resulting order
    """
    seen = set()
    result = []
    for clause in clauses:
        # We can't use equality to compare SQLAlchemy elements because it's overloaded.
        # There is a `compare()` method we can use to determine structural equivalence,
        # but compiling to a string is simpler and sufficient for our purposes.
        clause_str = str(clause)
        if clause_str not in seen:
            result.append(clause)
            seen.add(clause_str)
    return result


def get_cyclic_coalescence(columns):
    """
    Given a list of columns, this produces a list of coalescences of all columns with the
    first input to coalesce at each index being the column at the index in the input columns
    """
    # Some SQL engines (sqlite, trino), aggregate functions return NULL if any of the
    # inputs are NULL. This cyclic coalescence allows us to get rid of any null values, but
    # retain valid empty strings.
    # Coalesce returns the first non-null value in a list; by cycling through the list and
    # calling coalesce with each item as the first value, we end up calling the aggregate
    # function only on the non-null values
    # e.g.
    # cols = ["a", "b", None, ""]
    # column_cycles = [
    #   ["a", "b", None, ""],
    #   ["b", None, "", "a"],
    #   [None, "", "a", "b"]
    #   ["", "a", "b", None]
    # ]
    # Calling coalesce on each of these returns ["a", "b", "a", "a"] to be used in the
    # aggregate function
    len_cols = len(columns)
    # if there is only one column in the list, just return it. Coalesce requires at least two
    # arguments
    if len_cols == 1:
        return columns
    column_cycles = [[*columns[i:], *columns[:i]] for i in range(len_cols)]
    return [sqlalchemy.func.coalesce(*c) for c in column_cycles]


def get_patient_id_tables(clause):
    """
    Return a list of all tables referenced in `clause` which have a `patient_id` column
    """
    tables = {}
    for obj in iterate_unique(clause):
        if isinstance(obj, sqlalchemy.ColumnClause):
            if obj.table is not None and "patient_id" in obj.table.columns:
                # Use a dict to collect only unique tables while retaining original
                # order for consistent output
                tables[obj.table] = None
    return list(tables.keys())
