from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

if TYPE_CHECKING:
    from app.models.customer import Customer
    from app.models.product import Product


class Review(Base):
    __tablename__ = "reviews"
    __table_args__ = (
        # One review per customer per product. Its index (customer_id, product_id)
        # also serves lookups by customer_id, so that column needs no separate index.
        UniqueConstraint("customer_id", "product_id"),
        CheckConstraint("rating BETWEEN 1 AND 5", name="rating_range"),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    # RESTRICT: reviews are historical data, so a customer or product that has
    # reviews cannot be hard-deleted. Retire products with is_active=False.
    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="RESTRICT")
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"), index=True
    )
    rating: Mapped[int]
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    customer: Mapped[Customer] = relationship(back_populates="reviews")
    product: Mapped[Product] = relationship(back_populates="reviews")

    def __repr__(self) -> str:
        return (
            f"<Review id={self.id} customer_id={self.customer_id} "
            f"product_id={self.product_id} rating={self.rating}>"
        )
