import io
import uuid
import zipfile

import httpx
import pytest
from httpx import AsyncClient
from pypdf import PdfWriter

from app.documents import chunk, extract, ocr, search, service
from app.models import Document

PASSWORD = "lisbon-trip-2026"


async def _signed_in(client: AsyncClient, email: str) -> dict[str, str]:
    res = await client.post("/api/v1/auth/register", json={
        "display_name": email.split("@")[0], "email": email, "password": PASSWORD})
    assert res.status_code == 201, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _pdf(text: str) -> bytes:
    """A one-page PDF with real text in it (offsets computed, so any reader accepts it)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)
    return out


def _docx(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml",
                   f'<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
    return buf.getvalue()


def _blank_pdf() -> bytes:
    w = PdfWriter()
    w.add_blank_page(612, 792)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


async def _upload(client: AsyncClient, h: dict, name: str, data: bytes,
                  category: str = "health", title: str | None = None):
    form = {"category": category, **({"title": title} if title else {})}
    return await client.post("/api/v1/documents", headers=h, data=form,
                             files={"file": (name, data)})


def test_the_helpers_read_chunk_and_rank() -> None:
    pages = extract.extract("pdf", _pdf("Hemoglobin 13.5 g/dL, normal range 12 to 16"))
    assert pages[0][0] == 1 and "Hemoglobin" in pages[0][1]
    assert "Invoice 42" in extract.extract("docx", _docx("Invoice 42 for the hotel"))[0][1]
    assert len(chunk.chunks([(1, " ".join(["w"] * 700))])) == 3
    best = search.rank("my blood test hemoglobin", [("a", "Blood test: hemoglobin 13.5"),
                                                    ("b", "Hotel in Lisbon, three nights")])
    assert [k for k, _ in best] == ["a"]
    assert search.rank("anything", []) == [] and search.rank("the of", [("a", "text")]) == []


async def test_embedding_client_posts_batches_and_validates_dimensions(monkeypatch) -> None:
    from app.core.config import get_settings
    from app.documents import embedding

    seen: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = request.content
        vectors = [[0.0] * 768, [1.0] + [0.0] * 767]
        return httpx.Response(200, json={
            "data": [{"index": i, "embedding": vector} for i, vector in enumerate(vectors)]
        })

    monkeypatch.setattr(embedding, "transport", httpx.MockTransport(handler))
    monkeypatch.setattr(get_settings(), "llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(get_settings(), "llm_embedding_model", "embedding-model")
    result = await embedding.embed(["one", "two"])
    assert len(result) == 2 and len(result[0]) == 768
    assert seen["url"] == "https://example.test/v1/embeddings"
    assert b'"dimensions":768' in seen["body"]


async def test_upload_list_download_and_delete(client: AsyncClient) -> None:
    h = await _signed_in(client, "doc1@example.org")
    up = await _upload(client, h, "blood.pdf", _pdf("Hemoglobin 13.5 g/dL"), title="Blood test")
    assert up.status_code == 201, up.text
    doc = up.json()
    assert doc["status"] == "ready" and doc["title"] == "Blood test" and doc["pages"] == 1
    assert doc["filename"] == "blood.pdf" and doc["category"] == "health"

    listed = (await client.get("/api/v1/documents", headers=h)).json()
    assert [d["id"] for d in listed] == [doc["id"]]
    only_travel = await client.get("/api/v1/documents?category=travel", headers=h)
    assert only_travel.json() == []

    got = await client.get(f"/api/v1/documents/{doc['id']}/file", headers=h)
    assert got.status_code == 200 and got.content.startswith(b"%PDF-")
    assert got.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in got.headers["content-disposition"]

    assert (await client.delete(f"/api/v1/documents/{doc['id']}", headers=h)).status_code == 204
    assert (await client.get(f"/api/v1/documents/{doc['id']}/file", headers=h)).status_code == 404
    assert (await client.get("/api/v1/documents", headers=h)).json() == []


async def test_nobody_else_can_see_or_open_a_document(client: AsyncClient) -> None:
    mine = await _signed_in(client, "owner@example.org")
    other = await _signed_in(client, "snoop@example.org")
    doc = (await _upload(client, mine, "a.txt", b"My private notes about the trip.")).json()
    assert (await client.get("/api/v1/documents", headers=other)).json() == []
    path = f"/api/v1/documents/{doc['id']}"
    assert (await client.get(path + "/file", headers=other)).status_code == 404
    assert (await client.delete(path, headers=other)).status_code == 404
    assert (await client.get("/api/v1/documents")).status_code == 401


async def test_bad_uploads_are_refused_with_a_reason(client: AsyncClient) -> None:
    h = await _signed_in(client, "doc2@example.org")
    assert (await _upload(client, h, "tool.exe", b"MZ\x90\x00")).status_code == 415
    assert (await _upload(client, h, "fake.pdf", b"not a pdf at all")).status_code == 415
    assert (await _upload(client, h, "empty.txt", b"")).status_code == 400
    wrong = await _upload(client, h, "a.txt", b"some words here", category="secret")
    assert wrong.status_code == 400
    assert (await _upload(client, h, "big.txt", b"x " * (6 * 1024 * 1024))).status_code == 413
    first = await _upload(client, h, "dup.txt", b"The same words twice.")
    again = await _upload(client, h, "other-name.txt", b"The same words twice.")
    assert first.status_code == 201 and again.status_code == 409


async def test_a_scan_is_kept_but_marked_unreadable(client: AsyncClient) -> None:
    h = await _signed_in(client, "doc3@example.org")
    res = await _upload(client, h, "scan.pdf", _blank_pdf())
    assert res.status_code == 201
    assert res.json()["status"] == "failed" and "No text found" in res.json()["error"]
    kept = await client.get(f"/api/v1/documents/{res.json()['id']}/file", headers=h)
    assert kept.status_code == 200


async def test_the_assistant_reads_only_the_kinds_the_user_allows(
        client: AsyncClient, db_session_factory) -> None:
    h = await _signed_in(client, "doc4@example.org")
    await _upload(client, h, "blood.pdf", _pdf("Hemoglobin 13.5 g/dL in the blood test"),
                  category="health", title="Blood test March")
    await _upload(client, h, "hotel.txt",
                  b"Hotel Avenida booked for three nights, reference ZX81QP.",
                  category="travel", title="Lisbon hotel")
    me = (await client.get("/api/v1/me", headers=h)).json()["id"]

    import uuid
    uid = uuid.UUID(me)
    async with db_session_factory() as db:
        health = await service.find(db, uid, "what was my hemoglobin")
        hotel = await service.find(db, uid, "hotel reference number")
        assert health == []  # health is off until the user turns it on
        assert hotel and hotel[0].title == "Lisbon hotel" and "ZX81QP" in hotel[0].text
        assert await service.blocked_count(db, uid) == 1

    assert (await client.get("/api/v1/documents/settings", headers=h)).json() == {
        "health": False, "travel": True, "personal": False, "other": True}
    saved = await client.put("/api/v1/documents/settings", headers=h, json={
        "health": True, "travel": True, "personal": False, "other": True})
    assert saved.status_code == 200
    async with db_session_factory() as db:
        found = await service.find(db, uid, "what was my hemoglobin")
        assert found and found[0].title == "Blood test March" and found[0].page == 1
        assert await service.find(db, uid, "hemoglobin", category="travel") == []
        assert await service.blocked_count(db, uid) == 0


async def test_document_search_uses_pgvector_when_embeddings_are_configured(
        client: AsyncClient, db_session_factory, monkeypatch) -> None:
    from app.documents import embedding

    async def fake_embed(texts: list[str]) -> list[list[float]]:
        vector = [1.0] + [0.0] * 767
        return [vector for _ in texts]

    monkeypatch.setattr(embedding, "is_configured", lambda: True)
    monkeypatch.setattr(embedding, "embed", fake_embed)
    h = await _signed_in(client, "vector@example.org")
    await _upload(client, h, "blood.txt", b"Hemoglobin 13.5 g/dL", title="Blood test")

    me = (await client.get("/api/v1/me", headers=h)).json()["id"]
    async with db_session_factory() as db:
        found = await service.find(db, uuid.UUID(me), "laboratory result")
        assert found and found[0].title == "Blood test"


async def test_titles_files_and_text_are_stored_encrypted_and_bound_to_the_owner(
        client: AsyncClient, db_session_factory, monkeypatch) -> None:
    import base64
    import uuid

    from sqlalchemy import select

    from app.core.config import get_settings
    from app.documents.secure import unseal
    from app.models import DocumentChunk, DocumentFile

    monkeypatch.setattr(get_settings(), "token_encryption_key",
                        base64.urlsafe_b64encode(b"k" * 32).decode())
    h = await _signed_in(client, "doc5@example.org")
    up = await _upload(client, h, "r.txt", b"Secret diagnosis words appear here today.",
                       title="Oncology report")
    assert up.status_code == 201, up.text
    async with db_session_factory() as db:
        doc = await db.scalar(select(Document))
        chunk_row = await db.scalar(select(DocumentChunk))
        stored = await db.scalar(select(DocumentFile))
        for blob, clear in ((doc.title_enc, "Oncology"), (doc.filename_enc, "r.txt"),
                            (chunk_row.text_enc, "diagnosis"), (stored.data_enc, "diagnosis")):
            assert clear not in blob and not blob.startswith("p:")
        assert unseal(doc.title_enc, doc.owner_user_id) == "Oncology report"
        # Copied into someone else's account, it can't be read.
        assert unseal(doc.title_enc, uuid.uuid4()) is None
    # And the owner still gets everything back through the API.
    titles = [d["title"] for d in (await client.get("/api/v1/documents", headers=h)).json()]
    assert titles == ["Oncology report"]
    file = await client.get(f"/api/v1/documents/{up.json()['id']}/file", headers=h)
    assert file.content == b"Secret diagnosis words appear here today."


async def test_export_lists_documents_readably_without_the_index(client: AsyncClient) -> None:
    """"Download my data" names each document (decrypted) but not the search index."""
    h = await _signed_in(client, "export@example.com")
    res = await _upload(client, h, "blood.txt", b"Hemoglobin 14 g/dl " * 20, title="Blood test")
    assert res.status_code == 201
    data = (await client.get("/api/v1/me/export", headers=h)).json()
    assert [d["title"] for d in data["documents"]] == ["Blood test"]
    assert "document_chunks" not in data and "document_files" not in data


# --- Reading scanned pages and photos (OCR) -------------------------------------------------

def _picture(text: str, fmt: str = "PNG") -> bytes:
    """A picture of some text, as a scan or a phone photo would be."""
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (1400, 360), "white")
    ImageDraw.Draw(img).text((40, 100), text, fill="black", font=ImageFont.load_default(size=72))
    buf = io.BytesIO()
    img.save(buf, fmt)
    return buf.getvalue()


needs_tesseract = pytest.mark.skipif(not ocr.available(), reason="Tesseract isn't installed")


@needs_tesseract
async def test_a_scanned_pdf_is_read_and_found(client: AsyncClient) -> None:
    from PIL import Image
    h = await _signed_in(client, "scan@example.com")
    page = Image.open(io.BytesIO(_picture("Hemoglobin 14 grams per decilitre")))
    buf = io.BytesIO()
    page.save(buf, "PDF")  # a PDF that is only a picture: no text layer
    res = await _upload(client, h, "scan.pdf", buf.getvalue(), title="Scanned blood test")
    assert res.status_code == 201, res.text
    assert res.json()["status"] == "ready"
    pages = extract.extract("pdf", buf.getvalue())
    assert "hemoglobin" in pages[0][1].lower()


@needs_tesseract
async def test_a_photo_is_read_and_keeps_its_type(client: AsyncClient) -> None:
    h = await _signed_in(client, "photo@example.com")
    res = await _upload(client, h, "receipt.jpg", _picture("Hotel Lisbon total 480 euro", "JPEG"),
                        category="travel")
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "ready" and body["mime"] == "image/jpeg"
    png = await _upload(client, h, "other.png", _picture("Flight TP123 to Lisbon"), "travel")
    assert png.json()["mime"] == "image/png"


async def test_a_picture_without_text_recognition_is_kept_not_searchable(
        client: AsyncClient, monkeypatch) -> None:
    monkeypatch.setattr(ocr, "_command", lambda: None)
    h = await _signed_in(client, "noocr@example.com")
    res = await _upload(client, h, "photo.png", _picture("Hello there friend"))
    assert res.status_code == 201
    body = res.json()
    assert body["status"] == "failed" and "isn't set up" in body["error"]
    assert (await client.get(f"/api/v1/documents/{body['id']}/file", headers=h)).status_code == 200


async def test_a_fake_picture_and_a_huge_one_are_refused(client: AsyncClient) -> None:
    h = await _signed_in(client, "fake@example.com")
    # The name says picture, the bytes say text.
    assert (await _upload(client, h, "x.png", b"just words " * 30)).status_code == 415
    # A picture that unpacks to far more pixels than its size suggests is not processed.
    from PIL import Image
    big = io.BytesIO()
    Image.new("1", (9000, 9000)).save(big, "PNG")  # 81 million pixels, a few KB on disk
    res = await _upload(client, h, "huge.png", big.getvalue())
    assert res.status_code == 201 and res.json()["status"] == "failed"
