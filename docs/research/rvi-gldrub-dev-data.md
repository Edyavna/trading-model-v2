---
date: 2026-12-30
date_kind: created
updated: 2026-12-31
---

# Дневные данные RVI и GLDRUB_TOM

Источник — [история RVI на RTSI](https://iss.moex.com/iss/history/engines/stock/markets/index/boards/RTSI/securities/RVI.json?from=2021-01-01&till=2025-12-30) и [история GLDRUB_TOM на CETS](https://iss.moex.com/iss/history/engines/currency/markets/selt/boards/CETS/securities/GLDRUB_TOM.json?from=2021-01-01&till=2025-12-30) в MOEX ISS.
Запрос ограничен периодом 2021-01-01…2025-12-30 включительно. В обоих файлах первая дата 2021-01-04, последняя 2025-12-30.

| Файл в `data/processed/` | 2021 | 2022 | 2023 | 2024 | 2025 | Всего | Dev |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| rvi_daily.parquet | 255 | 239 | 254 | 256 | 254 | 1258 | 958/958 |
| gldrub_daily.parquet | 255 | 252 | 254 | 256 | 254 | 1271 | 958/958 |

Dev охватывает даты IMOEX из `indices_daily.parquet` за 2022-03-28…2025-12-30. Даты уникальны и отсортированы. Пропущенных дат Dev, пустых значений и неположительных цен закрытия нет. Пропуски не заполнялись.

Общие поля — `boardid`, `secid`, `tradedate` (строки), `open`, `high`, `low`, `close` (Float64).
Для GLDRUB_TOM дополнительно сохранены `waprice` (Float64) и `numtrades` (Int64).

## SHA-256

- RVI — `093c2d059844dd9479bc672e9499a5c4ee99cf8ee61d39b437c29eacf5595a02`
- GLDRUB_TOM до добавления объёма — `8a764ce441d45d953ebed1f49320736f5995262d39a0db4912f1de993129556f`

- GLDRUB_TOM с объёмом — `243fbdec2f9bb1578e9e4ad32c44800006416245bed529982b6b3272922c875b`

## Объём CETS

[Свечи ISS](https://iss.moex.com/iss/engines/currency/markets/selt/boards/CETS/securities/GLDRUB_TOM/candles.json?iss.meta=off&interval=24&from=2022-08-26&till=2022-08-30)
за 26–30 августа 2022 вернули null для value и volume. Источник volume —
завершённые дневные биржевые свечи T-Invest GetCandles, UID
`258e2b93-54e8-4f2d-ba3d-a507c47e3ae2`. Один лот равен [грамму](l2-multi-asset-support.md).
Читаем непересекающиеся окна до 180 дней, проверяем порядок и совпадение дат.
Вместо количества сделок используем общий объём. Сумма volumeBuy и volumeSell
меньше него на 2 г 09.08.2022 и 4 г 20.09.2023.
volrur (Float64, ₽) восстанавливаем из volume (Int64, г) и WAPRICE ISS (₽/г).
Цена округлена, возможны различия границ сессий источников. В 1 271 паре
OHLC различаются open 26.09.2022 и close 14.02.2022 и 12.07.2022.
Все девять исходных колонок MOEX сохранены без расхождений.
Сверка сделана разово на исходном файле и выгрузке с помощью Polars.
Старые пины исследований остаются привязаны к прежним версиям файлов.

## Воспроизведение

Для [сборщика](../../scripts/collectors/download_rvi_gldrub_daily.py) нужны MOEX_HTTPS_PROXY, TINVEST_TOKEN и штатные настройки TLS и прокси T-Invest.
Регистрация обновляет только эту пару в [манифесте](../../data/manifest.json).

```powershell
uv run --locked python scripts/collectors/download_rvi_gldrub_daily.py --ca-file configs/Russian_Trusted_Root_CA.cer
uv run --locked python scripts/collectors/build_data_manifest.py --register-rvi-gldrub
uv run --locked --extra dev python scripts/verify_data_manifest.py
```

[Тесты](../../tests/test_collect_rvi_gldrub.py) используют синтетические страницы ISS.
Стратегии не рассчитывались. Новых попыток 0, N_trials = 54.
