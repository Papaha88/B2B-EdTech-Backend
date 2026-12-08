"""Allow `video_file` lesson blocks (uploaded videos streamed by the platform)."""

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

BASE_TYPES = (
    "text",
    "image",
    "video_link",
    "question_single",
    "question_multiple",
    "question_matching",
    "definition_card",
)


def _replace_check(types: tuple[str, ...]) -> None:
    op.drop_constraint(op.f("ck_blocks_block_type"), "blocks", type_="check")
    allowed = ", ".join(f"'{t}'" for t in types)
    op.create_check_constraint(op.f("ck_blocks_block_type"), "blocks", f"type IN ({allowed})")


def upgrade() -> None:
    _replace_check((*BASE_TYPES, "video_file"))


def downgrade() -> None:
    _replace_check(BASE_TYPES)
