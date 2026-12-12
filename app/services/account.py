"""Account controls: export everything Personal AI Agent stores about a user, and delete the
account.

Export walks every table linked to the user, so new tables are included automatically.
Secrets never leave the server: any column whose name suggests a hash, token, secret,
code verifier or ciphertext is left out.

Deleting revokes Google access at Google first, then deletes the user row; every table
references users with ON DELETE CASCADE, so all of their data goes with it.
"""

import json
import uuid
from datetime import date, datetime, time
from email.message import EmailMessage
from typing import Any

from sqlalchemy import Table, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import log
from app.core.mailer import send_email
from app.documents import secure as doc_secure
from app.health.secure import unseal
from app.integrations import connections
from app.models import Base, Connection, User
from app.models.base import utcnow

_SECRET_MARKERS = ("hash", "token", "secret", "verifier", "cipher", "password")
# Web Push subscription keys and endpoint: enough to send to the browser, so never exported.
_SECRET_COLUMNS = {"p256dh", "auth", "endpoint"}
_OWNER_COLUMNS = ("owner_user_id", "user_id")
# Server bookkeeping isn't the user's data.
# Document text pieces are a search index of the files, which stay in Documents.
_SKIP_TABLES = {"job_runs", "alembic_version", "document_chunks"}


def _is_secret(column: str) -> bool:
    return column.lower() in _SECRET_COLUMNS or any(m in column.lower() for m in _SECRET_MARKERS)


def _plain(value: Any) -> Any:
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _user_tables() -> list[tuple[Table, str]]:
    found = []
    for table in Base.metadata.sorted_tables:
        if table.name in _SKIP_TABLES or table.name == "users":
            continue
        owner = next((c for c in _OWNER_COLUMNS if c in table.c), None)
        if owner:
            found.append((table, owner))
    return found


def _row(row: Any, owner_id: uuid.UUID, table: str = "") -> dict[str, Any]:
    """One exported row. Encrypted text (`*_enc`) is decrypted for its owner."""
    open_ = doc_secure.unseal if table == "documents" else unseal
    out: dict[str, Any] = {}
    for key, value in row.items():
        if _is_secret(key):
            continue
        if key.endswith("_enc"):
            out[key.removesuffix("_enc")] = open_(value, owner_id)
        else:
            out[key] = _plain(value)
    return out


async def export_data(db: AsyncSession, user: User) -> dict[str, Any]:
    data: dict[str, Any] = {
        "exported_at": utcnow().isoformat(),
        "account": {"id": str(user.id), "email": user.email,
                    "display_name": user.display_name, "created_at": _plain(user.created_at)},
    }
    for table, owner in _user_tables():
        rows = (await db.execute(select(table).where(table.c[owner] == user.id))).mappings()
        data[table.name] = [_row(row, user.id, table.name) for row in rows]
    data["note"] = ("Secrets such as password hashes, sign-in tokens and Google tokens are "
                    "not included. News isn't stored, so only your news preferences and the "
                    "days a digest was sent are listed.")
    return data


async def email_export(db: AsyncSession, user: User) -> None:
    """Send the export to the account's email as a JSON attachment."""
    s = get_settings()
    payload = json.dumps(await export_data(db, user), indent=2, ensure_ascii=False)
    msg = EmailMessage()
    msg["From"] = s.smtp_from
    msg["To"] = user.email
    msg["Subject"] = "Your Personal AI Agent data"
    msg.set_content("Attached is a copy of the data Personal AI Agent stores for your account, "
                    "as JSON."
                    "\n\nIf you didn't ask for this, change your password and sign out of "
                    "other devices in Settings.\n\n— Personal AI Agent")
    msg.add_attachment(payload.encode(), maintype="application", subtype="json",
                       filename=f"personal-ai-agent-export-{utcnow():%Y-%m-%d}.json")
    await send_email(msg)


async def delete_account(db: AsyncSession, user: User) -> None:
    services = (await db.scalars(select(Connection.service)
                                 .where(Connection.owner_user_id == user.id))).all()
    for service in services:
        # Revokes the grant at Google (best effort) and deletes the stored tokens.
        await connections.disconnect(db, user.id, service)
    user_id = str(user.id)
    # One statement; ON DELETE CASCADE removes every row that belongs to the user.
    await db.execute(delete(User).where(User.id == user.id))
    await db.commit()
    log.info("account_deleted", user_id=user_id, connections=len(services))
