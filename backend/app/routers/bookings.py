import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from sqlalchemy import select

from app.core.database import get_db
from app.dependencies.auth import AuthContext, get_auth_context, get_current_user
from app.dependencies.branch_access import ensure_branch_access, scope_to_branches
from app.dependencies.ownership import customer_scope, ensure_own
from app.core.enums import RiskStatus
from app.core.policies import policy
from app.models.customer import Customer
from app.models.user import User
from app.models.booking import Booking
from app.schemas.booking import (
    BookingCreate,
    BookingQuoteRequest,
    BookingQuoteResponse,
    BookingResponse,
    BookingCancelRequest,
)
from app.services.booking_service import (
    calculate_quote,
    create_booking,
    cancel_booking,
)

from app.dependencies.permissions import require_permission, require_any_permission

router = APIRouter(prefix="/bookings", tags=["bookings"])


@router.post("/quote", response_model=BookingQuoteResponse, dependencies=[Depends(require_any_permission("booking.create", "booking.create_own"))])
def get_quote(
    req: BookingQuoteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return calculate_quote(
        db=db,
        tenant_id=current_user.tenant_id,
        category_id=req.category_id,
        start_datetime=req.start_datetime,
        end_datetime=req.end_datetime,
        vehicle_id=req.vehicle_id,
        rate_plan_id=req.rate_plan_id,
        extras=req.extras,
    )


@router.post("", response_model=BookingResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_any_permission("booking.create", "booking.create_own"))])
def make_booking(
    req: BookingCreate,
    current_user: User = Depends(get_current_user),
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
):
    # BR-05: return after pickup, and no bookings that start in the past
    # (15 minutes of slack for a walk-in being typed in).
    if req.end_datetime <= req.start_datetime:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Return must be after pickup.")
    start = req.start_datetime if req.start_datetime.tzinfo else req.start_datetime.replace(tzinfo=timezone.utc)
    if start < datetime.now(timezone.utc) - timedelta(minutes=15):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Bookings cannot start in the past.")

    own = customer_scope(db, ctx, "booking.create")
    if own is not None:
        # Customers can only book for themselves.
        req.customer_id = own
    else:
        ensure_branch_access(ctx, req.pickup_branch_id)

    can_approve = bool({"booking.approve", "approval.decide"} & ctx.permissions)
    # BR-11: Watch customers need a manager's approval.
    customer = db.get(Customer, req.customer_id)
    if customer and customer.tenant_id == current_user.tenant_id and customer.risk_status == RiskStatus.WATCH and not can_approve:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This customer is on the watch list: a manager must approve the booking.",
        )
    # BR-08 / RAT-07: discounts above the company limit need an approver.
    if req.discount_amount and not can_approve:
        quote = calculate_quote(
            db=db, tenant_id=current_user.tenant_id, category_id=req.category_id,
            start_datetime=req.start_datetime, end_datetime=req.end_datetime, vehicle_id=req.vehicle_id,
            rate_plan_id=req.rate_plan_id, extras=req.extras,
        )
        pct = float(policy(db, current_user.tenant_id, "discount_approval_pct"))
        limit = (quote.rental_charge + quote.extras_total) * pct / 100.0
        if req.discount_amount > limit + 0.005:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Discounts above {pct:g}% ({limit:,.0f}) need a manager's approval.",
            )
    return create_booking(
        db=db,
        tenant_id=current_user.tenant_id,
        data=req,
        created_by=current_user.id,
    )


@router.get("", response_model=list[BookingResponse], dependencies=[Depends(require_any_permission("booking.view", "booking.view_own"))])
def list_all_bookings(
    customer_id: uuid.UUID | None = None,
    current_user: User = Depends(get_current_user),
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
):
    query = select(Booking).where(Booking.tenant_id == current_user.tenant_id)
    own = customer_scope(db, ctx, "booking.view")
    if own is not None:
        customer_id = own
    else:
        query = scope_to_branches(query, Booking.pickup_branch_id, ctx)
    if customer_id:
        query = query.where(Booking.customer_id == customer_id)
    query = query.order_by(Booking.created_at.desc())
    return list(db.execute(query).scalars().all())


@router.get("/{booking_id}", response_model=BookingResponse, dependencies=[Depends(require_any_permission("booking.view", "booking.view_own"))])
def get_single_booking(
    booking_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
):
    booking = db.execute(
        select(Booking).where(
            Booking.id == booking_id,
            Booking.tenant_id == current_user.tenant_id,
        )
    ).scalar_one_or_none()

    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")

    own = customer_scope(db, ctx, "booking.view")
    ensure_own(booking.customer_id, own)
    if own is None:
        ensure_branch_access(ctx, booking.pickup_branch_id)
    return booking


@router.post("/{booking_id}/cancel", response_model=BookingResponse, dependencies=[Depends(require_permission("booking.cancel"))])
def cancel_single_booking(
    booking_id: uuid.UUID,
    req: BookingCancelRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return cancel_booking(
        db=db,
        tenant_id=current_user.tenant_id,
        booking_id=booking_id,
        cancel_req=req,
        user_id=current_user.id,
    )

