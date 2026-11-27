from alembic import op

revision = "0006_automation"
down_revision = "0005_ssh_host"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE TABLE automation_rule (id INTEGER PRIMARY KEY CHECK(id=1), rule TEXT NOT NULL, last_day TEXT)")


def downgrade():
    raise NotImplementedError("Database downgrade is not supported; restore from backup")
