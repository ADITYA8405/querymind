"""Schema context tests. Pure metadata: no test here may open a database connection."""

import json

import pytest
from sqlalchemy import Column, ForeignKey, Integer, MetaData, String, Table
from sqlalchemy.pool import Pool
from sqlalchemy.types import NullType

from app.models import Base
from app.services.business_context import BUSINESS_CONTEXT, BusinessContext
from app.services.schema_service import (
    SchemaService,
    build_schema_context,
    get_schema_service,
)

APP_TABLES = ["customers", "order_items", "orders", "payments", "products", "reviews"]


@pytest.fixture(autouse=True)
def forbid_database_connections(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("schema context must not open a database connection")

    monkeypatch.setattr(Pool, "connect", refuse)


@pytest.fixture
def context():
    return get_schema_service().get_schema_context()


def column(context, table, name):
    return next(c for c in context.table(table).columns if c.name == name)


def copy_of_app_metadata(table_order=None) -> MetaData:
    # The naming convention must be copied too: several constraint names
    # (e.g. uq_products_sku) are generated from it, not written in the models.
    metadata = MetaData(naming_convention=Base.metadata.naming_convention)
    for name in table_order or list(Base.metadata.tables):
        Base.metadata.tables[name].to_metadata(metadata)
    return metadata


# ------------------------------------------------------------------- tables

def test_includes_exactly_the_six_application_tables(context):
    assert [t.name for t in context.tables] == APP_TABLES
    assert context.dialect == "postgresql"


def test_alembic_version_is_excluded():
    metadata = copy_of_app_metadata()
    Table("alembic_version", metadata, Column("version_num", String(32), primary_key=True))

    result = build_schema_context(metadata)

    assert [t.name for t in result.tables] == APP_TABLES


# ------------------------------------------------------------------ columns

def test_columns_are_in_model_order(context):
    assert [c.name for c in context.table("orders").columns] == ["id", "customer_id", "status", "created_at"]
    assert [c.name for c in context.table("payments").columns] == [
        "id", "order_id", "amount", "status", "paid_at", "created_at",
    ]


@pytest.mark.parametrize(
    ("table", "name", "sql_type", "sqlalchemy_type", "nullable"),
    [
        ("customers", "email", "VARCHAR(320)", "String", False),
        ("customers", "city", "VARCHAR(100)", "String", True),
        ("products", "price", "NUMERIC(10, 2)", "Numeric", False),
        ("products", "is_active", "BOOLEAN", "Boolean", False),
        ("order_items", "unit_price", "NUMERIC(10, 2)", "Numeric", False),
        ("payments", "amount", "NUMERIC(12, 2)", "Numeric", False),
        ("payments", "paid_at", "TIMESTAMP WITH TIME ZONE", "DateTime", True),
        ("reviews", "comment", "TEXT", "Text", True),
        ("orders", "status", "VARCHAR(20)", "Enum", False),
    ],
)
def test_column_types_and_nullability(context, table, name, sql_type, sqlalchemy_type, nullable):
    info = column(context, table, name)
    assert (info.sql_type, info.sqlalchemy_type, info.nullable) == (sql_type, sqlalchemy_type, nullable)


def test_enum_values_defaults_and_identity(context):
    assert column(context, "orders", "status").allowed_values == (
        "pending", "paid", "shipped", "delivered", "cancelled",
    )
    assert column(context, "payments", "status").allowed_values == (
        "pending", "completed", "failed", "refunded",
    )
    assert column(context, "orders", "status").server_default == "pending"
    assert column(context, "orders", "created_at").server_default == "now()"
    assert column(context, "products", "is_active").server_default == "true"
    assert column(context, "orders", "customer_id").allowed_values == ()

    order_id = column(context, "orders", "id")
    assert order_id.identity and order_id.server_default is None


# ------------------------------------------------------- keys and constraints

def test_every_table_has_id_primary_key(context):
    for table in context.tables:
        assert table.primary_key == ("id",)
        assert column(context, table.name, "id").primary_key


def test_foreign_keys(context):
    fks = {(fk.columns, fk.referred_table, fk.referred_columns, fk.on_delete)
           for fk in context.table("order_items").foreign_keys}
    assert fks == {
        (("order_id",), "orders", ("id",), "CASCADE"),
        (("product_id",), "products", ("id",), "RESTRICT"),
    }
    assert column(context, "reviews", "customer_id").references == "customers.id"
    assert column(context, "reviews", "rating").references is None


def test_unique_check_and_index_constraints(context):
    customers = context.table("customers")
    assert [(u.name, u.columns) for u in customers.unique_constraints] == [
        ("uq_customers_email_lower", ("lower(email)",)),
    ]
    assert customers.indexes == ()  # the unique index is listed as a uniqueness rule only

    assert [u.columns for u in context.table("order_items").unique_constraints] == [("order_id", "product_id")]
    assert [u.columns for u in context.table("reviews").unique_constraints] == [("customer_id", "product_id")]
    assert [u.columns for u in context.table("products").unique_constraints] == [("sku",)]

    checks = {c.name: c.expression for c in context.table("reviews").check_constraints}
    assert checks == {"ck_reviews_rating_range": "rating BETWEEN 1 AND 5"}
    order_checks = {c.expression for c in context.table("orders").check_constraints}
    assert "status IN ('pending', 'paid', 'shipped', 'delivered', 'cancelled')" in order_checks

    assert [i.columns for i in context.table("orders").indexes] == [
        ("created_at",), ("customer_id",), ("status",),
    ]


# ------------------------------------------------------------ relationships

def test_relationships_describe_every_join(context):
    joins = {(r.join_condition, r.cardinality, r.on_delete) for r in context.relationships}
    assert joins == {
        ("orders.customer_id = customers.id", "many-to-one", "RESTRICT"),
        ("order_items.order_id = orders.id", "many-to-one", "CASCADE"),
        ("order_items.product_id = products.id", "many-to-one", "RESTRICT"),
        ("payments.order_id = orders.id", "many-to-one", "RESTRICT"),
        ("reviews.customer_id = customers.id", "many-to-one", "RESTRICT"),
        ("reviews.product_id = products.id", "many-to-one", "RESTRICT"),
    }
    assert len(context.relationships) == 6


def test_unique_foreign_key_is_one_to_one():
    metadata = MetaData()
    Table("accounts", metadata, Column("id", Integer, primary_key=True))
    Table("profiles", metadata,
          Column("id", Integer, primary_key=True),
          Column("account_id", ForeignKey("accounts.id"), unique=True))

    (relationship,) = build_schema_context(metadata, BusinessContext()).relationships

    assert relationship.cardinality == "one-to-one"


# --------------------------------------------------------- business context

def test_business_descriptions_attach_to_the_right_fields(context):
    assert "time of purchase" in column(context, "order_items", "unit_price").description
    assert "units" in column(context, "order_items", "quantity").description
    assert "state of the order" in column(context, "orders", "status").description.lower()
    payment_status = column(context, "payments", "status").description
    assert "'completed': payment successfully received" in payment_status
    assert "'refunded': payment was received and subsequently returned" in payment_status
    assert "multiple payment records" in context.table("payments").description
    assert all(t.description for t in context.tables)


def test_columns_without_registered_meaning_have_no_description(context):
    assert column(context, "orders", "id").description is None


def test_every_registry_entry_matches_a_real_column():
    tables = Base.metadata.tables
    assert set(BUSINESS_CONTEXT.tables) <= set(tables)
    for table_name, columns in BUSINESS_CONTEXT.columns.items():
        assert set(columns) <= set(tables[table_name].columns.keys()), table_name


def test_unknown_registry_entries_are_rejected():
    stale = BusinessContext(columns={"orders": {"total_amount": "Does not exist."}, "invoices": {}})

    with pytest.raises(ValueError, match="invoices, orders.total_amount"):
        build_schema_context(Base.metadata, stale)


def test_revenue_is_explicitly_unresolved(context):
    (revenue,) = [d for d in context.open_definitions if d.term == "revenue"]
    assert revenue.status == "unresolved"
    assert len(revenue.candidate_interpretations) >= 3

    descriptions = [t.description for t in context.tables] + [
        c.description for t in context.tables for c in t.columns if c.description
    ]
    assert not any("revenue" in d.lower() for d in descriptions)


# ------------------------------------------------------------- determinism

def test_output_is_deterministic(context):
    assert get_schema_service().get_schema_context() == context
    assert json.dumps(context.to_dict()) == json.dumps(get_schema_service().get_schema_context().to_dict())


def test_output_does_not_depend_on_table_registration_order(context):
    reversed_metadata = copy_of_app_metadata(table_order=list(reversed(Base.metadata.tables)))

    assert build_schema_context(reversed_metadata) == context


def test_to_dict_is_json_serialisable(context):
    data = json.loads(json.dumps(context.to_dict()))
    assert data["tables"][0]["name"] == "customers"
    assert data["open_definitions"][0]["status"] == "unresolved"


# --------------------------------------------- missing or unsupported metadata

def test_missing_and_unsupported_metadata_is_handled():
    metadata = MetaData()
    Table("legacy", metadata, Column("mystery", NullType()), Column("label", String))

    (table,) = build_schema_context(metadata, BusinessContext()).tables

    mystery, label = table.columns
    assert (mystery.sql_type, mystery.sqlalchemy_type) == (None, "NullType")
    assert label.sql_type == "VARCHAR"
    assert table.primary_key == ()
    assert table.foreign_keys == table.unique_constraints == table.check_constraints == table.indexes == ()
    assert table.description is None and label.description is None


def test_service_accepts_injected_metadata_and_context():
    metadata = MetaData()
    Table("widgets", metadata, Column("id", Integer, primary_key=True))
    service = SchemaService(metadata, BusinessContext(tables={"widgets": "Test widgets."}))

    result = service.get_schema_context()

    assert [(t.name, t.description) for t in result.tables] == [("widgets", "Test widgets.")]
    assert result.open_definitions == ()
