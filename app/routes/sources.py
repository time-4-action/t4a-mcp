from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from app.auth import require_api_key
from app.db import sources
from app.vector.chroma import delete_points, get_collection
from app.pipeline.ingester import ingest_source, full_bm25_rebuild

router = APIRouter()


def _format_source(doc: dict) -> dict:
    """Serialize a source for API response."""
    return {
        "id": doc["_id"],
        "type": doc.get("type"),
        "label": doc.get("label"),
        "status": doc.get("status"),
        "url": doc.get("url"),
        "originalName": doc.get("originalName"),
        "mimeType": doc.get("mimeType"),
        "totalChunks": doc.get("totalChunks", 0),
        "contentHash": doc.get("contentHash"),
        "lastIndexed": doc.get("lastIndexed"),
        "errorMessage": doc.get("errorMessage"),
        "createdAt": doc.get("createdAt"),
        "updatedAt": doc.get("updatedAt"),
        "isSitemapRoot": doc.get("isSitemapRoot", False),
        "sitemapChildCount": doc.get("sitemapChildCount"),
        "parentSitemapId": doc.get("parentSitemapId"),
    }


@router.get("/admin/sources")
async def list_sources(
    type: str = None,
    status: str = None,
    page: int = 1,
    limit: int = 50,
    _: str = Depends(require_api_key),
):
    total, docs = await sources.find_page(type, status, page, limit)

    return {
        "total": total,
        "page": page,
        "limit": limit,
        "sources": [_format_source(d) for d in docs],
    }


@router.get("/admin/source/{source_id}")
async def get_source(source_id: str, _: str = Depends(require_api_key)):
    try:
        doc = await sources.get(source_id)
    except Exception:
        raise HTTPException(400, "Invalid source ID")
    if not doc:
        raise HTTPException(404, "Source not found")
    return _format_source(doc)


@router.delete("/admin/source/{source_id}")
async def delete_source(source_id: str, _: str = Depends(require_api_key)):
    try:
        doc = await sources.get(source_id)
    except Exception:
        raise HTTPException(400, "Invalid source ID")
    if not doc:
        raise HTTPException(404, "Source not found")

    all_ids = (
        doc.get("childChunkIds", [])
        + doc.get("parentChunkIds", [])
        + ([doc["summaryChunkId"]] if doc.get("summaryChunkId") else [])
    )
    await delete_points(all_ids)
    await sources.delete(doc["_id"])
    await full_bm25_rebuild()

    return {"deleted": True, "chunksRemoved": len(all_ids)}


@router.post("/admin/source/{source_id}/reindex")
async def reindex_single(source_id: str, _: str = Depends(require_api_key)):
    try:
        doc = await sources.get(source_id)
    except Exception:
        raise HTTPException(400, "Invalid source ID")
    if not doc:
        raise HTTPException(404, "Source not found")

    updates = await ingest_source(source_doc=doc, force=True)
    updates["updatedAt"] = datetime.now(timezone.utc)
    await sources.update(doc["_id"], updates)
    await full_bm25_rebuild()

    return {"sourceId": source_id, **{k: v for k, v in updates.items() if k != "parentChunkMap"}}


@router.get("/admin/stats")
async def get_stats(_: str = Depends(require_api_key)):
    stats = await sources.stats()

    # ChromaDB chunk count
    try:
        chroma_count = get_collection().count()
    except Exception:
        chroma_count = 0

    return {
        "sources": {
            "total": stats["total"],
            "byType": stats["byType"],
            "byStatus": stats["byStatus"],
        },
        "chunks": {
            "totalChildChunks": stats["totalChildChunks"],
            "chromaDbCount": chroma_count,
        },
        "lastReindex": stats["lastIndexed"],
    }
