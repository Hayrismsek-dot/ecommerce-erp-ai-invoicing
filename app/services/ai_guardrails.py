import hashlib
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import BaseModel, Field


class AIItemClassification(BaseModel):
    sku: str
    normalized_product_name: str = Field(..., max_length=200)
    suggested_vat_rate: Literal["1.00", "10.00", "20.00"]
    category_code: str = Field(..., pattern=r"^[A-Z0-9_]{3,20}$")
    anomaly_detected: bool = False
    anomaly_reason: str | None = None
    confidence_score: float = Field(..., ge=0.0, le=1.0)


class AIOrderAuditResult(BaseModel):
    items: list[AIItemClassification]
    requires_human_review: bool = False


class CalculatedLineItem(BaseModel):
    sku: str
    product_name: str
    quantity: int
    vat_rate: Decimal
    net_unit_price: Decimal
    vat_amount: Decimal
    gross_total: Decimal


class VerifiedInvoicePayload(BaseModel):
    idempotency_key: str
    net_total: Decimal
    vat_total: Decimal
    gross_total: Decimal
    items: list[CalculatedLineItem]
    audit_status: Literal["AI_VERIFIED", "RULE_FALLBACK_VERIFIED"]


class DeterministicInvoiceValidator:
    ALLOWED_VAT_RATES = frozenset({Decimal("1.00"), Decimal("10.00"), Decimal("20.00")})
    DEFAULT_VAT_RATE = Decimal("20.00")
    TOLERANCE = Decimal("0.02")

    @staticmethod
    def generate_idempotency_key(marketplace: str, external_order_id: str) -> str:
        raw = f"{marketplace.upper().strip()}:{external_order_id.strip()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def split_gross_to_net_and_vat(
        cls, gross_amount: Decimal, vat_rate: Decimal
    ) -> tuple[Decimal, Decimal]:
        if vat_rate not in cls.ALLOWED_VAT_RATES:
            vat_rate = cls.DEFAULT_VAT_RATE
        divisor = Decimal("1.00") + (vat_rate / Decimal("100.00"))
        net_amount = (gross_amount / divisor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        vat_amount = (gross_amount - net_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return net_amount, vat_amount

    @classmethod
    def validate_and_build_invoice(
        cls,
        marketplace: str,
        external_order_id: str,
        declared_order_total: Decimal,
        raw_items: list[dict],
        ai_audit: AIOrderAuditResult | None = None,
    ) -> VerifiedInvoicePayload:
        ai_map = (
            {item.sku: item for item in ai_audit.items}
            if ai_audit and not ai_audit.requires_human_review
            else {}
        )
        calculated_items: list[CalculatedLineItem] = []
        running_net = Decimal("0.00")
        running_vat = Decimal("0.00")
        running_gross = Decimal("0.00")
        used_fallback = False

        for raw in raw_items:
            sku = raw["sku"]
            qty = int(raw["quantity"])
            unit_gross = Decimal(str(raw["unit_price_gross"]))
            line_gross = (unit_gross * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            ai_item = ai_map.get(sku)
            if ai_item and not ai_item.anomaly_detected and ai_item.confidence_score >= 0.85:
                vat_rate = Decimal(ai_item.suggested_vat_rate)
                clean_name = ai_item.normalized_product_name
            else:
                vat_rate = Decimal(str(raw.get("vat_rate", cls.DEFAULT_VAT_RATE)))
                clean_name = raw["product_name"]
                used_fallback = True

            line_net, line_vat = cls.split_gross_to_net_and_vat(line_gross, vat_rate)
            net_unit = (line_net / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            running_net += line_net
            running_vat += line_vat
            running_gross += line_gross

            calculated_items.append(
                CalculatedLineItem(
                    sku=sku,
                    product_name=clean_name,
                    quantity=qty,
                    vat_rate=vat_rate,
                    net_unit_price=net_unit,
                    vat_amount=line_vat,
                    gross_total=line_gross,
                )
            )

        diff = abs(running_gross - declared_order_total)
        if diff > cls.TOLERANCE:
            raise ValueError(
                f"Financial mismatch: calculated ({running_gross}) != declared ({declared_order_total})"
            )

        return VerifiedInvoicePayload(
            idempotency_key=cls.generate_idempotency_key(marketplace, external_order_id),
            net_total=running_net,
            vat_total=running_vat,
            gross_total=running_gross,
            items=calculated_items,
            audit_status="RULE_FALLBACK_VERIFIED" if used_fallback else "AI_VERIFIED",
        )
