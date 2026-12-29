"""Queries on knowledge_sources.

Sources go in and out as dicts with the field names the routes and the pipeline use (`_id`, `childChunkIds`,
...). A field that is not set is left out of the dict, so `doc.get(field, default)` works.
"""

import itertools
import re
import secrets
import time
from datetime import datetime, timezone

from psycopg import sql
from psycopg.types.json import Jsonb

from app.db.postgres import connection

COLUMNS = {
    "_id": "id",
    "type": "type",
    "label": "label",
    "status": "status",
    "errorMessage": "error_message",
    "originalName": "original_name",
    "filePath": "file_path",
    "mimeType": "mime_type",
    "url": "url",
    "parentSitemapId": "parent_sitemap_id",
    "isSitemapRoot": "is_sitemap_root",
    "sitemapChildCount": "sitemap_child_count",
    "contentHash": "content_hash",
    "lastIndexed": "last_indexed",
    "parentChunkIds": "parent_chunk_ids",
    "childChunkIds": "child_chunk_ids",
    "summaryChunkId": "summary_chunk_id",
    "totalChunks": "total_chunks",
    "parentChunkMap": "parent_chunk_map",
    "createdAt": "created_at",
    "updatedAt": "updated_at",
}

# Everything but the parent chunk texts, which can be megabytes: parent_chunk_maps() reads those.
_SELECT = sql.SQL("SELECT {} FROM knowledge_sources ").format(
    sql.SQL(", ").join(
        sql.SQL("{} AS {}").format(sql.Identifier(column), sql.Identifier(field))
        for field, column in COLUMNS.items()
        if field != "parentChunkMap"
    )
)

_process = secrets.token_bytes(5)
_counter = itertools.count(secrets.randbelow(1 << 24))


def new_id() -> str:
    """A new id in the format of the existing ones: time, process, counter, so ids sort by creation."""
    count = next(_counter) & 0xFFFFFF
    return (int(time.time()).to_bytes(4, "big") + _process + count.to_bytes(3, "big")).hex()


def parse_id(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{24}", value):
        raise ValueError(f"not a source id: {value!r}")
    return value.lower()


def _clean(value):
    # Postgres cannot store NUL characters, which some PDFs leave in their text.
    if isinstance(value, str):
        return value.replace("\0", "")
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    return value


def to_db(field: str, value):
    """A field's value as stored. Dates keep milliseconds; one without a time zone is UTC."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.replace(microsecond=value.microsecond // 1000 * 1000)
    value = _clean(value)
    return Jsonb(value) if field == "parentChunkMap" and value is not None else value


def _from_db(row: dict) -> dict:
    doc = {}
    for field, value in row.items():
        if value is None:
            continue
        if isinstance(value, datetime):
            # The admin API sends dates as UTC without an offset.
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        doc[field] = value
    return doc


async def _all(query, params=()) -> list[dict]:
    async with connection() as conn:
        cur = await conn.execute(query, params)
        return [_from_db(row) for row in await cur.fetchall()]


async def insert(doc: dict) -> None:
    query = sql.SQL("INSERT INTO knowledge_sources ({}) VALUES ({})").format(
        sql.SQL(", ").join(sql.Identifier(COLUMNS[f]) for f in doc),
        sql.SQL(", ").join(sql.Placeholder() for _ in doc),
    )
    async with connection() as conn:
        await conn.execute(query, [to_db(f, v) for f, v in doc.items()])


async def update(source_id: str, fields: dict) -> None:
    """Set these fields in one statement and leave the others alone."""
    query = sql.SQL("UPDATE knowledge_sources SET {} WHERE id = %s").format(
        sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(COLUMNS[f])) for f in fields)
    )
    async with connection() as conn:
        await conn.execute(query, [*(to_db(f, v) for f, v in fields.items()), source_id])


async def delete(source_id: str) -> None:
    async with connection() as conn:
        await conn.execute("DELETE FROM knowledge_sources WHERE id = %s", [source_id])


async def get(source_id: str) -> dict | None:
    """Raises ValueError when source_id is not an id."""
    docs = await _all(_SELECT + sql.SQL("WHERE id = %s"), [parse_id(source_id)])
    return docs[0] if docs else None


async def find_by_url(url: str) -> dict | None:
    docs = await _all(_SELECT + sql.SQL("WHERE url = %s ORDER BY id LIMIT 1"), [url])
    return docs[0] if docs else None


async def find_page(type: str | None, status: str | None, page: int, limit: int) -> tuple[int, list[dict]]:
    """(number of matches, one page of them, oldest first). A limit of 0 means no limit."""
    where = sql.SQL(
        "WHERE (%(type)s::text IS NULL OR type = %(type)s) AND (%(status)s::text IS NULL OR status = %(status)s) "
    )
    params = {
        "type": type or None,
        "status": status or None,
        "limit": abs(limit) or None,
        "offset": (page - 1) * limit,
    }
    async with connection() as conn:
        cur = await conn.execute(sql.SQL("SELECT count(*) AS n FROM knowledge_sources ") + where, params)
        total = (await cur.fetchone())["n"]
    docs = await _all(_SELECT + where + sql.SQL("ORDER BY id LIMIT %(limit)s OFFSET %(offset)s"), params)
    return total, docs


async def find_by_types(types: list[str]) -> list[dict]:
    return await _all(_SELECT + sql.SQL("WHERE type = ANY(%s) ORDER BY id"), [types])


async def find_newest_first() -> list[dict]:
    return await _all(_SELECT + sql.SQL("ORDER BY created_at DESC NULLS LAST, id"))


async def indexed_chunk_ids() -> list[list[str]]:
    """Child chunk ids of every indexed source that has any."""
    rows = await _all(
        "SELECT child_chunk_ids AS ids FROM knowledge_sources "
        "WHERE status = 'indexed' AND cardinality(child_chunk_ids) > 0 ORDER BY id"
    )
    return [row["ids"] for row in rows]


async def parent_chunk_maps(source_ids: list[str]) -> dict[str, dict[str, str]]:
    rows = await _all(
        "SELECT id, parent_chunk_map AS map FROM knowledge_sources "
        "WHERE id = ANY(%s) AND parent_chunk_map IS NOT NULL",
        [source_ids],
    )
    return {row["id"]: row["map"] for row in rows}


async def stats() -> dict:
    async def count_by(column: str) -> dict[str, int]:
        rows = await _all(
            sql.SQL("SELECT {0} AS key, count(*) AS n FROM knowledge_sources WHERE {0} <> '' GROUP BY 1 ORDER BY 1")
            .format(sql.Identifier(column))
        )
        return {row["key"]: row["n"] for row in rows}

    [totals] = await _all(
        "SELECT count(*) AS total, max(last_indexed) AS last, "
        "coalesce(sum(cardinality(child_chunk_ids)) FILTER (WHERE status = 'indexed'), 0)::int AS chunks "
        "FROM knowledge_sources"
    )
    return {
        "total": totals["total"],
        "byType": await count_by("type"),
        "byStatus": await count_by("status"),
        "totalChildChunks": totals["chunks"],
        "lastIndexed": totals.get("last"),
    }
