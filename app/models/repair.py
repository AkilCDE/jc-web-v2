from __future__ import annotations

from datetime import datetime, date
from decimal import Decimal
from typing import Optional, List, Any, TYPE_CHECKING
from app.extensions import db
from app.models.base import BaseModel

if TYPE_CHECKING:
    from app.models.customer import Customer, Department
    from app.models.user import User


class Device(BaseModel, db.Model):
    __tablename__ = "device"

    id = db.Column(db.Integer, primary_key=True)
    ticket_number = db.Column(db.String(20), unique=True, nullable=False, index=True)  # JC-2026-001
    customer_id = db.Column(db.Integer, db.ForeignKey("customer.id"), nullable=False)
    department_id = db.Column(db.Integer, db.ForeignKey("department.id"), nullable=True)  # Department within customer

    device_type = db.Column(db.String(50), nullable=False)  # printer/laptop/system unit/monitor/other/or custom value
    brand = db.Column(db.String(100))
    model = db.Column(db.String(100))
    serial_number = db.Column(db.String(100))

    issue_description = db.Column(db.Text, nullable=False)
    symptoms = db.Column(db.Text)
    password = db.Column(db.String(100))
    
    # Intake form fields
    device_age = db.Column(db.String(100))  # e.g., "2 years", "1-3 years"
    accessories = db.Column(db.Text)  # What accessories came with the device

    status = db.Column(db.String(50), default="Received", index=True)
    priority = db.Column(db.String(20), default="Normal")
    received_date = db.Column(db.Date, default=date.today, index=True)
    estimated_completion = db.Column(db.Date)
    actual_completion = db.Column(db.Date)
    released_at = db.Column(db.DateTime, nullable=True)
    warranty_expiry = db.Column(db.Date)

    # Archive flag: completed repairs are moved to archive automatically
    is_archived = db.Column(db.Boolean, default=False, nullable=False)

    diagnostic_fee = db.Column(db.Numeric(10, 2), default=Decimal("0.00"))
    repair_cost = db.Column(db.Numeric(10, 2), default=Decimal("0.00"))
    parts_cost = db.Column(db.Numeric(10, 2), default=Decimal("0.00"))
    total_cost = db.Column(db.Numeric(10, 2), default=Decimal("0.00"))
    deposit_paid = db.Column(db.Numeric(10, 2), default=Decimal("0.00"))
    deposit_paid_at = db.Column(db.DateTime, nullable=True)
    balance_due = db.Column(db.Numeric(10, 2), default=Decimal("0.00"))
    payment_status = db.Column(db.String(20), default="Pending")  # Pending/Partial/Paid
    full_payment_at = db.Column(db.DateTime, nullable=True)  # When final payment received

    technician_notes = db.Column(db.Text)
    solution_applied = db.Column(db.Text)
    parts_used_text = db.Column(db.Text)  # legacy free-text (optional to keep)

    service_type = db.Column(db.String(50), default="Repair")
    pickup_method = db.Column(db.String(50), default="Walk-in")
    is_warranty_repair = db.Column(db.String(20), default="no")  # yes/no/unsure

    # New flags
    claimed_on_credit = db.Column(db.Boolean, default=False, nullable=False)  # true when device was released on credit (unpaid)
    charge_waived = db.Column(db.Boolean, default=False, nullable=False)  # true when no charge applies (e.g. Pulled out)

    # Printer-specific
    printer_type = db.Column(db.String(50))
    is_color = db.Column(db.Boolean, default=False)
    is_scanner = db.Column(db.Boolean, default=False)

    # Laptop-specific
    screen_size = db.Column(db.String(20))
    ram = db.Column(db.String(20))
    storage = db.Column(db.String(20))
    os_version = db.Column(db.String(50))

    # Desktop-specific
    cpu = db.Column(db.String(100))
    gpu = db.Column(db.String(100))
    motherboard = db.Column(db.String(100))
    power_supply = db.Column(db.String(50))

    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    technician_name_override = db.Column(db.String(100), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, index=True)

    def touch(self) -> None:
        """Update the modification timestamp so this repair sorts to the top."""
        self.updated_at = datetime.utcnow()

    # Relationships
    department = db.relationship("Department", back_populates="devices")
    created_by_user = db.relationship("User", foreign_keys=[created_by_user_id])
    # Parts used with cascade delete to orphaned repair parts
    parts_used_rows = db.relationship("RepairPartUsed", cascade="all, delete-orphan", lazy=True)
    # Repair payments with cascade delete
    repair_payments = db.relationship("RepairPayment", cascade="all, delete-orphan", lazy=True)


class Technician(BaseModel, db.Model):
    __tablename__ = "technician"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    specialty = db.Column(db.String(100))
    status = db.Column(db.String(20), default="Available")

    assigned_devices = db.relationship("DeviceAssignment", backref="technician", lazy=True)


class DeviceAssignment(BaseModel, db.Model):
    __tablename__ = "device_assignment"

    id = db.Column(db.Integer, primary_key=True)
    device_id = db.Column(db.Integer, db.ForeignKey("device.id"), nullable=False)
    technician_id = db.Column(db.Integer, db.ForeignKey("technician.id"), nullable=False)
    assigned_date = db.Column(db.DateTime, default=datetime.utcnow)
    completed_date = db.Column(db.DateTime)

    device = db.relationship("Device", backref="assignments")


class RepairPartUsed(BaseModel, db.Model):
    __tablename__ = "repair_part_used"

    id = db.Column(db.Integer, primary_key=True)
    device_id = db.Column(db.Integer, db.ForeignKey("device.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)

    qty = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Numeric(10, 2), default=Decimal("0.00"))
    line_total = db.Column(db.Numeric(10, 2), default=Decimal("0.00"))

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    product = db.relationship("Product")