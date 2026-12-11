---
date: 2026-12-06
date_kind: created
kind: remediation-track
track: "01"
title: "Гигиена репозитория, воспроизводимость окружения и архитектура хранения данных"
status: ready
---

# Трек 01. Гигиена репозитория, окружение и хранение данных

> **Роль в программе исправлений:** базовый инфраструктурный трек (фундамент для Трека 03 «Единый движок бэктеста»). Полностью независим от Треков 02, 04 и 06 — можно выполнять первым и без остановки живого сбора данных.
> **Ориентировочная трудоёмкость:** 1–2 рабочих дня.
> **Главный принцип:** *zero-breakage migration* — не потерять ни одного локального файла данных, не сломать Windows-обёртки (`.ps1` + DPAPI-токен) и сохранить валидность графа документации (`research/check_docs.py`).

---

## 1. Диагностика: конкретные проблемы текущего состояния

По результатам аудита дерева `Edyavna/trading-model` (`main`, коммит `0582284`, `1 161` файл, `689,8 МБ` в рабочей копии, `~92 МБ` в сжатой истории Git) выявлено **6 системных инженерных дефектов**:

### 1.1. «Тихая неполнота данных» из-за 100 МБ лимита GitHub
В `data/` закоммичено `578` файлов общим объёмом **`677,6 МБ`** (`98,2%` всего веса репозитория):
- `.csv` — `426` файлов (`464,18 МБ`), включая `data/universe-candles.csv` (`97,36 МБ`), `data/new-universe-candles.csv` (`92,04 МБ`), `data/r106-path-distribution-predictions.csv` (`68,63 МБ`), `data/candles.csv` (`63,27 МБ`);
- `.pkl` — `3` файла (`130,25 МБ`): `data/r100-cache-new.pkl` (`78,73 МБ`), `data/r105-exit-action-cache-original.pkl` (`31,28 МБ`), `data/r105-exit-action-cache-new.pkl` (`20,24 МБ`);
- `.npz` — `8` файлов (`40,02 МБ`), включая `strategy-lab-bars-*.npz` и `r109-candle-encoder-vectors.npz`;
- `.json` — `131` файл (`38,49 МБ`);
- `.sqlite3` — `data/strategy-lab.sqlite3` (`4,61 МБ`).

**Критическая проблема:** второй и последний коммит называется `"Ignore files larger than 100 MB"`. В результате в репозитории лежит `data/r100-cache-new.pkl` (`78,73 МБ`), но **отсутствует парный `data/r100-cache-original.pkl`** (вероятно, превысивший порог 100 МБ). Хранение данных по принципу *«что меньше 100 МБ — в Git, что больше — молча выпало»* гарантирует невоспроизводимость расчётов на любой другой машине и делает клонирование тяжёлым, но всё равно неполным.

### 1.2. Случайный, временный и бинарный мусор в истории Git
Из-за фактически пустого `.gitignore` (`67` байт, единственное правило `*.[lL][fF][sS]`) в репозиторий попали файлы, которым не место в системе контроля версий (тем более в публичном репо):
- **`__pycache__/*.pyc`** — `132` скомпилированных файла байткода Python 3.13 (`3,0 МБ`);
- **`english-exercises-43-46.txt`** (`13,4 КБ`) — посторонний личный файл, не относящийся к проекту;
- **`.obsidian/workspace.json`** — волатильное состояние открытых вкладок Obsidian (создаёт паразитные диффы после каждого открытия базы);
- **Логи запусков:** `baseline-check.log`, `r105-cache-build.log`, `r105-run.log` в корне + `8` `.log`-файлов внутри `data/`;
- **Тяжёлые генерируемые HTML-графики в корне:** `R056-лонг-и-шорт-свечи.html` (`2,76 МБ`) и `R075-свечи-и-сделки.html` (`2,08 МБ`);
- **Инструментальный конфиг агента:** `opencode.jsonc` в корне;
- **Исполняемый код внутри `data/`:** `data/fresh-r091/collect_fresh.py` лежит среди сырых данных.

### 1.3. Отсутствие фиксации окружения (нулевая воспроизводимость среды)
В репозитории полностью отсутствуют `pyproject.toml`, `requirements.txt`, `uv.lock` / `poetry.lock` и спецификация версии Python:
- Вся автоматизация (`.ps1` и документация) завязана на локальный Windows-путь `.\.venv\Scripts\python.exe`.
- В расчётах используется `numpy`, `scipy`, `scikit-learn` (`MLPRegressor`, `Ridge`, `StandardScaler`, бустинг), `threadpoolctl`. Между минорными версиями `scikit-learn` и `numpy` меняются численные детали оптимизаторов и генераторов случайных чисел — без lock-файла заявленная в `R128` точность воспроизведения `1e-10` недостижима при переносе проекта на другую машину или пересоздании `.venv`.

### 1.4. Использование `pickle` (`.pkl`) для кэширования научных артефактов
Хранение `130 МБ` кэшей в формате `pickle` — антипаттерн в quantitative research по трём причинам:
1. **Безопасность:** десериализация `.pkl` способна исполнять произвольный код; публиковать и принимать `.pkl` в репозитории небезопасно.
2. **Хрупкость:** `.pkl`-кэши ломаются при обновлении версии Python (`3.13 -> 3.14`), `numpy` (`1.x -> 2.x`) или при переименовании модулей/классов (что неизбежно в Треке 03).
3. **Непрозрачность:** файл нельзя быстро проинспектировать, прочитать частично по колонкам или проверить схему без запуска того же скрипта.

### 1.5. Плоская свалка в корне репозитория (`306` файлов)
В корне проекта одновременно лежат:
- `147` скриптов `run_*.py` (`2,25 МБ`);
- `28` служебных `.py`-модулей (`0,27 МБ`);
- `114` Markdown-файлов (`84` протокола, `14` отчётов, `16` общих/индексных документов);
- `6` JSON-конфигов, `3` `.ps1`-скрипта, `3` `.log`, `2` `.html`, `1` сертификат (`Russian_Trusted_Root_CA.cer`).

Такая структура не позволяет отличить **боевой код** (сборщики, движок, активные протоколы) от **архива прошлых экспериментов**, мешает навигации, провоцирует хаотичные импорты между `run_*.py` и мешает настроить чистые границы для линтеров, тестов и CI.

### 1.6. Скрытая архитектурная зависимость: `research/check_docs.py` и `.ps1`
**Критическое наблюдение, которое часто упускают при «наивной чистке»:**
1. В `research/check_docs.py` зашито жёсткое правило:
   - `ASSET_SUFFIXES = {".py", ".ps1", ".csv", ".json"}` — каждый файл с таким расширением в репозитории **обязан** быть прописан в `research/catalog/`.
   - Каждая локальная Markdown-ссылка `[...](...)` в управляемых документах (`research/*`, `Карта исследований.md`, `AGENTS.md`) **обязана** указывать на реально существующий файл на диске.
   - Если просто удалить `data/*.csv` с диска или вручную перетащить `run_*.py` в `archive/`, валидатор `check_docs.py` мгновенно выдаст сотни ошибок `broken local link` и `Uncataloged research asset`.
2. Все три PowerShell-скрипта (`attach_prospective_short_broker.ps1`, `run_brent_macro_paper_daily.ps1`, `run_frozen_sector_daily.ps1`) вычисляют пути от `$PSScriptRoot`:
   - `$PSScriptRoot/.venv/Scripts/python.exe`
   - `capture_short_broker_snapshot.py`, `collect_brent_macro_paper.py`, `frozen_sector_protocol.json`, `data\frozen-forward`
   - Токен T-Invest читается из зашифрованного Windows DPAPI-файла `%LOCALAPPDATA%\ml-geek\TInvestToken.xml` (грамотная практика безопасности — её нужно **сохранить**, не ломая!).

---

## 2. Целевая архитектура и инженерные решения

### 2.1. Разделение «Что хранится в Git» vs «Что хранится вне Git»

В профессиональной quant-разработке действует жёсткое правило: **Git хранит код, конфигурации, документацию и криптографические отпечатки данных (манифесты), но НЕ хранит сырые рыночные массивы и пересчитываемые кэши.**

Почему **НЕ рекомендуется Git LFS** для этого проекта:
- Бесплатные лимиты GitHub LFS (1 ГБ хранения / 1 ГБ трафика в месяц) мгновенно сгорят при расширении архива до 3–5 лет (Трек 02).
- LFS плохо подходит для часто перегенерируемых кэшей и CSV.
- Клонирование без LFS всё равно ломает скрипты, а при миграции между хостингами добавляет лишнюю сложность.

**Рекомендуемая модель хранения (трёхслойная):**

| Слой | Примеры файлов | В Git? | Где хранится и как версионируется |
|---|---|---|---|
| **1. Код, конфиги, протоколы, документация** | `src/`, `scripts/`, `tests/`, `configs/`, `research/`, `pyproject.toml`, `uv.lock`, `*.ps1` | **Да** | Git (размер репозитория `< 10 МБ`) |
| **2. Компактные результаты и манифесты** | `data/manifest.json`, компактные JSON-сводки протоколов и форвард-отчётов (`< 500 КБ`), метаданные экспериментов | **Да** | Git (фиксируют выводы и SHA-256 входных данных) |
| **3. Сырые данные, кэши, локальные артефакты** | `data/raw/*`, `data/processed/*.parquet`, `data/cache/*`, `data/*.csv`, `data/*.pkl`, `data/*.npz`, `data/*.sqlite3`, `artifacts/*.html`, `logs/*.log` | **Нет** (в `.gitignore`) | Локальный диск + бэкап (облако / S3 / внешний диск / опционально DVC), контроль целостности по SHA-256 из `data/manifest.json` |

### 2.2. Формат хранения данных: отказ от `pickle` и переход на Parquet + Manifest

1. **Сырые и обработанные свечи:** перевести основные минутные таблицы (`universe-candles.csv`, `new-universe-candles.csv`, `candles.csv`, `moex-*-minute.csv`) в **Apache Parquet** (`compression="zstd"`):
   - Сжатие: `~464 МБ` CSV превратятся примерно в **`50–80 МБ`** Parquet.
   - Скорость чтения: `10–30×` быстрее `csv.DictReader` / `csv.reader`, с возможностью читать только нужные тикеры и колонки (column pruning / predicate pushdown).
   - Типобезопасность: жёсткая схема (`ts_utc: timestamp[us, tz=UTC]`, `ticker: dictionary`, `open/high/low/close: float64`, `volume: int64`).
2. **Кэши экспериментов (`r100`, `r105`, `strategy-lab`):**
   - Полностью запретить `pickle` для новых кэшей.
   - Табличные кэши → `.parquet`, плотные числовые тензоры/эмбеддинги (`r109`) → `.npz` (с `allow_pickle=False`!), метаданные → `.json`.
   - Каждый кэш обязан быть **100% воспроизводимым** из команды сборки и лежать в `data/cache/` (в `.gitignore`).
3. **Манифест данных `data/manifest.json` (хранится в Git):**
   Описывает каждый внешний датасет: относительный путь, SHA-256, размер в байтах, диапазон дат, число строк, источник и точную команду восстановления/пересборки.

```json
{
  "schema_version": 1,
  "datasets": [
    {
      "id": "moex-original-universe-1m",
      "path": "data/processed/universe-candles.parquet",
      "legacy_csv": "data/universe-candles.csv",
      "sha256": "<sha256_hex>",
      "bytes": 18432000,
      "rows": 1450000,
      "date_range": ["2025-10-01", "2026-11-25"],
      "source": "T-Invest / MOEX TQBR",
      "rebuild_command": "uv run python scripts/collectors/download_candles.py --protocol configs/frozen_sector_protocol.json"
    },
    {
      "id": "r100-cache-original",
      "path": "data/cache/r100-original.parquet",
      "sha256": "<sha256_hex>",
      "bytes": 0,
      "ephemeral_cache": true,
      "rebuild_command": "uv run python archive/experiments/r100_build_cache.py --group original"
    }
  ]
}
```

### 2.3. Целевая структура директорий

Чтобы не ломать проект одним гигантским переездом, вводится чистая, стандартная для Python/Quant структура:

```text
trading-model/
├── pyproject.toml                  # Единственный источник зависимостей, ruff, pytest, build-system
├── uv.lock                         # Детерминированный lock-файл окружения
├── .gitignore                      # Полный список исключений (Python, данные, кэши, ОС, Obsidian)
├── .python-version                 # Например: 3.13
├── README.md                       # Краткая точка входа: как поднять среду, проверить данные, запустить тесты
├── AGENTS.md                       # Правила для ИИ-агентов
├── Карта исследований.md           # Главный индекс Obsidian
├── rules.md                        # Регламент исследований
│
├── src/
│   └── trading_model/              # Чистый устанавливаемый пакет (наполняется в Треке 03)
│       ├── __init__.py
│       └── manifest.py             # Утилита проверки SHA-256 и разрешения путей данных
│
├── configs/                        # Все JSON-протоколы и сертификаты
│   ├── certs/
│   │   └── Russian_Trusted_Root_CA.cer
│   ├── frozen_sector_protocol.json
│   ├── frozen_short_stop_protocol.json
│   ├── frozen_market_context_protocol.json
│   ├── new_universe_protocol.json
│   └── r100-two-stage-long-filter-contract.json
│
├── scripts/
│   ├── windows/                    # Windows PowerShell-обёртки (живой сбор)
│   │   ├── attach_prospective_short_broker.ps1
│   │   ├── run_brent_macro_paper_daily.ps1
│   │   └── run_frozen_sector_daily.ps1
│   ├── collectors/                 # Загрузчики MOEX и T-Invest + collect_fresh.py
│   └── maintenance/                # Инфраструктурные скрипты (build_manifest.py, migrate_links.py)
│
├── archive/                        # Замороженное наследие R001–R128 (read-only)
│   ├── experiments/                # Старые run_*.py и вспомогательные модули R001–R128
│   └── protocols/                  # Исторические *-protocol.md и *-report.md из корня
│
├── research/                       # Граф Obsidian (areas, experiments, catalog, check_docs.py)
├── tests/                          # Юнит-тесты (начиная с test_strategy_lab.py + test_manifest.py)
│
├── data/                           # Тяжёлые файлы в .gitignore! В Git только manifest.json + сводки
│   ├── manifest.json               # В Git
│   ├── raw/                        # В .gitignore (исходные CSV)
│   ├── processed/                  # В .gitignore (Parquet)
│   ├── cache/                      # В .gitignore (пересчитываемые кэши)
│   └── frozen-forward/             # В Git только компактные report-*.json; свечи candles-*.csv -> в .gitignore
│
├── artifacts/                      # В .gitignore (HTML-графики R056/R075, экспорты)
└── logs/                           # В .gitignore (*.log)
```

> **Почему двухфазный перенос лучше одномоментного?**
> - **Фаза 1A (безопасный минимум, День 1):** чистка мусора + `.gitignore` + `pyproject.toml`/`uv.lock` + вывод тяжёлых данных из Git через `data/manifest.json` + обновление `research/check_docs.py` + создание `src/trading_model/`. При этом `run_*.py` ещё не двигаются с корня — все старые скрипты продолжают работать 1-в-1.
> - **Фаза 1B (структурный переезд, День 2):** автоматизированный перенос `run_*.py` и корневых `*-protocol.md` в `archive/`, `.ps1` в `scripts/windows/`, JSON-протоколов в `configs/` с помощью скрипта `scripts/maintenance/migrate_layout.py`, который **атомарно обновляет все ссылки** в `research/` и пути в `.ps1`, после чего `research/check_docs.py` обязан вернуть `OK`.

### 2.4. Чистка истории Git: «золотое окно»

Сейчас в репозитории **всего 2 коммита** (`d3c72ea` и `0582284`). Это редкий и идеальный момент:
- Если просто удалить `678 МБ` данных и `english-exercises-43-46.txt` обычным третьим коммитом, они **навсегда останутся в истории Git** (репозиторий продолжит весить `~92 МБ` при каждом `git clone`, а личный файл `english-exercises-43-46.txt` останется публично доступен в коммите `d3c72ea`).
- Если же очистить историю сейчас через `git filter-repo` (или пересобрать чистый корневой коммит на новой ветке после полного локального бэкапа), размер `.git` упадёт с **`~92 МБ` до `~2–4 МБ`**, а личный файл полностью исчезнет из публичной истории GitHub.
- *Важно:* если репозиторий остаётся публичным, после `force-push` стоит проверить, что старые коммиты не закэшированы в PR/ветках, а если хочется полной приватности — лучше переключить видимость репозитория на **Private** в настройках GitHub.

### 2.5. Управление окружением: `uv` + `pyproject.toml` (PEP 621)

Почему `uv` (от Astral) — лучший выбор для этого проекта на Windows + Python 3.13:
- Ставится одним бинарником, работает в 10–50× быстрее `pip`, корректно управляет версией Python (`.python-version`) и создаёт кроссплатформенный `uv.lock` (работает одинаково на Windows и Linux CI).
- Автоматически устанавливает `src/trading_model` в editable-режиме (`uv sync`) — больше никаких проблем с рабочим каталогом (`cwd`) и `PYTHONPATH`.
- Все `.ps1`-скрипты могут использовать `.venv\Scripts\python.exe`, созданный через `uv sync`, без переписывания планировщика задач Windows.

---

## 3. Готовые шаблоны конфигураций

### 3.1. Рекомендуемый `.gitignore`

```gitignore
# --- Python & bytecode ---
__pycache__/
*.py[cod]
*$py.class
*.egg-info/
.eggs/
build/
dist/
.pytest_cache/
.ruff_cache/
.mypy_cache/
.coverage
htmlcov/

# --- Virtual environments ---
.venv/
venv/
ENV/

# --- Secrets & local credentials ---
.env
.env.*
!.env.example
*token*.xml
*secret*
*.pem
*.key

# --- Heavy market data, caches & local databases ---
# В Git допускаются только data/manifest.json и компактные итоговые сводки
data/raw/
data/processed/
data/cache/
data/*.csv
data/*.pkl
data/*.npz
data/*.parquet
data/*.sqlite3
data/*.sqlite3-journal
data/frozen-forward/candles-*.csv
data/fresh-r091/*.csv

# --- Generated artifacts & logs ---
artifacts/
logs/
*.log
*.html
*.[lL][fF][sS]

# --- Editors, Obsidian & AI tools ---
.obsidian/workspace.json
.obsidian/workspace-mobile.json
.vscode/
.idea/
opencode.jsonc
.DS_Store
Thumbs.db
```

### 3.2. Шаблон `pyproject.toml`

> **Примечание перед фиксацией:** сначала снимите снимок вашего текущего `.venv` командой `.\.venv\Scripts\python.exe -m pip freeze > legacy-requirements.txt`, чтобы убедиться, что в `dependencies` попали все библиотеки, реально используемые в старых `run_*.py` (например, если в каком-то скрипте использовался `lightgbm`, `catboost` или `pandas`, добавьте их явно).

```toml
[build-system]
requires = ["hatchling>=1.25"]
build-backend = "hatchling.build"

[project]
name = "trading-model"
version = "0.1.0"
description = "Quantitative trading research platform for MOEX equities and derivatives"
readme = "README.md"
requires-python = ">=3.12,<3.14"
dependencies = [
    "numpy>=2.0,<3.0",
    "scipy>=1.13,<2.0",
    "scikit-learn>=1.5,<2.0",
    "threadpoolctl>=3.5,<4.0",
    "pyarrow>=18.0,<20.0",
    "polars>=1.15,<2.0",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.3",
    "pytest-cov>=6.0",
    "ruff>=0.8",
    "mypy>=1.13",
]

[tool.hatch.build.targets.wheel]
packages = ["src/trading_model"]

[tool.pytest.ini_options]
testpaths = ["tests"]
addopts = "-q --strict-markers"

[tool.ruff]
target-version = "py312"
line-length = 100
extend-exclude = ["archive"]

[tool.ruff.lint]
select = ["E", "F", "W", "I", "B", "UP"]
ignore = ["E501"]
```

### 3.3. Адаптация `research/check_docs.py` под внешние данные

Чтобы удаление `678 МБ` данных из Git не ломало `check_docs.py` на машинах без локальной папки `data/raw/`, внесите в `research/check_docs.py` точечное расширение:
1. Загружать множество путей из `data/manifest.json` (`manifest_paths = {item["path"], item.get("legacy_csv") for item in manifest["datasets"]}`).
2. При проверке локальных Markdown-ссылок считать ссылку валидной, если `relative in files or relative in manifest_paths`.
3. Добавить `artifacts`, `logs`, `data/raw`, `data/processed`, `data/cache` в `IGNORED` (чтобы локальные кэши не требовали ручной регистрации в `research/catalog/`).
4. Проверять целостность самого `data/manifest.json` (если файл присутствует локально на диске — опциональный флаг `--verify-hashes` сверяет его SHA-256).

---

## 4. Пошаговый план исполнения (Runbook)

Выполняйте строго по шагам в Windows PowerShell из корня репозитория.

### Шаг 0. Страховочный бэкап и инвентаризация (15 минут)
1. Скопируйте **всю** текущую папку проекта (включая `data/` и `.git/`) во внешний бэкап (например, `D:\backups\trading-model-2026-12-06\`). Никаких деструктивных действий до завершения копирования!
2. Зафиксируйте текущее состояние окружения и валидатора:
   ```powershell
   .\.venv\Scripts\python.exe --version
   .\.venv\Scripts\python.exe -m pip freeze > legacy-requirements.txt
   .\.venv\Scripts\python.exe research/check_docs.py
   ```
3. Сверьте, какие именно файлы > 100 МБ лежат у вас локально в `data/` и не попали в Git (в частности, `data/r100-cache-original.pkl` или крупные CSV), чтобы включить их в `data/manifest.json`.

### Шаг 1. Генерация `data/manifest.json` и конвертация ключевых CSV в Parquet (1–2 часа)
1. Напишите небольшой скрипт `scripts/maintenance/build_manifest.py`, который:
   - обходит все `.csv`, `.parquet`, `.npz`, `.sqlite3` в `data/`;
   - считает `sha256`, размер в байтах и (для CSV/Parquet) число строк + мин/макс дату;
   - сохраняет `data/manifest.json` в отсортированном детерминированном виде.
2. Конвертируйте базовые минутные CSV (`universe-candles.csv`, `new-universe-candles.csv`, `candles.csv`, `moex-*.csv`) в `data/processed/*.parquet` (ZSTD), проверьте совпадение числа строк и контрольных сумм колонок (`open/high/low/close/volume`).
3. Перенесите локальные копии `.pkl`-кэшей (`r100-cache-*.pkl`, `r105-exit-action-cache-*.pkl`) в `data/cache/` и задокументируйте в `data/manifest.json` точную команду их пересборки (`r100_build_cache.py`, `r105_build_cache.py`).

### Шаг 2. Обновление `.gitignore` и очистка индекса Git (30–60 минут)
1. Запишите новый `.gitignore` (из раздела 3.1).
2. Удалите посторонний и временный мусор с диска и из индекса:
   ```powershell
   git rm -f english-exercises-43-46.txt
   git rm -rf __pycache__
   git rm --cached .obsidian/workspace.json
   git rm --cached baseline-check.log r105-cache-build.log r105-run.log
   git rm --cached R056-лонг-и-шорт-свечи.html R075-свечи-и-сделки.html
   git rm --cached opencode.jsonc
   ```
   *(HTML-графики и логи при желании предварительно переместите локально в `artifacts/` и `logs/`.)*
3. Уберите тяжёлые данные из индекса Git, **сохранив их локально на диске** (`--cached` не удаляет файлы с диска!):
   ```powershell
   git rm --cached data/*.csv data/*.pkl data/*.npz data/*.sqlite3 data/*.log
   git rm --cached data/frozen-forward/candles-*.csv
   git rm --cached data/fresh-r091/*.csv
   ```
4. **Опционально, но настоятельно рекомендуется (чистка 2-коммитной истории):**
   Установите `git-filter-repo` и вырежьте из истории коммитов `d3c72ea` и `0582284`:
   - `english-exercises-43-46.txt`
   - `__pycache__/`
   - `*.pkl`, `*.npz`, `*.sqlite3`, `*.html`, `*.log`
   - крупные `data/*.csv`
   После этого проверьте размер объекта репозитория:
   ```powershell
   git gc --prune=now --aggressive
   git count-objects -vH
   ```
   Ожидаемый `size-pack`: **< 5–10 МБ** вместо `~92 МБ`. Выполните `git push --force-with-lease origin main` только после проверки, что локальная копия полностью исправна.

### Шаг 3. Фиксация воспроизводимого окружения (`pyproject.toml` + `uv.lock`) (1 час)
1. Установите `uv` (`winget install --id=astral-sh.uv -e`).
2. Создайте `pyproject.toml`, `.python-version` (`3.13`), минимальный пакет `src/trading_model/__init__.py` и `src/trading_model/manifest.py`.
3. Пересоберите `.venv` декларативно (сверьте список зависимостей с `legacy-requirements.txt` из Шага 0):
   ```powershell
   uv sync --extra dev
   uv run python -c "import trading_model, numpy, scipy, sklearn, pyarrow; print('OK')"
   ```
4. Удалите временный `legacy-requirements.txt` после переноса всех нужных пакетов в `pyproject.toml`. Закоммитьте `pyproject.toml` и `uv.lock`.

### Шаг 4. Адаптация `research/check_docs.py` и Фаза 1B — перенос структуры (2–4 часа)
1. Обновите `research/check_docs.py` для поддержки `data/manifest.json` и игнорирования `artifacts/`, `logs/`, `data/raw/`, `data/processed/`, `data/cache/`. Убедитесь, что `uv run python research/check_docs.py` возвращает `OK`.
2. Перенесите `Russian_Trusted_Root_CA.cer` → `configs/certs/Russian_Trusted_Root_CA.cer`, JSON-протоколы → `configs/`, `data/fresh-r091/collect_fresh.py` → `scripts/collectors/collect_fresh.py`, `test_strategy_lab.py` → `tests/test_strategy_lab.py`.
3. Перенесите три `.ps1`-скрипта в `scripts/windows/`, обновив вычисление корня репозитория:
   ```powershell
   $RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
   $python = Join-Path $RepoRoot '.venv\Scripts\python.exe'
   ```
   *Обязательно сохраните* чтение токена из `$env:LOCALAPPDATA\ml-geek\TInvestToken.xml` (DPAPI) и обновите пути в Windows Task Scheduler (если скрипты стоят на расписании).
4. Запустите автоматический скрипт переноса `scripts/maintenance/migrate_layout.py`, который:
   - переносит исторические `run_*.py` (не используемые боевыми сборщиками) в `archive/experiments/` и старые `*-protocol.md` / `*-report.md` в `archive/protocols/`;
   - автоматически обновляет все относительные Markdown-ссылки в `research/experiments/`, `research/catalog/`, `research/areas/`, `контекст-для-нового-чата.md`, `гипотезы.md`;
   - в конце запускает `uv run python research/check_docs.py` и падает при любой битой ссылке.
   > **Предосторожность для старых `run_*.py`:** чтобы не сломать перекрёстные импорты внутри архива до завершения Трека 03, все перенесённые `run_*.py` и старые хелперы должны остаться **в одной директории** `archive/experiments/` (тогда их запуск из `archive/experiments/` сохранит локальную видимость импортов друг друга).

### Шаг 5. Добавление базовой проверки и `README.md` (30 минут)
1. Создайте `README.md` в корне (1 экран): назначение проекта, установка (`uv sync --extra dev`), проверка данных (`uv run python -m trading_model.manifest --verify`), запуск тестов (`uv run pytest`) и проверка документации (`uv run python research/check_docs.py`).
2. Добавьте `tests/test_manifest.py` (проверка схемы `data/manifest.json` и корректности расчёта SHA-256).
3. Подключите базовый локальный pre-check (или GitHub Actions workflow `.github/workflows/ci.yml`), который на каждый push прогоняет `ruff check src tests`, `pytest` и `python research/check_docs.py`.

---

## 5. Критерии приёмки (Definition of Done)

Трек 01 считается **полностью завершённым** только при выполнении **всех** пунктов:

- [ ] **Размер репозитория:** `git count-objects -vH` показывает `size-pack < 10 МБ`; чистый `git clone` в новую папку занимает `< 15 МБ` (было `~690 МБ` в дереве / `~92 МБ` в pack).
- [ ] **Чистота индекса:** в `git ls-files` отсутствуют `*.pyc`, `__pycache__/`, `*.pkl`, `*.log`, `*.html`, `.obsidian/workspace.json`, `english-exercises-43-46.txt`, сырые `data/*.csv`.
- [ ] **Воспроизводимость окружения:** клонирование в чистую директорию + `uv sync --extra dev` проходит без ошибок; `uv run pytest` и `uv run ruff check src tests` зелёные.
- [ ] **Целостность данных:** `data/manifest.json` описывает 100% используемых датасетов и кэшей (включая ранее выпавший >100 МБ кэш `r100-cache-original`), содержит SHA-256 и команды пересборки; проверка локальных файлов через `manifest.py --verify` проходит без расхождений.
- [ ] **Целостность графа знаний:** `uv run python research/check_docs.py` завершается с кодом возврата `0` (ноль битых ссылок и неучтённых активов).
- [ ] **Работоспособность живого сбора:** все три `.ps1`-скрипта в `scripts/windows/` проходят синтаксическую проверку PowerShell, а `run_brent_macro_paper_daily.ps1 -Probe` и `run_frozen_sector_daily.ps1 -SmokeTest` корректно находят `.venv`, конфиги и DPAPI-токен.
- [ ] **Секреты:** проверка `git log -p` / `gitleaks` подтверждает отсутствие токенов, паролей и идентификаторов брокерских счетов в истории Git.

---

## 6. Границы ответственности (что сознательно вынесено в другие треки)

Чтобы Трек 01 не раздулся и завершился за 1–2 дня, в его рамках **НЕ выполняются**:
- Переписывание логики бэктеста и разрыв цепочки импортов `run_r128 -> run_decision_grid_study -> ...` → **Трек 03**.
- Докачка 3–5 лет истории, расширение юниверса и добавление дивидендных отсечек → **Трек 02**.
- Починка TLS-таймаутов, retry и логики выбора брокерского счёта в сборщиках → **Трек 04**.
- Изменение стратегий, удаление эвристики «кнут и пряник», новые эксперименты → **Трек 05**.
- Декомпозиция монолитов `результаты-тестов.md` (`332 КБ`) и `гипотезы.md` (`103 КБ`) → **Трек 06**.
