import io
import json
import os
import sqlite3
import threading
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from PIL import Image, UnidentifiedImageError
from flask import Flask, request, jsonify, send_file, Response, redirect, url_for, render_template_string
import engine

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 180 * 1024 * 1024
lock = threading.Lock()
processing = threading.Lock()
jobs = {}
data_dir = Path(os.environ.get("DATA_DIR", str(Path(__file__).parent / "data")))
data_dir.mkdir(parents=True, exist_ok=True)
database = data_dir / "library.sqlite3"

def connect():
    db = sqlite3.connect(database, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db

with connect() as db:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS manga (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, title_key TEXT UNIQUE NOT NULL,
            cover BLOB
        );
        CREATE TABLE IF NOT EXISTS chapters (
            id TEXT PRIMARY KEY, manga_id TEXT NOT NULL REFERENCES manga(id),
            title TEXT NOT NULL, created INTEGER NOT NULL DEFAULT (unixepoch())
        );
        CREATE TABLE IF NOT EXISTS pages (
            chapter_id TEXT NOT NULL REFERENCES chapters(id), number INTEGER NOT NULL,
            image BLOB NOT NULL, PRIMARY KEY (chapter_id, number)
        );
    """)

def cover_image(raw):
    with Image.open(io.BytesIO(raw)) as image:
        image.thumbnail((360, 480))
        out = io.BytesIO()
        image.convert("RGB").save(out, "JPEG", quality=85)
        return out.getvalue()

def process_page(item):
    link, referer = item
    try:
        raw, _ = engine.fetch(link, referer)
        with Image.open(io.BytesIO(raw)) as candidate:
            if candidate.width < 200 or candidate.height < 200:
                return None
            candidate.verify()
    except (requests.RequestException, UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None
    return engine.translate_page(raw)[0]

@app.get("/")
def home():
    html = Path(__file__).with_name("web.html").read_text(encoding="utf-8-sig")
    initial = json.dumps(library_data(), ensure_ascii=True).replace("<", "\\u003c")
    return Response(html.replace("__LIBRARY_DATA__", initial), mimetype="text/html")

def library_data():
    with connect() as db:
        works = db.execute("SELECT id, title FROM manga ORDER BY title_key").fetchall()
        result = []
        for work in works:
            chapters = db.execute("""
                SELECT c.id, c.title, (SELECT count(*) FROM pages p WHERE p.chapter_id=c.id) AS count
                FROM chapters c WHERE manga_id=? ORDER BY created DESC, c.rowid DESC
            """, (work["id"],)).fetchall()
            result.append({"id":work["id"], "title":work["title"],
                           "chapters":[dict(c) for c in chapters]})
    return result

@app.get("/api/library")
def library():
    return jsonify(library_data())

@app.get("/api/backup/<ident>")
def backup_chapter(ident):
    with connect() as db:
        chapter = db.execute("""
            SELECT c.id,c.title,m.id AS manga_id,m.title AS manga_title
            FROM chapters c JOIN manga m ON m.id=c.manga_id WHERE c.id=?
        """, (ident,)).fetchone()
        if not chapter:
            return "Not found", 404
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("chapter.json", json.dumps(dict(chapter), ensure_ascii=False))
            for row in db.execute("SELECT number,image FROM pages WHERE chapter_id=? ORDER BY number", (ident,)):
                archive.writestr(f"{row['number']}.png", row["image"])
    out.seek(0)
    return send_file(out, mimetype="application/zip", as_attachment=True, download_name=ident+".zip")

@app.post("/api/restore")
def restore_chapter():
    upload = request.files.get("backup")
    if not upload:
        return jsonify(error="اختر نسخة فصل احتياطية"), 400
    try:
        with zipfile.ZipFile(upload.stream) as archive:
            meta = json.loads(archive.read("chapter.json"))
            chapter_id = uuid.UUID(meta["id"]).hex
            manga_id = uuid.UUID(meta["manga_id"]).hex
            title, work = str(meta["title"]).strip(), str(meta["manga_title"]).strip()
            names = sorted((n for n in archive.namelist() if n.endswith(".png") and n[:-4].isdigit()),
                           key=lambda n: int(n[:-4]))
            if not title or not work or not names:
                raise ValueError()
            first = archive.read(names[0])
            cover = cover_image(first)
            with connect() as db:
                exists = db.execute("SELECT 1 FROM chapters WHERE id=?", (chapter_id,)).fetchone()
                if exists and not meta.get("partial"):
                    return jsonify(message="الفصل موجود بالفعل")
                key = " ".join(work.split()).casefold()
                existing = db.execute("SELECT id FROM manga WHERE title_key=?", (key,)).fetchone()
                if existing:
                    manga_id = existing["id"]
                else:
                    db.execute("INSERT INTO manga VALUES (?,?,?,?)", (manga_id,work,key,cover))
                if not exists:
                    db.execute("INSERT INTO chapters (id,manga_id,title) VALUES (?,?,?)", (chapter_id,manga_id,title))
                for name in names:
                    image = archive.read(name)
                    with Image.open(io.BytesIO(image)) as candidate:
                        candidate.verify()
                    db.execute("INSERT OR IGNORE INTO pages VALUES (?,?,?)", (chapter_id,int(name[:-4]),image))
        return jsonify(message="تمت استعادة الفصل")
    except (ValueError, KeyError, TypeError, OSError, zipfile.BadZipFile, json.JSONDecodeError):
        return jsonify(error="ملف النسخة الاحتياطية غير صالح"), 400

@app.post("/api/import")
def import_chapter():
    url = request.args.get("url", "").strip()
    title = request.args.get("title", "").strip()
    work = request.args.get("manga", "").strip()
    try:
        return jsonify(id=queue_import(url, title, work))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

def queue_import(url, title, work):
    if not url or not title or not work:
        raise ValueError("أدخل رابط الفصل واسم المانجا واسم الفصل")
    ident = uuid.uuid4().hex
    job = {"status":"processing", "message":"جارٍ جلب الفصل"}
    with lock:
        jobs[ident] = job

    def run():
        try:
            urls, referer = engine.links(url)
            if not urls:
                raise ValueError("لم تظهر صور قابلة للاستيراد من الرابط.")
            images = []
            skipped = 0
            with processing:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    for i, result in enumerate(pool.map(process_page, ((link, referer) for link in urls))):
                        job["message"] = f"معالجة الصفحة {i+1} من {len(urls)}"
                        if result is None:
                            skipped += 1
                        else:
                            images.append(result)
            if not images:
                raise ValueError("لم يتمكن الموقع من توفير صور صفحات صالحة.")
            cover = cover_image(images[0])
            with connect() as db:
                key = " ".join(work.split()).casefold()
                existing = db.execute("SELECT id FROM manga WHERE title_key=?", (key,)).fetchone()
                manga_id = existing["id"] if existing else uuid.uuid4().hex
                if not existing:
                    db.execute("INSERT INTO manga VALUES (?,?,?,?)", (manga_id, work, key, cover))
                db.execute("INSERT INTO chapters (id,manga_id,title) VALUES (?,?,?)", (ident,manga_id,title))
                db.executemany("INSERT INTO pages VALUES (?,?,?)",
                               ((ident, n, image) for n,image in enumerate(images)))
            with lock:
                message = "اكتملت الترجمة" + (f". تم تجاوز {skipped} ملفات غير صالحة أو صغيرة." if skipped else "")
                job.update(status="complete", chapter=ident, manga=manga_id, message=message)
        except Exception as exc:
            with lock:
                job.update(status="failed", message="تعذر الاستيراد أو الترجمة: " + str(exc))

    threading.Thread(target=run, daemon=True).start()
    return ident

@app.post("/translate")
def translate_form():
    try:
        ident = queue_import(request.form.get("url", "").strip(),
                             request.form.get("title", "").strip(),
                             request.form.get("manga", "").strip())
    except ValueError as exc:
        return render_job(str(exc), False), 400
    return redirect(url_for("job_page", ident=ident), code=303)

def render_job(message, processing):
    return render_template_string("""<!doctype html>
    <html lang="ar" dir="rtl"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    {% if processing %}<meta http-equiv="refresh" content="4">{% endif %}
    <title>Manga Studio | الترجمة</title>
    <style>body{background:#101117;color:#f2f2f7;font:18px/1.7 system-ui;margin:0;padding:24px}
    main{max-width:680px;margin:12vh auto;background:#1a1c25;border:1px solid #30333f;border-radius:18px;padding:24px}
    a{color:#b4a7ff}</style></head><body><main>
    <h1>{{ 'جارٍ ترجمة الفصل' if processing else 'حالة الترجمة' }}</h1>
    <p>{{ message }}</p>
    {% if processing %}<p>ستتحدث الصفحة تلقائيًا. أبقِها مفتوحة.</p>{% endif %}
    <a href="{{ url_for('home') }}">العودة إلى المكتبة</a>
    </main></body></html>""", message=message, processing=processing)

@app.get("/status/<ident>")
def job_page(ident):
    with lock:
        job = dict(jobs.get(ident, {}))
    if job.get("status") == "complete":
        return redirect(url_for("home") + "#work/" + job["manga"])
    if not job:
        return render_job("انتهت جلسة المعالجة. تحقق من المكتبة قبل إعادة المحاولة.", False)
    return render_job(job.get("message", "جارٍ المعالجة"), job.get("status") == "processing")

@app.get("/api/job/<ident>")
def progress(ident):
    with lock:
        return jsonify(jobs.get(ident, {"status":"unknown"}))

@app.get("/cover/<ident>")
def cover(ident):
    with connect() as db:
        row = db.execute("SELECT cover FROM manga WHERE id=?", (ident,)).fetchone()
    if not row or not row["cover"]:
        return "Not found", 404
    return send_file(io.BytesIO(row["cover"]), mimetype="image/jpeg")

@app.get("/api/chapter/<ident>")
def chapter_info(ident):
    with connect() as db:
        row = db.execute("SELECT id,title,manga_id FROM chapters WHERE id=?", (ident,)).fetchone()
        count = db.execute("SELECT count(*) FROM pages WHERE chapter_id=?", (ident,)).fetchone()[0]
    if not row:
        return jsonify(error="الفصل غير موجود"), 404
    return jsonify(**dict(row), count=count)

@app.get("/page/<ident>/<int:number>")
def page(ident, number):
    with connect() as db:
        row = db.execute("SELECT image FROM pages WHERE chapter_id=? AND number=?", (ident,number)).fetchone()
    if not row:
        return "Not found", 404
    return send_file(io.BytesIO(row["image"]), mimetype="image/png")
