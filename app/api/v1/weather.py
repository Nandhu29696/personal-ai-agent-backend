import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, user_rate_limit
from app.core.database import get_db
from app.integrations import open_meteo
from app.models import ClimateWatch, SavedPlace
from app.services.timeutil import is_valid_zone
from app.weather import climate
from app.weather import service as weather

router = APIRouter(prefix="/weather", tags=["weather"])
MAX_PLACES = 10


class PlaceIn(BaseModel):
    label: str = Field(min_length=1, max_length=60)
    name: str = Field(min_length=1, max_length=200)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    timezone: str = Field(default="UTC", max_length=64)
    is_primary: bool = False


class PlaceUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=60)
    alerts_enabled: bool | None = None
    is_primary: bool | None = None


class PlaceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    label: str
    name: str
    latitude: float
    longitude: float
    timezone: str
    is_primary: bool
    alerts_enabled: bool


class SearchResult(BaseModel):
    name: str
    latitude: float
    longitude: float
    timezone: str
    country_code: str | None = None


async def _place_or_404(db: AsyncSession, user_id: uuid.UUID, place_id: uuid.UUID) -> SavedPlace:
    place = await weather.get_place(db, user_id, place_id)
    if place is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Place not found")
    return place


async def _make_primary(db: AsyncSession, user_id: uuid.UUID, place: SavedPlace) -> None:
    await db.execute(update(SavedPlace).where(SavedPlace.owner_user_id == user_id)
                     .values(is_primary=False))
    place.is_primary = True


@router.get("/search", response_model=list[SearchResult],
            dependencies=[Depends(user_rate_limit("place_search", 60, 60))])
async def search(q: str = Query(min_length=2, max_length=100),
                 _: CurrentUser = Depends(get_current_user)) -> list[SearchResult]:
    try:
        return [SearchResult(**vars(p)) for p in await open_meteo.search(q)]
    except open_meteo.WeatherError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc


@router.get("/locate", response_model=SearchResult,
            dependencies=[Depends(user_rate_limit("place_locate", 10, 600))])
async def locate(latitude: float = Query(ge=-90, le=90), longitude: float = Query(ge=-180, le=180),
                 timezone: str | None = Query(default=None, max_length=64),
                 _: CurrentUser = Depends(get_current_user)) -> SearchResult:
    """Name and time zone for the device's own position ("use my location").

    The device's time zone is used when it's valid; otherwise the forecast's. If the town
    can't be named, the place is still usable as "Current location".
    """
    lat, lon = round(latitude, 4), round(longitude, 4)
    name = await open_meteo.reverse(lat, lon)
    tz = timezone if timezone and is_valid_zone(timezone) else None
    if tz is None:
        try:
            tz = (await open_meteo.forecast(lat, lon)).timezone
        except open_meteo.WeatherError:
            tz = "UTC"
    return SearchResult(name=name or "Current location", latitude=lat, longitude=lon,
                        timezone=tz if is_valid_zone(tz) else "UTC")


@router.get("/places", response_model=list[PlaceOut])
async def list_places(current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> list[PlaceOut]:
    return [PlaceOut.model_validate(p) for p in await weather.places(db, current.user.id)]


@router.post("/places", response_model=PlaceOut, status_code=status.HTTP_201_CREATED)
async def add_place(body: PlaceIn, current: CurrentUser = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)) -> PlaceOut:
    existing = await weather.places(db, current.user.id)
    if len(existing) >= MAX_PLACES:
        raise HTTPException(status.HTTP_409_CONFLICT, f"You can save up to {MAX_PLACES} places")
    data = body.model_dump()
    if not is_valid_zone(data["timezone"]):
        data["timezone"] = "UTC"
    place = SavedPlace(owner_user_id=current.user.id, **data)
    db.add(place)
    await db.flush()
    if body.is_primary or not existing:
        await _make_primary(db, current.user.id, place)
    await db.commit()
    return PlaceOut.model_validate(place)


@router.patch("/places/{place_id}", response_model=PlaceOut)
async def update_place(place_id: uuid.UUID, body: PlaceUpdate,
                       current: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> PlaceOut:
    place = await _place_or_404(db, current.user.id, place_id)
    if body.label is not None:
        place.label = body.label
    if body.alerts_enabled is not None:
        place.alerts_enabled = body.alerts_enabled
    if body.is_primary:
        await _make_primary(db, current.user.id, place)
    await db.commit()
    return PlaceOut.model_validate(place)


@router.delete("/places/{place_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_place(place_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> None:
    place = await _place_or_404(db, current.user.id, place_id)
    was_primary = place.is_primary
    await db.delete(place)
    await db.flush()
    if was_primary:
        rest = await weather.places(db, current.user.id)
        if rest:
            rest[0].is_primary = True
    await db.commit()


@router.get("/forecast")
async def forecast(place_id: uuid.UUID | None = None,
                   current: CurrentUser = Depends(get_current_user),
                   db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Forecast for a saved place (the primary one by default)."""
    place = await weather.get_place(db, current.user.id, place_id)
    if place is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Add a place first")
    try:
        fc = await open_meteo.forecast(place.latitude, place.longitude)
    except open_meteo.WeatherError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return weather.forecast_view(place, fc, await weather.air_or_none(place))


class ClimateWatchIn(BaseModel):
    enabled: bool


@router.get("/climate-watch")
async def get_climate_watch(current: CurrentUser = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Whether the daily climate-news heads-up is on (it is by default)."""
    watch = await db.get(ClimateWatch, current.user.id)
    sent = watch.last_sent_on if watch else None
    return {"enabled": True if watch is None else watch.enabled,
            "last_sent_on": sent.isoformat() if sent else None}


@router.put("/climate-watch")
async def set_climate_watch(body: ClimateWatchIn, current: CurrentUser = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    watch = await climate.get_watch(db, current.user.id)
    watch.enabled = body.enabled
    await db.commit()
    return {"enabled": watch.enabled,
            "last_sent_on": watch.last_sent_on.isoformat() if watch.last_sent_on else None}
