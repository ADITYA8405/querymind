"""Validate model-proposed SQL before anything could run it.

The LLM proposes SQL, this module validates it, and the database enforces
permissions. Validation works on SQLGlot's PostgreSQL syntax tree, not on
keywords or substrings (the one token-level check, for MySQL's "LIMIT a, b",
is explained at _uses_comma_limit):

1. Parse with the PostgreSQL dialect; exactly one statement is allowed.
2. The statement must be a query (SELECT or a set operation), and so must
   every CTE body, subquery and set-operation branch (VALUES is also allowed
   there). Nothing anywhere may modify data or state: no DML/DDL, SELECT INTO,
   FOR UPDATE/SHARE, SET, COPY or unparsed commands.
3. Function calls and casts are allowlisted (see ALLOWED_FUNCTIONS). Explicit
   OPERATOR(...) calls, SIMILAR TO, recursive CTEs, quoted function names and
   string literals whose meaning depends on server settings are rejected.
4. Every physical table must be one of the application tables, in the public
   schema. CTE names and subquery aliases are recognised through SQLGlot's
   scopes, so they are not mistaken for tables (and cannot hide one).
5. Columns are resolved against the SQLAlchemy models (via SchemaService) with
   SQLGlot's qualify(). Unknown or ambiguous columns, whole-row references and
   output aliases used where PostgreSQL does not allow them are rejected.
6. The final result is limited to MAX_RESULT_ROWS by editing the LIMIT node.

The only change made to accepted SQL is that LIMIT. The returned SQL is the
validated tree rendered back out: fully qualified ("public"."customers"),
quoted, with stars expanded and comments dropped, so what was checked is what
would run. (GROUP BY may reference an output alias, as PostgreSQL allows; such
references are written out in full.)

What this does NOT do: the row limit caps rows *returned*, not the work the
database does. Joins, sorts and aggregates over large inputs still cost what
they cost, and validation is not a security boundary on its own.

Requirements for the executor (next phase; none of this is implemented here):
- Run validated SQL only, as ValidatedQuery.sql, never the original text.
- Use a dedicated login role with SELECT on the six application tables only:
  no other table privileges, no CREATE on any schema (including public), and
  no membership in pg_read_server_files, pg_write_server_files,
  pg_execute_server_program, pg_signal_backend or other administrative roles.
- In every transaction: start it READ ONLY; SET LOCAL
  standard_conforming_strings = on and verify it (the string checks below
  assume it); SET LOCAL search_path = pg_catalog, so unqualified functions and
  operators cannot resolve to look-alikes (tables are already schema-qualified);
  SET LOCAL statement_timeout, and set work_mem and temp_file_limit for the
  role or transaction.
- Stop fetching after ValidatedQuery.row_limit rows as a second safeguard.
- Escape validation error messages before displaying them in any UI.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import StrEnum

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import OptimizeError, ParseError, SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.tokens import TokenType

from app.core import config
from app.services.schema_service import SchemaService, get_schema_service

logger = logging.getLogger(__name__)

DIALECT = "postgres"
ALLOWED_SCHEMA = "public"
MAX_SQL_LENGTH = 20_000  # characters; generous for analytics, bounds parser work

# --------------------------------------------------------------------------
# Function policy
#
# Even a plain SELECT can call functions with side effects or that reveal
# server details: pg_sleep, pg_read_file, lo_import/lo_export, dblink,
# set_config, nextval/setval, pg_terminate_backend, pg_advisory_lock,
# current_setting, version(), inet_server_addr(), query_to_xml (runs SQL from
# a string), ... So only the functions below are allowed; everything else,
# including any function SQLGlot does not know, is rejected.
#
# Allowed entries are SQLGlot node classes, which already normalise
# PostgreSQL spellings (date_part -> Extract, string_agg -> GroupConcat,
# to_char -> TimeToStr). SQLGlot also models some operators as function
# nodes (AND, OR, CASE), so they are listed too.
# --------------------------------------------------------------------------

ALLOWED_FUNCTIONS: frozenset[type[exp.Func]] = frozenset({
    # operators and conditionals SQLGlot represents as function nodes
    exp.And, exp.Or, exp.Case, exp.If, exp.Cast, exp.Exists,
    exp.Coalesce, exp.Nullif, exp.Greatest, exp.Least,
    # aggregates
    exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Stddev, exp.Variance,
    exp.LogicalAnd, exp.LogicalOr,  # bool_and / bool_or
    exp.GroupConcat,  # string_agg
    exp.PercentileCont, exp.PercentileDisc,
    # window functions
    exp.RowNumber, exp.Rank, exp.DenseRank, exp.PercentRank, exp.CumeDist,
    exp.Ntile, exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue,
    # numeric
    exp.Round, exp.Abs, exp.Ceil, exp.Floor, exp.Trunc, exp.Pow, exp.Sqrt, exp.Sign,
    # text
    exp.Lower, exp.Upper, exp.Length, exp.Trim, exp.Concat, exp.Substring,
    exp.Replace, exp.SplitPart, exp.Left, exp.Right, exp.Initcap, exp.StrPosition,
    # date and time
    exp.TimestampTrunc,  # date_trunc
    exp.Extract,  # extract / date_part
    exp.CurrentDate, exp.CurrentTimestamp,  # current_date, now(), current_timestamp
    exp.Date, exp.DateFromParts,  # date(x), make_date
    exp.TimeToStr, exp.StrToDate,  # to_char, to_date
})

# PostgreSQL functions SQLGlot has no node for (parsed as Anonymous), by name.
# Compared only for unquoted names, which PostgreSQL folds to lower case, so
# AGE(x) is age(x). Quoted names are rejected outright: they are
# case-sensitive ("AGE" is a different function from age), and SQLGlot
# re-renders them in upper case, so "age" would come out as "AGE".
ALLOWED_UNMODELLED_FUNCTIONS = frozenset({"age"})

# Casts may only target plain data types. Casts to reg* types ('x'::regclass)
# look up catalog objects, and casts in general can call conversion functions.
ALLOWED_CAST_TYPES = frozenset({
    exp.DataType.Type.SMALLINT, exp.DataType.Type.INT, exp.DataType.Type.BIGINT,
    exp.DataType.Type.DECIMAL, exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE,
    exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR, exp.DataType.Type.CHAR,
    exp.DataType.Type.BOOLEAN, exp.DataType.Type.DATE, exp.DataType.Type.TIME,
    exp.DataType.Type.TIMESTAMP, exp.DataType.Type.TIMESTAMPTZ,
    exp.DataType.Type.INTERVAL,
})

# Operators run functions too. Ordinary operators (=, <>, <, +, ||, LIKE, ...)
# are parsed into their own nodes and stay allowed; these are rejected:
# - exp.Operator is PostgreSQL's explicit OPERATOR(schema.op) form, which
#   names any operator from any schema (including user-defined ones);
# - SIMILAR TO is a regular-expression match (~ and its variants are already
#   rejected as functions) and can be expensive.
FORBIDDEN_OPERATORS: tuple[type[exp.Expression], ...] = (exp.Operator, exp.SimilarTo)

# String forms whose meaning depends on escape processing. Under the default
# standard_conforming_strings=on a backslash in '...' is an ordinary character,
# and SQLGlot reads it that way; if a server ever ran with the setting off,
# PostgreSQL would read the same bytes differently from the validator, and text
# validated as string content could become SQL. So E'...' and U&'...' strings
# and any string value containing a backslash are rejected. (Dollar-quoted
# strings are re-rendered as '...', so the backslash rule covers them too.)
ESCAPE_STRING_NODES: tuple[type[exp.Expression], ...] = (exp.ByteString, exp.UnicodeString)
PLAIN_STRING_NODES: tuple[type[exp.Expression], ...] = (exp.RawString, exp.National)

# Allowlist: what a CTE body, a subquery, an EXISTS argument or a set-operation
# branch may be. (A parenthesised query nests as another Subquery.)
QUERY_BODIES: tuple[type[exp.Expression], ...] = (exp.Select, exp.SetOperation, exp.Values, exp.Subquery)

# Denylist, checked first as defence in depth and for clearer messages:
# statements and clauses that write, lock, change session state or were not
# understood by the parser, anywhere in the tree.
FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.DML,  # INSERT, UPDATE, DELETE, MERGE, COPY (also inside CTEs)
    exp.DDL,  # CREATE ...
    exp.Alter, exp.Drop, exp.TruncateTable, exp.Grant, exp.Revoke, exp.Comment,
    exp.Into,  # SELECT ... INTO creates a table
    exp.Lock,  # FOR UPDATE / FOR SHARE ...
    exp.Set, exp.Transaction, exp.Commit, exp.Rollback, exp.Use, exp.Pragma,
    exp.Analyze, exp.Execute, exp.Declare, exp.Kill, exp.Describe, exp.Show,
    exp.LoadData, exp.Refresh, exp.Cache, exp.Uncache,
    exp.Command,  # anything SQLGlot could not parse (EXPLAIN, VACUUM, LISTEN, ...)
)


# --------------------------------------------------------------------------
# Results and errors
# --------------------------------------------------------------------------

class SqlValidationErrorCode(StrEnum):
    EMPTY_SQL = "empty_sql"
    SQL_TOO_LONG = "sql_too_long"
    PARSE_ERROR = "parse_error"
    MULTIPLE_STATEMENTS = "multiple_statements"
    NOT_A_QUERY = "not_a_query"
    FORBIDDEN_OPERATION = "forbidden_operation"
    PARAMETERS_NOT_ALLOWED = "parameters_not_allowed"
    FUNCTION_NOT_ALLOWED = "function_not_allowed"
    OPERATOR_NOT_ALLOWED = "operator_not_allowed"
    UNSUPPORTED_SYNTAX = "unsupported_syntax"
    CAST_NOT_ALLOWED = "cast_not_allowed"
    SCHEMA_NOT_ALLOWED = "schema_not_allowed"
    UNKNOWN_TABLE = "unknown_table"
    UNRESOLVED_COLUMN = "unresolved_column"
    ALIAS_REFERENCE = "alias_reference"
    WHOLE_ROW_REFERENCE = "whole_row_reference"
    INVALID_LIMIT = "invalid_limit"
    INVALID_QUERY = "invalid_query"
    QUERY_TOO_COMPLEX = "query_too_complex"
    VALIDATOR_ERROR = "validator_error"  # a fault in the validator itself, not the SQL


class SqlValidationError(Exception):
    """The SQL was rejected. `code` is stable; the message is safe to show.

    Messages are written here. The only parts taken from the SQL are plain
    identifiers (table, column, function names) that pass _safe_name, and line
    or column positions; other SQL text is never echoed. Messages never
    contain configuration or connection details. A UI must still escape them.
    """

    def __init__(self, code: SqlValidationErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ValidatedQuery:
    sql: str  # normalised SQL with the enforced LIMIT; the only SQL that may run
    tables: tuple[str, ...]  # physical tables read, sorted
    row_limit: int  # LIMIT on the final result (rows returned, not work done)
    limit_adjusted: bool  # True if the validator added or lowered the LIMIT


# --------------------------------------------------------------------------
# Validator
# --------------------------------------------------------------------------

class SqlValidator:
    def __init__(
        self,
        schema_service: SchemaService | None = None,
        max_rows: int | None = None,
    ) -> None:
        self.max_rows = config.MAX_RESULT_ROWS if max_rows is None else max_rows
        # type() rather than isinstance(): True is an int but would render as "LIMIT True".
        if type(self.max_rows) is not int or not 1 <= self.max_rows <= config.MAX_RESULT_ROWS_CEILING:
            raise ValueError(
                f"max_rows must be a whole number from 1 to {config.MAX_RESULT_ROWS_CEILING}"
            )
        context = (schema_service or get_schema_service()).get_schema_context()
        # Allowed tables and columns come from the models; no second copy.
        self._schema = {
            ALLOWED_SCHEMA: {
                table.name: {column.name: column.sql_type or "UNKNOWN" for column in table.columns}
                for table in context.tables
            }
        }

    @property
    def allowed_tables(self) -> frozenset[str]:
        return frozenset(self._schema[ALLOWED_SCHEMA])

    def validate(self, sql: str) -> ValidatedQuery:
        """Return the validated, row-limited query or raise SqlValidationError.

        Callers only ever see SqlValidationError. Problems with the SQL get a
        specific code. A fault inside the validator or SQLGlot is logged here
        with its traceback and reported as VALIDATOR_ERROR, so it is not
        mistaken for a bad query, and the query is still refused.
        """
        if sql is not None and not isinstance(sql, str):
            raise SqlValidationError(SqlValidationErrorCode.INVALID_QUERY, "SQL must be text.")
        try:
            return self._validate(sql)
        except SqlValidationError:
            raise
        except RecursionError as exc:  # e.g. thousands of nested parentheses
            raise SqlValidationError(
                SqlValidationErrorCode.QUERY_TOO_COMPLEX, "SQL is nested too deeply to analyse."
            ) from exc
        except SqlglotError as exc:  # SQLGlot could not analyse it at a step not mapped below
            raise SqlValidationError(
                SqlValidationErrorCode.INVALID_QUERY, "The query could not be analysed."
            ) from exc
        except Exception as exc:  # a bug: fail closed, but keep it visible
            logger.exception("Unexpected %s while validating SQL", type(exc).__name__)
            raise SqlValidationError(
                SqlValidationErrorCode.VALIDATOR_ERROR,
                "The query could not be validated because of an internal error.",
            ) from exc

    def _validate(self, sql: str | None) -> ValidatedQuery:
        tree = self._parse(sql)
        self._check_statement(tree)
        self._check_expressions(tree, _quoted_identifier_starts(sql))
        tree = normalize_identifiers(tree, dialect=DIALECT)  # unquoted names fold to lower case
        tables = self._check_tables(tree)
        tree = self._qualify_columns(tree)
        row_limit, adjusted = self._enforce_limit(tree)
        return ValidatedQuery(
            sql=tree.sql(dialect=DIALECT, comments=False),
            tables=tables,
            row_limit=row_limit,
            limit_adjusted=adjusted,
        )

    # ------------------------------------------------------------- parsing

    @staticmethod
    def _parse(sql: str | None) -> exp.Expression:
        if sql is None or not sql.strip():
            raise SqlValidationError(SqlValidationErrorCode.EMPTY_SQL, "SQL is empty.")
        if len(sql) > MAX_SQL_LENGTH:
            raise SqlValidationError(
                SqlValidationErrorCode.SQL_TOO_LONG,
                f"SQL is longer than {MAX_SQL_LENGTH} characters.",
            )
        try:
            statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
        except ParseError as exc:
            detail = exc.errors[0] if exc.errors else {}
            raise SqlValidationError(
                SqlValidationErrorCode.PARSE_ERROR,
                f"SQL could not be parsed (line {detail.get('line')}, column {detail.get('col')}).",
            ) from exc
        except SqlglotError as exc:  # e.g. TokenError for an unterminated string
            raise SqlValidationError(
                SqlValidationErrorCode.PARSE_ERROR, "SQL could not be parsed (invalid tokens)."
            ) from exc

        if not statements:  # only semicolons or comments
            raise SqlValidationError(SqlValidationErrorCode.EMPTY_SQL, "SQL is empty.")
        if len(statements) > 1:
            raise SqlValidationError(
                SqlValidationErrorCode.MULTIPLE_STATEMENTS,
                f"Exactly one SQL statement is allowed; found {len(statements)}.",
            )
        if _uses_comma_limit(sql):
            raise SqlValidationError(
                SqlValidationErrorCode.INVALID_LIMIT,
                "LIMIT offset, count is not PostgreSQL syntax; use LIMIT count OFFSET offset.",
            )
        return statements[0]

    # --------------------------------------------------- statement checks

    @staticmethod
    def _check_statement(tree: exp.Expression) -> None:
        # Denylist first: names the offending operation (e.g. a DELETE in a CTE).
        for node in tree.walk():
            if isinstance(node, FORBIDDEN_NODES):
                raise SqlValidationError(
                    SqlValidationErrorCode.FORBIDDEN_OPERATION,
                    f"Only read-only queries are allowed; found {_describe(node)}.",
                )
            if isinstance(node, (exp.Placeholder, exp.Parameter)):
                raise SqlValidationError(
                    SqlValidationErrorCode.PARAMETERS_NOT_ALLOWED,
                    "Query parameters/placeholders are not supported; use literal values.",
                )
        if not isinstance(tree, (exp.Select, exp.SetOperation)):
            raise SqlValidationError(
                SqlValidationErrorCode.NOT_A_QUERY,
                f"Only SELECT queries are allowed; found {_describe(tree)}.",
            )
        # Allowlist: every nested query position must hold a query.
        for node in tree.walk():
            if isinstance(node, (exp.CTE, exp.Subquery, exp.Exists)):
                bodies = [node.this]
            elif isinstance(node, exp.SetOperation):
                bodies = [node.this, node.expression]
            else:
                continue
            if not all(isinstance(body, QUERY_BODIES) for body in bodies):
                raise SqlValidationError(
                    SqlValidationErrorCode.NOT_A_QUERY,
                    "Subqueries, CTEs and UNION/INTERSECT/EXCEPT branches must be SELECT "
                    "queries (or VALUES).",
                )

    @staticmethod
    def _check_expressions(tree: exp.Expression, quoted_starts: frozenset[int]) -> None:
        """Functions, casts, operators, string literals and recursive CTEs.

        quoted_starts holds the offsets of quoted identifiers in the SQL. A
        function whose name starts at one of them was written quoted ("COUNT"(x)).
        SQLGlot drops the quotes for functions it knows and would render plain
        COUNT(x), so this is the only way to see them.
        """
        for node in tree.walk():
            if isinstance(node, exp.With) and node.args.get("recursive"):
                raise SqlValidationError(
                    SqlValidationErrorCode.UNSUPPORTED_SYNTAX,
                    "WITH RECURSIVE is not allowed; it can run without bound.",
                )
            if isinstance(node, FORBIDDEN_OPERATORS):
                label = "SIMILAR TO" if isinstance(node, exp.SimilarTo) else "Explicit OPERATOR(...) syntax"
                raise SqlValidationError(
                    SqlValidationErrorCode.OPERATOR_NOT_ALLOWED, f"{label} is not allowed."
                )
            if isinstance(node, ESCAPE_STRING_NODES):
                raise SqlValidationError(
                    SqlValidationErrorCode.UNSUPPORTED_SYNTAX,
                    "Escape-string literals (E'...' or U&'...') are not allowed; use plain '...' strings.",
                )
            is_string = (isinstance(node, exp.Literal) and node.is_string) or isinstance(node, PLAIN_STRING_NODES)
            if is_string and "\\" in str(node.this):
                raise SqlValidationError(
                    SqlValidationErrorCode.UNSUPPORTED_SYNTAX,
                    "String literals may not contain backslashes "
                    "(for LIKE, use a different ESCAPE character, e.g. ESCAPE '!').",
                )
            if isinstance(node, exp.Cast):
                target = node.to
                if not isinstance(target, exp.DataType) or target.this not in ALLOWED_CAST_TYPES:
                    raise SqlValidationError(
                        SqlValidationErrorCode.CAST_NOT_ALLOWED,
                        f"Cast to {_type_name(target)} is not allowed.",
                    )
            if not isinstance(node, exp.Func):
                continue
            if isinstance(node.parent, exp.Dot) and node.parent.expression is node:
                raise SqlValidationError(
                    SqlValidationErrorCode.FUNCTION_NOT_ALLOWED,
                    f"Schema-qualified function calls are not allowed ({_function_name(node)}).",
                )
            quoted = (
                isinstance(node.this, exp.Identifier) and node.this.quoted
                if isinstance(node, exp.Anonymous)
                else node.meta.get("start") in quoted_starts
            )
            if quoted:
                raise SqlValidationError(
                    SqlValidationErrorCode.FUNCTION_NOT_ALLOWED,
                    "Quoted function names are not allowed; write the function name without quotes.",
                )
            if isinstance(node, exp.Anonymous):
                allowed = node.name.lower() in ALLOWED_UNMODELLED_FUNCTIONS
            else:
                allowed = type(node) in ALLOWED_FUNCTIONS
            if not allowed:
                raise SqlValidationError(
                    SqlValidationErrorCode.FUNCTION_NOT_ALLOWED,
                    f"Function {_function_name(node)} is not allowed.",
                )

    # -------------------------------------------------------------- tables

    def _check_tables(self, tree: exp.Expression) -> tuple[str, ...]:
        """Check every physical table; CTE and subquery names are not tables."""
        physical: set[str] = set()
        resolved: set[int] = set()
        for scope in traverse_scope(tree):
            for table in scope.tables:
                source = scope.sources.get(table.alias_or_name)
                if isinstance(source, Scope) and table.name in scope.cte_sources:
                    resolved.add(id(table))  # reference to a CTE defined in the query
                    continue
                if source is not table:
                    raise SqlValidationError(
                        SqlValidationErrorCode.UNKNOWN_TABLE,
                        f"Table reference {_safe_name(table.alias_or_name)} could not be resolved.",
                    )
                self._check_physical_table(table)
                physical.add(table.name)
                resolved.add(id(table))

        # Defence in depth: any table node the scope walk did not account for
        # (unusual syntax) is rejected rather than trusted.
        for table in tree.find_all(exp.Table):
            if id(table) not in resolved:
                raise SqlValidationError(
                    SqlValidationErrorCode.UNKNOWN_TABLE,
                    f"Table reference {_safe_name(table.name)} could not be resolved.",
                )
        return tuple(sorted(physical))

    def _check_physical_table(self, table: exp.Table) -> None:
        if table.catalog or (table.db and table.db != ALLOWED_SCHEMA):
            qualified = ".".join(part for part in (table.catalog, table.db, table.name) if part)
            raise SqlValidationError(
                SqlValidationErrorCode.SCHEMA_NOT_ALLOWED,
                f"Only tables in the {ALLOWED_SCHEMA!r} schema are allowed; found {_safe_name(qualified)}.",
            )
        if table.name not in self._schema[ALLOWED_SCHEMA]:
            raise SqlValidationError(
                SqlValidationErrorCode.UNKNOWN_TABLE,
                f"Unknown table {_safe_name(table.name)}. "
                f"Allowed tables: {', '.join(sorted(self.allowed_tables))}.",
            )

    # ------------------------------------------------------------- columns

    def _qualify(self, tree: exp.Expression, *, expand_alias_refs: bool) -> exp.Expression:
        return qualify(
            tree,
            schema=self._schema,
            dialect=DIALECT,
            db=ALLOWED_SCHEMA,  # pins tables to public; search_path cannot redirect them
            validate_qualify_columns=True,  # unknown/ambiguous columns raise
            allow_partial_qualification=False,
            expand_alias_refs=expand_alias_refs,
        )

    def _qualify_columns(self, tree: exp.Expression) -> exp.Expression:
        """Resolve every column, refusing references PostgreSQL would not accept.

        SQLGlot's qualify() rewrites references to output aliases into the
        aliased expression, everywhere. PostgreSQL only allows that in GROUP BY
        (ORDER BY aliases are left alone by SQLGlot). So a strict pass runs
        first on a copy with expansion off and GROUP BY removed: a reference
        that resolves only through expansion is an alias used in WHERE, HAVING
        or the select list, and is rejected instead of being rewritten.
        """
        strict = tree.copy()
        for select in strict.find_all(exp.Select):
            select.set("group", None)
        try:
            self._qualify(strict, expand_alias_refs=False)
        except OptimizeError as strict_error:
            try:
                self._qualify(tree.copy(), expand_alias_refs=True)
            except OptimizeError:
                raise _column_error(strict_error) from strict_error
            name = _column_name_from(strict_error)
            raise SqlValidationError(
                SqlValidationErrorCode.ALIAS_REFERENCE,
                f"Output column alias {name or ''}".rstrip() + " cannot be used in WHERE, HAVING or "
                "another select item; repeat the expression instead (aliases may be used in "
                "GROUP BY and ORDER BY).",
            ) from strict_error

        # HAVING: the strict pass above does not check HAVING columns, and the
        # main pass would rewrite "HAVING n > 1" into "HAVING COUNT(*) > 1",
        # which PostgreSQL rejects (HAVING sees input columns, not output
        # aliases). So each unqualified HAVING column named like an output alias
        # of its own SELECT is tagged first. If the main pass resolves it to a
        # real input column it survives; if it was replaced by the aliased
        # expression, the tag disappears and the query is rejected.
        tagged = _tag_having_alias_candidates(tree)

        try:
            tree = self._qualify(tree, expand_alias_refs=True)
        except OptimizeError as exc:
            raise _column_error(exc) from exc

        # SQLGlot does not validate HAVING columns: an unknown name is left
        # unqualified instead of raising. After the main pass every real HAVING
        # column carries its table, so one without a table is unknown.
        for select in tree.find_all(exp.Select):
            having = select.args.get("having")
            if having is None:
                continue
            for column in having.find_all(exp.Column):
                if column.table or column.find_ancestor(exp.Select) is not select:
                    continue
                if column.meta.get(_HAVING_TAG) is not None:  # alias left in place (e.g. inside an aggregate)
                    raise SqlValidationError(
                        SqlValidationErrorCode.ALIAS_REFERENCE,
                        f"Output column alias {_safe_name(column.name)} cannot be used in HAVING; "
                        "repeat the expression instead (e.g. HAVING COUNT(*) > 1).",
                    )
                raise SqlValidationError(
                    SqlValidationErrorCode.UNRESOLVED_COLUMN,
                    f"Column {_safe_name(column.name)} is unknown or ambiguous; qualify it with its "
                    "table or alias and use only columns of the listed tables.",
                )

        if tagged:
            surviving = {c.meta.get(_HAVING_TAG) for c in tree.find_all(exp.Column)}
            expanded = [name for tag, name in tagged.items() if tag not in surviving]
            if expanded:
                raise SqlValidationError(
                    SqlValidationErrorCode.ALIAS_REFERENCE,
                    f"Output column alias {_safe_name(expanded[0])} cannot be used in HAVING; "
                    "repeat the expression instead (e.g. HAVING COUNT(*) > 1).",
                )

        # SQLGlot marks a bare table name or alias used as a value as a
        # TableColumn: a whole-row reference such as "SELECT c FROM customers c"
        # or "(customers).*", which returns every column of the row at once.
        if tree.find(exp.TableColumn):
            raise SqlValidationError(
                SqlValidationErrorCode.WHOLE_ROW_REFERENCE,
                "Whole-row references (a table or alias used as a value) are not allowed; "
                "select the needed columns explicitly.",
            )
        return tree

    # ---------------------------------------------------------- row limits

    def _enforce_limit(self, query: exp.Expression) -> tuple[int, bool]:
        """Cap the final result. Only the outermost query's LIMIT decides that."""
        clause = query.args.get("limit")
        if clause is None:
            query.set("limit", exp.Limit(expression=exp.Literal.number(self.max_rows)))
            return self.max_rows, True

        if isinstance(clause, exp.Fetch):
            options = clause.args.get("limit_options")
            if options is not None and (options.args.get("with_ties") or options.args.get("percent")):
                raise SqlValidationError(
                    SqlValidationErrorCode.INVALID_LIMIT,
                    "FETCH ... WITH TIES and PERCENT are not supported; use LIMIT.",
                )
            value = clause.args.get("count")
            if value is None:  # FETCH FIRST ROW ONLY
                return 1, False
            key = "count"
        else:
            value, key = clause.expression, "expression"

        count = _integer_literal(value)
        if count is None:
            raise SqlValidationError(
                SqlValidationErrorCode.INVALID_LIMIT,
                "LIMIT must be a whole-number literal (no ALL, NULL, expressions or parameters).",
            )
        if count > self.max_rows:
            clause.set(key, exp.Literal.number(self.max_rows))
            return self.max_rows, True
        return count, False


def get_sql_validator() -> SqlValidator:
    return SqlValidator()


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _uses_comma_limit(sql: str) -> bool:
    """True for MySQL's "LIMIT offset, count".

    SQLGlot accepts it and builds exactly the same tree as "LIMIT count
    OFFSET offset", so it cannot be told apart in the AST; this looks at the
    token stream from SQLGlot's PostgreSQL tokenizer instead (tokens, not
    substrings: LIMIT inside strings, comments or quoted names is not a LIMIT
    token). In PostgreSQL nothing after a LIMIT expression is introduced by a
    comma at the same nesting level, so such a comma means the MySQL form.
    """
    tokens = Dialect.get_or_raise(DIALECT).tokenize(sql)
    for i, token in enumerate(tokens):
        if token.token_type != TokenType.LIMIT:
            continue
        depth = 0
        for following in tokens[i + 1:]:
            kind = following.token_type
            if kind == TokenType.L_PAREN:
                depth += 1
            elif kind == TokenType.R_PAREN:
                if depth == 0:
                    break  # the end of the (sub)query this LIMIT belongs to
                depth -= 1
            elif depth == 0 and kind == TokenType.COMMA:
                return True
            elif depth == 0 and kind in (TokenType.OFFSET, TokenType.FETCH, TokenType.FOR, TokenType.SEMICOLON):
                break
    return False


def _quoted_identifier_starts(sql: str) -> frozenset[int]:
    """Start offsets of quoted identifiers ("...") in the SQL, from SQLGlot's tokenizer."""
    tokens = Dialect.get_or_raise(DIALECT).tokenize(sql)
    return frozenset(t.start for t in tokens if t.token_type == TokenType.IDENTIFIER)


_HAVING_TAG = "querymind_having_alias_candidate"


def _tag_having_alias_candidates(tree: exp.Expression) -> dict[int, str]:
    """Tag unqualified HAVING columns that share a name with an output alias.

    Only columns belonging to the SELECT that owns the HAVING are considered
    (not those of nested subqueries, which are checked as their own SELECT).
    Returns {tag: column name}.
    """
    tagged: dict[int, str] = {}
    for select in tree.find_all(exp.Select):
        having = select.args.get("having")
        if having is None:
            continue
        aliases = {projection.alias for projection in select.expressions if isinstance(projection, exp.Alias)}
        for column in having.find_all(exp.Column):
            if column.table or column.name not in aliases or column.find_ancestor(exp.Select) is not select:
                continue
            tag = len(tagged) + 1
            column.meta[_HAVING_TAG] = tag
            tagged[tag] = column.name
    return tagged


_SAFE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}(\.[A-Za-z_][A-Za-z0-9_$]{0,62}){0,2}")


def _safe_name(name: object) -> str:
    """A plain identifier from the SQL, or a placeholder; nothing else is echoed."""
    return name if isinstance(name, str) and _SAFE_NAME.fullmatch(name) else "(name not shown)"


def _integer_literal(node: exp.Expression | None) -> int | None:
    if isinstance(node, exp.Literal) and not node.is_string and node.this.isascii() and node.this.isdigit():
        return int(node.this)
    return None


def _describe(node: exp.Expression) -> str:
    """A short, safe name for a statement or clause, e.g. 'DELETE' or 'INTO'."""
    if isinstance(node, exp.Command):
        return _safe_name(str(node.this).upper())
    return type(node).key.upper().replace("TRUNCATETABLE", "TRUNCATE")


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return _safe_name(node.name)
    rendered = node.sql(dialect=DIALECT).split("(", 1)[0].strip()
    return rendered if _SAFE_NAME.fullmatch(rendered) else type(node).key.upper()


def _type_name(target: exp.Expression | None) -> str:
    if target is None:
        return "this type"
    kind = target.this  # a DataType.Type, or the type's name as text (e.g. REGCLASS)
    return _safe_name(kind.value if isinstance(kind, exp.DataType.Type) else str(kind or target.name))


_COLUMN_IN_MESSAGE = re.compile(r"Column '([^']*)'|Unknown column: (\S+)")


def _column_name_from(error: OptimizeError) -> str | None:
    """The column SQLGlot complained about, if it is a plain identifier."""
    match = _COLUMN_IN_MESSAGE.search(str(error))
    name = next((group for group in match.groups() if group), None) if match else None
    return name if name and _SAFE_NAME.fullmatch(name) else None


def _column_error(error: OptimizeError) -> SqlValidationError:
    name = _column_name_from(error)
    subject = f"Column {name}" if name else "A column reference"
    return SqlValidationError(
        SqlValidationErrorCode.UNRESOLVED_COLUMN,
        f"{subject} is unknown or ambiguous; qualify it with its table or alias "
        "and use only columns of the listed tables.",
    )
