from typing import Literal

type Boundary = Literal["organization", "department", "kb_space", "kb_document"]
type SubjectType = Literal["user", "department"]

KB_PERMISSIONS = frozenset({"kb.read", "kb.write", "kb.approve", "kb.manage"})
DOMAINS = (
    "employees",
    "departments",
    "courses",
    "lessons",
    "assignments",
    "analytics",
    "audit",
    "calendar",
    "notifications",
    "organization",
    "kb",
    "roles",
)


def catalog() -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for domain in DOMAINS:
        actions = ["read", "write"]
        if domain in ("kb", "roles"):
            actions += ["manage", "approve", "delegate"]
        for action in actions:
            code = f"{domain}.{action}"
            entries.append(
                {
                    "code": code,
                    "domain": domain,
                    "action": action,
                    "boundaries": ["organization", "department", "kb_space", "kb_document"]
                    if code in KB_PERMISSIONS
                    else ["organization"],
                    "enforced": code in KB_PERMISSIONS,
                }
            )
    return entries
