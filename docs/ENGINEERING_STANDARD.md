# Инженерный стандарт

- Python 3.11+, Pydantic v2, argparse, SQLite WAL. DTO принимают только объявленные поля и строгие типы. Новые каналы подключаются через адаптеры к общим контрактам карточек и отчётности.
- Пишите транзакционные операции с устойчивыми ключами. Миграции схемы должны сохранять созданные ранее данные и ручные блокировки.
- Локальный mock-прогон детерминирован. CLI выводит агрегаты, а доступы и тексты реальных переписок остаются за пределами логов.
- Интеграции должны соблюдать правила limits и повторов из contracts.md. Публичные артефакты формируйте из явного списка разрешённых файлов.
- Приёмка изменений требует pytest, ruff check, ruff format --check и mypy --strict src tests.

## Локальный запуск

```powershell
uv venv --python 3.11
uv pip install -r requirements.txt
.venv/Scripts/python -m src init-db
.venv/Scripts/python -m src mock-avito
.venv/Scripts/python -m src mock-avito --followup
```

CLI по умолчанию использует data/demand.sqlite3. Для другой базы передайте --db перед подкомандой.

## Переменные окружения

Локальный и демо-контуры используют синтетические данные из `mock-avito` и запускаются без переменных окружения. Все пары `AVITO_1_CLIENT_ID` / `AVITO_1_CLIENT_SECRET`, `AVITO_2_CLIENT_ID` / `AVITO_2_CLIENT_SECRET` и `AVITO_3_CLIENT_ID` / `AVITO_3_CLIENT_SECRET` опциональны и зарезервированы для будущего прямого подключения к API Avito.

Для живого прогона Битрикс24 и AI обязательны только `BITRIX24_WEBHOOK_URL` и `OPENAI_API_KEY`. `OPENAI_BASE_URL` и `LLM_MODEL` опциональны. Режим `analyze --mode llm` использует переменные OpenAI из окружения процесса. Шаблон ключей хранится в [`.env.example`](../.env.example).

## Анализ переписок

```powershell
.venv/Scripts/python -m src analyze --mode deterministic
.venv/Scripts/python -m src override --account avito_1 --thread mock-03 --field item --value "Крыло переднее левое"
.venv/Scripts/python -m src mock-avito --followup
.venv/Scripts/python -m src analyze --mode deterministic
```

Для треда, привязанного к сделке, можно указать `--deal-id` вместо `--thread`. Сводка анализа показывает число обработанных тредов, изменённых записей полей, пропусков из-за отсутствия подтверждённых данных и защищённых ручных правок. Оба режима принимают только поддерживаемые явные формулировки. Например, `Товар: крыло`, `Бюджет: 3500 ₽` и ответ продавца `В каталоге нет: крыло`.

## Инспекция и тестовая синхронизация Битрикс24

```powershell
.venv/Scripts/python -m src b24-inspect
.venv/Scripts/python -m src --db build/stage03-test.sqlite3 b24-sync --dry-run
.venv/Scripts/python -m src --db build/stage03-test.sqlite3 b24-sync --live --limit 1
```

Live-команда ожидает предварительно подготовленную SQLite-базу с синтетической карточкой. `--limit 1` выбирает первую карточку по аккаунту и треду. Вместо лимита можно указать `--thread-id`, если идентификатор однозначен. Dry-run используется по умолчанию и не обращается к порталу. Пустые значения в локальном маппинге направляют данные в структурированное описание. Сопоставляйте поля только с совместимыми пользовательскими полями портала. Доступ к порталу нужен для инспекции и live-режима.

## Демо-отчёт Excel

```powershell
.venv/Scripts/python -m src --db build/stage04-demo.sqlite3 mock-avito --followup
.venv/Scripts/python -m src --db build/stage04-demo.sqlite3 analyze
.venv/Scripts/python -m src --db build/stage04-demo.sqlite3 override --account avito_1 --thread mock-04 --field budget --value 4200
.venv/Scripts/python -m src export-excel --db build/stage04-demo.sqlite3 --fallback-category-price 3500
```

Файл сохраняется в `build/demand_report.xlsx`. Параметр `--out` меняет путь. Если резервная цена не передана, денежная оценка строится только по запросам с названной ценой. CLI печатает агрегаты по каналам.
