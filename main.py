import os
import json
import sqlite3
import base64
import re
import secrets
from pathlib import Path
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import List, Optional
from urllib.parse import quote

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import HTMLResponse, FileResponse
from google import genai
from pydantic import BaseModel

load_dotenv()

app = FastAPI(title="ERP & Multi-Marketplace AI E-Invoicing Engine", version="3.0")

try:
    import yengec_pro
    yengec_pro.entegre_et(app)
except Exception:
    pass

INGEST_SECRET_TOKEN = os.getenv("INGEST_SECRET_TOKEN", "change_me_in_env")
TOKEN_CACHE = {"token": None, "tenant_id": None, "expires_at": None}

DESKTOP_INVOICE_DIR = Path(os.path.expanduser("~")) / "Desktop" / "Faturalar"
DESKTOP_INVOICE_DIR.mkdir(parents=True, exist_ok=True)

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
PDF_DIR = Path(os.path.dirname(os.path.abspath(__file__))) / "invoice_pdfs"
PDF_DIR.mkdir(exist_ok=True)

CARGO_COMPANIES = {
    "Trendyol Express": {"title": "Trendyol Lojistik A.Ş.", "vkn": "8590921777"},
    "Hepsijet": {"title": "D Fast Dağıtım Hizmetleri ve Lojistik A.Ş.", "vkn": "2650701090"},
    "Yurtiçi Kargo": {"title": "Yurtiçi Kargo Servisi A.Ş.", "vkn": "9860008925"},
    "Aras Kargo": {"title": "Aras Kargo Yurt İçi Yurt Dışı Taşımacılık A.Ş.", "vkn": "0720039666"},
    "MNG Kargo": {"title": "MNG Kargo Yurtiçi ve Yurtdışı Taşımacılık A.Ş.", "vkn": "6080712084"},
    "Sürat Kargo": {"title": "Sürat Kargo Lojistik ve Dağıtım Hizmetleri A.Ş.", "vkn": "7840310447"}
}

TR_LOCATION_FIX = {
    "adana": "Adana", "cukurova": "Çukurova", "çukurova": "Çukurova", "seyhan": "Seyhan", "yuregir": "Yüreğir", "yüreğir": "Yüreğir",
    "mugla": "Muğla", "muğla": "Muğla", "ortaca": "Ortaca", "bodrum": "Bodrum", "fethiye": "Fethiye", "marmaris": "Marmaris",
    "istanbul": "İstanbul", "ankara": "Ankara", "izmir": "İzmir", "mersin": "Mersin", "antalya": "Antalya", "bursa": "Bursa"
}

def normalize_tr_location(name: str) -> str:
    if not name: return ""
    clean = name.strip().lower()
    return TR_LOCATION_FIX.get(clean, name.strip().capitalize())

def normalize_person_name(name: str) -> str:
    if not name: return ""
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    return re.sub(r'[^a-zA-Z0-9]', '', name.translate(tr_map)).lower()

def save_pdf_to_customer_folder(customer_name: str, order_number: str, pdf_bytes: bytes):
    if not pdf_bytes: return
    try:
        safe_name = "".join(c for c in customer_name if c.isalnum() or c in (' ', '_', '-')).strip()
        if not safe_name: safe_name = "Musteri"
        customer_dir = DESKTOP_INVOICE_DIR / safe_name
        customer_dir.mkdir(parents=True, exist_ok=True)
        pdf_file_path = customer_dir / f"{order_number}.pdf"
        pdf_file_path.write_bytes(pdf_bytes)
    except Exception as e:
        print(f"[ARCHIVE ERROR]: {e}")

def strip_ns(tag: str) -> str:
    return tag.split('}')[-1] if '}' in tag else tag

def get_db_conn():
    conn = sqlite3.connect("entegrasyon.db", timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn

def init_db():
    conn = get_db_conn()
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS settings (
        id INTEGER PRIMARY KEY, base_url TEXT, logo_email TEXT, logo_password TEXT, logo_api_key TEXT, default_vat INTEGER
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS marketplace_settings (
        id INTEGER PRIMARY KEY,
        ty_seller_id TEXT, ty_api_key TEXT, ty_api_secret TEXT, ty_vade INTEGER DEFAULT 14,
        hb_merchant_id TEXT, hb_secret_key TEXT, hb_user_agent TEXT DEFAULT 'erp_integrator_dev', hb_vade INTEGER DEFAULT 21,
        n11_api_key TEXT, n11_api_secret TEXT, n11_vade INTEGER DEFAULT 14
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS orders (
        order_number TEXT PRIMARY KEY, marketplace TEXT, customer_name TEXT, customer_tckn_vkn TEXT,
        total_amount REAL, order_date TEXT, cargo_company TEXT, status TEXT,
        logo_invoice_no TEXT, marketplace_notified BOOLEAN DEFAULT 0, error_message TEXT, raw_payload TEXT
    )''')

    for m in [
        "ALTER TABLE orders ADD COLUMN marketplace_notified BOOLEAN DEFAULT 0",
        "ALTER TABLE marketplace_settings ADD COLUMN hb_user_agent TEXT DEFAULT 'erp_integrator_dev'",
        "ALTER TABLE marketplace_settings ADD COLUMN ty_vade INTEGER DEFAULT 14",
        "ALTER TABLE marketplace_settings ADD COLUMN hb_vade INTEGER DEFAULT 21",
        "ALTER TABLE marketplace_settings ADD COLUMN n11_vade INTEGER DEFAULT 14",
        "ALTER TABLE orders ADD COLUMN logo_invoice_id TEXT",
        "ALTER TABLE orders ADD COLUMN invoice_pdf_token TEXT",
        "ALTER TABLE orders ADD COLUMN logo_invoice_uuid TEXT"
    ]:
        try: c.execute(m)
        except Exception: pass

    c.execute("SELECT COUNT(*) FROM settings")
    if c.fetchone()[0] == 0:
        c.execute('''INSERT INTO settings VALUES (
            1, ?, ?, ?, ?, 20
        )''', (
            os.getenv("LOGO_BASE_URL", "https://mw-jplatform.isbasi.com"),
            os.getenv("LOGO_EMAIL", ""),
            os.getenv("LOGO_PASSWORD", ""),
            os.getenv("LOGO_API_KEY", "")
        ))

    c.execute("SELECT COUNT(*) FROM marketplace_settings")
    if c.fetchone()[0] == 0:
        c.execute('''INSERT INTO marketplace_settings (
            id, ty_seller_id, ty_api_key, ty_api_secret, ty_vade,
            hb_merchant_id, hb_secret_key, hb_user_agent, hb_vade,
            n11_api_key, n11_api_secret, n11_vade
        ) VALUES (1, '', '', '', 14, '', '', 'erp_integrator_dev', 21, '', '', 14)''')

    conn.commit()
    conn.close()

init_db()

# --- DATA MODELS ---
class OrderItem(BaseModel):
    sku: str
    name: str
    quantity: float
    price: float
    vat_rate: Optional[int] = 20

class IncomingOrder(BaseModel):
    order_number: str
    marketplace: str
    order_date: str
    customer_name: str
    customer_email: Optional[str] = ""
    is_corporate: bool = False
    tckn_vkn: str = "11111111111"
    tax_office: Optional[str] = "Bireysel"
    city: str
    district: str
    postal_code: Optional[str] = "01120"
    address: str
    cargo_company: str = "Hepsijet"
    items: List[OrderItem]
    status: Optional[str] = None

class SettingsUpdate(BaseModel):
    base_url: str
    logo_email: str
    logo_password: str
    logo_api_key: str
    default_vat: int

class MarketplaceSettingsUpdate(BaseModel):
    ty_seller_id: str
    ty_api_key: str
    ty_api_secret: str
    ty_vade: int
    hb_merchant_id: str
    hb_secret_key: str
    hb_user_agent: Optional[str] = "erp_integrator_dev"
    hb_vade: int
    n11_api_key: str
    n11_api_secret: str
    n11_vade: int

class BulkCloseRequest(BaseModel):
    order_numbers: List[str]

class AIErrorDiagnostic(BaseModel):
    order_number: str
    marketplace: str
    status: str
    diagnosis: str
    suggested_fix: str

class AIReconciliationAudit(BaseModel):
    analyzed_orders_count: int
    diagnostics: list[AIErrorDiagnostic]
    summary_en: str
    summary_tr: str

def get_mp_settings():
    conn = get_db_conn()
    row = dict(conn.execute("SELECT * FROM marketplace_settings WHERE id=1").fetchone())
    conn.close()
    return row

def get_settings():
    conn = get_db_conn()
    row = dict(conn.execute("SELECT * FROM settings WHERE id=1").fetchone())
    conn.close()
    return row

def save_order_to_db(order: IncomingOrder):
    order.city = normalize_tr_location(order.city)
    order.district = normalize_tr_location(order.district)
    total = sum(i.price * i.quantity for i in order.items)

    conn = get_db_conn()
    existing = conn.execute("SELECT status, logo_invoice_no FROM orders WHERE order_number=?", (order.order_number,)).fetchone()

    if existing and existing["status"] == "Faturalandı":
        conn.close()
        return "skipped"

    status = existing["status"] if existing else "Bekliyor"
    logo_inv = existing["logo_invoice_no"] if existing else None

    conn.execute(
        '''INSERT OR REPLACE INTO orders (
            order_number, marketplace, customer_name, customer_tckn_vkn,
            total_amount, order_date, cargo_company, status,
            logo_invoice_no, marketplace_notified, error_message, raw_payload
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
        (
            order.order_number, order.marketplace, order.customer_name, order.tckn_vkn,
            round(total, 2), order.order_date, order.cargo_company, status,
            logo_inv, 0, None, order.model_dump_json()
        )
    )
    conn.commit()
    conn.close()
    return "success"

# --- HEPSIBURADA OMS ADAPTER ---
def _hb_kayit_to_order(o: dict):
    order_num = o.get("packageNumber") or o.get("orderNumber") or o.get("id")
    if not order_num: return None

    lines = o.get("items") or o.get("lines") or o.get("lineItems") or []
    items = []
    if not lines: return None

    first_line = lines[0] if isinstance(lines, list) and len(lines) > 0 else {}

    for ln in lines:
        qty = float(ln.get("quantity", 1) or 1)
        unit_p_obj = ln.get("unitPrice") or {}
        if isinstance(unit_p_obj, dict):
            amount = float(unit_p_obj.get("amount", 0) or 0)
        else:
            amount = float(unit_p_obj or 0.0)

        if amount == 0:
            tot_p_obj = ln.get("totalPrice") or {}
            tot_amount = float(tot_p_obj.get("amount", 0) if isinstance(tot_p_obj, dict) else (tot_p_obj or 0.0))
            amount = tot_amount / qty if qty > 0 else tot_amount

        items.append(OrderItem(
            sku=str(ln.get("merchantSku") or ln.get("sku") or "HB-URUN"),
            name=str(ln.get("productName") or ln.get("name") or "Hepsiburada Ürünü"),
            quantity=qty,
            price=round(amount, 2),
            vat_rate=int(ln.get("vatRate", 20)),
        ))

    if not items: return None

    inv = o.get("invoice") or first_line.get("invoice") or {}
    ship = o.get("shippingAddress") or first_line.get("shippingAddress") or {}

    inv_addr_obj = inv.get("address") if isinstance(inv.get("address"), dict) else inv
    ship_addr_obj = ship if isinstance(ship, dict) else {}

    tax_no = str(inv.get("taxNumber") or inv_addr_obj.get("taxNumber") or "").strip()
    tckn = str(inv.get("turkishIdentityNumber") or inv.get("taxNumber") or o.get("identityNo") or inv_addr_obj.get("taxNumber") or "").strip()
    if not tckn or tckn == "None":
        tckn = "11111111111"

    is_corp = len(tax_no) == 10 or bool(inv.get("taxOffice") or inv_addr_obj.get("taxOffice"))
    customer_name = str(first_line.get("customerName") or o.get("customerName") or ship_addr_obj.get("name") or inv_addr_obj.get("name") or "Hepsiburada Müşterisi").strip()

    city = str(ship_addr_obj.get("city") or inv_addr_obj.get("city") or "Adana").strip()
    district = str(ship_addr_obj.get("town") or ship_addr_obj.get("district") or inv_addr_obj.get("town") or inv_addr_obj.get("district") or "Seyhan").strip()

    raw_s_addr = ship_addr_obj.get("address")
    if isinstance(raw_s_addr, dict): raw_s_addr = raw_s_addr.get("address") or ""
    raw_i_addr = inv_addr_obj.get("address")
    if isinstance(raw_i_addr, dict): raw_i_addr = raw_i_addr.get("address") or ""

    address = str(raw_s_addr or raw_i_addr or o.get("shippingAddressDetail") or "Adres belirtilmedi").strip()
    postal_code = str(ship_addr_obj.get("postalCode") or inv_addr_obj.get("postalCode") or "01120").strip()
    email = str(ship_addr_obj.get("email") or inv_addr_obj.get("email") or o.get("email") or first_line.get("email") or "").strip()
    tax_office = str(inv.get("taxOffice") or inv_addr_obj.get("taxOffice") or "Bireysel").strip()

    cargo_info = o.get("cargoCompanyModel") or first_line.get("cargoCompanyModel") or {}
    cargo_company = str(cargo_info.get("name") if isinstance(cargo_info, dict) else (cargo_info or o.get("cargoCompany") or "Hepsijet")).strip()

    return IncomingOrder(
        order_number=str(order_num),
        marketplace="Hepsiburada",
        order_date=str(o.get("orderDate") or first_line.get("orderDate") or datetime.now().isoformat())[:19].replace("T", " "),
        customer_name=customer_name,
        customer_email=email,
        is_corporate=is_corp,
        tckn_vkn=tckn,
        tax_office=tax_office,
        city=city,
        district=district,
        postal_code=postal_code,
        address=address,
        cargo_company=cargo_company,
        items=items,
    )

def _hb_date(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")

def _hb_url(base_url: str, params: dict) -> str:
    qs = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in params.items())
    return f"{base_url}?{qs}"

def _hb_norm(o):
    if isinstance(o, dict):
        return {((k[:1].lower() + k[1:]) if isinstance(k, str) else k): _hb_norm(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_hb_norm(i) for i in o]
    return o

async def _hb_fetch_detail(client, pkg_url, package_number, headers):
    url = f"{pkg_url}/packagenumber/{quote(str(package_number), safe='')}"
    resp = await client.get(url, headers=headers)
    if resp.status_code != 200: return None
    data = resp.json()
    if isinstance(data, list): data = data[0] if data else None
    if isinstance(data, dict) and isinstance(data.get("data"), dict): data = data["data"]
    return _hb_norm(data) if isinstance(data, dict) else None

async def _hb_fetch_order_detail(client, base_url, merchant_id, order_number, headers):
    url = f"{base_url}/orders/merchantid/{merchant_id}/ordernumber/{quote(str(order_number), safe='')}"
    resp = await client.get(url, headers=headers)
    if resp.status_code == 200:
        data = resp.json()
        if isinstance(data, list): data = data[0] if data else {}
        if isinstance(data, dict) and isinstance(data.get("data"), dict): data = data["data"]
        return _hb_norm(data) if isinstance(data, dict) else {}
    return {}

async def _hb_scan(client, url, headers, label, window_days=1, back_days=30, with_detail=False):
    pulled = 0
    limit = 100
    cursor = datetime.now()
    stop = cursor - timedelta(days=back_days)

    parts = url.split("/packages/merchantid/")
    base_url = parts[0]
    merchant_id = parts[1].split("/")[0] if len(parts) > 1 else ""

    while cursor > stop:
        win_end = cursor
        win_start = cursor - timedelta(days=window_days)
        offset = 0
        while True:
            params = {"limit": limit, "offset": offset, "begindate": _hb_date(win_start), "enddate": _hb_date(win_end)}
            resp = await client.get(_hb_url(url, params), headers=headers)
            if resp.status_code != 200: break
            data = resp.json()
            kayitlar = data if isinstance(data, list) else (data.get("items") or data.get("data") or data.get("content") or data.get("packages") or [])
            if not kayitlar: break
            for k in kayitlar:
                k = _hb_norm(k)
                if str(k.get("status", "")).lower() in ("cancelled", "canceled"): continue
                pn = str(k.get("packageNumber") or k.get("id") or "")

                if with_detail and pn and not k.get("items"):
                    base_pkg_url = url.split("/shipped")[0].split("/delivered")[0]
                    det = await _hb_fetch_detail(client, base_pkg_url, pn, headers)
                    if det: k = {**k, **det}

                    on = str(k.get("orderNumber") or pn)
                    if not k.get("items") and base_url and merchant_id:
                        o_det = await _hb_fetch_order_detail(client, base_url, merchant_id, on, headers)
                        if o_det: k = {**k, **o_det}

                order_obj = _hb_kayit_to_order(k)
                if order_obj and save_order_to_db(order_obj) == "success": pulled += 1
            if len(kayitlar) < limit: break
            offset += limit
        cursor = win_start
    return pulled

async def fetch_hepsiburada_orders_live():
    mp = get_mp_settings()
    merchant_id = (mp.get("hb_merchant_id") or "").strip()
    secret_key = (mp.get("hb_secret_key") or "").strip()
    user_agent = (mp.get("hb_user_agent") or "erp_integrator_dev").strip()

    if not merchant_id or not secret_key:
        return 0, "Hepsiburada Merchant ID veya Secret Key girilmemiş."

    host = "oms-external.hepsiburada.com"
    b64_auth = base64.b64encode(f"{merchant_id}:{secret_key}".encode("utf-8")).decode("utf-8")
    headers = {"Authorization": f"Basic {b64_auth}", "User-Agent": user_agent, "Accept": "application/json"}

    base = f"https://{host}"
    pulled = 0

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            orders_url = f"{base}/orders/merchantid/{merchant_id}"
            offset = 0
            limit = 100
            while True:
                resp = await client.get(orders_url, headers=headers, params={"offset": offset, "limit": limit})
                if resp.status_code != 200: break
                data = resp.json()
                kayitlar = data if isinstance(data, list) else (data.get("items") or data.get("data") or [])
                if not kayitlar: break
                for k in kayitlar:
                    if str(k.get("status", "")).lower() in ("cancelled", "canceled"): continue
                    order_obj = _hb_kayit_to_order(_hb_norm(k))
                    if order_obj and save_order_to_db(order_obj) == "success": pulled += 1
                if len(kayitlar) < limit: break
                offset += limit

            pkg_url = f"{base}/packages/merchantid/{merchant_id}"
            pulled += await _hb_scan(client, pkg_url, headers, "Packages")
            pulled += await _hb_scan(client, pkg_url + "/shipped", headers, "Shipped", with_detail=True)
            pulled += await _hb_scan(client, pkg_url + "/delivered", headers, "Delivered", with_detail=True)

        return pulled, f"{pulled} adet Hepsiburada siparişi başarıyla işlendi."
    except Exception as e:
        return 0, f"Hepsiburada Hatası: {e}"

# --- INVOICE PDF STORAGE ---
def save_invoice_pdf(pdf_bytes: bytes) -> str:
    token = secrets.token_urlsafe(24)
    (PDF_DIR / f"{token}.pdf").write_bytes(pdf_bytes)
    return token

def public_pdf_url(token: str) -> str:
    return f"{PUBLIC_BASE_URL}/e-fatura/{token}.pdf" if PUBLIC_BASE_URL and token else ""

@app.get("/e-fatura/{token}.pdf")
def serve_invoice_pdf(token: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", token): raise HTTPException(status_code=404, detail="Bulunamadı")
    path = PDF_DIR / f"{token}.pdf"
    if not path.exists(): raise HTTPException(status_code=404, detail="Bulunamadı")
    return FileResponse(path, media_type="application/pdf", filename="fatura.pdf",
                        headers={"Content-Disposition": 'inline; filename="fatura.pdf"'})

# --- N11 SOAP INTEGRATION ---
async def fetch_n11_delivered_orders_live():
    mp = get_mp_settings()
    app_key = mp.get("n11_api_key", "").strip()
    app_secret = mp.get("n11_api_secret", "").strip()

    if not app_key or not app_secret: return 0, "N11 API Key veya Secret girilmemiş."

    start_date = (datetime.now() - timedelta(days=60)).strftime("%d/%m/%Y")
    end_date = datetime.now().strftime("%d/%m/%Y")

    list_soap = f"""<?xml version="1.0" encoding="UTF-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:sch="http://www.n11.com/ws/schemas">
   <soapenv:Header/>
   <soapenv:Body>
      <sch:OrderListRequest>
         <auth>
            <appKey>{app_key}</appKey>
            <appSecret>{app_secret}</appSecret>
         </auth>
         <searchData>
            <startDate>{start_date}</startDate>
            <endDate>{end_date}</endDate>
         </searchData>
         <pagingData>
            <currentPage>0</currentPage>
            <pageSize>50</pageSize>
         </pagingData>
      </sch:OrderListRequest>
   </soapenv:Body>
</soapenv:Envelope>"""

    headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": ""}
    url = "https://api.n11.com/ws/orderService"
    pulled_count = 0

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, content=list_soap, headers=headers)
            if resp.status_code != 200: return 0, f"N11 Bağlantı Hatası: HTTP {resp.status_code}"

            root = ET.fromstring(resp.text)
            orders_to_fetch = []

            for elem in root.iter():
                if strip_ns(elem.tag) == 'order':
                    status = ""
                    order_id = ""
                    order_number = ""
                    for child in elem:
                        c_tag = strip_ns(child.tag)
                        c_val = (child.text or "").strip()
                        if c_tag == 'status': status = c_val
                        elif c_tag == 'id': order_id = c_val
                        elif c_tag == 'orderNumber': order_number = c_val

                    if status == "5" and order_id:
                        orders_to_fetch.append((order_id, order_number))

            if not orders_to_fetch: return 0, "N11'de Teslim Edilen sipariş bulunamadı."

            for order_id, order_num in orders_to_fetch:
                conn = get_db_conn()
                exists = conn.execute("SELECT status FROM orders WHERE order_number=?", (order_num,)).fetchone()
                conn.close()
                if exists and exists["status"] == "Faturalandı": continue

                detail_soap = f"""<?xml version="1.0" encoding="UTF-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:sch="http://www.n11.com/ws/schemas">
   <soapenv:Header/>
   <soapenv:Body>
      <sch:OrderDetailRequest>
         <auth>
            <appKey>{app_key}</appKey>
            <appSecret>{app_secret}</appSecret>
         </auth>
         <orderRequest>
            <id>{order_id}</id>
         </orderRequest>
      </sch:OrderDetailRequest>
   </soapenv:Body>
</soapenv:Envelope>"""

                d_resp = await client.post(url, content=detail_soap, headers=headers)
                if d_resp.status_code == 200:
                    d_root = ET.fromstring(d_resp.text)

                    full_name = "N11 Müşterisi"
                    email_addr = ""
                    city = "Adana"
                    district = "Seyhan"
                    postal = "01120"
                    address_str = "Adres bilgisi alınamadı"
                    tckn = "11111111111"
                    tax_office = "Bireysel"
                    cargo_firm = "Aras Kargo"
                    order_create_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                    for child in d_root.iter():
                        if strip_ns(child.tag) == 'createDate' and child.text:
                            try:
                                dt = datetime.strptime(child.text.strip(), "%d/%m/%Y %H:%M")
                                order_create_date = dt.strftime("%Y-%m-%d %H:%M:%S")
                            except Exception: pass
                            break

                    for d_elem in d_root.iter():
                        tag = strip_ns(d_elem.tag)
                        if tag in ['billingAddress', 'shippingAddress']:
                            for sub in d_elem:
                                t = strip_ns(sub.tag)
                                val = (sub.text or "").strip()
                                if t == 'fullName' and val: full_name = val
                                elif t == 'city' and val: city = val
                                elif t == 'district' and val: district = val
                                elif t == 'postalCode' and val: postal = val
                                elif t == 'address' and val: address_str = val
                                elif t == 'taxId' and val: tckn = val
                                elif t == 'tcId' and val and (not tckn or tckn == "11111111111"): tckn = val
                                elif t == 'taxHouse' and val: tax_office = val
                        elif tag == 'buyer':
                            for sub in d_elem:
                                if strip_ns(sub.tag) == 'email' and sub.text: email_addr = sub.text.strip()
                        elif tag == 'shipmentCompany':
                            for sub in d_elem:
                                if strip_ns(sub.tag) == 'name' and sub.text:
                                    c_name = sub.text.strip()
                                    if "Aras" in c_name: cargo_firm = "Aras Kargo"
                                    elif "Yurtiçi" in c_name: cargo_firm = "Yurtiçi Kargo"
                                    elif "MNG" in c_name: cargo_firm = "MNG Kargo"
                                    elif "Sürat" in c_name: cargo_firm = "Sürat Kargo"
                                    elif "Hepsijet" in c_name: cargo_firm = "Hepsijet"
                                    else: cargo_firm = c_name

                    items = []
                    for itm in d_root.iter():
                        if strip_ns(itm.tag) == 'item':
                            sku = "01"
                            name = "N11 Ürünü"
                            price_val = 0.0
                            qty_val = 1.0
                            for child in itm:
                                c_tag = strip_ns(child.tag)
                                c_val = (child.text or "").strip()
                                if c_tag == 'sellerStockCode' and c_val: sku = c_val
                                elif c_tag == 'productName' and c_val: name = c_val
                                elif c_tag == 'sellerInvoiceAmount' and c_val: price_val = float(c_val)
                                elif c_tag == 'quantity' and c_val: qty_val = float(c_val)

                            if price_val > 0:
                                items.append(OrderItem(sku=sku, name=name, quantity=qty_val, price=round(price_val/qty_val, 2), vat_rate=20))

                    if not items:
                        items.append(OrderItem(sku="01", name="N11 Siparişi", quantity=1, price=100.0, vat_rate=20))

                    order_obj = IncomingOrder(
                        order_number=order_num, marketplace="N11", order_date=order_create_date,
                        customer_name=full_name, customer_email=email_addr, is_corporate=len(tckn) == 10,
                        tckn_vkn=tckn if tckn else "11111111111", tax_office=tax_office if tax_office else "Bireysel",
                        city=city, district=district, postal_code=postal if postal else "01120",
                        address=address_str if address_str else "Adres belirtilmedi", cargo_company=cargo_firm, items=items
                    )
                    save_order_to_db(order_obj)
                    pulled_count += 1

            return pulled_count, f"{pulled_count} adet N11 siparişi başarıyla çekildi."
    except Exception as e:
        return 0, f"Hata: {str(e)}"

# --- LOGO ISBASI ERP CLIENT ---
class LogoIsbasiAPI:
    def __init__(self, base_url: str, email: str, password: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.email = email
        self.password = password
        self.api_key = api_key

    async def get_valid_token(self):
        now = datetime.now()
        if TOKEN_CACHE["token"] and TOKEN_CACHE["expires_at"] and now < TOKEN_CACHE["expires_at"]:
            return TOKEN_CACHE["token"], TOKEN_CACHE["tenant_id"]

        url = f"{self.base_url}/api/v1.0/user/integrationLogin"
        headers = {"ApiKey": self.api_key, "Content-Type": "application/json"}
        payload = {"username": self.email, "password": self.password}

        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code != 200: raise Exception(f"Logo Giriş Hatası (HTTP {resp.status_code}): {resp.text}")
            res_json = resp.json()
            if res_json.get("isError"): raise Exception(f"Logo Giriş Reddi: {res_json.get('message')}")

            data = res_json.get("data", {})
            token = data.get("accessToken") or data.get("access_token") or res_json.get("accessToken")
            tenant_id = data.get("tenantId") or res_json.get("tenantId")

            TOKEN_CACHE["token"] = token
            TOKEN_CACHE["tenant_id"] = tenant_id
            TOKEN_CACHE["expires_at"] = now + timedelta(hours=20)
            return token, tenant_id

    @staticmethod
    def _extract_list_from_response(js) -> list:
        if isinstance(js, list):
            return js
        if isinstance(js, dict):
            if js.get("isError"):
                return []
            d = js.get("data")
            if isinstance(d, list):
                return d
            if isinstance(d, dict):
                for k in ("data", "items", "list", "invoices", "records", "results"):
                    if isinstance(d.get(k), list):
                        return d[k]
            for k in ("items", "list", "invoices", "records", "results"):
                if isinstance(js.get(k), list):
                    return js[k]
        return []

    async def get_all_issued_invoices(self, page_size: int = 200) -> list:
        token, tenant_id = await self.get_valid_token()
        all_invoices = []

        headers_patch = {
            "accept": "text/plain",
            "apiKey": self.api_key,
            "Authorization": f"Bearer {token}",
            "tenantId": str(tenant_id),
            "Content-Type": "application/json-patch+json"
        }
        headers_json = {
            "accept": "application/json",
            "apiKey": self.api_key,
            "Authorization": f"Bearer {token}",
            "tenantId": str(tenant_id),
            "Content-Type": "application/json"
        }

        grid_bodies = [
            {"filters": [], "sorting": {"field": "issueDate", "direction": "DESC"}, "paging": {"pageNumber": 1, "pageSize": page_size}, "columnNames": None, "count": True, "excel": {"isExcel": False}},
            {"filters": [], "sorting": {"field": "invoiceDate", "direction": "DESC"}, "paging": {"pageNumber": 1, "pageSize": page_size}, "columnNames": None, "count": True, "excel": {"isExcel": False}},
            {"filters": [], "sorting": {}, "paging": {"pageNumber": 1, "pageSize": page_size}, "columnNames": None, "count": True, "excel": {}}
        ]

        post_endpoints = [
            "/api/v1.0/einvoices/GetOutgoingInvoiceDataList",
            "/api/v1.0/einvoices/GetEArchiveInvoiceDataList",
            "/api/v1.0/invoices/GetInvoiceDataList",
            "/api/v1.0/invoices/GetSalesInvoiceDataList",
            "/api/v1.0/salesinvoices/GetSalesInvoiceDataList",
            "/api/v1.0/invoices/list"
        ]

        async with httpx.AsyncClient(timeout=25.0) as client:
            for ep in post_endpoints:
                url = f"{self.base_url}{ep}"
                for body in grid_bodies:
                    try:
                        resp = await client.post(url, headers=headers_patch, json=body)
                        if resp.status_code == 200:
                            items = self._extract_list_from_response(resp.json())
                            if items:
                                all_invoices.extend(items)
                                break
                    except Exception:
                        pass

            get_endpoints = [
                f"/api/v1.0/invoices?page=1&pageSize={page_size}",
                f"/api/v1.0/salesinvoices?page=1&pageSize={page_size}",
                "/api/v1.0/invoices"
            ]
            for ep in get_endpoints:
                url = f"{self.base_url}{ep}"
                try:
                    resp = await client.get(url, headers=headers_json)
                    if resp.status_code == 200:
                        items = self._extract_list_from_response(resp.json())
                        if items:
                            all_invoices.extend(items)
                except Exception:
                    pass

        return all_invoices

    async def send_invoice(self, order: IncomingOrder, default_vat: int):
        token, tenant_id = await self.get_valid_token()

        url = f"{self.base_url}/api/v1.0/invoices/integrationInvoices"
        headers = {
            "tenantId": str(tenant_id),
            "Authorization": f"Bearer {token}",
            "apiKey": self.api_key,
            "Content-Type": "application/json; charset=utf-8",
            "lang": "tr-TR"
        }

        first_name = order.customer_name.strip()
        last_name = "."
        if not order.is_corporate:
            parts = first_name.split(" ")
            if len(parts) > 1:
                first_name = " ".join(parts[:-1])
                last_name = parts[-1]

        cargo_info = CARGO_COMPANIES.get(order.cargo_company, {"title": order.cargo_company, "vkn": "1111111111"})
        is_cargo_person = len(cargo_info["vkn"]) == 11
        website_map = {"Trendyol": "www.trendyol.com", "Hepsiburada": "www.hepsiburada.com", "N11": "www.n11.com"}
        website = website_map.get(order.marketplace, "www.pazaryeri.com")

        clean_city = normalize_tr_location(order.city)
        clean_district = normalize_tr_location(order.district)

        lines = []
        for item in order.items:
            vat = item.vat_rate if item.vat_rate is not None else default_vat
            lines.append({
                "quantity": item.quantity,
                "price": item.price,
                "taxRate": vat,
                "discountValue": 0,
                "productDetail": {
                    "itemCode": item.sku,
                    "itemType": 1,
                    "name": item.name,
                    "vat": vat,
                    "unit": "Adet"
                }
            })

        now_dt = datetime.now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        now_date_only = now_dt.strftime("%Y-%m-%d")

        payload = {
            "invoiceId": 0,
            "invoiceDate": now_str,
            "sendingDate": now_str,
            "currency": "TL",
            "exchangeRate": 1,
            "vatIncluded": True,
            "description": f"{order.marketplace} Sipariş No: {order.order_number}",
            "customer": {
                "code": "",
                "isPerson": not order.is_corporate,
                "name": order.customer_name if order.is_corporate else "",
                "firstName": first_name if not order.is_corporate else "",
                "lastName": last_name if not order.is_corporate else "",
                "mail": order.customer_email if order.customer_email else "",
                "tcknVkn": order.tckn_vkn.strip() if order.tckn_vkn else "11111111111",
                "taxOffice": order.tax_office.strip() if order.tax_office else "Bireysel",
                "city": clean_city,
                "district": clean_district,
                "postalCode": order.postal_code.strip() if order.postal_code else "01120",
                "address": order.address,
                "country": "Türkiye"
            },
            "shipmentAgentItem": {
                "firmType": 0 if is_cargo_person else 1,
                "title": cargo_info["title"],
                "identifier": cargo_info["vkn"]
            },
            "eGovernmentInvoice": {
                "invoiceTypeForEinvoice": 3,
                "eArchivePaymentType": 1,
                "eArchivePaymentDate": now_date_only,
                "website": website
            },
            "salesInvoiceDetails": lines
        }

        async with httpx.AsyncClient(timeout=35.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            res_json = resp.json()

            if resp.status_code != 200 or res_json.get("isError"):
                raise Exception(res_json.get("message", f"HTTP {resp.status_code}: {resp.text}"))

            data_field = res_json.get("data", {})
            inv_no = data_field.get("no") or data_field.get("invoiceNo") or str(data_field.get("invoiceId", "BAŞARILI"))
            inv_url = data_field.get("pdfUrl") or ""
            inv_id = data_field.get("invoiceId") or data_field.get("id")
            uuid = data_field.get("uuid") or data_field.get("uuId")

            pdf_bytes = await self._download_pdf_by_uuid(client, headers, uuid)
            if pdf_bytes:
                save_pdf_to_customer_folder(order.customer_name, order.order_number, pdf_bytes)

            return inv_no, inv_url, inv_id, pdf_bytes, uuid

    async def _download_pdf_by_uuid(self, client, headers, uuid: str) -> Optional[bytes]:
        if not uuid: return None
        pdf_url = f"{self.base_url}/api/v1.0/einvoices/DocumentDatawithuuid"
        pdf_headers = {
            "accept": "text/plain",
            "apiKey": self.api_key,
            "Authorization": headers.get("Authorization", ""),
            "tenantId": headers.get("tenantId", ""),
            "Content-Type": "application/json-patch+json"
        }
        params = {"uuid": uuid, "fileFormat": "PDF"}

        try:
            r = await client.get(pdf_url, params=params, headers=pdf_headers)
            if r.status_code == 200:
                js = r.json()
                if not js.get("isError"):
                    data_obj = js.get("data", {})
                    content_b64 = data_obj.get("content")
                    if content_b64:
                        raw_pdf = base64.b64decode(content_b64, validate=False)
                        if raw_pdf[:4] == b"%PDF": return raw_pdf
        except Exception as e:
            print(f"[LOGO PDF ERROR] {e}")
        return None

# --- RECONCILIATION ENGINE ---
async def match_logo_outgoing_invoices_live():
    st = get_settings()
    if not st.get("logo_password") or not st.get("logo_api_key"):
        return 0, "Logo API credentials not configured."

    conn = get_db_conn()
    pending_orders = [dict(r) for r in conn.execute("SELECT * FROM orders WHERE status != 'Faturalandı' AND status != 'İptal Edildi'").fetchall()]
    conn.close()

    if not pending_orders:
        return 0, "No pending orders to reconcile."

    try:
        api = LogoIsbasiAPI(st["base_url"], st["logo_email"], st["logo_password"], st["logo_api_key"])
        outgoing_list = await api.get_all_issued_invoices(page_size=200)
        if not outgoing_list:
            return 0, "Could not fetch invoice list from Logo API."

        matched_count = 0
        token, tenant_id = await api.get_valid_token()
        headers = {"Authorization": f"Bearer {token}", "tenantId": str(tenant_id), "apiKey": st["logo_api_key"]}

        async with httpx.AsyncClient(timeout=25.0) as client:
            for order in pending_orders:
                o_num = str(order["order_number"]).strip()
                o_amt = float(order["total_amount"] or 0.0)

                matched_inv = None
                for inv in outgoing_list:
                    inv_raw_str = json.dumps(inv, ensure_ascii=False)

                    inv_amt = 0.0
                    for amt_key in ("amount", "totalAmount", "netAmount", "grossAmount", "payableAmount", "total", "grandTotal"):
                        if inv.get(amt_key) is not None:
                            try:
                                inv_amt = float(inv.get(amt_key))
                                if inv_amt > 0: break
                            except Exception: pass

                    if len(o_num) >= 5 and o_num in inv_raw_str:
                        matched_inv = inv
                        break

                    if inv_amt > 0 and abs(o_amt - inv_amt) <= 1.0:
                        matched_inv = inv
                        break

                if matched_inv:
                    inv_id = str(matched_inv.get("invoiceNo") or matched_inv.get("no") or matched_inv.get("invoiceId") or "LOGO-OTO")
                    uuid = str(matched_inv.get("uuId") or matched_inv.get("uuid") or "")

                    pdf_token = None
                    if uuid:
                        pdf_bytes = await api._download_pdf_by_uuid(client, headers, uuid)
                        if pdf_bytes:
                            save_pdf_to_customer_folder(order["customer_name"], o_num, pdf_bytes)
                            pdf_token = save_invoice_pdf(pdf_bytes)

                    conn = get_db_conn()
                    conn.execute(
                        "UPDATE orders SET status='Faturalandı', logo_invoice_no=?, logo_invoice_id=?, logo_invoice_uuid=?, invoice_pdf_token=?, error_message='Logo ile otomatik eşleşti' WHERE order_number=?",
                        (inv_id, inv_id, uuid, pdf_token, o_num)
                    )
                    conn.commit()
                    conn.close()
                    matched_count += 1

        return matched_count, f"{matched_count} sipariş Logo Faturaları ile eşleştirilip kapatıldı."
    except Exception as e:
        return 0, f"Logo reconciliation error: {e}"

# --- GEMINI AI ANOMALY & RECONCILIATION AUDITOR ---
@app.post("/api/ai/reconcile-and-audit", response_model=AIReconciliationAudit)
def ai_audit_pending_orders():
    conn = get_db_conn()
    rows = [dict(r) for r in conn.execute("SELECT order_number, marketplace, customer_name, customer_tckn_vkn, total_amount, order_date, cargo_company, status, error_message FROM orders WHERE status != 'Faturalandı'").fetchall()]
    conn.close()

    if not rows:
        rows = [
            {"order_number": "DEMO-TY-101", "marketplace": "Trendyol", "customer_name": "Örnek Müşteri", "customer_tckn_vkn": "1111111111", "total_amount": 31000.0, "status": "Hata", "error_message": "TCKN 11 haneli veya VKN 10 haneli olmalıdır (GIB Validation Error)"},
            {"order_number": "DEMO-HB-202", "marketplace": "Hepsiburada", "customer_name": "Mega İnşaat Ltd.", "customer_tckn_vkn": "6140982110", "total_amount": 45000.0, "status": "Bekliyor", "error_message": None}
        ]

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return AIReconciliationAudit(
            analyzed_orders_count=len(rows),
            diagnostics=[AIErrorDiagnostic(
                order_number="CONFIG",
                marketplace="System",
                status="Missing API Key",
                diagnosis="GEMINI_API_KEY is missing in .env file.",
                suggested_fix="Add GEMINI_API_KEY=your_key to the .env file and restart uvicorn."
            )],
            summary_en="Gemini API Key is not configured in .env.",
            summary_tr=".env dosyasında GEMINI_API_KEY tanımlı değil."
        )

    ai_client = genai.Client(api_key=api_key)
    prompt = f"""
    You are an ERP & Turkish E-Invoice (GIB / Logo Isbasi) AI Reconciliation Engineer.
    Inspect these non-invoiced or errored marketplace orders, diagnose any GIB tax/TCKN/VKN (11 digits for individual TCKN, 10 digits for corporate VKN), city/district, or manual invoice matching issues, and provide actionable fixes.
    Orders JSON:
    {json.dumps(rows, ensure_ascii=False)}
    """

    last_err = None
    for model_name in ["gemini-3.5-flash", "gemini-3.5-flash-lite"]:
        try:
            res = ai_client.models.generate_content(
                model=model_name,
                contents=prompt,
                config={
                    "response_mime_type": "application/json",
                    "response_schema": AIReconciliationAudit,
                },
            )
            return AIReconciliationAudit.model_validate_json(res.text)
        except Exception as e:
            last_err = str(e)

    return AIReconciliationAudit(
        analyzed_orders_count=len(rows),
        diagnostics=[AIErrorDiagnostic(
            order_number="API-ERR",
            marketplace="Gemini SDK",
            status="Error",
            diagnosis=f"Model call failed: {last_err}",
            suggested_fix="Verify GEMINI_API_KEY validity and quota."
        )],
        summary_en=f"Audit failed due to API error: {last_err}",
        summary_tr=f"API hatası nedeniyle analiz tamamlanamadı: {last_err}"
    )

# --- CORE REST API ROUTES ---
@app.get("/api/orders")
def get_orders():
    conn = get_db_conn()
    rows = [dict(r) for r in conn.execute("SELECT * FROM orders ORDER BY order_date DESC").fetchall()]
    conn.close()

    now_live_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for r in rows:
        if r.get("status") != "Faturalandı":
            r["original_order_date"] = r["order_date"]
            r["order_date"] = now_live_str
            if r.get("raw_payload"):
                try:
                    p_data = json.loads(r["raw_payload"])
                    p_data["order_date"] = now_live_str
                    r["raw_payload"] = json.dumps(p_data, ensure_ascii=False)
                except Exception: pass
    return rows

@app.post("/api/orders/sync-now")
async def sync_now():
    n11_count, n11_msg = await fetch_n11_delivered_orders_live()
    hb_count, hb_msg = await fetch_hepsiburada_orders_live()
    matched_count, match_msg = await match_logo_outgoing_invoices_live()
    total_pulled = n11_count + hb_count
    return {
        "success": True,
        "pulled_count": total_pulled,
        "matched_count": matched_count,
        "message": f"N11: {n11_count} | HB: {hb_count} yeni çekildi. ({match_msg})"
    }

@app.post("/api/orders/sync-logo-invoices")
async def sync_logo_invoices_endpoint():
    matched_count, msg = await match_logo_outgoing_invoices_live()
    return {"success": True, "matched_count": matched_count, "message": msg}

@app.post("/api/orders/ingest")
def ingest_order(order: IncomingOrder, x_webhook_secret: Optional[str] = Header(None)):
    if x_webhook_secret and x_webhook_secret != INGEST_SECRET_TOKEN: raise HTTPException(status_code=403, detail="Yetkisiz Webhook")
    res = save_order_to_db(order)
    if res == "skipped": return {"status": "skipped", "message": "Zaten faturalandırıldı."}
    return {"status": "success", "message": "Sipariş kaydedildi."}

@app.put("/api/orders/{order_number}")
def update_order_details(order_number: str, updated_order: IncomingOrder):
    updated_order.city = normalize_tr_location(updated_order.city)
    updated_order.district = normalize_tr_location(updated_order.district)

    conn = get_db_conn()
    row = conn.execute("SELECT status, order_date FROM orders WHERE order_number=?", (order_number,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Sipariş bulunamadı")

    if updated_order.status: new_status = updated_order.status
    else: new_status = "Bekliyor" if row["status"] == "Hata" else row["status"]

    total = sum(i.price * i.quantity for i in updated_order.items)
    preserved_order_date = row["order_date"]

    conn.execute(
        '''UPDATE orders SET 
            marketplace=?, customer_name=?, customer_tckn_vkn=?, total_amount=?, order_date=?, cargo_company=?, status=?, error_message=NULL, raw_payload=?
           WHERE order_number=?''',
        (updated_order.marketplace, updated_order.customer_name, updated_order.tckn_vkn, round(total, 2), preserved_order_date, updated_order.cargo_company, new_status, updated_order.model_dump_json(), order_number)
    )
    conn.commit()
    conn.close()
    return {"success": True, "message": "Güncellendi."}

@app.post("/api/orders/{order_number}/invoice")
async def make_invoice(order_number: str):
    conn = get_db_conn()
    row = conn.execute("SELECT * FROM orders WHERE order_number=?", (order_number,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Sipariş bulunamadı")

    if row["status"] in ["Faturalandı", "İşleniyor..."]:
        conn.close()
        return {"success": False, "message": "Bu sipariş zaten faturalandırıldı."}

    conn.execute("UPDATE orders SET status='İşleniyor...' WHERE order_number=?", (order_number,))
    conn.commit()

    order_data = IncomingOrder(**json.loads(row["raw_payload"]))
    order_data.order_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    st = get_settings()

    try:
        api = LogoIsbasiAPI(st["base_url"], st["logo_email"], st["logo_password"], st["logo_api_key"])
        invoice_no, invoice_url, invoice_id, pdf_bytes, invoice_uuid = await api.send_invoice(order_data, st["default_vat"])
    except Exception as e:
        err_msg = str(e)
        conn.execute("UPDATE orders SET status='Hata', error_message=? WHERE order_number=?", (err_msg, order_number))
        conn.commit()
        conn.close()
        return {"success": False, "message": err_msg}

    pdf_token = save_invoice_pdf(pdf_bytes) if pdf_bytes else None
    warn = "Fatura bugünün tarihiyle kesildi ve müşteri klasörüne kaydedildi."

    conn.execute(
        "UPDATE orders SET status='Faturalandı', logo_invoice_no=?, logo_invoice_id=?, logo_invoice_uuid=?, invoice_pdf_token=?, marketplace_notified=0, error_message=? WHERE order_number=?",
        (invoice_no, str(invoice_id) if invoice_id else None, invoice_uuid, pdf_token, warn, order_number)
    )
    conn.commit()
    conn.close()

    return {"success": True, "message": f"Fatura Kesildi: {invoice_no} — {warn}"}

@app.post("/api/orders/{order_number}/manual-close")
def manual_close_order(order_number: str):
    conn = get_db_conn()
    conn.execute("UPDATE orders SET status='Faturalandı', logo_invoice_no='MANUEL', error_message='Logo üzerinden elle kesildi' WHERE order_number=?", (order_number,))
    conn.commit()
    conn.close()
    return {"success": True, "message": "Manuel olarak faturalandı işaretlendi."}

@app.post("/api/orders/bulk-manual-close")
def bulk_manual_close(data: BulkCloseRequest):
    conn = get_db_conn()
    for onum in data.order_numbers:
        conn.execute("UPDATE orders SET status='Faturalandı', logo_invoice_no='MANUEL', error_message='Toplu manuel kapatma' WHERE order_number=?", (onum,))
    conn.commit()
    conn.close()
    return {"success": True, "message": f"{len(data.order_numbers)} adet sipariş sistemde Faturalandı olarak işaretlendi."}

@app.post("/api/orders/{order_number}/cancel")
def cancel_order(order_number: str):
    conn = get_db_conn()
    conn.execute("UPDATE orders SET status='İptal Edildi' WHERE order_number=?", (order_number,))
    conn.commit()
    conn.close()
    return {"success": True, "message": "İptal edildi."}

@app.post("/api/orders/clear-tests")
def clear_tests_and_cancelled():
    conn = get_db_conn()
    c = conn.execute("DELETE FROM orders WHERE status='İptal Edildi' OR order_number LIKE 'TEST%'")
    deleted_count = c.rowcount
    conn.commit()
    conn.close()
    return {"success": True, "message": f"{deleted_count} test/cancelled records cleared."}

@app.delete("/api/orders/{order_number}")
def delete_order(order_number: str):
    conn = get_db_conn()
    conn.execute("DELETE FROM orders WHERE order_number=?", (order_number,))
    conn.commit()
    conn.close()
    return {"success": True, "message": "Silindi."}

@app.get("/api/reports/analytics")
def get_analytics():
    conn = get_db_conn()
    orders = [dict(r) for r in conn.execute("SELECT * FROM orders WHERE status != 'İptal Edildi'").fetchall()]
    mp = dict(conn.execute("SELECT * FROM marketplace_settings WHERE id=1").fetchone())
    conn.close()

    vade_map = {"Trendyol": mp.get("ty_vade") or 14, "Hepsiburada": mp.get("hb_vade") or 21, "N11": mp.get("n11_vade") or 14}
    monthly_sales = {}
    payout_schedule = []
    current_month = datetime.now().strftime("%Y-%m")
    current_month_totals = {"Trendyol": 0.0, "Hepsiburada": 0.0, "N11": 0.0, "Genel": 0.0}

    for o in orders:
        mp_name = o["marketplace"]
        amt = float(o["total_amount"])
        order_date_str = o["order_date"]
        month_key = order_date_str[:7]

        if month_key not in monthly_sales: monthly_sales[month_key] = {"Trendyol": 0.0, "Hepsiburada": 0.0, "N11": 0.0, "Toplam": 0.0}

        monthly_sales[month_key][mp_name] = round(monthly_sales[month_key].get(mp_name, 0.0) + amt, 2)
        monthly_sales[month_key]["Toplam"] = round(monthly_sales[month_key]["Toplam"] + amt, 2)

        if month_key == current_month:
            current_month_totals[mp_name] = round(current_month_totals.get(mp_name, 0.0) + amt, 2)
            current_month_totals["Genel"] = round(current_month_totals["Genel"] + amt, 2)

        try: order_dt = datetime.strptime(order_date_str.split(" ")[0], "%Y-%m-%d")
        except Exception: order_dt = datetime.now()

        vade_days = vade_map.get(mp_name, 14)
        payout_date = order_dt + timedelta(days=vade_days)
        days_left = (payout_date.date() - datetime.now().date()).days

        payout_schedule.append({
            "order_number": o["order_number"],
            "marketplace": mp_name,
            "customer": o["customer_name"],
            "amount": amt,
            "order_date": order_date_str.split(" ")[0],
            "vade_days": vade_days,
            "payout_date": payout_date.strftime("%Y-%m-%d"),
            "days_left": days_left,
            "status": o["status"],
            "is_invoiced": o["status"] == "Faturalandı"
        })

    payout_schedule.sort(key=lambda x: x["payout_date"])
    return {"current_month": current_month, "current_month_totals": current_month_totals, "monthly_breakdown": monthly_sales, "payout_schedule": payout_schedule}

@app.get("/api/settings")
def read_settings():
    return get_settings()

@app.post("/api/settings")
def save_settings(data: SettingsUpdate):
    conn = get_db_conn()
    conn.execute(
        "UPDATE settings SET base_url=?, logo_email=?, logo_password=?, logo_api_key=?, default_vat=? WHERE id=1",
        (data.base_url, data.logo_email, data.logo_password, data.logo_api_key, data.default_vat)
    )
    conn.commit()
    conn.close()
    TOKEN_CACHE["token"] = None
    return {"message": "Logo ayarları kaydedildi."}

@app.get("/api/settings/marketplace")
def read_mp_settings():
    return get_mp_settings()

@app.post("/api/settings/marketplace")
def save_mp_settings(data: MarketplaceSettingsUpdate):
    conn = get_db_conn()
    conn.execute(
        "UPDATE marketplace_settings SET ty_seller_id=?, ty_api_key=?, ty_api_secret=?, ty_vade=?, hb_merchant_id=?, hb_secret_key=?, hb_user_agent=?, hb_vade=?, n11_api_key=?, n11_api_secret=?, n11_vade=? WHERE id=1",
        (data.ty_seller_id, data.ty_api_key, data.ty_api_secret, data.ty_vade, data.hb_merchant_id, data.hb_secret_key, data.hb_user_agent, data.hb_vade, data.n11_api_key, data.n11_api_secret, data.n11_vade)
    )
    conn.commit()
    conn.close()
    return {"message": "Pazaryeri ve Vade ayarları kaydedildi."}

@app.get("/", response_class=HTMLResponse)
def dashboard():
    html_file = os.path.join(os.path.dirname(__file__), "index.html")
    if os.path.exists(html_file):
        with open(html_file, "r", encoding="utf-8") as f:
            return f.read()
    return "<h3>index.html bulunamadı!</h3>"