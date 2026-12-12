"""index odds.fixture_id and predictions.fixture_id

A PLAIN FOREIGN KEY IS NOT AN INDEX IN POSTGRESQL. The engine indexes the *referenced* primary
key automatically and never the referencing column, so every `WHERE fixture_id IN (...)` on
these two append-only tables was a sequential scan -- `Seq Scan on odds ... rows=370513` to
find the prices for ONE fixture, confirmed with EXPLAIN ANALYZE. Neither table had any index
but its primary key, and no earlier migration added one.

That is also why GET /fixtures took the same ~8s for one fixture as for fifty: the cost never
depended on the fixture count. After this, the same query plans as
`Bitmap Index Scan on ix_odds_fixture_market` with no sequential scan at all.

The index on `odds` is composite rather than on `fixture_id` alone because
app/odds/service.py's reduction orders by (fixture_id, market, bookmaker-key, line, ...), so
carrying `market` satisfies more of that ordering. The bookmaker key is a function expression
and is deliberately NOT indexed: an expression index matching the full DISTINCT ON order was
built and measured, and the planner still preferred a bitmap scan plus sort, because selecting
whole rows rules out an index-only scan. It would have been dead weight committing the schema
to one normalisation.

BUILT CONCURRENTLY, which is the whole reason this is not two plain op.create_index calls.
`odds` is written by ingest every few minutes and alembic runs as Render's preDeployCommand; an
ordinary CREATE INDEX takes an ACCESS EXCLUSIVE lock and would block those writes for as long
as the build takes, on a table far larger in production than in dev. CONCURRENTLY cannot run
inside a transaction, hence autocommit_block() -- the same pattern 6a3f9c1e2b7d and c9e1a4f7d2b6
use for ALTER TYPE ADD VALUE.

IF NOT EXISTS is load-bearing alongside it: a CONCURRENTLY build that fails midway leaves an
INVALID index behind holding the name, so a bare retry would die on a name clash instead of
making progress. If one of these is ever reported invalid
(`SELECT * FROM pg_index WHERE NOT indisvalid`), drop it and re-run rather than reindexing
inside a transaction.

Revision ID: d7c2f04b91ae
Revises: 466edcbf4be8
"""

from alembic import op

revision = "d7c2f04b91ae"
down_revision = "466edcbf4be8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_odds_fixture_market "
            "ON odds (fixture_id, market)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_predictions_fixture_id "
            "ON predictions (fixture_id)"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_predictions_fixture_id")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_odds_fixture_market")
