import uuid
from datetime import datetime, timezone, date, timedelta, time
from sqlalchemy.orm import Session
from sqlalchemy import select, func

from app.models.vehicle import Vehicle
from app.models.vehicle_category import VehicleCategory
from app.models.contract import Contract, ContractLine
from app.models.booking import Booking
from app.models.invoice import Invoice
from app.models.deposit import Deposit
from app.models.work_order import WorkOrder
from app.models.damage import DamageRecord
from app.models.vehicle_document import VehicleDocument
from app.models.trip import Trip, TripCost
from app.models.insurance import InsurancePolicy
from app.models.approval import Approval
from app.models.tenant import Tenant
from app.core.enums import (
    VehicleStatus,
    ContractStatus,
    BookingStatus,
    InvoiceStatus,
    InvoiceType,
    DepositStatus,
    WorkOrderStatus,
    TripStatus,
    DamageLiability,
    ContractLineType,
    ApprovalDecision,
    DamageStatus,
)
from app.schemas.dashboard_reports import (
    FleetKPIs,
    BusinessKPIs,
    OperationsKPIs,
    DashboardSummaryResponse,
    VehicleProfitabilityRow,
    VehicleProfitabilityReport,
    AlertItem,
)


WINDOW_DAYS = 30
RENTING_STATUSES = [ContractStatus.ACTIVE, ContractStatus.AMENDED, ContractStatus.RETURNED, ContractStatus.CLOSED]


def _span_days(start: datetime, end: datetime, window_start: datetime | None, window_end: datetime | None) -> float:
    """Days of [start, end] that fall inside the window (whole span when no window)."""
    if window_start is not None:
        start = max(start, window_start)
    if window_end is not None:
        end = min(end, window_end)
    return max(0.0, (end - start).total_seconds() / 86400.0)


def _rented_days(contract: Contract, window_start, window_end, now: datetime) -> float:
    """Rented time of a contract: until actual return, or until now while still out."""
    end = contract.actual_return_datetime or now
    return _span_days(contract.start_datetime, end, window_start, window_end)


def _rental_contracts(db: Session, tenant_id: uuid.UUID) -> list[Contract]:
    """Contracts where the vehicle actually went out (handed over)."""
    return db.execute(
        select(Contract).where(Contract.tenant_id == tenant_id, Contract.status.in_(RENTING_STATUSES))
    ).scalars().all()


def _rental_charge_by_contract(db: Session, tenant_id: uuid.UUID) -> dict:
    """Pre-tax rental charges per contract (for the average daily rate)."""
    rows = db.execute(
        select(ContractLine.contract_id, func.sum(ContractLine.quantity * ContractLine.unit_price))
        .join(Contract, ContractLine.contract_id == Contract.id)
        .where(
            Contract.tenant_id == tenant_id,
            Contract.status.in_(RENTING_STATUSES),
            ContractLine.line_type == ContractLineType.RENTAL_CHARGE,
        )
        .group_by(ContractLine.contract_id)
    ).all()
    return {cid: float(total or 0) for cid, total in rows}


def get_dashboard_summary(db: Session, tenant_id: uuid.UUID) -> DashboardSummaryResponse:
    vehicles = db.execute(select(Vehicle).where(Vehicle.tenant_id == tenant_id)).scalars().all()
    total_v = len(vehicles)
    avail_v = sum(1 for v in vehicles if v.status == VehicleStatus.AVAILABLE)
    res_v = sum(1 for v in vehicles if v.status == VehicleStatus.RESERVED)
    rented_v = sum(1 for v in vehicles if v.status == VehicleStatus.RENTED)
    maint_v = sum(1 for v in vehicles if v.status == VehicleStatus.UNDER_MAINTENANCE)
    out_v = sum(1 for v in vehicles if v.status == VehicleStatus.OUT_OF_SERVICE)

    trips_on = db.execute(
        select(func.count(Trip.id)).where(
            Trip.tenant_id == tenant_id,
            Trip.status.in_([TripStatus.DISPATCHED, TripStatus.IN_TRANSIT]),
        )
    ).scalar() or 0

    fleet_kpi = FleetKPIs(
        total_vehicles=total_v,
        available=avail_v,
        reserved=res_v,
        rented=rented_v,
        under_maintenance=maint_v,
        out_of_service=out_v,
        trucks_on_trip=trips_on,
    )

    invoices = db.execute(
        select(Invoice).where(
            Invoice.tenant_id == tenant_id,
            Invoice.status != InvoiceStatus.VOID,
        )
    ).scalars().all()

    total_rev = sum(float(i.paid_amount) for i in invoices)
    total_out = sum(float(i.balance_due) for i in invoices)

    held_deposits = db.execute(
        select(func.sum(Deposit.held_amount)).where(
            Deposit.tenant_id == tenant_id,
            Deposit.status == DepositStatus.HELD,
        )
    ).scalar() or 0.0

    maint_cost = db.execute(
        select(func.sum(WorkOrder.total_cost)).where(WorkOrder.tenant_id == tenant_id)
    ).scalar() or 0.0

    today = date.today()
    now = datetime.now(timezone.utc)

    # Last 30 days, from recorded rentals (SRS 8.3 definitions).
    window_start = now - timedelta(days=WINDOW_DAYS)
    fleet_size = sum(1 for v in vehicles if v.status != VehicleStatus.SOLD_ARCHIVED)
    contracts = _rental_contracts(db, tenant_id)
    rented_days = sum(_rented_days(c, window_start, now, now) for c in contracts)
    available_days = fleet_size * WINDOW_DAYS
    utilization_pct = (rented_days / available_days * 100.0) if available_days else 0.0

    rental_charges = _rental_charge_by_contract(db, tenant_id)
    all_rental_days = sum(_rented_days(c, None, None, now) for c in contracts)
    average_daily_rate = (sum(rental_charges.values()) / all_rental_days) if all_rental_days else 0.0

    window_revenue = sum(
        float(i.grand_total) for i in invoices
        if i.invoice_type == InvoiceType.INVOICE and i.issue_date >= window_start.date()
    )
    rev_pav = (window_revenue / available_days) if available_days else 0.0

    unrecovered_damage = db.execute(
        select(func.sum(DamageRecord.actual_repair_cost)).where(
            DamageRecord.tenant_id == tenant_id,
            DamageRecord.liability != DamageLiability.CUSTOMER,
        )
    ).scalar() or 0.0
    contrib_margin = total_rev - float(maint_cost) - float(unrecovered_damage)

    biz_kpi = BusinessKPIs(
        total_revenue=round(total_rev, 2),
        total_outstanding=round(total_out, 2),
        deposits_held=round(float(held_deposits), 2),
        total_rental_days=int(round(rented_days)),
        utilization_rate_pct=round(utilization_pct, 1),
        average_daily_rate=round(average_daily_rate, 2),
        rev_pav=round(rev_pav, 2),
        vehicle_contribution_margin=round(contrib_margin, 2),
    )

    active_cnt = db.execute(
        select(func.count(Contract.id)).where(
            Contract.tenant_id == tenant_id,
            Contract.status == ContractStatus.ACTIVE,
        )
    ).scalar() or 0

    overdue_cnt = db.execute(
        select(func.count(Contract.id)).where(
            Contract.tenant_id == tenant_id,
            Contract.status == ContractStatus.ACTIVE,
            Contract.expected_return_datetime < now,
        )
    ).scalar() or 0

    day_start = datetime.combine(today, time.min, tzinfo=timezone.utc)
    day_end = datetime.combine(today, time.max, tzinfo=timezone.utc)

    pickups_today = db.execute(
        select(func.count(Booking.id)).where(
            Booking.tenant_id == tenant_id,
            Booking.status.in_([BookingStatus.DRAFT, BookingStatus.CONFIRMED]),
            Booking.start_datetime >= day_start,
            Booking.start_datetime <= day_end,
        )
    ).scalar() or 0

    returns_today = db.execute(
        select(func.count(Contract.id)).where(
            Contract.tenant_id == tenant_id,
            Contract.status == ContractStatus.ACTIVE,
            Contract.expected_return_datetime >= day_start,
            Contract.expected_return_datetime <= day_end,
        )
    ).scalar() or 0

    open_work_orders = db.execute(
        select(func.count(WorkOrder.id)).where(
            WorkOrder.tenant_id == tenant_id,
            WorkOrder.status.in_([WorkOrderStatus.DRAFT, WorkOrderStatus.SCHEDULED, WorkOrderStatus.IN_PROGRESS]),
        )
    ).scalar() or 0

    doc_exp = db.execute(
        select(func.count(VehicleDocument.id)).where(
            VehicleDocument.tenant_id == tenant_id,
            VehicleDocument.expiry_date <= today + timedelta(days=30),
        )
    ).scalar() or 0

    ops_kpi = OperationsKPIs(
        active_rentals=active_cnt,
        overdue_rentals=overdue_cnt,
        pickups_today=pickups_today,
        returns_today=returns_today,
        maintenance_due=open_work_orders,
        expiring_documents=doc_exp,
    )

    return DashboardSummaryResponse(
        fleet=fleet_kpi,
        business=biz_kpi,
        operations=ops_kpi,
    )


def get_vehicle_profitability_report(
    db: Session,
    tenant_id: uuid.UUID,
    start_date: date,
    end_date: date,
) -> VehicleProfitabilityReport:
    vehicles = db.execute(
        select(Vehicle, VehicleCategory)
        .join(VehicleCategory, Vehicle.category_id == VehicleCategory.id)
        .where(Vehicle.tenant_id == tenant_id)
    ).all()

    rows = []
    total_contrib = 0.0

    days_in_period = max(1, (end_date - start_date).days + 1)
    period_start = datetime.combine(start_date, time.min, tzinfo=timezone.utc)
    period_end = datetime.combine(end_date, time.max, tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    contracts = _rental_contracts(db, tenant_id)
    trips = db.execute(
        select(Trip).where(Trip.tenant_id == tenant_id, Trip.status != TripStatus.CANCELLED)
    ).scalars().all()

    for vehicle, category in vehicles:
        # Revenue net of VAT, from rentals that started in the period, plus truck trips.
        revenue = db.execute(
            select(func.sum(ContractLine.quantity * ContractLine.unit_price))
            .join(Contract, ContractLine.contract_id == Contract.id)
            .where(
                Contract.vehicle_id == vehicle.id,
                Contract.tenant_id == tenant_id,
                Contract.status != ContractStatus.CANCELLED,
                Contract.start_datetime >= period_start,
                Contract.start_datetime <= period_end,
            )
        ).scalar() or 0.0
        vehicle_trips = [
            t for t in trips if t.truck_id == vehicle.id and period_start <= t.planned_start <= period_end
        ]
        revenue = float(revenue) + sum(float(t.revenue) for t in vehicle_trips)

        maint = db.execute(
            select(func.sum(WorkOrder.total_cost)).where(
                WorkOrder.vehicle_id == vehicle.id,
                WorkOrder.tenant_id == tenant_id,
                WorkOrder.status != WorkOrderStatus.CANCELLED,
                WorkOrder.start_date >= start_date,
                WorkOrder.start_date <= end_date,
            )
        ).scalar() or 0.0

        # Repairs the company paid for and did not recover from a customer.
        damage = db.execute(
            select(func.sum(DamageRecord.actual_repair_cost)).where(
                DamageRecord.vehicle_id == vehicle.id,
                DamageRecord.tenant_id == tenant_id,
                DamageRecord.liability != DamageLiability.CUSTOMER,
                DamageRecord.discovery_date >= start_date,
                DamageRecord.discovery_date <= end_date,
            )
        ).scalar() or 0.0

        # Fuel and other trip costs borne by the company.
        trip_ids = [t.id for t in vehicle_trips]
        fuel_val = 0.0
        if trip_ids:
            fuel_val = float(
                db.execute(select(func.sum(TripCost.amount)).where(TripCost.trip_id.in_(trip_ids))).scalar() or 0.0
            )

        # Insurance premium spread over each policy's period.
        ins_val = 0.0
        for policy in db.execute(
            select(InsurancePolicy).where(
                InsurancePolicy.tenant_id == tenant_id,
                InsurancePolicy.vehicle_id == vehicle.id,
                InsurancePolicy.start_date <= end_date,
                InsurancePolicy.expiry_date >= start_date,
            )
        ).scalars():
            policy_days = max(1, (policy.expiry_date - policy.start_date).days + 1)
            overlap = (min(policy.expiry_date, end_date) - max(policy.start_date, start_date)).days + 1
            ins_val += float(policy.premium_amount) * max(0, overlap) / policy_days

        # Straight-line depreciation from purchase cost and yearly rate.
        deprec_val = 0.0
        if vehicle.purchase_cost and vehicle.annual_depreciation_rate:
            deprec_val = float(vehicle.purchase_cost) * float(vehicle.annual_depreciation_rate) / 100.0 * days_in_period / 365.0

        rev_val = float(revenue)
        maint_val = float(maint)
        dmg_val = float(damage)

        contrib = rev_val - maint_val - dmg_val - fuel_val - ins_val - deprec_val
        total_contrib += contrib

        rented = sum(_rented_days(c, period_start, period_end, now) for c in contracts if c.vehicle_id == vehicle.id)
        rented += sum(
            _span_days(t.actual_start or t.planned_start, t.actual_end or t.planned_end, period_start, period_end)
            for t in vehicle_trips
        )
        util_pct = min(100.0, rented / days_in_period * 100.0)
        rev_pav = rev_val / days_in_period

        rows.append(VehicleProfitabilityRow(
            vehicle_id=vehicle.id,
            plate_number=vehicle.plate_number,
            make=vehicle.make,
            model=vehicle.model,
            category_name=category.name,
            rental_revenue=round(rev_val, 2),
            discounts=0.0,
            maintenance_cost=round(maint_val, 2),
            fuel_cost=round(fuel_val, 2),
            insurance_cost=round(ins_val, 2),
            depreciation=round(deprec_val, 2),
            unrecovered_damage_cost=round(dmg_val, 2),
            vehicle_contribution=round(contrib, 2),
            utilization_pct=round(util_pct, 1),
            rev_pav=round(rev_pav, 2),
        ))

    return VehicleProfitabilityReport(
        period_start=start_date,
        period_end=end_date,
        total_contribution=round(total_contrib, 2),
        vehicles=rows,
    )


SEVERITY_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _day_start(d: date) -> datetime:
    return datetime.combine(d, time.min, tzinfo=timezone.utc)


def _when(days: int) -> str:
    if days == 0:
        return "today"
    if days > 0:
        return "tomorrow" if days == 1 else f"in {days} days"
    return "yesterday" if days == -1 else f"{-days} days ago"


def get_system_alerts(db: Session, tenant_id: uuid.UUID) -> list[AlertItem]:
    """Things a person must act on now (SRS 13.4), most severe and most recent first."""
    alerts: list[AlertItem] = []
    now = datetime.now(timezone.utc)
    today = date.today()
    tenant = db.get(Tenant, tenant_id)
    currency = getattr(tenant, "currency", None) or "RWF"

    plates = dict(
        db.execute(select(Vehicle.id, Vehicle.plate_number).where(Vehicle.tenant_id == tenant_id)).all()
    )

    # Rentals past their return time, and returns due later today.
    active = db.execute(
        select(Contract).where(Contract.tenant_id == tenant_id, Contract.status == ContractStatus.ACTIVE)
    ).scalars().all()
    end_of_day = _day_start(today + timedelta(days=1))
    for c in active:
        due = _as_utc(c.expected_return_datetime)
        if due is None:
            continue
        plate = plates.get(c.vehicle_id)
        if due < now:
            hours = int((now - due).total_seconds() // 3600)
            late = f"{hours // 24} d {hours % 24} h" if hours >= 24 else f"{max(hours, 1)} h"
            alerts.append(AlertItem(
                alert_type="RENTAL_OVERDUE", severity="HIGH", title="Rental overdue",
                message=f"{plate or c.contract_number} is {late} late · {c.contract_number}",
                reference_id=c.id, target_role="RENTAL_MANAGER",
                vehicle_id=c.vehicle_id, vehicle_plate=plate, occurred_at=due,
            ))
        elif due < end_of_day:
            alerts.append(AlertItem(
                alert_type="RETURN_DUE_TODAY", severity="LOW", title="Return due today",
                message=f"{plate or c.contract_number} due back at {due.strftime('%H:%M')} · {c.contract_number}",
                reference_id=c.id, target_role="RENTAL_OFFICER",
                vehicle_id=c.vehicle_id, vehicle_plate=plate, occurred_at=due,
            ))

    # Vehicle documents expired or expiring within 14 days.
    docs = db.execute(
        select(VehicleDocument).where(
            VehicleDocument.tenant_id == tenant_id,
            VehicleDocument.expiry_date.is_not(None),
            VehicleDocument.expiry_date <= today + timedelta(days=14),
        )
    ).scalars().all()
    for d in docs:
        plate = plates.get(d.vehicle_id)
        kind = d.document_type.value.replace("_", " ").capitalize()
        expired = d.expiry_date < today
        alerts.append(AlertItem(
            alert_type="DOCUMENT_EXPIRED" if expired else "DOCUMENT_EXPIRING",
            severity="HIGH" if expired else "MEDIUM",
            title=f"{kind} expired" if expired else f"{kind} expiring",
            message=f"{plate or 'Vehicle'} · expire{'d' if expired else 's'} {_when((d.expiry_date - today).days)}",
            reference_id=d.id, target_role="FLEET_MANAGER",
            vehicle_id=d.vehicle_id, vehicle_plate=plate, occurred_at=_day_start(d.expiry_date),
        ))

    # Insurance policies expired or expiring within 14 days.
    policies = db.execute(
        select(InsurancePolicy).where(
            InsurancePolicy.tenant_id == tenant_id,
            InsurancePolicy.expiry_date <= today + timedelta(days=14),
        )
    ).scalars().all()
    for pol in policies:
        plate = plates.get(pol.vehicle_id)
        expired = pol.expiry_date < today
        alerts.append(AlertItem(
            alert_type="INSURANCE_EXPIRED" if expired else "INSURANCE_EXPIRING",
            severity="HIGH" if expired else "MEDIUM",
            title="Insurance expired" if expired else "Insurance expiring",
            message=f"{plate or 'Vehicle'} · {pol.insurer_name} · {_when((pol.expiry_date - today).days)}",
            reference_id=pol.id, target_role="FLEET_MANAGER",
            vehicle_id=pol.vehicle_id, vehicle_plate=plate, occurred_at=_day_start(pol.expiry_date),
        ))

    # Invoices past their due date with money still owed.
    invoices = db.execute(
        select(Invoice).where(
            Invoice.tenant_id == tenant_id,
            Invoice.status == InvoiceStatus.ISSUED,
            Invoice.balance_due > 0,
            Invoice.due_date.is_not(None),
            Invoice.due_date < today,
        )
    ).scalars().all()
    for inv in invoices:
        alerts.append(AlertItem(
            alert_type="PAYMENT_OUTSTANDING", severity="HIGH", title="Invoice past due",
            message=f"{inv.invoice_number} · {currency} {float(inv.balance_due):,.0f} unpaid · due {_when((inv.due_date - today).days)}",
            reference_id=inv.id, target_role="FINANCE", occurred_at=_day_start(inv.due_date),
        ))

    # Approval requests waiting for a decision: one grouped alert.
    count, oldest = db.execute(
        select(func.count(), func.min(Approval.created_at)).where(
            Approval.tenant_id == tenant_id, Approval.decision == ApprovalDecision.PENDING
        )
    ).one()
    if count:
        alerts.append(AlertItem(
            alert_type="APPROVAL_PENDING", severity="MEDIUM",
            title="Approval waiting" if count == 1 else f"{count} approvals waiting",
            message="Discounts, refunds or waivers need a decision",
            target_role="RENTAL_MANAGER", occurred_at=_as_utc(oldest), count=count,
        ))

    # Newly reported damage not yet assessed.
    damages = db.execute(
        select(DamageRecord).where(
            DamageRecord.tenant_id == tenant_id, DamageRecord.status == DamageStatus.REPORTED
        )
    ).scalars().all()
    for dmg in damages:
        plate = plates.get(dmg.vehicle_id)
        alerts.append(AlertItem(
            alert_type="DAMAGE_REPORTED", severity="MEDIUM", title="Damage to assess",
            message=f"{plate or 'Vehicle'} · {dmg.location_on_vehicle} · {dmg.severity.value.lower()}",
            reference_id=dmg.id, target_role="FLEET_MANAGER",
            vehicle_id=dmg.vehicle_id, vehicle_plate=plate, occurred_at=_day_start(dmg.discovery_date),
        ))

    epoch = datetime.min.replace(tzinfo=timezone.utc)
    alerts.sort(key=lambda a: (SEVERITY_ORDER.get(a.severity, 9), -(a.occurred_at or epoch).timestamp()))
    return alerts
