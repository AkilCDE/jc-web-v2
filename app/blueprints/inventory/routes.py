from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from flask import render_template, request, redirect, url_for, flash, jsonify, current_app as app
from flask_login import login_required
from app.extensions import db
from app.models.customer import Customer, Department
from app.models.inventory import Category, Product
from app.models.repair import Device, RepairPartUsed
from app.models.sales import Sale, SaleItem
from app.services.authz import roles_required
from app.services.guards import require_inventory_edit_enabled
from app.services.stock import stock_in, StockError, adjust_stock
from app.services.financials import safe_decimal
from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload

from . import inventory_bp


@inventory_bp.route("/products")
@login_required
@roles_required("ADMIN", "SALES")
def products():
    from app.services.pagination import get_page_args

    q = request.args.get("q", "").strip()
    category_id = request.args.get("category_id", type=int)
    page, per_page = get_page_args()

    query = Product.query.filter_by(is_active=True)

    # apply search filter if provided
    if q:
        pattern = f"%{q}%"
        app.logger.debug("Inventory search q=%s page=%s per_page=%s", q, page, per_page)
        query = (
            query.outerjoin(Category)
            .options(joinedload(Product.category))  # type: ignore[arg-type]
            .filter(
                or_(
                    Product.name.ilike(pattern),
                    Product.sku.ilike(pattern),
                    Product.specs_json.ilike(pattern),
                    Category.name.ilike(pattern),
                )
            )
            .distinct()
        )
    else:
        query = query.options(joinedload(Product.category))  # type: ignore[arg-type]

    if category_id:
        # ``filter_by`` misbehaves after an outerjoin because it resolves
        # the attribute against the most recent entity.  in the search case
        # we've joined the ``Category`` table, so SQLAlchemy was looking for
        # ``Category.category_id`` which doesn't exist.  use a concrete
        # comparison against the Product column to avoid the confusion.
        query = query.filter(Product.category_id == category_id)

    products_pagination = query.order_by(Product.name).paginate(page=page, per_page=per_page, error_out=False)
    categories = Category.query.order_by(Category.name).all()
    return render_template("inventory/products.html", products=products_pagination, categories=categories, q=q, selected_category=category_id)


@inventory_bp.route("/api/search-suggestions")
@login_required
@roles_required("ADMIN", "SALES")
def search_suggestions():
    """Return up to 10 active products matching ``q`` in name or SKU.

    The endpoint is used by the autocomplete widget on the products page.
    """
    q = request.args.get("q", "").strip()
    category_id = request.args.get("category_id", type=int)
    if not q:
        return jsonify([])

    pattern = f"%{q}%"
    query = Product.query.filter(Product.is_active == True)
    if category_id:
        query = query.filter_by(category_id=category_id)

    matches = (
        query
        .filter(
            or_(
                Product.name.ilike(pattern),
                Product.sku.ilike(pattern),
            )
        )
        .order_by(Product.name)
        .limit(10)
        .all()
    )

    return jsonify([
        {"id": p.id, "name": p.name, "sku": p.sku}
        for p in matches
    ])


def _format_ph_datetime(dt: datetime | None) -> str:
    """Format a UTC datetime in Philippine Time (UTC+8)."""
    if dt is None:
        return ""
    return (dt + timedelta(hours=8)).strftime("%Y-%m-%d %I:%M %p")


@inventory_bp.route("/products/<int:product_id>/purchases", methods=["GET"])
@login_required
@roles_required("ADMIN", "SALES")
def product_customer_purchases(product_id: int):
    """Return all customer purchases of a product, grouped by customer."""
    product = Product.query.options(joinedload(Product.category)).get_or_404(product_id)  # type: ignore[arg-type]
    q = (request.args.get("q") or "").strip()
    q_lower = q.lower()

    sale_rows = (
        db.session.query(SaleItem, Sale, Customer, Department)
        .join(Sale, SaleItem.sale_id == Sale.id)
        .outerjoin(Customer, Sale.customer_id == Customer.id)
        .outerjoin(Department, Sale.department_id == Department.id)
        .filter(
            SaleItem.product_id == product.id,
            SaleItem.revoked_at.is_(None),
            or_(Sale.status.is_(None), ~func.upper(Sale.status).in_(["VOID", "DRAFT"])),
        )
        .order_by(Sale.created_at.desc(), SaleItem.id.desc())
        .all()
    )

    repair_rows = (
        db.session.query(RepairPartUsed, Device, Customer, Department)
        .join(Device, RepairPartUsed.device_id == Device.id)
        .outerjoin(Customer, Device.customer_id == Customer.id)
        .outerjoin(Department, Device.department_id == Department.id)
        .filter(RepairPartUsed.product_id == product.id)
        .order_by(RepairPartUsed.created_at.desc(), RepairPartUsed.id.desc())
        .all()
    )

    grouped: dict[tuple[str, int], dict[str, Any]] = {}

    def _get_or_create_group(customer: Customer | None) -> dict[str, Any]:
        if customer is not None:
            key = ("customer", int(customer.id))
            if key not in grouped:
                grouped[key] = {
                    "customer_id": customer.id,
                    "customer_code": customer.customer_code,
                    "name": customer.display_name or "Unnamed Customer",
                    "business_name": customer.business_name or "",
                    "phone": customer.phone or "",
                    "email": customer.email or "",
                    "is_walkin": False,
                    "customer_url": url_for("customers.customer_detail", customer_id=customer.id),
                    "total_qty": 0,
                    "total_amount": Decimal("0.00"),
                    "purchase_count": 0,
                    "_last_dt": None,
                    "purchases": [],
                }
            return grouped[key]

        key = ("walkin", 0)
        if key not in grouped:
            grouped[key] = {
                "customer_id": None,
                "customer_code": "",
                "name": "Walk-in Customer",
                "business_name": "",
                "phone": "",
                "email": "",
                "is_walkin": True,
                "customer_url": None,
                "total_qty": 0,
                "total_amount": Decimal("0.00"),
                "purchase_count": 0,
                "_last_dt": None,
                "purchases": [],
            }
        return grouped[key]

    def _record_purchase(
        customer: Customer | None,
        *,
        source: str,
        reference: str,
        reference_url: str,
        department_name: str,
        qty: int,
        unit_price: Decimal,
        line_total: Decimal,
        status: str,
        purchased_dt: datetime | None,
    ) -> None:
        group = _get_or_create_group(customer)
        group["total_qty"] += qty
        group["total_amount"] += line_total
        group["purchase_count"] += 1
        if purchased_dt is not None and (group["_last_dt"] is None or purchased_dt > group["_last_dt"]):
            group["_last_dt"] = purchased_dt
        group["purchases"].append({
            "source": source,
            "reference": reference,
            "reference_url": reference_url,
            "department": department_name,
            "qty": qty,
            "unit_price": float(unit_price),
            "line_total": float(line_total),
            "status": status,
            "purchased_at": _format_ph_datetime(purchased_dt),
            "_dt": purchased_dt,
        })

    for item, sale, customer, department in sale_rows:
        qty = int(item.qty or 0)
        unit_price = safe_decimal(item.unit_price, "0.00")
        line_total = (
            safe_decimal(item.line_total, "0.00")
            if item.line_total is not None
            else (unit_price * qty)
        )
        _record_purchase(
            customer,
            source="Sale",
            reference=sale.invoice_no or f"Sale #{sale.id}",
            reference_url=url_for("sales.invoice", sale_id=sale.id),
            department_name=department.name if department else "",
            qty=qty,
            unit_price=unit_price,
            line_total=line_total,
            status=(sale.status or "PAID"),
            purchased_dt=sale.created_at,
        )

    for part, device, customer, department in repair_rows:
        qty = int(part.qty or 0)
        unit_price = safe_decimal(part.unit_price, "0.00")
        line_total = (
            safe_decimal(part.line_total, "0.00")
            if part.line_total is not None
            else (unit_price * qty)
        )
        _record_purchase(
            customer,
            source="Repair",
            reference=device.ticket_number or f"Repair #{device.id}",
            reference_url=url_for("repairs.repair_detail", device_id=device.id),
            department_name=department.name if department else "",
            qty=qty,
            unit_price=unit_price,
            line_total=line_total,
            status=(device.status or "Received"),
            purchased_dt=part.created_at or device.created_at,
        )

    groups_list = list(grouped.values())

    if q_lower:
        filtered_groups = []
        for g in groups_list:
            haystack = " ".join([
                g["name"] or "",
                g["business_name"] or "",
                g["customer_code"] or "",
                g["phone"] or "",
                g["email"] or "",
            ]).lower()
            if q_lower in haystack:
                filtered_groups.append(g)
        groups_list = filtered_groups

    groups_list.sort(
        key=lambda g: (
            g["_last_dt"] is not None,
            g["_last_dt"] or datetime.min,
        ),
        reverse=True,
    )

    total_qty = 0
    total_amount = Decimal("0.00")
    total_purchases = 0
    serialized_customers: list[dict[str, Any]] = []

    for g in groups_list:
        g["purchases"].sort(
            key=lambda p: (p["_dt"] is not None, p["_dt"] or datetime.min),
            reverse=True,
        )
        clean_purchases = [
            {k: v for k, v in p.items() if k != "_dt"}
            for p in g["purchases"]
        ]
        total_qty += g["total_qty"]
        total_amount += g["total_amount"]
        total_purchases += g["purchase_count"]

        serialized_customers.append({
            "customer_id": g["customer_id"],
            "customer_code": g["customer_code"],
            "name": g["name"],
            "business_name": g["business_name"],
            "phone": g["phone"],
            "email": g["email"],
            "is_walkin": g["is_walkin"],
            "customer_url": g["customer_url"],
            "total_qty": g["total_qty"],
            "total_amount": float(g["total_amount"]),
            "purchase_count": g["purchase_count"],
            "last_purchased_at": _format_ph_datetime(g["_last_dt"]),
            "purchases": clean_purchases,
        })

    return jsonify({
        "success": True,
        "product": {
            "id": product.id,
            "name": product.name,
            "sku": product.sku or "",
            "category": product.category.name if product.category else "Uncategorized",
            "sell_price": float(safe_decimal(product.sell_price, "0.00")),
            "stock_on_hand": int(product.stock_on_hand or 0),
        },
        "query": q,
        "summary": {
            "customer_count": len(serialized_customers),
            "purchase_count": total_purchases,
            "total_qty": total_qty,
            "total_amount": float(total_amount),
        },
        "customers": serialized_customers,
    })



@inventory_bp.route('/products/<int:product_id>/adjust', methods=['POST'])
@login_required
@roles_required('SUPER_ADMIN')
@require_inventory_edit_enabled
def ajax_adjust_product(product_id):
    data = request.get_json() or {}
    try:
        delta = int(data.get('delta', 0))
    except Exception:
        return jsonify({'success': False, 'message': 'Invalid delta value.'}), 400
    notes = data.get('notes', '')
    p = Product.query.get_or_404(product_id)
    # Only perform a stock adjustment when delta is non-zero.
    if delta != 0:
        try:
            adjust_stock(p, delta, notes=notes)
            db.session.commit()
        except StockError as e:
            db.session.rollback()
            return jsonify({'success': False, 'message': str(e)}), 400

    # If a sell_price was provided, update it independently of stock adjustments.
    sell_price_raw = data.get('sell_price')
    if sell_price_raw is not None and str(sell_price_raw).strip() != '':
        try:
            p.sell_price = safe_decimal(sell_price_raw, "0.00")
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({'success': False, 'message': 'Invalid price format.'}), 400

    return jsonify({'success': True, 'stock': p.stock_on_hand, 'sell_price': float(p.sell_price) if p.sell_price is not None else None})


@inventory_bp.route('/products/add_quick', methods=['POST'])
@login_required
@roles_required('SUPER_ADMIN')
@require_inventory_edit_enabled
def add_product_quick():
    data = request.get_json() or request.form
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'success': False, 'message': 'Product name is required.'}), 400
    category_id = data.get('category_id') or None
    is_service = (data.get('is_service') == 'on') or (data.get('is_service') is True)
    opening_stock = int(data.get('opening_stock') or 0)
    p = Product(
        name=name,
        sku=(data.get('sku') or '').strip() or None,
        category_id=int(category_id) if category_id else None,
        is_service=is_service,
        cost_price=safe_decimal(data.get('cost_price'), '0.00'),
        sell_price=safe_decimal(data.get('sell_price'), '0.00'),
        stock_on_hand=0 if is_service else 0,
        reorder_threshold=int(data.get('reorder_threshold') or 5),
        reorder_to=int(data.get('reorder_to') or 20),
        is_active=True,
    )
    db.session.add(p)
    db.session.flush()

    # Opening stock is a stock-in movement (only if not service)
    if not is_service and opening_stock > 0:
        try:
            stock_in(p, opening_stock, notes='Opening stock')
        except StockError as e:
            db.session.rollback()
            return jsonify({'success': False, 'message': str(e)}), 400

    db.session.commit()
    return jsonify({'success': True, 'product': {'id': p.id, 'name': p.name, 'sku': p.sku, 'stock': p.stock_on_hand, 'category': p.category.name if p.category else None}})


@inventory_bp.route("/categories/<int:category_id>/delete", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN")
@require_inventory_edit_enabled
def delete_category(category_id: int):
    """Delete a category and cascade-delete all associated products.

    - Enforces CSRF when app config enables it
    - Returns JSON for AJAX requests and redirects for normal form posts
    - Restricted to ADMIN role for safety
    - Will delete all products in the category as well
    """
    from flask import current_app, session, request, abort

    # Optional CSRF enforcement (disabled in tests by default)
    if current_app.config.get('WTF_CSRF_ENABLED', True):
        token = (request.form.get('csrf_token') or request.headers.get('X-CSRF-Token'))
        if not token or token != session.get('_csrf_token'):
            abort(403)

    cat = Category.query.get_or_404(category_id)

    try:
        # Count products being deleted for feedback
        product_count = Product.query.filter_by(category_id=cat.id).count()
        
        # Delete all products in this category
        Product.query.filter_by(category_id=cat.id).delete()
        
        # Delete the category itself
        db.session.delete(cat)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        msg = f"Error deleting category: {str(e)}"
        if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'message': msg}), 500
        flash(msg, 'danger')
        return redirect(url_for('inventory.categories'))

    # Success — support AJAX and normal form post
    if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({
            'success': True, 
            'id': cat.id,
            'products_deleted': product_count
        }), 200

    msg = f"Category deleted along with {product_count} product(s)."
    flash(msg, 'success')
    return redirect(url_for('inventory.categories'))


@inventory_bp.route('/categories/add_quick', methods=['POST'])
@login_required
@roles_required('ADMIN', 'SALES')
@require_inventory_edit_enabled
def add_category_quick():
    data = request.get_json() or request.form
    name = (data.get('name') or '').strip()
    if not name:
        return (jsonify({'success': False, 'message': 'Type name is required.'}), 400)

    # case-insensitive check
    exists = Category.query.filter(Category.name.ilike(name)).first()
    if exists:
        return jsonify({'success': True, 'category': {'id': exists.id, 'name': exists.name}})

    c = Category(name=name, is_active=True)
    db.session.add(c)
    db.session.commit()
    return jsonify({'success': True, 'category': {'id': c.id, 'name': c.name}})


@inventory_bp.route('/products/<int:product_id>/delete', methods=['POST'])
@login_required
@roles_required('SUPER_ADMIN')
@require_inventory_edit_enabled
def delete_product(product_id: int):
    from app.models.inventory import StockMovement
    from app.models.repair import RepairPartUsed
    from flask import current_app, session, abort

    # CSRF Check: Crucial for security
    if current_app.config.get('WTF_CSRF_ENABLED', True):
        token = (request.form.get('csrf_token') or request.headers.get('X-CSRF-Token'))
        if not token or token != session.get('_csrf_token'):
            abort(403)
    
    p = Product.query.get_or_404(product_id)
    
    try:
        # PERMANENT DESTRUCTION: Delete all related records first
        # 1. Delete repair parts that used this product
        RepairPartUsed.query.filter_by(product_id=product_id).delete()
        
        # 2. Delete stock movement history
        StockMovement.query.filter_by(product_id=product_id).delete()
        
        # 3. Now delete the product record
        db.session.delete(p)
        db.session.commit()
        
        if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': True, 'message': 'Product and all related records permanently deleted.'}), 200
        
        flash('Product and all related records permanently deleted.', 'success')
    except Exception as e:
        db.session.rollback()
        msg = f'Error deleting product: {str(e)}'
        if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'message': msg}), 500
        flash(msg, 'danger')
    
    return redirect(url_for('inventory.products'))


@inventory_bp.route('/products/bulk-delete', methods=['POST'])
@login_required
@roles_required('SUPER_ADMIN')
@require_inventory_edit_enabled
def bulk_delete_products():
    """Delete multiple products at once.
    
    Expects JSON payload with 'product_ids' list and optional 'csrf_token'.
    Enforces CSRF protection when enabled.
    """
    from app.models.inventory import StockMovement
    from flask import current_app, session, abort

    # Extract data first
    data = request.get_json() or {}
    
    # Optional CSRF enforcement - check multiple sources
    if current_app.config.get('WTF_CSRF_ENABLED', True):
        # Try to get token from header first, then JSON body
        token = request.headers.get('X-CSRF-Token') or data.get('csrf_token')
        session_token = session.get('_csrf_token')
        
        if not token or not session_token or token != session_token:
            app.logger.warning(
                f'CSRF validation failed: token={bool(token)}, '
                f'session_token={bool(session_token)}, match={token == session_token if token and session_token else None}'
            )
            abort(403)
    
    product_ids = data.get('product_ids', [])

    if not product_ids or not isinstance(product_ids, list):
        return jsonify({'success': False, 'message': 'Invalid product_ids'}), 400

    # Convert to integers and validate
    try:
        product_ids = [int(pid) for pid in product_ids]
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'Invalid product IDs'}), 400

    try:
        from app.models.repair import RepairPartUsed
        
        # Delete all related records first
        # 1. Delete repair parts that used these products
        RepairPartUsed.query.filter(RepairPartUsed.product_id.in_(product_ids)).delete(synchronize_session=False)
        
        # 2. Delete stock movements for all products
        StockMovement.query.filter(StockMovement.product_id.in_(product_ids)).delete(synchronize_session=False)
        
        # 3. Delete all specified products
        deleted_count = Product.query.filter(Product.id.in_(product_ids)).delete(synchronize_session=False)
        db.session.commit()

        return jsonify({
            'success': True, 
            'message': f'Successfully deleted {deleted_count} product(s) and all related records.',
            'deleted_count': deleted_count
        }), 200
        
    except Exception as e:
        db.session.rollback()
        msg = f'Error deleting products: {str(e)}'
        app.logger.error(f'Bulk delete error: {msg}')
        return jsonify({'success': False, 'message': msg}), 500





@inventory_bp.route("/products/add", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN")
@require_inventory_edit_enabled
def add_product():
    categories = Category.query.filter_by(is_active=True).order_by(Category.name).all()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("Product name is required.", "danger")
            return redirect(url_for("inventory.add_product"))

        category_id = request.form.get("category_id") or None
        is_service = request.form.get("is_service") == "on"

        cost_price = safe_decimal(request.form.get("cost_price"), "0.00")
        sell_price = safe_decimal(request.form.get("sell_price"), "0.00")
        opening_stock = int(request.form.get("opening_stock") or 0)

        p = Product(
            name=name,
            sku=(request.form.get("sku") or "").strip() or None,
            category_id=int(category_id) if category_id else None,
            is_service=is_service,
            cost_price=cost_price,
            sell_price=sell_price,
            stock_on_hand=0 if is_service else 0,
            reorder_threshold=int(request.form.get('reorder_threshold') or 5),
            reorder_to=int(request.form.get('reorder_to') or 20),
            is_active=True,
        )

        db.session.add(p)
        db.session.flush()

        # Opening stock is a stock-in movement (only if not service)
        if not is_service and opening_stock > 0:
            try:
                stock_in(p, opening_stock, notes="Opening stock")
            except StockError as e:
                db.session.rollback()
                flash(str(e), "danger")
                return redirect(url_for("inventory.add_product"))

        db.session.commit()
        flash("Product added successfully!", "success")
        return redirect(url_for("inventory.products"))

    return render_template("inventory/add_product.html", categories=categories)


@inventory_bp.route('/products/<int:product_id>/edit', methods=['GET', 'POST'])
@login_required
@roles_required('ADMIN', 'SALES')
@require_inventory_edit_enabled
def edit_product(product_id: int):
    p = Product.query.get_or_404(product_id)
    categories = Category.query.filter_by(is_active=True).order_by(Category.name).all()

    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        if not name:
            flash('Product name is required.', 'danger')
            return redirect(url_for('inventory.edit_product', product_id=product_id))

        # Update all fields
        p.name = name
        p.sku = (request.form.get('sku') or '').strip() or None
        p.is_service = request.form.get('is_service') == 'on'
        
        cat_val = request.form.get('category_id') or ''
        p.category_id = int(cat_val) if cat_val.isdigit() else None
        
        # Financials and thresholds
        p.cost_price = safe_decimal(request.form.get('cost_price'), "0.00")
        p.sell_price = safe_decimal(request.form.get('sell_price'), "0.00")
        p.reorder_threshold = int(request.form.get('reorder_threshold') or 5)
        p.reorder_to = int(request.form.get('reorder_to') or 20)

        try:
            db.session.commit()
            flash('Product updated successfully!', 'success')
            return redirect(url_for('inventory.products'))
        except Exception as e:
            db.session.rollback()
            flash(f'Error updating product: {str(e)}', 'danger')
    
    return render_template('inventory/add_product.html', categories=categories, product=p)

# Note: ajax_adjust_product is already mostly correct, 
# ensure it returns 'stock' so the JS can update the UI.


@inventory_bp.route("/stock-in", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN")
@require_inventory_edit_enabled
def stock_in_page():
    products_list = Product.query.filter_by(is_active=True, is_service=False).order_by(Product.name).all()
    selected_product_id = request.args.get('product_id', type=int)

    if request.method == "POST":
        try:
            product_id_val = request.form.get("product_id")
            if not product_id_val:
                flash("Please select a product.", "danger")
                return redirect(url_for("inventory.stock_in_page"))
            product_id = int(product_id_val)
        except Exception:
            flash("Please select a valid product.", "danger")
            return redirect(url_for("inventory.stock_in_page"))

        qty = int(request.form.get("qty") or 0)
        notes = (request.form.get("notes") or "").strip()

        product = Product.query.get_or_404(product_id)

        try:
            stock_in(product, qty, notes=notes)
            db.session.commit()
            flash("Stock updated successfully!", "success")
        except StockError as e:
            db.session.rollback()
            flash(str(e), "danger")

        return redirect(url_for("inventory.stock_in_page"))

    return render_template("inventory/stock_in.html", products=products_list, selected_product_id=selected_product_id)


@inventory_bp.route("/adjust-stock", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN")
@require_inventory_edit_enabled
def adjust_stock_page():
    products_list = Product.query.filter_by(is_active=True, is_service=False).order_by(Product.name).all()
    selected_product_id = request.args.get('product_id', type=int)

    if request.method == "POST":
        try:
            product_id_val = request.form.get("product_id")
            if not product_id_val:
                flash("Please select a product.", "danger")
                return redirect(url_for("inventory.adjust_stock_page"))
            product_id = int(product_id_val)
        except Exception:
            flash("Please select a valid product.", "danger")
            return redirect(url_for("inventory.adjust_stock_page"))

        product = Product.query.get_or_404(product_id)

        # Adjust stock only when a non-zero delta is provided
        delta = int(request.form.get("delta") or 0)
        notes = (request.form.get("notes") or "").strip()

        if delta != 0:
            try:
                adjust_stock(product, delta, notes=notes)
            except StockError as e:
                db.session.rollback()
                flash(str(e), "danger")
                return redirect(url_for("inventory.adjust_stock_page", product_id=product_id))

        # Adjust price if provided (allow price-only updates)
        new_price = (request.form.get("sell_price") or "").strip()
        if new_price:
            try:
                product.sell_price = safe_decimal(new_price, "0.00")
            except Exception:
                db.session.rollback()
                flash("Invalid price format.", "danger")
                return redirect(url_for("inventory.adjust_stock_page", product_id=product_id))

        try:
            db.session.commit()
            flash("Product updated successfully!", "success")
        except Exception as e:
            db.session.rollback()
            flash(f"Error updating product: {str(e)}", "danger")

        return redirect(url_for("inventory.adjust_stock_page", product_id=product_id))

    return render_template("inventory/adjust_stock.html", products=products_list, selected_product_id=selected_product_id)


@inventory_bp.route("/categories", methods=["GET", "POST"])
@login_required
@roles_required("ADMIN", "SALES")
@require_inventory_edit_enabled
def categories():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("Category name is required.", "danger")
            return redirect(url_for("inventory.categories"))

        exists = Category.query.filter_by(name=name).first()
        if exists:
            flash("Category already exists.", "warning")
            return redirect(url_for("inventory.categories"))

        db.session.add(Category(name=name, is_active=True))
        db.session.commit()
        flash("Category added.", "success")
        return redirect(url_for("inventory.categories"))

    cats = Category.query.order_by(Category.name).all()
    return render_template("inventory/categories.html", categories=cats)


@inventory_bp.route("/categories/<int:category_id>/disable", methods=["POST"])
@login_required
@roles_required("ADMIN", "SALES")
@require_inventory_edit_enabled
def disable_category(category_id: int):
    cat = Category.query.get_or_404(category_id)
    cat.is_active = False
    db.session.commit()
    flash("Category disabled.", "success")
    return redirect(url_for("inventory.categories"))