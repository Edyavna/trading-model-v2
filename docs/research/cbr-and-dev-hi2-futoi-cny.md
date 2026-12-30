---
date: 2026-12-30
date_kind: created
updated: 2026-12-30
---

# Банк России, CNYRUB_TOM, FUTOI и HI2

База f4f3c22d42148d6661cd37282ca917d1d2b01153. Инженерная проверка, N_trials=0.
Доходности, IC и торговые решения не рассчитывались. Даты Dev ограничены по tradedate.
Метка SYSTIME относится к ответу источника и сама по себе не доказывает момент доступности.

## Ежедневный срез ЦБ

[Сборщик](../../src/trading_model/live/collect_cbr_daily.py) работает напрямую через HTTPS
(verify=True, trust_env=False, follow_redirects=False, connect 10 с, read 20 с).
Не более трёх попыток на сетевой сбой, HTTP 429 и 5xx с паузами 1 и 2 секунды.
Для каждого источника записываются URL, статус HTTP, время получения UTC, число попыток,
размер и SHA-256 исходных байт до gzip для сохранённых ответов. Формат parsed.json.gz:

|Источник|Поля|
|---|---|
|[RUONIA](https://www.cbr.ru/hd_base/ruonia/dynamics/)|date, rate (% годовых), volume_bln (млрд ₽), trades, participants, publication_date|
|[KeyRate](https://www.cbr.ru/hd_base/KeyRate/)|date, rate (%)|
|[XML_daily](https://www.cbr.ru/scripts/XML_daily.asp)|date, code, nominal, value (рублей за nominal), обязательны USD, CNY, EUR|

Время фактической доступности внутри даты публикации RUONIA неизвестно. В 12:30 может
быть доступно только предыдущее значение. Для последующей работы сохранять received_at_utc.
`uv run --locked python -m trading_model.live.collect_cbr_daily` создаёт
`data/live_cbr/{дата МСК}/{метка UTC}/` с ruonia.html.gz, key_rate.html.gz,
xml_daily.xml.gz, parsed.json.gz и meta.json. Параметр --output-dir разрешает только
корень live_cbr и его подкаталоги. Файлы заменяются атомарно. В health_status.json
под корнем вывода и в meta.json есть counts, последние ставки, начало, конец и статус.
Ошибка источника даёт status=error, exit 1 и не прерывает обработку остальных.
Успех даёт ok и 0. [Windows](../../scripts/windows/run_cbr_daily.ps1) без параметров
запускает сбор в build/cbr-venv, -Install регистрирует `\MLGeekForward\CbrDaily`
по будням в 12:30 МСК (15 мин, IgnoreNew). Установка только после отдельного решения.
В PR проверены синтетические ответы и имитация планировщика, без установки и живого сбора ЦБ.

В [MOEX Forward](../../src/trading_model/live/collect_moex_forward.py) ключ RUSFAR
содержит значение индекса, rusfar_rows — количество строк analytics. Имя набора и файл
rusfar.json.gz прежние. Регрессия покрыта [тестами](../../tests/test_cbr_and_dev_collectors.py).
Дополнительно временный пример Windows PowerShell ConvertFrom-Json прочитал 13.91 и 7.

## Воспроизведение Dev

Из корня с локальными MOEX_HTTPS_PROXY и MOEX_ALGOPACK_TOKEN в окружении процесса.
[Общий транспорт](../../scripts/collectors/dev_snapshot.py) использует CA проекта, явный
маршрут, пул с поддержкой HTTP/2, до пяти попыток и проверку отражения секретов.
Параметр --end-date ограничивает верхнюю дату до HTTP. Не использовать сокращённый
интервал в каталоге сертифицированных файлов. Каждый запуск заменяет свой Parquet.
Проверка в PR выполнялась в изолированной копии с 455 проверенными входами.
Временная обёртка ограничивала частоту и приостанавливала HTTP вокруг Live-окон.

```powershell
uv run --locked python scripts/collectors/download_cnyrub_daily.py
uv run --locked python scripts/collectors/download_futoi_extended_daily.py
uv run --locked python scripts/collectors/download_algopack_hi2_dev.py
uv run --locked python scripts/collectors/certify_cny_futoi_hi2.py
uv run --locked python scripts/collectors/build_data_manifest.py --register-cny-futoi-hi2
uv run --locked --extra dev python scripts/verify_data_manifest.py
```

[Проверка покрытия](../../scripts/collectors/certify_cny_futoi_hi2.py) не рассчитывает
торговые метрики. [Регистрация](../../scripts/collectors/build_data_manifest.py) меняет
только три записи [манифеста](../../data/manifest.json), без запуска анализа разрывов.
Исходные API могут пересобирать архивы. SHA-256 фиксирует конкретный снимок.

## CNYRUB_TOM

[Загрузка](../../scripts/collectors/download_cnyrub_daily.py) за 01.01.2021–31.12.2025.
CETS history даёт OHLC, WAPRICE, NUMTRADES. На контрольной дате 03.06.2024 в history
нет денежных оборотов, а дневная свеча вернула null. Дополнительно агрегирован
APIM fx/tradestats/CNYRUB_TOM по tradedate: value_rub = сумма val, fx_volume = сумма vol
в исходных единицах, fx_trades = сумма trades. Присоединение слева к истории CETS.
Разные торговые интервалы могут давать различные числа сделок, не подменять NUMTRADES.

|Период|Даты|Пропуски IMOEX|Расхождения числа сделок|same_day по max_systime FX|
|---|---:|---:|---:|---:|
|04.01.2021–30.12.2025|1271|—|933|0/1271|
|Календарь IMOEX с 01.06.2022|915/915|0|895|0/915|

В каждой строке цены, обороты и числа сделок положительные, пропусков и нулей нет.
У всех дат последняя метка FX позже tradedate, у 123 она за пределами Dev.
Это служебное время архива. В history нет подтверждения публикации цен.

## FUTOI

[Загрузка](../../scripts/collectors/download_futoi_extended_daily.py) за 28.03.2022–31.12.2025,
APIM по кварталам, latest=1, максимум tradetime внутри tradedate × ticker × clgroup.
Схема всех 13 полей сверена с futoi_daily.parquet. Временная проверка GD за
28.03.2022 и 03.06.2024 показала совпадение последних записей с intraday по всем полям,
кроме SYSTIME. Используется метка latest. Как в исходной витрине, даты сессии вне
границ Dev исключены. Полная пара — обе группы FIZ и YUR за дату. Доля same_day
считается по строкам, включая отсутствующие метки в знаменателе.

6 883 строки, 986 дат. Дни FUTOI включают даты вне календаря IMOEX. Пропуски —
даты IMOEX между первой и последней датой тикера без строк. Это сравнение календарей,
причина всех расхождений неизвестна. Последняя дата каждого тикера 29.12.2025.

|Тикер|Начало|Строки|Дни|FIZ / YUR|Пары|Пропуски|same_day, шт. (%)|
|---|---|---:|---:|---:|---:|---:|---:|
|GD|2022-03-28|1972|986|986 / 986|986|1|316 (16.0243)|
|CR|2022-04-21|1932|968|968 / 964|964|1|316 (16.3561)|
|IMOEXF|2023-11-16|898|449|449 / 449|449|120|320 (35.6347)|
|CNYRUBF|2022-12-30|1078|539|539 / 539|539|253|320 (29.6846)|
|GLDRUBF|2023-07-11|1003|505|505 / 498|498|156|320 (31.9043)|

Все остальные SYSTIME позже tradedate. Временный контроль latest по пяти тикерам
выявил по две строки без trade_session_date 28.08.2025 и по две с меткой сессии
05.01.2026 за tradedate 30.12.2025. Эти 20 строк исключены. Запросов на даты 2026 не было.

## HI2

[Загрузка](../../scripts/collectors/download_algopack_hi2_dev.py) по 958 датам IMOEX
с 28.03.2022 по 30.12.2025. У каждой страницы проверяются INDEX, TOTAL, PAGESIZE,
схема и длина. start увеличивается до TOTAL. Повтор ключа tradedate × secid × metric
при загрузке прерывает сбор. Хранятся также tradetime, value, reference и systime.
Завершённые непустые дни кэшируются в `tmp/hi2-dev/` с контрольной суммой.
Состав PIT определяется по последней effective_date ≤ tradedate и рангам 1–40.
Активная пара дополнительно требует volume > 0 в stocks_daily. Совпадение по точному
коду и дате означает наличие хотя бы одной метрики. Периоды до и после смены кода
не склеиваются. База сравнения — [предыдущие EQ-витрины](algopack-eq-dev-collector.md).

995 324 строки, 236 тикеров, 90 484 пары дата × тикер по 11 метрик каждая.
Пропущенных дат и null value нет. Сравнение по парам дата × тикер:

|Год|Дни|Строки|PIT Top-40|Пропуск|Активные|same_day, шт. (%)|
|---|---:|---:|---:|---:|---:|---:|
|2022|194|185845|7497/7760|263|7497/7755|0 (0)|
|2023|254|250327|9506/10160|654|9506/10147|0 (0)|
|2024|256|268048|9384/10240|856|9384/10165|194000 (72.3751)|
|2025|254|291104|9464/10160|696|9464/10146|284669 (97.7894)|
|Все|958|995324|35851/38320|2469|35851/38213|478669 (48.0918)|
|С 01.06.2022|915|953931|34179/36600|2421|34179/36498|478669 (50.1786)|

Итого покрытие PIT 93.5569%, активных 93.8189%. Ограничение для всех трёх витрин —
`uncertified_publication_timing`. У HI2 516 655 строк с более поздним SYSTIME, в том числе
весь 2022 и 2023 год. Данные не подключены к торговому решению.

## SHA-256 Parquet

- cnyrub_daily `5e31cdd68345eefd9c15d5e8bed45a99c557f1c9a87f64151bc8c5e7a4b2174a`
- futoi_extended_daily `5dcf6c30550fc7899473b397ad9d129c2ba706c25800f5306cb1264a0539dab8`
- algopack_hi2_daily `fd935b6c3d0d67816e1075043d88d690d11a9cb05a87722718da53fa74a7874e`
