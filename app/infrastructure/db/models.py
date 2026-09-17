"""Import all models so Alembic and metadata see them."""

from app.infrastructure.db.base import Base
from app.organizations.models import (
    Organization,
    Plan,
    Subscription,
    Workspace,
    WorkspaceMember,
)
from app.departments.models import Department
from app.users.models import (
    CsvImportError,
    CsvImportJob,
    OnboardingToken,
    Role,
    User,
)
from app.lessons.models import Asset, Block, Lesson, LessonVersion
from app.assignments.models import Assignment, Attempt, AttemptAnswer
from app.events.models import OutboxEvent
from app.notifications.models import EmailTask

__all__ = [
    "Base",
    "Organization",
    "Workspace",
    "WorkspaceMember",
    "Plan",
    "Subscription",
    "Role",
    "Department",
    "User",
    "OnboardingToken",
    "CsvImportJob",
    "CsvImportError",
    "Lesson",
    "LessonVersion",
    "Block",
    "Asset",
    "Assignment",
    "Attempt",
    "AttemptAnswer",
    "OutboxEvent",
    "EmailTask",
]
