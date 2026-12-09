from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Identity, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

if TYPE_CHECKING:
    from app.models.order import Order
    from app.models.review import Review


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    # Uniqueness is enforced case-insensitively by the lower(email) index below,
    # so "Bob@x.com" and "bob@x.com" cannot both exist. The original casing is kept.
    email: Mapped[str] = mapped_column(String(320))
    city: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # passive_deletes="all": the ORM never touches orders when a customer is
    # deleted; the database's ON DELETE RESTRICT refuses the delete instead.
    orders: Mapped[list[Order]] = relationship(
        back_populates="customer", passive_deletes="all"
    )
    # Reviews are historical data too (ON DELETE RESTRICT), so same treatment.
    reviews: Mapped[list[Review]] = relationship(
        back_populates="customer", passive_deletes="all"
    )

    __table_args__ = (
        # Functional unique index; a plain UNIQUE constraint can only cover
        # columns, not expressions. The name is explicit because the naming
        # convention's column-based tokens do not apply to an expression.
        Index("uq_customers_email_lower", func.lower(email), unique=True),
    )

    def __repr__(self) -> str:
        return f"<Customer id={self.id} email={self.email!r}>"
