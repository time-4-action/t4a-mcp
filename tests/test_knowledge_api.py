"""The knowledge base HTTP API end to end: routes, ingestion, storage and retrieval on real databases."""

import re
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import ADMIN, AGENT, fake_vector

URL = "https://example.com/shipping"
TEXT = "\n\n".join(f"Paragraph {i}. " + f"Shipping rule number {i} applies to parcels. " * 12 for i in range(6))
SOURCE_KEYS = {
    "id", "type", "label", "status", "url", "originalName", "mimeType", "totalChunks", "contentHash",
    "lastIndexed", "errorMessage", "createdAt", "updatedAt", "isSitemapRoot", "sitemapChildCount",
    "parentSitemapId",
}
# Naive UTC with at most milliseconds: what /admin/* has always sent.
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{3}(000)?)?")
ID = re.compile(r"[0-9a-f]{24}")


def oid(n: int) -> str:
    return f"{n:024x}"


def sources(client, **params):
    r = client.get("/admin/sources", params=params, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def source(client, source_id):
    r = client.get(f"/admin/source/{source_id}", headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def add_url(client, pages, url=URL, text=TEXT, **body):
    pages[url] = text
    r = client.post("/admin/add-url", json={"url": url, **body}, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def test_add_url_stores_source_and_linked_chunks(client, pages, collection):
    r = add_url(client, pages, label="Shipping")
    sid = r["sourceId"]
    assert ID.fullmatch(sid)
    assert r == {"sourceId": sid, "url": URL, "status": "indexed", "totalChunks": r["totalChunks"]}
    assert r["totalChunks"] > 1

    s = source(client, sid)
    assert set(s) == SOURCE_KEYS
    assert (s["id"], s["type"], s["label"], s["status"], s["url"]) == (sid, "url", "Shipping", "indexed", URL)
    assert s["totalChunks"] == r["totalChunks"]
    assert re.fullmatch(r"[0-9a-f]{64}", s["contentHash"])
    assert s["isSitemapRoot"] is False
    assert [s[k] for k in ("errorMessage", "originalName", "mimeType", "sitemapChildCount", "parentSitemapId")] == [None] * 5
    for key in ("createdAt", "updatedAt", "lastIndexed"):
        assert STAMP.fullmatch(s[key]), s[key]
        assert abs(datetime.fromisoformat(s[key]) - datetime.now(timezone.utc).replace(tzinfo=None)) < timedelta(minutes=1)

    stored = collection.get()
    assert len(stored["ids"]) == r["totalChunks"] + 1  # plus the summary
    assert all(i.startswith(f"{sid}_") for i in stored["ids"])
    assert {m["source_id"] for m in stored["metadatas"]} == {sid}


def test_add_url_defaults_label_and_rejects_duplicate(client, pages):
    sid = add_url(client, pages)["sourceId"]
    assert source(client, sid)["label"] == URL
    r = client.post("/admin/add-url", json={"url": URL}, headers=ADMIN)
    assert r.status_code == 409
    assert r.json() == {"detail": f"URL already registered: {sid}"}
    assert sources(client)["total"] == 1


def test_failed_ingestion_is_kept_as_error(client):
    r = client.post("/admin/add-url", json={"url": URL}, headers=ADMIN)
    assert r.status_code == 500
    assert r.json() == {"detail": f"Ingestion failed: No extractable content at {URL}"}
    [s] = sources(client)["sources"]
    assert (s["status"], s["errorMessage"]) == ("error", f"No extractable content at {URL}")
    assert (s["totalChunks"], s["lastIndexed"], s["contentHash"]) == (0, None, None)


def test_bulk_urls(client, pages):
    add_url(client, pages)
    pages["https://example.com/new"] = "New page"
    r = client.post("/admin/add-urls-bulk", headers=ADMIN, json={"urls": [
        {"url": URL}, {"url": "https://example.com/new", "label": "New"}, {"url": "https://example.com/bad"}]})
    body = r.json()
    assert (body["indexed"], body["skipped"], body["failed"]) == (1, 1, 1)
    good, bad = body["sources"]
    assert good == {"sourceId": good["sourceId"], "url": "https://example.com/new", "status": "indexed"}
    assert bad == {"url": "https://example.com/bad", "status": "error",
                   "error": "No extractable content at https://example.com/bad"}
    # The bulk route reports the error but leaves the stored source pending.
    assert [s["status"] for s in sources(client)["sources"]] == ["indexed", "indexed", "pending"]


def test_upload_file(client):
    r = client.post("/admin/upload-file", headers=ADMIN, data={"label": "Terms"},
                    files={"file": ("terms.txt", b"Warranty terms", "text/plain")})
    assert r.status_code == 200, r.text
    sid = r.json()["sourceId"]
    assert r.json() == {"sourceId": sid, "label": "Terms", "status": "indexed", "totalChunks": 1}
    s = source(client, sid)
    assert (s["type"], s["originalName"], s["mimeType"], s["url"]) == ("file", "terms.txt", "text/plain", None)
    r = client.post(f"/admin/source/{sid}/reindex", headers=ADMIN)  # reads the stored filePath
    assert r.status_code == 200, r.text


def test_sitemap(client, pages):
    pages.update({"https://example.com/a": "Page a", "https://example.com/b": "Page b"})
    xml = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           + "".join(f"<url><loc>https://example.com/{p}</loc></url>" for p in ("a", "b", "missing"))
           + "</urlset>")
    r = client.post("/admin/upload-sitemap", headers=ADMIN, data={"base_label": "Site"},
                    files={"file": ("sitemap.xml", xml.encode(), "text/xml")})
    body = r.json()
    assert (body["urlsFound"], body["indexed"], body["skipped"], body["failed"]) == (3, 2, 0, 1)
    root = source(client, body["sitemapId"])
    assert (root["type"], root["label"], root["isSitemapRoot"], root["sitemapChildCount"]) == ("sitemap_root", "Site", True, 3)
    children = sources(client, type="sitemap_child")["sources"]
    assert [c["parentSitemapId"] for c in children] == [body["sitemapId"]] * 3


def test_list_filters_and_paging(client, insert):
    for n in range(1, 6):
        insert({"_id": oid(n), "type": "url" if n % 2 else "file", "status": "indexed" if n < 4 else "error",
                "label": f"s{n}", "createdAt": datetime(2026, 1, n), "updatedAt": datetime(2026, 1, n)})

    def ids(**params):
        return [int(s["id"], 16) for s in sources(client, **params)["sources"]]

    assert ids() == [1, 2, 3, 4, 5]
    assert ids(type="url") == [1, 3, 5]
    assert ids(status="error") == [4, 5]
    assert ids(type="url", status="indexed") == [1, 3]
    assert ids(type="", status="") == [1, 2, 3, 4, 5]
    assert ids(type="nope") == []
    assert ids(page=2, limit=2) == [3, 4]
    assert ids(page=3, limit=2) == [5]
    assert ids(page=9) == []
    assert ids(limit=0) == [1, 2, 3, 4, 5]
    assert ids(limit=-2) == [1, 2]
    page = sources(client, type="url", page=2, limit=2)
    assert (page["total"], page["page"], page["limit"]) == (3, 2, 2)
    assert client.get("/admin/sources", params={"page": 0}, headers=ADMIN).status_code == 500


def test_dates_are_naive_utc_milliseconds(client, insert):
    insert({"_id": oid(1), "type": "url", "createdAt": datetime(2026, 1, 2, 3, 4, 5, 678999, timezone.utc),
            "updatedAt": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)})
    s = source(client, oid(1))
    assert s["createdAt"] == "2026-01-02T03:04:05.678000"
    assert s["updatedAt"] == "2026-01-02T03:04:05"


@pytest.mark.parametrize("method,path", [("get", ""), ("delete", ""), ("post", "/reindex")])
def test_unknown_and_invalid_ids(client, method, path):
    for bad in ("nope", "z" * 24, oid(1) + "0"):
        r = getattr(client, method)(f"/admin/source/{bad}{path}", headers=ADMIN)
        assert (r.status_code, r.json()) == (400, {"detail": "Invalid source ID"})
    r = getattr(client, method)(f"/admin/source/{oid(1)}{path}", headers=ADMIN)
    assert (r.status_code, r.json()) == (404, {"detail": "Source not found"})


def test_uppercase_id_is_accepted(client, insert):
    insert({"_id": "abcdef" * 4, "type": "url", "label": "x"})
    assert source(client, "ABCDEF" * 4)["id"] == "abcdef" * 4


def test_delete_removes_chunks(client, pages, collection):
    keep = add_url(client, pages, url="https://example.com/keep")["sourceId"]
    gone = add_url(client, pages)
    r = client.delete(f"/admin/source/{gone['sourceId']}", headers=ADMIN)
    assert r.json()["deleted"] is True
    assert r.json()["chunksRemoved"] > gone["totalChunks"]
    assert {i.split("_")[0] for i in collection.get()["ids"]} == {keep}
    assert [s["id"] for s in sources(client)["sources"]] == [keep]


def test_reindex_one_replaces_chunks(client, pages, collection):
    sid = add_url(client, pages)["sourceId"]
    created = source(client, sid)["createdAt"]
    pages[URL] = "Now one short paragraph."
    r = client.post(f"/admin/source/{sid}/reindex", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"sourceId", "status", "contentHash", "childChunkIds", "parentChunkIds",
                             "summaryChunkId", "totalChunks", "lastIndexed", "updatedAt"}
    assert r.json()["childChunkIds"] == [f"{sid}_p0_c0"]
    assert sorted(collection.get()["ids"]) == [f"{sid}_p0_c0", f"{sid}_summary"]
    s = source(client, sid)
    assert (s["totalChunks"], s["createdAt"]) == (1, created)


def test_reindex_all(client, pages, insert):
    same = add_url(client, pages, url="https://example.com/same")["sourceId"]
    changed = add_url(client, pages)["sourceId"]
    insert({"_id": oid(1), "type": "url", "url": "https://example.com/gone", "label": "gone", "status": "pending"})
    insert({"_id": oid(2), "type": "sitemap_root", "label": "root", "status": "indexed", "isSitemapRoot": True})
    pages[URL] = "Changed"
    r = client.post("/admin/reindex-company-data", headers=ADMIN).json()
    assert (r["total"], r["reindexed"], r["unchanged"], r["failed"]) == (3, 1, 1, 1)
    assert r["bm25DocumentCount"] == source(client, same)["totalChunks"] + 1
    assert source(client, changed)["totalChunks"] == 1
    failed = source(client, oid(1))
    assert (failed["status"], failed["errorMessage"]) == ("error", "No extractable content at https://example.com/gone")
    # A later success keeps the old error message, as it always has.
    pages["https://example.com/gone"] = "Back"
    client.post("/admin/reindex-company-data", headers=ADMIN)
    back = source(client, oid(1))
    assert back["status"] == "indexed" and back["errorMessage"]


def test_reindex_all_refuses_when_the_sources_are_missing(client, pages, collection):
    from app.search import bm25

    def reindex():
        r = client.post("/admin/reindex-company-data", headers=ADMIN)
        return r.status_code, r.json()

    status, body = reindex()  # a new, empty knowledge base is fine
    assert (status, body["total"], body["bm25DocumentCount"]) == (200, 0, 0)

    bm25.rebuild_global_index(["a_p0_c0"], ["some text"])
    status, body = reindex()
    assert status == 409 and "No sources" in body["detail"]
    assert bm25.get_global_index().corpus_ids == ["a_p0_c0"]

    bm25._global_index = bm25.BM25Index()
    collection.add(ids=["a_p0_c0"], embeddings=[fake_vector("a")], documents=["some text"])
    assert reindex()[0] == 409
    assert collection.count() == 1


def test_stats(client, insert, collection):
    assert client.get("/admin/stats", headers=ADMIN).json() == {
        "sources": {"total": 0, "byType": {}, "byStatus": {}},
        "chunks": {"totalChildChunks": 0, "chromaDbCount": 0}, "lastReindex": None}
    insert({"_id": oid(1), "type": "url", "status": "indexed", "childChunkIds": ["a", "b"], "lastIndexed": datetime(2026, 1, 1)})
    insert({"_id": oid(2), "type": "url", "status": "error", "childChunkIds": ["c"], "lastIndexed": datetime(2026, 2, 1, 1, 2, 3)})
    insert({"_id": oid(3), "type": "sitemap_root", "status": "indexed"})
    insert({"_id": oid(4)})
    collection.add(ids=["a"], embeddings=[fake_vector("a")], documents=["a"])
    assert client.get("/admin/stats", headers=ADMIN).json() == {
        "sources": {"total": 4, "byType": {"url": 2, "sitemap_root": 1}, "byStatus": {"indexed": 2, "error": 1}},
        "chunks": {"totalChildChunks": 2, "chromaDbCount": 1}, "lastReindex": "2026-02-01T01:02:03"}


def test_agent_sources(client, insert):
    insert({"_id": oid(1), "type": "file", "originalName": "a.pdf", "filePath": "/app/uploads/x.pdf",
            "totalChunks": 12, "createdAt": datetime(2026, 1, 1, 0, 0, 0, 500000)})
    insert({"_id": oid(2), "type": "url", "url": URL, "createdAt": datetime(2026, 3, 1)})
    insert({"_id": oid(3), "label": "undated"})
    body = client.get("/agent/knowledge/sources", headers=AGENT).json()
    assert body == {"total": 3, "items": [
        {"source_id": oid(2), "title": URL, "type": "url", "url": URL, "chunks": 0, "created_at": "2026-03-01T00:00:00Z"},
        {"source_id": oid(1), "title": "a.pdf", "type": "file", "url": None, "chunks": 12, "created_at": "2026-01-01T00:00:00.500000Z"},
        {"source_id": oid(3), "title": "undated", "type": None, "url": None, "chunks": 0, "created_at": None},
    ]}


@pytest.fixture
def search_fakes(monkeypatch):
    import app.retrieval as retrieval
    import app.search.reranker as reranker

    class Reranker:
        def predict(self, pairs):
            return [sum(w in text.lower() for w in query.lower().split()) for query, text in pairs]

    async def embed_query(text):
        return fake_vector(text)

    monkeypatch.setattr(retrieval, "embed_query", embed_query)
    monkeypatch.setattr(reranker, "get_reranker", lambda: Reranker())


def test_agent_search_expands_to_the_parent_chunk(client, pages, search_fakes):
    sid = add_url(client, pages, text=TEXT, label="Shipping")["sourceId"]
    r = client.post("/agent/knowledge/search", json={"query": "paragraph 3.", "top_k": 1}, headers=AGENT)
    assert r.status_code == 200, r.text
    [hit] = r.json()["results"]
    assert set(hit) == {"source_id", "source_title", "source_type", "source_url", "text", "score"}
    assert (hit["source_id"], hit["source_title"], hit["source_type"], hit["source_url"]) == (sid, "Shipping", "url", URL)
    assert "Paragraph 3." in hit["text"]
    assert len(hit["text"]) > 400  # the ~800 character parent, not the ~200 character child


def test_search_falls_back_to_the_child_text(client, collection, search_fakes):
    # Chunks whose source row is gone, one with an id that was never valid.
    for sid in (oid(9), "not-an-id"):
        collection.add(ids=[f"{sid}_p0_c0"], embeddings=[fake_vector(sid)], documents=["context: child"],
                       metadatas=[{"source_id": sid, "parent_id": f"{sid}_p0", "original_text": "child", "chunk_type": "child"}])
    r = client.post("/agent/knowledge/search", json={"query": "child"}, headers=AGENT)
    assert [h["text"] for h in r.json()["results"]] == ["child", "child"]
