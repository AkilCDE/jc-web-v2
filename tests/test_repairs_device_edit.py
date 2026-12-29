from decimal import Decimal

from app.models.repair import Device
from app.extensions import db
from app.services.financials import recompute_repair_financials


def test_edit_device_details_allowed(app, logged_in_client):
    client = logged_in_client
    import uuid
    with app.app_context():
        d = Device(ticket_number=f"T-EDIT-1-{uuid.uuid4().hex[:6]}", customer_id=1, device_type='phone', issue_description='initial issue')
        d.brand = 'OldBrand'
        d.model = 'OldModel'
        db.session.add(d)
        db.session.commit()
        device_id = d.id

    # submit updated device details
    resp = client.post(f'/repairs/{device_id}/update-details', data={
        'device_type': 'laptop',
        'brand': 'NewBrand',
        'model': 'NewModel',
        'serial_number': 'SN123',
        'issue_description': 'corrected issue',
        'device_age': '2 years',
        'accessories': 'Charger'
    }, follow_redirects=True)
    assert resp.status_code == 200

    with app.app_context():
        d2 = Device.query.get(device_id)
        assert d2.device_type == 'laptop'
        assert d2.brand == 'NewBrand'
        assert d2.model == 'NewModel'
        assert d2.serial_number == 'SN123'
        assert d2.issue_description == 'corrected issue'


def test_edit_device_details_blocked_when_paid_then_revert_allows(app, logged_in_client):
    client = logged_in_client
    import uuid
    with app.app_context():
        d = Device(ticket_number=f"T-EDIT-2-{uuid.uuid4().hex[:6]}", customer_id=1, device_type='printer', issue_description='typo here')
        d.brand = 'BrandX'
        d.model = 'ModelX'
        d.total_cost = Decimal('30.00')
        d.deposit_paid = Decimal('30.00')
        d.payment_status = 'Paid'
        db.session.add(d)
        db.session.commit()
        device_id = d.id

    # attempt to edit while Paid => should be blocked (no change)
    resp = client.post(f'/repairs/{device_id}/update-details', data={
        'device_type': 'printer',
        'brand': 'BrandY',
        'model': 'ModelY',
        'issue_description': 'fixed'
    }, follow_redirects=True)
    assert resp.status_code == 200

    with app.app_context():
        d2 = Device.query.get(device_id)
        assert d2.brand == 'BrandX'  # unchanged
        assert d2.model == 'ModelX'

    # revert repair to make it editable
    rv = client.post(f'/repairs/{device_id}/revert', follow_redirects=True)
    assert rv.status_code == 200

    # now update should succeed
    resp2 = client.post(f'/repairs/{device_id}/update-details', data={
        'device_type': 'printer',
        'brand': 'BrandY',
        'model': 'ModelY',
        'issue_description': 'fixed'
    }, follow_redirects=True)
    assert resp2.status_code == 200

    with app.app_context():
        d3 = Device.query.get(device_id)
        assert d3.brand == 'BrandY'
        assert d3.model == 'ModelY'
        assert d3.issue_description == 'fixed'


def test_claim_on_credit_shows_in_sales_list(app, logged_in_client):
    """Releasing a device on credit should mark it claimed_on_credit and appear in sales list as unpaid."""
    client = logged_in_client
    import uuid
    with app.app_context():
        d = Device(ticket_number=f"T-CREDIT-{uuid.uuid4().hex[:6]}", customer_id=1, device_type='phone', issue_description='claim on credit')
        d.total_cost = Decimal('150.00')
        d.deposit_paid = Decimal('0.00')
        d.payment_status = 'Pending'
        db.session.add(d)
        db.session.commit()
        device_id = d.id
        ticket = d.ticket_number

    # claim on credit
    resp = client.post(f'/repairs/{device_id}/claim-credit', follow_redirects=True)
    assert resp.status_code == 200
    assert b'released on credit' in resp.data.lower()

    # should appear in sales list
    rv = client.get('/sales/list')
    assert rv.status_code == 200
    assert ticket.encode() in rv.data
    # shows unpaid state
    assert b'On credit' in rv.data


def test_pulled_out_marks_free_and_paid(app, logged_in_client):
    """Setting status to Pulled out should waive charges and mark the repair as Paid (no balance)."""
    client = logged_in_client
    import uuid
    with app.app_context():
        d = Device(ticket_number=f"T-PULLED-{uuid.uuid4().hex[:6]}", customer_id=1, device_type='printer', issue_description='pulled out test')
        d.diagnostic_fee = Decimal('50.00')
        d.repair_cost = Decimal('100.00')
        d.parts_cost = Decimal('20.00')
        recompute_repair_financials(d)
        db.session.add(d)
        db.session.commit()
        device_id = d.id

    # update status to Pulled out
    resp = client.post(f'/repairs/{device_id}/status', data={'status': 'Pulled out'}, follow_redirects=True)
    assert resp.status_code == 200

    with app.app_context():
        d2 = Device.query.get(device_id)
        assert d2.charge_waived is True
        assert d2.total_cost == Decimal('0.00')
        assert d2.balance_due == Decimal('0.00')
        assert d2.payment_status == 'Paid'
        # Pulled out repairs should be archived automatically
        assert d2.is_archived is True


def test_beyond_repair_behaves_like_pulled_out(app, logged_in_client):
    """Setting status to Beyond repair should be treated the same as Pulled out (waived/paid)."""
    client = logged_in_client
    import uuid
    with app.app_context():
        d = Device(ticket_number=f"T-BEYOND-{uuid.uuid4().hex[:6]}", customer_id=1, device_type='printer', issue_description='beyond repair test')
        d.diagnostic_fee = Decimal('30.00')
        d.repair_cost = Decimal('80.00')
        d.parts_cost = Decimal('10.00')
        recompute_repair_financials(d)
        db.session.add(d)
        db.session.commit()
        device_id = d.id

    # update status to Beyond repair
    resp = client.post(f'/repairs/{device_id}/status', data={'status': 'Beyond repair'}, follow_redirects=True)
    assert resp.status_code == 200

    with app.app_context():
        d2 = Device.query.get(device_id)
        assert d2.charge_waived is True
        assert d2.total_cost == Decimal('0.00')
        assert d2.balance_due == Decimal('0.00')
        assert d2.payment_status == 'Paid'


def test_repairs_list_sorted_by_most_recently_updated(app, logged_in_client):
    """Any newly edited or updated repair should appear first at the top of Repairs Management."""
    from datetime import datetime, timedelta
    import uuid
    from app.models.repair import Technician

    client = logged_in_client
    t_old = f"T-SORT-OLD-{uuid.uuid4().hex[:6]}"
    t_mid = f"T-SORT-MID-{uuid.uuid4().hex[:6]}"
    t_new = f"T-SORT-NEW-{uuid.uuid4().hex[:6]}"

    base_time = datetime.utcnow() - timedelta(hours=2)
    with app.app_context():
        d_old = Device(
            ticket_number=t_old,
            customer_id=1,
            device_type='laptop',
            issue_description='old repair',
            created_at=base_time,
            updated_at=base_time,
        )
        d_mid = Device(
            ticket_number=t_mid,
            customer_id=1,
            device_type='printer',
            issue_description='mid repair',
            created_at=base_time + timedelta(minutes=10),
        )
        d_new = Device(
            ticket_number=t_new,
            customer_id=1,
            device_type='phone',
            issue_description='new repair',
            created_at=base_time + timedelta(minutes=20),
            updated_at=base_time + timedelta(minutes=20),
        )
        tech = Technician(name=f"Tech-{uuid.uuid4().hex[:6]}", status="Available")
        db.session.add_all([d_old, d_mid, d_new, tech])
        db.session.commit()
        old_id = d_old.id
        mid_id = d_mid.id
        new_id = d_new.id
        tech_id = tech.id
        # Force NULL updated_at in DB to verify fallback to created_at for legacy rows
        db.session.execute(db.text("UPDATE device SET updated_at = NULL WHERE id = :id"), {"id": mid_id})
        db.session.commit()

    # Initially, newest is first: t_new -> t_mid -> t_old
    rv = client.get('/repairs/')
    assert rv.status_code == 200
    body = rv.data.decode()
    assert body.index(t_new) < body.index(t_mid) < body.index(t_old)

    # Edit the oldest repair's details -> it should jump to the very top
    resp = client.post(f'/repairs/{old_id}/update-details', data={
        'device_type': 'laptop',
        'brand': 'UpdatedBrand',
        'model': 'UpdatedModel',
        'issue_description': 'updated issue'
    }, follow_redirects=True)
    assert resp.status_code == 200

    rv2 = client.get('/repairs/')
    assert rv2.status_code == 200
    body2 = rv2.data.decode()
    assert body2.index(t_old) < body2.index(t_new) < body2.index(t_mid)

    # Update the middle repair's status -> it should move ahead of t_old and t_new
    resp2 = client.post(f'/repairs/{mid_id}/status', data={
        'status': 'Diagnosing',
        'technician_notes': 'checking board'
    }, follow_redirects=True)
    assert resp2.status_code == 200

    rv3 = client.get('/repairs/')
    assert rv3.status_code == 200
    body3 = rv3.data.decode()
    assert body3.index(t_mid) < body3.index(t_old) < body3.index(t_new)

    # Assign technician to t_new -> t_new should jump back to the top
    resp3 = client.post(f'/repairs/{new_id}/assign-technician', json={'technician_id': tech_id})
    assert resp3.status_code == 200

    rv4 = client.get('/repairs/')
    assert rv4.status_code == 200
    body4 = rv4.data.decode()
    assert body4.index(t_new) < body4.index(t_mid) < body4.index(t_old)


def test_completed_repair_updates_release_date_and_displays_column(app, logged_in_client):
    """Marking a repair Completed sets released_at/actual_completion and renders Date Released after Received."""
    from datetime import datetime, timedelta, timezone
    import uuid

    client = logged_in_client
    ticket = f"T-REL-{uuid.uuid4().hex[:6]}"
    with app.app_context():
        d = Device(
            ticket_number=ticket,
            customer_id=1,
            device_type='printer',
            issue_description='release date test',
            status='Repairing',
        )
        db.session.add(d)
        db.session.commit()
        device_id = d.id
        assert d.released_at is None
        assert d.actual_completion is None

    # Mark as Completed -> automatically records actual_completion and released_at
    resp = client.post(f'/repairs/{device_id}/status', data={'status': 'Completed'}, follow_redirects=True)
    assert resp.status_code == 200

    ph_tz = timezone(timedelta(hours=8))
    with app.app_context():
        d2 = Device.query.get(device_id)
        assert d2.status == 'Completed'
        assert d2.released_at is not None
        assert d2.actual_completion == datetime.now(ph_tz).date()
        expected_date = d2.released_at.replace(tzinfo=timezone.utc).astimezone(ph_tz).strftime('%Y-%m-%d')
        expected_time = d2.released_at.replace(tzinfo=timezone.utc).astimezone(ph_tz).strftime('%I:%M %p')

    # Verify Date Released column appears after Received and displays the release date & time
    rv = client.get('/repairs/?status=Completed')
    assert rv.status_code == 200
    html = rv.data.decode()
    assert '>Received</th>' in html
    assert '>Released</th>' in html
    assert html.index('>Received</th>') < html.index('>Released</th>')
    assert ticket in html
    assert expected_date in html
    assert expected_time in html
    assert 'Updated:' in html

    # Verify Released column also appears in Customer Repair History with date & time
    cust_rv = client.get('/customers/1')
    assert cust_rv.status_code == 200
    cust_html = cust_rv.data.decode()
    assert '<th>Received</th>' in cust_html
    assert '<th>Released</th>' in cust_html
    assert cust_html.index('<th>Received</th>') < cust_html.index('<th>Released</th>')
    assert ticket in cust_html
    assert expected_date in cust_html
    assert expected_time in cust_html

    # Moving back to Repairing clears released_at and actual_completion
    resp2 = client.post(f'/repairs/{device_id}/status', data={'status': 'Repairing'}, follow_redirects=True)
    assert resp2.status_code == 200
    with app.app_context():
        d3 = Device.query.get(device_id)
        assert d3.released_at is None
        assert d3.actual_completion is None


def test_receipt_shows_technician_and_repairs_sort_by_technicians(app, logged_in_client):
    """Receipt shows assigned technician name, and Repairs Management filters/sorts by technicians."""
    import uuid
    from app.models.repair import Technician, DeviceAssignment

    client = logged_in_client
    suffix = uuid.uuid4().hex[:5]
    t_alpha = f"T-TECH-A-{suffix}"
    t_zulu = f"T-TECH-Z-{suffix}"
    t_unassigned = f"T-TECH-U-{suffix}"

    with app.app_context():
        tech_a = Technician(name=f"AAA Tech {suffix}", status="Available")
        tech_z = Technician(name=f"ZZZ Tech {suffix}", status="Available")
        db.session.add_all([tech_a, tech_z])
        db.session.flush()

        d_a = Device(ticket_number=t_alpha, customer_id=1, device_type='laptop', issue_description='screen issue')
        d_z = Device(ticket_number=t_zulu, customer_id=1, device_type='printer', issue_description='ink issue')
        d_u = Device(ticket_number=t_unassigned, customer_id=1, device_type='phone', issue_description='battery issue')
        db.session.add_all([d_a, d_z, d_u])
        db.session.flush()

        db.session.add(DeviceAssignment(device_id=d_a.id, technician_id=tech_a.id))
        db.session.add(DeviceAssignment(device_id=d_z.id, technician_id=tech_z.id))
        db.session.commit()

        d_a_id = d_a.id
        tech_a_id = tech_a.id
        tech_a_name = tech_a.name

    # 1. Receipt displays assigned technician name
    rv_rcpt = client.get(f'/repairs/{d_a_id}/receipt')
    assert rv_rcpt.status_code == 200
    rcpt_html = rv_rcpt.data.decode('utf-8')
    assert 'Technician:' in rcpt_html
    assert tech_a_name in rcpt_html

    # 2. Dropdown appears between All Active Statuses and Date filter
    rv_list = client.get('/repairs/')
    assert rv_list.status_code == 200
    list_html = rv_list.data.decode('utf-8')
    assert 'Sort by Technicians' in list_html
    assert (
        list_html.index('id="repairs-status-filter"')
        < list_html.index('id="repairs-technician-filter"')
        < list_html.index('id="repairs-date-from"')
    )

    # 3. Filter by specific technician
    rv_tech = client.get(f'/repairs/?technician_id={tech_a_id}')
    assert rv_tech.status_code == 200
    tech_html = rv_tech.data.decode('utf-8')
    assert t_alpha in tech_html
    assert t_zulu not in tech_html
    assert t_unassigned not in tech_html

    # 4. Filter unassigned
    rv_un = client.get('/repairs/?technician_id=unassigned')
    assert rv_un.status_code == 200
    un_html = rv_un.data.decode('utf-8')
    assert t_unassigned in un_html
    assert t_alpha not in un_html

    # 5. Sort alphabetically by technician (A–Z), unassigned last
    rv_az = client.get('/repairs/?technician_id=az')
    assert rv_az.status_code == 200
    az_html = rv_az.data.decode('utf-8')
    assert az_html.index(t_alpha) < az_html.index(t_zulu) < az_html.index(t_unassigned)


def test_repairs_table_replaces_priority_with_payment_and_balance_due(app, logged_in_client):
    """Repairs Management should replace Priority column with Payment (Paid/Unpaid) and show Balance Due when > 0."""
    import uuid

    client = logged_in_client
    uid = uuid.uuid4().hex[:6]
    t_unpaid = f"T-PAY-U-{uid}"
    t_paid_clean = f"T-PAY-P-{uid}"
    t_paid_bal = f"T-PAY-B-{uid}"

    with app.app_context():
        d_unpaid = Device(
            ticket_number=t_unpaid,
            customer_id=1,
            device_type='laptop',
            issue_description='unpaid balance',
            total_cost=Decimal('1000.00'),
            deposit_paid=Decimal('300.00'),
            balance_due=Decimal('700.00'),
            payment_status='Partial',
        )
        d_paid_clean = Device(
            ticket_number=t_paid_clean,
            customer_id=1,
            device_type='printer',
            issue_description='paid clean',
            total_cost=Decimal('500.00'),
            deposit_paid=Decimal('500.00'),
            balance_due=Decimal('0.00'),
            payment_status='Paid',
        )
        d_paid_bal = Device(
            ticket_number=t_paid_bal,
            customer_id=1,
            device_type='phone',
            issue_description='paid with balance',
            total_cost=Decimal('800.00'),
            deposit_paid=Decimal('600.00'),
            balance_due=Decimal('200.00'),
            payment_status='Paid',
        )
        db.session.add_all([d_unpaid, d_paid_clean, d_paid_bal])
        db.session.commit()

    rv = client.get('/repairs/')
    assert rv.status_code == 200
    html = rv.data.decode('utf-8')

    assert '>Priority</th>' not in html
    assert '>Payment</th>' in html

    def _row_for(ticket: str) -> str:
        idx = html.index(ticket)
        return html[idx:html.index('</tr>', idx)]

    row_unpaid = _row_for(t_unpaid)
    assert '>Unpaid</span>' in row_unpaid
    assert 'Bal:' in row_unpaid and '700.00' in row_unpaid

    row_paid_clean = _row_for(t_paid_clean)
    assert '>Paid</span>' in row_paid_clean
    assert 'Bal:' not in row_paid_clean

    row_paid_bal = _row_for(t_paid_bal)
    assert '>Paid</span>' in row_paid_bal
    assert 'Bal:' in row_paid_bal and '200.00' in row_paid_bal


def test_customer_repair_history_department_is_editable(app, logged_in_client):
    """Customer Repair History and Repair Detail allow assigning, changing, creating, and clearing a repair's department."""
    import uuid
    from app.models.customer import Customer, Department

    client = logged_in_client
    uid = uuid.uuid4().hex[:6]

    with app.app_context():
        lgu = Customer(
            customer_code=f"LGU-{uid}",
            name=f"LGU Panglao {uid}",
            business_name="LGU Panglao",
            customer_type="Government",
            phone="09170001111",
        )
        other_cust = Customer(
            customer_code=f"OTH-{uid}",
            name=f"Other Org {uid}",
            customer_type="Business",
            phone="09170002222",
        )
        db.session.add_all([lgu, other_cust])
        db.session.flush()

        dept_tourism = Department(customer_id=lgu.id, name="Tourism Department", is_active=True)
        dept_mayor = Department(customer_id=lgu.id, name="Mayor's Office", is_active=True)
        dept_other = Department(customer_id=other_cust.id, name="Other Dept", is_active=True)
        db.session.add_all([dept_tourism, dept_mayor, dept_other])
        db.session.flush()

        # Repair initially created with no department (and even marked Completed/Paid)
        dev = Device(
            ticket_number=f"T-DEPT-{uid}",
            customer_id=lgu.id,
            department_id=None,
            device_type="printer",
            issue_description="no dept initially",
            status="Completed",
            is_archived=True,
            payment_status="Paid",
        )
        db.session.add(dev)
        db.session.commit()

        lgu_id = lgu.id
        dev_id = dev.id
        tourism_id = dept_tourism.id
        mayor_id = dept_mayor.id
        other_dept_id = dept_other.id

    # 1. Customer detail Repair History renders editable department dropdown
    rv_cust = client.get(f"/customers/{lgu_id}")
    assert rv_cust.status_code == 200
    cust_html = rv_cust.data.decode("utf-8")
    assert "repair-dept-select" in cust_html
    assert "Tourism Department" in cust_html
    assert "Mayor&#39;s Office" in cust_html or "Mayor's Office" in cust_html
    assert "+ Add new department..." in cust_html

    # 2. Repair detail also renders inline editable department selector
    rv_rep = client.get(f"/repairs/{dev_id}")
    assert rv_rep.status_code == 200
    assert 'id="repair-detail-dept-select"' in rv_rep.data.decode("utf-8")

    # 3. Assign Tourism Department
    r1 = client.post(
        f"/customers/{lgu_id}/repairs/{dev_id}/department",
        json={"department_id": tourism_id},
    )
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["success"] is True
    assert d1["department_id"] == tourism_id
    assert d1["department_name"] == "Tourism Department"

    # 4. Change to Mayor's Office
    r2 = client.post(
        f"/customers/{lgu_id}/repairs/{dev_id}/department",
        json={"department_id": mayor_id},
    )
    assert r2.status_code == 200
    assert r2.get_json()["department_id"] == mayor_id

    # 5. Create and assign a brand-new department inline
    r3 = client.post(
        f"/customers/{lgu_id}/repairs/{dev_id}/department",
        json={"new_department_name": "Municipal Health Office"},
    )
    assert r3.status_code == 200
    d3 = r3.get_json()
    assert d3["success"] is True
    assert d3["department_name"] == "Municipal Health Office"
    assert d3["created_department"] is not None

    # 6. Reject department belonging to a different customer
    r_bad = client.post(
        f"/customers/{lgu_id}/repairs/{dev_id}/department",
        json={"department_id": other_dept_id},
    )
    assert r_bad.status_code == 400
    assert r_bad.get_json()["success"] is False

    # 7. Clear department back to None
    r_clear = client.post(
        f"/customers/{lgu_id}/repairs/{dev_id}/department",
        json={"department_id": None},
    )
    assert r_clear.status_code == 200
    assert r_clear.get_json()["department_id"] is None

    with app.app_context():
        refreshed = Device.query.get(dev_id)
        assert refreshed.department_id is None
        created = Department.query.filter_by(customer_id=lgu_id, name="Municipal Health Office").first()
        assert created is not None

    # 8. Also test editing department via Repair Management -> Edit device details form
    with app.app_context():
        dev_edit = Device(
            ticket_number=f"T-DEPT-EDIT-{uid}",
            customer_id=lgu_id,
            department_id=None,
            device_type="laptop",
            issue_description="edit details dept test",
            status="Repairing",
            is_archived=False,
            payment_status="Pending",
        )
        db.session.add(dev_edit)
        db.session.commit()
        dev_edit_id = dev_edit.id

    rv_edit_page = client.get(f"/repairs/{dev_edit_id}")
    assert rv_edit_page.status_code == 200
    edit_html = rv_edit_page.data.decode("utf-8")
    assert 'name="department_id"' in edit_html
    assert 'name="new_department_name"' in edit_html

    # Assign existing department via Edit device details
    r_ed1 = client.post(
        f"/repairs/{dev_edit_id}/update-details",
        data={
            "device_type": "laptop",
            "brand": "Dell",
            "issue_description": "edit details dept test",
            "department_id": str(tourism_id),
        },
        follow_redirects=True,
    )
    assert r_ed1.status_code == 200
    with app.app_context():
        assert Device.query.get(dev_edit_id).department_id == tourism_id

    # Create and assign a new department via Edit device details
    r_ed2 = client.post(
        f"/repairs/{dev_edit_id}/update-details",
        data={
            "device_type": "laptop",
            "brand": "Dell",
            "issue_description": "edit details dept test",
            "new_department_name": "Engineering Office",
        },
        follow_redirects=True,
    )
    assert r_ed2.status_code == 200
    with app.app_context():
        eng = Department.query.filter_by(customer_id=lgu_id, name="Engineering Office").first()
        assert eng is not None
        assert Device.query.get(dev_edit_id).department_id == eng.id

    # Clear department via Edit device details
    r_ed3 = client.post(
        f"/repairs/{dev_edit_id}/update-details",
        data={
            "device_type": "laptop",
            "brand": "Dell",
            "issue_description": "edit details dept test",
            "department_id": "",
        },
        follow_redirects=True,
    )
    assert r_ed3.status_code == 200
    with app.app_context():
        assert Device.query.get(dev_edit_id).department_id is None