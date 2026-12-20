---
date: 2026-12-20
date_kind: created
updated: 2026-12-20
---

# AlgoPack EQ за Dev

Windows-раннер берёт необязательный `MOEX_HTTPS_PROXY` из процесса, при отсутствии — из `%LOCALAPPDATA%\ml-geek\live_env.json`.
В отчёте `transport_mode` равен `explicit_proxy` для CONNECT и `direct` при пустом значении.

[Сборщик](../../scripts/collectors/download_algopack_eq_dev.py) и [раннер](../../scripts/windows/run_algopack_dev_backfill.ps1). Срезы SBER на apim.moex.com, 20 декабря 2026. В обеих таблицах data.dates указано 2020-01-03 … 2026-12-20. Это метаданные сервера. Полнота истории и остальных бумаг не проверена. Запросы ограничены 2022-03-28 … 2025-12-31 включительно.

| Дата | tradestats | obstats |
|---|---:|---:|
| 2022-06-01 | 104 | 104 |
| 2024-06-03 | 161 | 161 |
| 2025-12-15 | 199 | 197 |

Колонки data в исходном регистре и порядке.

```text
tradestats
tradedate tradetime secid pr_open pr_high pr_low pr_close pr_std vol val trades pr_vwap pr_change trades_b trades_s val_b val_s vol_b vol_s disb pr_vwap_b pr_vwap_s SYSTIME sec_pr_open sec_pr_high sec_pr_low sec_pr_close

obstats
tradedate tradetime secid spread_bbo spread_lv10 spread_1mio levels_b levels_s vol_b vol_s val_b val_s imbalance_vol_bbo imbalance_val_bbo imbalance_vol imbalance_val vwap_b vwap_s vwap_b_1mio vwap_s_1mio SYSTIME
```

tradetime имеет формат HH:MM:SS. У первой строки tradestats 2022-06-01 в 10:05:00 значение SYSTIME равно 2024-08-11 13:58:48. Архив мог быть пересобран. Витрина не доказывает доступность сигнала в момент торгов. Прогрев и месяцы состава PIT определяют только список загрузки. Для исследования потребуется отдельный отбор по фактической дате действия состава.

## Запуск из корня в PowerShell

Используется сохранённый PSCredential в `%LOCALAPPDATA%\ml-geek\MoexAlgoPackToken.xml`. Запускать по выходным или ночью. Раннер проверяет время при старте и блокирует будни с 09:20 по 20:15 МСК включительно. Исключение задаётся явно через `-AllowMarketHours`. Уже начатый процесс сам в 09:20 не остановится. Запускайте по одной порции с запасом времени.

```powershell
$runner = 'scripts/windows/run_algopack_dev_backfill.ps1'
& $runner --probe
& $runner --backfill --tickers SBER --months 2025-12 --products tradestats,obstats --max-tasks 2
```

После отдельного согласования полного сбора повторять `& $runner --backfill --max-tasks 50`. Лимит считает новые задачи по продукту, тикеру и месяцу. Из `data/processed/universe_pit.parquet` берётся Top-40 плюс предыдущий месяц каждого состава с устранением повторов. В текущем файле 1 949 пар, 3 898 задач.

HTTPX повторно использует соединение. Первое TLS-рукопожатие иногда зависает. После пяти неудачных попыток повторите ту же команду позже. Сборщик сверяет TOTAL и дочитывает до пустой страницы. В `data/cache/algopack_eq_dev/<product>/<secid>/` сначала атомарно заменяется YYYY-MM.parquet, затем YYYY-MM.meta.json со статусом ok или empty и SHA-256. Незавершённая пара без маркера загружается снова. Несовпадение хеша останавливает запуск для разбора.

Только после проверки полноты и согласования обновления манифеста выполнить `& $runner --build`. Команда собирает имеющиеся чекпоинты, включая частичную историю, и заменяет `data/processed/algopack_tradestats_daily.parquet` и `data/processed/algopack_obstats_daily.parquet` по отдельности.

Ключ — tradedate и secid. Префикс all_ включает весь день, main_ ограничен метками 10:00:00 … 18:40:00 включительно. Для каждой части сохраняются число строк, крайние метки и максимальный SYSTIME. В tradestats суммы val в рублях, vol и trades в единицах API. avg равен отношению сумм val и trades по стороне, imbalance равен (val_b − val_s) / (val_b + val_s), нулевой знаменатель даёт null. Неполные суммы дают null. disb_mean — простое среднее. В obstats средние и медианы считаются без пропусков, числовой ноль учитывается.
