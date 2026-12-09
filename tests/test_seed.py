from dataclasses import replace
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.database.seed import (
    AS_OF,
    MODELS,
    SEED,
    WINDOW_START,
    SeedRefusedError,
    generate_dataset,
    main,
    seed_database,
)
from app.models import (
    Customer,
    Order,
    OrderItem,
    OrderStatus,
    Payment,
    PaymentStatus,
    Product,
    Review,
)

EMPTY = {model.__tablename__: 0 for model in MODELS}


def table_counts(session_factory) -> dict[str, int]:
    with session_factory() as session:
        return {
            model.__tablename__: session.scalar(select(func.count()).select_from(model))
            for model in MODELS
        }


def count(session, stmt) -> int:
    return session.scalar(select(func.count()).select_from(stmt.subquery()))


# ---------------------------------------------------------------- generation

def test_generation_is_deterministic():
    assert generate_dataset(SEED) == generate_dataset(SEED)
    assert generate_dataset(SEED) != generate_dataset(SEED + 1)


def test_dataset_sizes_match_targets():
    counts = generate_dataset().counts()
    assert counts["customers"] == 100
    assert counts["products"] == 30
    assert counts["orders"] == 300
    assert 500 <= counts["order_items"] <= 700
    assert counts["payments"] == 300
    assert 100 <= counts["reviews"] <= 150


def test_dataset_covers_every_status_and_rating():
    dataset = generate_dataset()
    assert {o.status for o in dataset.orders} == set(OrderStatus)
    assert {o.payment.status for o in dataset.orders} == set(PaymentStatus)
    assert {r.rating for r in dataset.reviews} == {1, 2, 3, 4, 5}


# ----------------------------------------------------------------- seeding

def test_seed_inserts_full_dataset(session_factory):
    dataset = generate_dataset()

    result = seed_database(session_factory, dataset)

    assert result.status == "seeded"
    assert result.counts == dataset.counts()
    assert table_counts(session_factory) == dataset.counts()


def test_seeded_rows_match_generated_dataset(session_factory):
    """What lands in PostgreSQL is exactly what the generator produced."""
    dataset = generate_dataset()
    seed_database(session_factory, dataset)

    with session_factory() as session:
        emails = session.scalars(select(Customer.email).order_by(Customer.id)).all()
        totals = session.scalars(select(Payment.amount).order_by(Payment.order_id)).all()
        statuses = session.scalars(select(Order.status).order_by(Order.id)).all()

    assert emails == [c.email for c in dataset.customers]
    assert totals == [o.payment.amount for o in dataset.orders]
    assert statuses == [o.status for o in dataset.orders]


def test_seeded_data_integrity(session_factory):
    seed_database(session_factory)

    with session_factory() as session:
        # Key constraints
        assert session.scalar(select(func.count(func.distinct(func.lower(Customer.email))))) == 100
        assert session.scalar(select(func.count(func.distinct(Product.sku)))) == 30
        assert count(session, select(OrderItem.order_id, OrderItem.product_id)
                     .group_by(OrderItem.order_id, OrderItem.product_id)
                     .having(func.count() > 1)) == 0
        assert count(session, select(Review.customer_id, Review.product_id)
                     .group_by(Review.customer_id, Review.product_id)
                     .having(func.count() > 1)) == 0

        # Referential integrity: every child row joins to an existing parent
        assert count(session, select(Order.id).join(Customer)) == 300
        assert count(session, select(OrderItem.id).join(Order).join(Product)) == count(session, select(OrderItem.id))
        assert count(session, select(Payment.id).join(Order)) == 300
        assert count(session, select(Review.id).join(Customer).join(Product)) == count(session, select(Review.id))

        # Every order has at least one item and exactly one payment
        assert count(session, select(Order.id).where(~Order.items.any())) == 0
        assert count(session, select(Payment.order_id).group_by(Payment.order_id)
                     .having(func.count() != 1)) == 0

        # Value constraints
        assert count(session, select(OrderItem.id).where(OrderItem.quantity <= 0)) == 0
        assert count(session, select(OrderItem.id).where(OrderItem.unit_price < 0)) == 0
        assert count(session, select(Product.id).where(Product.price < 0)) == 0
        assert count(session, select(Payment.id).where(Payment.amount <= 0)) == 0
        assert count(session, select(Review.id).where(~Review.rating.between(1, 5))) == 0

        # Payment amount equals the order total, computed exactly in NUMERIC
        totals = (
            select(OrderItem.order_id, func.sum(OrderItem.quantity * OrderItem.unit_price).label("total"))
            .group_by(OrderItem.order_id)
            .subquery()
        )
        assert count(session, select(Payment.id)
                     .join(totals, totals.c.order_id == Payment.order_id)
                     .where(Payment.amount != totals.c.total)) == 0

        # Timestamps: inside the window and in a causal order
        assert count(session, select(Order.id).where(
            (Order.created_at < WINDOW_START) | (Order.created_at > AS_OF))) == 0
        assert count(session, select(Order.id).join(Customer)
                     .where(Customer.created_at > Order.created_at)) == 0
        assert count(session, select(Payment.id).join(Order)
                     .where(Payment.created_at < Order.created_at)) == 0

        # Inactive (discontinued) products still have historical sales
        assert count(session, select(OrderItem.id).join(Product).where(Product.is_active.is_(False))) > 0

        # Reviews come only from customers whose order of that product was delivered
        delivered_purchase = (
            select(Order.id)
            .join(OrderItem)
            .where(
                Order.customer_id == Review.customer_id,
                OrderItem.product_id == Review.product_id,
                Order.status == OrderStatus.DELIVERED,
                Order.created_at < Review.created_at,
            )
            .exists()
        )
        assert count(session, select(Review.id).where(~delivered_purchase)) == 0

        payments = session.execute(select(Order.status, Payment.status, Payment.paid_at, Payment.created_at)
                                   .join(Payment.order)).all()

    allowed = {
        OrderStatus.PENDING: {PaymentStatus.PENDING, PaymentStatus.FAILED},
        OrderStatus.PAID: {PaymentStatus.COMPLETED},
        OrderStatus.SHIPPED: {PaymentStatus.COMPLETED},
        OrderStatus.DELIVERED: {PaymentStatus.COMPLETED},
        OrderStatus.CANCELLED: {PaymentStatus.REFUNDED, PaymentStatus.FAILED},
    }
    for order_status, payment_status, paid_at, created_at in payments:
        assert payment_status in allowed[order_status]
        money_received = payment_status in (PaymentStatus.COMPLETED, PaymentStatus.REFUNDED)
        assert (paid_at is not None) == money_received
        if paid_at is not None:
            assert created_at <= paid_at <= AS_OF


# ------------------------------------------------------------------ safety

def test_second_run_inserts_nothing(session_factory):
    first = seed_database(session_factory)
    second = seed_database(session_factory)

    assert first.status == "seeded"
    assert second.status == "already_seeded"
    assert table_counts(session_factory) == first.counts


def test_manual_qms_product_is_refused_not_treated_as_seeded(session_factory):
    with session_factory() as session, session.begin():
        session.add(Product(name="Manual Test Item", sku="QMS-TEST-001", category="Test", price=Decimal("10.00")))

    with pytest.raises(SeedRefusedError, match="products=1"):
        seed_database(session_factory)

    assert table_counts(session_factory) == {**EMPTY, "products": 1}


def test_seed_still_detected_after_unrelated_additions(session_factory):
    first = seed_database(session_factory)
    with session_factory() as session, session.begin():
        session.add(Customer(name="Later Signup", email="later.signup@example.com"))

    second = seed_database(session_factory)

    assert second.status == "already_seeded"
    assert table_counts(session_factory) == {**first.counts, "customers": first.counts["customers"] + 1}


def test_failure_rolls_back_every_insert(session_factory):
    dataset = generate_dataset()
    # Reviews are inserted last, so customers, products, orders, items and
    # payments have already been flushed when this CHECK violation fires.
    broken_review = replace(dataset.reviews[-1], rating=6)
    broken = replace(dataset, reviews=dataset.reviews[:-1] + (broken_review,))

    with pytest.raises(IntegrityError, match="ck_reviews_rating_range"):
        seed_database(session_factory, broken)

    assert table_counts(session_factory) == EMPTY


def test_refuses_database_with_unrelated_data(session_factory):
    with session_factory() as session, session.begin():
        session.add(Customer(name="Existing Customer", email="existing@example.com"))

    with pytest.raises(SeedRefusedError, match="customers=1"):
        seed_database(session_factory)

    assert table_counts(session_factory) == {**EMPTY, "customers": 1}
    with session_factory() as session:
        assert session.scalar(select(Customer.email)) == "existing@example.com"


# --------------------------------------------------------------------- CLI

def test_cli_reports_seed_then_existing_data(session_factory, capsys):
    assert main(session_factory) == 0
    first = capsys.readouterr().out
    assert "Inserted rows:" in first and "orders       300" in first

    assert main(session_factory) == 0
    assert "already present; nothing inserted" in capsys.readouterr().out
    assert table_counts(session_factory)["orders"] == 300


def test_cli_refusal_exits_nonzero(session_factory, capsys):
    with session_factory() as session, session.begin():
        session.add(Customer(name="Existing Customer", email="existing@example.com"))

    assert main(session_factory) == 1
    assert "Refused, nothing inserted" in capsys.readouterr().err
