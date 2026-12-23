"""Generate fact cards and publish them to Telegram without a manual editor."""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

import main_tg_v2 as generator

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_API = "https://api.telegram.org"
CAPTION_LIMIT = 1024
logger = logging.getLogger("main_tg.publisher")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_publication_db() -> None:
    generator.init_db()
    with sqlite3.connect(generator.DB_PATH, timeout=30) as conn:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS telegram_publications (
                post_id INTEGER PRIMARY KEY,
                state TEXT NOT NULL,
                message_id INTEGER,
                error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY(post_id) REFERENCES posts(id)
            )
        """)


def _visible_caption_length(value: str) -> int:
    """Count rendered text approximately; Telegram ignores HTML tags."""
    return len(html.unescape(re.sub(r"<[^>]*>", "", value)))


def build_caption(post: dict[str, Any]) -> str:
    title = html.escape(str(post.get("title") or "").strip())
    body = html.escape(str(post.get("body") or "").strip())
    sources = post.get("sources") or []
    source_line = ""
    if sources:
        links = []
        for source in sources[:4]:
            url = str(source.get("url") or "").strip()
            domain = str(source.get("domain") or "").strip()
            if url.startswith(("https://", "http://")) and domain:
                links.append(f'<a href="{html.escape(url, quote=True)}">{html.escape(domain)}</a>')
        if links:
            source_line = "\n\nИсточники: " + " · ".join(links)

    prefix = f"<b>{title}</b>\n\n"
    suffix = source_line
    available = CAPTION_LIMIT - _visible_caption_length(prefix + suffix)
    if available < 80:
        suffix = ""
        available = CAPTION_LIMIT - _visible_caption_length(prefix)
    if available < 1:
        raise ValueError("Заголовок слишком длинный для подписи Telegram.")
    if _visible_caption_length(body) > available:
        plain_body = str(post.get("body") or "").strip()
        body = html.escape(plain_body[: max(0, available - 1)].rstrip() + "…")
    caption = prefix + body + suffix
    if _visible_caption_length(caption) > CAPTION_LIMIT:
        raise ValueError("Не удалось уместить подпись в лимит Telegram.")
    return caption


def _load_post(image_path: Path) -> dict[str, Any] | None:
    with sqlite3.connect(generator.DB_PATH, timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, title, body, image_path, sources_json FROM posts WHERE image_path = ?",
            (str(image_path),),
        ).fetchone()
    if row is None:
        return None
    post = dict(row)
    try:
        post["sources"] = json.loads(post.get("sources_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        post["sources"] = []
    return post


def _publication_state(post_id: int) -> str | None:
    with sqlite3.connect(generator.DB_PATH, timeout=30) as conn:
        row = conn.execute(
            "SELECT state FROM telegram_publications WHERE post_id = ?", (post_id,)
        ).fetchone()
    return row[0] if row else None


def _set_publication(post_id: int, state: str, message_id: int | None = None,
                     error: str = "") -> None:
    with sqlite3.connect(generator.DB_PATH, timeout=30) as conn:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("""
            INSERT INTO telegram_publications(post_id, state, message_id, error, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(post_id) DO UPDATE SET
                state=excluded.state,
                message_id=excluded.message_id,
                error=excluded.error,
                updated_at=excluded.updated_at
        """, (post_id, state, message_id, error[:1000], _now()))
        if state == "published":
            conn.execute(
                "UPDATE posts SET status = 'published', quality_status = 'automated_checks_passed' WHERE id = ?",
                (post_id,),
            )
        elif state in ("failed", "uncertain"):
            conn.execute("UPDATE posts SET status = ? WHERE id = ?", (state, post_id))


def failed_image_paths() -> list[Path]:
    """Return only posts with a definite Telegram API failure (never uncertain sends)."""
    init_publication_db()
    with sqlite3.connect(generator.DB_PATH, timeout=30) as conn:
        rows = conn.execute("""
            SELECT p.image_path
            FROM posts AS p
            JOIN telegram_publications AS t ON t.post_id = p.id
            WHERE t.state = 'failed'
            ORDER BY p.id
        """).fetchall()
    return [Path(row[0]) for row in rows]


def send_photo(post: dict[str, Any], token: str, chat_id: str,
               timeout: float = 45.0) -> int:
    image_path = Path(post["image_path"])
    if not image_path.is_file():
        raise FileNotFoundError(f"Файл карточки не найден: {image_path}")
    caption = build_caption(post)
    url = f"{TELEGRAM_API}/bot{token}/sendPhoto"
    with image_path.open("rb") as image, httpx.Client(timeout=timeout) as client:
        response = client.post(
            url,
            data={"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"},
            files={"photo": (image_path.name, image, "image/jpeg")},
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"Telegram вернул не-JSON ответ (HTTP {response.status_code}).") from exc
    if response.is_error or not payload.get("ok"):
        description = payload.get("description") or response.text[:500]
        raise RuntimeError(f"Telegram API error ({response.status_code}): {description}")
    message_id = (payload.get("result") or {}).get("message_id")
    if not isinstance(message_id, int):
        raise RuntimeError("Telegram не вернул message_id после публикации.")
    return message_id


def publish_paths(paths: list[Path], token: str | None = None,
                  chat_id: str | None = None, retry_failed: bool = False) -> tuple[int, int]:
    token = (token if token is not None else BOT_TOKEN).strip()
    chat_id = (chat_id if chat_id is not None else CHAT_ID).strip()
    if not token or not chat_id:
        raise ValueError("Для публикации задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID.")
    init_publication_db()
    published = skipped = 0
    for image_path in paths:
        post = _load_post(Path(image_path))
        if post is None:
            logger.error("Нет записи в SQLite для карточки %s", image_path)
            skipped += 1
            continue
        post_id = int(post["id"])
        previous = _publication_state(post_id)
        if previous in ("published", "publishing", "uncertain"):
            logger.warning("Пост #%s пропущен: статус публикации %s", post_id, previous)
            skipped += 1
            continue
        if previous == "failed" and not retry_failed:
            logger.warning("Пост #%s ранее завершился ошибкой; для повтора укажите --retry-failed", post_id)
            skipped += 1
            continue

        # A timed-out request may have been accepted by Telegram. Persisting intent
        # first makes a crash visible and prevents an unsafe automatic duplicate.
        _set_publication(post_id, "publishing")
        try:
            message_id = send_photo(post, token, chat_id)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            _set_publication(post_id, "uncertain", error=str(exc))
            logger.exception("Неизвестен результат отправки поста #%s; автоматический повтор запрещён", post_id)
            continue
        except Exception as exc:
            _set_publication(post_id, "failed", error=str(exc))
            logger.exception("Не удалось опубликовать пост #%s", post_id)
            continue
        _set_publication(post_id, "published", message_id=message_id)
        published += 1
        logger.info("Пост #%s опубликован в Telegram (message_id=%s)", post_id, message_id)
    return published, skipped


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Автоматическая генерация карточек и публикация в Telegram без редактора."
    )
    parser.add_argument("--prompt", default="задай интересные факты", help="тема для фактов")
    parser.add_argument("--count", type=int, default=1, help="сколько постов создать и опубликовать")
    parser.add_argument("--style", default="random", choices=["random", *generator.STYLE_FUNCS])
    parser.add_argument("--retry-failed", action="store_true", help="повторить ранее неудачные публикации без новой генерации")
    args = parser.parse_args()
    if not args.retry_failed and not 1 <= args.count <= generator.MAX_BATCH_COUNT:
        parser.error(f"--count должен быть от 1 до {generator.MAX_BATCH_COUNT}")
    if not BOT_TOKEN or not CHAT_ID:
        parser.error("Задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID до запуска.")

    if args.retry_failed:
        paths = failed_image_paths()
        if not paths:
            logger.info("Нет публикаций с подтверждённой ошибкой для повтора.")
            return 0
        published, skipped = publish_paths(paths, retry_failed=True)
    else:
        paths = generator.run_batch(args.prompt, args.count, args.style)
        if not paths:
            logger.error("Не создано ни одной карточки; публикация не выполнялась.")
            return 1
        published, skipped = publish_paths(paths)
    logger.info("Итог: опубликовано %s, пропущено %s", published, skipped)
    return 0 if published == len(paths) else 1


if __name__ == "__main__":
    raise SystemExit(main())
