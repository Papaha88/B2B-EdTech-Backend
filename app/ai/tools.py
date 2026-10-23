"""Tool definitions (OpenAI function-calling schema) and executors.

Each executor creates its own DB session (the SSE generator cannot rely on
the request-scoped session — see Litestar streaming lifecycle) and calls
the existing service-layer function, which enforces tenant isolation,
validation, outbox events and audit as usual.
"""

from __future__ import annotations

import json
import logging
import string
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db.engine import get_session_factory

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tool definitions (OpenAI function-calling format)
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    # --- Read tools ---
    {
        "type": "function",
        "function": {
            "name": "list_departments",
            "description": "List all departments in the organization with their IDs, names, paths and employee counts. Use this to find department IDs for assignments.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_employees",
            "description": "List employees, optionally filtered by department subtree. Returns id, email, first_name, last_name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "department_id": {"type": "string", "description": "Optional department ID to filter by subtree"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_courses",
            "description": "List existing courses in the organization.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_lessons",
            "description": "List existing lessons, optionally filtered by course or status.",
            "parameters": {
                "type": "object",
                "properties": {
                    "course_id": {"type": "string", "description": "Optional course ID"},
                    "status": {"type": "string", "enum": ["draft", "published", "archived"], "description": "Optional status filter"},
                },
                "required": [],
            },
        },
    },
    # --- Write tools ---
    {
        "type": "function",
        "function": {
            "name": "create_course",
            "description": "Create a new course.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Course title"},
                    "description": {"type": "string", "description": "Optional course description"},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_lesson",
            "description": "Create a new lesson (draft). After creating, add blocks, then publish. The lesson can be standalone (no course) or belong to a course.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Lesson title"},
                    "course_id": {"type": "string", "description": "Optional course ID to attach the lesson to"},
                    "description": {"type": "string", "description": "Optional lesson description"},
                    "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional tags"},
                    "retry_on_incorrect": {"type": "boolean", "description": "If true, employees can re-answer incorrect questions during the attempt. Default false."},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_text_block",
            "description": "Add a text content block to a lesson draft. Content is sanitized HTML/markdown (allowed tags: p, br, strong, em, ul, ol, li, h1-h4, blockquote, code, pre, a).",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string", "description": "Lesson ID"},
                    "content": {"type": "string", "description": "Text content (HTML or markdown subset)"},
                },
                "required": ["lesson_id", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_single_choice",
            "description": "Add a single-choice question block. The employee picks one option.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "prompt": {"type": "string", "description": "Question text"},
                    "options": {"type": "object", "description": "Mapping of short keys to option labels, e.g. {\"a\": \"Paris\", \"b\": \"London\"}", "additionalProperties": {"type": "string"}},
                    "correct_key": {"type": "string", "description": "The key of the correct option"},
                },
                "required": ["lesson_id", "prompt", "options", "correct_key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_multiple_choice",
            "description": "Add a multiple-choice question block. The employee picks several options.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "prompt": {"type": "string"},
                    "options": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Mapping of keys to labels"},
                    "correct_keys": {"type": "array", "items": {"type": "string"}, "description": "Keys of all correct options"},
                },
                "required": ["lesson_id", "prompt", "options", "correct_keys"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_matching",
            "description": "Add a matching question block. The employee matches left items to right items. Provide left and right as arrays of labels; correct_pairs maps each left label to the correct right label.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "prompt": {"type": "string"},
                    "left": {"type": "array", "items": {"type": "string"}, "description": "Left-side labels, e.g. [\"France\", \"Germany\"]"},
                    "right": {"type": "array", "items": {"type": "string"}, "description": "Right-side labels, e.g. [\"Paris\", \"Berlin\"]"},
                    "correct_pairs": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Maps each left label to the correct right label"},
                },
                "required": ["lesson_id", "prompt", "left", "right", "correct_pairs"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_definition",
            "description": "Add a definition card block (term + definition).",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "term": {"type": "string"},
                    "definition": {"type": "string"},
                },
                "required": ["lesson_id", "term", "definition"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_video_block",
            "description": "Add a video link block. URL must be HTTPS from youtube.com, youtu.be, vimeo.com, or rutube.ru.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "url": {"type": "string", "description": "Video URL (HTTPS, allowed providers only)"},
                },
                "required": ["lesson_id", "url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "publish_lesson",
            "description": "Publish a lesson. The lesson must have at least one block and a non-empty title. After publishing, the lesson can be assigned to employees.",
            "parameters": {
                "type": "object",
                "properties": {"lesson_id": {"type": "string"}},
                "required": ["lesson_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "assign_lesson",
            "description": "Assign a published lesson to employees and/or departments. At least one of employee_ids or department_ids must be provided. Department assignment expands to all active employees in the subtree.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "employee_ids": {"type": "array", "items": {"type": "string"}, "description": "Employee IDs to assign"},
                    "department_ids": {"type": "array", "items": {"type": "string"}, "description": "Department IDs (subtree expanded)"},
                    "is_required": {"type": "boolean", "description": "Whether the assignment is mandatory. Default true."},
                    "due_at": {"type": "string", "description": "Optional due date (ISO 8601)"},
                },
                "required": ["lesson_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "assign_course",
            "description": "Assign all published lessons in a course to employees and/or departments.",
            "parameters": {
                "type": "object",
                "properties": {
                    "course_id": {"type": "string"},
                    "employee_ids": {"type": "array", "items": {"type": "string"}},
                    "department_ids": {"type": "array", "items": {"type": "string"}},
                    "is_required": {"type": "boolean", "description": "Default true."},
                    "due_at": {"type": "string", "description": "Optional due date (ISO 8601)"},
                },
                "required": ["course_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "revoke_assignment",
            "description": "Revoke (unassign) a lesson from an employee. The assignment must not be completed. Use list_lessons + list_employees to find the assignment_id if needed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "assignment_id": {"type": "string", "description": "The assignment ID to revoke"},
                },
                "required": ["assignment_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_lesson",
            "description": "Update lesson metadata (title, description, tags, retry_on_incorrect). Only fields you provide are updated; others remain unchanged.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "title": {"type": "string", "description": "New title"},
                    "description": {"type": "string", "description": "New description"},
                    "tags": {"type": "array", "items": {"type": "string"}, "description": "New tags (replaces existing)"},
                    "retry_on_incorrect": {"type": "boolean", "description": "Allow re-answering incorrect questions"},
                },
                "required": ["lesson_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_block",
            "description": "Delete a block from a lesson draft. Blocks are re-numbered after deletion. Use get_lesson_detail to find block IDs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "block_id": {"type": "string", "description": "The block ID to delete"},
                },
                "required": ["lesson_id", "block_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reorder_blocks",
            "description": "Change the order of blocks in a lesson draft. Provide ALL block IDs in the desired order. Use get_lesson_detail first to get block IDs and the current draft_revision (expected_version).",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "block_ids": {"type": "array", "items": {"type": "string"}, "description": "All block IDs in the new desired order"},
                    "expected_version": {"type": "integer", "description": "Current draft_revision (for optimistic concurrency)"},
                },
                "required": ["lesson_id", "block_ids", "expected_version"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_lesson",
            "description": "Delete a lesson entirely. The lesson must not have active assignments (revoke them first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                },
                "required": ["lesson_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_lesson_detail",
            "description": "Get full lesson details including all blocks of the current version (with correct answers). Use this to inspect existing lesson content before editing.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                },
                "required": ["lesson_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_lesson_versions",
            "description": "List all versions of a lesson (draft, published, archived) with their version numbers, statuses and publication dates.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                },
                "required": ["lesson_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_lesson_version",
            "description": "Get a specific version of a lesson with all its blocks (including correct answers). Useful for viewing archived/published snapshots.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                    "version_number": {"type": "integer", "description": "The version number to retrieve"},
                },
                "required": ["lesson_id", "version_number"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_review_summary",
            "description": "Get aggregate review stats for a lesson: average rating (1-5), total reviews, and rating distribution.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lesson_id": {"type": "string"},
                },
                "required": ["lesson_id"],
            },
        },
    },
]


# Read-only tools for employee scenarios (lesson Q&A). They only ever see the
# calling employee's own assignments — the actor id comes from the session, not
# from the model.
LEARNER_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_my_lessons",
            "description": "List the lessons assigned to the current employee: id, title, assignment status, deadline and progress.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_my_lesson_text",
            "description": "Get the readable text of one of the employee's assigned lessons (text, definitions, video links; tests are not included).",
            "parameters": {
                "type": "object",
                "properties": {"lesson_id": {"type": "string", "description": "Lesson ID from list_my_lessons"}},
                "required": ["lesson_id"],
            },
        },
    },
]


def tool_names(definitions: list[dict[str, Any]]) -> frozenset[str]:
    return frozenset(d["function"]["name"] for d in definitions)


# ---------------------------------------------------------------------------
# Tool executors
# ---------------------------------------------------------------------------

def _ok(**data) -> dict[str, Any]:
    return {"success": True, **data}


def _err(msg: str) -> dict[str, Any]:
    return {"success": False, "error": msg}


def _uuid_arg(args: dict[str, Any], key: str) -> uuid.UUID | None:
    """Extract and validate a UUID from tool arguments. Returns None if missing."""
    raw = args.get(key)
    if raw is None:
        return None
    try:
        return uuid.UUID(raw)
    except (ValueError, TypeError):
        raise ValueError(f"Invalid {key}: {raw!r}")


def _gen_keys(n: int, prefix: str = "") -> list[str]:
    """Generate stable single-char keys for matching blocks (a, b, ..., z, l1, l2, ...)."""
    keys: list[str] = []
    for i in range(n):
        if i < 26:
            keys.append(string.ascii_lowercase[i])
        else:
            keys.append(f"{prefix}{i}")
    return keys


async def execute_tool(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> dict[str, Any]:
    """Execute a tool call against the service layer.

    Creates its own DB session (independent of any request lifecycle) so
    that each action commits atomically — if the SSE stream is interrupted,
    completed actions remain committed.
    """
    factory = get_session_factory()
    try:
        async with factory() as session:
            result = await _dispatch(
                session, tool_name, arguments,
                organization_id=organization_id, actor_id=actor_id,
            )
            await session.commit()
            return result
    except Exception as exc:
        logger.exception("Tool %s failed", tool_name)
        return _err(str(exc)[:500])


async def _dispatch(
    session: AsyncSession,
    tool_name: str,
    args: dict[str, Any],
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> dict[str, Any]:
    handler = _TOOL_HANDLERS.get(tool_name)
    if handler is None:
        return _err("Unknown tool")
    return await handler(session, args, organization_id=organization_id, actor_id=actor_id)


# --- Read tool handlers ---

async def _list_departments(session, args, *, organization_id, actor_id):
    from app.departments.models import Department
    from app.users.models import User

    stmt = (
        select(Department, func.count(User.id).label("emp_count"))
        .outerjoin(User, (User.department_id == Department.id) & (User.status == "active"))
        .where(Department.organization_id == organization_id, Department.status == "active")
        .group_by(Department)
        .order_by(Department.path)
    )
    result = await session.execute(stmt)
    items = [
        {"id": str(d.id), "name": d.name, "path": d.path, "employees": emp_count}
        for d, emp_count in result.all()
    ]
    return _ok(departments=items)


async def _list_employees(session, args, *, organization_id, actor_id):
    from app.departments.models import Department
    from app.users.models import User

    dept_id = args.get("department_id")
    stmt = select(User).where(
        User.organization_id == organization_id, User.status == "active"
    )
    if dept_id:
        try:
            did = uuid.UUID(dept_id)
        except (ValueError, TypeError):
            return _err("Invalid department_id")
        dept = await session.get(Department, did)
        if dept is None or dept.organization_id != organization_id:
            return _err("Department not found")
        stmt = stmt.where(User.department_id == did)
    result = await session.execute(stmt.order_by(User.first_name, User.last_name))
    return _ok(employees=[
        {"id": str(u.id), "email": u.email, "first_name": u.first_name, "last_name": u.last_name}
        for u in result.scalars()
    ])


async def _list_courses(session, args, *, organization_id, actor_id):
    from app.lessons.models import Course

    result = await session.execute(
        select(Course).where(Course.organization_id == organization_id).order_by(Course.created_at)
    )
    return _ok(courses=[
        {"id": str(c.id), "title": c.title, "description": c.description}
        for c in result.scalars()
    ])


async def _list_lessons(session, args, *, organization_id, actor_id):
    from app.lessons.models import Course, Lesson

    stmt = select(Lesson).where(Lesson.organization_id == organization_id)
    if args.get("course_id"):
        try:
            cid = uuid.UUID(args["course_id"])
        except (ValueError, TypeError):
            return _err("Invalid course_id")
        course = await session.get(Course, cid)
        if course is None or course.organization_id != organization_id:
            return _err("Course not found")
        stmt = stmt.where(Lesson.course_id == cid)
    if args.get("status"):
        stmt = stmt.where(Lesson.status == args["status"])
    result = await session.execute(stmt.order_by(Lesson.created_at))
    return _ok(lessons=[
        {"id": str(l.id), "title": l.title, "status": l.status, "course_id": str(l.course_id) if l.course_id else None}
        for l in result.scalars()
    ])


# --- Write tool handlers ---

async def _create_course(session, args, *, organization_id, actor_id):
    from app.courses.service import create_course

    course = await create_course(
        session, organization_id=organization_id, actor_id=actor_id,
        title=args["title"], description=args.get("description"),
    )
    await session.flush()
    return _ok(course_id=str(course.id), title=course.title)


async def _create_lesson(session, args, *, organization_id, actor_id):
    from app.lessons.service import create_lesson

    course_id = None
    if args.get("course_id"):
        try:
            course_id = uuid.UUID(args["course_id"])
        except (ValueError, TypeError):
            return _err("Invalid course_id")

    lesson = await create_lesson(
        session, organization_id=organization_id, actor_id=actor_id,
        title=args["title"], course_id=course_id,
        description=args.get("description"), tags=args.get("tags"),
        retry_on_incorrect=args.get("retry_on_incorrect", False),
    )
    await session.flush()
    return _ok(lesson_id=str(lesson.id), title=lesson.title)


async def _add_text_block(session, args, *, organization_id, actor_id):
    from app.lessons.service import add_block

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    block = await add_block(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id,
        block_type="text", payload={"content": args["content"]},
    )
    await session.flush()
    return _ok(block_id=str(block.id), position=block.position)


async def _add_single_choice(session, args, *, organization_id, actor_id):
    from app.lessons.service import add_block

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    block = await add_block(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id,
        block_type="question_single",
        payload={
            "prompt": args["prompt"],
            "options": args["options"],
            "correct_option_key": args["correct_key"],
        },
    )
    await session.flush()
    return _ok(block_id=str(block.id), position=block.position)


async def _add_multiple_choice(session, args, *, organization_id, actor_id):
    from app.lessons.service import add_block

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    block = await add_block(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id,
        block_type="question_multiple",
        payload={
            "prompt": args["prompt"],
            "options": args["options"],
            "correct_option_keys": args["correct_keys"],
        },
    )
    await session.flush()
    return _ok(block_id=str(block.id), position=block.position)


async def _add_matching(session, args, *, organization_id, actor_id):
    """Transform LLM-friendly labels into the internal key-based schema."""
    from app.lessons.service import add_block

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")

    left_labels: list[str] = args["left"]
    right_labels: list[str] = args["right"]
    correct_pairs_labels: dict[str, str] = args["correct_pairs"]

    left_keys = _gen_keys(len(left_labels))
    right_keys = _gen_keys(len(right_labels))

    left_map = dict(zip(left_labels, left_keys))
    right_map = dict(zip(right_labels, right_keys))

    left_items = [{"key": k, "label": lbl} for lbl, k in zip(left_labels, left_keys)]
    right_items = [{"key": k, "label": lbl} for lbl, k in zip(right_labels, right_keys)]
    correct_pairs = {
        left_map[lbl]: right_map[rlbl]
        for lbl, rlbl in correct_pairs_labels.items()
        if lbl in left_map and rlbl in right_map
    }

    block = await add_block(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id,
        block_type="question_matching",
        payload={
            "prompt": args["prompt"],
            "left_items": left_items,
            "right_items": right_items,
            "correct_pairs": correct_pairs,
        },
    )
    await session.flush()
    return _ok(block_id=str(block.id), position=block.position)


async def _add_definition(session, args, *, organization_id, actor_id):
    from app.lessons.service import add_block

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    block = await add_block(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id,
        block_type="definition_card",
        payload={"term": args["term"], "definition": args["definition"]},
    )
    await session.flush()
    return _ok(block_id=str(block.id), position=block.position)


async def _add_video_block(session, args, *, organization_id, actor_id):
    from app.lessons.service import add_block

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    block = await add_block(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id,
        block_type="video_link", payload={"url": args["url"]},
    )
    await session.flush()
    return _ok(block_id=str(block.id), position=block.position)


async def _publish_lesson(session, args, *, organization_id, actor_id):
    from app.lessons.service import publish_lesson

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    version = await publish_lesson(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id,
    )
    await session.flush()
    return _ok(lesson_id=str(lesson_id), version_number=version.version_number)


async def _assign_lesson(session, args, *, organization_id, actor_id):
    from app.assignments.service import create_assignments

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    try:
        employee_ids = [uuid.UUID(e) for e in args.get("employee_ids", [])]
        department_ids = [uuid.UUID(d) for d in args.get("department_ids", [])]
    except (ValueError, TypeError):
        return _err("Invalid UUID in employee_ids or department_ids")
    if not employee_ids and not department_ids:
        return _err("At least one of employee_ids or department_ids is required")

    from datetime import datetime
    due_at_raw = args.get("due_at")
    due_at = datetime.fromisoformat(due_at_raw) if due_at_raw else None

    created = await create_assignments(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id,
        employee_ids=employee_ids, department_ids=department_ids,
        due_at=due_at,
        is_required=args.get("is_required", True),
    )
    await session.flush()
    return _ok(lesson_id=str(lesson_id), assignments_count=len(created))


async def _assign_course(session, args, *, organization_id, actor_id):
    from app.assignments.service import create_assignments

    course_id = _uuid_arg(args, "course_id")
    if course_id is None:
        return _err("course_id is required")
    try:
        employee_ids = [uuid.UUID(e) for e in args.get("employee_ids", [])]
        department_ids = [uuid.UUID(d) for d in args.get("department_ids", [])]
    except (ValueError, TypeError):
        return _err("Invalid UUID in employee_ids or department_ids")
    if not employee_ids and not department_ids:
        return _err("At least one of employee_ids or department_ids is required")

    from datetime import datetime
    due_at_raw = args.get("due_at")
    due_at = datetime.fromisoformat(due_at_raw) if due_at_raw else None

    created = await create_assignments(
        session, organization_id=organization_id, actor_id=actor_id,
        course_id=course_id,
        employee_ids=employee_ids, department_ids=department_ids,
        due_at=due_at,
        is_required=args.get("is_required", True),
    )
    await session.flush()
    return _ok(course_id=str(course_id), assignments_count=len(created))


async def _revoke_assignment(session, args, *, organization_id, actor_id):
    from app.assignments.service import revoke_assignment

    assignment_id = _uuid_arg(args, "assignment_id")
    if assignment_id is None:
        return _err("assignment_id is required")
    revoked = await revoke_assignment(
        session, organization_id=organization_id, actor_id=actor_id,
        assignment_id=assignment_id,
    )
    await session.flush()
    return _ok(assignment_id=str(revoked.id), status=revoked.status)


async def _update_lesson(session, args, *, organization_id, actor_id):
    from app.lessons.service import update_lesson

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    fields: dict[str, Any] = {}
    for key in ("title", "description", "tags", "retry_on_incorrect"):
        if key in args:
            fields[key] = args[key]
    if not fields:
        return _err("At least one field to update is required")
    lesson = await update_lesson(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id, fields=fields,
    )
    await session.flush()
    return _ok(
        lesson_id=str(lesson.id),
        title=lesson.title,
        status=lesson.status,
        retry_on_incorrect=lesson.retry_on_incorrect,
    )


async def _delete_block(session, args, *, organization_id, actor_id):
    from app.lessons.service import delete_block

    lesson_id = _uuid_arg(args, "lesson_id")
    block_id = _uuid_arg(args, "block_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    if block_id is None:
        return _err("block_id is required")
    await delete_block(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id, block_id=block_id,
    )
    await session.flush()
    return _ok(deleted=True, block_id=str(block_id))


async def _reorder_blocks(session, args, *, organization_id, actor_id):
    from app.lessons.service import reorder_blocks

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    raw_ids = args.get("block_ids", [])
    if not raw_ids:
        return _err("block_ids must contain at least one ID")
    try:
        block_ids = [uuid.UUID(b) for b in raw_ids]
    except (ValueError, TypeError):
        return _err("Invalid block_id in block_ids")
    expected_version = args.get("expected_version")
    if not isinstance(expected_version, int) or expected_version < 1:
        return _err("expected_version must be a positive integer")
    blocks, version = await reorder_blocks(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id, block_ids=block_ids, expected_version=expected_version,
    )
    await session.flush()
    return _ok(
        blocks=[{"id": str(b.id), "type": b.type, "position": b.position} for b in blocks],
        version=version,
    )


async def _delete_lesson(session, args, *, organization_id, actor_id):
    from app.lessons.service import delete_lesson

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    await delete_lesson(
        session, organization_id=organization_id, actor_id=actor_id,
        lesson_id=lesson_id,
    )
    await session.flush()
    return _ok(deleted=True, lesson_id=str(lesson_id))


async def _get_lesson_detail(session, args, *, organization_id, actor_id):
    from app.lessons.models import Block, LessonVersion
    from app.lessons.service import get_lesson

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    lesson = await get_lesson(session, organization_id=organization_id, lesson_id=lesson_id)

    # Show the DRAFT version's blocks if a draft exists — these are the blocks
    # that delete_block/reorder_blocks operate on. If no draft exists, show the
    # current published version's blocks (read-only inspection).
    draft_result = await session.execute(
        select(LessonVersion)
        .where(LessonVersion.lesson_id == lesson.id, LessonVersion.status == "draft")
        .order_by(LessonVersion.version_number.desc())
        .limit(1)
    )
    draft = draft_result.scalar_one_or_none()

    if draft is not None:
        version_id = draft.id
        version_number = draft.version_number
        version_status = draft.status
        draft_revision = draft.draft_revision
    elif lesson.current_version_id is not None:
        version = await session.get(LessonVersion, lesson.current_version_id)
        version_id = version.id if version else None
        version_number = version.version_number if version else None
        version_status = version.status if version else None
        draft_revision = None
    else:
        version_id = None
        version_number = None
        version_status = None
        draft_revision = None

    blocks_list: list[dict[str, Any]] = []
    if version_id is not None:
        blocks_result = await session.execute(
            select(Block)
            .where(Block.lesson_version_id == version_id)
            .order_by(Block.position)
        )
        blocks_list = [
            {"id": str(b.id), "type": b.type, "position": b.position, "payload": b.payload}
            for b in blocks_result.scalars()
        ]

    return _ok(
        lesson_id=str(lesson.id),
        title=lesson.title,
        description=lesson.description,
        status=lesson.status,
        tags=lesson.tags or [],
        retry_on_incorrect=lesson.retry_on_incorrect,
        course_id=str(lesson.course_id) if lesson.course_id else None,
        version_number=version_number,
        version_status=version_status,
        draft_revision=draft_revision,
        blocks=blocks_list,
    )


async def _list_lesson_versions(session, args, *, organization_id, actor_id):
    from app.lessons.service import get_lesson, list_versions

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    await get_lesson(session, organization_id=organization_id, lesson_id=lesson_id)
    versions = await list_versions(
        session, organization_id=organization_id, lesson_id=lesson_id
    )
    return _ok(versions=[
        {
            "version_number": v.version_number,
            "status": v.status,
            "title": v.title,
            "published_at": v.published_at.isoformat() if v.published_at else None,
            "draft_revision": v.draft_revision,
        }
        for v in versions
    ])


async def _get_lesson_version(session, args, *, organization_id, actor_id):
    from app.lessons.models import Block
    from app.lessons.service import get_version

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    version_number = args.get("version_number")
    if not isinstance(version_number, int) or version_number < 1:
        return _err("version_number must be a positive integer")
    version = await get_version(
        session, organization_id=organization_id, lesson_id=lesson_id,
        version_number=version_number,
    )
    # Blocks are already loaded via selectinload in get_version()
    blocks_list = [
        {"id": str(b.id), "type": b.type, "position": b.position, "payload": b.payload}
        for b in version.blocks
    ]
    return _ok(
        version_number=version.version_number,
        status=version.status,
        title=version.title,
        published_at=version.published_at.isoformat() if version.published_at else None,
        retry_on_incorrect=version.retry_on_incorrect,
        blocks=blocks_list,
    )


async def _get_review_summary(session, args, *, organization_id, actor_id):
    from app.reviews.service import get_review_summary

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    summary = await get_review_summary(
        session, organization_id=organization_id, lesson_id=lesson_id,
    )
    return _ok(**summary)


# --- Employee tool handlers ---

async def _list_my_lessons(session, args, *, organization_id, actor_id):
    from datetime import datetime, timezone

    from app.ai.learner import list_assigned_lessons

    now = datetime.now(timezone.utc)
    items = await list_assigned_lessons(
        session, organization_id=organization_id, employee_id=actor_id
    )
    return _ok(lessons=[i.as_dict(now) for i in items])


async def _get_my_lesson_text(session, args, *, organization_id, actor_id):
    from app.ai.learner import get_assigned_lesson, lesson_version_text
    from app.infrastructure.config import get_settings

    lesson_id = _uuid_arg(args, "lesson_id")
    if lesson_id is None:
        return _err("lesson_id is required")
    assigned = await get_assigned_lesson(
        session, organization_id=organization_id, employee_id=actor_id, lesson_id=lesson_id
    )
    if assigned is None:
        return _err("Lesson not found among your assigned lessons")
    text = await lesson_version_text(
        session,
        version_id=assigned.version_id,
        max_chars=get_settings().ai_lesson_context_max_chars,
    )
    return _ok(lesson_id=str(lesson_id), title=assigned.title, text=text)


# --- Registry ---

_TOOL_HANDLERS = {
    "list_departments": _list_departments,
    "list_employees": _list_employees,
    "list_courses": _list_courses,
    "list_lessons": _list_lessons,
    "create_course": _create_course,
    "create_lesson": _create_lesson,
    "add_text_block": _add_text_block,
    "add_single_choice": _add_single_choice,
    "add_multiple_choice": _add_multiple_choice,
    "add_matching": _add_matching,
    "add_definition": _add_definition,
    "add_video_block": _add_video_block,
    "publish_lesson": _publish_lesson,
    "assign_lesson": _assign_lesson,
    "assign_course": _assign_course,
    "revoke_assignment": _revoke_assignment,
    "update_lesson": _update_lesson,
    "delete_block": _delete_block,
    "reorder_blocks": _reorder_blocks,
    "delete_lesson": _delete_lesson,
    "get_lesson_detail": _get_lesson_detail,
    "list_lesson_versions": _list_lesson_versions,
    "get_lesson_version": _get_lesson_version,
    "get_review_summary": _get_review_summary,
    "list_my_lessons": _list_my_lessons,
    "get_my_lesson_text": _get_my_lesson_text,
}
