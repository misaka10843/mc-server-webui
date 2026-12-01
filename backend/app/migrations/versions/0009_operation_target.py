from alembic import op

revision = "0009_operation_target"
down_revision = "0008_game_catalog"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE operations ADD COLUMN instance_id TEXT")
    op.execute("ALTER TABLE operations ADD COLUMN failed_step TEXT")


def downgrade():
    raise NotImplementedError("Database downgrade is not supported; restore from backup")
