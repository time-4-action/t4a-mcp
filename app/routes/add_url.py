from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, HttpUrl

from app.auth import require_api_key
from app.db import sources
from app.pipeline.ingester import ingest_source

router = APIRouter()


class AddUrlBody(BaseModel):
    url: HttpUrl
    label: str | None = None


@router.post("/admin/add-url")
async def add_url(body: AddUrlBody, _: str = Depends(require_api_key)):
    url_str = str(body.url)

    existing = await sources.find_by_url(url_str)
    if existing:
        raise HTTPException(409, f"URL already registered: {existing['_id']}")

    source_doc = {
        "_id": sources.new_id(),
        "type": "url",
        "label": body.label or url_str,
        "url": url_str,
        "status": "pending",
        "createdAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc),
    }
    await sources.insert(source_doc)

    try:
        updates = await ingest_source(source_doc=source_doc)
        updates["updatedAt"] = datetime.now(timezone.utc)
        await sources.update(source_doc["_id"], updates)
    except Exception as e:
        await sources.update(source_doc["_id"], {"status": "error", "errorMessage": str(e)})
        raise HTTPException(500, f"Ingestion failed: {e}")

    return {
        "sourceId": source_doc["_id"],
        "url": url_str,
        "status": updates.get("status"),
        "totalChunks": updates.get("totalChunks", 0),
    }
