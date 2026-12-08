"""Pure custom-grant checks; override global DB fixtures to never touch a live database."""

import uuid

import pytest

from app.core.errors import ForbiddenError, ValidationError
from app.core.permissions import CurrentUser
from app.domains.access.service import require_admin, validate_role
from app.domains.knowledge_base.access import Level, Principal


@pytest.fixture(scope="session", autouse=True)
def migrated_db() -> None:
    pass


@pytest.fixture(autouse=True)
def clean_db() -> None:
    pass


def employee() -> CurrentUser:
    return CurrentUser(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        email="e@example.test",
        first_name="E",
        last_name="T",
        role_code="employee",
        department_id=None,
    )


def test_custom_actions_are_independent_and_do_not_grant_legacy_role() -> None:
    user = employee()
    who = Principal(user)
    space = uuid.uuid4()
    who.custom_space[space] = {"kb.read", "kb.write", "kb.manage"}
    assert who.permits(space, Level.edit)
    assert who.permits(space, Level.manage)
    assert not who.permits(space, Level.approve)
    assert user.effective_roles == frozenset({"employee"})
    assert not user.is_content_manager
    assert not who.permits(uuid.uuid4(), Level.view)


def test_custom_write_includes_read_but_not_approval_or_management() -> None:
    who = Principal(employee())
    space = uuid.uuid4()
    who.custom_space[space] = {"kb.write"}

    assert who.permits(space, Level.view)
    assert who.permits(space, Level.edit)
    assert who.capabilities(space) == ["read", "write"]
    assert space in who.space_ids()
    assert not who.permits(space, Level.approve)
    assert not who.permits(space, Level.manage)


def test_document_custom_grant_is_subtree_and_space_bounded() -> None:
    who = Principal(employee())
    space, other = uuid.uuid4(), uuid.uuid4()
    who.custom_documents.append((space, "/root/child/", frozenset({"kb.read", "kb.approve"})))
    assert who.permits(space, Level.approve, "/root/child/nested/")
    assert not who.permits(space, Level.edit, "/root/child/nested/")
    assert not who.permits(space, Level.view, "/root/sibling/")
    assert not who.permits(other, Level.view, "/root/child/")
    assert not who.permits(space, Level.approve)


def test_legacy_manage_retains_hierarchy() -> None:
    who = Principal(employee())
    space = uuid.uuid4()
    who.space_levels[space] = Level.manage
    assert all(who.permits(space, level) for level in (Level.view, Level.edit, Level.approve, Level.manage))


def test_inert_catalog_permissions_and_nonadmin_mutation_are_rejected() -> None:
    with pytest.raises(ValidationError):
        validate_role("Unsafe", ["roles.manage"])
    with pytest.raises(ValidationError):
        validate_role("Not rolled out", ["courses.read"])
    with pytest.raises(ForbiddenError):
        require_admin(employee())
