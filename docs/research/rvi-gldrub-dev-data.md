---
date: 2026-12-30
date_kind: created
updated: 2026-12-30
---

# Дневные данные RVI и GLDRUB_TOM

Источник — [история RVI на RTSI](https://iss.moex.com/iss/history/engines/stock/markets/index/boards/RTSI/securities/RVI.json?from=2021-01-01&till=2025-12-31) и [история GLDRUB_TOM на CETS](https://iss.moex.com/iss/history/engines/currency/markets/selt/boards/CETS/securities/GLDRUB_TOM.json?from=2021-01-01&till=2025-12-31) в MOEX ISS.
Запрос ограничен периодом 2021-01-01…2025-12-31 включительно. В обоих файлах первая дата 2021-01-04, последняя 2025-12-30.

| Файл в `data/processed/` | 2021 | 2022 | 2023 | 2024 | 2025 | Всего | Dev |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| rvi_daily.parquet | 255 | 239 | 254 | 256 | 254 | 1258 | 958/958 |
| gldrub_daily.parquet | 255 | 252 | 254 | 256 | 254 | 1271 | 958/958 |

Dev охватывает даты IMOEX из `indices_daily.parquet` за 2022-03-28…2025-12-30. Даты уникальны и отсортированы. Пропущенных дат Dev, пустых значений и неположительных цен закрытия нет. Пропуски не заполнялись.

Общие поля — `boardid`, `secid`, `tradedate` (строки), `open`, `high`, `low`, `close` (Float64).
Для GLDRUB_TOM дополнительно сохранены `waprice` (Float64) и `numtrades` (Int64).

## SHA-256

- RVI — `093c2d059844dd9479bc672e9499a5c4ee99cf8ee61d39b437c29eacf5595a02`
- GLDRUB_TOM — `8a764ce441d45d953ebed1f49320736f5995262d39a0db4912f1de993129556f`

## Воспроизведение

Для [сборщика](../../scripts/collectors/download_rvi_gldrub_daily.py) требуется явный маршрут MOEX в окружении процесса.
Регистрация обновляет только эту пару в [манифесте](../../data/manifest.json).

```powershell
uv run --locked python scripts/collectors/download_rvi_gldrub_daily.py --ca-file configs/Russian_Trusted_Root_CA.cer
uv run --locked python scripts/collectors/build_data_manifest.py --register-rvi-gldrub
uv run --locked --extra dev python scripts/verify_data_manifest.py
```

[Тесты](../../tests/test_collect_rvi_gldrub.py) используют синтетические страницы ISS.
Стратегии не рассчитывались. Новых попыток 0, N_trials = 54.
