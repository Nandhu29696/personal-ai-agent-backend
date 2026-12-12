"""The user's documents: upload, list, download, delete, and which kinds the assistant may read."""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, user_rate_limit
from app.core.database import get_db
from app.core.ratelimit import rate_limit
from app.documents import extract, service
from app.documents.secure import unseal_bytes
from app.models import Document, DocumentFile

router = APIRouter(prefix="/documents", tags=["documents"])


class DocumentOut(BaseModel):
    id: uuid.UUID
    title: str
    filename: str
    category: str
    mime: str
    size_bytes: int
    status: str
    error: str | None
    pages: int | None
    created_at: datetime


class SettingsOut(BaseModel):
    health: bool
    travel: bool
    personal: bool
    other: bool


def _out(doc: Document) -> DocumentOut:
    return DocumentOut(id=doc.id, title=service.title_of(doc), filename=service.filename_of(doc),
                       category=doc.category, mime=doc.mime, size_bytes=doc.size_bytes,
                       status=doc.status, error=doc.error, pages=doc.pages,
                       created_at=doc.created_at)


async def _mine(db: AsyncSession, current: CurrentUser, document_id: uuid.UUID) -> Document:
    doc = await db.scalar(select(Document).where(
        Document.id == document_id, Document.owner_user_id == current.user.id))
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    return doc


@router.get("", response_model=list[DocumentOut])
async def list_documents(category: str | None = None,
                         current: CurrentUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> list[DocumentOut]:
    query = select(Document).where(Document.owner_user_id == current.user.id)
    if category:
        query = query.where(Document.category == category)
    rows = await db.scalars(query.order_by(Document.created_at.desc()).limit(100))
    return [_out(d) for d in rows]


@router.post("", response_model=DocumentOut, status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(rate_limit("documents", 30, 3600)),
                           Depends(user_rate_limit("documents_user", 30, 3600))])
async def upload(file: UploadFile = File(...), category: str = Form(...),
                 title: str | None = Form(None), current: CurrentUser = Depends(get_current_user),
                 db: AsyncSession = Depends(get_db)) -> DocumentOut:
    # Read one byte past the limit, so an oversized file is refused without loading all of it.
    data = await file.read(extract.MAX_BYTES + 1)
    try:
        doc = await service.add_document(db, current.user.id, category, title,
                                         file.filename or "document", data)
    except service.DocumentError as exc:
        await db.rollback()
        raise HTTPException(exc.status, str(exc)) from exc
    return _out(doc)


@router.get("/settings", response_model=SettingsOut)
async def read_settings(current: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> SettingsOut:
    s = await service.get_settings(db, current.user.id)
    await db.commit()
    return SettingsOut(health=s.health, travel=s.travel, personal=s.personal, other=s.other)


@router.put("/settings", response_model=SettingsOut)
async def save_settings(body: SettingsOut, current: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> SettingsOut:
    s = await service.get_settings(db, current.user.id)
    s.health, s.travel, s.personal, s.other = body.health, body.travel, body.personal, body.other
    await db.commit()
    return body


@router.get("/{document_id}/file")
async def download(document_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                   db: AsyncSession = Depends(get_db)) -> Response:
    doc = await _mine(db, current, document_id)
    stored = await db.get(DocumentFile, doc.id)
    data = unseal_bytes(stored.data_enc, doc.owner_user_id) if stored else None
    if data is None:
        raise HTTPException(status.HTTP_410_GONE, "This file can't be opened any more.")
    name = service.filename_of(doc).replace('"', "")
    return Response(data, media_type=doc.mime, headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(document_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> Response:
    doc = await _mine(db, current, document_id)
    await service.remove(db, current.user.id, doc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
