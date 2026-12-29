"""One-off copy of the knowledge base sources from MongoDB to Postgres. Run by hand at go-live.

    python -m scripts.copy_from_mongo --dry-run
    python -m scripts.copy_from_mongo

Reads MONGO_URI and MONGO_DB_NAME (default t4a), writes DATABASE_URL. MongoDB and ChromaDB are not changed,
and nothing else is contacted. Everything happens in one transaction: a dry run does the whole copy and the
check, then rolls back, and so does a run that finds a document it can't store.

Safe to run again: a source is overwritten only if Postgres has no newer version of it. Don't run it once
people work in the new version, though: it would bring back sources they deleted there.

Exit code: 0 when every document is in Postgres and equal, 1 otherwise. No documents at all is a failure too (wrong
database name?), unless --allow-empty is given.
Delete this file, and pymongo from requirements.txt, when MongoDB is gone.
"""

import argparse
import asyncio
import os
import sys
from collections import Counter
from datetime import datetime, timezone

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row
from pymongo import MongoClient

import app.config as settings
from app.db.postgres import migrate
from app.db.sources import COLUMNS, parse_id, to_db

INTEGERS = {"sitemapChildCount", "totalChunks"}
DATES = {"lastIndexed", "createdAt", "updatedAt"}
LISTS = {"parentChunkIds", "childChunkIds"}
EXPECTED = ("type", "label", "status", "createdAt", "updatedAt")

UPSERT = sql.SQL(
    "INSERT INTO knowledge_sources AS old ({columns}) VALUES ({values}) "
    "ON CONFLICT (id) DO UPDATE SET {updates} "
    "WHERE old.updated_at IS NULL OR excluded.updated_at IS NULL OR excluded.updated_at >= old.updated_at "
    "RETURNING id"
).format(
    columns=sql.SQL(", ").join(map(sql.Identifier, COLUMNS.values())),
    values=sql.SQL(", ").join(sql.Placeholder() for _ in COLUMNS),
    updates=sql.SQL(", ").join(sql.SQL("{0} = excluded.{0}").format(sql.Identifier(c)) for c in COLUMNS.values()),
)


def convert(field: str, value):
    """The value for Postgres. Raises ValueError when it does not fit the column."""
    if value is None:
        return None
    if field in ("_id", "parentSitemapId"):
        return parse_id(str(value))
    if field in INTEGERS:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value == int(value)
        value = int(value) if ok else value
    elif field in DATES:
        ok = isinstance(value, datetime)
    elif field in LISTS:
        ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
    elif field == "parentChunkMap":
        ok = isinstance(value, dict) and all(isinstance(v, str) for v in value.values())
    elif field == "isSitemapRoot":
        ok = isinstance(value, bool)
    else:
        ok = isinstance(value, str)
    if not ok:
        raise ValueError(f"unexpected {type(value).__name__}")
    return to_db(field, value)


def plain(value):
    return getattr(value, "obj", value)  # unwrap Jsonb


def convert_all(docs: list[dict]) -> tuple[dict[str, dict], list[str], list[str]]:
    """(rows by id, notes about odd documents, documents that can't be stored)"""
    rows, notes, errors = {}, [], []
    for doc in docs:
        name, row, broken = f"source {doc['_id']}", {}, False
        for field in COLUMNS:
            try:
                row[field] = convert(field, doc.get(field))
            except (ValueError, OverflowError) as e:
                errors.append(f"{name}: {field}: {e}")
                broken = True
                continue
            stored = plain(row[field])
            if isinstance(stored, (str, list, dict)) and "\0" in repr_text(doc[field]):
                notes.append(f"{name}: {field}: NUL characters removed (Postgres can't store them)")
        for field in EXPECTED:
            if doc.get(field) is None:
                notes.append(f"{name}: no {field}")
        for field in sorted(set(doc) - set(COLUMNS)):
            notes.append(f"{name}: field {field} is not copied, the app does not know it")
        if broken:
            continue
        chunk_ids = [*(row["childChunkIds"] or []), *(row["parentChunkIds"] or []), row["summaryChunkId"]]
        if any(c and not c.startswith(f"{row['_id']}_") for c in chunk_ids):
            notes.append(f"{name}: has chunk ids that don't start with its own id")
        if row["_id"] in rows:
            errors.append(f"{name}: the same id exists twice")
        rows[row["_id"]] = row
    for url, n in Counter(r["url"] for r in rows.values() if r["url"]).items():
        if n > 1:
            notes.append(f"{n} sources have the same url {url}")
    return rows, notes, errors


def repr_text(value) -> str:
    if isinstance(value, dict):
        return "".join([*value.keys(), *value.values()])
    return "".join(value) if isinstance(value, list) else str(value)


async def copy(conn: AsyncConnection, rows: dict[str, dict]) -> tuple[int, list[str], list[str], list[str]]:
    """Store the rows and read them back: (rows in Postgres, kept because newer, not equal, only in Postgres)."""
    kept = []
    for source_id, row in rows.items():
        cur = await conn.execute(UPSERT, list(row.values()))
        if not await cur.fetchone():
            kept.append(source_id)
    cur = await conn.execute("SELECT * FROM knowledge_sources")
    stored = {r["id"]: r for r in await cur.fetchall()}
    different = [
        source_id
        for source_id, row in rows.items()
        if source_id not in kept
        and (source_id not in stored or any(stored[source_id][COLUMNS[f]] != plain(v) for f, v in row.items()))
    ]
    return len(stored), kept, different, sorted(set(stored) - set(rows))


async def run(mongo_uri: str, mongo_db: str, database_url: str, dry_run: bool, allow_empty: bool = False) -> int:
    with MongoClient(mongo_uri, tz_aware=True, tzinfo=timezone.utc) as mongo:
        db = mongo[mongo_db]
        docs = list(db["knowledge_sources"].find())
        bm25_count = db["knowledge_bm25_global"].count_documents({})
        indexes = [name for name in db["knowledge_sources"].index_information() if name != "_id_"] if docs else []

    if not docs and not allow_empty:
        print(f"FAILED: knowledge_sources in the MongoDB database {mongo_db} is empty or missing. Check MONGO_URI and "
              "MONGO_DB_NAME; if it really is empty, use --allow-empty")
        return 1

    rows, notes, errors = convert_all(docs)
    if indexes:
        notes.append(f"MongoDB has indexes that Postgres won't have: {', '.join(indexes)}")
    for line in notes:
        print(f"note: {line}")
    for line in errors:
        print(f"ERROR: {line}")

    in_postgres, kept, different, extra = 0, [], [], []
    if not errors:
        async with await AsyncConnection.connect(
            database_url, autocommit=True, row_factory=dict_row, options="-c timezone=UTC"
        ) as conn:
            async with conn.transaction() as tx:
                await migrate(conn)
                in_postgres, kept, different, extra = await copy(conn, rows)
                if dry_run or different:
                    tx.force_rollback = True

    for source_id in kept:
        print(f"note: source {source_id}: kept, Postgres has a newer version")
    for source_id in different:
        print(f"ERROR: source {source_id}: not equal after the copy")
    for source_id in extra:
        print(f"ERROR: source {source_id}: only in Postgres")

    equal = 0 if errors else len(rows) - len(kept) - len(different)
    print(f"knowledge_sources: {len(docs)} in MongoDB, {in_postgres} in Postgres, "
          f"{equal} equal, {len(kept)} newer in Postgres")
    print(f"knowledge_bm25_global: {bm25_count} in MongoDB, not copied: no code reads or writes it")
    if errors or different:
        print("FAILED: nothing was saved")
        return 1
    print("Dry run: nothing was saved" if dry_run else "Saved")
    if extra:
        print("MISMATCH: Postgres has sources that MongoDB does not")
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Copy the knowledge base sources from MongoDB to Postgres.")
    parser.add_argument("--dry-run", action="store_true", help="do everything, then roll back")
    parser.add_argument("--allow-empty", action="store_true", help="accept a MongoDB collection without documents")
    args = parser.parse_args()
    mongo_uri = os.getenv("MONGO_URI")
    if not mongo_uri or not settings.DATABASE_URL:
        print("Set MONGO_URI and DATABASE_URL")
        return 1
    mongo_db = os.getenv("MONGO_DB_NAME", "t4a")
    return asyncio.run(run(mongo_uri, mongo_db, settings.DATABASE_URL, args.dry_run, args.allow_empty))


if __name__ == "__main__":
    sys.exit(main())
