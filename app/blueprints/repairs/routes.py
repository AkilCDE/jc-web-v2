from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from flask import render_template, request, redirect, url_for, flash, Response, jsonify
import json
from flask_login import login_required, current_user
from sqlalchemy import case, or_

from app.extensions import db
from app.models.customer import Customer
from app.models.inventory import Product
from app.models.repair import Device, RepairPartUsed, Technician, DeviceAssignment
from app.models.repair_payment import RepairPayment
from app.services.authz import roles_required
from app.services.codes import generate_customer_code, generate_ticket_number
from app.services.financials import safe_decimal, recompute_repair_financials
from app.services.stock import stock_out, StockError
from app.services.guards import require_tech_can_view_details

from . import repairs_bp


def _ph_today() -> date:
    """Return today's date in Philippines timezone (UTC+8)."""
    return datetime.now(timezone(timedelta(hours=8))).date()


def _sync_release_timestamps(device: Device) -> None:
    """Update completion and release timestamps from the repair's status."""
    if device.status == "Completed":
        device.actual_completion = _ph_today()
        device.released_at = datetime.utcnow()
    elif device.status == "Pulled out":
        device.actual_completion = None
        device.released_at = datetime.utcnow()
    else:
        device.actual_completion = None
        device.released_at = None


def _serialize_repair_parts(device: Device) -> list[dict[str, object]]:
    """Return serialized parts (name, qty, unit price, line total) for Financial Summary updates."""
    return [
        {
            "id": row.id,
            "product_name": row.product.name if row.product else "Unknown Part",
            "qty": row.qty,
            "unit_price": str(row.unit_price),
            "line_total": str(row.line_total),
        }
        for row in device.parts_used_rows
    ]


@repairs_bp.route("/")
@login_required
@roles_required("ADMIN", "TECH")
def repairs():
    """List and search repairs with multi-field search support"""
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "")
    technician_id = request.args.get("technician_id", "").strip()
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")
    page = request.args.get("page", 1, type=int)

    archived = request.args.get("archived", "")
    technicians = Technician.query.order_by(Technician.name.asc()).all()

    def _run_repairs_query():
        # Default behavior: show only active (non-archived) repairs unless user requests otherwise
        if archived == '1':
            query = Device.query.filter(Device.is_archived == True)
        elif status:
            # honor explicit status filter (Completed will show completed/archived items)
            query = Device.query.filter(Device.status == status)
        else:
            query = Device.query.filter(Device.is_archived == False)

        # Multi-field search: ticket number, customer name, device model, brand, device type, issue description
        if q:
            pattern = f"%{q}%"
            query = query.outerjoin(Customer).filter(
                or_(
                    Device.ticket_number.ilike(pattern),
                    Customer.name.ilike(pattern),
                    Customer.business_name.ilike(pattern),
                    Device.model.ilike(pattern),
                    Device.brand.ilike(pattern),
                    Device.device_type.ilike(pattern),
                    Device.issue_description.ilike(pattern),
                    Device.serial_number.ilike(pattern)
                )
            )

        # Apply technician filter / sort
        sort_by_technician = False
        if technician_id == "az":
            sort_by_technician = True
        elif technician_id == "unassigned":
            query = query.filter(~Device.assignments.any())
        elif technician_id:
            try:
                tid = int(technician_id)
                query = query.filter(Device.assignments.any(DeviceAssignment.technician_id == tid))
            except (ValueError, TypeError):
                pass

        # Apply date range filters
        if date_from:
            try:
                df = datetime.fromisoformat(date_from).date()
                query = query.filter(Device.received_date >= df)
            except (ValueError, TypeError):
                pass  # Silently ignore invalid dates

        if date_to:
            try:
                dt = datetime.fromisoformat(date_to).date()
                query = query.filter(Device.received_date <= dt)
            except (ValueError, TypeError):
                pass  # Silently ignore invalid dates

        # Eager load relationships to prevent N+1 queries
        from sqlalchemy.orm import joinedload
        query = query.options(
            joinedload(Device.owner),  # type: ignore[arg-type]
            joinedload(Device.parts_used_rows).joinedload(RepairPartUsed.product)  # type: ignore[arg-type]
        )

        # Paginate results (alphabetical by technician when requested, otherwise most recently updated first)
        if sort_by_technician:
            tech_name_subq = (
                db.session.query(db.func.min(Technician.name))
                .join(DeviceAssignment, DeviceAssignment.technician_id == Technician.id)
                .filter(DeviceAssignment.device_id == Device.id)
                .correlate(Device)
                .scalar_subquery()
            )
            return query.order_by(
                case((tech_name_subq.is_(None), 1), else_=0),
                db.func.lower(tech_name_subq).asc(),
                db.func.coalesce(Device.updated_at, Device.created_at).desc(),
                Device.id.desc()
            ).paginate(page=page, per_page=50, error_out=False)

        return query.order_by(
            db.func.coalesce(Device.updated_at, Device.created_at).desc(),
            Device.id.desc()
        ).paginate(page=page, per_page=50, error_out=False)

    try:
        devices_pagination = _run_repairs_query()
    except Exception as e:
        import logging
        from sqlalchemy.exc import OperationalError
        db.session.rollback()
        if isinstance(e, OperationalError):
            try:
                from app import ensure_device_columns
                ensure_device_columns()
                devices_pagination = _run_repairs_query()
            except Exception as retry_err:
                logging.exception(f"Error in repairs search after schema recovery: {retry_err}")
                db.session.rollback()
                devices_pagination = []
        else:
            logging.exception(f"Error in repairs search: {e}")
            devices_pagination = []

    return render_template(
        "repairs/repairs.html",
        devices=devices_pagination,
        q=q,
        status=status,
        technician_id=technician_id,
        technicians=technicians,
        date_from=date_from,
        date_to=date_to,
    )


@repairs_bp.route('/search/api', methods=['GET'])
@login_required
@roles_required('ADMIN', 'TECH')
def repairs_search_api():
    """Autocomplete/search API for repairs"""
    q = request.args.get('q', '').strip()
    limit = request.args.get('limit', 10, type=int)

    if not q or len(q) < 2:
        return Response(json.dumps([]), mimetype='application/json')

    archived = request.args.get('archived', '') == '1'

    base = Device.query.join(Customer, Device.customer_id == Customer.id)
    # exclude archived repairs from autocomplete/search by default
    if not archived:
        base = base.filter(Device.is_archived == False)

    results = (
        base
        .filter(
            (Device.ticket_number.ilike(f"%{q}%")) |
            (Customer.name.ilike(f"%{q}%")) |
            (Customer.business_name.ilike(f"%{q}%"))
        )
        .order_by(
            db.func.coalesce(Device.updated_at, Device.created_at).desc(),
            Device.id.desc()
        )
        .limit(limit)
        .all()
    )

    payload = [
        {
            'id': d.id,
            'ticket': d.ticket_number,
            'customer': d.owner.name if d.owner else None,
            'device': f"{d.brand or ''} {d.model or ''}".strip()
        }
        for d in results
    ]
    return Response(json.dumps(payload), mimetype='application/json')


@repairs_bp.route("/technicians", methods=["GET"])
@login_required
@roles_required("ADMIN", "TECH")
def get_technicians():
    """Get all available technicians as JSON"""
    technicians = Technician.query.filter_by(status="Available").order_by(Technician.name).all()
    return jsonify([
        {"id": t.id, "name": t.name, "specialty": t.specialty}
        for t in technicians
    ])


@repairs_bp.route("/technicians/add", methods=["POST"])
@login_required
@roles_required("ADMIN")
def add_technician():
    """Add a new technician (doesn't require an account)"""
    data = request.get_json() or request.form
    name = (data.get('name') or '').strip()
    specialty = (data.get('specialty') or '').strip() or None
    
    if not name:
        return jsonify({"success": False, "message": "Technician name is required."}), 400
    
    # Check if technician already exists
    existing = Technician.query.filter_by(name=name).first()
    if existing:
        return jsonify({"success": True, "technician": {"id": existing.id, "name": existing.name, "specialty": existing.specialty}})
    
    tech = Technician(name=name, specialty=specialty, status="Available")
    db.session.add(tech)
    db.session.commit()
    
    return jsonify({
        "success": True,
        "technician": {"id": tech.id, "name": tech.name, "specialty": tech.specialty}
    })


@repairs_bp.route("/<int:device_id>/assign-technician", methods=["POST"])
@login_required
@roles_required("ADMIN")
def assign_technician(device_id: int):
    """Assign a technician to a device"""
    device = Device.query.get_or_404(device_id)
    
    data = request.get_json() or request.form
    technician_id = data.get('technician_id')
    
    if not technician_id:
        return jsonify({"success": False, "message": "Technician is required."}), 400
    
    technician = Technician.query.get_or_404(int(technician_id))
    
    # Remove any previous assignments
    DeviceAssignment.query.filter_by(device_id=device_id, completed_date=None).delete()
    
    # Create new assignment
    assignment = DeviceAssignment(device_id=device_id, technician_id=technician.id)
    db.session.add(assignment)
    device.touch()
    db.session.commit()
    
    return jsonify({
        "success": True,
        "message": f"Technician {technician.name} assigned to {device.ticket_number}.",
        "technician": {"id": technician.id, "name": technician.name}
    })


@repairs_bp.route("/<int:device_id>/assigned-technician", methods=["GET"])
@login_required
def get_assigned_technician(device_id: int):
    """Get the currently assigned technician for a device"""
    device = Device.query.get_or_404(device_id)
    assignment = DeviceAssignment.query.filter_by(device_id=device_id, completed_date=None).first()
    
    if assignment:
        return jsonify({
            "id": assignment.technician.id,
            "name": assignment.technician.name,
            "specialty": assignment.technician.specialty
        })
    
    return jsonify(None)


@repairs_bp.route("/<int:device_id>/remove-technician-assignment", methods=["POST"])
@login_required
@roles_required("ADMIN")
def remove_technician_assignment(device_id: int):
    """Remove the technician assignment from a device"""
    device = Device.query.get_or_404(device_id)
    
    # Remove the active assignment
    assignment = DeviceAssignment.query.filter_by(device_id=device_id, completed_date=None).first()
    if assignment:
        db.session.delete(assignment)
        device.touch()
        db.session.commit()
        return jsonify({
            "success": True,
            "message": f"Technician assignment removed from {device.ticket_number}."
        })
    
    return jsonify({
        "success": False,
        "message": "No technician assignment found."
    }), 404


@repairs_bp.route("/technicians/<int:technician_id>/deactivate", methods=["POST"])
@login_required
@roles_required("ADMIN")
def deactivate_technician(technician_id: int):
    """Deactivate a technician (e.g., when they resign)"""
    technician = Technician.query.get_or_404(technician_id)
    
    # Deactivate the technician
    technician.status = "Inactive"
    db.session.commit()
    
    return jsonify({
        "success": True,
        "message": f"Technician {technician.name} has been deactivated."
    })


@repairs_bp.route("/technicians/<int:technician_id>/activate", methods=["POST"])
@login_required
@roles_required("ADMIN")
def activate_technician(technician_id: int):
    """Reactivate a deactivated technician"""
    technician = Technician.query.get_or_404(technician_id)
    
    # Activate the technician
    technician.status = "Available"
    db.session.commit()
    
    return jsonify({
        "success": True,
        "message": f"Technician {technician.name} has been reactivated."
    })


@repairs_bp.route("/add", methods=["GET", "POST"])
@login_required
@roles_required("ADMIN", "TECH")
def add_repair():
    customers = Customer.query.order_by(Customer.name).all()
    technicians = Technician.query.filter_by(status="Available").order_by(Technician.name).all()
    
    form_data = request.form if request.method == "POST" else None
    if request.method == "POST":
        # Get customer selection mode
        customer_mode = request.form.get("customer_mode", "existing")
        customer = None
        
        if customer_mode == "existing":
            # Use existing customer
            customer_id = request.form.get("existing_customer_id")
            if not customer_id:
                flash("Please select a customer.", "danger")
                return render_template("repairs/add_repairs.html", customers=customers, technicians=technicians, preselected_customer=None, form_data=form_data)
            customer = Customer.query.get_or_404(int(customer_id))
        else:
            # Create or update customer
            customer_type = request.form.get("customer_type", "Individual").strip()
            skip_phone = request.form.get("skip_phone", "no") == "yes"
            phone = (request.form.get("customer_phone") or "").strip()
            
            # Get name based on customer type
            if customer_type == "Individual":
                customer_name = (request.form.get("customer_name") or "").strip()
                business_name = None
            else:
                # For Business/Government, use company_name
                customer_name = (request.form.get("company_name") or request.form.get("customer_name") or "").strip()
                business_name = (request.form.get("company_name") or "").strip() or None
            
            # Validate phone if provided
            if phone:
                # Check if phone is 11 digits
                if not phone.isdigit() or len(phone) != 11:
                    flash("Phone number must be exactly 11 digits.", "danger")
                    return render_template("repairs/add_repairs.html", customers=customers, technicians=technicians, preselected_customer=None, form_data=form_data)
            elif not skip_phone:
                flash("Please provide a phone number or check 'Skip phone number entry'.", "danger")
                return render_template("repairs/add_repairs.html", customers=customers, technicians=technicians, preselected_customer=None, form_data=form_data)
            else:
                # Generate a temporary phone placeholder when skipped
                import uuid
                phone = f"SKIP{uuid.uuid4().hex[:7].upper()}"[:11]
            
            customer = Customer.query.filter_by(phone=phone).first()
            
            if customer:
                # Update existing customer if requested
                update_customer = request.form.get("update_customer_details", "no") == "yes"
                if update_customer:
                    if customer_type == "Individual":
                        customer.name = (request.form.get("customer_name") or "").strip() or customer.name
                    else:
                        customer.name = customer_name
                        customer.business_name = business_name
                    customer.email = (request.form.get("customer_email") or "").strip() or customer.email
                    customer.address = (request.form.get("customer_address") or "").strip() or customer.address
                    customer.customer_type = customer_type
            else:
                # Create new customer
                customer = Customer(
                    customer_code=generate_customer_code(),
                    name=customer_name or "Unknown",
                    email=(request.form.get("customer_email") or "").strip() or None,
                    phone=phone,
                    address=(request.form.get("customer_address") or "").strip() or None,
                    business_name=business_name,
                    customer_type=customer_type,
                    created_by_user_id=current_user.id,
                )
                db.session.add(customer)

                # Defensive flush: if customer_code uniqueness fails (rare/race), regenerate and retry a few times
                from sqlalchemy.exc import IntegrityError
                for _attempt in range(3):
                    try:
                        db.session.flush()
                        break
                    except IntegrityError as ie:
                        db.session.rollback()
                        err_text = str(ie.orig) if getattr(ie, 'orig', None) else str(ie)
                        if 'customer.customer_code' in err_text or 'UNIQUE constraint failed: customer.customer_code' in err_text:
                            # regenerate a fresh customer_code and try again
                            customer.customer_code = generate_customer_code()
                            db.session.add(customer)
                            continue
                        # not a customer_code conflict -> re-raise
                        raise
                else:
                    # exhausted retries
                    flash('Could not create customer due to a code conflict. Please try again.', 'danger')
                    return redirect(url_for('repairs.add_repair'))

        # Handle department selection for Business/Government customers
        department_id = None
        if customer.customer_type != "Individual":
            # Check if this is a newly created customer from the form and we need to create department
            if customer_mode == "new":
                # Check for department details from new customer form
                dept_name = (request.form.get("department_name_new") or "").strip()
                if dept_name:
                    from app.models.customer import Department
                    department = Department(
                        customer_id=customer.id,
                        name=dept_name,
                        contact_person=(request.form.get("department_contact_new") or "").strip() or None,
                        phone=(request.form.get("department_phone_new") or "").strip() or None,
                        email=(request.form.get("department_email_new") or "").strip() or None,
                        is_active=True
                    )
                    db.session.add(department)
                    db.session.flush()
                    department_id = department.id
            
            # Handle department selection for existing customers or secondary department selection
            department_choice = request.form.get("department_id", "").strip()
            
            if department_choice == "__new__":
                # Create new department
                from app.models.customer import Department
                dept_name = (request.form.get("new_department_name") or "").strip()
                dept_contact = (request.form.get("new_department_contact") or "").strip()
                
                if not dept_name:
                    flash("Department name is required when creating a new department.", "danger")
                    return render_template("repairs/add_repairs.html", customers=customers, technicians=technicians, preselected_customer=None, form_data=form_data)
                
                department = Department(
                    customer_id=customer.id,
                    name=dept_name,
                    contact_person=dept_contact or None,
                    is_active=True
                )
                db.session.add(department)
                db.session.flush()
                department_id = department.id
            elif department_choice and department_choice != "__new__":
                # Use existing department
                try:
                    department_id = int(department_choice)
                except (ValueError, TypeError):
                    pass

        device_type = request.form.get("device_type")
        if not device_type:
            flash("Device type is required.", "danger")
            return render_template("repairs/add_repairs.html", customers=customers, technicians=technicians, preselected_customer=None, form_data=form_data)

        # Handle multiple service types (comma-separated)
        service_types = request.form.getlist("service_type")
        service_type_str = ", ".join(service_types) if service_types else "Hardware Repair"
        
        # Duplicate detection: if serial number provided, check active tickets for same customer
        serial_number = (request.form.get("serial_number") or "").strip() or None
        if serial_number:
            existing_dev = Device.query.filter(Device.serial_number == serial_number, Device.customer_id == customer.id).filter(Device.status != 'Completed').first()
            if existing_dev:
                flash("A repair ticket for this serial number already exists and is not completed.", "danger")
                return render_template("repairs/add_repairs.html", customers=customers, technicians=technicians, preselected_customer=None, form_data=form_data)

        # Also check recent similar tickets (same customer, same device_type and issue) in last 7 days
        issue_desc = (request.form.get("issue_description") or "").strip()
        if not serial_number and issue_desc:
            recent = datetime.utcnow() - timedelta(days=7)
            similar = Device.query.filter(Device.customer_id == customer.id, Device.device_type == request.form.get("device_type"), Device.issue_description == issue_desc, Device.created_at >= recent).first()
            if similar:
                flash("A similar repair ticket was created recently for this customer.", "warning")
                return render_template("repairs/add_repairs.html", customers=customers, technicians=technicians, preselected_customer=None, form_data=form_data)


        # capture original deposit input to detect overpayment attempts
        orig_deposit = safe_decimal(request.form.get("deposit_paid"), "0.00")

        d = Device(
            ticket_number=generate_ticket_number(),
            customer_id=customer.id,
            department_id=department_id,
            device_type=device_type,
            brand=(request.form.get("brand") or "").strip() or None,
            model=(request.form.get("model") or "").strip() or None,
            serial_number=(request.form.get("serial_number") or "").strip() or None,
            issue_description=(request.form.get("issue_description") or "").strip(),
            symptoms=(request.form.get("symptoms") or "").strip() or None,
            device_age=(request.form.get("device_age") or "").strip() or None,
            accessories=(request.form.get("accessories") or "").strip() or None,
            service_type=service_type_str,
            is_warranty_repair=request.form.get("is_warranty_repair", "no"),

            status=request.form.get("status", "Received"),
            priority=request.form.get("priority", "Normal"),
            diagnostic_fee=safe_decimal(request.form.get("diagnostic_fee"), "0.00"),
            repair_cost=safe_decimal(request.form.get("repair_cost"), "0.00"),
            deposit_paid=orig_deposit,
            parts_cost=Decimal("0.00"),
            created_by_user_id=current_user.id,
            technician_name_override=(request.form.get("technician_name_override") or "").strip() or None,
        )

        # Record deposit timestamp when creating ticket with an initial deposit
        if orig_deposit and orig_deposit > 0:
            d.deposit_paid_at = datetime.now()

        # If created already with a 'no-charge' status treat as waived
        if d.status in ('Pulled out', 'Beyond repair'):
            d.charge_waived = True
            d.diagnostic_fee = Decimal('0.00')
            d.repair_cost = Decimal('0.00')
            d.parts_cost = Decimal('0.00')
            d.deposit_paid = Decimal('0.00')

        if d.status in ("Completed", "Pulled out"):
            d.is_archived = True
            _sync_release_timestamps(d)

        recompute_repair_financials(d)
        db.session.add(d)
        db.session.commit()

        # Assign technician if provided
        technician_id = request.form.get("technician_id")
        if technician_id:
            try:
                assignment = DeviceAssignment(device_id=d.id, technician_id=int(technician_id))
                db.session.add(assignment)
                db.session.commit()
            except (ValueError, Exception):
                pass  # Silently ignore if technician assignment fails

        # If original deposit exceeded total cost it will have been capped
        if orig_deposit > d.deposit_paid:
            flash(f"Deposit amount exceeded the total cost and was capped to ₱{d.deposit_paid}", "warning")
        else:
            flash(f"Repair ticket created: {d.ticket_number}", "success")
        # Redirect to print ticket with option to add receipt
        return redirect(url_for("repairs.print_ticket", device_id=d.id))

    # Check for preselected customer from query parameter
    preselected_customer = None
    preselected_customer_id = request.args.get("customer_id", type=int)
    if preselected_customer_id:
        preselected_customer = Customer.query.get(preselected_customer_id)

    return render_template("repairs/add_repairs.html", customers=customers, technicians=technicians, preselected_customer=preselected_customer, form_data=form_data)


@repairs_bp.route("/<int:device_id>")
@login_required
@roles_required("ADMIN", "TECH")
@require_tech_can_view_details
def repair_detail(device_id: int):
    device = Device.query.get_or_404(device_id)
    days_in_shop = (date.today() - device.received_date).days if device.received_date else 0
    products = Product.query.filter_by(is_active=True, is_service=False).order_by(Product.name).all()
    technicians = Technician.query.filter_by(status="Available").order_by(Technician.name).all()
    back_url = request.args.get('back_url', None)
    return render_template("repairs/repair_detail.html", device=device, days_in_shop=days_in_shop, products=products, technicians=technicians, back_url=back_url)


@repairs_bp.route("/<int:device_id>/status", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def update_status(device_id: int):
    device = Device.query.get_or_404(device_id)
    old_status = device.status
    was_archived = bool(device.is_archived)
    was_waived = bool(device.charge_waived)
    new_status = request.form.get("status", device.status)

    # Store original costs to detect if they changed
    old_diagnostic_fee = safe_decimal(str(device.diagnostic_fee or "0.00"), "0.00")
    old_repair_cost = safe_decimal(str(device.repair_cost or "0.00"), "0.00")

    device.status = new_status
    device.technician_notes = request.form.get("technician_notes", device.technician_notes)
    device.solution_applied = request.form.get("solution_applied", device.solution_applied)

    reverted_to_active = False
    terminal_statuses = ("Completed", "Pulled out", "Beyond repair")

    # If device was pulled out (or marked beyond repair) it becomes free of charge
    if new_status in ("Pulled out", "Beyond repair"):
        device.charge_waived = True
        # clear monetary fields
        device.diagnostic_fee = Decimal('0.00')
        device.repair_cost = Decimal('0.00')
        device.parts_cost = Decimal('0.00')
        device.deposit_paid = Decimal('0.00')
    else:
        # Moving away from Pulled out / Beyond repair clears waived charges
        if was_waived:
            device.charge_waived = False

        # If reverting a Completed/archived/waived repair back to an active status,
        # unlock it completely so device details, costs, and parts can be edited again.
        if (old_status in terminal_statuses or was_archived) and new_status not in terminal_statuses:
            device.is_archived = False
            device.claimed_on_credit = False
            device.actual_completion = None
            device.released_at = None
            if device.payment_status == "Paid" or was_waived:
                device.payment_status = "Pending"
                device.deposit_paid = Decimal("0.00")
                device.deposit_paid_at = None
                device.full_payment_at = None
                RepairPayment.query.filter_by(device_id=device.id).delete(synchronize_session=False)
                reverted_to_active = True

    # Automatically archive Completed repairs and also archive when device is Pulled out;
    # unarchive if status changes away from Completed or Pulled out
    device.is_archived = (device.status in ("Completed", "Pulled out"))
    _sync_release_timestamps(device)

    # Optional: update labor/diagnostic costs (unless charge_waived)
    if not device.charge_waived:
        device.diagnostic_fee = safe_decimal(request.form.get("diagnostic_fee"), str(device.diagnostic_fee or "0.00"))
        device.repair_cost = safe_decimal(request.form.get("repair_cost"), str(device.repair_cost or "0.00"))
        # Recalculate parts_cost from existing part rows if previously waived
        if was_waived and device.parts_used_rows:
            device.parts_cost = sum((row.line_total for row in device.parts_used_rows), start=Decimal("0.00"))

    # Recompute financials if waived, reverted from terminal/waived state, or costs changed
    costs_changed = (device.diagnostic_fee != old_diagnostic_fee or device.repair_cost != old_repair_cost)
    if new_status in ("Pulled out", "Beyond repair") or costs_changed or was_waived or reverted_to_active:
        recompute_repair_financials(device)

    device.touch()
    db.session.commit()

    if reverted_to_active:
        flash("Repair reverted to active editable state — you can now edit details and add or modify parts.", "success")
    else:
        flash("Repair updated.", "success")
    return redirect(url_for("repairs.repair_detail", device_id=device.id))


@repairs_bp.route("/<int:device_id>/claim-credit", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def claim_on_credit(device_id: int):
    """Mark device as claimed (released) on credit — no payment recorded yet, visible in sales unpaid."""
    device = Device.query.get_or_404(device_id)

    if device.payment_status == 'Paid':
        flash('This repair is already paid — cannot claim on credit.', 'warning')
        return redirect(url_for('repairs.repair_detail', device_id=device.id))

    device.claimed_on_credit = True
    # Mark as collected so it can be released to customer
    device.status = 'Completed'
    device.is_archived = True
    _sync_release_timestamps(device)

    device.touch()
    db.session.commit()
    flash('Device released on credit. It will appear in the unpaid sales list.', 'success')
    return redirect(url_for('repairs.repair_detail', device_id=device.id))


@repairs_bp.route("/<int:device_id>/update-details", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def update_device_details(device_id: int):
    """Update editable device details (brand/model/serial/issue/etc.).
    Editing is blocked for Paid or archived repairs; revert to enable edits.
    """
    device = Device.query.get_or_404(device_id)

    if device.payment_status == 'Paid' or device.is_archived:
        flash('Cannot edit device details for a processed/paid or archived repair. Revert to enable edits.', 'danger')
        return redirect(url_for('repairs.repair_detail', device_id=device.id))

    device_type = (request.form.get('device_type') or '').strip()
    if not device_type:
        flash('Device type is required.', 'danger')
        return redirect(url_for('repairs.repair_detail', device_id=device.id))

    device.device_type = device_type
    device.brand = (request.form.get('brand') or '').strip() or None
    device.model = (request.form.get('model') or '').strip() or None
    device.serial_number = (request.form.get('serial_number') or '').strip() or None
    device.issue_description = (request.form.get('issue_description') or '').strip() or device.issue_description
    device.device_age = (request.form.get('device_age') or '').strip() or device.device_age
    device.accessories = (request.form.get('accessories') or '').strip() or device.accessories

    # Optional department update (supports selecting existing or creating a new department for this customer)
    new_dept_name = (request.form.get('new_department_name') or '').strip()
    if new_dept_name:
        from app.models.customer import Department
        existing_dept = (
            Department.query.filter(
                Department.customer_id == device.customer_id,
                db.func.lower(Department.name) == new_dept_name.lower(),
            ).first()
        )
        if existing_dept:
            existing_dept.is_active = True
            device.department_id = existing_dept.id
        else:
            new_dept = Department(
                customer_id=device.customer_id,
                name=new_dept_name,
                is_active=True,
            )
            db.session.add(new_dept)
            db.session.flush()
            device.department_id = new_dept.id
    elif 'department_id' in request.form:
        raw_dept_id = (request.form.get('department_id') or '').strip()
        if not raw_dept_id:
            device.department_id = None
        else:
            from app.models.customer import Department
            try:
                dept_id_int = int(raw_dept_id)
            except (TypeError, ValueError):
                flash('Invalid department selected.', 'danger')
                return redirect(url_for('repairs.repair_detail', device_id=device.id))
            dept = Department.query.filter_by(id=dept_id_int, customer_id=device.customer_id).first()
            if not dept:
                flash('Selected department does not belong to this customer.', 'danger')
                return redirect(url_for('repairs.repair_detail', device_id=device.id))
            device.department_id = dept.id

    device.touch()
    db.session.commit()
    flash('Device details updated.', 'success')
    return redirect(url_for('repairs.repair_detail', device_id=device.id))


@repairs_bp.route("/<int:device_id>/update-deposit", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def update_deposit(device_id: int):
    """Update/add deposit for a repair"""
    device = Device.query.get_or_404(device_id)

    if device.payment_status == 'Paid' or device.is_archived:
        flash('Cannot edit deposit for a processed/paid or archived repair.', 'danger')
        return redirect(url_for('repairs.repair_detail', device_id=device.id))

    deposit_amount = safe_decimal(request.form.get('deposit_amount'), '0.00')

    if deposit_amount < 0:
        flash('Deposit amount cannot be negative.', 'danger')
        return redirect(url_for('repairs.repair_detail', device_id=device.id))

    device.deposit_paid = deposit_amount
    
    # Record deposit timestamp if deposit is being added
    if deposit_amount > 0:
        device.deposit_paid_at = datetime.now()

    recompute_repair_financials(device)
    device.touch()
    db.session.commit()

    flash(f'Deposit updated to ₱{deposit_amount}.', 'success')
    return redirect(url_for('repairs.repair_detail', device_id=device.id))


@repairs_bp.route("/<int:device_id>/technician-name", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def update_technician_name(device_id: int):
    """AJAX endpoint to set/clear the `technician_name_override` for a device.
    Accepts form-encoded or JSON payload: { technician_name: "Name" }
    """
    device = Device.query.get_or_404(device_id)

    # Accept either form POST or JSON
    name_raw = None
    if request.form.get('technician_name') is not None:
        name_raw = request.form.get('technician_name')
    elif request.json and request.json.get('technician_name') is not None:
        name_raw = request.json.get('technician_name')

    name = (name_raw or "").strip() or None
    device.technician_name_override = name
    device.touch()
    db.session.commit()

    return jsonify({
        'success': True,
        'technician_name': device.technician_name_override or '',
        'message': 'Technician name updated.'
    })


@repairs_bp.route("/<int:device_id>/parts/add", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def add_part_used(device_id: int):
    device = Device.query.get_or_404(device_id)
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json

    def _error_response(message: str, status_code: int = 400):
        if is_ajax:
            return jsonify({"success": False, "message": message}), status_code
        flash(message, "danger")
        return redirect(url_for("repairs.repair_detail", device_id=device.id))

    # Disallow adding parts to a processed/paid repair. Revert to enable edits.
    if device.payment_status == 'Paid' or device.is_archived:
        return _error_response('Cannot add parts to a processed/paid repair. Revert the repair to allow edits.')

    product_id_str = request.form.get("product_id")
    if not product_id_str:
        return _error_response("Product ID is required.")
    product_id = int(product_id_str)
    qty = int(request.form.get("qty") or 0)
    if qty <= 0:
        return _error_response("Quantity must be greater than 0.")

    product = Product.query.get_or_404(product_id)

    unit_price = safe_decimal(product.sell_price, "0.00")
    line_total = unit_price * Decimal(qty)

    # Deduct stock first (strict)
    try:
        stock_out(product, qty, reference_type="REPAIR", reference_id=device.id, notes=f"Ticket {device.ticket_number}")
    except StockError as e:
        db.session.rollback()
        return _error_response(str(e))

    # Create the RepairPartUsed row and flush so relationships/ids are available
    new_part = RepairPartUsed(
        device_id=device.id,
        product_id=product.id,
        qty=qty,
        unit_price=unit_price,
        line_total=line_total,
    )
    db.session.add(new_part)
    # ensure the new row is visible in `device.parts_used_rows` before recalculation
    db.session.flush()

    # Recalculate device parts_cost from all rows (defensive — avoids double-counting)
    parts_total = sum((row.line_total for row in device.parts_used_rows), start=Decimal("0.00"))
    device.parts_cost = parts_total

    recompute_repair_financials(device)

    device.touch()
    db.session.commit()

    # Return JSON for AJAX requests, redirect for form submits
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
        return jsonify({
            "success": True,
            "message": "Part added successfully",
            "parts_cost": str(device.parts_cost),
            "total_cost": str(device.total_cost),
            "balance_due": str(device.balance_due),
            "deposit_paid": str(device.deposit_paid),
            "payment_status": device.payment_status,
            "part": {
                "id": new_part.id if new_part else None,
                "product_name": new_part.product.name if new_part and new_part.product else product.name,
                "qty": new_part.qty if new_part else qty,
                "unit_price": str(new_part.unit_price) if new_part else str(unit_price),
                "line_total": str(new_part.line_total) if new_part else str(line_total)
            },
            "parts": _serialize_repair_parts(device)
        })
    else:
        flash("Part added and stock deducted.", "success")
        return redirect(url_for("repairs.repair_detail", device_id=device.id))


@repairs_bp.route("/<int:device_id>/print", methods=["GET"])
@login_required
@roles_required("ADMIN", "TECH")
def print_ticket(device_id: int):
    """Print repair ticket"""
    device = Device.query.get_or_404(device_id)
    return render_template("repairs/print_ticket.html", device=device, now=datetime.now())


@repairs_bp.route("/<int:device_id>/payment", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def add_payment(device_id: int):
    """Record payment for a repair - creates RepairPayment record for financial tracking"""
    device = Device.query.get_or_404(device_id)
    
    amount = safe_decimal(request.form.get("amount"), "0.00")
    payment_method = request.form.get("payment_method", "Unknown")
    apply_as_deposit = request.form.get('apply_as_deposit', 'no') == 'yes'
    
    if amount <= 0:
        flash("Payment amount must be greater than 0.", "danger")
        return redirect(url_for("repairs.repair_detail", device_id=device.id))

    current_deposit = safe_decimal(device.deposit_paid, "0.00")
    remaining = safe_decimal(device.total_cost, "0.00") - current_deposit

    if remaining <= 0:
        flash("This repair is already fully paid. No additional payment accepted.", "warning")
        return redirect(url_for("repairs.repair_detail", device_id=device.id))

    if apply_as_deposit:
        # Accept only up to remaining; cap any overpayment
        accepted = amount if amount <= remaining else remaining
        device.deposit_paid = current_deposit + accepted
        # record deposit timestamp for reporting (use utcnow for consistency with sales payments)
        device.deposit_paid_at = datetime.utcnow()
        recompute_repair_financials(device)

        # If this clears the balance and the device was previously released on credit, clear the claim
        if device.claimed_on_credit and device.payment_status == 'Paid':
            device.claimed_on_credit = False

        # Create RepairPayment record for financial tracking
        try:
            repair_payment = RepairPayment(
                device_id=device.id,
                amount=accepted,
                method=payment_method or "Unknown",
                paid_at=datetime.utcnow(),
                recorded_by_user_id=getattr(current_user, "id", None)
            )
            db.session.add(repair_payment)
        except Exception as e:
            import logging
            logging.error(f"Error creating RepairPayment record: {str(e)}")
            # Continue — payment to Device is still recorded even if RepairPayment fails

        device.touch()
        db.session.commit()

        if accepted < amount:
            flash(f"Payment exceeded remaining amount. Accepted ₱{accepted} and capped to total. Excess ₱{(amount - accepted)} not recorded.", "warning")
        else:
            flash(f"Payment of ₱{accepted} recorded via {payment_method}", "success")

        return redirect(url_for("repairs.repair_detail", device_id=device.id))
    else:
        # Treat payment as settlement: require amount to be >= remaining to settle
        if amount < remaining:
            flash(f"Amount is not enough to settle the repair (remaining ₱{remaining}). Please provide sufficient amount or apply as deposit.", "danger")
            return redirect(url_for("repairs.repair_detail", device_id=device.id))

        # Mark as paid without changing deposit_paid
        device.balance_due = Decimal('0.00')
        device.payment_status = 'Paid'
        device.full_payment_at = datetime.utcnow()  # Track when full payment received

        # Clear claimed_on_credit when the outstanding credit is settled
        if device.claimed_on_credit:
            device.claimed_on_credit = False

        # Create RepairPayment record for financial tracking
        try:
            repair_payment = RepairPayment(
                device_id=device.id,
                amount=amount,
                method=payment_method or "Unknown",
                paid_at=datetime.utcnow(),
                recorded_by_user_id=getattr(current_user, "id", None)
            )
            db.session.add(repair_payment)
        except Exception as e:
            import logging
            logging.error(f"Error creating RepairPayment record: {str(e)}")
            # Continue — payment to Device is still recorded even if RepairPayment fails

        device.touch()
        db.session.commit()

        flash(f"Repair settled (marked as Paid) via {payment_method}. Deposit not modified.", "success")
        return redirect(url_for("repairs.repair_detail", device_id=device.id))


@repairs_bp.route("/<int:device_id>/receipt", methods=["GET"])
@login_required
@roles_required("ADMIN", "TECH")
def print_receipt(device_id: int):
    """Print payment receipt for a repair"""
    device = Device.query.get_or_404(device_id)
    # Get redirect_to parameter (defaults to repair_detail)
    redirect_to = request.args.get('redirect_to', 'repairs.repair_detail')
    
    return render_template("repairs/receipt.html", device=device, now=datetime.now(), redirect_to=redirect_to)


@repairs_bp.route("/<int:device_id>/parts/<int:part_id>/update-qty", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def update_part_qty(device_id: int, part_id: int):
    """Update quantity of a part used in repair"""
    device = Device.query.get_or_404(device_id)
    part = RepairPartUsed.query.get_or_404(part_id)
    
    if part.device_id != device_id:
        return jsonify({"success": False, "message": "Part does not belong to this device"}), 400

    # Disallow edits on processed/paid repairs unless reverted
    if device.payment_status == 'Paid' or device.is_archived:
        return jsonify({"success": False, "message": "Cannot edit parts on a processed/paid repair. Revert to edit."}), 400
    
    try:
        new_qty = int(request.form.get("qty") or 0)
    except Exception:
        return jsonify({"success": False, "message": "Invalid quantity"}), 400
    
    if new_qty <= 0:
        return jsonify({"success": False, "message": "Quantity must be greater than 0"}), 400
    
    old_qty = part.qty
    qty_diff = new_qty - old_qty
    
    # Adjust stock if quantity changed
    if qty_diff != 0:
        try:
            if qty_diff > 0:  # Need more stock
                stock_out(part.product, qty_diff, reference_type="REPAIR", reference_id=device.id, notes=f"Qty adjustment for {part.product.name}")
            else:  # Return stock
                from app.services.stock import stock_in as stock_in_func
                stock_in_func(part.product, abs(qty_diff), notes=f"Qty adjustment return for {part.product.name}")
        except StockError as e:
            db.session.rollback()
            return jsonify({"success": False, "message": str(e)}), 400
    
    # Update part quantity and line total
    part.qty = new_qty
    part.line_total = part.unit_price * Decimal(new_qty)
    
    # Recalculate device parts cost
    parts_total = sum((row.line_total for row in device.parts_used_rows), start=Decimal("0.00"))
    device.parts_cost = parts_total
    
    recompute_repair_financials(device)
    
    device.touch()
    db.session.commit()
    
    return jsonify({
        "success": True,
        "line_total": str(part.line_total),
        "parts_cost": str(device.parts_cost),
        "total_cost": str(device.total_cost),
        "balance_due": str(device.balance_due),
        "deposit_paid": str(device.deposit_paid),
        "payment_status": device.payment_status,
        "parts": _serialize_repair_parts(device)
    })


@repairs_bp.route("/<int:device_id>/parts/<int:part_id>/update-price", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def update_part_price(device_id: int, part_id: int):
    """Update unit price of a part used in repair (AJAX)"""
    device = Device.query.get_or_404(device_id)
    part = RepairPartUsed.query.get_or_404(part_id)

    if part.device_id != device_id:
        return jsonify({"success": False, "message": "Part does not belong to this device"}), 400

    # Disallow edits on processed/paid repairs unless reverted
    if device.payment_status == 'Paid' or device.is_archived:
        return jsonify({"success": False, "message": "Cannot edit parts on a processed/paid repair. Revert to edit."}), 400

    # Accept price from form or JSON
    price_raw = request.form.get("price") if request.form.get("price") is not None else (request.json.get("price") if request.json else None)
    try:
        new_price = safe_decimal(price_raw, str(part.unit_price))
    except Exception:
        return jsonify({"success": False, "message": "Invalid price"}), 400

    if new_price < Decimal("0.00"):
        return jsonify({"success": False, "message": "Price must be non-negative"}), 400

    part.unit_price = new_price
    part.line_total = (part.unit_price * Decimal(part.qty))

    # Recalculate device parts cost
    parts_total = sum((row.line_total for row in device.parts_used_rows), start=Decimal("0.00"))
    device.parts_cost = parts_total

    recompute_repair_financials(device)
    device.touch()
    db.session.commit()

    return jsonify({
        "success": True,
        "line_total": str(part.line_total),
        "parts_cost": str(device.parts_cost),
        "total_cost": str(device.total_cost),
        "balance_due": str(device.balance_due),
        "deposit_paid": str(device.deposit_paid),
        "payment_status": device.payment_status,
        "parts": _serialize_repair_parts(device)
    })


@repairs_bp.route("/<int:device_id>/delete", methods=["POST"])
@login_required
@roles_required("ADMIN")
def delete_repair(device_id: int):
    """Delete a repair ticket (ADMIN only). Restores stock for used parts."""
    from app.models.repair import DeviceAssignment
    device = Device.query.get_or_404(device_id)

    try:
        # Restore stock for parts used
        from app.services.stock import stock_in
        for part in list(device.parts_used_rows):
            try:
                stock_in(part.product, part.qty, notes=f"Restore stock - deleted repair {device.ticket_number}")
            except Exception:
                # if stock_in fails, continue to attempt deletion but log/rollback if necessary
                pass

        # Delete device assignments first (they have NOT NULL constraint on device_id)
        DeviceAssignment.query.filter_by(device_id=device_id).delete()
        
        # Now delete the device (parts_used_rows will cascade delete via relationship config)
        db.session.delete(device)
        db.session.commit()
        flash(f"Repair {device.ticket_number} deleted.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error deleting repair: {str(e)}", "danger")

    return redirect(url_for("repairs.repairs"))


@repairs_bp.route("/<int:device_id>/parts/<int:part_id>/delete", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def delete_part(device_id: int, part_id: int):
    """Remove a part from a repair (restores stock). Disabled for processed/paid repairs unless reverted."""
    device = Device.query.get_or_404(device_id)
    part = RepairPartUsed.query.get_or_404(part_id)

    if part.device_id != device.id:
        return jsonify({"success": False, "message": "Part does not belong to this device"}), 400

    # Disallow deletion on processed/paid repairs
    if device.payment_status == 'Paid' or device.is_archived:
        return jsonify({"success": False, "message": "Cannot remove parts from a processed/paid repair. Revert to edit."}), 400

    try:
        from app.services.stock import stock_in
        stock_in(part.product, part.qty, notes=f"Restore stock - removed part from {device.ticket_number}")
    except Exception:
        # ignore stock restore failures but continue
        pass

    db.session.delete(part)

    # Recalculate device parts cost
    parts_total = sum((row.line_total for row in device.parts_used_rows), start=Decimal("0.00"))
    device.parts_cost = parts_total

    recompute_repair_financials(device)
    device.touch()
    db.session.commit()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
        return jsonify({
            "success": True,
            "message": "Part removed",
            "parts_cost": str(device.parts_cost),
            "total_cost": str(device.total_cost),
            "balance_due": str(device.balance_due),
            "deposit_paid": str(device.deposit_paid),
            "payment_status": device.payment_status,
            "parts": _serialize_repair_parts(device)
        })

    flash('Part removed and stock restored (if applicable).', 'success')
    return redirect(url_for('repairs.repair_detail', device_id=device.id))


@repairs_bp.route("/<int:device_id>/revert", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def revert_repair(device_id: int):
    """Revert a processed/paid/completed/archived repair back to an editable active state."""
    device = Device.query.get_or_404(device_id)

    terminal_statuses = ("Completed", "Pulled out", "Beyond repair")
    if (
        device.payment_status != 'Paid'
        and not device.is_archived
        and not device.charge_waived
        and not device.claimed_on_credit
        and device.status not in terminal_statuses
    ):
        flash('Repair is already editable.', 'info')
        return redirect(url_for('repairs.repair_detail', device_id=device.id))

    # Move terminal status back to an active status so saving updates won't re-archive it
    if device.status in terminal_statuses:
        device.status = 'Repairing'

    # Clear paid/archived/waived/credit flags and timestamps so edits & adding parts are allowed
    was_waived = bool(device.charge_waived)
    device.payment_status = 'Pending'
    device.is_archived = False
    device.charge_waived = False
    device.claimed_on_credit = False
    device.deposit_paid = Decimal('0.00')
    device.deposit_paid_at = None
    device.full_payment_at = None
    device.actual_completion = None
    device.released_at = None

    # Restore parts_cost from existing part rows if previously zeroed by charge_waived
    if was_waived and device.parts_used_rows:
        device.parts_cost = sum((row.line_total for row in device.parts_used_rows), start=Decimal('0.00'))

    # Clear recorded RepairPayment rows for this reverted repair
    RepairPayment.query.filter_by(device_id=device.id).delete(synchronize_session=False)

    # Recompute financials (sets balance_due and Pending status) and persist
    recompute_repair_financials(device)
    device.touch()
    db.session.commit()

    flash('Repair reverted to editable state — status set to Repairing and payment cleared. You can now edit details, add/edit parts, and accept new payments.', 'success')
    return redirect(url_for('repairs.repair_detail', device_id=device.id))


@repairs_bp.route("/<int:device_id>/archive", methods=["POST"])
@login_required
@roles_required("ADMIN", "TECH")
def archive_repair(device_id: int):
    """Manually archive an existing Completed repair (for upgrades/migrations)."""
    device = Device.query.get_or_404(device_id)

    if device.is_archived:
        flash('Repair is already archived.', 'info')
        return redirect(url_for('repairs.repair_detail', device_id=device.id))

    if device.status != 'Completed':
        flash('Only repairs with status "Completed" can be archived manually.', 'danger')
        return redirect(url_for('repairs.repair_detail', device_id=device.id))

    device.is_archived = True
    if device.actual_completion is None:
        device.actual_completion = _ph_today()
    if device.released_at is None:
        device.released_at = datetime.utcnow()
    device.touch()
    db.session.commit()

    flash('Repair archived.', 'success')
    return redirect(url_for('repairs.repair_detail', device_id=device.id))