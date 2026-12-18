"""Adding, listing, searching and removing a person's documents."""

import asyncio
import hashlib
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import log
from app.documents import chunk, embedding, extract, search
from app.documents.secure import seal, seal_bytes, unseal
from app.models import AuditLog, Document, DocumentChunk, DocumentFile, DocumentSettings
from app.models.documents import CATEGORIES

MAX_DOCUMENTS = 50
MAX_TOTAL_BYTES = 100 * 1024 * 1024
MAX_CHUNKS_SEARCHED = 4000
EXCERPT_CHARS = 1200  # per passage handed to the model
EXTRACT_SECONDS = 100  # reading text; scans take longer (extract.OCR_SECONDS)
EMBEDDING_BATCH_SIZE = 64
INDEX_RETRY_SECONDS = 300  # pause for the worker after the embedding provider fails


class DocumentError(Exception):
    """A problem with the upload that the user can act on. `status` is the HTTP code."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# Medical and personal papers stay private until the user turns them on.
DEFAULT_READABLE = {"health": False, "travel": True, "personal": False, "other": True}


async def get_settings(db: AsyncSession, user_id: uuid.UUID) -> DocumentSettings:
    row = await db.get(DocumentSettings, user_id)
    if row is None:
        row = DocumentSettings(user_id=user_id, **DEFAULT_READABLE)
        db.add(row)
        await db.flush()
    return row


def readable_categories(s: DocumentSettings) -> list[str]:
    return [c for c in CATEGORIES if getattr(s, c)]


async def _may_read(db: AsyncSession, user_id: uuid.UUID, category: str) -> bool:
    """Whether the assistant may read this kind now. Asks the database again, and doesn't
    create the settings row, so uploads side by side can't clash over it."""
    allowed = await db.scalar(select(getattr(DocumentSettings, category))
                              .where(DocumentSettings.user_id == user_id))
    return DEFAULT_READABLE[category] if allowed is None else allowed


def _readable_in_sql() -> ColumnElement[bool]:
    """The same rule for many users at once. Needs DocumentSettings outer-joined to Document."""
    return or_(*(and_(Document.category == c,
                      func.coalesce(getattr(DocumentSettings, c), DEFAULT_READABLE[c]))
                 for c in CATEGORIES))


def _readable_document_ids():  # noqa: ANN202
    return (select(Document.id)
            .outerjoin(DocumentSettings, DocumentSettings.user_id == Document.owner_user_id)
            .where(Document.status == "ready", _readable_in_sql()))


async def save_settings(db: AsyncSession, user_id: uuid.UUID, readable: dict[str, bool]) -> None:
    """Store what the assistant may read. A kind that is off loses its vectors at once; one
    that was turned on gets them from the worker (index_due), and keyword search until then."""
    row = await get_settings(db, user_id)
    for category in CATEGORIES:
        setattr(row, category, readable[category])
    await db.execute(
        update(DocumentChunk)
        .where(DocumentChunk.owner_user_id == user_id, DocumentChunk.embedding.is_not(None),
               DocumentChunk.document_id.in_(select(Document.id).where(
                   Document.owner_user_id == user_id,
                   Document.category.notin_(readable_categories(row)))))
        .values(embedding=None)
        .execution_options(synchronize_session=False))
    await db.commit()


def title_of(doc: Document) -> str:
    return unseal(doc.title_enc, doc.owner_user_id) or "Document"


def filename_of(doc: Document) -> str:
    return unseal(doc.filename_enc, doc.owner_user_id) or "document"


async def add_document(db: AsyncSession, user_id: uuid.UUID, category: str, title: str | None,
                       filename: str, data: bytes) -> Document:
    if category not in CATEGORIES:
        raise DocumentError("Choose a category.")
    if not data:
        raise DocumentError("That file is empty.")
    if len(data) > extract.MAX_BYTES:
        raise DocumentError(f"Files can be up to {extract.MAX_BYTES // (1024 * 1024)} MB.", 413)
    name = (filename or "document").replace("\\", "/").rsplit("/", 1)[-1][:200] or "document"
    kind = extract.kind_of(name, data)
    if kind is None:
        raise DocumentError(
            "Upload a PDF, a Word (.docx) file, a text file or a PNG or JPG picture.", 415)

    count, total = (await db.execute(
        select(func.count(), func.coalesce(func.sum(Document.size_bytes), 0))
        .where(Document.owner_user_id == user_id))).one()
    if count >= MAX_DOCUMENTS or total + len(data) > MAX_TOTAL_BYTES:
        raise DocumentError("You've reached your document limit. Delete one to add another.", 409)
    digest = hashlib.sha256(data).hexdigest()
    if await db.scalar(select(Document.id).where(
            Document.owner_user_id == user_id, Document.sha256 == digest)):
        raise DocumentError("You've already added this file.", 409)

    clean_title = (title or "").strip()[:200] or name.rsplit(".", 1)[0][:200] or "Document"
    doc = Document(owner_user_id=user_id, category=category, mime=extract.mime_of(kind, data),
                   title_enc=seal(clean_title, user_id), filename_enc=seal(name, user_id),
                   size_bytes=len(data), sha256=digest, status="processing")
    db.add(doc)
    await db.flush()
    db.add(DocumentFile(document_id=doc.id, data_enc=seal_bytes(data, user_id)))

    try:
        pages = await asyncio.wait_for(
            asyncio.to_thread(extract.extract, kind, data), EXTRACT_SECONDS)
    except extract.Unreadable as exc:
        doc.status, doc.error = "failed", str(exc)[:200]
    except TimeoutError:
        doc.status, doc.error = "failed", "This file took too long to read."
    else:
        pieces = chunk.chunks(pages)
        vectors: list[list[float] | None] = [None] * len(pieces)
        # Making vectors sends the text to the AI provider: only for kinds the user allows.
        if embedding.is_configured() and await _may_read(db, user_id, category):
            try:
                for start in range(0, len(pieces), EMBEDDING_BATCH_SIZE):
                    batch = pieces[start:start + EMBEDDING_BATCH_SIZE]
                    vectors[start:start + len(batch)] = await embedding.embed(
                        [text for _, text in batch])
            except embedding.EmbeddingError as exc:
                # Uploads and keyword search must still work when the embedding provider is down.
                log.warning("document_embedding_failed", error=str(exc))
        for position, ((page, text), vector) in enumerate(zip(pieces, vectors, strict=True)):
            db.add(DocumentChunk(document_id=doc.id, owner_user_id=user_id, position=position,
                                 page=page, text_enc=seal(text, user_id), embedding=vector))
        doc.status, doc.chunk_count = "ready", len(pieces)
        doc.pages = max((p for p, _ in pages if p), default=None)
    db.add(AuditLog(owner_user_id=user_id, actor="user", action="document.upload",
                    details={"category": category, "size": len(data), "status": doc.status}))
    await db.commit()
    return doc


async def remove(db: AsyncSession, user_id: uuid.UUID, doc: Document) -> None:
    await db.execute(delete(Document).where(Document.id == doc.id))  # files, chunks cascade
    db.add(AuditLog(owner_user_id=user_id, actor="user", action="document.delete",
                    details={"category": doc.category}))
    await db.commit()


@dataclass
class Passage:
    document_id: uuid.UUID
    title: str
    category: str
    page: int | None
    text: str

    def as_dict(self) -> dict[str, Any]:
        return {"document_id": str(self.document_id), "title": self.title,
                "category": self.category, "page": self.page, "text": self.text}


async def _readable_docs(db: AsyncSession, user_id: uuid.UUID,
                         category: str | None) -> dict[uuid.UUID, Document]:
    allowed = readable_categories(await get_settings(db, user_id))
    if category:
        allowed = [c for c in allowed if c == category]
    if not allowed:
        return {}
    rows = await db.scalars(select(Document).where(
        Document.owner_user_id == user_id, Document.status == "ready",
        Document.category.in_(allowed)))
    return {d.id: d for d in rows}


async def has_readable(db: AsyncSession, user_id: uuid.UUID) -> bool:
    return bool(await _readable_docs(db, user_id, None))


async def blocked_count(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Ready documents the settings keep the assistant from reading (so it can say why)."""
    allowed = readable_categories(await get_settings(db, user_id))
    return await db.scalar(select(func.count()).select_from(Document).where(
        Document.owner_user_id == user_id, Document.status == "ready",
        Document.category.notin_(allowed or ["-"]))) or 0


async def find(db: AsyncSession, user_id: uuid.UUID, query: str,
               category: str | None = None, k: int = 4) -> list[Passage]:
    """The passages from the person's readable documents that best match the question."""
    docs = await _readable_docs(db, user_id, category)
    if not docs:
        return []
    chunks = (await db.scalars(
        select(DocumentChunk).where(DocumentChunk.document_id.in_(list(docs)))
        .order_by(DocumentChunk.document_id, DocumentChunk.position)
        .limit(MAX_CHUNKS_SEARCHED))).all()
    titles = {i: title_of(d) for i, d in docs.items()}
    texts: dict[str, tuple[DocumentChunk, str]] = {}
    for c in chunks:
        text = unseal(c.text_enc, user_id)
        if text:
            texts[str(c.id)] = (c, text)
    # The title counts too, so "my blood test" finds the report called "Blood test, March".
    candidates = k * 2
    by_words = [key for key, _ in search.rank(
        query, [(key, f"{titles[c.document_id]} {t}") for key, (c, t) in texts.items()],
        candidates)]
    by_meaning: list[str] = []
    if embedding.is_configured():
        try:
            query_vector = (await embedding.embed([query]))[0]
            vector_rows = (await db.scalars(
                select(DocumentChunk)
                .where(
                    DocumentChunk.owner_user_id == user_id,
                    DocumentChunk.document_id.in_(list(docs)),
                    DocumentChunk.embedding.is_not(None),
                )
                .order_by(DocumentChunk.embedding.cosine_distance(query_vector))
                .limit(candidates)
            )).all()
            for row in vector_rows:
                key = str(row.id)
                if key not in texts:
                    text = unseal(row.text_enc, user_id)
                    if text:
                        texts[key] = (row, text)
                if key in texts:
                    by_meaning.append(key)
        except embedding.EmbeddingError as exc:
            log.warning("document_query_embedding_failed", error=str(exc))
    out = []
    for key in search.fuse([by_words, by_meaning], k):
        c, text = texts[key]
        d = docs[c.document_id]
        out.append(Passage(d.id, titles[d.id], d.category, c.page, text[:EXCERPT_CHARS]))
    return out


_index_again_at = 0.0  # time.monotonic() before which the worker leaves the provider alone


async def index_due(db: AsyncSession, _now: datetime) -> int:
    """Worker job: keep vectors in step with what each user lets the assistant read.

    Removes vectors of kinds that are off, then makes one batch of missing ones for kinds that
    are on (turned on later, or uploaded while the provider was down). Returns how many."""
    global _index_again_at  # noqa: PLW0603
    readable = _readable_document_ids()
    await db.execute(
        update(DocumentChunk)
        .where(DocumentChunk.embedding.is_not(None), DocumentChunk.document_id.notin_(readable))
        .values(embedding=None).execution_options(synchronize_session=False))
    await db.commit()
    if not embedding.is_configured() or time.monotonic() < _index_again_at:
        return 0
    # Random order, so a few chunks that can't be read or embedded never block the rest.
    rows = (await db.execute(
        select(DocumentChunk.id, DocumentChunk.owner_user_id, DocumentChunk.text_enc)
        .where(DocumentChunk.embedding.is_(None), DocumentChunk.document_id.in_(readable))
        .order_by(func.random()).limit(EMBEDDING_BATCH_SIZE))).all()
    await db.commit()  # nothing stays locked while waiting for the provider
    pieces = [(row.id, text) for row in rows
              if (text := unseal(row.text_enc, row.owner_user_id))]
    if not pieces:
        return 0
    try:
        vectors = await embedding.embed([text for _, text in pieces])
    except embedding.EmbeddingError as exc:
        _index_again_at = time.monotonic() + INDEX_RETRY_SECONDS
        log.warning("document_index_failed", error=str(exc))
        return 0
    for (chunk_id, _), vector in zip(pieces, vectors, strict=True):
        # Checked again: the user may have turned this kind off in the meantime.
        await db.execute(
            update(DocumentChunk)
            .where(DocumentChunk.id == chunk_id, DocumentChunk.document_id.in_(readable))
            .values(embedding=vector).execution_options(synchronize_session=False))
    await db.commit()
    return len(pieces)
