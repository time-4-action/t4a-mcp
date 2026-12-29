"""scripts/copy_from_mongo.py from a real MongoDB (TEST_MONGO_URI, throwaway) to a real Postgres."""

import asyncio
import os
import subprocess
import sys
from datetime import datetime

import psycopg
import pytest
from bson import ObjectId
from psycopg.rows import dict_row
from pymongo import MongoClient

from scripts.copy_from_mongo import run

MONGO_DB = "t4a_mcp_copy_test"
A, B, ROOT = ObjectId("65a000000000000000000001"), ObjectId("65a000000000000000000002"), ObjectId("65a000000000000000000003")


def full_doc(_id=A, **over):
    return {
        "_id": _id, "type": "sitemap_child", "label": "Dostava", "status": "indexed", "url": f"https://example.com/{_id}",
        "parentSitemapId": ROOT, "contentHash": "c" * 64, "totalChunks": 2,
        "childChunkIds": [f"{_id}_p0_c0", f"{_id}_p0_c1"], "parentChunkIds": [f"{_id}_p0"],
        "summaryChunkId": f"{_id}_summary", "parentChunkMap": {f"{_id}_p0": "Besedilo s šumniki"},
        "lastIndexed": datetime(2026, 1, 2, 3, 4, 5, 678000), "createdAt": datetime(2026, 1, 1), "updatedAt": datetime(2026, 1, 2),
        **over,
    }


@pytest.fixture
def mongo():
    uri = os.environ.get("TEST_MONGO_URI")
    if not uri:
        pytest.fail("Set TEST_MONGO_URI to a throwaway MongoDB (see README.md)")
    with MongoClient(uri) as client:
        client.drop_database(MONGO_DB)
        yield client[MONGO_DB]
        client.drop_database(MONGO_DB)


@pytest.fixture
def pg(database_url):
    with psycopg.connect(database_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("DROP TABLE IF EXISTS knowledge_sources, schema_migrations")
        yield conn


@pytest.fixture
def copy(mongo, pg, database_url, capsys):
    def _copy(dry_run=False, **options):
        code = asyncio.run(run(os.environ["TEST_MONGO_URI"], MONGO_DB, database_url, dry_run, **options))
        return code, capsys.readouterr().out

    return _copy


def rows(pg):
    return pg.execute("SELECT * FROM knowledge_sources ORDER BY id").fetchall()


def test_copy_is_complete_and_repeatable(mongo, pg, copy):
    mongo.knowledge_sources.insert_many([
        full_doc(),
        {"_id": ROOT, "type": "sitemap_root", "label": "Site", "isSitemapRoot": True, "sitemapChildCount": 1.0,
         "status": "indexed", "createdAt": datetime(2026, 1, 1), "updatedAt": datetime(2026, 1, 1)},
    ])
    mongo.knowledge_bm25_global.insert_one({"totalDocuments": 1})
    code, out = copy()
    assert code == 0, out
    assert "knowledge_sources: 2 in MongoDB, 2 in Postgres, 2 equal" in out
    assert "knowledge_bm25_global: 1 in MongoDB, not copied" in out
    first, root = rows(pg)
    # The id, and every id that links the source to its ChromaDB chunks.
    assert first["id"] == str(A)
    assert first["child_chunk_ids"] == [f"{A}_p0_c0", f"{A}_p0_c1"]
    assert (first["parent_chunk_ids"], first["summary_chunk_id"]) == ([f"{A}_p0"], f"{A}_summary")
    assert first["parent_chunk_map"] == {f"{A}_p0": "Besedilo s šumniki"}
    assert first["parent_sitemap_id"] == str(ROOT) == root["id"]
    assert first["last_indexed"].isoformat() == "2026-01-02T03:04:05.678000+00:00"
    assert (root["is_sitemap_root"], root["sitemap_child_count"], root["child_chunk_ids"]) == (True, 1, None)

    before = rows(pg)
    assert copy()[0] == 0
    assert rows(pg) == before


def test_dry_run_saves_nothing(mongo, pg, copy):
    mongo.knowledge_sources.insert_one(full_doc())
    code, out = copy(dry_run=True)
    assert code == 0 and "1 in MongoDB, 1 in Postgres, 1 equal" in out and "nothing was saved" in out
    assert pg.execute("SELECT to_regclass('knowledge_sources') AS t").fetchone() == {"t": None}


def test_second_copy_takes_mongo_changes_but_keeps_newer_postgres_rows(mongo, pg, copy):
    mongo.knowledge_sources.insert_many([full_doc(A), full_doc(B)])
    copy()
    mongo.knowledge_sources.update_one({"_id": A}, {"$set": {"status": "error", "errorMessage": "x"}})  # keeps updatedAt
    pg.execute("UPDATE knowledge_sources SET label = 'new', updated_at = now() WHERE id = %s", [str(B)])
    code, out = copy()
    assert code == 0 and f"source {B}: kept" in out
    a, b = rows(pg)
    assert (a["status"], a["error_message"]) == ("error", "x")
    assert b["label"] == "new"


def test_row_only_in_postgres_is_a_mismatch(mongo, pg, copy):
    mongo.knowledge_sources.insert_many([full_doc(A), full_doc(B)])
    copy()
    mongo.knowledge_sources.delete_one({"_id": B})
    code, out = copy()
    assert code == 1 and f"source {B}: only in Postgres" in out and "1 in MongoDB, 2 in Postgres" in out


@pytest.mark.parametrize("dry_run", [True, False])
def test_no_documents_is_a_failure_unless_allowed(mongo, pg, copy, dry_run):
    code, out = copy(dry_run)  # the collection does not exist
    assert code == 1 and "FAILED" in out and MONGO_DB in out
    mongo.create_collection("knowledge_sources")
    assert copy(dry_run)[0] == 1
    assert pg.execute("SELECT to_regclass('knowledge_sources') AS t").fetchone() == {"t": None}
    code, out = copy(dry_run, allow_empty=True)
    assert code == 0 and "0 in MongoDB, 0 in Postgres" in out


def test_odd_documents_are_copied_and_reported(mongo, pg, copy):
    mongo.knowledge_sources.insert_many([
        {"_id": A}, full_doc(B, bm25IndexPath="/x", label="a\0b", childChunkIds=["other_p0_c0"], url="https://example.com/same"),
        full_doc(ObjectId(), url="https://example.com/same")])
    mongo.knowledge_sources.create_index("url")
    code, out = copy()
    assert code == 0, out
    assert len(rows(pg)) == 3
    for note in (f"source {A}: no type", f"source {A}: no createdAt", f"source {B}: field bm25IndexPath is not copied",
                 f"source {B}: label: NUL characters removed", f"source {B}: has chunk ids that don't start",
                 "2 sources have the same url", "indexes that Postgres won't have: url_1"):
        assert note in out, note


@pytest.mark.parametrize("bad", [{"totalChunks": "many"}, {"createdAt": "yesterday"}, {"childChunkIds": [1]},
                                 {"parentChunkMap": []}, {"label": 5}, {"_id": "custom"}, {"totalChunks": float("nan")}])
def test_document_that_does_not_fit_stops_the_copy(mongo, pg, copy, bad):
    mongo.knowledge_sources.insert_many([full_doc(B), {**full_doc(A), **bad}])
    code, out = copy()
    assert code == 1 and "ERROR: source" in out and "nothing was saved" in out
    assert pg.execute("SELECT to_regclass('knowledge_sources') AS t").fetchone() == {"t": None}


def test_script_only_loads_the_database_code():
    """It must never pull in the server, the pipeline or anything that calls out."""
    code = ("import sys, scripts.copy_from_mongo; "
            "print([m for m in sys.modules if m.startswith(('src', 'app.')) or m in ('requests', 'httpx', 'smtplib', 'openai', 'anthropic')])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert sorted(eval(out)) == ["app.config", "app.db", "app.db.postgres", "app.db.sources"]
