"""
Core routes (dashboard, settings, etc.)
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from flask import render_template, redirect, url_for, flash, request, jsonify
from flask_login import login_required, current_user
from sqlalchemy import and_, func, or_, text
from sqlalchemy.orm import joinedload

from app.blueprints.core import core_bp
from app.services.authz import admin_required
from app.models.settings import Setting
from app.models.repair import Device, RepairPartUsed, Technician
from app.models.sales import Sale, SaleItem
from app.models.inventory import Product
from app.services.feature_flags import get_all_feature_flags
from app.services.financial_reconciliation import FinancialReconciliation
from app.services.report_service import get_ph_date
from app.extensions import db


@core_bp.route('/health')
def health():
    """Health check endpoint for monitoring and load balancers"""
    try:
        # Check database connection
        db.session.execute(text('SELECT 1'))
        return jsonify({'status': 'healthy', 'message': 'Application is running'}), 200
    except Exception as e:
        return jsonify({'status': 'unhealthy', 'message': str(e)}), 503


def _build_dashboard_analytics(days_back: int) -> dict[str, Any]:
    """Build sales graph series, KPI summaries, and report tables for the dashboard."""
    allowed_days = (7, 14, 30, 60, 90)
    if days_back not in allowed_days:
        days_back = 30

    today_ph = get_ph_date()
    end_date = today_ph
    start_date = end_date - timedelta(days=days_back - 1)

    prev_end = start_date - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days_back - 1)

    # Current period cash receipts (POS Sales + Repair Payments)
    sales_rev, sales_txn_count, sales_records = FinancialReconciliation.get_sales_revenue_received(
        start_date, end_date
    )
    repair_rev, repair_txn_count, repair_records = FinancialReconciliation.get_repair_revenue_received(
        start_date, end_date
    )
    total_revenue = sales_rev + repair_rev
    total_transactions = sales_txn_count + repair_txn_count
    avg_transaction = (total_revenue / total_transactions) if total_transactions > 0 else Decimal("0.00")

    # Previous period revenue for % comparison badge
    prev_total_rev, _, _ = FinancialReconciliation.get_total_revenue_received(prev_start, prev_end)
    if prev_total_rev > 0:
        revenue_change_pct = float(((total_revenue - prev_total_rev) / prev_total_rev) * Decimal("100"))
    elif total_revenue > 0:
        revenue_change_pct = 100.0
    else:
        revenue_change_pct = 0.0

    # Today's revenue received
    today_sales_rev, today_sales_cnt, _ = FinancialReconciliation.get_sales_revenue_received(today_ph, today_ph)
    today_repair_rev, today_repair_cnt, _ = FinancialReconciliation.get_repair_revenue_received(today_ph, today_ph)
    today_revenue = today_sales_rev + today_repair_rev
    today_transactions = today_sales_cnt + today_repair_cnt

    # Daily revenue series across every calendar day in range (smooth continuous chart)
    daily_map: dict[date, dict[str, Any]] = {}
    cursor = start_date
    while cursor <= end_date:
        daily_map[cursor] = {
            "date": cursor.isoformat(),
            "label": cursor.strftime("%b %d"),
            "sales": 0.0,
            "repairs": 0.0,
            "total": 0.0,
            "count": 0,
        }
        cursor += timedelta(days=1)

    for rec in sales_records:
        paid_dt = rec.get("paid_at")
        key = paid_dt if isinstance(paid_dt, date) else (paid_dt.date() if paid_dt else None)
        if key in daily_map:
            amt = float(rec.get("amount") or 0.0)
            daily_map[key]["sales"] += amt
            daily_map[key]["total"] += amt
            daily_map[key]["count"] += 1

    for rec in repair_records:
        paid_dt = rec.get("paid_at")
        key = paid_dt if isinstance(paid_dt, date) else (paid_dt.date() if paid_dt else None)
        if key in daily_map:
            amt = float(rec.get("amount") or 0.0)
            daily_map[key]["repairs"] += amt
            daily_map[key]["total"] += amt
            daily_map[key]["count"] += 1

    daily_series = [
        {
            "date": row["date"],
            "label": row["label"],
            "sales": round(row["sales"], 2),
            "repairs": round(row["repairs"], 2),
            "total": round(row["total"], 2),
            "count": row["count"],
        }
        for _, row in sorted(daily_map.items())
    ]

    # Payment method breakdown
    raw_payment_breakdown = FinancialReconciliation.get_payment_breakdown(start_date, end_date)
    payment_total_all = sum(float(v.get("total") or 0.0) for v in raw_payment_breakdown.values())
    payment_methods = []
    for method, info in sorted(
        raw_payment_breakdown.items(),
        key=lambda item: float(item[1].get("total") or 0.0),
        reverse=True,
    ):
        amt = float(info.get("total") or 0.0)
        pct = (amt / payment_total_all * 100.0) if payment_total_all > 0 else 0.0
        payment_methods.append({
            "method": method or "Other",
            "count": int(info.get("count") or 0),
            "total": round(amt, 2),
            "pct": round(pct, 1),
        })

    # Outstanding receivables summary
    outstanding = FinancialReconciliation.get_outstanding_by_status()
    sales_outstanding = Decimal(str(outstanding.get("sales_balance_due") or 0))
    repairs_outstanding = Decimal(str(outstanding.get("repairs_balance_due") or 0))
    total_outstanding = sales_outstanding + repairs_outstanding

    # Top selling products in period (POS sales items + repair parts used)
    start_dt = datetime.combine(start_date, datetime.min.time())
    product_stats: dict[str, dict[str, Any]] = {}

    sale_items = (
        db.session.query(SaleItem)
        .join(Sale, SaleItem.sale_id == Sale.id)
        .options(joinedload(SaleItem.product))  # type: ignore[arg-type]
        .filter(
            Sale.created_at >= start_dt,
            SaleItem.revoked_at.is_(None),
            or_(Sale.status.is_(None), ~func.upper(Sale.status).in_(["VOID", "DRAFT"])),
        )
        .all()
    )
    for item in sale_items:
        pname = item.product.name if item.product else "Unknown Product"
        if pname not in product_stats:
            product_stats[pname] = {"name": pname, "qty": 0, "amount": 0.0}
        product_stats[pname]["qty"] += int(item.qty or 0)
        product_stats[pname]["amount"] += float(item.line_total or 0)

    repair_parts = (
        db.session.query(RepairPartUsed)
        .join(Device, RepairPartUsed.device_id == Device.id)
        .options(joinedload(RepairPartUsed.product))  # type: ignore[arg-type]
        .filter(
            or_(
                RepairPartUsed.created_at >= start_dt,
                and_(
                    Device.actual_completion.isnot(None),
                    Device.actual_completion >= start_date,
                ),
            )
        )
        .all()
    )
    for part in repair_parts:
        pname = part.product.name if part.product else "Unknown Part"
        if pname not in product_stats:
            product_stats[pname] = {"name": pname, "qty": 0, "amount": 0.0}
        product_stats[pname]["qty"] += int(part.qty or 0)
        product_stats[pname]["amount"] += float(part.line_total or 0)

    top_products = sorted(
        product_stats.values(),
        key=lambda x: (x["amount"], x["qty"]),
        reverse=True,
    )[:8]
    max_product_amount = max((p["amount"] for p in top_products), default=0.0)
    for p in top_products:
        p["amount"] = round(p["amount"], 2)
        p["bar_pct"] = round((p["amount"] / max_product_amount * 100.0), 1) if max_product_amount > 0 else 0.0

    # Recent transactions (combine sales + repair payment records, newest first)
    recent_transactions: list[dict[str, Any]] = []
    for rec in sales_records:
        paid_full = rec.get("paid_at_full")
        paid_dt = rec.get("paid_at")
        sort_dt = paid_full if isinstance(paid_full, datetime) else (
            datetime.combine(paid_dt, datetime.min.time()) if isinstance(paid_dt, date) else datetime.min
        )
        sale_id = rec.get("sale_id")
        recent_transactions.append({
            "source": "Sale",
            "reference": rec.get("invoice_no") or f"Sale #{sale_id}",
            "url": url_for("sales.invoice", sale_id=sale_id) if sale_id else "#",
            "customer": rec.get("customer") or "Walk-in",
            "method": rec.get("method") or "Cash",
            "amount": round(float(rec.get("amount") or 0.0), 2),
            "date_label": sort_dt.strftime("%b %d, %Y") if sort_dt != datetime.min else "—",
            "_sort_dt": sort_dt,
        })

    for rec in repair_records:
        paid_full = rec.get("paid_at_full")
        paid_dt = rec.get("paid_at")
        sort_dt = paid_full if isinstance(paid_full, datetime) else (
            datetime.combine(paid_dt, datetime.min.time()) if isinstance(paid_dt, date) else datetime.min
        )
        device_id = rec.get("device_id")
        recent_transactions.append({
            "source": "Repair",
            "reference": rec.get("ticket_no") or f"Repair #{device_id}",
            "url": url_for("repairs.repair_detail", device_id=device_id) if device_id else "#",
            "customer": rec.get("customer") or "Walk-in",
            "method": rec.get("method") or "Cash",
            "amount": round(float(rec.get("amount") or 0.0), 2),
            "date_label": sort_dt.strftime("%b %d, %Y") if sort_dt != datetime.min else "—",
            "_sort_dt": sort_dt,
        })

    recent_transactions.sort(key=lambda r: r["_sort_dt"], reverse=True)
    recent_transactions = [
        {k: v for k, v in r.items() if k != "_sort_dt"}
        for r in recent_transactions[:10]
    ]

    # Inventory low-stock count & active repair count for quick report context
    try:
        low_count = Product.query.filter(
            Product.is_active == True,
            Product.stock_on_hand <= Product.reorder_threshold,
        ).count()
    except Exception:
        low_count = 0

    try:
        active_repairs_count = Device.query.filter(
            Device.is_archived == False,
            ~Device.status.in_(["Completed", "Cancelled", "Pulled out"]),
        ).count()
    except Exception:
        active_repairs_count = 0

    total_rev_float = float(total_revenue)
    sales_share_pct = round((float(sales_rev) / total_rev_float * 100.0), 1) if total_rev_float > 0 else 0.0
    repairs_share_pct = round((float(repair_rev) / total_rev_float * 100.0), 1) if total_rev_float > 0 else 0.0

    return {
        "days_back": days_back,
        "start_date_label": start_date.strftime("%b %d, %Y"),
        "end_date_label": end_date.strftime("%b %d, %Y"),
        "total_revenue": round(total_rev_float, 2),
        "sales_revenue": round(float(sales_rev), 2),
        "repair_revenue": round(float(repair_rev), 2),
        "sales_share_pct": sales_share_pct,
        "repairs_share_pct": repairs_share_pct,
        "revenue_change_pct": round(revenue_change_pct, 1),
        "today_revenue": round(float(today_revenue), 2),
        "today_transactions": today_transactions,
        "total_transactions": total_transactions,
        "sales_txn_count": sales_txn_count,
        "repair_txn_count": repair_txn_count,
        "avg_transaction": round(float(avg_transaction), 2),
        "total_outstanding": round(float(total_outstanding), 2),
        "sales_outstanding": round(float(sales_outstanding), 2),
        "repairs_outstanding": round(float(repairs_outstanding), 2),
        "daily_series": daily_series,
        "payment_methods": payment_methods,
        "top_products": top_products,
        "recent_transactions": recent_transactions,
        "low_count": low_count,
        "active_repairs_count": active_repairs_count,
    }


@core_bp.route('/')
@core_bp.route('/dashboard')
@login_required
def dashboard():
    """Main sales analytics and reports dashboard"""
    days_back = request.args.get('days', 30, type=int)
    analytics = _build_dashboard_analytics(days_back)
    return render_template('core/dashboard.html', **analytics)


@core_bp.route('/settings', methods=['GET', 'POST'])
@admin_required
def settings():
    """Admin settings page for feature flags and technician management"""
    if request.method == 'POST':
        # Update POS_ENABLED
        pos_enabled = request.form.get('pos_enabled') == 'on'
        Setting.set_value('POS_ENABLED', 'true' if pos_enabled else 'false')
        
        # Update SALES_CAN_EDIT_INVENTORY
        sales_edit_inv = request.form.get('sales_can_edit_inventory') == 'on'
        Setting.set_value('SALES_CAN_EDIT_INVENTORY', 'true' if sales_edit_inv else 'false')
        
        # Update TECH_CAN_VIEW_DETAILS
        tech_view_details = request.form.get('tech_can_view_details') == 'on'
        Setting.set_value('TECH_CAN_VIEW_DETAILS', 'true' if tech_view_details else 'false')
        
        flash('Settings updated successfully.', 'success')
        return redirect(url_for('core.settings'))
    
    # Get current feature flags
    flags = get_all_feature_flags()
    
    # Get technicians for management
    technicians = Technician.query.order_by(Technician.name).all()
    
    return render_template('core/settings.html', flags=flags, technicians=technicians)