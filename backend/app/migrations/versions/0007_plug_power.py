from alembic import op

revision = "0007_plug_power"
down_revision = "0006_automation"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE plug_power (
        meter TEXT NOT NULL,
        sampled_at REAL NOT NULL,
        watts REAL NOT NULL,
        PRIMARY KEY (meter, sampled_at)
    ) WITHOUT ROWID""")


def downgrade():
    raise NotImplementedError("Database downgrade is not supported; restore from backup")
