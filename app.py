import base64, html, io, json, os, re, sqlite3, tempfile, time, traceback, zipfile
import pymupdf
from PIL import Image, ImageOps
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(tempfile.gettempdir(), "neopdf.db")  # always writable (Render, Vercel, local)
SITE = "https://neopdf-7vgc.onrender.com"
app = FastAPI(title="Neopdf")

@app.exception_handler(Exception)
async def crash(request, exc):
    traceback.print_exc()  # full error appears in Render logs
    return JSONResponse({"detail": f"Server error: {type(exc).__name__}: {exc}"}, status_code=500)
tpl = Jinja2Templates(directory=os.path.join(BASE, "templates"))

TOOLS = [
    dict(id="merge", name="Merge", icon="🔗", d="Combine PDFs with auto-bookmarks", multi=True, acc=".pdf"),
    dict(id="split", name="Split", icon="✂️", d="By page ranges or every page", multi=False, acc=".pdf"),
    dict(id="compress", name="Compress", icon="🗜️", d="Shrink size, 3 levels", multi=False, acc=".pdf"),
    dict(id="img2pdf", name="Image → PDF", icon="🖼️", d="JPG, PNG, WebP to PDF", multi=True, acc="image/*"),
    dict(id="create", name="Create", icon="📝", d="Text or HTML to PDF", multi=False, acc=""),
    dict(id="studio", name="Edit Studio", icon="🎛️", d="Reorder, rotate, delete, watermark", multi=False, acc=".pdf"),
    dict(id="lock", name="Protect / Unlock", icon="🔐", d="AES-256 password", multi=False, acc=".pdf"),
    dict(id="redact", name="Smart Redact", icon="🕶️", d="Auto-hide emails, phones, Aadhaar, PAN", multi=False, acc=".pdf"),
]
PRESETS = {
    "email": r"[\w.+-]+@[\w-]+\.[\w.-]+",
    "phone": r"(?:\+91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}",
    "aadhaar": r"\b\d{4}\s?\d{4}\s?\d{4}\b",
    "pan": r"\b[A-Z]{5}\d{4}[A-Z]\b",
    "card": r"\b(?:\d[ -]?){13,16}\b",
}

def db():
    c = sqlite3.connect(DB)
    c.execute("CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, tool TEXT, bin INT, bout INT, ts REAL)")
    return c

def log(tool, a, b):  # only anonymous numbers are stored, never files
    try:
        with db() as c:
            c.execute("INSERT INTO runs(tool,bin,bout,ts) VALUES(?,?,?,?)", (tool, a, b, time.time()))
    except Exception:
        pass

def opn(d, pw=""):
    try:
        doc = pymupdf.open(stream=d, filetype="pdf")
    except Exception:
        raise HTTPException(400, "This is not a valid PDF")
    if doc.needs_pass and not doc.authenticate(pw):
        raise HTTPException(400, "PDF is password protected. Unlock it first.")
    return doc

def save(doc, **kw):
    return doc.tobytes(garbage=3, deflate=True, **kw)

def send(tool, data, name, a, mime="application/pdf", **h):
    log(tool, a, len(data))
    h.update({"Content-Disposition": f'attachment; filename="{name}"', "X-In": str(a), "X-Out": str(len(data))})
    return Response(data, media_type=mime, headers=h)

def pages(spec, n):
    out = []
    for part in re.split(r"[,\s]+", spec.strip()):
        if not part:
            continue
        a, dash, b = part.partition("-")
        s = int(a) if a else 1
        e = (int(b) if b else n) if dash else s
        out += range(max(s, 1) - 1, min(e, n))
    return out

@app.get("/", response_class=HTMLResponse)
def landing(request: Request):
    return tpl.TemplateResponse(request, "landing.html", {"tools": TOOLS})

@app.get("/app", response_class=HTMLResponse)
def tool_app(request: Request):
    return tpl.TemplateResponse(request, "index.html", {"tools": TOOLS})

@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok"}

@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return f"User-agent: *\nAllow: /\nDisallow: /api/\n\nSitemap: {SITE}/sitemap.xml\n"

@app.get("/sitemap.xml")
def sitemap():
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{SITE}/</loc></url></urlset>'
    return Response(xml, media_type="application/xml")

@app.get("/api/stats")
def stats():
    try:
        with db() as c:
            n, i, o = c.execute("SELECT COUNT(*),COALESCE(SUM(bin),0),COALESCE(SUM(bout),0) FROM runs").fetchone()
    except Exception:
        n = i = o = 0
    return {"runs": n, "in": i, "out": o}

@app.post("/api/merge")
async def merge(files: list[UploadFile] = File(...)):
    fs = [(f.filename, await f.read()) for f in files]
    if len(fs) < 2:
        raise HTTPException(400, "Add at least 2 PDFs")
    o, toc = pymupdf.open(), []
    for name, d in fs:
        toc.append([1, name.rsplit(".", 1)[0], len(o) + 1])  # auto-bookmark per source file
        o.insert_pdf(opn(d))
    o.set_toc(toc)
    return send("merge", save(o), "merged.pdf", sum(len(d) for _, d in fs))

@app.post("/api/split")
async def split(file: UploadFile = File(...), mode: str = Form("ranges"), spec: str = Form("")):
    d = await file.read()
    doc = opn(d)
    n = len(doc)
    try:
        groups = [[i] for i in range(n)] if mode == "each" else [pages(g, n) for g in spec.split(",") if g.strip()]
    except ValueError:
        raise HTTPException(400, "Use ranges like 1-3, 5, 8-")
    groups = [g for g in groups if g]
    if not groups:
        raise HTTPException(400, "No valid pages selected")
    parts = []
    for g in groups:
        o = pymupdf.open()
        for i in g:
            o.insert_pdf(doc, from_page=i, to_page=i)
        parts.append(save(o))
    if len(parts) == 1:
        return send("split", parts[0], "split.pdf", len(d))
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        for k, p in enumerate(parts, 1):
            zf.writestr(f"part-{k}.pdf", p)
    return send("split", z.getvalue(), "split.zip", len(d), "application/zip")

@app.post("/api/compress")
async def compress(file: UploadFile = File(...), level: str = Form("medium")):
    d = await file.read()
    doc = opn(d)
    dpi, q = {"low": (200, 80), "medium": (130, 60), "high": (90, 40)}.get(level, (130, 60))
    try:
        doc.rewrite_images(dpi_threshold=dpi + 30, dpi_target=dpi, quality=q)
    except Exception:
        pass
    out = doc.tobytes(garbage=4, deflate=True, clean=True)
    return send("compress", out if len(out) < len(d) else d, "compressed.pdf", len(d))

@app.post("/api/img2pdf")
async def img2pdf(files: list[UploadFile] = File(...), size: str = Form("a4"), margin: int = Form(20)):
    o = pymupdf.open()
    total = 0
    for f in files:
        d = await f.read()
        total += len(d)
        try:
            im = ImageOps.exif_transpose(Image.open(io.BytesIO(d))).convert("RGB")
        except Exception:
            raise HTTPException(400, f"{f.filename} is not an image")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        if size == "fit":
            r, m = pymupdf.Rect(0, 0, im.width, im.height), 0
        else:
            r, m = pymupdf.paper_rect(size), max(margin, 0)
            if im.width > im.height:
                r = pymupdf.Rect(0, 0, r.height, r.width)
        pg = o.new_page(width=r.width, height=r.height)
        pg.insert_image(r + (m, m, -m, -m), stream=buf.getvalue())
    return send("img2pdf", save(o), "images.pdf", total)

@app.post("/api/create")
async def create(text: str = Form(...), title: str = Form(""), font: str = Form("sans-serif"), size: int = Form(12)):
    if not text.strip():
        raise HTTPException(400, "Write something first")
    body = text if text.lstrip().startswith("<") else "<p>" + html.escape(text).replace("\n", "<br>") + "</p>"
    head = f"<h1>{html.escape(title)}</h1>" if title.strip() else ""
    font = font if font in ("serif", "sans-serif", "monospace") else "sans-serif"
    css = f"body{{font-family:{font};font-size:{min(max(size, 6), 40)}pt}}"
    buf = io.BytesIO()
    w = pymupdf.DocumentWriter(buf)
    story = pymupdf.Story(html=head + body, user_css=css)
    mb = pymupdf.paper_rect("a4")
    where, more = mb + (50, 50, -50, -50), 1
    while more:
        dev = w.begin_page(mb)
        more, _ = story.place(where)
        story.draw(dev)
        w.end_page()
    w.close()
    return send("create", buf.getvalue(), "created.pdf", len(text))

@app.post("/api/thumbs")
async def thumbs(file: UploadFile = File(...)):
    doc = opn(await file.read())
    if len(doc) > 80:
        raise HTTPException(400, "Edit Studio supports up to 80 pages")
    return ["data:image/jpeg;base64," + base64.b64encode(doc[i].get_pixmap(dpi=36).tobytes("jpeg")).decode() for i in range(len(doc))]

@app.post("/api/studio")
async def studio(file: UploadFile = File(...), plan: str = Form(...), wm: str = Form(""), numbers: str = Form("")):
    d = await file.read()
    doc = opn(d)
    try:
        plan = json.loads(plan)
        doc.select([int(p["i"]) for p in plan])
    except Exception:
        raise HTTPException(400, "Keep at least one page")
    n = len(doc)
    for k, pg in enumerate(doc):
        r = pg.rect
        if wm.strip():
            fs = min(70, 900 / len(wm))
            pt = pymupdf.Point(r.width * 0.15, r.height * 0.55)
            pg.insert_text(pt, wm, fontsize=fs, color=(.5, .5, .5), fill_opacity=.3, morph=(pt, pymupdf.Matrix(45)))
        if numbers:
            pg.insert_textbox(pymupdf.Rect(0, r.height - 32, r.width, r.height - 10), f"{k + 1} / {n}", fontsize=10, align=1)
    for k, p in enumerate(plan):
        pg = doc[k]
        pg.set_rotation((pg.rotation + int(p.get("r", 0))) % 360)
    return send("studio", save(doc), "edited.pdf", len(d))

@app.post("/api/lock")
async def lock(file: UploadFile = File(...), mode: str = Form("protect"), password: str = Form("")):
    if not password:
        raise HTTPException(400, "Enter a password")
    d = await file.read()
    if mode == "unlock":
        out = save(opn(d, password), encryption=pymupdf.PDF_ENCRYPT_NONE)
    else:
        out = save(opn(d), encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw=password, owner_pw=password)
    return send("lock", out, "unlocked.pdf" if mode == "unlock" else "protected.pdf", len(d))

@app.post("/api/redact")
async def redact(file: UploadFile = File(...), kinds: list[str] = Form(default=[]), words: str = Form("")):
    d = await file.read()
    doc = opn(d)
    pats = [PRESETS[k] for k in kinds if k in PRESETS]
    ws = {w.strip() for w in words.split(",") if w.strip()}
    if not pats and not ws:
        raise HTTPException(400, "Choose what to redact")
    hits = 0
    for pg in doc:
        txt = pg.get_text()
        found = set(ws)
        for p in pats:
            found |= {m.group(0).strip() for m in re.finditer(p, txt)}
        for s in found:
            for r in pg.search_for(s):
                pg.add_redact_annot(r, fill=(0, 0, 0))
                hits += 1
        pg.apply_redactions()
    doc.set_metadata({})
    return send("redact", save(doc), "redacted.pdf", len(d), **{"X-Hits": str(hits)})
