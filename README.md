---
date: 2026-12-10
date_kind: created
updated: 2026-12-11
---

# ML Geek v2

Исследовательская платформа для акций и деривативов MOEX. Версия v1 с историческими исследованиями и сборщиками остаётся в соседнем репозитории `ml-geek`. Код v2 размещается в `src/trading_model/`.

Для разработки нужны Python 3.13 и uv. Из корня проекта в PowerShell:

```powershell
uv sync --locked --extra dev
uv run --locked --extra dev pytest
uv run --locked --extra dev ruff check src tests
```

Файлы рыночных данных, кэши и секреты хранятся вне Git. Папка `data/lockbox/` зарезервирована до шага 3.2. Текущий статус программы описан в [STATE.md](STATE.md).

## Дневные данные и первый скрининг

Из корня v2 в PowerShell. Если сертификат MOEX уже установлен в системе, параметр `--ca-file` можно опустить.

```powershell
uv run --locked python scripts/collectors/download_moex_daily_universe.py --ca-file C:/projects/ml-geek/Russian_Trusted_Root_CA.cer
uv run --locked python scripts/collectors/download_forts_daily.py --ca-file C:/projects/ml-geek/Russian_Trusted_Root_CA.cer
uv run --locked python scripts/collectors/build_forts_tables.py
uv run --locked python scripts/collectors/build_verified_dividends.py
uv run --locked python scripts/collectors/check_daily_data.py
uv run --locked python experiments/stage1_ic_screener.py --coverage-only
uv run --locked python experiments/stage1_ic_screener.py
```

[Протокол](docs/research/stage1-first-five.md) фиксирует правила первой пятёрки. [Отчёт](docs/research/stage1-first-five-results.md) описывает покрытие, диагностические результаты и ограничения. JSON запусков и CSV реестра остаются локальными.

## Живой сбор исполнения

[Инструкция шага 2.1](docs/research/step21-live-execution.md) описывает запуск, форматы и критерии приёмки.

## Единый бэктест

[Инструкция шага 2.2](docs/research/step22-backtest-engine.md) описывает интерфейсы, исполнение, бухгалтерию и приёмку.
