"""Deterministic synthetic retail data for QueryMind.

Usage (connects as the owner role, OWNER_DB_USER):
    python -m app.database.seed

Two halves:
- generate_dataset() is pure: a fixed random seed always produces the same
  frozen dataset, and it never touches the database.
- seed_database() writes that dataset in ONE transaction. It inserts only into
  an empty database, reports "already seeded" if this dataset is present, and
  never deletes, truncates or updates anything.
"""

from __future__ import annotations

import random
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.database.session import create_owner_engine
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

SEED = 20261204

IST = timezone(timedelta(hours=5, minutes=30), "IST")
# The dataset describes the six months up to this moment.
AS_OF = datetime(2026, 12, 4, 18, 0, tzinfo=IST)
WINDOW_START = datetime(2026, 6, 5, tzinfo=IST)

# Every seeded SKU starts with this prefix; its presence marks a seeded database.
SKU_PREFIX = "QMS-"
# Arbitrary constant: serializes concurrent seed runs (see seed_database).
ADVISORY_LOCK_KEY = 7_420_261_204

CUSTOMER_COUNT = 100
ORDER_COUNT = 300
REVIEW_COUNT = 125

MODELS = (Customer, Product, Order, OrderItem, Payment, Review)
CENT = Decimal("0.01")


# --------------------------------------------------------------------------
# Reference data
# --------------------------------------------------------------------------

FIRST_NAMES = (
    "Aarav", "Vivaan", "Aditya", "Arjun", "Rohan", "Karthik", "Siddharth",
    "Rahul", "Vikram", "Nikhil", "Pranav", "Harsh", "Manish", "Suresh",
    "Imran", "Gurpreet", "Ananya", "Diya", "Priya", "Sneha", "Kavya",
    "Meera", "Isha", "Pooja", "Neha", "Riya", "Lakshmi", "Divya", "Aisha",
    "Fatima", "Simran", "Tanvi", "Shreya", "Nandini", "Deepika", "Anjali",
)
LAST_NAMES = (
    "Sharma", "Verma", "Patel", "Iyer", "Nair", "Reddy", "Gupta", "Mehta",
    "Joshi", "Kulkarni", "Banerjee", "Chatterjee", "Das", "Singh", "Khan",
    "Menon", "Rao", "Pillai", "Desai", "Shah", "Agarwal", "Mishra", "Bose",
    "Kapoor", "Malhotra", "Naidu", "Hegde", "Saxena",
)
EMAIL_DOMAINS = ("example.com", "example.in", "example.org", "example.net")

# (city, relative share of customers)
CITIES = (
    ("Mumbai", 14), ("Delhi", 13), ("Bengaluru", 13), ("Hyderabad", 9),
    ("Chennai", 9), ("Pune", 8), ("Kolkata", 8), ("Ahmedabad", 6),
    ("Jaipur", 5), ("Lucknow", 4), ("Kochi", 4), ("Chandigarh", 3),
    ("Indore", 3), ("Bhubaneswar", 2),
)

CATEGORY_CODES = {
    "Electronics": "ELE",
    "Home & Kitchen": "HOM",
    "Fashion": "FAS",
    "Books": "BOO",
    "Beauty & Personal Care": "BEA",
    "Sports & Fitness": "SPO",
    "Groceries": "GRO",
}

# (name, category, current price in INR, popularity weight, discontinued from)
# Discontinued products are inactive today and are never ordered after that date.
CATALOGUE = (
    ("Wireless Earbuds Pro", "Electronics", "2499.00", 9, None),
    ("Smartphone 5G 128GB", "Electronics", "18999.00", 4, None),
    ("Bluetooth Speaker Mini", "Electronics", "1499.00", 5, date(2026, 10, 1)),
    ("Smartwatch Fit 2", "Electronics", "3999.00", 5, None),
    ("Laptop 14-inch Core i5", "Electronics", "52999.00", 2, None),
    ("Power Bank 20000mAh", "Electronics", "1299.00", 7, None),
    ("Pressure Cooker 5L", "Home & Kitchen", "2199.00", 5, None),
    ("Non-Stick Tawa 28cm", "Home & Kitchen", "799.00", 6, None),
    ("Mixer Grinder 750W", "Home & Kitchen", "3499.00", 3, None),
    ("Steel Water Bottle 1L", "Home & Kitchen", "449.00", 8, None),
    ("Cotton Bedsheet Set Double", "Home & Kitchen", "1199.00", 4, None),
    ("Men's Cotton Kurta", "Fashion", "899.00", 6, None),
    ("Women's Silk Saree", "Fashion", "4599.00", 3, None),
    ("Running Shoes", "Fashion", "2999.00", 5, None),
    ("Denim Jeans Slim Fit", "Fashion", "1599.00", 6, None),
    ("Leather Wallet", "Fashion", "699.00", 4, None),
    ("Indian Cooking Essentials", "Books", "499.00", 3, None),
    ("Python Programming Handbook", "Books", "799.00", 3, None),
    ("Bestselling Thriller Novel", "Books", "349.00", 4, None),
    ("Children's Story Collection", "Books", "299.00", 2, None),
    ("Herbal Face Wash 150ml", "Beauty & Personal Care", "249.00", 8, None),
    ("Ayurvedic Hair Oil 200ml", "Beauty & Personal Care", "325.00", 6, None),
    ("Sunscreen SPF 50", "Beauty & Personal Care", "599.00", 5, None),
    ("Beard Grooming Kit", "Beauty & Personal Care", "1099.00", 2, date(2026, 9, 1)),
    ("Yoga Mat 6mm", "Sports & Fitness", "899.00", 5, None),
    ("Kashmir Willow Cricket Bat", "Sports & Fitness", "1899.00", 3, None),
    ("Adjustable Dumbbell Set", "Sports & Fitness", "4999.00", 2, None),
    ("Badminton Racket Pair", "Sports & Fitness", "1299.00", 3, None),
    ("Premium Basmati Rice 5kg", "Groceries", "749.00", 9, None),
    ("Assam Tea 500g", "Groceries", "399.00", 8, None),
)

# Order volume by month: quieter monsoon, festive peak around Diwali (8 Nov 2026).
MONTH_WEIGHTS = {6: 0.8, 7: 0.85, 8: 1.0, 9: 1.0, 10: 1.35, 11: 1.5, 12: 1.1}
# Festive sale: line prices were 10% below today's catalogue price.
SALE_START, SALE_END = date(2026, 10, 10), date(2026, 11, 10)
SALE_FACTOR = Decimal("0.90")

REVIEW_COMMENTS = {
    5: ("Excellent quality, exactly as described.", "Absolutely love it, worth every rupee.",
        "Fast delivery and great packaging.", "Best purchase this year.",
        "Highly recommended, will buy again."),
    4: ("Good product, minor issues with packaging.", "Value for money.",
        "Works well, delivery took a little longer.", "Quite satisfied overall.",
        "Good quality for the price."),
    3: ("Average, does the job.", "Okay product, expected slightly better quality.",
        "Decent but a bit overpriced.", "Not bad, not great."),
    2: ("Quality is below expectations.", "Stopped working properly within weeks.",
        "Size and colour differ from the photos.", "Would not buy again."),
    1: ("Very poor quality, requested a return.", "Arrived damaged.",
        "Completely different from the description.", "Waste of money."),
}


# --------------------------------------------------------------------------
# Dataset: plain frozen records, so two generations can be compared with ==
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CustomerSeed:
    name: str
    email: str
    city: str
    created_at: datetime


@dataclass(frozen=True)
class ProductSeed:
    name: str
    sku: str
    category: str
    price: Decimal
    is_active: bool


@dataclass(frozen=True)
class OrderItemSeed:
    product_index: int
    quantity: int
    unit_price: Decimal


@dataclass(frozen=True)
class PaymentSeed:
    amount: Decimal
    status: PaymentStatus
    created_at: datetime
    paid_at: datetime | None


@dataclass(frozen=True)
class OrderSeed:
    customer_index: int
    status: OrderStatus
    created_at: datetime
    items: tuple[OrderItemSeed, ...]
    payment: PaymentSeed


@dataclass(frozen=True)
class ReviewSeed:
    customer_index: int
    product_index: int
    rating: int
    comment: str | None
    created_at: datetime


@dataclass(frozen=True)
class SeedDataset:
    customers: tuple[CustomerSeed, ...]
    products: tuple[ProductSeed, ...]
    orders: tuple[OrderSeed, ...]
    reviews: tuple[ReviewSeed, ...]

    def counts(self) -> dict[str, int]:
        return {
            "customers": len(self.customers),
            "products": len(self.products),
            "orders": len(self.orders),
            "order_items": sum(len(o.items) for o in self.orders),
            "payments": len(self.orders),
            "reviews": len(self.reviews),
        }


# --------------------------------------------------------------------------
# Generation (pure; all randomness comes from one seeded Random instance)
# --------------------------------------------------------------------------

def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _random_time_on(rng: random.Random, day: date) -> datetime:
    last_hour = 17 if day == AS_OF.date() else 22  # nothing after AS_OF
    return datetime.combine(
        day,
        time(rng.randint(8, last_hour), rng.randint(0, 59), rng.randint(0, 59)),
        tzinfo=IST,
    )


def _generate_products() -> tuple[ProductSeed, ...]:
    per_category: Counter[str] = Counter()
    products = []
    for name, category, price, _popularity, discontinued in CATALOGUE:
        per_category[category] += 1
        sku = f"{SKU_PREFIX}{CATEGORY_CODES[category]}-{per_category[category]:03d}"
        products.append(ProductSeed(name, sku, category, Decimal(price), discontinued is None))
    return tuple(products)


def _generate_customer_identities(rng: random.Random) -> list[tuple[str, str, str]]:
    pairs = [(f, l) for f in FIRST_NAMES for l in LAST_NAMES]
    seen_emails: set[str] = set()  # membership checks only; never iterated
    identities = []
    for first, last in rng.sample(pairs, CUSTOMER_COUNT):
        local = rng.choice((f"{first}.{last}", f"{first}{last}", f"{first}.{last[0]}{rng.randint(1, 99)}"))
        email = f"{local}@{rng.choice(EMAIL_DOMAINS)}".lower()
        suffix = 2
        while email in seen_emails:  # keeps lower(email) unique
            email = f"{local}{suffix}@{email.split('@')[1]}".lower()
            suffix += 1
        seen_emails.add(email)
        city = rng.choices([c for c, _ in CITIES], weights=[w for _, w in CITIES])[0]
        identities.append((f"{first} {last}", email, city))
    return identities


def _order_and_payment_status(
    rng: random.Random, created_at: datetime
) -> tuple[OrderStatus, PaymentStatus]:
    age_days = (AS_OF - created_at).days
    roll = rng.random()
    if roll < 0.08:
        order_status = OrderStatus.CANCELLED
    elif age_days <= 3:
        order_status = rng.choices(
            (OrderStatus.PENDING, OrderStatus.PAID, OrderStatus.SHIPPED), (45, 30, 25)
        )[0]
    elif age_days <= 6:
        order_status = rng.choices(
            (OrderStatus.PAID, OrderStatus.SHIPPED, OrderStatus.DELIVERED), (10, 50, 40)
        )[0]
    elif age_days <= 10:
        order_status = rng.choices((OrderStatus.SHIPPED, OrderStatus.DELIVERED), (30, 70))[0]
    elif roll < 0.11:
        order_status = OrderStatus.PENDING  # stalled checkout
    else:
        order_status = OrderStatus.DELIVERED

    if order_status is OrderStatus.PENDING:
        # Recent: usually still in progress. Stalled: the attempt failed, or it is
        # stuck awaiting confirmation (a realistic case analysts look for).
        in_progress_share = 75 if age_days <= 3 else 40
        payment_status = rng.choices(
            (PaymentStatus.PENDING, PaymentStatus.FAILED), (in_progress_share, 100 - in_progress_share)
        )[0]
    elif order_status is OrderStatus.CANCELLED:
        # Refunded = money was received, then returned. Failed = never received.
        payment_status = rng.choices((PaymentStatus.REFUNDED, PaymentStatus.FAILED), (65, 35))[0]
    else:
        payment_status = PaymentStatus.COMPLETED
    return order_status, payment_status


def _quantity(rng: random.Random, price: Decimal) -> int:
    if price >= 10000:
        return rng.choices((1, 2), (92, 8))[0]
    if price >= 2000:
        return rng.choices((1, 2, 3), (75, 20, 5))[0]
    return rng.choices((1, 2, 3, 4, 5), (45, 28, 14, 8, 5))[0]


def generate_dataset(seed: int = SEED) -> SeedDataset:
    rng = random.Random(seed)
    products = _generate_products()
    identities = _generate_customer_identities(rng)

    # Purchasing frequency: a few heavy buyers, many occasional ones.
    customer_weights = [
        rng.choices((8.0, 3.0, 1.0, 0.5), (10, 25, 50, 15))[0] for _ in identities
    ]

    days = [WINDOW_START.date() + timedelta(n) for n in range((AS_OF.date() - WINDOW_START.date()).days + 1)]
    day_weights = [MONTH_WEIGHTS[d.month] for d in days]

    planned = sorted(
        (
            (_random_time_on(rng, rng.choices(days, day_weights)[0]),
             rng.choices(range(len(identities)), customer_weights)[0])
            for _ in range(ORDER_COUNT)
        ),
    )  # chronological, so order ids increase with time

    orders = []
    for created_at, customer_index in planned:
        available = [
            i for i, entry in enumerate(CATALOGUE)
            if entry[4] is None or created_at.date() < entry[4]
        ]
        weights = [CATALOGUE[i][3] for i in available]
        line_count = min(rng.choices((1, 2, 3, 4), (38, 32, 20, 10))[0], len(available))
        chosen: list[int] = []
        while len(chosen) < line_count:  # distinct products: one line per product
            pick = rng.choices(available, weights)[0]
            if pick not in chosen:
                chosen.append(pick)

        on_sale = SALE_START <= created_at.date() <= SALE_END
        items = []
        for product_index in chosen:
            price = products[product_index].price
            unit_price = _money(price * SALE_FACTOR) if on_sale else price
            items.append(OrderItemSeed(product_index, _quantity(rng, price), unit_price))

        order_status, payment_status = _order_and_payment_status(rng, created_at)
        payment_created = created_at + timedelta(minutes=rng.randint(1, 10))
        paid_at = (
            payment_created + timedelta(seconds=rng.randint(5, 600))
            if payment_status in (PaymentStatus.COMPLETED, PaymentStatus.REFUNDED)
            else None
        )
        amount = sum((i.unit_price * i.quantity for i in items), Decimal("0"))
        orders.append(
            OrderSeed(
                customer_index, order_status, created_at, tuple(items),
                PaymentSeed(_money(amount), payment_status, payment_created, paid_at),
            )
        )

    # Customers signed up before their first order; non-buyers any time in the last 18 months.
    first_order: dict[int, datetime] = {}
    for order in orders:
        first_order.setdefault(order.customer_index, order.created_at)
    customers = []
    for index, (name, email, city) in enumerate(identities):
        if index in first_order:
            created = first_order[index] - timedelta(days=rng.randint(1, 365), seconds=rng.randint(0, 86_399))
        else:
            created = AS_OF - timedelta(days=rng.randint(2, 540), seconds=rng.randint(0, 86_399))
        customers.append(CustomerSeed(name, email, city, created))

    # Reviews: only for delivered purchases, once per customer/product pair.
    # Each product has its own quality level, so average ratings differ.
    quality = [rng.uniform(2.0, 4.8) for _ in products]
    candidates: dict[tuple[int, int], datetime] = {}
    for order in orders:
        if order.status is OrderStatus.DELIVERED:
            for item in order.items:
                key = (order.customer_index, item.product_index)
                review_at = order.created_at + timedelta(days=rng.randint(4, 25), seconds=rng.randint(0, 86_399))
                if review_at <= AS_OF:
                    candidates.setdefault(key, review_at)
    reviews = []
    for key in sorted(rng.sample(list(candidates), REVIEW_COUNT), key=candidates.__getitem__):
        customer_index, product_index = key
        rating = max(1, min(5, round(rng.gauss(quality[product_index], 1.0))))
        comment = None if rng.random() < 0.15 else rng.choice(REVIEW_COMMENTS[rating])
        reviews.append(ReviewSeed(customer_index, product_index, rating, comment, candidates[key]))

    return SeedDataset(tuple(customers), products, tuple(orders), tuple(reviews))


# --------------------------------------------------------------------------
# Writing to the database
# --------------------------------------------------------------------------

class SeedRefusedError(RuntimeError):
    """The database has data that did not come from this seed."""


@dataclass(frozen=True)
class SeedResult:
    status: Literal["seeded", "already_seeded"]
    counts: dict[str, int]


def _table_counts(session: Session) -> dict[str, int]:
    return {
        model.__tablename__: session.scalar(select(func.count()).select_from(model))
        for model in MODELS
    }


def _contains_seed(session: Session, dataset: SeedDataset) -> bool:
    """True only if every seed product (SKU and name) and every seed customer email is present.

    A lone product that merely uses the QMS- prefix does not count; such a
    database is not empty, so seed_database() refuses it instead.
    """
    expected_products = {(p.sku, p.name) for p in dataset.products}
    found_products = {
        tuple(row)
        for row in session.execute(
            select(Product.sku, Product.name).where(Product.sku.startswith(SKU_PREFIX))
        )
    }
    emails = [c.email for c in dataset.customers]
    found_customers = session.scalar(
        select(func.count()).select_from(Customer).where(Customer.email.in_(emails))
    )
    return expected_products <= found_products and found_customers == len(emails)


def _insert(session: Session, dataset: SeedDataset) -> None:
    # Flushing table by table sends INSERTs in dependency order; nothing is
    # committed until the surrounding transaction ends.
    customers = [
        Customer(name=c.name, email=c.email, city=c.city, created_at=c.created_at)
        for c in dataset.customers
    ]
    session.add_all(customers)
    session.flush()

    products = [
        Product(name=p.name, sku=p.sku, category=p.category, price=p.price, is_active=p.is_active)
        for p in dataset.products
    ]
    session.add_all(products)
    session.flush()

    for o in dataset.orders:
        session.add(
            Order(
                customer=customers[o.customer_index],
                status=o.status,
                created_at=o.created_at,
                items=[
                    OrderItem(product=products[i.product_index], quantity=i.quantity, unit_price=i.unit_price)
                    for i in o.items
                ],
                payments=[
                    Payment(
                        amount=o.payment.amount,
                        status=o.payment.status,
                        created_at=o.payment.created_at,
                        paid_at=o.payment.paid_at,
                    )
                ],
            )
        )
    session.flush()

    session.add_all(
        Review(
            customer=customers[r.customer_index],
            product=products[r.product_index],
            rating=r.rating,
            comment=r.comment,
            created_at=r.created_at,
        )
        for r in dataset.reviews
    )
    session.flush()


def seed_database(
    session_factory: sessionmaker[Session],
    dataset: SeedDataset | None = None,
) -> SeedResult:
    """Insert the dataset into an empty database, all-or-nothing.

    Raises SeedRefusedError if the database holds data that is not this seed.
    Any other error propagates after the transaction has been rolled back.
    """
    dataset = dataset if dataset is not None else generate_dataset()

    # session.begin() commits when the block ends normally and rolls back
    # everything (including rows already flushed) if an exception escapes.
    with session_factory() as session, session.begin():
        # Two seed runs at once would both see an empty database; this
        # transaction-scoped lock makes the second wait, then see the first's data.
        session.execute(select(func.pg_advisory_xact_lock(ADVISORY_LOCK_KEY)))

        existing = _table_counts(session)
        if _contains_seed(session, dataset):
            return SeedResult("already_seeded", existing)
        if any(existing.values()):
            non_empty = ", ".join(f"{t}={n}" for t, n in existing.items() if n)
            raise SeedRefusedError(
                f"database already contains unrelated data ({non_empty}); "
                "seeding only runs against an empty schema"
            )

        _insert(session, dataset)
        counts = _table_counts(session)

    return SeedResult("seeded", counts)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def _distribution(values) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(Counter(values).items()))


def _print_summary(dataset: SeedDataset, counts: dict[str, int]) -> None:
    print("Inserted rows:")
    for table, count in counts.items():
        print(f"  {table:<12} {count}")
    orders = dataset.orders
    revenue = sum(
        (o.payment.amount for o in orders if o.payment.status is PaymentStatus.COMPLETED),
        Decimal("0"),
    )
    print(f"Order statuses:   {_distribution(str(o.status) for o in orders)}")
    print(f"Payment statuses: {_distribution(str(o.payment.status) for o in orders)}")
    print(f"Review ratings:   {_distribution(r.rating for r in dataset.reviews)}")
    print(f"Order dates:      {orders[0].created_at:%Y-%m-%d} to {orders[-1].created_at:%Y-%m-%d} (IST)")
    print(f"Completed revenue: INR {revenue:,}")


def main(session_factory: sessionmaker[Session] | None = None) -> int:
    # An administrative command: it writes application data, so it connects as
    # the owner role (OWNER_DB_USER), never as the runtime role.
    if session_factory is None:
        session_factory = sessionmaker(bind=create_owner_engine())
    target = session_factory.kw["bind"].url
    print(f"Seeding database '{target.database}' on {target.host}:{target.port} (seed {SEED})")
    dataset = generate_dataset()
    try:
        result = seed_database(session_factory, dataset)
    except SeedRefusedError as exc:
        print(f"Refused, nothing inserted: {exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError as exc:
        print(f"Seed failed and was rolled back, nothing inserted: {type(exc).__name__}: "
              f"{str(exc).splitlines()[0]}", file=sys.stderr)
        return 1

    if result.status == "already_seeded":
        print("Seed data already present; nothing inserted. Current rows:")
        for table, count in result.counts.items():
            print(f"  {table:<12} {count}")
        return 0

    _print_summary(dataset, result.counts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
