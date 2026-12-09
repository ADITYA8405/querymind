from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, Identity, Numeric, String, true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

if TYPE_CHECKING:
    from app.models.order import OrderItem
    from app.models.review import Review


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price >= 0", name="price_non_negative"),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    sku: Mapped[str] = mapped_column(String(64), unique=True)
    category: Mapped[str] = mapped_column(String(100), index=True)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    # Products are retired with is_active=False rather than deleted, because
    # order_items must keep pointing at the products that were actually sold.
    is_active: Mapped[bool] = mapped_column(default=True, server_default=true())

    order_items: Mapped[list[OrderItem]] = relationship(
        back_populates="product", passive_deletes="all"
    )
    reviews: Mapped[list[Review]] = relationship(
        back_populates="product", passive_deletes="all"
    )

    def __repr__(self) -> str:
        return f"<Product id={self.id} sku={self.sku!r}>"
