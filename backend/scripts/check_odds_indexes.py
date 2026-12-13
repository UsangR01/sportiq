"""Report whether the feed's two performance indexes exist AND are VALID.

Why this is a script rather than a one-off query: migration d7c2f04b91ae builds
`ix_odds_fixture_market` and `ix_predictions_fixture_id` with CREATE INDEX CONCURRENTLY,
because an ordinary CREATE INDEX holds ACCESS EXCLUSIVE on a table ingest writes every few
minutes and alembic runs as Render's preDeployCommand.

CONCURRENTLY buys that at a price worth knowing about: it runs OUTSIDE a transaction, so a
build that fails midway does not roll back. It leaves an INVALID index behind, holding the
name. The planner silently ignores an invalid index, alembic still records the revision as
applied, and the deploy reports success -- so the only symptom is that the feed is slow again,
which is indistinguishable from any other slowness.

`valid=False` means: DROP that index and re-run the build.

    PYTHONPATH=. python scripts/check_odds_indexes.py

Reads the database through the app's own engine, so there is no connection string to pass in
or paste anywhere.
"""

import asyncio

from sqlalchemy import text

from app.core.database import async_session_factory

EXPECTED = ("ix_odds_fixture_market", "ix_predictions_fixture_id")

SQL = """
SELECT c.relname, i.indisvalid, pg_size_pretty(pg_relation_size(i.indexrelid))
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
WHERE c.relname = ANY(:names)
ORDER BY c.relname
"""


async def main() -> None:
    async with async_session_factory() as db:
        rows = (await db.execute(text(SQL), {"names": list(EXPECTED)})).all()
        found = {name: (valid, size) for name, valid, size in rows}

        for name in EXPECTED:
            if name not in found:
                print(f"{name:<28} MISSING -- migration d7c2f04b91ae has not run")
                continue
            valid, size = found[name]
            note = "" if valid else "   <-- INVALID: drop it and rebuild"
            print(f"{name:<28} valid={str(valid):<6} {size}{note}")

        if not found:
            print("NEITHER INDEX EXISTS -- the migration did not run")

        n_odds, n_predictions = (
            await db.execute(
                text("SELECT (SELECT count(*) FROM odds), (SELECT count(*) FROM predictions)")
            )
        ).one()
        print(f"odds rows: {n_odds}   predictions rows: {n_predictions}")


asyncio.run(main())
