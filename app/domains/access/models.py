import uuid

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPk


class CustomRole(UUIDPk, Timestamps, Base):
    __tablename__ = "custom_roles"
    __table_args__ = (UniqueConstraint("organization_id", "name"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    permissions: Mapped[list[str]] = mapped_column(JSONB, default=list)


class CustomRoleBinding(UUIDPk, Timestamps, Base):
    __tablename__ = "custom_role_bindings"
    __table_args__ = (
        CheckConstraint("subject_type IN ('user', 'department')", name="subject_type"),
        CheckConstraint(
            "(boundary = 'organization' AND boundary_id IS NULL) OR "
            "(boundary IN ('department', 'kb_space', 'kb_document') AND boundary_id IS NOT NULL)",
            name="boundary",
        ),
        UniqueConstraint(
            "role_id",
            "subject_type",
            "subject_id",
            "boundary",
            "boundary_id",
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_custom_role_bindings_org_subject", "organization_id", "subject_type", "subject_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    role_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("custom_roles.id", ondelete="CASCADE"))
    subject_type: Mapped[str] = mapped_column(String(16))
    subject_id: Mapped[uuid.UUID]
    boundary: Mapped[str] = mapped_column(String(16))
    boundary_id: Mapped[uuid.UUID | None]
