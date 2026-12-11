---
date: 2026-12-03
date_kind: cataloged
---

# Как вести проспективный журнал шорта

Первый день фиксации — 3 декабря 2026 года. На 2 декабря проспективных наблюдений в папке нет. Проверка на архивных свечах от 12–13 ноября восстановила пары ROSN/LKOH и TATN/NVTK. Цены для моделирования нашлись, но минутные маршруты обеих пар неполные. Архивные файлы имеют режим `smoke` и исключены из сводки. [Архивная фиксация](data/prospective-weakest-short/smoke-2026-11-12-capture.json) · [Архивный расчёт](data/prospective-weakest-short/smoke-2026-11-12-score.json)

## Запуск в PowerShell

До 10:00 МСК подготовьте файлы истории по обеим корзинам. Скрипт сам подключает базовые архивы и их ноябрьские дополнения. Через `--candles` передайте новые CSV в том же формате (`instrument,time,open,close,high,low,volume`), чтобы покрыть все 15 предшествующих торговых сессий, включая 2 декабря. Подтверждённое исключение из буднего расписания передаётся `--non-session YYYY-MM-DD`. При отсутствии дня в выгрузке фиксируется пропуск.

```powershell
./.venv/Scripts/python.exe ./run_prospective_weakest_short.py capture --day 2026-12-03 --previous-session 2026-12-02 --next-session 2026-12-04 --candles ./path/to/history-update.csv
```

Файл `prospective-2026-12-03-capture.json` в папке результатов содержит выбранные тикеры. Снимок для них можно связать с зафиксированной парой с 10:00 до 10:01 МСК. Формат входного снимка — `observed_at` в ISO с часовым поясом и объект `quotes`, где ключи — тикеры, а значения содержат наблюдаемые `bid`, `ask`, `short_available`, `short_available_source`, `borrow_rate` и брокерские поля. Если снимок получить не удалось, шаг `attach` можно пропустить.

```powershell
./.venv/Scripts/python.exe ./run_prospective_weakest_short.py attach --capture ./data/prospective-weakest-short/prospective-2026-12-03-capture.json --snapshot ./path/to/broker-snapshot.json
```

После завершения планового выхода 4 декабря передайте фактические свечи 3–4 декабря по обеим корзинам. При наличии связанного снимка добавьте `--evidence ./data/prospective-weakest-short/prospective-2026-12-03-evidence.json`.

```powershell
./.venv/Scripts/python.exe ./run_prospective_weakest_short.py score --capture ./data/prospective-weakest-short/prospective-2026-12-03-capture.json --candles ./path/to/2026-12-03.csv ./path/to/2026-12-04.csv
./.venv/Scripts/python.exe ./run_prospective_weakest_short.py summary
```

Таблица модели использует условную стоимость займа 20% годовых. Статус подтверждения и наличие наблюдаемой ставки журнал показывает отдельно. Команды читают локальные данные и записывают файлы исследования. [Протокол и критерии](prospective-weakest-short-protocol.md) · [Скрипт](run_prospective_weakest_short.py)
