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
    UserRoleAssignment,
)
from app.lessons.models import Asset, Block, Course, Lesson, LessonVersion
from app.assignments.models import Assignment, Attempt, AttemptAnswer
from app.events.models import OutboxEvent
from app.notifications.models import EmailTask, NotificationTemplate
from app.audit.models import AuditRecord
from app.reviews.models import LessonReview
from app.ai.models import AiSession, AiActionLog, AiProposal
from app.notifications.in_app_models import Notification
from app.achievements.models import AchievementAward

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
    "UserRoleAssignment",
    "OnboardingToken",
    "CsvImportJob",
    "CsvImportError",
    "Course",
    "Lesson",
    "LessonVersion",
    "Block",
    "Asset",
    "Assignment",
    "Attempt",
    "AttemptAnswer",
    "OutboxEvent",
    "EmailTask",
    "NotificationTemplate",
    "AuditRecord",
    "LessonReview",
    "AiSession",
    "AiActionLog",
    "AiProposal",
    "Notification",
    "AchievementAward",
]
