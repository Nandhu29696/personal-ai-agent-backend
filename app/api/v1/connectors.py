"""The connected-apps list: every connector, its status and what it may do."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user
from app.core.database import get_db
from app.integrations import registry

router = APIRouter(prefix="/connectors", tags=["connectors"])


class ConnectorOut(BaseModel):
    key: str
    name: str
    category: str
    agent: str
    provider: str
    status: registry.Status
    account: str | None = None
    can: list[str]
    actions: list[str]
    icon: str
    live: bool
    setup: list[str]
    cost: str
    docs: str


@router.get("", response_model=list[ConnectorOut])
async def list_connectors(current: CurrentUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> list[ConnectorOut]:
    return [ConnectorOut(key=s.connector.key, name=s.connector.name,
                         category=s.connector.category, agent=s.connector.agent,
                         provider=s.connector.provider, status=s.status, account=s.account,
                         can=list(s.connector.can), actions=list(s.connector.actions),
                         icon=s.connector.icon, live=s.connector.live,
                         setup=list(s.connector.setup), cost=s.connector.cost,
                         docs=s.connector.docs)
            for s in await registry.states(db, current.user.id)]
