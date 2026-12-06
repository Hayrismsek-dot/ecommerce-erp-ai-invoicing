from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.db.models import MarketplaceEnum, OrderStatusEnum


class OrderItemCreate(BaseModel):
    sku: str = Field(..., min_length=1, max_length=100)
    product_name: str = Field(..., min_length=1, max_length=500)
    quantity: int = Field(..., gt=0)
    unit_price_gross: Decimal = Field(..., gt=0)
    vat_rate: Decimal = Field(default=Decimal("20.00"), ge=0, le=100)


class OrderCreate(BaseModel):
    marketplace: MarketplaceEnum
    external_order_id: str = Field(..., min_length=1, max_length=100)
    package_id: str | None = None
    customer_name: str = Field(..., min_length=1, max_length=255)
    tax_number: str | None = None
    shipping_address: str | None = None
    total_amount: Decimal = Field(..., gt=0)
    currency: str = "TRY"
    order_date: datetime
    items: list[OrderItemCreate] = Field(..., min_length=1)


class OrderResponse(BaseModel):
    id: int
    marketplace: MarketplaceEnum
    external_order_id: str
    customer_name: str
    total_amount: Decimal
    currency: str
    status: OrderStatusEnum
    order_date: datetime

    model_config = ConfigDict(from_attributes=True)
