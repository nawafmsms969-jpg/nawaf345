import io
import os
import sqlite3
import threading
import uuid
from pathlib import Path

import requests
from PIL import Image, UnidentifiedImageError
from flask import Flask, request, jsonify, send_file
import engine

app = Flask(__name__)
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

class MyMemory:
    def __init__(self, **kwargs):
        pass

    def translate(self, text):
        response = requests.get("https://api.mymemory.translated.net/get",
                                params={"q":text, "langpair":"en|ar"}, timeout=30)
        response.raise_for_status()
        data = response.json()
        if int(data.get("responseStatus", 0)) != 200:
            raise ValueError("تعذرت الترجمة أو تم بلوغ حد الخدمة")
        return data["responseData"]["translatedText"]

engine.GoogleTranslator = MyMemory

def cover_image(raw):
    with Image.open(io.BytesIO(raw)) as image:
        image.thumbnail((360, 480))
        out = io.BytesIO()
        image.convert("RGB").save(out, "JPEG", quality=85)
        return out.getvalue()

@app.get("/")
def home():
    return send_file(Path(__file__).with_name("web.html"))

@app.get("/api/library")
def library():
    with connect() as db:
        works = db.execute("SELECT id, title FROM manga ORDER BY title_key").fetchall()
        result = []
        for work in works:
            chapters = db.execute("""
                SELECT id, title FROM chapters WHERE manga_id=? ORDER BY created DESC, rowid DESC
            """, (work["id"],)).fetchall()
            result.append({"id":work["id"], "title":work["title"],
                           "chapters":[dict(c) for c in chapters]})
    return jsonify(result)

@app.post("/api/import")
def import_chapter():
    url = request.args.get("url", "").strip()
    title = request.args.get("title", "").strip()
    work = request.args.get("manga", "").strip()
    if not url or not title or not work:
        return jsonify(error="أدخل رابط الفصل واسم المانجا واسم الفصل"), 400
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
                for i, link in enumerate(urls):
                    job["message"] = f"ترجمة الصفحة {i+1} من {len(urls)}"
                    try:
                        raw, _ = engine.fetch(link, referer)
                        with Image.open(io.BytesIO(raw)) as candidate:
                            if candidate.width < 200 or candidate.height < 200:
                                skipped += 1
                                continue
                            candidate.verify()
                    except (requests.RequestException, UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
                        skipped += 1
                        continue
                    result, _ = engine.translate_page(raw)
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
    return jsonify(id=ident)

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
