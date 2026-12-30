---
date: 2026-12-10
date_kind: created
updated: 2026-12-31
---

# ML Geek v2

[H-057. SBMX, золото и LQDT](docs/research/h057-core-sbmx-gold-lqdt-stage2-protocol.md#результаты) — `inconclusive`, 5/5 на stress при 1 млн ₽. Sharpe 0,789464, при 100 тыс. ₽ 0,742554. Без допуска. Реестр — 24 отчёта / 67 попыток.

[H-056. SBMX / IMOEXF](docs/research/h056-sbmx-imoexf-carry-stage2-protocol.md#результаты) — `carry-20261231-dev`, `stage2_fail`. Sharpe 0,402, отставание от LQDT в 2024 году. Без допуска.

[H-052–H-055](docs/research/h052-h055-rates-basis-funding-eve-protocol.md#результаты) — `rb-20261230-dev`, 4/4 `diagnostic_fail`, без допуска.

[Облигации, БПИФ, ставки, ZCYC и вечные фьючерсы Dev](docs/research/dev-bonds-zcyc-etfs-funding.md)

[H-048–H-051](docs/research/h048-h051-intraday-hi2-futoi-protocol.md#результаты) — `ih-20261230-dev`, H-048 `diagnostic_pass`, остальные `diagnostic_fail`. Без допуска.

[H-045–H-047](docs/research/h045-h047-vol-gold-protocol.md#результаты) — Stage 1, `vg-20261230-dev`, 3/3 `diagnostic_fail`, без допуска.

[RVI и GLDRUB_TOM](docs/research/rvi-gldrub-dev-data.md)

[H-041–H-044](docs/research/h041-h044-cross-asset-sector-div-protocol.md#результаты) — Stage 1, `ca-20261221-dev`, 4/4 `diagnostic_fail`, без допуска.

[H-037–H-040](docs/research/h037-h040-short-horizon-futoi-protocol.md#результаты) — Stage 1, `sh-20261221-dev`, 4 из 4 `diagnostic_fail`. Торгового допуска нет.

[H-033–H-036](docs/research/h033-h036-macro-algopack-protocol.md#результаты) — Stage 1, `ma-20261221-dev`, 4 из 4 `diagnostic_fail`. Торгового допуска нет.

[Дневные данные AlgoPack EQ за Dev и аудит покрытия](docs/research/algopack-eq-dev-collector.md)

[Снимки MOEX ISS и AlgoPack через AlpineProxy](docs/research/moex-forward-logger.md)
[Снимки MOEX и справочники T-Invest](docs/research/forward-data-vacuum-v2.md)
[ЦБ РФ, CNYRUB, FUTOI и HI2](docs/research/cbr-and-dev-hi2-futoi-cny.md)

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
uv run --locked python scripts/collectors/download_moex_daily_universe.py --ca-file configs/Russian_Trusted_Root_CA.cer
uv run --locked python scripts/collectors/download_forts_daily.py --ca-file configs/Russian_Trusted_Root_CA.cer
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

## Навигация и приёмка

Начните с [конституции](AGENTS.md), затем выберите [окружение](docs/playbooks/01.md), [данные](docs/playbooks/02.md), [движок](docs/playbooks/03.md), [исполнение](docs/playbooks/04.md) или [модель](docs/playbooks/05.md). См. [ADR](docs/adr/), [роли](docs/roles/) и [правила](rules.md).

Настройки перечислены в [.env.example](.env.example). Для прокси задайте `TINVEST_HTTPS_PROXY` в окружении. Локальная диагностика — `python -m trading_model.live.preflight public_l2`. Сетевую пробу согласуйте отдельно. Локальный Preflight показывает статус W32Time. В режиме `--probe` дополнительно измеряется сдвиг часов. Через Alpine проверены транспорт и загрузка истории. Приёмка Live L2 открыта, Paper заблокирован. FORTS заморожен до получения датированных спецификаций. Команды сбора и новых прогонов выше требуют согласования.

Для `scripts/collectors/check_minute_tinvest.py` можно передать `--proxy`. Он имеет приоритет над `TINVEST_HTTPS_PROXY`; без обоих переменная прокси не используется. `--lot-size` означает текущий размер лота инструмента в T-Invest: GetCandles возвращает объём в текущих лотах, а не в исторических лотах даты.

### Execution profile

Исторический L2-профиль строится командой `python -m trading_model.live.build_execution_profile` и сохраняется как `configs/calibrated_execution_profile.parquet`. Этот файл не хранится в Git. При сборке исключаются московские даты из `excluded_sessions` в [конфигурации](configs/live.json), включая 16 декабря 2026 года. При отсутствии пригодных сессий прежний файл не обновляется. Проверяйте `profile_refreshed` и `audit_errors` в JSON журнала PostMarket.

В `fills.parquet` колонка `execution_source` показывает источник исполнения. Исторический L2 с последней сессией до дня исполнения получает метку `l2_profile`, эвристика — `heuristic_fallback:<reason>`, принудительное исполнение — `forced_fixed_spread`. Для ручного `Fill` без метки предусмотрено `unknown`. Ретроспективный режим помечает применение L2 как `l2_profile_stress`. Его диагностика ёмкости не входит в основной журнал. Сценарий `STRESS_2X` сам по себе сохраняет исторический режим.

В `report.json` каждый блок `scenarios[label].execution` содержит `source_counts` по всем встретившимся меткам, число эвристических исполнений `fallback_fills` и принудительных `forced_fills`. Доля эвристики `fallback_fill_share` считается по количеству всех исполнений сценария, `fallback_notional_share` — по сумме их `notional` в рублях. Обе базы включают принудительные исполнения. При нулевом знаменателе соответствующая доля равна `null`.

### Проверки веток

CI проверяет SHA вершины PR относительно базового SHA из события. При push в `fix/**`, `feat/**` и `chore/**` используется `--diff-base origin/main`. При push в `main` проверка идёт без этого параметра.

Хук pre-commit на рабочей ветке передаёт `--diff-base main`, на `main` опускает параметр. При detached HEAD или отсутствии локальной ветки `main` хук останавливается с ошибкой. Для обеих баз проверка выбирает ветку даже при одноимённом теге и сравнивает изменения с общим предком базы и HEAD.

Офлайн-сверка T/TCSG и отбора HHRU при наличии локального архива Dev — `uv run --locked --extra dev python scripts/collectors/check_step12_equity.py`. [Методика](docs/research/dev-corporate-actions-audit.md).

После инженерного аудита выполните `python scripts/verify_all.py`, затем `python scripts/sync_registry.py` и `git diff --exit-code` после индексации ожидаемых правок. Для проверки синхронности задайте `--diff-base <ref>` у verify_all. Чистый клон проверяется по trial-evidence.json. Для локальных прогонов нужен CSV от sync_registry. Исторические пути артефактов относятся к конкретным запускам, повтор создаёт другой ID.

В Dev исполнение акций требует [датированного лота](docs/research/dev-equity-lots.md). Блокировки видны в счётчиках сценария. Проверка покрытия — `python scripts/collectors/check_dev_equity_lots.py --offline`. [Сверка с MOEX](docs/research/dev-equity-lot-coverage.md).

Лоты акций Dev хранятся в schema v2 с уровнями `direct_publication` и `verified_stationary_baseline`. Проверка выполняется через `scripts/collectors/check_dev_equity_lots.py --offline` и `--verify-dra --year 2025`; отчёт движка содержит `lot_tier1_fills` и `lot_tier2_fills`.

[H-027](docs/research/h027-regime-lqdt-protocol.md#результаты) Dev completed once, status `stop`. The [module](experiments/h027_regime_lqdt.py) accepts a positional run ID (h027- prefix). The CLI writes JSON to stdout and `artifacts/runs/<run_id>/report.json`, with diagnostics on stderr. Existing run directories are rejected. The registry reads the original single-hypothesis report in place and checks it against trial evidence.

[H-028–H-030](docs/research/h028-h030-futoi-commodities-protocol.md) — Stage 1 diagnostics only. The [CLI](experiments/h028_h030_futoi_commodities.py) accepts fc-YYYYMMDD-tag and writes JSON to stdout and a new run directory.

[H-031](docs/research/h031-futoi-mx-stage2-protocol.md) — Stage 2 MX, 1 попытка, `inconclusive`. Оба основных ДИ включают ноль.

[H-032](docs/research/h032-ord-pref-pairs-protocol.md#результаты) — Stage 1, 1 попытка, `diagnostic_fail`. Rank IC 0,04741, ДИ включает ноль. Торгового допуска нет.
