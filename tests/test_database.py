"""The Postgres layer itself: boot, outages, ids and what gets stored."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg
import pytest
from fastapi.testclient import TestClient

import app.config as settings
from app.db import postgres, sources


@pytest.fixture
def fresh(database_url):
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS knowledge_sources, schema_migrations")
    yield database_url


def run(coro):
    async def go():
        try:
            return await coro
        finally:
            await postgres.close()

    return asyncio.run(go())


def test_processes_booting_together_migrate_once(fresh):
    async def boot():
        async with await psycopg.AsyncConnection.connect(
            fresh, autocommit=True, row_factory=psycopg.rows.dict_row
        ) as conn:
            await postgres.migrate(conn)

    async def go():
        await asyncio.gather(*(boot() for _ in range(8)))

    asyncio.run(go())
    with psycopg.connect(fresh) as conn:
        assert conn.execute("SELECT version FROM schema_migrations ORDER BY 1").fetchall() == [
            (n,) for n in range(1, len(postgres.MIGRATIONS) + 1)
        ]


def test_concurrent_first_requests(fresh):
    async def go():
        ids = [sources.new_id() for _ in range(20)]
        await asyncio.gather(*(sources.insert({"_id": i, "type": "url"}) for i in ids))
        return ids, await sources.find_by_types(["url"])

    ids, docs = run(go())
    assert [d["_id"] for d in docs] == ids  # ids sort in the order they were made


def test_ids():
    a, b = sources.new_id(), sources.new_id()
    assert len(a) == 24 and a < b
    assert sources.parse_id("ABCDEF" * 4) == "abcdef" * 4
    for bad in ("", "abc", "g" * 24, "a" * 24 + "\n"):
        with pytest.raises(ValueError):
            sources.parse_id(bad)


def test_update_changes_only_the_given_fields_and_strips_nul(fresh):
    async def go():
        i = sources.new_id()
        await sources.insert({"_id": i, "label": "a\0b", "url": "https://example.com/", "totalChunks": 1})
        await sources.update(i, {"totalChunks": 2, "parentChunkMap": {f"{i}_p0": "x\0y 'quoted' %s"}})
        await sources.update(sources.new_id(), {"totalChunks": 9})  # unknown id: no effect
        return i, await sources.get(i), await sources.parent_chunk_maps([i])

    i, doc, maps = run(go())
    assert doc == {"_id": i, "label": "ab", "url": "https://example.com/", "totalChunks": 2}
    assert maps == {i: {f"{i}_p0": "xy 'quoted' %s"}}


@pytest.fixture
def server(monkeypatch):
    """The real app, without its startup calls to ChromaDB, the products API and the model download."""
    monkeypatch.setitem(sys.modules, "src.vectorstore.manager", SimpleNamespace(vectorstore=MagicMock(), initialize_vectorstore=MagicMock()))
    import src.server.app as server
    from app.vector import chroma

    async def nothing():
        pass

    monkeypatch.setattr(server, "ensure_collection", nothing)
    monkeypatch.setattr(server, "get_reranker", lambda: None)
    monkeypatch.setattr(chroma, "_collection", MagicMock())
    monkeypatch.delenv("REINDEX_PRODUCTS_CRON", raising=False)
    return server


def test_server_start_creates_the_schema(server, fresh):
    # Only one test may run the lifespan of the real app: its MCP session manager starts once per process.
    with TestClient(server.api) as client:
        with psycopg.connect(fresh) as conn:
            assert conn.execute("SELECT count(*) FROM knowledge_sources").fetchone() == (0,)
        assert client.get("/health").json() == {
            "status": "ok", "version": "unknown", "vectorstore": "ok", "chromadb": "ok", "postgres": "ok"}


@pytest.mark.parametrize("url", ["", "postgresql://nobody:hidden-password@127.0.0.1:1/none"])
def test_health_without_a_database_is_degraded_but_200(server, monkeypatch, url):
    monkeypatch.setattr(settings, "DATABASE_URL", url)

    async def go():
        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(server.api), base_url="http://test") as client:
            return await client.get("/health")

    r = run(go())
    assert r.status_code == 200
    assert r.json()["status"] == "degraded"
    assert r.json()["postgres"].startswith("error: ")
    assert "hidden-password" not in r.text


def test_recovers_after_connections_are_cut(fresh):
    async def go():
        await postgres.ping()
        with psycopg.connect(fresh, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() "
                          "AND datname = current_database() AND backend_type = 'client backend'")
        return await sources.find_newest_first()

    assert run(go()) == []
