import io
import os
import uuid
import threading
from pathlib import Path
from urllib.parse import urljoin, urlparse

import arabic_reshaper
import cv2
import numpy as np
import pytesseract
import requests
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify, render_template, send_file
from PIL import Image, ImageDraw, ImageFont, ImageOps, features
from bidi.algorithm import get_display
from translation import translate_lines

app = Flask(__name__, template_folder=".")
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
jobs = {}
guard = threading.Lock()
font_path = "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf"
bold_font_path = "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf"
if not Path(font_path).exists():
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
if not Path(bold_font_path).exists():
    bold_font_path = font_path
cv2.setNumThreads(1)
has_raqm = features.check_feature("raqm")

def arabic_layout(text):
    # RAQM handles shaping and bidirectional ordering itself.
    if has_raqm:
        return text, {"direction": "rtl", "language": "ar"}
    # BASIC expects already shaped, visually ordered glyphs.
    return get_display(arabic_reshaper.reshape(text)), {}

def fetch(url, referer=None):
    if urlparse(url).scheme not in ("http", "https"):
        raise ValueError("أدخل رابطاً يبدأ بـ https")
    headers = {"User-Agent": "MangaStudio/1.0"}
    if referer:
        headers["Referer"] = referer
    with requests.get(url, headers=headers, timeout=25, stream=True) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > 20 * 1024 * 1024:
                raise ValueError("الملف أكبر من الحجم المسموح")
        return bytes(data), response.url

def links(url):
    raw, final = fetch(url)
    soup = BeautifulSoup(raw, "html.parser")
    found = []
    for tag in soup.find_all("img"):
        src = tag.get("data-src") or tag.get("data-original") or tag.get("src")
        if not src or src.startswith("data:"):
            continue
        link = urljoin(final, src)
        if urlparse(link).scheme in ("http", "https") and link not in found:
            found.append(link)
    return found[:60], final

def recognize(image):
    # Small lettering benefits from a larger OCR input. Coordinates are
    # converted back to the original page before lettering.
    scale = min(2.0, max(1.0, 1600 / image.width),
                (18000000 / (image.width * image.height)) ** 0.5)
    sample = ImageOps.autocontrast(image.convert("L"))
    if scale > 1:
        sample = sample.resize((round(image.width*scale), round(image.height*scale)), Image.Resampling.LANCZOS)
    def scan(mode):
        return pytesseract.image_to_data(sample, lang="eng", config=f"--psm {mode}",
                                         output_type=pytesseract.Output.DICT)
    def score(data):
        return sum(len(word.strip()) for word, conf in zip(data["text"], data["conf"])
                   if float(conf) >= 25 and any(c.isalpha() for c in word))
    data = scan(3)
    if score(data) < 20:
        alternate = scan(11)
        if score(alternate) > score(data):
            data = alternate
    for field in ("left", "top", "width", "height"):
        data[field] = [round(value / scale) for value in data[field]]
    return data

def translate_page(raw):
    image = Image.open(io.BytesIO(raw)).convert("RGB")
    if image.width * image.height > 18000000:
        raise ValueError("أبعاد الصورة كبيرة جداً")
    rgb = np.array(image)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    data = recognize(image)
    groups = {}
    for i, word in enumerate(data["text"]):
        if not word.strip() or float(data["conf"][i]) < 25:
            continue
        key = (data["block_num"][i], data["par_num"][i])
        groups.setdefault(key, []).append(i)
    mask = np.zeros(gray.shape, np.uint8)
    regions = []
    entries = []
    for indices in groups.values():
        text = " ".join(data["text"][i] for i in indices)
        if not any(c.isalpha() for c in text):
            continue
        entries.append((indices, text))
    translations = translate_lines([text for _, text in entries])
    for (indices, text), translated in zip(entries, translations):
        if not translated:
            continue
        left, top = image.width, image.height
        right = bottom = 0
        for i in indices:
            x, y = data["left"][i], data["top"][i]
            w, h = data["width"][i], data["height"][i]
            left, top = min(left, x), min(top, y)
            right, bottom = max(right, x+w), max(bottom, y+h)
            # Limit cleanup to the dark lettering inside each word.
            patch = gray[y:y+h, x:x+w]
            _, ink = cv2.threshold(patch, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
            mask[y:y+h, x:x+w] = ink
        emphasis = text.endswith("!") or (len(text) > 3 and text.isupper())
        regions.append((left, top, right, bottom, translated, emphasis))
    if regions:
        mask = cv2.dilate(mask, np.ones((3, 3), np.uint8))
        rgb = cv2.inpaint(rgb, mask, 3, cv2.INPAINT_TELEA)
    result = Image.fromarray(rgb)
    # Keep full source resolution and letter small pages at a larger size.
    output_scale = min(1.5, max(1.0, 1200 / image.width),
                       (18000000 / (image.width * image.height)) ** 0.5)
    if output_scale > 1:
        result = result.resize((round(image.width*output_scale), round(image.height*output_scale)),
                               Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(result)
    for l, t, r, b, text, emphasis in regions:
        l, t, r, b = [round(v*output_scale) for v in (l, t, r, b)]
        width, height = max(20, round((r-l)*1.12)), max(16, round((b-t)*1.18))
        lines = []
        for size in range(min(32, height), 7, -1):
            layout = ImageFont.Layout.RAQM if has_raqm else ImageFont.Layout.BASIC
            font = ImageFont.truetype(bold_font_path if emphasis else font_path, size, layout_engine=layout)
            lines, line = [], ""
            for word in text.split():
                trial = (line + " " + word).strip()
                shaped, options = arabic_layout(trial)
                if line and draw.textlength(shaped, font=font, **options) > width:
                    lines.append(line)
                    line = word
                else:
                    line = trial
            if line:
                lines.append(line)
            if len(lines) * size * 1.2 <= height:
                break
        y = (t+b-len(lines)*size*1.2)/2
        for line in lines:
            shaped, options = arabic_layout(line)
            draw.text(((l+r)/2, y), shaped, font=font, fill="black", anchor="mt", **options)
            y += size*1.2
    out = io.BytesIO()
    result.save(out, format="PNG")
    return out.getvalue(), len(regions)

@app.get("/")
def home():
    return render_template("index.html")

@app.post("/api/import")
def start():
    url = request.form.get("url", "").strip()
    uploads = [f.read() for f in request.files.getlist("files") if f.filename]
    if not url and not uploads:
        return jsonify(error="أدخل رابطاً أو اختر صوراً"), 400
    ident = uuid.uuid4().hex
    job = {"status": "processing", "message": "جارٍ جلب الصفحات", "pages": []}
    with guard:
        jobs[ident] = job
    def run():
        try:
            urls, referer = links(url) if url else ([], "")
            if not urls and not uploads:
                raise ValueError("لم تظهر صور قابلة للاستيراد. جرّب رفع الصور المصرح بها.")
            total = len(uploads) + len(urls)
            for i in range(total):
                job["message"] = f"جارٍ ترجمة الصفحة {i+1} من {total}"
                raw = uploads[i] if i < len(uploads) else fetch(urls[i-len(uploads)], referer)[0]
                page, regions = translate_page(raw)
                job["pages"].append(page)
            job["status"] = "complete"
            job["message"] = "اكتملت المعالجة"
        except Exception as exc:
            job["status"] = "failed"
            job["message"] = "تعذرت المعالجة: " + str(exc)
    threading.Thread(target=run, daemon=True).start()
    return jsonify(id=ident)

@app.get("/api/job/<ident>")
def progress(ident):
    job = jobs.get(ident)
    if not job:
        return jsonify(status="missing"), 404
    return jsonify(status=job["status"], message=job["message"], count=len(job["pages"]))

@app.get("/api/page/<ident>/<int:index>")
def page(ident, index):
    job = jobs.get(ident)
    if not job or index >= len(job["pages"]):
        return jsonify(error="الصفحة غير متاحة"), 404
    return send_file(io.BytesIO(job["pages"][index]), mimetype="image/png")

