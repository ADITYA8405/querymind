"""SQL validator tests. Pure parsing: no database connection, no Gemini, no execution."""

import pytest
import sqlglot
from sqlalchemy import Column, Integer, MetaData, String, Table
from sqlalchemy.pool import Pool
from sqlglot import exp

from app.core import config
from app.services.schema_service import SchemaService
from app.services.sql_validator import (
    ALLOWED_FUNCTIONS,
    SqlValidationError,
    SqlValidator,
    ValidatedQuery,
    get_sql_validator,
)

APP_TABLES = {"customers", "order_items", "orders", "payments", "products", "reviews"}


@pytest.fixture(autouse=True)
def forbid_database_connections(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("SQL validation must not open a database connection")

    monkeypatch.setattr(Pool, "connect", refuse)


@pytest.fixture(scope="module")
def validator() -> SqlValidator:
    return SqlValidator(max_rows=500)


def rejected(validator, sql: str) -> SqlValidationError:
    with pytest.raises(SqlValidationError) as info:
        validator.validate(sql)
    return info.value


def reparse(result: ValidatedQuery) -> exp.Expression:
    """The validated SQL must itself be valid PostgreSQL."""
    return sqlglot.parse_one(result.sql, read="postgres")


# ------------------------------------------------------------- configuration

def test_allowed_tables_come_from_the_models(validator):
    assert validator.allowed_tables == APP_TABLES
    assert "alembic_version" not in validator.allowed_tables


def test_schema_is_derived_not_duplicated():
    """A different metadata yields a different allowlist: nothing is hardcoded."""
    metadata = MetaData()
    Table("widgets", metadata, Column("id", Integer, primary_key=True), Column("label", String(20)))
    from app.services.business_context import BusinessContext

    custom = SqlValidator(SchemaService(metadata, BusinessContext(tables={}, columns={}, open_definitions=())))
    assert custom.allowed_tables == {"widgets"}
    assert custom.validate("SELECT label FROM widgets").tables == ("widgets",)
    assert rejected(custom, "SELECT id FROM customers").code == "unknown_table"


def test_max_rows_defaults_to_configuration(monkeypatch):
    assert config.DEFAULT_MAX_RESULT_ROWS == 500
    monkeypatch.setattr(config, "MAX_RESULT_ROWS", 42)
    assert get_sql_validator().max_rows == 42
    assert SqlValidator(max_rows=7).max_rows == 7


@pytest.mark.parametrize("bad", [0, -1, 10_001, True, 2.5, "10"])
def test_max_rows_must_be_a_whole_number_in_range(bad):
    with pytest.raises(ValueError):
        SqlValidator(max_rows=bad)


# ------------------------------------------------------------ valid queries

@pytest.mark.parametrize(
    ("sql", "tables"),
    [
        # simple select
        ("SELECT id, email FROM customers", ("customers",)),
        ("select ID, Email from Customers", ("customers",)),  # unquoted names fold to lower case
        ("SELECT * FROM public.customers", ("customers",)),
        # aggregation and GROUP BY
        ("SELECT city, count(*) AS n FROM customers GROUP BY city HAVING count(*) > 1 ORDER BY n DESC",
         ("customers",)),
        ("SELECT status, sum(amount), avg(amount), min(paid_at), max(paid_at) FROM payments GROUP BY 1",
         ("payments",)),
        ("SELECT count(*) FILTER (WHERE status = 'paid'), count(DISTINCT customer_id) FROM orders", ("orders",)),
        # joins across approved tables, with aliases and qualified columns
        ("SELECT c.email, o.id, oi.quantity * oi.unit_price AS line_total "
         "FROM customers c JOIN orders o ON o.customer_id = c.id "
         "JOIN order_items oi ON oi.order_id = o.id", ("customers", "order_items", "orders")),
        ("SELECT p.name, round(avg(r.rating), 2) FROM products AS p LEFT JOIN reviews AS r "
         "ON r.product_id = p.id GROUP BY p.name", ("products", "reviews")),
        ("SELECT customers.email FROM customers JOIN orders ON orders.customer_id = customers.id",
         ("customers", "orders")),
        # CTEs, including chained ones and a CTE used in a subquery
        ("WITH spend AS (SELECT o.customer_id, sum(oi.quantity * oi.unit_price) AS total "
         "FROM orders o JOIN order_items oi ON oi.order_id = o.id GROUP BY o.customer_id) "
         "SELECT c.email, s.total FROM spend s JOIN customers c ON c.id = s.customer_id ORDER BY s.total DESC",
         ("customers", "order_items", "orders")),
        ("WITH a AS (SELECT id FROM customers), b AS (SELECT id FROM a) "
         "SELECT * FROM b WHERE id IN (SELECT id FROM a)", ("customers",)),
        # subqueries: IN, EXISTS, scalar, derived table, LATERAL
        ("SELECT email FROM customers WHERE id IN (SELECT customer_id FROM orders WHERE status = 'paid')",
         ("customers", "orders")),
        ("SELECT c.email FROM customers c WHERE EXISTS (SELECT 1 FROM reviews r WHERE r.customer_id = c.id)",
         ("customers", "reviews")),
        ("SELECT name, price - (SELECT avg(price) FROM products) AS diff FROM products", ("products",)),
        ("SELECT sub.x FROM (SELECT id AS x FROM customers) AS sub WHERE sub.x > 10", ("customers",)),
        ("SELECT c.id, l.n FROM customers c, LATERAL (SELECT count(*) AS n FROM orders o "
         "WHERE o.customer_id = c.id) l", ("customers", "orders")),
        # set operations
        ("SELECT customer_id FROM orders UNION SELECT customer_id FROM reviews", ("orders", "reviews")),
        ("SELECT id FROM products INTERSECT SELECT product_id FROM order_items", ("order_items", "products")),
        ("SELECT id FROM products EXCEPT SELECT product_id FROM reviews", ("products", "reviews")),
        # window functions, CASE, casts, date and text functions
        ("SELECT name, rank() OVER (PARTITION BY category ORDER BY price DESC), "
         "lag(price) OVER (ORDER BY id) FROM products", ("products",)),
        ("SELECT CASE WHEN price > 100 THEN 'high' ELSE 'low' END AS tier, count(*) FROM products GROUP BY 1",
         ("products",)),
        ("SELECT date_trunc('month', created_at)::date AS month, count(*) FROM orders "
         "WHERE created_at >= now() - interval '90 days' GROUP BY 1 ORDER BY 1", ("orders",)),
        ("SELECT extract(year FROM created_at), date_part('dow', created_at), to_char(created_at, 'YYYY-MM'), "
         "age(created_at), current_date - created_at::date FROM customers", ("customers",)),
        ("SELECT lower(email), upper(city), coalesce(city, 'unknown'), nullif(city, ''), "
         "length(name), trim(name), name || ' <' || email || '>' FROM customers", ("customers",)),
        ("SELECT DISTINCT city FROM customers WHERE email ILIKE '%@example.com' "
         "AND created_at BETWEEN '2024-01-01' AND '2024-12-31' AND city IS NOT NULL", ("customers",)),
        ("SELECT string_agg(name, ', ' ORDER BY name), bool_or(is_active) FROM products", ("products",)),
        ("SELECT CAST(price AS integer), price::numeric(12, 2), id::text FROM products", ("products",)),
    ],
)
def test_valid_queries_are_accepted(validator, sql, tables):
    result = validator.validate(sql)

    assert result.tables == tables
    assert isinstance(reparse(result), (exp.Select, exp.SetOperation))


def test_validated_sql_is_fully_qualified(validator):
    result = validator.validate("SELECT c.email FROM customers c -- a comment\nWHERE c.id = 1")

    assert result.sql == (
        'SELECT "c"."email" AS "email" FROM "public"."customers" AS "c" WHERE "c"."id" = 1 LIMIT 500'
    )  # schema pinned to public, identifiers quoted, comment dropped


def test_star_is_expanded_to_known_columns(validator):
    tree = reparse(validator.validate("SELECT * FROM products"))
    assert [s.alias_or_name for s in tree.selects] == ["id", "name", "sku", "category", "price", "is_active"]


def test_cte_named_like_a_table_shadows_it(validator):
    """PostgreSQL resolves the name to the CTE, so no physical table is read."""
    result = validator.validate("WITH customers AS (SELECT 1 AS id) SELECT id FROM customers")
    assert result.tables == ()
    assert '"public"."customers"' not in result.sql


def test_trailing_semicolon_is_one_statement(validator):
    assert validator.validate("SELECT id FROM customers;").tables == ("customers",)


# -------------------------------------------------------- empty / malformed

@pytest.mark.parametrize("sql", ["", "   ", "\n\t", ";", " ; ; ", "-- just a comment"])
def test_empty_sql_is_rejected(validator, sql):
    assert rejected(validator, sql).code == "empty_sql"


def test_none_is_rejected_as_empty(validator):
    assert rejected(validator, None).code == "empty_sql"


@pytest.mark.parametrize(
    "sql",
    ["SELEC id FROM customers", "SELECT FROM WHERE", "SELECT 'unterminated", "SELECT (id FROM customers",
     "SELECT id FROM customers WHERE"],
)
def test_malformed_sql_is_rejected(validator, sql):
    error = rejected(validator, sql)
    assert error.code == "parse_error"
    assert "<Token" not in error.message and "\x1b" not in error.message  # no internals or ANSI codes


def test_overlong_sql_is_rejected(validator):
    sql = "SELECT id FROM customers WHERE " + " OR ".join(["id = 1"] * 4000)
    assert rejected(validator, sql).code == "sql_too_long"


# ------------------------------------------------------- statement restrictions

@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "SELECT email FROM customers; DROP TABLE customers",
        "SELECT email FROM customers; DELETE FROM customers",
        "SELECT 1;\nSELECT 2;",
    ],
)
def test_multiple_statements_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "multiple_statements"


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO customers (name, email) VALUES ('x', 'x@example.com')",
        "INSERT INTO customers (name) SELECT name FROM customers",
        "UPDATE products SET price = 0",
        "DELETE FROM reviews",
        "MERGE INTO products p USING products q ON p.id = q.id WHEN MATCHED THEN DELETE",
        "DROP TABLE customers",
        "ALTER TABLE customers ADD COLUMN x int",
        "CREATE TABLE x (id int)",
        "CREATE TABLE x AS SELECT * FROM customers",
        "CREATE VIEW v AS SELECT * FROM customers",
        "TRUNCATE customers",
        "GRANT SELECT ON customers TO public",
        "REVOKE SELECT ON customers FROM public",
        "COPY customers TO '/tmp/customers.csv'",
        "SET search_path = evil",
        "SET ROLE postgres",
        "BEGIN",
        "COMMIT",
        "EXPLAIN ANALYZE DELETE FROM customers",
        "VACUUM customers",
        "LISTEN channel",
        "DO $$ BEGIN PERFORM 1; END $$",
        "CALL some_procedure()",
        "COMMENT ON TABLE customers IS 'x'",
    ],
)
def test_writes_ddl_and_commands_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "forbidden_operation"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id INTO new_table FROM customers",
        "SELECT id INTO TEMP TABLE t FROM customers",
        "SELECT * FROM (SELECT id INTO t FROM customers) s",
    ],
)
def test_select_into_is_rejected(validator, sql):
    error = rejected(validator, sql)
    assert error.code == "forbidden_operation"
    assert "INTO" in error.message


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers FOR UPDATE",
        "SELECT id FROM customers FOR NO KEY UPDATE",
        "SELECT id FROM customers FOR SHARE",
        "SELECT id FROM customers FOR KEY SHARE SKIP LOCKED",
        "SELECT * FROM (SELECT id FROM customers FOR UPDATE) s",
        "WITH x AS (SELECT id FROM orders FOR UPDATE) SELECT * FROM x",
    ],
)
def test_row_locking_is_rejected(validator, sql):
    error = rejected(validator, sql)
    assert error.code == "forbidden_operation"
    assert "LOCK" in error.message


@pytest.mark.parametrize(
    ("sql", "operation"),
    [
        ("WITH gone AS (DELETE FROM customers RETURNING id) SELECT * FROM gone", "DELETE"),
        ("WITH up AS (UPDATE products SET price = 0 RETURNING id) SELECT count(*) FROM up", "UPDATE"),
        ("WITH ins AS (INSERT INTO reviews (rating) VALUES (5) RETURNING id) SELECT id FROM ins", "INSERT"),
        ("WITH a AS (SELECT 1), b AS (DELETE FROM orders RETURNING id) SELECT * FROM a", "DELETE"),
        ("SELECT * FROM customers WHERE id IN "
         "(WITH d AS (DELETE FROM orders RETURNING customer_id) SELECT customer_id FROM d)", "DELETE"),
    ],
)
def test_nested_data_modifying_statements_are_rejected(validator, sql, operation):
    error = rejected(validator, sql)
    assert error.code == "forbidden_operation"
    assert operation in error.message


def test_values_and_parenthesised_roots_are_not_queries(validator):
    assert rejected(validator, "VALUES (1), (2)").code == "not_a_query"
    assert rejected(validator, "(SELECT id FROM customers)").code == "not_a_query"


@pytest.mark.parametrize("sql", ["SELECT id FROM customers WHERE id = $1", "SELECT id FROM customers LIMIT $1"])
def test_parameters_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "parameters_not_allowed"


# ----------------------------------------------------------------- tables

@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("SELECT * FROM secrets", "unknown_table"),
        ("SELECT * FROM alembic_version", "unknown_table"),
        ("SELECT * FROM customers JOIN users ON users.id = customers.id", "unknown_table"),
        ("SELECT * FROM customers WHERE id IN (SELECT id FROM admins)", "unknown_table"),
        ("WITH x AS (SELECT * FROM pg_user) SELECT * FROM x", "unknown_table"),
        ("SELECT * FROM pg_shadow", "unknown_table"),
        ('SELECT * FROM "Customers"', "unknown_table"),  # quoted names keep their case
        ("SELECT * FROM pg_catalog.pg_authid", "schema_not_allowed"),
        ("SELECT * FROM information_schema.tables", "schema_not_allowed"),
        ("SELECT * FROM other.customers", "schema_not_allowed"),
        ("SELECT * FROM otherdb.public.customers", "schema_not_allowed"),
        ("SELECT (SELECT usename FROM pg_catalog.pg_user LIMIT 1) FROM customers", "schema_not_allowed"),
    ],
)
def test_tables_outside_the_application_are_rejected(validator, sql, code):
    assert rejected(validator, sql).code == code


def test_cte_name_does_not_leak_to_other_scopes(validator):
    """A CTE defined inside a subquery is not visible outside it."""
    error = rejected(
        validator,
        "SELECT * FROM (WITH inner_cte AS (SELECT id FROM customers) SELECT id FROM inner_cte) s "
        "JOIN inner_cte ON inner_cte.id = s.id",
    )
    assert error.code == "unknown_table"


# ---------------------------------------------------------------- columns

@pytest.mark.parametrize(
    "sql",
    [
        "SELECT password FROM customers",
        "SELECT c.password FROM customers c",
        "SELECT total_amount FROM orders",  # plausible but not in the model
        "SELECT x.id FROM customers c",  # unknown alias
        "SELECT customers.id FROM customers c",  # table hidden behind its alias
        "SELECT id FROM customers WHERE nope = 1",
        "SELECT id FROM customers ORDER BY nope",
        "SELECT city, count(*) FROM customers GROUP BY nope",
        "SELECT ctid, xmin FROM customers",  # system columns are not exposed
        'SELECT "Email" FROM customers',  # quoted names keep their case
        "WITH t AS (SELECT id FROM customers) SELECT t.email FROM t",  # not projected by the CTE
        "SELECT s.email FROM (SELECT id FROM customers) s",  # not projected by the subquery
        "SELECT id FROM customers UNION SELECT nope FROM orders",
    ],
)
def test_unknown_columns_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "unresolved_column"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers JOIN orders ON orders.customer_id = customers.id",
        "SELECT created_at FROM orders o JOIN payments p ON p.order_id = o.id",
        "SELECT status FROM orders JOIN payments ON payments.order_id = orders.id",
    ],
)
def test_ambiguous_columns_are_rejected_not_guessed(validator, sql):
    assert rejected(validator, sql).code == "unresolved_column"


def test_correlated_and_aliased_columns_resolve(validator):
    result = validator.validate(
        "SELECT c.email AS e, (SELECT count(*) FROM orders o WHERE o.customer_id = c.id) AS n "
        "FROM customers c ORDER BY e"
    )
    assert result.tables == ("customers", "orders")


# -------------------------------------------------------------- functions

@pytest.mark.parametrize(
    "sql",
    [
        "SELECT pg_sleep(10)",
        "SELECT id FROM customers WHERE pg_sleep(1) IS NOT NULL",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_ls_dir('.')",
        "SELECT lo_import('/etc/passwd')",
        "SELECT lo_export(1, '/tmp/x')",
        "SELECT dblink('host=evil', 'SELECT 1')",
        "SELECT current_setting('data_directory')",
        "SELECT set_config('statement_timeout', '0', false)",
        "SELECT nextval('orders_id_seq')",
        "SELECT setval('orders_id_seq', 1)",
        "SELECT pg_terminate_backend(1)",
        "SELECT pg_advisory_lock(1)",
        "SELECT query_to_xml('DELETE FROM customers', true, false, '')",
        "SELECT version()",
        "SELECT current_user",
        "SELECT current_database()",
        "SELECT inet_server_addr()",
        "SELECT txid_current()",
        "SELECT random()",
        "SELECT md5(email) FROM customers",
        "SELECT * FROM generate_series(1, 1000000000)",
        "SELECT * FROM customers WHERE email ~ '(a+)+$'",
        "SELECT * FROM customers, LATERAL (SELECT pg_sleep(1)) s",
        "WITH x AS (SELECT pg_sleep(1)) SELECT * FROM x",
        "SELECT my_custom_function(id) FROM customers",
        "SELECT pg_catalog.pg_sleep(1)",
        "SELECT public.age(created_at) FROM customers",  # schema-qualified, even if the name is allowed
        "SELECT pg_catalog.lower(email) FROM customers",
    ],
)
def test_dangerous_or_unapproved_functions_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "function_not_allowed"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'customers'::regclass",
        "SELECT 'pg_sleep'::regproc",
        "SELECT CAST('postgres' AS regrole)",
        "SELECT id::oid FROM customers",
        "SELECT email::json FROM customers",
    ],
)
def test_casts_to_non_data_types_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "cast_not_allowed"


def test_function_policy_is_an_allowlist():
    # A few essentials are in; nothing is allowed by default.
    for name in ("Count", "Sum", "Avg", "Min", "Max", "Coalesce", "Nullif", "Round",
                 "Lower", "Upper", "TimestampTrunc", "Extract"):
        assert getattr(exp, name) in ALLOWED_FUNCTIONS
    for name in ("CurrentVersion", "CurrentUser", "Rand", "MD5", "ExplodingGenerateSeries", "Anonymous"):
        assert getattr(exp, name) not in ALLOWED_FUNCTIONS


def test_function_error_names_the_function(validator):
    assert "pg_sleep" in rejected(validator, "SELECT pg_sleep(1)").message


# ------------------------------------------------------------- row limits

def limit_of(result: ValidatedQuery) -> int:
    tree = reparse(result)
    clause = tree.args["limit"]
    value = clause.args["count"] if isinstance(clause, exp.Fetch) else clause.expression
    return int(value.this)


def test_missing_limit_is_added(validator):
    result = validator.validate("SELECT id FROM customers ORDER BY id")
    assert (result.row_limit, result.limit_adjusted) == (500, True)
    assert limit_of(result) == 500
    assert result.sql.endswith('ORDER BY "id" LIMIT 500')  # ordering preserved, LIMIT after it


def test_smaller_limit_is_preserved(validator):
    result = validator.validate("SELECT id FROM customers ORDER BY id DESC LIMIT 10")
    assert (result.row_limit, result.limit_adjusted) == (10, False)
    assert result.sql.endswith('ORDER BY "id" DESC LIMIT 10')


def test_limit_equal_to_maximum_is_preserved(validator):
    result = validator.validate("SELECT id FROM customers LIMIT 500")
    assert (result.row_limit, result.limit_adjusted) == (500, False)


def test_larger_limit_is_clamped(validator):
    result = validator.validate("SELECT id FROM customers ORDER BY id LIMIT 100000")
    assert (result.row_limit, result.limit_adjusted) == (500, True)
    assert limit_of(result) == 500
    assert "100000" not in result.sql


def test_offset_is_preserved_when_clamping(validator):
    result = validator.validate("SELECT id FROM customers ORDER BY id LIMIT 9999 OFFSET 20")
    assert result.sql.endswith('ORDER BY "id" LIMIT 500 OFFSET 20')


def test_fetch_first_is_treated_as_a_limit(validator):
    small = validator.validate("SELECT id FROM customers ORDER BY id FETCH FIRST 5 ROWS ONLY")
    assert (small.row_limit, small.limit_adjusted) == (5, False)
    big = validator.validate("SELECT id FROM customers ORDER BY id FETCH FIRST 5000 ROWS ONLY")
    assert (big.row_limit, big.limit_adjusted) == (500, True)
    assert limit_of(big) == 500


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers LIMIT ALL",
        "SELECT id FROM customers LIMIT 1 + 1000",
        "SELECT id FROM customers LIMIT (SELECT count(*) FROM orders)",
        "SELECT id FROM customers LIMIT '10'",
        "SELECT id FROM customers LIMIT 10.5",
        "SELECT id FROM customers ORDER BY id FETCH FIRST 3 ROWS WITH TIES",
    ],
)
def test_non_literal_or_unbounded_limits_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "invalid_limit"


def test_cte_query_is_limited_on_the_outer_query(validator):
    result = validator.validate(
        "WITH recent AS (SELECT id, customer_id FROM orders ORDER BY created_at DESC LIMIT 2000) "
        "SELECT customer_id, count(*) FROM recent GROUP BY customer_id"
    )
    tree = reparse(result)
    assert result.row_limit == 500 and limit_of(result) == 500
    inner = tree.find(exp.CTE).this
    assert int(inner.args["limit"].expression.this) == 2000  # inner semantics unchanged


def test_cte_query_with_small_limit_keeps_it(validator):
    result = validator.validate("WITH t AS (SELECT id FROM customers) SELECT id FROM t ORDER BY id LIMIT 3")
    assert (result.row_limit, result.limit_adjusted) == (3, False)


def test_set_operation_gets_a_single_outer_limit(validator):
    result = validator.validate(
        "SELECT customer_id FROM orders UNION SELECT customer_id FROM reviews ORDER BY 1"
    )
    tree = reparse(result)
    assert isinstance(tree, exp.Union)
    assert limit_of(result) == 500
    assert tree.this.args.get("limit") is None and tree.expression.args.get("limit") is None
    assert result.sql.endswith('ORDER BY "customer_id" LIMIT 500')


def test_set_operation_limit_is_clamped(validator):
    result = validator.validate("SELECT id FROM products UNION ALL SELECT product_id FROM reviews LIMIT 10000")
    assert (result.row_limit, result.limit_adjusted) == (500, True)
    assert isinstance(reparse(result), exp.Union)


def test_set_operation_small_limit_is_preserved(validator):
    result = validator.validate("SELECT id FROM products EXCEPT SELECT product_id FROM reviews LIMIT 7")
    assert (result.row_limit, result.limit_adjusted) == (7, False)


def test_inner_branch_limit_does_not_bound_the_result(validator):
    """A LIMIT inside one parenthesised branch caps that branch only; the outer cap is still added."""
    result = validator.validate(
        "SELECT id FROM customers UNION ALL (SELECT id FROM products LIMIT 1000)"
    )
    assert (result.row_limit, result.limit_adjusted) == (500, True)


def test_configured_maximum_is_used():
    result = SqlValidator(max_rows=25).validate("SELECT id FROM customers LIMIT 100")
    assert (result.row_limit, limit_of(result)) == (25, 25)


# ----------------------------------------------------------- error safety

def test_error_messages_are_safe_to_expose(validator, monkeypatch):
    import os

    passwords = [v for v in (os.getenv(n) for n in ("DB_PASSWORD", "APP_DB_PASSWORD", "OWNER_DB_PASSWORD",
                                                    "QUERY_DB_PASSWORD")) if v and len(v) >= 6]
    monkeypatch.setattr(config, "GEMINI_API_KEY", "AIzaSy-not-a-real-key")
    samples = [
        "", "SELEC 1", "SELECT 1; SELECT 2", "DELETE FROM customers", "SELECT * FROM secrets",
        "SELECT nope FROM customers", "SELECT pg_sleep(1)", "SELECT 'x'::regclass",
        "SELECT id FROM customers LIMIT ALL", "SELECT * FROM pg_catalog.pg_user",
    ]
    for sql in samples:
        error = rejected(validator, sql)
        assert error.code and error.message == str(error)
        assert "AIzaSy" not in error.message
        assert "postgresql+psycopg" not in error.message
        assert not [p for p in passwords if p in error.message]  # never shows the value


def test_valid_sql_is_not_otherwise_repaired(validator):
    """Only LIMIT is ever added or lowered; invalid SQL is rejected, not fixed."""
    assert rejected(validator, "SELECT id FROM customer").code == "unknown_table"  # no fuzzy matching
    assert rejected(validator, "SELECT emial FROM customers").code == "unresolved_column"


# ------------------------------------------- audit regressions (H1, H2, M1, M3, L1, L3)

@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers WHERE id OPERATOR(public.===) 1",  # custom operator, any schema
        "SELECT id FROM customers WHERE email OPERATOR(pg_catalog.~) '(a+)+$'",  # regex ban bypass
        "SELECT id FROM customers WHERE id OPERATOR(pg_catalog.=) 1",  # even a harmless one: no exceptions
        "SELECT id FROM customers WHERE email SIMILAR TO '(a+)+b'",
        "SELECT id FROM customers WHERE email NOT SIMILAR TO 'a%'",
        "SELECT id FROM customers WHERE id IN (SELECT id FROM orders WHERE status SIMILAR TO 'p%')",
    ],
)
def test_explicit_operators_and_similar_to_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "operator_not_allowed"


def test_ordinary_operators_are_still_allowed(validator):
    result = validator.validate(
        "SELECT id, price * 2 + 1, -price, name || '!' FROM products "
        "WHERE price >= 10 AND price <> 15 AND name LIKE 'A%' AND category NOT ILIKE '%x%' "
        "AND NOT is_active IS NULL AND id % 2 = 0"
    )
    assert result.tables == ("products",)


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "AGE"(created_at) FROM customers',  # a different function from age()
        'SELECT "age"(created_at) FROM customers',  # SQLGlot would re-render it as "AGE"
        'SELECT "Age"(created_at) FROM customers',
    ],
)
def test_quoted_function_names_are_rejected(validator, sql):
    error = rejected(validator, sql)
    assert error.code == "function_not_allowed"
    assert "Quoted function names" in error.message


def test_unquoted_function_name_in_any_case_is_allowed(validator):
    """Unquoted names fold to lower case in PostgreSQL, so AGE(x) is age(x)."""
    assert validator.validate("SELECT AGE(created_at), Age(created_at) FROM customers").tables == ("customers",)


@pytest.mark.parametrize(
    "sql",
    [
        # Parsed as one string by the validator; with standard_conforming_strings=off
        # PostgreSQL would end the first string early and run the pg_roles subquery.
        "SELECT 'x\\' AS a, ' || (SELECT string_agg(rolname, ',') FROM pg_catalog.pg_roles) || ' AS b "
        "FROM customers",
        "SELECT id FROM customers WHERE email = 'a\\b'",
        "SELECT id FROM customers WHERE email LIKE '100\\%'",
        "SELECT $$a\\b$$",  # dollar-quoted strings are re-rendered as '...'
        "SELECT E'a\\'b'",
        "SELECT E'plain'",
        "SELECT U&'d\\0061t'",
    ],
)
def test_strings_that_depend_on_escape_settings_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "unsupported_syntax"


def test_ordinary_strings_are_still_allowed(validator):
    result = validator.validate(
        "SELECT id FROM customers WHERE email LIKE '%@example.com' AND name <> 'O''Brien' "
        "AND city = $$Rome$$ AND email LIKE '50!%%' ESCAPE '!'"
    )
    assert result.tables == ("customers",)


@pytest.mark.parametrize(
    "sql",
    [
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r) SELECT count(*) FROM r",
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 10) SELECT n FROM r",
        "SELECT * FROM customers WHERE id IN "
        "(WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r) SELECT n FROM r)",
    ],
)
def test_recursive_ctes_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "unsupported_syntax"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT " + "(" * 3000 + "1" + ")" * 3000,
        "SELECT * FROM customers WHERE id IN "
        + "(SELECT id FROM customers WHERE id IN " * 300 + "(1)" + ")" * 300,
    ],
)
def test_deep_nesting_is_a_validation_error_not_a_crash(validator, sql):
    assert rejected(validator, sql).code == "query_too_complex"


@pytest.mark.parametrize("bad", [123, b"SELECT 1", ["SELECT 1"]])
def test_non_text_input_is_a_validation_error(validator, bad):
    assert rejected(validator, bad).code == "invalid_query"


def test_internal_faults_fail_closed_but_are_logged(validator, monkeypatch, caplog):
    """A bug is refused with its own code and logged with a traceback, not passed off as bad SQL."""
    def boom(*args, **kwargs):
        raise KeyError("internal detail")

    monkeypatch.setattr("app.services.sql_validator.qualify", boom)
    with caplog.at_level("ERROR", logger="app.services.sql_validator"):
        error = rejected(validator, "SELECT id FROM customers")

    assert error.code == "validator_error"
    assert "internal detail" not in error.message
    assert isinstance(error.__cause__, KeyError)  # kept for debugging
    (record,) = caplog.records
    assert "KeyError" in record.getMessage() and record.exc_info is not None


def test_sqlglot_analysis_failures_are_invalid_query(validator, monkeypatch, caplog):
    from sqlglot.errors import SqlglotError

    def fail(*args, **kwargs):
        raise SqlglotError("cannot analyse")

    monkeypatch.setattr("app.services.sql_validator.traverse_scope", fail)
    with caplog.at_level("ERROR", logger="app.services.sql_validator"):
        assert rejected(validator, "SELECT id FROM customers").code == "invalid_query"
    assert not caplog.records  # a query problem, not a fault


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 500), ("", 500), ("   ", 500), ("250", 250), (" 250 ", 250), ("1", 1), ("10000", 10_000)],
)
def test_max_result_rows_setting_is_parsed(raw, expected):
    assert config.parse_max_result_rows(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["abc", "1e3", "500.0", "1.5", "0", "-5", "+5", "1_000", "\u0665\u0660", "10001", "100000000", "true",
     5, 2.5, True],
)
def test_bad_max_result_rows_setting_fails_with_a_clear_message(raw):
    with pytest.raises(ValueError, match="MAX_RESULT_ROWS must be a whole number from 1 to 10000"):
        config.parse_max_result_rows(raw)


# ------------------------------------------- audit follow-up (H1, H2, L1, L2, L4, L5, L6)

@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM products WHERE price = 10",
        "SELECT id FROM products WHERE price <> 10",
        "SELECT id FROM products WHERE price != 10",
        "SELECT id FROM products WHERE price < 10",
        "SELECT id FROM products WHERE price > 10",
        "SELECT id FROM products WHERE price <= 10",
        "SELECT id FROM products WHERE price >= 10",
        "SELECT price + 1, price - 1, price * 2, price / 2, -price FROM products",
        "SELECT id FROM products WHERE price > 1 AND price < 9 OR NOT is_active",
        "SELECT id FROM products WHERE name LIKE 'A%' OR name ILIKE '%b' OR name NOT LIKE 'c%'",
        "SELECT name || ' (' || category || ')' FROM products",
        "SELECT id FROM products WHERE price BETWEEN 1 AND 9 AND category IN ('a', 'b') AND sku IS NOT NULL",
        "SELECT id FROM products WHERE category IS DISTINCT FROM 'x'",
    ],
)
def test_each_ordinary_operator_is_allowed(validator, sql):
    assert validator.validate(sql).tables == ("products",)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT price OPERATOR(pg_catalog.+) 1 FROM products",
        "SELECT name OPERATOR(pg_catalog.||) 'x' FROM products",
        "SELECT id FROM products WHERE price OPERATOR(myschema.<) 10",
        "SELECT id FROM products WHERE id IN (SELECT id FROM products WHERE price OPERATOR(public.=) 1)",
        "WITH t AS (SELECT id FROM products WHERE id OPERATOR(pg_catalog.=) 1) SELECT id FROM t",
    ],
)
def test_explicit_operator_syntax_cannot_hide_anywhere(validator, sql):
    error = rejected(validator, sql)
    assert error.code == "operator_not_allowed"
    assert "OPERATOR" in error.message


def test_operator_node_is_what_sqlglot_produces():
    """The check targets the node SQLGlot really builds for OPERATOR(...), not a function node."""
    node = sqlglot.parse_one("SELECT a OPERATOR(public.===) 1", read="postgres").expressions[0]
    assert isinstance(node, exp.Operator) and not isinstance(node, exp.Func)


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ('SELECT "AGE"(created_at) FROM customers', "function_not_allowed"),
        ('SELECT "aGe"(created_at) FROM customers', "function_not_allowed"),
        ('SELECT "pg_sleep"(1)', "function_not_allowed"),
        ("SELECT public.age(created_at) FROM customers", "function_not_allowed"),
        ("SELECT pg_catalog.age(created_at) FROM customers", "function_not_allowed"),
        ('SELECT "public".age(created_at) FROM customers', "function_not_allowed"),
    ],
)
def test_quoted_and_schema_qualified_function_names_are_rejected(validator, sql, code):
    assert rejected(validator, sql).code == code


def test_plain_age_is_allowed(validator):
    result = validator.validate("SELECT age(created_at) FROM customers")
    assert "AGE(" in result.sql and '"AGE"' not in result.sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers LIMIT 5, 100000",
        "SELECT id FROM customers LIMIT 0, 10",
        "SELECT id FROM customers ORDER BY id LIMIT 10, 20",
        "SELECT * FROM (SELECT id FROM customers LIMIT 1, 2) s",
    ],
)
def test_mysql_comma_limit_is_rejected_not_translated(validator, sql):
    assert rejected(validator, sql).code == "invalid_limit"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers LIMIT 10 OFFSET 5",
        "SELECT (SELECT max(id) FROM orders LIMIT 1), id FROM customers",  # comma after a closed subquery
        "WITH a AS (SELECT id FROM customers LIMIT 3), b AS (SELECT id FROM orders) SELECT a.id FROM a, b",
        "SELECT 'LIMIT 1, 2' AS note, id FROM customers",  # inside a string, not a LIMIT token
        'SELECT id AS "limit", email FROM customers',
    ],
)
def test_commas_near_limit_that_are_not_mysql_syntax_are_fine(validator, sql):
    validator.validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT price * 2 AS doubled FROM products WHERE doubled > 10",
        "SELECT lower(email) AS e FROM customers WHERE e LIKE '%x'",
        "SELECT c.city AS town FROM customers c WHERE town = 'Rome'",
        "SELECT price AS p, p * 2 FROM products",  # lateral alias in the select list
        "SELECT x FROM (SELECT price * 2 AS doubled FROM products WHERE doubled > 1) s(x)",
    ],
)
def test_output_aliases_are_not_expanded_where_postgres_forbids_them(validator, sql):
    error = rejected(validator, sql)
    assert error.code == "alias_reference"
    assert "Output column alias" in error.message


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT city AS town, count(*) FROM customers GROUP BY town",  # PostgreSQL allows this
        "SELECT city AS town, count(*) AS n FROM customers GROUP BY town ORDER BY n DESC",
        "SELECT price AS p FROM products ORDER BY p",
        "SELECT name AS city FROM customers WHERE city = 'Rome'",  # city is a real column: no alias use
    ],
)
def test_alias_uses_postgres_allows_still_work(validator, sql):
    validator.validate(sql)


def test_unknown_column_is_still_reported_as_unknown(validator):
    """The strict pass must not relabel a plain typo as an alias problem."""
    assert rejected(validator, "SELECT price AS p FROM products WHERE pricee > 1").code == "unresolved_column"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c FROM customers c",
        "SELECT customers FROM customers",
        "SELECT (customers).* FROM customers",
        "SELECT (c).email FROM customers c",
        "SELECT count(c) FROM customers c",
        "SELECT id FROM customers c WHERE c IS NOT NULL",
        "WITH t AS (SELECT id FROM customers) SELECT t FROM t",
    ],
)
def test_whole_row_references_are_rejected(validator, sql):
    assert rejected(validator, sql).code == "whole_row_reference"


def test_column_named_like_a_table_alias_is_still_a_column(validator):
    """A real column wins over a table alias of the same name, as in PostgreSQL."""
    assert validator.validate("SELECT city FROM customers AS city").tables == ("customers",)


def test_subquery_bodies_must_be_queries(validator):
    """SQLGlot parses "(SHOW ALL)" as a subquery around a *table* named show; the
    body allowlist rejects it by form, before any table lookup."""
    assert rejected(validator, "SELECT * FROM (SHOW ALL) s").code == "not_a_query"


@pytest.mark.parametrize(
    "sql",
    [
        "WITH v AS (VALUES (1)) SELECT * FROM v",
        "SELECT id FROM customers WHERE id IN (VALUES (1), (2))",
        "SELECT id FROM customers WHERE EXISTS (VALUES (1))",
        "SELECT id FROM customers UNION VALUES (1)",
        "SELECT x FROM (VALUES (1), (2)) AS v(x)",
        "SELECT * FROM ((SELECT id FROM customers)) s",
        "(SELECT id FROM customers) UNION (SELECT id FROM orders)",
    ],
)
def test_supported_nested_query_forms_are_accepted(validator, sql):
    validator.validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "WITH x AS (DELETE FROM customers RETURNING id) SELECT * FROM x",
        "WITH x AS (UPDATE products SET price = 1 RETURNING id) SELECT * FROM x",
        "WITH a AS (SELECT 1 AS n), b AS (INSERT INTO reviews (rating) VALUES (1) RETURNING id) SELECT n FROM a",
        "SELECT * FROM (DELETE FROM customers RETURNING id) s",
        "SELECT 1 WHERE 1 IN (DELETE FROM orders RETURNING id)",
        "SELECT 1 UNION (INSERT INTO orders DEFAULT VALUES RETURNING id)",
    ],
)
def test_nested_writes_are_rejected_in_every_position(validator, sql):
    assert rejected(validator, sql).code in {"forbidden_operation", "parse_error"}


@pytest.mark.parametrize(
    ("sql", "echoed"),
    [
        ("SELECT * FROM \"evil<script>alert(1)</script>\"", "<script>"),
        ("SELECT * FROM \"x'; DROP TABLE customers; --\"", "DROP TABLE"),
        ("SELECT \"<img src=x onerror=alert(1)>\" FROM customers", "<img"),
        ("SELECT * FROM \"pg_catalog\".\"a b\"", "a b"),
        ("SELECT \"<b>\"(1)", "<b>"),
        ("SELECT id FROM customers LIMIT 1 + (SELECT 99999)", "99999"),
        ("SELECT id FROM customers WHERE <svg> 1", "<svg>"),
    ],
)
def test_error_messages_do_not_reflect_arbitrary_sql_text(validator, sql, echoed):
    error = rejected(validator, sql)
    assert echoed not in error.message


def test_error_messages_keep_plain_identifiers(validator):
    assert "secrets" in rejected(validator, "SELECT * FROM secrets").message
    assert "pg_sleep" in rejected(validator, "SELECT pg_sleep(1)").message
    assert "nope" in rejected(validator, "SELECT nope FROM customers").message
    assert "pg_catalog.pg_user" in rejected(validator, "SELECT * FROM pg_catalog.pg_user").message


# ------------------------------------------- final correction: HAVING aliases, quoted known functions

@pytest.mark.parametrize(
    ("sql", "alias"),
    [
        ("SELECT customer_id, COUNT(*) AS n FROM orders GROUP BY customer_id HAVING n > 1", "n"),
        ('SELECT customer_id, COUNT(*) AS "N" FROM orders GROUP BY customer_id HAVING "N" > 1', "N"),
        ("SELECT customer_id, COUNT(*) AS N FROM orders GROUP BY customer_id HAVING n > 1", "n"),  # both fold
        # several projections; the second alias is the one misused
        ("SELECT customer_id, COUNT(*) AS n, SUM(id) AS s FROM orders GROUP BY customer_id "
         "HAVING COUNT(*) > 1 AND s > 3", "s"),
        # an aggregate alias inside another aggregate: SQLGlot leaves it in place rather than expanding
        ("SELECT customer_id, COUNT(*) AS n FROM orders GROUP BY customer_id HAVING max(n) > 1", "n"),
        ("SELECT customer_id AS c, COUNT(*) FROM orders GROUP BY customer_id HAVING max(c) > 1", "c"),
        # nested queries: a subquery, a CTE, and a set-operation branch
        ("SELECT * FROM (SELECT customer_id, COUNT(*) AS n FROM orders GROUP BY customer_id HAVING n > 1) s",
         "n"),
        ("WITH t AS (SELECT customer_id, COUNT(*) AS n FROM orders GROUP BY customer_id HAVING n > 2) "
         "SELECT customer_id FROM t", "n"),
        ("SELECT id FROM customers UNION "
         "SELECT customer_id FROM orders GROUP BY customer_id HAVING COUNT(*) > 1 "
         "INTERSECT SELECT customer_id AS k FROM reviews GROUP BY customer_id HAVING k > 0", "k"),
    ],
)
def test_output_aliases_in_having_are_rejected_not_rewritten(validator, sql, alias):
    error = rejected(validator, sql)
    assert error.code == "alias_reference"
    assert f"alias {alias} cannot be used in HAVING" in error.message


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT customer_id, COUNT(*) AS n FROM orders GROUP BY customer_id HAVING COUNT(*) > 1",
        "SELECT customer_id, COUNT(*) AS n FROM orders GROUP BY customer_id HAVING customer_id > 0",
        "SELECT c.id, COUNT(*) FROM customers c JOIN orders o ON o.customer_id = c.id GROUP BY c.id "
        "HAVING COUNT(o.id) > 1 AND MAX(o.created_at) > now() - interval '1 year'",
        "SELECT customer_id FROM orders o GROUP BY customer_id "
        "HAVING EXISTS (SELECT 1 FROM payments p WHERE p.order_id = MAX(o.id))",
        # an alias that is also a real input column: PostgreSQL's HAVING uses the column
        "SELECT city AS name, COUNT(*) FROM customers GROUP BY city, name HAVING name <> 'x'",
        "SELECT COUNT(*) FROM orders HAVING COUNT(*) > 0",
    ],
)
def test_legitimate_having_expressions_are_accepted(validator, sql):
    result = validator.validate(sql)
    assert "HAVING" in result.sql


def test_having_with_count_is_left_as_written(validator):
    result = validator.validate(
        "SELECT customer_id, COUNT(*) AS n FROM orders GROUP BY customer_id HAVING COUNT(*) > 1"
    )
    assert 'HAVING COUNT(*) > 1 LIMIT 500' in result.sql


@pytest.mark.parametrize(
    ("sql", "column"),
    [
        ("SELECT customer_id, COUNT(*) AS n FROM orders GROUP BY customer_id HAVING nope > 1", "nope"),
        # quoted "N" is not n: PostgreSQL would also call this an unknown column
        ('SELECT customer_id, COUNT(*) AS "N" FROM orders GROUP BY customer_id HAVING n > 1', "n"),
        ("SELECT customer_id FROM orders GROUP BY customer_id HAVING MAX(total_amount) > 1", "total_amount"),
    ],
)
def test_unknown_columns_in_having_are_reported(validator, sql, column):
    """SQLGlot does not validate HAVING columns itself; the validator does."""
    error = rejected(validator, sql)
    assert error.code == "unresolved_column"
    assert f"Column {column} " in error.message


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "COUNT"(id) FROM customers',
        'SELECT "count"(id) FROM customers',  # even the exact lower-case built-in name
        'SELECT "lower"(email) FROM customers',
        'SELECT "SUM"(price) FROM products',
        'SELECT "date_trunc"(\'month\', created_at) FROM orders',
        'SELECT "coalesce"(city, \'x\') FROM customers',
        'SELECT id FROM customers WHERE "upper"(email) = \'A\'',
        'SELECT customer_id FROM orders GROUP BY customer_id HAVING "count"(*) > 1',
        'SELECT "row_number"() OVER (ORDER BY id) FROM customers',
        'WITH t AS (SELECT "max"(id) AS m FROM customers) SELECT m FROM t',
        'SELECT "AGE"(created_at) FROM customers',
    ],
)
def test_quoted_known_function_names_are_rejected(validator, sql):
    error = rejected(validator, sql)
    assert error.code == "function_not_allowed"
    assert "Quoted function names" in error.message


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(id), count(id), Count(id) FROM customers",
        "SELECT lower(email), LOWER(email), upper(city), coalesce(city, 'x') FROM customers",
        "SELECT age(created_at), AGE(created_at) FROM customers",
        "SELECT date_trunc('month', created_at), SUM(id) FROM orders GROUP BY 1",
        "SELECT row_number() OVER (ORDER BY id) FROM customers",
        # quoted identifiers that are not function names stay allowed
        'SELECT "email", COUNT("id") AS "Total" FROM "customers" GROUP BY "email"',
        'SELECT x FROM (VALUES (1)) "v"(x)',  # quoted alias followed by a column list
        'WITH "t"(a) AS (SELECT id FROM customers) SELECT a FROM "t"',
    ],
)
def test_unquoted_functions_and_other_quoted_identifiers_still_work(validator, sql):
    validator.validate(sql)


def test_function_allowlist_is_unchanged_by_the_quoting_rule(validator):
    assert rejected(validator, "SELECT pg_sleep(1)").code == "function_not_allowed"
    assert rejected(validator, "SELECT version()").code == "function_not_allowed"
    assert rejected(validator, "SELECT md5(email) FROM customers").code == "function_not_allowed"
