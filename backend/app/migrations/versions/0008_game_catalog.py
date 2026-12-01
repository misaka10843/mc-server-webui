from alembic import op

revision = "0008_game_catalog"
down_revision = "0007_plug_power"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE TABLE game_catalog (id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL)")


def downgrade():
    raise NotImplementedError("Database downgrade is not supported; restore from backup")
