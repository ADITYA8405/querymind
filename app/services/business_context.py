"""Business meaning of the retail schema, kept apart from its structure.

Structure (types, keys, constraints) is read from the SQLAlchemy models by
schema_service. This module holds only what the models cannot express: what
tables, columns and values mean. Entries are keyed by table and column name;
schema_service rejects any entry that does not match a real column, so this
registry cannot silently drift from the models.

Only meanings established by the models, their constraints or agreed project
decisions belong here. Anything not yet agreed goes in OPEN_DEFINITIONS.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class OpenDefinition:
    """A business term whose definition has deliberately not been decided."""

    term: str
    note: str
    candidate_interpretations: tuple[str, ...]
    open_questions: tuple[str, ...]
    status: str = "unresolved"


@dataclass(frozen=True)
class BusinessContext:
    tables: dict[str, str] = field(default_factory=dict)
    columns: dict[str, dict[str, str]] = field(default_factory=dict)
    open_definitions: tuple[OpenDefinition, ...] = ()


TABLE_DESCRIPTIONS = {
    "customers": "Customers of the store. One row per customer.",
    "products": "Product catalogue with each product's current price and whether it is still sold.",
    "orders": "Orders placed by customers. Each order belongs to exactly one customer; its lines are in order_items.",
    "order_items": "Lines of an order: one row per product in an order, with the quantity and the price paid per unit.",
    "payments": "Payment records for orders. An order can have multiple payment records.",
    "reviews": "Product reviews written by customers. A customer can review a given product at most once.",
}

COLUMN_DESCRIPTIONS = {
    "customers": {
        "name": "Customer's full name.",
        "email": "Customer's email address. Unique regardless of letter case.",
        "city": "Customer's city. May be NULL.",
        "created_at": "When the customer record was created.",
    },
    "products": {
        "name": "Product name.",
        "sku": "Stock-keeping unit: the product's unique code.",
        "category": "Product category name.",
        "price": (
            "Current list price per unit. Prices in past orders are recorded in "
            "order_items.unit_price and can differ from this value."
        ),
        "is_active": (
            "Whether the product is currently sold. Retired products are marked inactive "
            "rather than deleted, so they still appear in historical order items."
        ),
    },
    "orders": {
        "customer_id": "The customer who placed the order.",
        "status": "Current state of the order.",
        "created_at": "When the order was placed.",
    },
    "order_items": {
        "order_id": "The order this line belongs to.",
        "product_id": "The product purchased on this line.",
        "quantity": "Number of units of the product purchased on this line. Always greater than 0.",
        "unit_price": (
            "Price per unit at the time of purchase (a historical snapshot). "
            "Not necessarily the product's current products.price."
        ),
    },
    "payments": {
        "order_id": "The order this payment record belongs to.",
        "amount": "Amount of this payment record. Always greater than 0.",
        "status": (
            "State of the payment. 'completed': payment successfully received. "
            "'refunded': payment was received and subsequently returned. "
            "'failed': the attempt did not succeed and no money was received. "
            "'pending': payment not yet received."
        ),
        "paid_at": (
            "When the money was received. NULL when no money was received (pending or failed). "
            "For refunded payments it is the original receipt time; there is no refund timestamp."
        ),
        "created_at": "When the payment record was created.",
    },
    "reviews": {
        "customer_id": "The customer who wrote the review.",
        "product_id": "The product being reviewed.",
        "rating": "Star rating from 1 (lowest) to 5 (highest).",
        "comment": "Optional free-text review. May be NULL.",
        "created_at": "When the review was written.",
    },
}

OPEN_DEFINITIONS = (
    OpenDefinition(
        term="revenue",
        note=(
            "No canonical revenue definition has been agreed. The candidates below are "
            "different metrics and can give different results; none of them is the default."
        ),
        candidate_interpretations=(
            "Gross sales: value of order lines (order_items.quantity * order_items.unit_price).",
            "Completed-payment revenue: payments.amount of payments with status 'completed'.",
            "Net revenue after refunds: money received minus money returned.",
        ),
        open_questions=(
            "Which of the candidate metrics does 'revenue' mean?",
            "Do cancelled or pending orders count towards gross sales?",
            "Which timestamp places revenue in a period: orders.created_at or payments.paid_at?",
        ),
    ),
)

BUSINESS_CONTEXT = BusinessContext(
    tables=TABLE_DESCRIPTIONS,
    columns=COLUMN_DESCRIPTIONS,
    open_definitions=OPEN_DEFINITIONS,
)
