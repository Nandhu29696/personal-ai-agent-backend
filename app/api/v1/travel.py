import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, user_rate_limit
from app.core.database import get_db
from app.models import Approval, Trip
from app.models.base import utcnow
from app.schemas.phase1 import ApprovalOut
from app.travel import planner
from app.travel import service as travel

router = APIRouter(prefix="/travel", tags=["travel"])
MAX_TRIPS = 20
MAX_TRIP_DAYS = 30


def _check_interests(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    if not set(value) <= set(planner.INTERESTS):
        raise ValueError(f"Unknown interest. Choose from: {', '.join(planner.INTERESTS)}")
    return list(dict.fromkeys(value))


class TripIn(BaseModel):
    destination: str = Field(min_length=1, max_length=200)
    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    timezone: str = Field(default="UTC", max_length=64)
    start_date: date
    end_date: date
    travellers: int = Field(default=1, ge=1, le=12)
    budget_style: str = Field(default="mid", pattern="^(budget|mid|comfort)$")
    interests: list[str] = Field(default_factory=list, max_length=9)
    notes: str = Field(default="", max_length=500)

    @field_validator("interests")
    @classmethod
    def _known_interests(cls, value: list[str] | None) -> list[str] | None:
        return _check_interests(value)

    @model_validator(mode="after")
    def _dates(self) -> "TripIn":
        if self.end_date < self.start_date:
            raise ValueError("The trip can't end before it starts")
        if (self.end_date - self.start_date).days + 1 > MAX_TRIP_DAYS:
            raise ValueError(f"Trips can be up to {MAX_TRIP_DAYS} days")
        return self


class TripUpdate(BaseModel):
    start_date: date | None = None
    end_date: date | None = None
    travellers: int | None = Field(default=None, ge=1, le=12)
    budget_style: str | None = Field(default=None, pattern="^(budget|mid|comfort)$")
    interests: list[str] | None = Field(default=None, max_length=9)
    notes: str | None = Field(default=None, max_length=500)
    flights_booked: bool | None = None
    stay_booked: bool | None = None

    @field_validator("interests")
    @classmethod
    def _known_interests(cls, value: list[str] | None) -> list[str] | None:
        return _check_interests(value)


class TripSummary(BaseModel):
    id: uuid.UUID
    destination: str
    city: str
    start_date: date
    end_date: date
    nights: int
    travellers: int
    days_until: int
    state: str  # upcoming | ongoing | past
    flights_booked: bool
    stay_booked: bool


class BudgetLine(BaseModel):
    category: str
    label: str
    low: int
    high: int
    basis: str


class BudgetOut(BaseModel):
    currency: str
    symbol: str
    lines: list[BudgetLine]
    total_low: int
    total_high: int
    notes: list[str]


class Link(BaseModel):
    kind: str
    name: str
    url: str


class TripDetail(TripSummary):
    country_code: str | None
    latitude: float
    longitude: float
    timezone: str
    budget_style: str
    interests: list[str]
    notes: str
    itinerary: list[dict[str, str]]
    itinerary_generated_by: str
    budget: BudgetOut
    links: list[Link]
    home: str | None
    packing_status: str | None  # None | proposed | executed | rejected | expired | failed


def _summary_fields(trip: Trip, today: date) -> dict[str, Any]:
    if trip.end_date < today:
        state = "past"
    elif trip.start_date <= today:
        state = "ongoing"
    else:
        state = "upcoming"
    return {"id": trip.id, "destination": trip.destination,
            "city": planner.short_name(trip.destination), "start_date": trip.start_date,
            "end_date": trip.end_date, "nights": travel.nights(trip),
            "travellers": trip.travellers, "days_until": (trip.start_date - today).days,
            "state": state, "flights_booked": trip.flights_booked,
            "stay_booked": trip.stay_booked}


async def _detail(db: AsyncSession, trip: Trip) -> TripDetail:
    now = utcnow()
    home = await travel.home_place(db, trip.owner_user_id)
    est = travel.estimate_for(trip, home)
    packing = (await db.get(Approval, trip.packing_approval_id)
               if trip.packing_approval_id else None)
    return TripDetail(
        **_summary_fields(trip, travel.local_today(trip, now)),
        country_code=trip.country_code, latitude=trip.latitude, longitude=trip.longitude,
        timezone=trip.timezone, budget_style=trip.budget_style, interests=trip.interests,
        notes=trip.notes, itinerary=trip.itinerary,
        itinerary_generated_by=trip.itinerary_generated_by,
        budget=BudgetOut(currency=est.currency, symbol=est.symbol,
                         lines=[BudgetLine(**vars(line)) for line in est.lines],
                         total_low=est.total_low, total_high=est.total_high, notes=est.notes),
        links=[Link(**link) for link in planner.booking_links(
            destination=trip.destination, start=trip.start_date, end=trip.end_date,
            travellers=trip.travellers, home=home.name if home else None)],
        home=home.name if home else None,
        packing_status=packing.status if packing else None,
    )


async def _trip_or_404(db: AsyncSession, user_id: uuid.UUID, trip_id: uuid.UUID) -> Trip:
    trip = await db.get(Trip, trip_id)
    if trip is None or trip.owner_user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Trip not found")
    return trip


@router.get("/interests")
async def interests(_: CurrentUser = Depends(get_current_user)) -> list[dict[str, str]]:
    return [{"key": k, "label": v} for k, v in planner.INTERESTS.items()]


@router.get("/suggestions")
async def suggestions(month: int | None = Query(None, ge=1, le=12),
                      interest: list[str] = Query(default_factory=list),
                      _: CurrentUser = Depends(get_current_user)) -> list[dict[str, Any]]:
    try:
        wanted = _check_interests(interest) or []
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return [{"name": s.name, "country_code": s.country_code, "latitude": s.latitude,
             "longitude": s.longitude, "timezone": s.timezone, "blurb": s.blurb,
             "reason": reason, "tags": list(s.tags)}
            for s, reason in planner.suggest(month, wanted)]


@router.get("/trips", response_model=list[TripSummary])
async def list_trips(current: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> list[TripSummary]:
    rows = (await db.scalars(select(Trip).where(Trip.owner_user_id == current.user.id)
                             .order_by(Trip.start_date))).all()
    now = utcnow()
    out = [TripSummary(**_summary_fields(t, travel.local_today(t, now))) for t in rows]
    # Upcoming and ongoing first (soonest first), then past trips (most recent first).
    return ([t for t in out if t.state != "past"]
            + sorted((t for t in out if t.state == "past"), key=lambda t: t.start_date,
                     reverse=True))


@router.post("/trips", response_model=TripDetail, status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(user_rate_limit("trip_create", 10, 3600))])
async def create_trip(body: TripIn, current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> TripDetail:
    count = await db.scalar(select(func.count()).select_from(Trip)
                            .where(Trip.owner_user_id == current.user.id))
    if (count or 0) >= MAX_TRIPS:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"You can keep up to {MAX_TRIPS} trips. Delete an old one first.")
    trip = Trip(owner_user_id=current.user.id,
                **body.model_dump(exclude={"country_code"}),
                country_code=body.country_code.upper() if body.country_code else None,
                alerts_sent=[], itinerary=[])
    if trip.end_date < travel.local_today(trip, utcnow()):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That trip has already ended")
    await travel.build_itinerary(trip, utcnow())
    db.add(trip)
    await db.commit()
    return await _detail(db, trip)


@router.get("/trips/{trip_id}", response_model=TripDetail)
async def get_trip(trip_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                   db: AsyncSession = Depends(get_db)) -> TripDetail:
    return await _detail(db, await _trip_or_404(db, current.user.id, trip_id))


@router.patch("/trips/{trip_id}", response_model=TripDetail)
async def update_trip(trip_id: uuid.UUID, body: TripUpdate,
                      current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> TripDetail:
    trip = await _trip_or_404(db, current.user.id, trip_id)
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    start = changes.get("start_date", trip.start_date)
    end = changes.get("end_date", trip.end_date)
    if end < start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "The trip can't end before it starts")
    if (end - start).days + 1 > MAX_TRIP_DAYS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"Trips can be up to {MAX_TRIP_DAYS} days")
    replan = any(k in changes for k in ("start_date", "end_date", "interests"))
    if "start_date" in changes and changes["start_date"] != trip.start_date:
        trip.alerts_sent = []  # new dates: reminders apply again
    for field, value in changes.items():
        setattr(trip, field, value)
    if replan:
        # Keep it quick and predictable on edits; "Plan again" asks the model.
        await travel.build_itinerary(trip, utcnow(), use_model=False)
    await db.commit()
    return await _detail(db, trip)


@router.delete("/trips/{trip_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_trip(trip_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> None:
    trip = await _trip_or_404(db, current.user.id, trip_id)
    await db.delete(trip)
    await db.commit()


@router.get("/trips/{trip_id}/forecast")
async def trip_forecast(trip_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    trip = await _trip_or_404(db, current.user.id, trip_id)
    return await travel.trip_forecast(trip, utcnow())


@router.post("/trips/{trip_id}/itinerary", response_model=TripDetail,
             dependencies=[Depends(user_rate_limit("itinerary", 10, 3600))])
async def replan(trip_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                 db: AsyncSession = Depends(get_db)) -> TripDetail:
    trip = await _trip_or_404(db, current.user.id, trip_id)
    await travel.build_itinerary(trip, utcnow())
    await db.commit()
    return await _detail(db, trip)


@router.post("/trips/{trip_id}/packing", response_model=ApprovalOut,
             status_code=status.HTTP_201_CREATED)
async def packing(trip_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                  db: AsyncSession = Depends(get_db)) -> ApprovalOut:
    trip = await _trip_or_404(db, current.user.id, trip_id)
    if trip.end_date < travel.local_today(trip, utcnow()):
        raise HTTPException(status.HTTP_409_CONFLICT, "This trip has already ended")
    approval = await travel.propose_packing(db, trip, utcnow())
    return ApprovalOut.model_validate(approval)
