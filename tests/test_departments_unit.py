"""Unit tests for department tree logic (no database)."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.api.dtos import CreateAssignmentRequest
from app.departments.service import build_path, parse_department_path
from app.events.outbox import EVENT_TYPES


class TestParseDepartmentPath:
    def test_valid_multi_segment_path(self) -> None:
        assert parse_department_path("HQ/Engineering/Backend") == [
            "HQ",
            "Engineering",
            "Backend",
        ]

    def test_single_segment_is_root(self) -> None:
        assert parse_department_path("Engineering") == ["Engineering"]

    def test_empty_segment_invalid(self) -> None:
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            parse_department_path("A//B")
        assert exc_info.value.errors[0]["code"] == "DEPARTMENT_PATH_INVALID"

    def test_leading_whitespace_invalid(self) -> None:
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError):
            parse_department_path(" A/B")

    def test_trailing_whitespace_invalid(self) -> None:
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError):
            parse_department_path("A/ B ")

    def test_empty_path_invalid(self) -> None:
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError):
            parse_department_path("")

    def test_segment_too_long_invalid(self) -> None:
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError):
            parse_department_path("A/" + "x" * 256)

    def test_depth_exceeded(self) -> None:
        from app.api.errors import ValidationError

        deep = "/".join(f"level{i}" for i in range(11))
        with pytest.raises(ValidationError) as exc_info:
            parse_department_path(deep)
        assert exc_info.value.errors[0]["code"] == "DEPARTMENT_DEPTH_EXCEEDED"

    def test_depth_limit_respected(self) -> None:
        deep = "/".join(f"level{i}" for i in range(10))
        assert len(parse_department_path(deep)) == 10

    def test_max_depth_override(self) -> None:
        from app.api.errors import ValidationError

        with pytest.raises(ValidationError):
            parse_department_path("A/B", max_depth=1)


class TestBuildPath:
    def test_root_path(self) -> None:
        node_id = uuid.uuid4()
        assert build_path(None, node_id) == f"/{node_id}/"

    def test_child_path_appends_to_parent(self) -> None:
        root_id = uuid.uuid4()
        child_id = uuid.uuid4()
        root_path = build_path(None, root_id)
        assert build_path(root_path, child_id) == f"/{root_id}/{child_id}/"

    def test_depth_from_path_segments(self) -> None:
        root_id = uuid.uuid4()
        child_id = uuid.uuid4()
        grandchild_id = uuid.uuid4()
        path = build_path(build_path(build_path(None, root_id), child_id), grandchild_id)
        assert len(path.strip("/").split("/")) == 3  # depth invariant §5.3


class TestDepartmentEventsRegistered:
    def test_department_event_types_in_contract(self) -> None:
        assert {
            "department.created",
            "department.updated",
            "department.moved",
            "department.archived",
            "department.deleted",
            "user.department_changed",
        } <= EVENT_TYPES


class TestCreateAssignmentRequestTargets:
    def test_employee_ids_only(self) -> None:
        req = CreateAssignmentRequest(
            lesson_id=uuid.uuid4(), employee_ids=[uuid.uuid4()]
        )
        assert req.employee_ids is not None and req.department_ids is None

    def test_department_ids_only(self) -> None:
        req = CreateAssignmentRequest(
            lesson_id=uuid.uuid4(), department_ids=[uuid.uuid4()]
        )
        assert req.department_ids is not None and req.employee_ids is None

    def test_both_targets_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            CreateAssignmentRequest(
                lesson_id=uuid.uuid4(),
                employee_ids=[uuid.uuid4()],
                department_ids=[uuid.uuid4()],
            )

    def test_no_targets_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            CreateAssignmentRequest(lesson_id=uuid.uuid4())


class TestCsvDepartmentPathValidation:
    def test_valid_path_row_accepted(self) -> None:
        from app.users.service import parse_csv_content

        content = (
            b"email,first_name,last_name,position,department\n"
            b"a@b.com,Ann,Lee,Dev,HQ/Engineering/Backend\n"
        )
        valid, errors, _ = parse_csv_content(content)
        assert len(valid) == 1
        assert valid[0]["department"] == "HQ/Engineering/Backend"
        assert errors == []

    def test_invalid_path_is_row_error(self) -> None:
        from app.users.service import parse_csv_content

        content = (
            b"email,first_name,last_name,position,department\n"
            b"a@b.com,Ann,Lee,Dev,HQ//Backend\n"
        )
        valid, errors, _ = parse_csv_content(content)
        assert valid == []
        assert errors[0]["error_code"] == "DEPARTMENT_PATH_INVALID"
        assert errors[0]["field"] == "department"

    def test_too_deep_path_is_row_error(self) -> None:
        from app.users.service import parse_csv_content

        deep = "/".join(f"l{i}" for i in range(11)).encode()
        content = (
            b"email,first_name,last_name,position,department\n"
            b"a@b.com,Ann,Lee,Dev," + deep + b"\n"
        )
        valid, errors, _ = parse_csv_content(content)
        assert valid == []
        assert errors[0]["error_code"] == "DEPARTMENT_DEPTH_EXCEEDED"

    def test_empty_department_means_none(self) -> None:
        from app.users.service import parse_csv_content

        content = (
            b"email,first_name,last_name,position,department\n"
            b"a@b.com,Ann,Lee,,\n"
        )
        valid, _, _ = parse_csv_content(content)
        assert valid[0]["department"] is None


class TestDepartmentModel:
    def test_model_has_tree_fields(self) -> None:
        from app.departments.models import Department

        columns = Department.__table__.columns.keys()
        assert {"parent_id", "path", "depth", "status"} <= set(columns)

    def test_status_enum_values(self) -> None:
        from app.departments.models import Department

        status_column = Department.__table__.columns["status"]
        assert status_column.type.enums == ["active", "archived"]  # type: ignore[attr-defined]
