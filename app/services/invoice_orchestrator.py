from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import Invoice, Order, OrderStatusEnum
from app.services.ai_guardrails import AIOrderAuditResult, DeterministicInvoiceValidator


async def issue_logo_invoice_safely(
    db: Session,
    order: Order,
    ai_audit: AIOrderAuditResult | None = None,
) -> Invoice:
    idem_key = DeterministicInvoiceValidator.generate_idempotency_key(
        order.marketplace.value, order.external_order_id
    )
    existing_invoice = db.scalar(select(Invoice).where(Invoice.idempotency_key == idem_key))
    if existing_invoice:
        return existing_invoice

    raw_items = [
        {
            "sku": item.sku,
            "product_name": item.product_name,
            "quantity": item.quantity,
            "unit_price_gross": item.unit_price_gross,
            "vat_rate": item.vat_rate,
        }
        for item in order.items
    ]
    verified = DeterministicInvoiceValidator.validate_and_build_invoice(
        marketplace=order.marketplace.value,
        external_order_id=order.external_order_id,
        declared_order_total=Decimal(str(order.total_amount)),
        raw_items=raw_items,
        ai_audit=ai_audit,
    )

    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            f"{settings.LOGO_API_URL}/integrationInvoices",
            headers={"Authorization": f"Bearer {settings.LOGO_API_KEY}"},
            json={
                "externalReference": verified.idempotency_key[:32],
                "customerName": order.customer_name,
                "taxNumber": order.tax_number or "11111111111",
                "netAmount": float(verified.net_total),
                "vatAmount": float(verified.vat_total),
                "grossAmount": float(verified.gross_total),
                "lines": [item.model_dump(mode="json") for item in verified.items],
            },
        )
        response.raise_for_status()
        logo_data = response.json()

    invoice = Invoice(
        order_id=order.id,
        idempotency_key=verified.idempotency_key,
        logo_invoice_id=str(logo_data.get("id", "")),
        logo_uuid=logo_data.get("uuId"),
        net_amount=verified.net_total,
        vat_amount=verified.vat_total,
        gross_amount=verified.gross_total,
    )
    order.status = OrderStatusEnum.INVOICED
    db.add(invoice)
    db.commit()
    db.refresh(invoice)
    return invoice
