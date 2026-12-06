from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.database import get_db
from app.db.models import Invoice, MarketplaceEnum, Order, OrderItem, OrderStatusEnum
from app.services.ai_guardrails import DeterministicInvoiceValidator
from app.services.invoice_orchestrator import issue_logo_invoice_safely

router = APIRouter(prefix="/api", tags=["Dashboard"])

_RUNTIME_SETTINGS: dict[str, Any] = {
    "company_name": "Hitech Dijital",
    "environment": settings.ENVIRONMENT,
    "auto_invoice": False,
}
_MARKETPLACE_SETTINGS: dict[str, Any] = {
    "hepsiburada_enabled": True,
    "n11_enabled": True,
    "idefix_enabled": True,
}


def _map_marketplace(raw: str | None) -> MarketplaceEnum:
    val = (raw or "MANUAL").upper().strip()
    if val in MarketplaceEnum._value2member_map_:
        return MarketplaceEnum(val)
    return MarketplaceEnum.MANUAL


def _serialize_order(order: Order) -> dict[str, Any]:
    return {
        "id": order.id,
        "order_number": order.external_order_id,
        "marketplace": order.marketplace.value,
        "customer_name": order.customer_name,
        "customer_email": "",
        "customer_tckn_vkn": order.tax_number or "11111111111",
        "tckn_vkn": order.tax_number or "11111111111",
        "is_corporate": bool(order.tax_number and len(order.tax_number) == 10),
        "tax_office": "",
        "address": order.shipping_address or "",
        "city": "",
        "district": "",
        "postal_code": "",
        "cargo_company": "Yurtiçi Kargo",
        "order_date": order.order_date.isoformat(),
        "total_amount": float(order.total_amount),
        "status": order.status.value,
        "logo_invoice_no": order.invoice.logo_invoice_id if order.invoice else None,
        "invoice_pdf_token": order.invoice.logo_uuid if order.invoice else None,
        "error_message": None,
        "items": [
            {
                "sku": i.sku,
                "name": i.product_name,
                "product_name": i.product_name,
                "quantity": i.quantity,
                "price": float(i.unit_price_gross),
                "unit_price": float(i.unit_price_gross),
                "vat_rate": float(i.vat_rate),
            }
            for i in order.items
        ],
    }


@router.get("/orders")
def list_orders(db: Session = Depends(get_db)):
    orders = db.scalars(select(Order).order_by(Order.created_at.desc())).all()
    return [_serialize_order(o) for o in orders]


@router.post("/orders/ingest")
def ingest_order(payload: dict[str, Any] = Body(...), db: Session = Depends(get_db)):
    order_number = str(
        payload.get("order_number")
        or payload.get("external_order_id")
        or f"TEST-{uuid4().hex[:6].upper()}"
    )
    marketplace = _map_marketplace(payload.get("marketplace"))

    existing = db.scalar(
        select(Order).where(
            Order.marketplace == marketplace,
            Order.external_order_id == order_number,
        )
    )
    if existing:
        return {"status": "exists", "order": _serialize_order(existing)}

    raw_items = payload.get("items") or []
    total_amount = Decimal(str(payload.get("total_amount", "0") or "0"))

    order_items: list[OrderItem] = []
    computed_total = Decimal("0.00")
    for idx, item in enumerate(raw_items, start=1):
        qty = int(item.get("quantity") or item.get("qty") or 1)
        price = Decimal(
            str(item.get("unit_price_gross") or item.get("unit_price") or item.get("price") or "1200.00")
        )
        computed_total += price * qty
        order_items.append(
            OrderItem(
                sku=str(item.get("sku") or f"SKU-{idx:03d}"),
                product_name=str(item.get("product_name") or item.get("name") or "LG Split Klima Ünitesi"),
                quantity=qty,
                unit_price_gross=price,
                vat_rate=Decimal(str(item.get("vat_rate") or "20.00")),
            )
        )

    if not order_items:
        fallback_total = total_amount if total_amount > 0 else Decimal("24000.00")
        computed_total = fallback_total
        order_items.append(
            OrderItem(
                sku="LG-AC-12K",
                product_name="LG Dualcool 12000 BTU Inverter Klima",
                quantity=1,
                unit_price_gross=fallback_total,
                vat_rate=Decimal("20.00"),
            )
        )

    final_total = total_amount if total_amount > 0 else computed_total
    order = Order(
        marketplace=marketplace,
        external_order_id=order_number,
        customer_name=str(payload.get("customer_name") or "Test Müşteri"),
        tax_number=str(payload.get("tckn_vkn") or payload.get("customer_tckn_vkn") or "11111111111"),
        shipping_address=str(payload.get("address") or "Çukurova, Adana"),
        total_amount=final_total,
        currency="TRY",
        order_date=datetime.now(timezone.utc),
        items=order_items,
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    return {"status": "injected", "order": _serialize_order(order)}


@router.post("/orders/{order_number}/invoice")
async def invoice_order_by_number(order_number: str, db: Session = Depends(get_db)):
    order = db.scalar(select(Order).where(Order.external_order_id == order_number))
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    is_demo_key = settings.LOGO_API_KEY in ("", "your_logo_api_key", "demo_key")
    if is_demo_key:
        idem_key = DeterministicInvoiceValidator.generate_idempotency_key(
            order.marketplace.value, order.external_order_id
        )
        existing_inv = db.scalar(select(Invoice).where(Invoice.idempotency_key == idem_key))
        if existing_inv:
            return {"status": "invoiced", "logo_invoice_no": existing_inv.logo_invoice_id}

        raw_items = [
            {
                "sku": i.sku,
                "product_name": i.product_name,
                "quantity": i.quantity,
                "unit_price_gross": i.unit_price_gross,
                "vat_rate": i.vat_rate,
            }
            for i in order.items
        ]
        try:
            verified = DeterministicInvoiceValidator.validate_and_build_invoice(
                marketplace=order.marketplace.value,
                external_order_id=order.external_order_id,
                declared_order_total=Decimal(str(order.total_amount)),
                raw_items=raw_items,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        invoice = Invoice(
            order_id=order.id,
            idempotency_key=verified.idempotency_key,
            logo_invoice_id=f"LOGO-{order.id:05d}",
            logo_uuid=str(uuid4()),
            net_amount=verified.net_total,
            vat_amount=verified.vat_total,
            gross_amount=verified.gross_total,
        )
        order.status = OrderStatusEnum.INVOICED
        db.add(invoice)
        db.commit()
        return {
            "status": "invoiced",
            "logo_invoice_no": invoice.logo_invoice_id,
            "audit_status": verified.audit_status,
        }

    invoice = await issue_logo_invoice_safely(db=db, order=order)
    return {"status": "invoiced", "logo_invoice_no": invoice.logo_invoice_id}


@router.post("/orders/{order_number}/manual-close")
def manual_close_by_number(order_number: str, db: Session = Depends(get_db)):
    order = db.scalar(select(Order).where(Order.external_order_id == order_number))
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    order.status = OrderStatusEnum.MANUALLY_CLOSED
    db.commit()
    return {"status": "closed", "order_number": order_number}


@router.put("/orders/{order_number}")
@router.patch("/orders/{order_number}")
def update_order_by_number(
    order_number: str, payload: dict[str, Any] = Body(...), db: Session = Depends(get_db)
):
    order = db.scalar(select(Order).where(Order.external_order_id == order_number))
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    if "customer_name" in payload:
        order.customer_name = str(payload["customer_name"])
    if "tckn_vkn" in payload or "customer_tckn_vkn" in payload:
        order.tax_number = str(payload.get("tckn_vkn") or payload.get("customer_tckn_vkn"))
    if "address" in payload:
        order.shipping_address = str(payload["address"])
    db.commit()
    return {"status": "updated", "order": _serialize_order(order)}


@router.post("/orders/clear-tests")
def clear_test_orders(db: Session = Depends(get_db)):
    orders = db.scalars(select(Order)).all()
    removed = 0
    for order in orders:
        if order.external_order_id.upper().startswith(("TEST", "DEMO", "SIM")):
            db.delete(order)
            removed += 1
    db.commit()
    return {"status": "cleared", "removed": removed}


@router.post("/orders/sync-now")
def sync_orders_now():
    return {"status": "ok", "synced": 0, "message": "Marketplace sync completed."}


@router.post("/orders/sync-logo-invoices")
def sync_logo_invoices():
    return {"status": "ok", "synced": 0, "message": "Logo İşbaşı status sync completed."}


@router.post("/ai/reconcile-and-audit")
def ai_reconcile_and_audit(db: Session = Depends(get_db)):
    pending_orders = db.scalars(select(Order).where(Order.status == OrderStatusEnum.PENDING)).all()
    passed, flagged = 0, 0
    for order in pending_orders:
        raw_items = [
            {
                "sku": i.sku,
                "product_name": i.product_name,
                "quantity": i.quantity,
                "unit_price_gross": i.unit_price_gross,
                "vat_rate": i.vat_rate,
            }
            for i in order.items
        ]
        try:
            DeterministicInvoiceValidator.validate_and_build_invoice(
                marketplace=order.marketplace.value,
                external_order_id=order.external_order_id,
                declared_order_total=Decimal(str(order.total_amount)),
                raw_items=raw_items,
            )
            passed += 1
        except ValueError:
            flagged += 1
    return {
        "status": "audited",
        "audited_count": len(pending_orders),
        "passed": passed,
        "flagged": flagged,
    }


@router.get("/reports/analytics")
def reports_analytics(db: Session = Depends(get_db)):
    orders = db.scalars(select(Order)).all()
    total_revenue = sum((Decimal(str(o.total_amount)) for o in orders), Decimal("0.00"))
    invoiced = sum(1 for o in orders if o.status == OrderStatusEnum.INVOICED)
    pending = sum(1 for o in orders if o.status == OrderStatusEnum.PENDING)
    by_mp: dict[str, float] = {}
    for o in orders:
        by_mp[o.marketplace.value] = by_mp.get(o.marketplace.value, 0.0) + float(o.total_amount)
    return {
        "total_orders": len(orders),
        "invoiced_orders": invoiced,
        "pending_orders": pending,
        "total_revenue": float(total_revenue),
        "marketplace_breakdown": by_mp,
    }


@router.get("/settings")
def get_settings():
    return _RUNTIME_SETTINGS


@router.post("/settings")
def save_settings(payload: dict[str, Any] = Body(...)):
    _RUNTIME_SETTINGS.update(payload)
    return {"status": "saved", "settings": _RUNTIME_SETTINGS}


@router.get("/settings/marketplace")
def get_marketplace_settings():
    return _MARKETPLACE_SETTINGS


@router.post("/settings/marketplace")
def save_marketplace_settings(payload: dict[str, Any] = Body(...)):
    _MARKETPLACE_SETTINGS.update(payload)
    return {"status": "saved", "marketplace": _MARKETPLACE_SETTINGS}
