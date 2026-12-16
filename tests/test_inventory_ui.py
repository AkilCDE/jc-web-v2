import json
import uuid
from app.extensions import db
from app.models.inventory import Product, Category, StockMovement


def test_nav_shows_low_stock_badge(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        low_count = Product.query.filter(Product.is_active==True, Product.stock_on_hand <= Product.reorder_threshold).count()
    rv = client.get('/inventory/products')
    assert b'Inventory' in rv.data
    # Ensure the nav shows the low count near the Inventory link when applicable
    s = rv.data.decode('utf-8')
    idx = s.find('<a class="nav-link" href="/inventory/products">')
    assert idx != -1
    end_idx = s.find('</a>', idx)
    assert end_idx != -1
    snippet = s[idx:end_idx]
    if low_count > 0:
        assert f'>{low_count}<' in snippet


def test_category_delete_blocked_and_delete(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        # Create a temp category and product assigned to it
        cat = Category(name='TempCat', is_active=True)
        db.session.add(cat)
        db.session.flush()
        sku = f"TP-DEL-{uuid.uuid4().hex[:8]}"
        p = Product(name='TempProduct', sku=sku, category_id=cat.id, stock_on_hand=1, is_active=True)
        db.session.add(p)
        db.session.commit()
        cat_id = cat.id

    # The categories page should include a Back button and CSRF hidden input
    r_page = client.get('/inventory/categories')
    html = r_page.data.decode('utf-8')
    assert 'Back to Products' in html
    assert 'name="csrf_token"' in html

    # Attempt to delete - should be blocked
    rv = client.post(f'/inventory/categories/{cat_id}/delete', follow_redirects=True)
    assert b'Category has products' in rv.data

    # Remove product and try again (reload fresh instance and commit)
    with app.app_context():
        p2 = Product.query.filter_by(sku=sku).first()
        p2.is_active = False
        db.session.commit()

    rv2 = client.post(f'/inventory/categories/{cat_id}/delete', follow_redirects=True)
    # Ensure category no longer exists
    with app.app_context():
        assert Category.query.get(cat_id) is None


def test_category_delete_requires_csrf_when_enabled(logged_in_client):
    client = logged_in_client
    app = client.application

    # Create an empty category that can be deleted
    with app.app_context():
        cat = Category(name='CSRFTestCat', is_active=True)
        db.session.add(cat)
        db.session.commit()
        cat_id = cat.id

    # Enable CSRF enforcement for this test
    app.config['WTF_CSRF_ENABLED'] = True

    # Without setting session token, requests should be rejected (403)
    rv = client.post(f'/inventory/categories/{cat_id}/delete')
    assert rv.status_code == 403

    # Now set a valid CSRF token in the session and retry
    with client.session_transaction() as sess:
        sess['_csrf_token'] = 'test-token-123'

    rv2 = client.post(f'/inventory/categories/{cat_id}/delete', data={'csrf_token': 'test-token-123'}, follow_redirects=True)
    assert rv2.status_code == 200

    with app.app_context():
        assert Category.query.get(cat_id) is None


def test_delete_category_from_products_sidebar(logged_in_client):
    client = logged_in_client
    app = client.application

    # Create an empty category that can be deleted via the products page sidebar
    with app.app_context():
        cat = Category(name='SidebarDeleteCat', is_active=True)
        db.session.add(cat)
        db.session.commit()
        cat_id = cat.id

    # Products page should include a delete form for ADMIN users
    r = client.get('/inventory/products')
    html = r.data.decode('utf-8')
    assert f'/inventory/categories/{cat_id}/delete' in html
    assert 'name="csrf_token"' in html

    # Perform delete from the sidebar (no CSRF enforced in tests by default)
    rv = client.post(f'/inventory/categories/{cat_id}/delete', follow_redirects=True)
    assert rv.status_code == 200

    with app.app_context():
        assert Category.query.get(cat_id) is None


def test_search_suggestions_endpoint(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        # remove any previous products and add a few for testing
        Product.query.delete()
        p1 = Product(name='Widget A', sku='WID-A', stock_on_hand=1, is_active=True)
        p2 = Product(name='Gadget B', sku='GAD-B', stock_on_hand=1, is_active=True)
        p3 = Product(name='Hidden', sku='HID-1', stock_on_hand=1, is_active=False)
        db.session.add_all([p1, p2, p3])
        db.session.commit()

    rv = client.get('/inventory/api/search-suggestions?q=wid')
    assert rv.status_code == 200
    data = rv.get_json()
    assert isinstance(data, list)
    # active product matching name should appear
    assert any(item['name'] == 'Widget A' for item in data)
    # inactive item not returned
    assert all(item['name'] != 'Hidden' for item in data)

    # search by SKU too
    rv2 = client.get('/inventory/api/search-suggestions?q=GAD')
    data2 = rv2.get_json()
    assert any(item['sku'] == 'GAD-B' for item in data2)

    # applying a category filter should narrow results
    with app.app_context():
        # give products categories
        catA = Category(name='CatA', is_active=True)
        catB = Category(name='CatB', is_active=True)
        db.session.add_all([catA, catB])
        db.session.flush()
        pA = Product(name='AlphaWidget', sku='AW-1', stock_on_hand=1, category_id=catA.id, is_active=True)
        pB = Product(name='BetaWidget', sku='BW-1', stock_on_hand=1, category_id=catB.id, is_active=True)
        db.session.add_all([pA, pB])
        db.session.commit()
    rv3 = client.get(f'/inventory/api/search-suggestions?q=Widget&category_id={catA.id}')
    data3 = rv3.get_json()
    assert all(item['name'].startswith('Alpha') for item in data3)


def test_products_list_can_be_filtered_by_category(logged_in_client):
    client = logged_in_client
    app = client.application
    # clear other products/categories then set up two new items
    with app.app_context():
        Product.query.delete()
        Category.query.delete()
        db.session.commit()

        cat1 = Category(name='FilterCat1', is_active=True)
        cat2 = Category(name='FilterCat2', is_active=True)
        db.session.add_all([cat1, cat2])
        db.session.flush()
        p1 = Product(name='ProdOne', category_id=cat1.id, stock_on_hand=1, is_active=True)
        p2 = Product(name='ProdTwo', category_id=cat2.id, stock_on_hand=1, is_active=True)
        db.session.add_all([p1, p2])
        db.session.commit()

    # without filter both products appear
    r0 = client.get('/inventory/products')
    html = r0.data
    assert b'ProdOne' in html
    assert b'ProdTwo' in html
    # dropdown should auto-submit when changed (JS attribute present)
    assert b'onchange="this.form.submit()"' in html
    # modal markup should be included for category management
    assert b'id="categoryModal"' in html
    # stock adjust and delete buttons should exist for each product
    assert html.count(b'btn-adjust') >= 2
    assert html.count(b'btn-delete-product') >= 2

    # filter by first category
    r1 = client.get(f'/inventory/products?category_id={cat1.id}')
    assert b'ProdOne' in r1.data
    assert b'ProdTwo' not in r1.data
    # dropdown should show the selected value
    assert f'value="{cat1.id}" selected'.encode('utf-8') in r1.data

    # filter by second category
    r2 = client.get(f'/inventory/products?category_id={cat2.id}')
    assert b'ProdOne' not in r2.data
    assert b'ProdTwo' in r2.data

    # clearing the filter shows both again
    r3 = client.get('/inventory/products?category_id=')
    assert b'ProdOne' in r3.data
    assert b'ProdTwo' in r3.data


def test_ajax_adjust_changes_stock_and_creates_movement(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        sku = f"AP-01-{uuid.uuid4().hex[:8]}"
        p = Product(name='AdjProduct', sku=sku, stock_on_hand=5, is_active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id

    # Decrease by 2
    rv = client.post(f'/inventory/products/{pid}/adjust', json={'delta': -2})
    data = json.loads(rv.data)
    assert data.get('success') is True
    assert data.get('stock') == 3

    # Verify StockMovement created
    with app.app_context():
        sm = StockMovement.query.filter_by(product_id=pid, movement_type='ADJUST').order_by(StockMovement.id.desc()).first()
        assert sm is not None
        assert sm.qty == 2


def test_stock_in_prefill_and_back_button(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        sku = f"SP-01-{uuid.uuid4().hex[:8]}"
        p = Product(name='StockPrefill', sku=sku, stock_on_hand=7, is_active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id

    rv = client.get(f'/inventory/stock-in?product_id={pid}')
    html = rv.data.decode('utf-8')
    assert 'Back to Products' in html
    assert 'Change' in html
    # Ensure selected hidden input present
    assert f'name="product_id" value="{pid}"' in html


def test_delete_product_marks_inactive(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        sku = f"TD-01-{uuid.uuid4().hex[:8]}"
        p = Product(name='ToDelete', sku=sku, stock_on_hand=1, is_active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id

    # Delete with normal form post
    rv = client.post(f'/inventory/products/{pid}/delete', follow_redirects=True)
    assert rv.status_code == 200

    with app.app_context():
        p2 = Product.query.get(pid)
        assert p2 is None


def test_products_row_has_data_attribute(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        p = Product(name='AttrProd', stock_on_hand=1, is_active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id

    rv = client.get('/inventory/products')
    html = rv.data.decode('utf-8')
    assert f'data-product-id="{pid}"' in html


def test_ajax_delete_product(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        p = Product(name='AjaxDel', stock_on_hand=1, is_active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id

    # send AJAX request header
    rv = client.post(f'/inventory/products/{pid}/delete', headers={'X-Requested-With': 'XMLHttpRequest'}, follow_redirects=False)
    assert rv.status_code == 200
    data = rv.get_json()
    assert data and data.get('success') is True

    with app.app_context():
        assert Product.query.get(pid) is None


def test_edit_product_name_updates_name(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        sku = f"ED-{uuid.uuid4().hex[:8]}"
        p = Product(name='Old Product Name', sku=sku, stock_on_hand=3, is_active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id

    # Fetch edit page and ensure form is prefilled
    r = client.get(f'/inventory/products/{pid}/edit')
    assert r.status_code == 200
    html = r.data.decode('utf-8')
    assert 'Edit Product' in html
    assert 'Old Product Name' in html
    # Edit page should include a Back button to return to the products list
    assert 'Back to Products' in html

    # Submit a corrected name
    rv = client.post(f'/inventory/products/{pid}/edit', data={'name': 'Corrected Product Name'}, follow_redirects=True)
    assert rv.status_code == 200

    with app.app_context():
        p2 = Product.query.get(pid)
        assert p2.name == 'Corrected Product Name'


def test_edit_product_category_and_price(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        cat1 = Category(name='Cat One', is_active=True)
        cat2 = Category(name='Cat Two', is_active=True)
        db.session.add_all([cat1, cat2])
        db.session.flush()
        sku = f"EC-{uuid.uuid4().hex[:8]}"
        p = Product(name='CategoryTest', sku=sku, stock_on_hand=3, category_id=cat1.id, sell_price=5.00, is_active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id

    # change category and price via edit form
    rv = client.post(
        f'/inventory/products/{pid}/edit',
        data={
            'name': 'CategoryTest',
            'category_id': str(cat2.id),
            'sell_price': '9.99',
        },
        follow_redirects=True,
    )
    assert rv.status_code == 200

    with app.app_context():
        p2 = Product.query.get(pid)
        assert p2.category_id == cat2.id
        assert float(p2.sell_price) == 9.99

def test_adjust_buttons_stay_after_adjust(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        sku = f"AS-01-{uuid.uuid4().hex[:8]}"
        p = Product(name='AdjustStay', sku=sku, stock_on_hand=3, is_active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id

    # Increase by 1
    rv = client.post(f'/inventory/products/{pid}/adjust', json={'delta': 1})
    assert rv.status_code == 200

    # Fetch products page and ensure two adjust buttons are present for that product row
    r2 = client.get('/inventory/products')
    html = r2.data.decode('utf-8')
    # Find the product row and search the full <tr> for adjust buttons
    idx = html.find(f'data-product-id="{pid}"')
    assert idx != -1
    end_idx = html.find('</tr>', idx)
    assert end_idx != -1
    snippet = html[idx:end_idx+5]
    assert snippet.count('btn-adjust') >= 2


def test_products_page_has_view_button_and_customer_search_modal(logged_in_client):
    client = logged_in_client
    app = client.application
    with app.app_context():
        sku = f"VW-01-{uuid.uuid4().hex[:8]}"
        p = Product(name='ViewModalProduct', sku=sku, stock_on_hand=10, is_active=True)
        db.session.add(p)
        db.session.commit()
        pid = p.id

    rv = client.get('/inventory/products')
    assert rv.status_code == 200
    html = rv.data.decode('utf-8')
    assert 'id="productPurchasesModal"' in html
    assert 'id="product-purchases-customer-search"' in html
    idx = html.find(f'data-product-id="{pid}"')
    assert idx != -1
    end_idx = html.find('</tr>', idx)
    row_html = html[idx:end_idx]
    assert 'btn-view-product' in row_html
    assert 'View' in row_html


def test_product_customer_purchases_grouped_and_searchable(logged_in_client):
    from datetime import datetime, timedelta
    from decimal import Decimal
    from app.models.customer import Customer
    from app.models.sales import Sale, SaleItem
    from app.models.repair import Device, RepairPartUsed

    client = logged_in_client
    app = client.application
    uid = uuid.uuid4().hex[:6]

    with app.app_context():
        product = Product(
            name=f'Test Cable {uid}',
            sku=f'CBL-{uid}',
            sell_price=Decimal('150.00'),
            stock_on_hand=20,
            is_active=True,
        )
        cust_a = Customer(
            customer_code=f'JC-TST-A{uid}',
            name=f'Alice Santos {uid}',
            business_name=f'Alpha Printing {uid}',
            phone='09171112222',
        )
        cust_b = Customer(
            customer_code=f'JC-TST-B{uid}',
            name=f'Bruno Reyes {uid}',
            business_name=f'Beta Tech {uid}',
            phone='09183334444',
        )
        db.session.add_all([product, cust_a, cust_b])
        db.session.flush()

        now = datetime.utcnow()

        # Customer A: 2 valid POS sales + 1 repair part + 1 revoked item + 1 VOID sale
        sale_a1 = Sale(
            invoice_no=f'INV-A1-{uid}',
            customer_id=cust_a.id,
            status='PAID',
            subtotal=Decimal('300.00'),
            total=Decimal('300.00'),
            created_at=now - timedelta(days=2),
        )
        sale_a2 = Sale(
            invoice_no=f'INV-A2-{uid}',
            customer_id=cust_a.id,
            status='PARTIAL',
            subtotal=Decimal('150.00'),
            total=Decimal('150.00'),
            created_at=now - timedelta(days=1),
        )
        sale_void = Sale(
            invoice_no=f'INV-VOID-{uid}',
            customer_id=cust_a.id,
            status='VOID',
            subtotal=Decimal('150.00'),
            total=Decimal('150.00'),
            created_at=now,
        )
        # Customer B: 1 valid POS sale
        sale_b = Sale(
            invoice_no=f'INV-B1-{uid}',
            customer_id=cust_b.id,
            status='PAID',
            subtotal=Decimal('450.00'),
            total=Decimal('450.00'),
            created_at=now - timedelta(hours=3),
        )
        # Walk-in customer: 1 valid POS sale
        sale_walkin = Sale(
            invoice_no=f'INV-WK-{uid}',
            customer_id=None,
            status='PAID',
            subtotal=Decimal('150.00'),
            total=Decimal('150.00'),
            created_at=now - timedelta(hours=1),
        )
        db.session.add_all([sale_a1, sale_a2, sale_void, sale_b, sale_walkin])
        db.session.flush()

        item_a1 = SaleItem(
            sale_id=sale_a1.id,
            product_id=product.id,
            qty=2,
            unit_price=Decimal('150.00'),
            line_total=Decimal('300.00'),
        )
        item_a2 = SaleItem(
            sale_id=sale_a2.id,
            product_id=product.id,
            qty=1,
            unit_price=Decimal('150.00'),
            line_total=Decimal('150.00'),
        )
        item_a2_revoked = SaleItem(
            sale_id=sale_a2.id,
            product_id=product.id,
            qty=5,
            unit_price=Decimal('150.00'),
            line_total=Decimal('750.00'),
            revoked_at=now,
            revoke_reason='Returned',
        )
        item_void = SaleItem(
            sale_id=sale_void.id,
            product_id=product.id,
            qty=4,
            unit_price=Decimal('150.00'),
            line_total=Decimal('600.00'),
        )
        item_b = SaleItem(
            sale_id=sale_b.id,
            product_id=product.id,
            qty=3,
            unit_price=Decimal('150.00'),
            line_total=Decimal('450.00'),
        )
        item_walkin = SaleItem(
            sale_id=sale_walkin.id,
            product_id=product.id,
            qty=1,
            unit_price=Decimal('150.00'),
            line_total=Decimal('150.00'),
        )
        db.session.add_all([item_a1, item_a2, item_a2_revoked, item_void, item_b, item_walkin])

        device_a = Device(
            ticket_number=f'JC-TST-{uid}',
            customer_id=cust_a.id,
            device_type='Printer',
            issue_description='Cable replacement',
            status='Completed',
        )
        db.session.add(device_a)
        db.session.flush()

        part_a = RepairPartUsed(
            device_id=device_a.id,
            product_id=product.id,
            qty=1,
            unit_price=Decimal('150.00'),
            line_total=Decimal('150.00'),
            created_at=now - timedelta(minutes=30),
        )
        db.session.add(part_a)
        db.session.commit()
        pid = product.id

    # 1. Fetch all grouped purchases
    resp = client.get(f'/inventory/products/{pid}/purchases')
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload['success'] is True
    assert payload['summary']['customer_count'] == 3
    # Customer A: 2 + 1 + 1 = 4, Customer B: 3, Walk-in: 1 => total 8
    assert payload['summary']['total_qty'] == 8
    assert payload['summary']['total_amount'] == 1200.0

    by_name = {c['name']: c for c in payload['customers']}
    assert f'Alice Santos {uid}' in by_name
    assert f'Bruno Reyes {uid}' in by_name
    assert 'Walk-in Customer' in by_name

    alice = by_name[f'Alice Santos {uid}']
    assert alice['total_qty'] == 4
    assert alice['total_amount'] == 600.0
    assert alice['purchase_count'] == 3
    sources = {p['source'] for p in alice['purchases']}
    assert sources == {'Sale', 'Repair'}
    refs = {p['reference'] for p in alice['purchases']}
    assert f'INV-VOID-{uid}' not in refs

    # 2. Search by customer business name
    resp_q = client.get(f'/inventory/products/{pid}/purchases?q=Beta+Tech')
    assert resp_q.status_code == 200
    payload_q = resp_q.get_json()
    assert payload_q['summary']['customer_count'] == 1
    assert payload_q['customers'][0]['name'] == f'Bruno Reyes {uid}'
    assert payload_q['summary']['total_qty'] == 3

    # 3. Search by customer phone
    resp_phone = client.get(f'/inventory/products/{pid}/purchases?q=09171112222')
    assert resp_phone.status_code == 200
    payload_phone = resp_phone.get_json()
    assert payload_phone['summary']['customer_count'] == 1
    assert payload_phone['customers'][0]['name'] == f'Alice Santos {uid}'


def test_super_admin_has_full_access_and_inventory_add_remove(client):
    from app.services.security import rate_limiter

    rate_limiter.reset('127.0.0.1')
    rv = client.post('/auth/login', data={'username': 'superadmin', 'password': 'superadmin123'}, follow_redirects=True)
    assert rv.status_code == 200
    assert b'Welcome back' in rv.data

    # Full access across major modules
    for path in ['/', '/users/', '/users/create', '/settings', '/repairs/', '/customers/', '/inventory/products', '/inventory/products/add', '/inventory/stock-in', '/inventory/adjust-stock']:
        r = client.get(path)
        assert r.status_code == 200, f'Expected 200 for SUPER_ADMIN on {path}, got {r.status_code}'

    # Revamped dashboard shows sales graph and reports
    dash_html = client.get('/').data.decode('utf-8')
    assert 'Sales &amp; Reports Dashboard' in dash_html
    assert 'id="salesTrendChart"' in dash_html
    assert 'id="dashboard-chart-data"' in dash_html
    assert 'Top Selling Products' in dash_html
    assert 'Recent Sales &amp; Payments Report' in dash_html

    # Period selector works cleanly
    dash_7d = client.get('/?days=7')
    assert dash_7d.status_code == 200
    assert b'Last 7 days performance' in dash_7d.data

    # Users create page allows assigning SUPER_ADMIN role
    users_create_html = client.get('/users/create').data.decode('utf-8')
    assert 'value="SUPER_ADMIN"' in users_create_html

    # Super Admin can add a product
    uid = uuid.uuid4().hex[:6]
    prod_name = f'SuperAdminProd {uid}'
    add_resp = client.post(
        '/inventory/products/add',
        data={
            'name': prod_name,
            'sku': f'SA-{uid}',
            'cost_price': '100.00',
            'sell_price': '150.00',
            'opening_stock': '5',
        },
        follow_redirects=True,
    )
    assert add_resp.status_code == 200

    with client.application.app_context():
        p = Product.query.filter_by(name=prod_name).first()
        assert p is not None
        assert p.stock_on_hand == 5
        pid = p.id

    # Products page has enabled Add, +/- adjust, and Delete buttons for Super Admin
    inv_html = client.get('/inventory/products').data.decode('utf-8')
    assert 'href="/inventory/products/add"' in inv_html
    row_idx = inv_html.find(f'data-product-id="{pid}"')
    assert row_idx != -1
    row_html = inv_html[row_idx:inv_html.find('</tr>', row_idx)]
    assert 'data-delta="-1"' in row_html
    assert 'data-delta="1"' in row_html
    assert 'btn-delete-product" data-product-id=' in row_html

    # Super Admin can increase and decrease stock
    inc_resp = client.post(f'/inventory/products/{pid}/adjust', json={'delta': 2})
    assert inc_resp.status_code == 200
    assert inc_resp.get_json()['stock'] == 7

    dec_resp = client.post(f'/inventory/products/{pid}/adjust', json={'delta': -3})
    assert dec_resp.status_code == 200
    assert dec_resp.get_json()['stock'] == 4

    # Super Admin can delete the product
    del_resp = client.post(f'/inventory/products/{pid}/delete', headers={'X-Requested-With': 'XMLHttpRequest'})
    assert del_resp.status_code == 200
    assert del_resp.get_json()['success'] is True

    with client.application.app_context():
        assert Product.query.get(pid) is None


def test_admin_and_other_roles_cannot_add_decrease_or_remove_inventory(logged_in_client):
    from app.models.user import User
    from app.services.security import rate_limiter

    client = logged_in_client
    app = client.application
    uid = uuid.uuid4().hex[:6]

    with app.app_context():
        cat = Category(name=f'LockedCat-{uid}', is_active=True)
        db.session.add(cat)
        db.session.flush()
        p = Product(name=f'LockedProd {uid}', sku=f'LK-{uid}', category_id=cat.id, stock_on_hand=10, is_active=True)
        db.session.add(p)
        sales_user = User.query.filter_by(username='sales_inv_test').first()
        if not sales_user:
            sales_user = User(username='sales_inv_test', full_name='Sales Test', role='SALES', is_active=True)
            sales_user.set_password('sales123')
            db.session.add(sales_user)
        db.session.commit()
        pid = p.id
        cat_id = cat.id

    def _assert_inventory_locked_for_current_user():
        # Can view inventory products and customer purchases
        inv_resp = client.get('/inventory/products')
        assert inv_resp.status_code == 200
        inv_html = inv_resp.data.decode('utf-8')
        assert 'btn-view-product' in inv_html
        # New Product button is disabled (no active link to /inventory/products/add)
        assert 'href="/inventory/products/add"' not in inv_html
        assert 'disabled title="Super Admin only"' in inv_html

        # Row +/- and Delete buttons are disabled
        row_idx = inv_html.find(f'data-product-id="{pid}"')
        assert row_idx != -1
        row_html = inv_html[row_idx:inv_html.find('</tr>', row_idx)]
        assert 'data-delta="-1"' not in row_html
        assert 'data-delta="1"' not in row_html
        assert row_html.count('disabled title="Super Admin only"') >= 4

        purch_resp = client.get(f'/inventory/products/{pid}/purchases')
        assert purch_resp.status_code == 200

        # Blocked on all add, increase/decrease, and remove routes
        assert client.get('/inventory/products/add').status_code == 403
        assert client.post('/inventory/products/add', data={'name': 'ShouldFail'}).status_code == 403
        assert client.post('/inventory/products/add_quick', json={'name': 'ShouldFail'}).status_code == 403
        assert client.post(f'/inventory/products/{pid}/adjust', json={'delta': 1}).status_code == 403
        assert client.post(f'/inventory/products/{pid}/adjust', json={'delta': -1}).status_code == 403
        assert client.post(f'/inventory/products/{pid}/delete', headers={'X-Requested-With': 'XMLHttpRequest'}).status_code == 403
        assert client.post('/inventory/products/bulk-delete', json={'product_ids': [pid]}).status_code == 403
        assert client.get('/inventory/stock-in').status_code == 403
        assert client.get('/inventory/adjust-stock').status_code == 403
        assert client.post(f'/inventory/categories/{cat_id}/delete').status_code == 403

        # Stock and product remain untouched
        with app.app_context():
            p_check = Product.query.get(pid)
            assert p_check is not None
            assert p_check.stock_on_hand == 10

    # 1. Verify ADMIN is restricted on inventory add/decrease/remove
    _assert_inventory_locked_for_current_user()
    dash_html = client.get('/').data.decode('utf-8')
    assert 'id="salesTrendChart"' in dash_html

    # ADMIN cannot assign SUPER_ADMIN role
    users_create_html = client.get('/users/create').data.decode('utf-8')
    assert 'value="SUPER_ADMIN"' not in users_create_html

    # 2. Verify SALES is also restricted on inventory add/decrease/remove
    client.get('/auth/logout', follow_redirects=True)
    rate_limiter.reset('127.0.0.1')
    login_sales = client.post('/auth/login', data={'username': 'sales_inv_test', 'password': 'sales123'}, follow_redirects=True)
    assert login_sales.status_code == 200
    _assert_inventory_locked_for_current_user()
