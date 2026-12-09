"""Importing this package registers every model's table on Base.metadata.

Alembic's env.py imports it so that autogenerate can see all tables.
"""

from app.models.base import Base
from app.models.customer import Customer
from app.models.order import Order, OrderItem, OrderStatus
from app.models.payment import Payment, PaymentStatus
from app.models.product import Product
from app.models.review import Review

__all__ = [
    "Base",
    "Customer",
    "Order",
    "OrderItem",
    "OrderStatus",
    "Payment",
    "PaymentStatus",
    "Product",
    "Review",
]
