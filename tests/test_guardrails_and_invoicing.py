from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
import respx

from app.core.config import settings
from app.db.models import Invoice, MarketplaceEnum, Order, OrderItem, OrderStatusEnum
from app.services.ai_guardrails import (
    AIItemClassification,
    AIOrderAuditResult,
    DeterministicInvoiceValidator,
)
from app.services.invoice_orchestrator import issue_logo_invoice_safely


def test_vat_calculation_and_ai_verified_flow():
    raw_items = [
        {
            "sku": "LG-AC-12000",
            "product_name": "LG Dualcool Split Klima 12000 BTU",
            "quantity": 1,
            "unit_price_gross": Decimal("24000.00"),
            "vat_rate": Decimal("20.00"),
        }
    ]
    ai_audit = AIOrderAuditResult(
        items=[
            AIItemClassification(
                sku="LG-AC-12000",
                normalized_product_name="LG Dualcool Inverter Klima 12000 BTU",
                suggested_vat_rate="20.00",
                category_code="HVAC_SPLIT",
                anomaly_detected=False,
                confidence_score=0.96,
            )
        ],
        requires_human_review=False,
    )

    result = DeterministicInvoiceValidator.validate_and_build_invoice(
        marketplace="HEPSIBURADA",
        external_order_id="HB-998877",
        declared_order_total=Decimal("24000.00"),
        raw_items=raw_items,
        ai_audit=ai_audit,
    )

    assert result.audit_status == "AI_VERIFIED"
    assert result.net_total == Decimal("20000.00")
    assert result.vat_total == Decimal("4000.00")
    assert result.gross_total == Decimal("24000.00")


def test_low_confidence_ai_triggers_deterministic_fallback():
    raw_items = [
        {
            "sku": "COPPER-PIPE-5M",
            "product_name": "Bakır Klima Tesisat Borusu 5m",
            "quantity": 2,
            "unit_price_gross": Decimal("600.00"),
            "vat_rate": Decimal("20.00"),
        }
    ]
    low_conf_ai = AIOrderAuditResult(
        items=[
            AIItemClassification(
                sku="COPPER-PIPE-5M",
                normalized_product_name="Bilinmeyen Parça",
                suggested_vat_rate="1.00",
                category_code="MISC_ITEM",
                anomaly_detected=True,
                anomaly_reason="Low confidence VAT guess",
                confidence_score=0.42,
            )
        ],
        requires_human_review=False,
    )

    result = DeterministicInvoiceValidator.validate_and_build_invoice(
        marketplace="N11",
        external_order_id="N11-445566",
        declared_order_total=Decimal("1200.00"),
        raw_items=raw_items,
        ai_audit=low_conf_ai,
    )

    assert result.audit_status == "RULE_FALLBACK_VERIFIED"
    assert result.items[0].vat_rate == Decimal("20.00")
    assert result.net_total == Decimal("1000.00")
    assert result.vat_total == Decimal("200.00")


def test_financial_mismatch_raises_guardrail_error():
    raw_items = [
        {
            "sku": "VALVE-01",
            "product_name": "Servis Vanası",
            "quantity": 1,
            "unit_price_gross": Decimal("500.00"),
            "vat_rate": Decimal("20.00"),
        }
    ]

    with pytest.raises(ValueError, match="Financial mismatch"):
        DeterministicInvoiceValidator.validate_and_build_invoice(
            marketplace="IDEFIX",
            external_order_id="IDF-112233",
            declared_order_total=Decimal("750.00"),
            raw_items=raw_items,
        )


@pytest.mark.asyncio
@respx.mock
async def test_idempotency_prevents_duplicate_logo_invoice(db_session):
    order = Order(
        marketplace=MarketplaceEnum.HEPSIBURADA,
        external_order_id="HB-IDEM-001",
        customer_name="Ahmet Yılmaz",
        tax_number="1234567890",
        total_amount=Decimal("1200.00"),
        currency="TRY",
        order_date=datetime.now(UTC),
        items=[
            OrderItem(
                sku="FILTER-AC",
                product_name="Klima Filtresi",
                quantity=1,
                unit_price_gross=Decimal("1200.00"),
                vat_rate=Decimal("20.00"),
            )
        ],
    )
    db_session.add(order)
    db_session.commit()
    db_session.refresh(order)

    route = respx.post(f"{settings.LOGO_API_URL}/integrationInvoices").mock(
        return_value=httpx.Response(
            200, json={"id": "LOGO-777", "uuId": "uuid-abc-123"}
        )
    )

    first_invoice = await issue_logo_invoice_safely(db=db_session, order=order)
    second_invoice = await issue_logo_invoice_safely(db=db_session, order=order)

    assert route.call_count == 1
    assert first_invoice.id == second_invoice.id
    assert order.status == OrderStatusEnum.INVOICED
    assert db_session.query(Invoice).count() == 1


def test_api_order_sync_and_duplicate_rejection(client):
    payload = {
        "marketplace": "N11",
        "external_order_id": "N11-ORD-900",
        "customer_name": "Mehmet Demir",
        "total_amount": "3600.00",
        "currency": "TRY",
        "order_date": "2026-12-06T12:00:00Z",
        "items": [
            {
                "sku": "THERMOSTAT-WIFI",
                "product_name": "Akıllı Oda Termostatı",
                "quantity": 1,
                "unit_price_gross": "3600.00",
                "vat_rate": "20.00",
            }
        ],
    }

    res1 = client.post("/orders", json=payload)
    assert res1.status_code == 201

    res2 = client.post("/orders", json=payload)
    assert res2.status_code == 409
