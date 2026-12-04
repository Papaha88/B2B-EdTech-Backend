"""Organization registration, reference data seeding and slugs."""

import re
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.errors import ConflictError, field_error
from app.core.events import emit_event
from app.core.permissions import ROLE_CODES, ROLE_NAMES
from app.core.security import hash_password
from app.db.base import SubscriptionStatus, UserStatus, WorkspaceKind
from app.db.models import Organization, Plan, Role, Subscription, User, Workspace, WorkspaceMember

DEFAULT_PLANS = (
    {
        "code": "free",
        "name": "Free",
        "max_employees": 25,
        "price_monthly_usd": 0,
        "price_monthly_rub": 0,
        "ai_requests_per_day": 10,
        "ai_quota_per_employee": False,
        "ai_custom_provider": False,
    },
    {
        "code": "starter",
        "name": "Starter",
        "max_employees": 100,
        "price_monthly_usd": 29,
        "price_monthly_rub": 2990,
        "ai_requests_per_day": 30,
        "ai_quota_per_employee": True,
        "ai_custom_provider": False,
    },
    {
        "code": "team",
        "name": "Team",
        "max_employees": 500,
        "price_monthly_usd": 99,
        "price_monthly_rub": 9990,
        "ai_requests_per_day": 100,
        "ai_quota_per_employee": True,
        "ai_custom_provider": False,
    },
    {
        "code": "business",
        "name": "Business",
        "max_employees": 2000,
        "price_monthly_usd": None,
        "price_monthly_rub": 24990,
        "ai_requests_per_day": 300,
        "ai_quota_per_employee": True,
        "ai_custom_provider": True,
    },
    {
        "code": "enterprise",
        "name": "Enterprise",
        "max_employees": 100000,
        "price_monthly_usd": None,
        "price_monthly_rub": None,
        "ai_requests_per_day": 300,
        "ai_quota_per_employee": True,
        "ai_custom_provider": True,
    },
)

_TRANSLIT = dict(
    zip(
        "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
        [
            "a",
            "b",
            "v",
            "g",
            "d",
            "e",
            "e",
            "zh",
            "z",
            "i",
            "y",
            "k",
            "l",
            "m",
            "n",
            "o",
            "p",
            "r",
            "s",
            "t",
            "u",
            "f",
            "h",
            "ts",
            "ch",
            "sh",
            "sch",
            "",
            "y",
            "",
            "e",
            "yu",
            "ya",
        ],
        strict=True,
    )
)


def slugify(name: str) -> str:
    lowered = "".join(_TRANSLIT.get(ch, ch) for ch in name.lower())
    slug = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")[:56].strip("-")
    return slug or "org"


async def ensure_reference_data(session: AsyncSession) -> None:
    await session.execute(
        insert(Role)
        .values([{"id": uuid.uuid4(), "code": c, "name": ROLE_NAMES[c]} for c in ROLE_CODES])
        .on_conflict_do_nothing(index_elements=["code"])
    )
    await session.execute(
        insert(Plan)
        .values([{"id": uuid.uuid4(), "is_active": True, **p} for p in DEFAULT_PLANS])
        .on_conflict_do_nothing(index_elements=["code"])
    )


async def _unique_slug(session: AsyncSession, base: str) -> str:
    taken = set(await session.scalars(select(Organization.slug).where(Organization.slug.like(f"{base}%"))))
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


async def register_organization(
    session: AsyncSession,
    *,
    organization_name: str,
    admin_email: str,
    admin_password: str,
    admin_first_name: str,
    admin_last_name: str,
    admin_status: UserStatus = UserStatus.active,
) -> tuple[Organization, User]:
    await ensure_reference_data(session)
    email = admin_email.strip().lower()
    if await session.scalar(
        select(User.id)
        .where(
            User.email == email,
            User.role_code == "admin",
            User.status != UserStatus.pending,
        )
        .limit(1)
    ):
        raise ConflictError(
            "An administrator with this email already exists",
            errors=[field_error("admin_email", "EMAIL_TAKEN")],
        )
    name = organization_name.strip()
    org = Organization(id=uuid.uuid4(), name=name, slug=await _unique_slug(session, slugify(name)))
    session.add(org)
    await session.flush()
    workspace = Workspace(
        id=uuid.uuid4(),
        kind=WorkspaceKind.organization,
        name=f"{name} workspace"[:255],
        owner_organization_id=org.id,
    )
    session.add(workspace)
    await session.flush()
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(),
            workspace_id=workspace.id,
            organization_id=org.id,
            can_read=True,
            can_write=True,
            can_assign=True,
        )
    )
    admin = User(
        id=uuid.uuid4(),
        organization_id=org.id,
        email=email,
        first_name=admin_first_name.strip(),
        last_name=admin_last_name.strip(),
        password_hash=await hash_password(admin_password),
        status=admin_status,
        role_code="admin",
    )
    session.add(admin)
    session.add(
        Subscription(
            id=uuid.uuid4(), organization_id=org.id, plan_code="free", status=SubscriptionStatus.active
        )
    )
    await session.flush()
    record_action(
        session,
        organization_id=org.id,
        actor_id=admin.id,
        action="organization.created",
        target_type="organization",
        target_id=org.id,
        changes={"name": name, "status": "active"},
    )
    emit_event(
        session,
        "organization.created",
        aggregate_type="organization",
        aggregate_id=org.id,
        actor_id=admin.id,
        organization_id=org.id,
        workspace_id=workspace.id,
        payload={"organization_id": org.id, "admin_id": admin.id, "plan_code": "free"},
    )
    return org, admin
