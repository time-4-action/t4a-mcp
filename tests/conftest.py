"""Shared fixtures: a real Postgres, an in-memory ChromaDB, and fakes for every paid or remote service.

TEST_DATABASE_URL must point at a throwaway Postgres 18: its tables are emptied before every test.
DATABASE_URL is deliberately never used here.
"""

import hashlib
import ipaddress
import os
import socket
import tempfile

# Set before app.config is imported, so a local .env can't put real keys or hosts into a test run
# (load_dotenv never overrides a variable that is already set).
_tmp = tempfile.mkdtemp(prefix="t4a-mcp-tests-")
os.environ.update(
    DATABASE_URL="",
    OPENAI_API_KEY="",
    ANTHROPIC_API_KEY="",
    ADMIN_API_KEY="admin-key",
    API_KEY="",
    AGENT_READ_KEY="agent-key",
    MK_BASE_URL="",
    MK_SECRET_KEY="",
    GMAIL_EMAIL="",
    GMAIL_APP_PASSWORD="",
    CRAWL_DELAY_MS="0",
    UPLOAD_DIR=os.path.join(_tmp, "uploads"),
    BM25_DIR=os.path.join(_tmp, "bm25"),
    ANONYMIZED_TELEMETRY="False",
)

import chromadb
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.config as settings
from app.db import postgres, sources
from app.pipeline import ingester
from app.search import bm25
from app.vector import chroma

ADMIN = {"x-api-key": "admin-key"}
AGENT = {"x-api-key": "agent-key"}


@pytest.fixture(autouse=True)
def no_outside_network(monkeypatch):
    """No test may reach another machine: no API call, no message, nothing."""
    real_connect = socket.socket.connect

    def connect(self, address):
        if self.family != socket.AF_UNIX and not ipaddress.ip_address(address[0]).is_loopback:
            raise RuntimeError(f"test tried to connect to {address}")
        return real_connect(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if host not in ("localhost", "127.0.0.1", "::1"):
            raise RuntimeError(f"test tried to look up {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    real_getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.fixture
def database_url(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("Set TEST_DATABASE_URL to a throwaway Postgres 18 (see README.md)")
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    return url


@pytest.fixture
def collection(monkeypatch):
    """The knowledge collection, in memory instead of over HTTP."""
    client = chromadb.EphemeralClient()
    for name in client.list_collections():
        client.delete_collection(name)
    col = client.create_collection("company_knowledge", metadata={"hnsw:space": "cosine"})
    monkeypatch.setattr(chroma, "_collection", col)
    monkeypatch.setattr(bm25, "_global_index", bm25.BM25Index())
    return col


def fake_vector(text: str) -> list[float]:
    return [b / 255 for b in hashlib.sha256(text.encode()).digest()[:8]]


@pytest.fixture
def pages(monkeypatch):
    """URL -> page text. Stands in for the web, the enricher (Anthropic) and the embedder (OpenAI)."""
    web: dict[str, str] = {}

    async def parse_url(url):
        if url not in web:
            raise ValueError(f"No extractable content at {url}")
        return web[url], hashlib.sha256(web[url].encode()).hexdigest()

    async def parse_file(path):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        return text, hashlib.sha256(text.encode()).hexdigest()

    async def enrich(text, chunks, concurrency):
        return [f"context: {c.text}" for c in chunks]

    async def summary(text, label):
        return f"summary of {label}"

    async def embed(texts):
        return [fake_vector(t) for t in texts]

    monkeypatch.setattr(ingester, "parse_url", parse_url)
    monkeypatch.setattr(ingester, "parse_file", parse_file)
    monkeypatch.setattr(ingester, "enrich_chunks_batch", enrich)
    monkeypatch.setattr(ingester, "generate_summary", summary)
    monkeypatch.setattr(ingester, "embed_texts", embed)
    return web


@pytest.fixture
def client(database_url, collection, pages):
    from app.routes import (
        add_url, add_urls_bulk, agent_knowledge, reindex, search_test, sources as sources_route,
        upload_file, upload_sitemap,
    )

    api = FastAPI()
    for module in (add_url, add_urls_bulk, agent_knowledge, reindex, search_test, sources_route,
                   upload_file, upload_sitemap):
        api.include_router(module.router)

    async def empty():
        async with postgres.connection() as conn:
            await conn.execute("TRUNCATE knowledge_sources")

    # One event loop for the whole test, as in production.
    with TestClient(api, raise_server_exceptions=False) as c:
        c.portal.call(empty)
        yield c
        c.portal.call(postgres.close)


@pytest.fixture
def insert(client):
    """Store a source as given (field names as in the API's documents, ids as 24 hex characters)."""
    def _insert(doc):
        client.portal.call(sources.insert, doc)
        return doc["_id"]

    return _insert
