from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.api.dashboard import router as dashboard_router
from app.core.config import settings
from app.db.database import Base, engine, get_db
from app.db.models import Order, OrderItem, OrderStatusEnum
from app.schemas.order import OrderCreate, OrderResponse
from app.services.invoice_orchestrator import issue_logo_invoice_safely


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    yield


app = FastAPI(title=settings.APP_NAME, version="2.0.0", lifespan=lifespan)
app.include_router(dashboard_router)


@app.get("/", include_in_schema=False)
def serve_dashboard():
    return FileResponse("index.html")


@app.get("/health", tags=["System"])
def health_check(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "healthy", "database": "connected", "environment": settings.ENVIRONMENT}


@app.post("/orders", response_model=OrderResponse, status_code=status.HTTP_201_CREATED, tags=["Orders"])
def create_or_sync_order(payload: OrderCreate, db: Session = Depends(get_db)):
    existing = db.scalar(
        select(Order).where(
            Order.marketplace == payload.marketplace,
            Order.external_order_id == payload.external_order_id,
        )
    )
    if existing:
        raise HTTPException(status_code=409, detail="Order already synced (idempotent check).")

    order = Order(
        marketplace=payload.marketplace,
        external_order_id=payload.external_order_id,
        package_id=payload.package_id,
        customer_name=payload.customer_name,
        tax_number=payload.tax_number,
        shipping_address=payload.shipping_address,
        total_amount=payload.total_amount,
        currency=payload.currency,
        order_date=payload.order_date,
        items=[OrderItem(**item.model_dump()) for item in payload.items],
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    return order


@app.post("/orders/{order_id}/issue-invoice", tags=["Invoices"])
async def issue_invoice(order_id: int, db: Session = Depends(get_db)):
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    try:
        invoice = await issue_logo_invoice_safely(db=db, order=order)
        return {
            "status": "invoiced",
            "invoice_id": invoice.id,
            "idempotency_key": invoice.idempotency_key,
            "gross_amount": str(invoice.gross_amount),
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.patch("/orders/{order_id}/manual-close", response_model=OrderResponse, tags=["Orders"])
def manual_close_order(order_id: int, db: Session = Depends(get_db)):
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    order.status = OrderStatusEnum.MANUALLY_CLOSED
    db.commit()
    db.refresh(order)
    return order
