import io
import uuid
import threading
import requests
from PIL import Image, UnidentifiedImageError
from flask import Flask, request, jsonify, send_file
from pathlib import Path
import engine

app = Flask(__name__)
lock = threading.Lock()
jobs = {}
chapters = {}
processing = threading.Lock()

class MyMemory:
    def __init__(self, **kwargs):
        pass
    def translate(self, text):
        r = requests.get("https://api.mymemory.translated.net/get",
                         params={"q":text, "langpair":"en|ar"}, timeout=30)
        r.raise_for_status()
        data = r.json()
        if int(data.get("responseStatus", 0)) != 200:
            raise ValueError("تعذرت الترجمة أو تم بلوغ حد الخدمة")
        return data["responseData"]["translatedText"]

engine.GoogleTranslator = MyMemory

@app.get("/")
def home():
    return send_file(Path(__file__).with_name("web.html"))

@app.get("/api/library")
def library():
    with lock:
        return jsonify([{k:c[k] for k in ("id","title","pages")} for c in chapters.values()])

@app.post("/api/import")
def import_chapter():
    url = request.args.get("url", "").strip()
    title = request.args.get("title", "").strip() or "فصل مترجم"
    if not url:
        return jsonify(error="أدخل رابط الفصل"), 400
    ident = uuid.uuid4().hex
    job = {"status":"processing", "message":"جارٍ جلب الفصل"}
    with lock:
        jobs[ident] = job
    def run():
        try:
            urls, referer = engine.links(url)
            if not urls:
                raise ValueError("لم تظهر صور قابلة للاستيراد. قد لا يسمح الموقع بالاستيراد المباشر.")
            pages, images = [], {}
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
                    name = f"{len(pages)+1:04d}.png"
                    pages.append(name)
                    images[name] = result
            if not pages:
                raise ValueError("لم يتمكن الموقع من توفير صور صفحات صالحة. قد يكون الرابط يعرض صفحة ويب بدلاً من الصور أو يمنع تنزيلها.")
            with lock:
                chapters[ident] = {"id":ident,"title":title,"pages":pages,"images":images}
                message = "اكتملت الترجمة" + (f". تم تجاوز {skipped} ملفات غير صالحة أو صغيرة." if skipped else "")
                job.update(status="complete", chapter=ident, message=message)
        except Exception as exc:
            with lock:
                job.update(status="failed", message="تعذر الاستيراد أو الترجمة: " + str(exc))
    threading.Thread(target=run, daemon=True).start()
    return jsonify(id=ident)

@app.get("/api/job/<ident>")
def progress(ident):
    with lock:
        return jsonify(jobs.get(ident, {"status":"unknown"}))

@app.get("/page/<ident>/<name>")
def page(ident, name):
    with lock:
        chapter = chapters.get(ident)
        data = chapter["images"].get(name) if chapter else None
    if data is None:
        return "Not found", 404
    return send_file(io.BytesIO(data), mimetype="image/png")

