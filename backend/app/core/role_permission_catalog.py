"""Default roles, their permissions and the workspace each role opens.

These are *defaults* seeded into every tenant; a company can later change
which permissions its roles hold (role.manage). Authorization always checks
permissions, never role names, except where noted.

Bump ACCESS_CONTROL_VERSION whenever the defaults change: at startup every
tenant below that version receives the missing default links (additive only,
nothing a company removed on purpose is touched between versions).
"""
from app.core.permission_catalog import PERMISSION_CATALOG

# 2: Finance and Rental Officer views aligned with the SRS 10.1 matrix.
ACCESS_CONTROL_VERSION = 3

ALL_PERMISSIONS = [key for key, *_ in PERMISSION_CATALOG]

PLATFORM_ROLE = "SYSTEM_ADMINISTRATOR"

# Roles that exist only in the platform tenant.
PLATFORM_ROLE_PERMISSIONS = {
    PLATFORM_ROLE: [
        "platform.manage",
        "tenant.view",
        "tenant.manage",
        "user.view",
        "user.create",
        "user.update",
        "user.delete",
        "role.manage",
        "audit.view",
    ],
}

_STAFF_COMMON = ["alert.view", "rate.view"]

# Roles seeded into every rental company tenant.
ROLE_PERMISSION_CATALOG = {
    # The company's top authority: everything inside its own tenant.
    "OWNER": [
        k for k in ALL_PERMISSIONS
        if not k.startswith("platform.") and not k.endswith("_own")
    ],

    "RENTAL_MANAGER": _STAFF_COMMON + [
        "branch.view",
        "branch.access_all",
        "customer.view",
        "customer.create",
        "customer.update",
        "customer.view_sensitive",
        "customer.risk_manage",
        "vehicle.view",
        "booking.view",
        "booking.create",
        "booking.update",
        "booking.approve",
        "booking.cancel",
        "contract.view",
        "contract.create",
        "contract.update",
        "contract.approve",
        "invoice.view",
        "payment.view",
        "payment.create",
        "deposit.view",
        "deposit.manage",
        "driver.view",
        "driver.manage",
        "trip.view",
        "trip.create",
        "trip.update",
        "maintenance.view",
        "damage.view",
        "damage.create",
        "damage.update",
        "incident.report",
        "approval.view",
        "approval.decide",
        "refund.approve",
        "report.view",
    ],

    # Branch-limited: no branch.access_all.
    "RENTAL_OFFICER": _STAFF_COMMON + [
        "branch.view",
        "customer.view",
        "customer.create",
        "customer.update",
        "customer.view_sensitive",
        "vehicle.view",
        "booking.view",
        "booking.create",
        "booking.update",
        "contract.view",
        "contract.create",
        "contract.update",
        "invoice.view",
        "payment.view",
        "payment.create",
        "deposit.view",
        "trip.view",
        "driver.view",  # SRS 10.1: Rental Officer views drivers and trips
        "maintenance.view",
        "damage.view",
        "damage.create",
        "incident.report",
        "report.view",
    ],

    "FLEET_MANAGER": _STAFF_COMMON + [
        "branch.view",
        "branch.access_all",
        "vehicle.view",
        "vehicle.create",
        "vehicle.update",
        "vehicle.delete",
        "vehicle.status_override",
        "maintenance.view",
        "maintenance.create",
        "maintenance.update",
        "driver.view",
        "driver.manage",
        "trip.view",
        "trip.create",
        "trip.update",
        "trip.complete",
        "booking.view",
        "contract.view",
        "damage.view",
        "damage.create",
        "damage.update",
        "incident.report",
        "approval.view",
        "rate.manage",
        "report.view",
        "report.export",
    ],

    "FINANCE_OFFICER": _STAFF_COMMON + [
        "branch.view",
        "branch.access_all",
        # SRS 10.1: Finance views fleet, availability, maintenance and trips (costs live there).
        "vehicle.view",
        "maintenance.view",
        "trip.view",
        "driver.view",
        "customer.view",
        "booking.view",
        "contract.view",
        "invoice.view",
        "invoice.create",
        "invoice.update",
        "payment.view",
        "payment.create",
        "payment.refund",
        "deposit.view",
        "deposit.manage",
        "damage.view",
        "approval.view",
        "approval.decide",
        "refund.approve",
        "report.view",
        "report.export",
    ],

    # Own assigned trips only.
    "DRIVER": [
        "trip.view_own",
        "trip.update_own",
        "incident.report",
    ],

    # Own bookings, contracts, invoices and payments only.
    "CUSTOMER": [
        "rate.view",
        "branch.view",
        "booking.view_own",
        "booking.create_own",
        "contract.view_own",
        "invoice.view_own",
        "payment.view_own",
        "payment.create_own",
    ],
}

# Workspace (Flutter home) per role, in priority order: the first workspace a
# multi-role user holds is their default.
ROLE_WORKSPACES = [
    ("SYSTEM_ADMINISTRATOR", "platform", "Platform"),
    ("OWNER", "management", "Management"),
    ("RENTAL_MANAGER", "rental_operations", "Rental operations"),
    ("RENTAL_OFFICER", "rental_workspace", "Rental desk"),
    ("FLEET_MANAGER", "fleet", "Fleet"),
    ("FINANCE_OFFICER", "finance", "Finance"),
    ("DRIVER", "driver", "Driver"),
    ("CUSTOMER", "customer_portal", "Customer portal"),
]
