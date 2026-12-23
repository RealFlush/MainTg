#!/usr/bin/env python3
"""Генератор фактов и креативных карточек для Telegram-канала."""
import argparse
import json
import html as html_lib
import logging
import math
import os
import random
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from fact_quality import (extract_grounding_sources, extract_search_entry_point, extract_search_queries, find_near_duplicate, has_grounding_support, has_independent_sources)

DB_PATH = Path(os.getenv("DB_PATH", "facts.sqlite"))
OUT_DIR = Path(os.getenv("OUT_DIR", "cards_out"))
CHANNEL_NAME = os.getenv("CHANNEL_NAME", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODELS = [
    m.strip()
    for m in os.getenv(
        "GEMINI_MODELS",
        "gemini-flash-lite-latest,gemini-2.5-flash-lite,gemini-3.5-flash-lite",
    ).split(",")
    if m.strip()
]

W, H = 1200, 675
MAX_BATCH_COUNT = 20
MAX_PROMPT_LENGTH = 500
MIN_BODY_LENGTH = 450
MAX_BODY_LENGTH = 650
GENERATION_ATTEMPTS = 2
MIN_GROUNDING_SOURCES = 2
DUPLICATE_CHECK_LIMIT = 250

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("main_tg")

BOLD_FONTS = [
    os.getenv("FONT_BOLD", ""),
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
REG_FONTS = [
    os.getenv("FONT_REGULAR", ""),
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "/Library/Fonts/Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _first_existing(paths):
    return next((p for p in paths if p and Path(p).is_file()), None)


BOLD_PATH = _first_existing(BOLD_FONTS)
REG_PATH = _first_existing(REG_FONTS)
_font_cache: dict = {}


def get_font(size: int, bold: bool = True):
    path = BOLD_PATH if bold else REG_PATH
    key = (path, size)
    if key not in _font_cache:
        try:
            _font_cache[key] = (
                ImageFont.truetype(path, size) if path else ImageFont.load_default(size)
            )
        except (OSError, TypeError):
            _font_cache[key] = ImageFont.load_default()
    return _font_cache[key]


PALETTES = [
    {"name": "night_aurora", "bg_top": (8, 12, 30), "bg_bot": (30, 16, 70),
     "accents": [(56, 189, 248), (168, 85, 247), (244, 114, 182)],
     "accent": (250, 204, 21), "ink": (255, 255, 255),
     "pill_bg": (15, 23, 42, 225), "pill_fg": (250, 204, 21)},
    {"name": "deep_teal", "bg_top": (5, 38, 42), "bg_bot": (12, 78, 72),
     "accents": [(45, 212, 191), (134, 239, 172), (14, 165, 233)],
     "accent": (94, 234, 212), "ink": (240, 253, 250),
     "pill_bg": (240, 253, 250, 235), "pill_fg": (5, 38, 42)},
    {"name": "sunset_rose", "bg_top": (46, 16, 60), "bg_bot": (136, 19, 55),
     "accents": [(251, 113, 133), (251, 146, 60), (253, 224, 71)],
     "accent": (253, 224, 71), "ink": (255, 255, 255),
     "pill_bg": (255, 255, 255, 235), "pill_fg": (136, 19, 55)},
    {"name": "forest_lime", "bg_top": (4, 28, 18), "bg_bot": (22, 84, 48),
     "accents": [(190, 242, 100), (52, 211, 153), (250, 250, 229)],
     "accent": (190, 242, 100), "ink": (250, 250, 245),
     "pill_bg": (4, 28, 18, 230), "pill_fg": (190, 242, 100)},
    {"name": "paper_ink", "bg_top": (251, 246, 236), "bg_bot": (238, 216, 186),
     "accents": [(234, 88, 12), (30, 64, 175), (22, 163, 74)],
     "accent": (234, 88, 12), "ink": (28, 25, 23),
     "pill_bg": (28, 25, 23, 235), "pill_fg": (251, 246, 236)},
]


def gradient(c_top, c_bot):
    mask = Image.linear_gradient("L").resize((W, H))
    top = Image.new("RGB", (W, H), c_top)
    bot = Image.new("RGB", (W, H), c_bot)
    return Image.composite(bot, top, mask)


def bg_aurora(rng, pal):
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    falloff = ImageOps.invert(Image.radial_gradient("L"))
    for _ in range(rng.randint(4, 6)):
        r = rng.randint(260, 520)
        alpha = rng.randint(120, 210)
        cx, cy = rng.randint(0, W), rng.randint(0, H)
        color = rng.choice(pal["accents"])
        mask = falloff.resize((2 * r, 2 * r)).point(lambda v: v * alpha // 255)
        solid = Image.new("RGBA", (2 * r, 2 * r), color + (255,))
        solid.putalpha(mask)
        blob = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        blob.paste(solid, (cx - r, cy - r))
        canvas = Image.alpha_composite(canvas, blob)
    return canvas.filter(ImageFilter.GaussianBlur(24))


def bg_shapes(rng, pal):
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for _ in range(rng.randint(14, 22)):
        color = rng.choice(pal["accents"]) + (rng.randint(50, 120),)
        cx, cy = rng.randint(0, W), rng.randint(0, H)
        r = rng.randint(50, 220)
        kind = rng.choice(["circle", "ring", "tri", "hex"])
        if kind == "circle":
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color)
        elif kind == "ring":
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color, width=rng.randint(6, 16))
        else:
            n = 3 if kind == "tri" else 6
            rot = rng.uniform(0, math.tau)
            pts = [
                (cx + r * math.cos(rot + i * math.tau / n), cy + r * math.sin(rot + i * math.tau / n))
                for i in range(n)
            ]
            d.polygon(pts, fill=color)
    return layer


def bg_waves(rng, pal):
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    n = rng.randint(14, 22)
    for i in range(n):
        base_y = H * i / n - 40
        amp = rng.uniform(20, 70)
        f1, f2 = rng.uniform(0.004, 0.011), rng.uniform(0.01, 0.02)
        ph = rng.uniform(0, math.tau)
        color = pal["accents"][i % len(pal["accents"])] + (rng.randint(50, 130),)
        pts = [
            (x, base_y + amp * math.sin(x * f1 + ph) + amp * 0.35 * math.sin(x * f2 + 2 * ph))
            for x in range(-20, W + 40, 12)
        ]
        d.line(pts, fill=color, width=rng.choice([2, 3, 4]))
    return layer


def bg_dots(rng, pal):
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    step = rng.choice([34, 42, 50])
    cx0, cy0 = rng.randint(0, W), rng.randint(0, H)
    for y in range(0, H + step, step):
        for x in range(0, W + step, step):
            t = max(0.0, 1 - math.hypot(x - cx0, y - cy0) / 900)
            r = step * 0.45 * t ** 1.2
            if r < 1:
                continue
            alpha = int(40 + 200 * t)
            d.ellipse([x - r, y - r, x + r, y + r], fill=pal["accent"] + (alpha,))
    return layer


def bg_stars(rng, pal):
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    pts = [(rng.uniform(0, W), rng.uniform(0, H)) for _ in range(rng.randint(45, 70))]
    for i, (x1, y1) in enumerate(pts):
        for x2, y2 in pts[i + 1:]:
            dist = math.hypot(x2 - x1, y2 - y1)
            if dist < 180:
                a = int(120 * (1 - dist / 180))
                d.line([(x1, y1), (x2, y2)], fill=pal["accent"] + (a,), width=1)
    for x, y in pts:
        r = rng.uniform(1.5, 4)
        d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, 230))
    return layer


STYLE_FUNCS = {
    "aurora": bg_aurora, "shapes": bg_shapes, "waves": bg_waves,
    "dots": bg_dots, "stars": bg_stars,
}


def compose_background(seed: int, pal: dict, style: str) -> Image.Image:
    rng = random.Random(seed * 7919 + 1)
    base = gradient(pal["bg_top"], pal["bg_bot"]).convert("RGBA")
    img = Image.alpha_composite(base, STYLE_FUNCS[style](rng, pal))
    vignette = Image.radial_gradient("L").resize((W, H)).point(lambda v: int(v * 0.6))
    shade = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    shade.putalpha(vignette)
    img = Image.alpha_composite(img, shade)
    grain = Image.effect_noise((W, H), 40).convert("RGBA")
    grain.putalpha(Image.new("L", (W, H), 14))
    return Image.alpha_composite(img, grain)


def wrap_text(d, text, font, max_w):
    words = text.split()
    if not words:
        return []
    lines, cur = [], words[0]
    for w in words[1:]:
        test = f"{cur} {w}"
        if d.textlength(test, font=font) <= max_w:
            cur = test
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def fit_hero(d, text, max_w, max_h):
    for size in range(96, 35, -6):
        font = get_font(size)
        lines = wrap_text(d, text, font, max_w)
        line_h = int(size * 1.2)
        if len(lines) <= 4 and len(lines) * line_h <= max_h:
            return font, lines, line_h
    font = get_font(36)
    return font, wrap_text(d, text, font, max_w), 46


def draw_pill(d, text, y, pal):
    text = (text or "").strip().upper()
    if not text:
        return
    f = get_font(26)
    x0, y0, x1, y1 = d.textbbox((0, 0), text, font=f)
    bw, bh = (x1 - x0) + 56, (y1 - y0) + 26
    bx = (W - bw) // 2
    d.rounded_rectangle([bx, y, bx + bw, y + bh], radius=bh // 2, fill=pal["pill_bg"])
    d.text((bx + 28 - x0, y + 13 - y0), text, font=f, fill=pal["pill_fg"] + (255,))


def render_card(out_path: Path, top_label: str, bottom_label: str, highlight: str,
                pal: dict, style: str, seed: int):
    img = compose_background(seed, pal, style)
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    light_theme = sum(pal["ink"]) < 400
    outline = (255, 255, 255, 200) if light_theme else (0, 0, 0, 160)
    accent = pal["accent"] + (255,)
    d.rounded_rectangle([24, 24, W - 24, H - 24], radius=28, outline=pal["accent"] + (90,), width=2)
    d.text((56, -30), "\u201C", font=get_font(300), fill=pal["accent"] + (90,))
    draw_pill(d, top_label, 44, pal)
    draw_pill(d, bottom_label, int(H * 0.80), pal)
    hero = (highlight or "").strip()
    font, lines, line_h = fit_hero(d, hero, W - 200, int(H * 0.44))
    block_h = len(lines) * line_h
    top = (H - block_h) // 2 - 10
    last_base = top
    for i, line in enumerate(lines):
        base_y = top + i * line_h + int(line_h * 0.8)
        last_base = base_y
        is_accent = i == len(lines) - 1 and len(lines) > 1
        color = accent if is_accent else pal["ink"] + (255,)
        d.text((W // 2 + 4, base_y + 6), line, font=font, anchor="ms", fill=(0, 0, 0, 110))
        d.text((W // 2, base_y), line, font=font, anchor="ms", fill=color,
               stroke_width=3, stroke_fill=outline)
    bar_y = last_base + 22
    d.rounded_rectangle([W // 2 - 70, bar_y, W // 2 + 70, bar_y + 8], radius=4, fill=accent)
    if CHANNEL_NAME:
        d.text((W - 60, H - 52), CHANNEL_NAME, font=get_font(22, bold=False),
               anchor="rs", fill=pal["ink"] + (200,))
    out = Image.alpha_composite(img, overlay).convert("RGB")
    out.save(out_path, format="JPEG", quality=93, optimize=True)


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                top_label TEXT,
                bottom_label TEXT,
                highlight TEXT,
                theme_name TEXT,
                raw_json TEXT,
                image_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft_local',
                created_at TEXT NOT NULL,
                sources_json TEXT NOT NULL DEFAULT '[]',
                quality_status TEXT NOT NULL DEFAULT 'needs_review',
                review_path TEXT NOT NULL DEFAULT ''
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(posts)")}
        if "sources_json" not in columns:
            conn.execute("ALTER TABLE posts ADD COLUMN sources_json TEXT NOT NULL DEFAULT '[]'")
        if "quality_status" not in columns:
            conn.execute("ALTER TABLE posts ADD COLUMN quality_status TEXT NOT NULL DEFAULT 'needs_review'")
        if "review_path" not in columns:
            conn.execute("ALTER TABLE posts ADD COLUMN review_path TEXT NOT NULL DEFAULT ''")


def get_used_titles(limit: int = 50) -> list[str]:
    limit = max(1, min(int(limit), 500))
    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        rows = conn.execute(
            "SELECT title FROM posts ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [r[0] for r in rows]


def clean_json_text(raw: str) -> str:
    txt = str(raw or "").strip().lstrip("\ufeff")
    fence = chr(96) * 3
    if txt.startswith(fence):
        lines = txt.splitlines()
        if lines and lines[0].strip().lower() in (fence, fence + "json", fence + "javascript"):
            lines = lines[1:]
        if lines and lines[-1].strip() == fence:
            lines = lines[:-1]
        txt = "\n".join(lines).strip()
    return txt


def extract_retry_after(response: httpx.Response, fallback: float) -> float:
    value = response.headers.get("Retry-After")
    if not value:
        return fallback
    try:
        return max(0.0, min(float(value), 120.0))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            return max(0.0, min((dt - datetime.now(dt.tzinfo)).total_seconds(), 120.0))
        except (TypeError, ValueError, OverflowError):
            return fallback


def gemini_request(payload: dict) -> dict:
    if not GEMINI_API_KEY:
        raise ValueError("Не задан GEMINI_API_KEY (переменная окружения).")
    if not GEMINI_MODELS:
        raise ValueError("Список GEMINI_MODELS пуст. Укажите хотя бы одну модель.")
    last_err: Exception | None = None
    timeout = httpx.Timeout(connect=10.0, read=45.0, write=20.0, pool=10.0)
    headers = {"x-goog-api-key": GEMINI_API_KEY}
    with httpx.Client(timeout=timeout, headers=headers) as client:
        for model in GEMINI_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            for attempt in range(3):
                try:
                    resp = client.post(url, json=payload)
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_err = exc
                    if attempt == 2:
                        logger.warning("Сетевая ошибка Gemini для %s: %s", model, exc)
                        break
                    wait = min(5 * (2 ** attempt) + random.uniform(0, 1.5), 60)
                    logger.warning("Сетевая ошибка Gemini (%s); повтор через %.1f с", model, wait)
                    time.sleep(wait)
                    continue
                if resp.status_code in (429, 500, 502, 503, 504):
                    last_err = RuntimeError(f"{model}: HTTP {resp.status_code}")
                    if attempt == 2:
                        logger.warning("Gemini %s вернул HTTP %s; перехожу к следующей модели", model, resp.status_code)
                        break
                    fallback = min(5 * (2 ** attempt) + random.uniform(0, 1.5), 60)
                    wait = extract_retry_after(resp, fallback)
                    logger.warning("Gemini %s вернул HTTP %s; повтор через %.1f с", model, resp.status_code, wait)
                    time.sleep(wait)
                    continue
                if resp.status_code in (404, 410):
                    last_err = RuntimeError(f"{model}: HTTP {resp.status_code} — модель недоступна")
                    logger.warning("Модель Gemini %s недоступна; пробую следующую", model)
                    break
                if resp.is_error:
                    detail = ""
                    try:
                        detail = resp.json().get("error", {}).get("message", "")
                    except (ValueError, AttributeError):
                        detail = resp.text[:500]
                    raise RuntimeError(f"Gemini HTTP {resp.status_code}: {detail or resp.reason_phrase}")
                try:
                    return resp.json()
                except ValueError as exc:
                    raise RuntimeError("Gemini вернул ответ, который не является JSON.") from exc
    raise RuntimeError("Не удалось получить ответ ни от одной модели Gemini.") from last_err


def extract_candidate_text(data: dict) -> str:
    if not isinstance(data, dict):
        raise ValueError("Некорректный формат ответа Gemini: ожидался объект JSON.")
    prompt_feedback = data.get("promptFeedback") or {}
    if prompt_feedback.get("blockReason"):
        raise ValueError(f"Запрос заблокирован фильтром Gemini: {prompt_feedback['blockReason']}")
    candidates = data.get("candidates") or []
    if not candidates:
        raise ValueError("Gemini не вернул candidates: возможно, ответ заблокирован или исчерпан лимит.")
    candidate = candidates[0]
    finish_reason = candidate.get("finishReason")
    if finish_reason and finish_reason not in ("STOP", "FINISH_REASON_UNSPECIFIED"):
        raise ValueError(f"Генерация Gemini завершилась нештатно: {finish_reason}")
    parts = (candidate.get("content") or {}).get("parts") or []
    text_parts = [part.get("text", "") for part in parts if isinstance(part, dict)]
    raw = "\n".join(part for part in text_parts if part).strip()
    if not raw:
        raise ValueError("Gemini вернул пустой текст генерации.")
    return raw


def validate_fact(fact: dict) -> dict:
    if not isinstance(fact, dict):
        raise ValueError("Ответ Gemini должен быть JSON-объектом.")

    def required_text(key: str, max_length: int) -> str:
        value = fact.get(key)
        if not isinstance(value, str):
            raise ValueError(f"Поле {key!r} должно быть строкой.")
        value = " ".join(value.split()).strip()
        if not value:
            raise ValueError(f"Поле {key!r} не должно быть пустым.")
        if len(value) > max_length:
            raise ValueError(f"Поле {key!r} слишком длинное: {len(value)} символов (максимум {max_length}).")
        return value

    title = required_text("title", 140)
    body = required_text("body", MAX_BODY_LENGTH)
    if len(body) < MIN_BODY_LENGTH:
        raise ValueError(f"Текст факта слишком короткий: {len(body)} символов, минимум {MIN_BODY_LENGTH}.")
    if len(title.split()) > 7:
        raise ValueError("Заголовок должен содержать не более 7 слов.")

    def optional_label(key: str, default: str, max_words: int = 3) -> str:
        value = fact.get(key, default)
        if value is None:
            value = default
        if not isinstance(value, str):
            raise ValueError(f"Поле {key!r} должно быть строкой.")
        value = " ".join(value.split()).strip()
        if len(value) > 48 or len(value.split()) > max_words:
            raise ValueError(f"Поле {key!r} должно содержать не более {max_words} слов и 48 символов.")
        return value

    top_label = optional_label("top_label", "ИНТЕРЕСНЫЙ ФАКТ")
    bottom_label = optional_label("bottom_label", "УДИВИТЕЛЬНОЕ РЯДОМ")
    highlight = optional_label("card_highlight", title, max_words=5)
    if len(highlight) > 80:
        raise ValueError("Поле 'card_highlight' слишком длинное (максимум 80 символов).")
    return {
        "title": title,
        "body": body,
        "top_label": top_label,
        "bottom_label": bottom_label,
        "card_highlight": highlight,
    }


def generate_fact(user_prompt: str) -> dict:
    user_prompt = " ".join(str(user_prompt or "").split()).strip()
    if not user_prompt:
        raise ValueError("Тема генерации не должна быть пустой.")
    if len(user_prompt) > MAX_PROMPT_LENGTH:
        raise ValueError(f"Тема слишком длинная: максимум {MAX_PROMPT_LENGTH} символов.")
    used = get_used_titles(50)
    avoid_text = "; ".join(used) if used else "пока нет"
    system_instruction = (
        "Ты редактор Telegram-канала с редкими, точными и увлекательными фактами. "
        "Не выдумывай сведения, даты, числа и источники. Если не уверен в факте, выбери другой. "
        "Используй Google Search для проверки конкретных утверждений и отдавай предпочтение "
        "официальным, научным и первичным источникам. Не считай поисковый сниппет доказательством. "
        "Отвечай строго валидным JSON без markdown-блоков и лишнего текста."
    )
    feedback = ""
    last_validation_error = None
    for generation_attempt in range(GENERATION_ATTEMPTS):
        prompt = f"""
Тема: {json.dumps(user_prompt, ensure_ascii=False)}.
Дай ОДИН редкий, достоверный и интересный факт на русском языке. Без выдуманных фактов и кликбейта.
Проверь ключевые утверждения через Google Search. Выбери факт, для которого нашлись как минимум
два независимых источника с подтверждающей информацией. Если такого факта нет, выбери другой.
Не повторяй заголовки из списка: {json.dumps(avoid_text, ensure_ascii=False)}.
Не начинай текст штампами вроде «Знаете ли вы».
{feedback}

Верни JSON с ключами:
- "title": заголовок поста (до 7 слов, максимум 140 символов)
- "body": текст факта (450-650 символов), живым языком, без воды
- "top_label": короткая верхняя плашка (1-3 слова)
- "bottom_label": короткая нижняя плашка (1-3 слова)
- "card_highlight": яркая фраза-крючок для центра карточки (2-5 слов, максимум 80 символов)
""".strip()
        payload = {
            "system_instruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"parts": [{"text": prompt}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.35},
        }
        data = gemini_request(payload)
        raw = extract_candidate_text(data)
        try:
            parsed = json.loads(clean_json_text(raw))
            fact = validate_fact(parsed)
            if not has_grounding_support(data):
                raise ValueError("Gemini не вернул привязанные к тексту ссылки Google Search.")
            sources = extract_grounding_sources(data)
            if not has_independent_sources(sources, MIN_GROUNDING_SOURCES):
                raise ValueError(
                    f"Недостаточно независимых источников Google Search: найдено {len(sources)}, "
                    f"нужно минимум {MIN_GROUNDING_SOURCES} разных домена."
                )
            fact["_raw_text"] = raw
            fact["_sources"] = sources
            fact["_search_entry_point_html"] = extract_search_entry_point(data)
            fact["_search_queries"] = extract_search_queries(data)
            fact["_quality_status"] = "source_backed_ai_review"
            return fact
        except (json.JSONDecodeError, ValueError) as exc:
            last_validation_error = exc
            feedback = (
                "Предыдущий ответ не прошёл проверку: " + str(exc) + ". "
                "Исправь формат и ограничения. Верни только корректный JSON."
            )
            logger.warning(
                "Ответ Gemini не прошёл валидацию (%s/%s): %s",
                generation_attempt + 1, GENERATION_ATTEMPTS, exc,
            )
    raise ValueError(f"Gemini дважды вернул некорректный материал: {last_validation_error}") from last_validation_error


def write_review_page(path: Path, fact: dict, sources: list[dict]) -> None:
    """Write an offline review page with source links and Google's search suggestions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    title = html_lib.escape(fact.get("title", "Черновик"))
    body = html_lib.escape(fact.get("body", ""))
    queries = fact.get("_search_queries", [])
    query_html = "".join(
        f"<li>{html_lib.escape(str(query))}</li>" for query in queries
    )
    source_html = "".join(
        "<li><a href=\"{url}\" target=\"_blank\" rel=\"noopener noreferrer\">{title}</a> "
        "<small>{domain}</small></li>".format(
            url=html_lib.escape(source["url"], quote=True),
            title=html_lib.escape(source.get("title") or source.get("domain", "Источник")),
            domain=html_lib.escape(source.get("domain", "")),
        )
        for source in sources
    )
    # Google supplies this fragment specifically for rendering Search suggestions.
    search_suggestions = fact.get("_search_entry_point_html", "")
    document = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Проверка факта: {title}</title>
<style>
body{{font:16px/1.6 system-ui,sans-serif;max-width:900px;margin:40px auto;padding:0 20px;color:#202124}}
h1{{line-height:1.2}} li{{margin:10px 0}} small{{color:#666;margin-left:8px}}
.notice{{padding:12px 16px;background:#fff7df;border-radius:8px}}
</style>
</head>
<body>
<p class="notice">Черновик требует ручной проверки. Наличие ссылок не подтверждает истинность утверждения.</p>
<h1>{title}</h1>
<p>{body}</p>
<h2>Источники Gemini</h2>
<ul>{source_html}</ul>
<h2>Поисковые запросы</h2>
<ul>{query_html}</ul>
<h2>Google Search suggestions</h2>
{search_suggestions}
</body>
</html>"""
    path.write_text(document, encoding="utf-8")


def open_file(path: Path):
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.run(["open", str(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(path)], check=False)


def run_batch(prompt: str, count: int, style: str) -> list[Path]:
    if not 1 <= count <= MAX_BATCH_COUNT:
        raise ValueError(f"Количество постов должно быть от 1 до {MAX_BATCH_COUNT}.")
    if style not in ("random", *STYLE_FUNCS):
        raise ValueError(f"Неизвестный стиль карточки: {style}")
    init_db()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    for i in range(1, count + 1):
        try:
            fact = generate_fact(prompt)
        except Exception as e:
            logger.exception("[%s/%s] Ошибка генерации", i, count)
            print(f"[{i}/{count}] Ошибка генерации: {e}")
            continue
        title = fact["title"]
        body = fact["body"]
        top_label = fact["top_label"]
        bottom_label = fact["bottom_label"]
        highlight = fact["card_highlight"] or title
        img_path: Path | None = None
        review_path: Path | None = None
        try:
            with sqlite3.connect(DB_PATH, timeout=30) as conn:
                conn.execute("PRAGMA busy_timeout = 30000")
                conn.execute("BEGIN IMMEDIATE")
                recent_rows = conn.execute(
                    """SELECT id, title, body FROM posts
                       ORDER BY id DESC LIMIT ?""",
                    (DUPLICATE_CHECK_LIMIT,),
                ).fetchall()
                recent_posts = [
                    {"id": row[0], "title": row[1], "body": row[2]}
                    for row in recent_rows
                ]
                duplicate = find_near_duplicate(
                    {"title": title, "body": body}, recent_posts
                )
                if duplicate:
                    logger.info(
                        "Пропущен похожий материал: %s (совпадение заголовка %.2f, текста %.2f)",
                        title, duplicate["title_score"], duplicate["body_score"],
                    )
                    print(f"[{i}/{count}] Возможно, повторяет пост #{duplicate['id']}: {duplicate['title']}")
                    continue
                sources = fact.get("_sources", [])
                cursor = conn.execute(
                    """INSERT INTO posts
                       (title, body, top_label, bottom_label, highlight, theme_name,
                        raw_json, image_path, status, created_at, sources_json, quality_status, review_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'needs_review', ?, ?, ?, ?)""",
                    (
                        title, body, top_label, bottom_label, highlight, "",
                        fact["_raw_text"], "pending", datetime.now(timezone.utc).isoformat(),
                        json.dumps(sources, ensure_ascii=False),
                        fact.get("_quality_status", "needs_review"), "pending",
                    ),
                )
                post_id = cursor.lastrowid
                rng = random.Random(post_id)
                pal = rng.choice(PALETTES)
                chosen = style if style != "random" else rng.choice(list(STYLE_FUNCS))
                img_path = OUT_DIR / f"fact_{post_id:03d}_{pal['name']}_{chosen}.jpg"
                temp_path = img_path.with_name(img_path.stem + ".tmp" + img_path.suffix)
                try:
                    render_card(temp_path, top_label, bottom_label, highlight, pal, chosen, seed=post_id)
                    os.replace(temp_path, img_path)
                    review_path = img_path.with_suffix(".review.html")
                    review_tmp_path = review_path.with_name(review_path.stem + ".tmp" + review_path.suffix)
                    write_review_page(review_tmp_path, fact, sources)
                    os.replace(review_tmp_path, review_path)
                    conn.execute(
                        "UPDATE posts SET theme_name = ?, image_path = ?, review_path = ? WHERE id = ?",
                        (f"{pal['name']}/{chosen}", str(img_path), str(review_path), post_id),
                    )
                except Exception:
                    temp_path.unlink(missing_ok=True)
                    img_path.unlink(missing_ok=True)
                    if review_path is not None:
                        review_path.unlink(missing_ok=True)
                        review_path.with_name(review_path.stem + ".tmp" + review_path.suffix).unlink(missing_ok=True)
                    raise
            created.append(img_path)
            print("=" * 60)
            print(f"[{i}/{count}] #{post_id} ({pal['name']}, {chosen}) -> {img_path}")
            print(f"Заголовок: {title}")
            print(f"Плашки:    [{top_label}] / [{bottom_label}]")
            print(f"Акцент:    {highlight}")
            print(f"Текст ({len(body)} симв.):\n{body}")
            print(f"Статус проверки: {fact.get('_quality_status', 'needs_review')} — требуется редакторская проверка")
            print(f"Страница проверки: {review_path}")
            for source in sources:
                print(f"Источник: {source.get('title') or source.get('domain')} — {source['url']}")

        except Exception as e:
            if img_path is not None:
                img_path.unlink(missing_ok=True)
                img_path.with_name(img_path.stem + ".tmp" + img_path.suffix).unlink(missing_ok=True)
            if review_path is not None:
                review_path.unlink(missing_ok=True)
                review_path.with_name(review_path.stem + ".tmp" + review_path.suffix).unlink(missing_ok=True)
            logger.exception("[%s/%s] Ошибка сохранения поста", i, count)
            print(f"[{i}/{count}] Ошибка сохранения: {e}")
        if i < count:
            time.sleep(2)
    return created


DEMO_TEXTS = [
    "Короткая фраза для проверки",
    "Очень длинная фраза, которая должна аккуратно переноситься на несколько строк",
    "Три слова тут",
    "Проверка переноса и акцентной строки",
]


def run_demo(style: str) -> list[Path]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    created = []
    for n, text in enumerate(DEMO_TEXTS, 1):
        rng = random.Random(n)
        pal = rng.choice(PALETTES)
        chosen = style if style != "random" else rng.choice(list(STYLE_FUNCS))
        path = OUT_DIR / f"demo_{n:02d}_{pal['name']}_{chosen}.jpg"
        render_card(path, "Пример", "Демо", text, pal, chosen, seed=n)
        created.append(path)
        print(path)
    return created


def main():
    p = argparse.ArgumentParser(description="Факты и креативные карточки для Telegram (бесплатно)")
    p.add_argument("--prompt", default="задай интересные факты", help="тема для фактов")
    p.add_argument("--count", type=int, default=3, help="сколько постов сгенерировать")
    p.add_argument("--style", default="random", choices=["random", *STYLE_FUNCS],
                   help="стиль фона карточки")
    p.add_argument("--open", action="store_true", help="открыть созданные картинки")
    p.add_argument("--demo", action="store_true", help="только карточки-примеры, без Gemini и БД")
    args = p.parse_args()
    if not args.demo and not 1 <= args.count <= MAX_BATCH_COUNT:
        p.error(f"--count должен быть от 1 до {MAX_BATCH_COUNT}")
    if not args.demo and len(args.prompt.strip()) > MAX_PROMPT_LENGTH:
        p.error(f"--prompt не должен превышать {MAX_PROMPT_LENGTH} символов")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if not BOLD_PATH:
        logger.warning("TrueType-шрифт не найден. Задайте FONT_BOLD=путь/к/шрифту.ttf.")
    created = run_demo(args.style) if args.demo else run_batch(args.prompt, args.count, args.style)
    if args.open:
        for path in created:
            open_file(path)
            review_page = path.with_suffix(".review.html")
            if review_page.is_file():
                open_file(review_page)


if __name__ == "__main__":
    main()
