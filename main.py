import os
import json
import sqlite3
import httpx
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, JSONResponse
from apscheduler.schedulers.background import BackgroundScheduler

# ─── Configuración ───────────────────────────────────────────────────────────
STORE_URL    = os.getenv("SOURCE_STORE_URL", "https://www.arteyesencias.com")
MARKUP       = float(os.getenv("MARKUP", "1.30"))   # 30% de ganancia por defecto
DB_PATH      = os.getenv("DB_PATH", "productos.db")
SCRAPE_HOURS = int(os.getenv("SCRAPE_HOURS", "1"))

STORE_NAME   = "No Te Puede Faltar"
STORE_DESC   = "Tu tienda de artículos para el hogar, deco, bazar y más al mejor precio."
STORE_URL_MY = os.getenv("STORE_URL", "https://notepuedefaltar.shop")
WHATSAPP     = os.getenv("WHATSAPP", "")            # ej: "5491112345678"

# ─── Base de datos ────────────────────────────────────────────────────────────
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id            INTEGER PRIMARY KEY,
            slug          TEXT UNIQUE,
            name          TEXT,
            description   TEXT,
            price         REAL,
            original_price REAL,
            images        TEXT,
            category      TEXT,
            category_slug TEXT,
            stock         INTEGER,
            updated_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            slug  TEXT PRIMARY KEY,
            name  TEXT,
            total INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    conn.close()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ─── Scraper ──────────────────────────────────────────────────────────────────
def scrape_products():
    print("⏳ Iniciando scraping...")
    all_products = []
    page = 1

    with httpx.Client(timeout=30, follow_redirects=True) as client:
        while True:
            try:
                r = client.get(f"{STORE_URL}/productos.json?page={page}")
                if r.status_code != 200:
                    break
                data = r.json()
                products = data.get("products", [])
                if not products:
                    break
                all_products.extend(products)
                page += 1
            except Exception as e:
                print(f"Error en página {page}: {e}")
                break

    if not all_products:
        print("⚠️  Sin productos obtenidos. Revisar URL del origen.")
        return

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    category_counts = {}

    for p in all_products:
        name        = p.get("name", {}).get("es", "")
        slug        = p.get("handle", {}).get("es", str(p.get("id", "")))
        description = p.get("description", {}).get("es", "") or ""
        images_raw  = [img.get("src", "") for img in p.get("images", []) if img.get("src")]
        images      = json.dumps(images_raw)

        variants      = p.get("variants", [])
        orig_price    = float(variants[0].get("price", 0)) if variants else 0
        price         = round(orig_price * MARKUP, 2)
        stock         = sum((v.get("stock") or 0) for v in variants)

        cats          = p.get("categories", [])
        category      = cats[0].get("name", {}).get("es", "Sin categoría") if cats else "Sin categoría"
        category_slug = cats[0].get("handle", {}).get("es", "sin-categoria") if cats else "sin-categoria"

        c.execute("""
            INSERT OR REPLACE INTO products
              (id, slug, name, description, price, original_price, images, category, category_slug, stock)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (p.get("id"), slug, name, description, price, orig_price, images, category, category_slug, stock))

        if category_slug not in category_counts:
            category_counts[category_slug] = {"name": category, "total": 0}
        category_counts[category_slug]["total"] += 1

    # Actualizar tabla de categorías
    for slug, data in category_counts.items():
        c.execute("""
            INSERT OR REPLACE INTO categories (slug, name, total)
            VALUES (?, ?, ?)
        """, (slug, data["name"], data["total"]))

    conn.commit()
    conn.close()
    print(f"✅ Scraping completo: {len(all_products)} productos guardados.")


# ─── Helpers de consulta ──────────────────────────────────────────────────────
def parse_product(row):
    p = dict(row)
    p["images"] = json.loads(p["images"]) if p["images"] else []
    p["image"]  = p["images"][0] if p["images"] else "/static/img/placeholder.svg"
    return p


def fetch_products(category_slug=None, search=None, limit=None, offset=0):
    conn = get_db()
    c    = conn.cursor()

    query  = "SELECT * FROM products WHERE stock > 0"
    params = []

    if category_slug:
        query += " AND category_slug = ?"
        params.append(category_slug)
    if search:
        query += " AND name LIKE ?"
        params.append(f"%{search}%")

    query += " ORDER BY id DESC"
    if limit:
        query += f" LIMIT {limit} OFFSET {offset}"

    c.execute(query, params)
    rows = c.fetchall()
    conn.close()
    return [parse_product(r) for r in rows]


def count_products(category_slug=None, search=None):
    conn = get_db()
    c    = conn.cursor()
    query  = "SELECT COUNT(*) FROM products WHERE stock > 0"
    params = []
    if category_slug:
        query += " AND category_slug = ?"
        params.append(category_slug)
    if search:
        query += " AND name LIKE ?"
        params.append(f"%{search}%")
    c.execute(query, params)
    count = c.fetchone()[0]
    conn.close()
    return count


def fetch_categories():
    conn = get_db()
    c    = conn.cursor()
    c.execute("SELECT * FROM categories ORDER BY name")
    rows = c.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fetch_product_by_slug(slug):
    conn = get_db()
    c    = conn.cursor()
    c.execute("SELECT * FROM products WHERE slug = ?", (slug,))
    row = c.fetchone()
    conn.close()
    return parse_product(row) if row else None


# ─── App lifecycle ─────────────────────────────────────────────────────────────
scheduler = BackgroundScheduler()

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # Scrape inicial en hilo separado para no bloquear el arranque del servidor
    import threading
    threading.Thread(target=scrape_products, daemon=True).start()
    scheduler.add_job(scrape_products, "interval", hours=SCRAPE_HOURS)
    scheduler.start()
    yield
    scheduler.shutdown()


# ─── FastAPI ──────────────────────────────────────────────────────────────────
app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

PER_PAGE = 24

def base_ctx(request: Request, **kwargs):
    """Contexto base compartido en todas las páginas."""
    return {
        "request":    request,
        "categories": fetch_categories(),
        "store_name": STORE_NAME,
        "store_url":  STORE_URL_MY,
        "store_desc": STORE_DESC,
        "whatsapp":   WHATSAPP,
        **kwargs,
    }


# ─── Rutas ────────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    featured = fetch_products(limit=8)
    cats      = fetch_categories()
    return templates.TemplateResponse("index.html", base_ctx(
        request,
        featured=featured,
        cats=cats,
        title=f"{STORE_NAME} - Artículos para el hogar y más",
        canonical=STORE_URL_MY,
    ))


@app.get("/productos", response_class=HTMLResponse)
async def productos(request: Request, q: str = None, page: int = 1):
    offset   = (page - 1) * PER_PAGE
    products = fetch_products(search=q, limit=PER_PAGE, offset=offset)
    total    = count_products(search=q)
    pages    = (total + PER_PAGE - 1) // PER_PAGE
    return templates.TemplateResponse("listing.html", base_ctx(
        request,
        products=products,
        search=q,
        page=page,
        pages=pages,
        total=total,
        section_title="Todos los productos",
        title=f"Productos{' - '+q if q else ''} | {STORE_NAME}",
        canonical=f"{STORE_URL_MY}/productos",
    ))


@app.get("/categoria/{slug}", response_class=HTMLResponse)
async def categoria(request: Request, slug: str, page: int = 1):
    offset    = (page - 1) * PER_PAGE
    products  = fetch_products(category_slug=slug, limit=PER_PAGE, offset=offset)
    total     = count_products(category_slug=slug)
    pages     = (total + PER_PAGE - 1) // PER_PAGE
    cat_name  = products[0]["category"] if products else slug.replace("-", " ").title()
    return templates.TemplateResponse("listing.html", base_ctx(
        request,
        products=products,
        cat_slug=slug,
        page=page,
        pages=pages,
        total=total,
        section_title=cat_name,
        title=f"{cat_name} | {STORE_NAME}",
        canonical=f"{STORE_URL_MY}/categoria/{slug}",
    ))


@app.get("/producto/{slug}", response_class=HTMLResponse)
async def producto(request: Request, slug: str):
    product  = fetch_product_by_slug(slug)
    if not product:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    related  = fetch_products(category_slug=product["category_slug"], limit=4)
    related  = [r for r in related if r["slug"] != slug][:4]
    return templates.TemplateResponse("producto.html", base_ctx(
        request,
        product=product,
        related=related,
        title=f"{product['name']} | {STORE_NAME}",
        canonical=f"{STORE_URL_MY}/producto/{slug}",
        og_image=product["image"],
        og_desc=product["description"][:160] if product["description"] else STORE_DESC,
    ))


# Sitemap XML para SEO
@app.get("/sitemap.xml")
async def sitemap():
    conn = get_db()
    c    = conn.cursor()
    c.execute("SELECT slug FROM products WHERE stock > 0")
    slugs = [r[0] for r in c.fetchall()]
    c.execute("SELECT slug FROM categories")
    cats  = [r[0] for r in c.fetchall()]
    conn.close()

    urls = [STORE_URL_MY, f"{STORE_URL_MY}/productos"]
    for s in cats:
        urls.append(f"{STORE_URL_MY}/categoria/{s}")
    for s in slugs:
        urls.append(f"{STORE_URL_MY}/producto/{s}")

    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    for u in urls:
        xml += f"  <url><loc>{u}</loc></url>\n"
    xml += "</urlset>"

    from fastapi.responses import Response
    return Response(content=xml, media_type="application/xml")


# robots.txt
@app.get("/robots.txt")
async def robots():
    from fastapi.responses import PlainTextResponse
    content = f"User-agent: *\nAllow: /\nSitemap: {STORE_URL_MY}/sitemap.xml\n"
    return PlainTextResponse(content)
