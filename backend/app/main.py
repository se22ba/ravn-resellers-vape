from collections import defaultdict
import logging
from datetime import datetime
import csv, io, re
from fastapi import FastAPI, Depends, HTTPException, Response, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, inspect, text
from sqlalchemy.exc import IntegrityError
from .config import get_settings
from .db import Base, engine, get_db, SessionLocal
from .models import (
    LiquidLine, LiquidPrice, LiquidFlavor, Product, Order, OrderItem, OrderEvent,
    SupplierBatch, ClientAccess, OrderClientAccess, AdminUser
)
from .schemas import (
    OrderCreate, ClientLogin, ClientCreate, ClientPatch, ClientEmailUpdate,
    AdminLogin, AdminUserCreate, AdminUserPatch, OrderAdminPatch, BatchCreate
)
from .seed import seed
from .auth import (
    login, require_admin, login_client, require_client,
    normalize_username, normalize_phone, hash_password, seed_admins
)
from .notifications import send_new_order_email, send_order_edited_email, send_payment_reported_email, send_client_status_email, send_client_order_updated_email

settings = get_settings()
app = FastAPI(title="Private API", version="1.1.0", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_list, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

STATUSES = ["received","reviewed","awaiting_payment","paid","supplier_ordered","supplier_received","ready","delivered","cancelled"]
ACTIVE_ORDER_STATUSES = {"received","reviewed","awaiting_payment","paid","supplier_ordered","supplier_received","ready"}
CLIENT_EDITABLE_STATUSES = {"received","reviewed","awaiting_payment","paid"}
STATUS_LABELS = {
    "received":"Recibido","reviewed":"Revisado","awaiting_payment":"Esperando pago","paid":"Pagado",
    "supplier_ordered":"Pedido a proveedor","supplier_received":"Recibido de proveedor",
    "ready":"Listo para entregar","delivered":"Entregado","cancelled":"Cancelado"
}

def money(v): return float(v or 0)

def normalize_email(value: str | None) -> str | None:
    email=(value or "").strip().lower()
    if not email:
        return None
    if len(email)>254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(400,"Correo electrónico inválido")
    return email

def normalize_variant_note(value: str | None) -> str | None:
    note=" ".join((value or "").strip().split())
    return note[:160] or None

def client_for_order(db: Session, order_id: int) -> ClientAccess | None:
    return (db.query(ClientAccess)
        .join(OrderClientAccess, OrderClientAccess.client_id == ClientAccess.id)
        .filter(OrderClientAccess.order_id == order_id)
        .first())

def require_personal_order_admin(admin: dict):
    if (admin.get("username") or "").lower() not in settings.personal_order_admin_list:
        raise HTTPException(403, "Tu usuario no está habilitado para pedidos personales")

def ensure_optional_email_column():
    schema=settings.db_schema if engine.dialect.name=="postgresql" else None
    inspector=inspect(engine)
    columns={c["name"] for c in inspector.get_columns("client_access", schema=schema)}
    if "email" in columns:
        return
    if schema:
        safe_schema=schema.replace('"','""')
        table=f'"{safe_schema}"."client_access"'
    else:
        table="client_access"
    with engine.begin() as conn:
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN email VARCHAR(254)")

def ensure_order_type_column():
    schema=settings.db_schema if engine.dialect.name=="postgresql" else None
    inspector=inspect(engine)
    columns={c["name"] for c in inspector.get_columns("orders", schema=schema)}
    if "order_type" in columns:
        return
    if schema:
        safe_schema=schema.replace('"','""')
        table=f'"{safe_schema}"."orders"'
    else:
        table="orders"
    with engine.begin() as conn:
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN order_type VARCHAR(20) NOT NULL DEFAULT 'customer'")

def ensure_order_item_variant_column():
    schema=settings.db_schema if engine.dialect.name=="postgresql" else None
    inspector=inspect(engine)
    columns={c["name"] for c in inspector.get_columns("order_items", schema=schema)}
    if "variant_note" in columns:
        return
    if schema:
        safe_schema=schema.replace('"','""')
        table=f'"{safe_schema}"."order_items"'
    else:
        table="order_items"
    with engine.begin() as conn:
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN variant_note VARCHAR(160)")

def tier_total(product: Product, qty: int) -> float:
    tiers = sorted(product.price_tiers or [], key=lambda x: int(x["qty"]), reverse=True)
    if not tiers: return money(product.sale) * qty
    remaining, total = qty, 0.0
    for t in tiers:
        pack = int(t["qty"]); count = remaining // pack
        total += count * float(t["total"]); remaining -= count * pack
    if remaining: total += remaining * money(product.sale)
    return total

def cost_tier_total(product: Product, qty: int) -> float:
    tiers = sorted(product.price_tiers or [], key=lambda x: int(x["qty"]), reverse=True)
    if not tiers: return money(product.cost) * qty
    remaining, total = qty, 0.0
    for t in tiers:
        pack = int(t["qty"]); count = remaining // pack
        total += count * float(t["total"]); remaining -= count * pack
    if remaining: total += remaining * money(product.cost)
    return total

def order_view(order: Order, public=False):
    subtotal = sum(money(i.line_total_sale) for i in order.items)
    cost = sum(money(i.line_total_cost) for i in order.items)
    shipping = money(order.shipping)
    data = {
        "id": order.id, "number": order.number, "public_token": order.public_token,
        "customer_name": order.customer_name, "order_type": order.order_type, "internal": order.order_type=="internal", "status": order.status,
        "status_label": STATUS_LABELS.get(order.status, order.status),
        "editable": order.status in CLIENT_EDITABLE_STATUSES,
        "shipping": shipping, "subtotal": subtotal, "total": subtotal + shipping,
        "created_at": order.created_at.isoformat(), "updated_at": order.updated_at.isoformat(),
        "payment_reported": bool(order.payment_reported_at),
        "items": [{"id":i.id,"kind":i.kind,"reference_id":i.reference_id,"name":i.snapshot_name,"quantity":i.quantity,
            "unit_sale":money(i.unit_sale),"line_total_sale":money(i.line_total_sale),
            "line_name":i.line_name,"flavor":i.flavor,"size_ml":i.size_ml,"nicotine_mg":i.nicotine_mg,"variant_note":i.variant_note}
            for i in order.items],
        "events": [{"type":e.event_type,"detail":e.detail,"created_at":e.created_at.isoformat()} for e in order.events],
    }
    if not public:
        data.update({"cost":cost,"profit":subtotal-cost})
        for out,item in zip(data["items"],order.items):
            out["unit_cost"]=money(item.unit_cost); out["line_total_cost"]=money(item.line_total_cost)
            out["profit"]=money(item.line_total_sale)-money(item.line_total_cost)
    if public and order.status in {"awaiting_payment","paid","supplier_ordered","supplier_received","ready","delivered"}:
        data["payment"]={"alias":settings.payment_alias,"holder":settings.payment_holder,"cvu":settings.payment_cvu}
    return data

def ensure_client_order(db: Session, order: Order, client: dict):
    link = db.query(OrderClientAccess).filter(
        OrderClientAccess.order_id == order.id,
        OrderClientAccess.client_id == client["id"]
    ).first()
    if not link:
        raise HTTPException(403, "Este pedido no pertenece a tu cuenta")

@app.on_event("startup")
def startup():
    if engine.dialect.name == "postgresql" and settings.db_schema:
        safe_schema = settings.db_schema.replace('"', '""')
        with engine.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA IF NOT EXISTS "{safe_schema}"')
    Base.metadata.create_all(bind=engine)
    ensure_optional_email_column()
    ensure_order_type_column()
    ensure_order_item_variant_column()
    db=SessionLocal()
    try:
        seed(db)
        seed_admins(db)
    finally: db.close()

@app.get("/api/health")
def health(db: Session=Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"ok":True,"database":"ok"}

@app.post("/api/client/login")
def client_login(payload: ClientLogin, db: Session=Depends(get_db)):
    return login_client(payload.username, payload.phone, db)

@app.get("/api/client/me")
def client_me(client: dict=Depends(require_client)):
    return {"id":client["id"],"username":client["username"],"email":client.get("email")}

@app.patch("/api/client/email")
def client_update_email(payload: ClientEmailUpdate, client: dict=Depends(require_client), db: Session=Depends(get_db)):
    row=db.get(ClientAccess,client["id"])
    if not row: raise HTTPException(404,"Cliente no encontrado")
    row.email=normalize_email(payload.email)
    db.commit(); db.refresh(row)
    return {"id":row.id,"username":row.username,"email":row.email}

@app.get("/api/client/orders")
def client_orders(client: dict=Depends(require_client), db: Session=Depends(get_db)):
    orders=(db.query(Order)
        .join(OrderClientAccess, OrderClientAccess.order_id == Order.id)
        .options(joinedload(Order.items), joinedload(Order.events))
        .filter(OrderClientAccess.client_id == client["id"], Order.status!="cancelled")
        .order_by(Order.created_at.desc())
        .all())
    return [order_view(order, public=True) for order in orders]

@app.get("/api/catalog")
def catalog(client: dict=Depends(require_client), db: Session=Depends(get_db)):
    lines=db.query(LiquidLine).options(joinedload(LiquidLine.flavors),joinedload(LiquidLine.prices)).filter(LiquidLine.active==True).all()
    products=db.query(Product).filter(Product.active==True).order_by(Product.category,Product.sort_order).all()
    return {
        "liquid_lines":[{"id":l.id,"slug":l.slug,"name":l.name,"nicotine_options":l.nicotine_options,
            "flavors":sorted([f.name for f in l.flavors if f.active]),
            "prices":sorted([{"size_ml":p.size_ml,"sale":money(p.sale)} for p in l.prices],key=lambda x:x["size_ml"])} for l in lines],
        "products":[{"id":p.id,"sku":p.sku,"name":p.name,"category":p.category,"sale":money(p.sale),
            "image_url":p.image_url,"price_tiers":p.price_tiers or []} for p in products]
    }

@app.post("/api/orders")
def create_order(payload: OrderCreate, background_tasks: BackgroundTasks, client: dict=Depends(require_client), db: Session=Depends(get_db)):
    order=Order(number="TEMP",customer_name=client["username"],order_type="customer",status="received")
    db.add(order); db.flush(); order.number=f"VV-{datetime.utcnow():%y%m%d}-{order.id:04d}"
    db.add(OrderClientAccess(order_id=order.id, client_id=client["id"]))
    for it in payload.items:
        if it.kind=="liquid":
            line=db.query(LiquidLine).filter(LiquidLine.slug==it.line_slug,LiquidLine.active==True).first()
            if not line or not it.flavor or it.size_ml is None or it.nicotine_mg is None:
                raise HTTPException(400,"Líquido incompleto")
            if it.nicotine_mg not in (line.nicotine_options or []):
                raise HTTPException(400,"MG de nicotina no válido")
            fl=db.query(LiquidFlavor).filter(LiquidFlavor.line_id==line.id,func.lower(LiquidFlavor.name)==it.flavor.lower(),LiquidFlavor.active==True).first()
            price=db.query(LiquidPrice).filter(LiquidPrice.line_id==line.id,LiquidPrice.size_ml==it.size_ml).first()
            if not fl or not price: raise HTTPException(400,"Sabor o medida no válido")
            uc,us=money(price.cost),money(price.sale); total_c,total_s=uc*it.quantity,us*it.quantity
            name=f"{line.name} · {fl.name} · {it.size_ml}ml · {it.nicotine_mg}mg"
            db.add(OrderItem(order_id=order.id,kind="liquid",reference_id=line.id,snapshot_name=name,line_name=line.name,
                flavor=fl.name,size_ml=it.size_ml,nicotine_mg=it.nicotine_mg,quantity=it.quantity,
                unit_cost=uc,unit_sale=us,line_total_cost=total_c,line_total_sale=total_s))
        elif it.kind=="product":
            p=db.get(Product,it.reference_id)
            if not p or not p.active: raise HTTPException(400,"Producto no válido")
            note=normalize_variant_note(it.variant_note)
            total_s=tier_total(p,it.quantity); total_c=total_s
            unit=total_s/it.quantity
            name=p.name + (f" · Preferencia: {note}" if note else "")
            db.add(OrderItem(order_id=order.id,kind="product",reference_id=p.id,snapshot_name=name,variant_note=note,quantity=it.quantity,
                unit_cost=unit,unit_sale=unit,line_total_cost=total_c,line_total_sale=total_s))
        else: raise HTTPException(400,"Tipo de item no válido")
    db.add(OrderEvent(order_id=order.id,event_type="created",detail=f"Pedido recibido desde la cuenta {client['username']}"))
    db.commit()
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.id==order.id).first()
    view=order_view(order,public=True)
    background_tasks.add_task(
        send_new_order_email,
        order.id,
        order.number,
        order.customer_name,
        view["total"],
        [{"quantity":i["quantity"],"name":i["name"],"line_total":i["line_total_sale"]} for i in view["items"]],
    )
    return view

@app.get("/api/orders/public/{token}")
def public_order(token: str, client: dict=Depends(require_client), db: Session=Depends(get_db)):
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.public_token==token).first()
    if not order: raise HTTPException(404,"Pedido no encontrado")
    ensure_client_order(db,order,client)
    return order_view(order,public=True)

@app.put("/api/orders/public/{token}")
def edit_public_order(token: str, payload: OrderCreate, background_tasks: BackgroundTasks, client: dict=Depends(require_client), db: Session=Depends(get_db)):
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.public_token==token).first()
    if not order: raise HTTPException(404,"Pedido no encontrado")
    ensure_client_order(db,order,client)
    if order.status not in CLIENT_EDITABLE_STATUSES:
        raise HTTPException(409,"El pedido ya fue enviado al proveedor y no puede modificarse")

    new_items=[]
    for it in payload.items:
        if it.kind=="liquid":
            line=db.query(LiquidLine).filter(LiquidLine.slug==it.line_slug,LiquidLine.active==True).first()
            if not line or not it.flavor or it.size_ml is None or it.nicotine_mg is None:
                raise HTTPException(400,"Líquido incompleto")
            if it.nicotine_mg not in (line.nicotine_options or []):
                raise HTTPException(400,"MG de nicotina no válido")
            fl=db.query(LiquidFlavor).filter(LiquidFlavor.line_id==line.id,func.lower(LiquidFlavor.name)==it.flavor.lower(),LiquidFlavor.active==True).first()
            price=db.query(LiquidPrice).filter(LiquidPrice.line_id==line.id,LiquidPrice.size_ml==it.size_ml).first()
            if not fl or not price: raise HTTPException(400,"Sabor o medida no válido")
            uc,us=money(price.cost),money(price.sale)
            new_items.append(OrderItem(order_id=order.id,kind="liquid",reference_id=line.id,
                snapshot_name=f"{line.name} · {fl.name} · {it.size_ml}ml · {it.nicotine_mg}mg",
                line_name=line.name,flavor=fl.name,size_ml=it.size_ml,nicotine_mg=it.nicotine_mg,
                quantity=it.quantity,unit_cost=uc,unit_sale=us,
                line_total_cost=uc*it.quantity,line_total_sale=us*it.quantity))
        elif it.kind=="product":
            p=db.get(Product,it.reference_id)
            if not p or not p.active: raise HTTPException(400,"Producto no válido")
            note=normalize_variant_note(it.variant_note)
            total_s=tier_total(p,it.quantity); unit=total_s/it.quantity
            name=p.name + (f" · Preferencia: {note}" if note else "")
            new_items.append(OrderItem(order_id=order.id,kind="product",reference_id=p.id,
                snapshot_name=name,variant_note=note,quantity=it.quantity,unit_cost=unit,unit_sale=unit,
                line_total_cost=total_s,line_total_sale=total_s))
        else:
            raise HTTPException(400,"Tipo de item no válido")

    db.query(OrderItem).filter(OrderItem.order_id==order.id).delete(synchronize_session=False)
    db.flush()
    db.add_all(new_items)
    db.add(OrderEvent(order_id=order.id,event_type="client_edited",detail="Pedido modificado por el cliente"))
    db.commit()
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.id==order.id).first()
    view=order_view(order,public=True)
    background_tasks.add_task(
        send_order_edited_email,
        order.id,
        order.number,
        order.customer_name,
        view["total"],
        [{"quantity":i["quantity"],"name":i["name"],"line_total":i["line_total_sale"]} for i in view["items"]],
    )
    return view

@app.delete("/api/orders/public/{token}")
def delete_public_order(token: str, client: dict=Depends(require_client), db: Session=Depends(get_db)):
    order=db.query(Order).options(joinedload(Order.events)).filter(Order.public_token==token).first()
    if not order: raise HTTPException(404,"Pedido no encontrado")
    ensure_client_order(db,order,client)
    if order.status not in CLIENT_EDITABLE_STATUSES:
        raise HTTPException(409,"El pedido ya fue enviado al proveedor y no puede eliminarse")
    previous=STATUS_LABELS.get(order.status,order.status)
    order.status="cancelled"
    db.add(OrderEvent(order_id=order.id,event_type="client_cancelled",detail=f"Pedido eliminado por el cliente (estado anterior: {previous})"))
    db.commit()
    return {"ok":True,"number":order.number}

@app.post("/api/orders/public/{token}/payment-reported")
def payment_reported(token: str, background_tasks: BackgroundTasks, client: dict=Depends(require_client), db: Session=Depends(get_db)):
    order=db.query(Order).options(joinedload(Order.items)).filter(Order.public_token==token).first()
    if not order: raise HTTPException(404,"Pedido no encontrado")
    ensure_client_order(db,order,client)
    if order.status!="awaiting_payment": raise HTTPException(400,"El pedido todavía no está esperando pago")
    order.payment_reported_at=datetime.utcnow()
    db.add(OrderEvent(order_id=order.id,event_type="payment_reported",detail="El cliente informó que realizó la transferencia"))
    db.commit()
    total=sum(money(i.line_total_sale) for i in order.items)+money(order.shipping)
    background_tasks.add_task(send_payment_reported_email,order.id,order.number,order.customer_name,total)
    return {"ok":True}

@app.post("/api/admin/login")
def admin_login(payload: AdminLogin, db: Session=Depends(get_db)): return {"token":login(payload.username, payload.password, db)}

@app.get("/api/admin/users/admins")
def admin_users(admin: dict=Depends(require_admin), db: Session=Depends(get_db)):
    rows=db.query(AdminUser).order_by(AdminUser.username).all()
    return [{"id":a.id,"username":a.username,"active":a.active,"created_at":a.created_at.isoformat(),"current":a.id==admin["id"]} for a in rows]

@app.post("/api/admin/users/admins")
def admin_create_user(payload: AdminUserCreate, admin: dict=Depends(require_admin), db: Session=Depends(get_db)):
    username=normalize_username(payload.username)
    if db.query(AdminUser).filter(AdminUser.username==username).first():
        raise HTTPException(409,"Ese administrador ya existe")
    row=AdminUser(username=username,password_hash=hash_password(payload.password),active=True)
    db.add(row)
    try:
        db.commit(); db.refresh(row)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409,"Ese administrador ya existe")
    return {"id":row.id,"username":row.username,"active":row.active,"created_at":row.created_at.isoformat(),"current":False}

@app.patch("/api/admin/users/admins/{admin_id}")
def admin_patch_user(admin_id:int,payload:AdminUserPatch,admin:dict=Depends(require_admin),db:Session=Depends(get_db)):
    row=db.get(AdminUser,admin_id)
    if not row: raise HTTPException(404,"Administrador no encontrado")
    if payload.active is False and row.id==admin["id"]:
        raise HTTPException(409,"No podés bloquear tu propia cuenta")
    if payload.active is False and row.active:
        active_count=db.query(AdminUser).filter(AdminUser.active==True).count()
        if active_count<=1:
            raise HTTPException(409,"Debe quedar al menos un administrador activo")
    if payload.username is not None:
        row.username=normalize_username(payload.username)
    if payload.password is not None:
        row.password_hash=hash_password(payload.password)
    if payload.active is not None:
        row.active=payload.active
    try:
        db.commit(); db.refresh(row)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409,"Ese nombre de administrador ya está en uso")
    return {"id":row.id,"username":row.username,"active":row.active,"created_at":row.created_at.isoformat(),"current":row.id==admin["id"]}

@app.get("/api/admin/me")
def admin_me(admin: dict=Depends(require_admin)):
    return {
        "id": admin["id"],
        "username": admin["username"],
        "personal_order_enabled": (admin["username"] or "").lower() in settings.personal_order_admin_list,
    }

@app.post("/api/admin/personal/orders")
def create_personal_order(payload: OrderCreate, admin: dict=Depends(require_admin), db: Session=Depends(get_db)):
    require_personal_order_admin(admin)
    order=Order(number="TEMP",customer_name=admin["username"],order_type="internal",status="received")
    db.add(order); db.flush(); order.number=f"VP-{datetime.utcnow():%y%m%d}-{order.id:04d}"

    for it in payload.items:
        if it.kind=="liquid":
            line=db.query(LiquidLine).filter(LiquidLine.slug==it.line_slug,LiquidLine.active==True).first()
            if not line or not it.flavor or it.size_ml is None or it.nicotine_mg is None:
                raise HTTPException(400,"Líquido incompleto")
            if it.nicotine_mg not in (line.nicotine_options or []):
                raise HTTPException(400,"MG de nicotina no válido")
            fl=db.query(LiquidFlavor).filter(
                LiquidFlavor.line_id==line.id,
                func.lower(LiquidFlavor.name)==it.flavor.lower(),
                LiquidFlavor.active==True
            ).first()
            price=db.query(LiquidPrice).filter(LiquidPrice.line_id==line.id,LiquidPrice.size_ml==it.size_ml).first()
            if not fl or not price: raise HTTPException(400,"Sabor o medida no válido")
            unit=money(price.cost); total=unit*it.quantity
            db.add(OrderItem(
                order_id=order.id,kind="liquid",reference_id=line.id,
                snapshot_name=f"{line.name} · {fl.name} · {it.size_ml}ml · {it.nicotine_mg}mg",
                line_name=line.name,flavor=fl.name,size_ml=it.size_ml,nicotine_mg=it.nicotine_mg,
                quantity=it.quantity,unit_cost=unit,unit_sale=unit,
                line_total_cost=total,line_total_sale=total
            ))
        elif it.kind=="product":
            p=db.get(Product,it.reference_id)
            if not p or not p.active: raise HTTPException(400,"Producto no válido")
            note=normalize_variant_note(it.variant_note)
            total=cost_tier_total(p,it.quantity); unit=total/it.quantity
            name=p.name + (f" · Preferencia: {note}" if note else "")
            db.add(OrderItem(
                order_id=order.id,kind="product",reference_id=p.id,snapshot_name=name,variant_note=note,
                quantity=it.quantity,unit_cost=unit,unit_sale=unit,
                line_total_cost=total,line_total_sale=total
            ))
        else:
            raise HTTPException(400,"Tipo de item no válido")

    db.add(OrderEvent(
        order_id=order.id,event_type="internal_created",
        detail=f"Pedido personal creado por {admin['username']} a precio de costo"
    ))
    db.commit()
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.id==order.id).first()
    return order_view(order)

@app.put("/api/admin/personal/orders/{order_id}")
def edit_personal_order(order_id: int, payload: OrderCreate, admin: dict=Depends(require_admin), db: Session=Depends(get_db)):
    require_personal_order_admin(admin)
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.id==order_id).first()
    if not order or order.order_type!="internal":
        raise HTTPException(404,"Pedido personal no encontrado")
    if order.customer_name.lower()!=admin["username"].lower():
        raise HTTPException(403,"Este pedido personal pertenece a otro administrador")
    if order.status not in CLIENT_EDITABLE_STATUSES:
        raise HTTPException(409,"El pedido ya fue enviado al proveedor y no puede modificarse")

    new_items=[]
    for it in payload.items:
        if it.kind=="liquid":
            line=db.query(LiquidLine).filter(LiquidLine.slug==it.line_slug,LiquidLine.active==True).first()
            if not line or not it.flavor or it.size_ml is None or it.nicotine_mg is None:
                raise HTTPException(400,"Líquido incompleto")
            if it.nicotine_mg not in (line.nicotine_options or []):
                raise HTTPException(400,"MG de nicotina no válido")
            fl=db.query(LiquidFlavor).filter(
                LiquidFlavor.line_id==line.id,
                func.lower(LiquidFlavor.name)==it.flavor.lower(),
                LiquidFlavor.active==True
            ).first()
            price=db.query(LiquidPrice).filter(LiquidPrice.line_id==line.id,LiquidPrice.size_ml==it.size_ml).first()
            if not fl or not price: raise HTTPException(400,"Sabor o medida no válido")
            unit=money(price.cost); total=unit*it.quantity
            new_items.append(OrderItem(
                order_id=order.id,kind="liquid",reference_id=line.id,
                snapshot_name=f"{line.name} · {fl.name} · {it.size_ml}ml · {it.nicotine_mg}mg",
                line_name=line.name,flavor=fl.name,size_ml=it.size_ml,nicotine_mg=it.nicotine_mg,
                quantity=it.quantity,unit_cost=unit,unit_sale=unit,
                line_total_cost=total,line_total_sale=total
            ))
        elif it.kind=="product":
            p=db.get(Product,it.reference_id)
            if not p or not p.active: raise HTTPException(400,"Producto no válido")
            note=normalize_variant_note(it.variant_note)
            total=cost_tier_total(p,it.quantity); unit=total/it.quantity
            name=p.name + (f" · Preferencia: {note}" if note else "")
            new_items.append(OrderItem(
                order_id=order.id,kind="product",reference_id=p.id,snapshot_name=name,variant_note=note,
                quantity=it.quantity,unit_cost=unit,unit_sale=unit,
                line_total_cost=total,line_total_sale=total
            ))
        else:
            raise HTTPException(400,"Tipo de item no válido")

    db.query(OrderItem).filter(OrderItem.order_id==order.id).delete(synchronize_session=False)
    db.flush(); db.add_all(new_items)
    db.add(OrderEvent(order_id=order.id,event_type="internal_edited",detail=f"Pedido personal modificado por {admin['username']}"))
    db.commit()
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.id==order.id).first()
    return order_view(order)

@app.get("/api/admin/catalog",dependencies=[Depends(require_admin)])
def admin_catalog(db: Session=Depends(get_db)):
    lines=db.query(LiquidLine).options(joinedload(LiquidLine.flavors),joinedload(LiquidLine.prices)).filter(LiquidLine.active==True).all()
    products=db.query(Product).filter(Product.active==True).order_by(Product.category,Product.sort_order).all()
    return {
        "liquid_lines":[{"id":l.id,"slug":l.slug,"name":l.name,"nicotine_options":l.nicotine_options,
            "flavors":sorted([f.name for f in l.flavors if f.active]),
            "prices":sorted([{"size_ml":p.size_ml,"cost":money(p.cost),"sale":money(p.sale),
                "profit":money(p.sale)-money(p.cost)} for p in l.prices],key=lambda x:x["size_ml"])} for l in lines],
        "products":[{"id":p.id,"sku":p.sku,"name":p.name,"category":p.category,
            "cost":money(p.cost),"sale":money(p.sale),"profit":money(p.sale)-money(p.cost),
            "image_url":p.image_url,"price_tiers":p.price_tiers or []} for p in products]
    }

@app.get("/api/admin/clients",dependencies=[Depends(require_admin)])
def admin_clients(db: Session=Depends(get_db)):
    rows=db.query(ClientAccess).order_by(ClientAccess.username).all()
    return [{"id":c.id,"username":c.username,"phone":c.phone,"email":c.email,"active":c.active,"created_at":c.created_at.isoformat()} for c in rows]

@app.post("/api/admin/clients",dependencies=[Depends(require_admin)])
def admin_create_client(payload: ClientCreate, db: Session=Depends(get_db)):
    username=normalize_username(payload.username)
    phone=normalize_phone(payload.phone)
    email=normalize_email(payload.email)
    if len(phone)<6: raise HTTPException(400,"Número de teléfono inválido")
    client=ClientAccess(username=username,phone=phone,email=email,active=True)
    db.add(client)
    try:
        db.commit(); db.refresh(client)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409,"El usuario o teléfono ya está registrado")
    return {"id":client.id,"username":client.username,"phone":client.phone,"email":client.email,"active":client.active}

@app.patch("/api/admin/clients/{client_id}",dependencies=[Depends(require_admin)])
def admin_patch_client(client_id:int,payload:ClientPatch,db:Session=Depends(get_db)):
    client=db.get(ClientAccess,client_id)
    if not client: raise HTTPException(404,"Cliente no encontrado")
    if payload.username is not None: client.username=normalize_username(payload.username)
    if payload.phone is not None:
        phone=normalize_phone(payload.phone)
        if len(phone)<6: raise HTTPException(400,"Número de teléfono inválido")
        client.phone=phone
    if payload.email is not None: client.email=normalize_email(payload.email)
    if payload.active is not None: client.active=payload.active
    try:
        db.commit(); db.refresh(client)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409,"El usuario o teléfono ya está registrado")
    return {"id":client.id,"username":client.username,"phone":client.phone,"email":client.email,"active":client.active}

@app.get("/api/admin/orders",dependencies=[Depends(require_admin)])
def admin_orders(db: Session=Depends(get_db)):
    orders=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).order_by(Order.created_at.desc()).all()
    return [order_view(o) for o in orders]

@app.put("/api/admin/orders/{order_id}/items")
def admin_edit_order_items(order_id:int,payload:OrderCreate,background_tasks:BackgroundTasks,admin:dict=Depends(require_admin),db:Session=Depends(get_db)):
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.id==order_id).first()
    if not order: raise HTTPException(404,"Pedido no encontrado")
    if order.order_type=="internal":
        raise HTTPException(400,"Los pedidos personales se editan desde Pedido personal")
    if order.status not in CLIENT_EDITABLE_STATUSES:
        raise HTTPException(409,"El pedido ya fue enviado al proveedor y no puede modificarse")

    new_items=[]
    for it in payload.items:
        if it.kind=="liquid":
            line=db.query(LiquidLine).filter(LiquidLine.slug==it.line_slug,LiquidLine.active==True).first()
            if not line or not it.flavor or it.size_ml is None or it.nicotine_mg is None:
                raise HTTPException(400,"Líquido incompleto")
            if it.nicotine_mg not in (line.nicotine_options or []):
                raise HTTPException(400,"MG de nicotina no válido")
            fl=db.query(LiquidFlavor).filter(
                LiquidFlavor.line_id==line.id,
                func.lower(LiquidFlavor.name)==it.flavor.lower(),
                LiquidFlavor.active==True
            ).first()
            price=db.query(LiquidPrice).filter(LiquidPrice.line_id==line.id,LiquidPrice.size_ml==it.size_ml).first()
            if not fl or not price: raise HTTPException(400,"Sabor o medida no válido")
            uc,us=money(price.cost),money(price.sale)
            new_items.append(OrderItem(
                order_id=order.id,kind="liquid",reference_id=line.id,
                snapshot_name=f"{line.name} · {fl.name} · {it.size_ml}ml · {it.nicotine_mg}mg",
                line_name=line.name,flavor=fl.name,size_ml=it.size_ml,nicotine_mg=it.nicotine_mg,
                quantity=it.quantity,unit_cost=uc,unit_sale=us,
                line_total_cost=uc*it.quantity,line_total_sale=us*it.quantity
            ))
        elif it.kind=="product":
            p=db.get(Product,it.reference_id)
            if not p or not p.active: raise HTTPException(400,"Producto no válido")
            note=normalize_variant_note(it.variant_note)
            total_s=tier_total(p,it.quantity)
            total_c=total_s
            unit=total_s/it.quantity
            name=p.name + (f" · Preferencia: {note}" if note else "")
            new_items.append(OrderItem(
                order_id=order.id,kind="product",reference_id=p.id,
                snapshot_name=name,variant_note=note,quantity=it.quantity,
                unit_cost=unit,unit_sale=unit,
                line_total_cost=total_c,line_total_sale=total_s
            ))
        else:
            raise HTTPException(400,"Tipo de item no válido")

    if not new_items:
        raise HTTPException(400,"El pedido debe tener al menos un producto")

    db.query(OrderItem).filter(OrderItem.order_id==order.id).delete(synchronize_session=False)
    db.flush()
    db.add_all(new_items)
    db.add(OrderEvent(
        order_id=order.id,
        event_type="admin_edited",
        detail=f"Pedido modificado por administrador {admin['username']}"
    ))
    db.commit()

    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.id==order.id).first()
    view=order_view(order)

    customer=client_for_order(db,order.id)
    if customer and customer.email:
        background_tasks.add_task(
            send_client_order_updated_email,
            customer.email,order.public_token,order.number,order.customer_name,admin["username"],view["total"],
            [{"quantity":i["quantity"],"name":i["name"],"line_total":i["line_total_sale"]} for i in view["items"]],
        )

    return view

@app.patch("/api/admin/orders/{order_id}",dependencies=[Depends(require_admin)])
def patch_order(order_id:int,payload:OrderAdminPatch,background_tasks:BackgroundTasks,db:Session=Depends(get_db)):
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.id==order_id).first()
    if not order: raise HTTPException(404,"Pedido no encontrado")
    status_change=None
    if payload.shipping is not None and float(order.shipping)!=payload.shipping:
        order.shipping=payload.shipping
        db.add(OrderEvent(order_id=order.id,event_type="shipping_changed",detail=f"Envío actualizado a ARS {payload.shipping:,.0f}"))
    if payload.status is not None:
        if payload.status not in STATUSES: raise HTTPException(400,"Estado inválido")
        if payload.status!=order.status:
            old=STATUS_LABELS.get(order.status,order.status); new=STATUS_LABELS[payload.status]
            order.status=payload.status
            status_change=(old,new)
            db.add(OrderEvent(order_id=order.id,event_type="status_changed",detail=f"Estado: {old} → {new}"))
    db.commit()
    order=db.query(Order).options(joinedload(Order.items),joinedload(Order.events)).filter(Order.id==order.id).first()
    view=order_view(order)
    if status_change and order.order_type!="internal":
        customer=client_for_order(db,order.id)
        if customer and customer.email:
            background_tasks.add_task(
                send_client_status_email,customer.email,order.public_token,order.number,order.customer_name,
                status_change[0],status_change[1],view["total"]
            )
        else:
            logging.getLogger("valhalla.notifications").warning(
                "Cambio de estado sin email de cliente: pedido=%s cliente=%s",
                order.number, order.customer_name
            )
    return view

@app.get("/api/admin/metrics",dependencies=[Depends(require_admin)])
def metrics(db: Session=Depends(get_db)):
    customer_orders=db.query(Order).options(joinedload(Order.items)).filter(
        Order.status.in_(ACTIVE_ORDER_STATUSES),
        Order.order_type=="customer"
    ).all()
    supplier_orders=db.query(Order).options(joinedload(Order.items)).filter(
        Order.status.in_(ACTIVE_ORDER_STATUSES)
    ).all()

    sales=sum(sum(money(i.line_total_sale) for i in o.items) for o in customer_orders)
    sales_cost=sum(sum(money(i.line_total_cost) for i in o.items) for o in customer_orders)
    supplier_cost=sum(sum(money(i.line_total_cost) for i in o.items) for o in supplier_orders)
    shipping=sum(money(o.shipping) for o in customer_orders)

    personal_cost=max(0.0,supplier_cost-sales_cost)
    sales_margin=sales-sales_cost
    net_result=sales-supplier_cost

    return {
        "scope":"active",
        "orders":len(customer_orders),
        "sales":sales,
        "cost":sales_cost,
        "sales_cost":sales_cost,
        "supplier_cost":supplier_cost,
        "personal_cost":personal_cost,
        "profit":sales_margin,
        "sales_margin":sales_margin,
        "net_result":net_result,
        "shipping":shipping,
        "new":sum(1 for o in customer_orders if o.status=="received"),
    }

@app.post("/api/admin/supplier-batches",dependencies=[Depends(require_admin)])
def create_batch(payload:BatchCreate,background_tasks:BackgroundTasks,db:Session=Depends(get_db)):
    orders=db.query(Order).options(joinedload(Order.items)).filter(Order.id.in_(payload.order_ids)).all()
    if len(orders)!=len(set(payload.order_ids)): raise HTTPException(400,"Hay pedidos inválidos")
    batch=SupplierBatch(number="TEMP",order_ids=payload.order_ids,extra_items=payload.extra_items)
    db.add(batch); db.flush(); batch.number=f"ANU-{datetime.utcnow():%y%m%d}-{batch.id:03d}"
    changed=[]
    for o in orders:
        if o.status in {"received","reviewed","awaiting_payment","paid"}:
            old=STATUS_LABELS.get(o.status,o.status)
            o.status="supplier_ordered"
            changed.append((o,old,STATUS_LABELS["supplier_ordered"]))
            db.add(OrderEvent(order_id=o.id,event_type="supplier_batch",detail=f"Incluido en {batch.number}"))
    db.commit(); db.refresh(batch)
    for o,old,new in changed:
        if o.order_type=="internal":
            continue
        customer=client_for_order(db,o.id)
        if customer and customer.email:
            total=sum(money(i.line_total_sale) for i in o.items)+money(o.shipping)
            background_tasks.add_task(
                send_client_status_email,customer.email,o.public_token,o.number,o.customer_name,old,new,total
            )
    return batch_export_payload(batch,orders)

def batch_export_payload(batch:SupplierBatch,orders:list[Order]):
    grouped=defaultdict(int)
    for o in orders:
        for i in o.items: grouped[i.snapshot_name]+=i.quantity
    for x in batch.extra_items or []: grouped[str(x.get("name","Extra"))]+=int(x.get("quantity",1))
    rows=[{"name":name,"quantity":qty} for name,qty in sorted(grouped.items())]
    text="\n".join(f"{r['quantity']} x {r['name']}" for r in rows)
    return {"id":batch.id,"number":batch.number,"rows":rows,"text":text,"created_at":batch.created_at.isoformat()}

@app.get("/api/admin/supplier-batches/{batch_id}/export",dependencies=[Depends(require_admin)])
def export_batch(batch_id:int,format:str="txt",db:Session=Depends(get_db)):
    batch=db.get(SupplierBatch,batch_id)
    if not batch: raise HTTPException(404,"Ronda no encontrada")
    orders=db.query(Order).options(joinedload(Order.items)).filter(Order.id.in_(batch.order_ids)).all()
    payload=batch_export_payload(batch,orders)
    if format=="csv":
        s=io.StringIO(); w=csv.writer(s); w.writerow(["Cantidad","Producto"])
        for r in payload["rows"]: w.writerow([r["quantity"],r["name"]])
        return Response(s.getvalue(),media_type="text/csv",headers={"Content-Disposition":f'attachment; filename="{batch.number}.csv"'})
    return Response(payload["text"],media_type="text/plain; charset=utf-8",headers={"Content-Disposition":f'attachment; filename="{batch.number}.txt"'})
