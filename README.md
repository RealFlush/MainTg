# MainTg — генератор фактов и карточек для Telegram

Генерирует текстовые факты через Gemini API и создаёт изображения локально с помощью Pillow. Публикация в Telegram в текущей версии не выполняется: материалы сохраняются как локальные черновики в SQLite.

## Требования

- Python 3.10 или новее
- Gemini API key

## Установка

```bash
python -m venv .venv
# Windows PowerShell
.venv\\Scripts\\Activate.ps1
# macOS / Linux: source .venv/bin/activate
python -m pip install -r requirements.txt
```

## Настройка

Задайте ключ Gemini в переменной окружения `GEMINI_API_KEY`. Не записывайте API-ключ в исходный код и не добавляйте `.env` с секретами в Git.

Дополнительные переменные окружения: `GEMINI_MODELS` (список моделей через запятую), `DB_PATH` (путь к SQLite), `OUT_DIR` (каталог карточек), `CHANNEL_NAME` (подпись на карточке), `FONT_BOLD`, `FONT_REGULAR` и `LOG_LEVEL`.

## Использование

```bash
python main_tg_v2.py --count 3 --prompt "интересные факты о космосе"
python main_tg_v2.py --demo --style aurora
```

Доступные стили: `random`, `aurora`, `shapes`, `waves`, `dots`, `stars`. За один запуск можно запросить от 1 до 20 постов.

## Проверки

```bash
python -m unittest discover -s tests -v
python -m py_compile main_tg_v2.py
```

## Важное ограничение

Валидация проверяет формат и редакционные ограничения ответа модели, но сама по себе не подтверждает истинность факта. Перед публикацией утверждения необходимо сверять с надёжными источниками. Автоматическая проверка источников — отдельный следующий этап.
