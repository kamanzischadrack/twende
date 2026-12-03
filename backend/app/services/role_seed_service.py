from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.role import Role
from app.core.enums import RoleDevice


PLATFORM_ROLES = [
    (
        "SYSTEM_ADMINISTRATOR",
        "System Administrator",
        "Twende platform staff: approve companies and administer the platform",
        RoleDevice.LAPTOP
    ),
]

DEFAULT_ROLES = [
    (
        "OWNER",
        "Owner",
        "Run the company: users, branches, settings, revenue, profit and risks",
        RoleDevice.PHONE_LAPTOP
    ),
    (
        "RENTAL_MANAGER",
        "Rental Manager",
        "Manage bookings, contracts, approvals and branch operations",
        RoleDevice.LAPTOP
    ),
    (
        "RENTAL_OFFICER",
        "Rental Officer",
        "Register customers, book, hand over and receive vehicles",
        RoleDevice.PHONE_LAPTOP
    ),
    (
        "FLEET_MANAGER",
        "Fleet Manager",
        "Manage vehicles, maintenance and fleet availability",
        RoleDevice.LAPTOP
    ),
    (
        "FINANCE_OFFICER",
        "Finance Officer",
        "Manage invoices, payments, deposits and financial reports",
        RoleDevice.LAPTOP
    ),
    (
        "DRIVER",
        "Driver",
        "View assigned rentals and trips and report incidents",
        RoleDevice.PHONE
    ),
    (
        "CUSTOMER",
        "Customer",
        "Book vehicles, sign contracts, make payments and view documents",
        RoleDevice.PHONE
    ),
]


def seed_default_roles(db: Session, tenant_id: UUID, platform: bool = False):
    created_roles = []
    roles_to_seed = PLATFORM_ROLES if platform else DEFAULT_ROLES

    for code, name, description, primary_device in roles_to_seed:

        existing_role = db.scalar(
            select(Role).where(
                Role.tenant_id == tenant_id,
                Role.code == code
            )
        )

        if existing_role:
            continue

        role = Role(
            tenant_id=tenant_id,
            code=code,
            name=name,
            description=description,
            primary_device=primary_device
        )

        db.add(role)
        created_roles.append(role)

    return created_roles