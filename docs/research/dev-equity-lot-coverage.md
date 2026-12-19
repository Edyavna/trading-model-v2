---
date: 2026-12-16
date_kind: created
updated: 2026-12-19
---

# Шаг 1.2 C. Покрытие лотов акций Dev

[Контракт лотов](dev-equity-lots.md) · [Справочник v1](../../configs/dev_equity_lots.json) · [Приёмка](step12-acceptance-followup.md) · [Проверяющий скрипт](../../scripts/collectors/check_dev_equity_lots.py)

## Как повторить

Из корня с локальным архивом Dev выполни команды ниже. Два последних режима используют только GET, CA из `configs/Russian_Trusted_Root_CA.cer` и проверку имени хоста. ZIP читаются в памяти. Сборщик проверяет заявленные источники, первичный поиск заголовков в архиве sitenews был разовым.

```powershell
uv run --locked --extra dev python scripts/collectors/check_dev_equity_lots.py --offline
uv run --locked --extra dev python scripts/collectors/check_dev_equity_lots.py --verify-sources
uv run --locked --extra dev python scripts/collectors/check_dev_equity_lots.py --verify-dra --year 2025
```

## Старт и проверка доступных наблюдений

Для каждого порога берём первый effective_date каждого SECID среди 57 составов с liquidity_rank не выше порога. Старт требует действующего события с известной публикацией к 00:00 МСК. Проверяем и последующие наблюдаемые дни. Перенос места TCSG на T не доказывает лот T. В расчёте исходных 82 и 98 кодов используем присвоенные ранги.

| Выборка | Было | Стало | Осталось | Дневных строк | Минутных строк |
|---|---:|---:|---:|---:|---:|
| Top-40 | 7/82 | 18/82 | 64 | 16 904 | 13 348 670 |
| Top-50 | 7/98 | 22/98 | 76 | 19 789 | 15 056 482 |

Объёмы в таблице относятся к покрытым кодам от первого членства в соответствующем составе до 30.12.2025 либо конца доступной истории. Проверка охватывает также дни вне состава. Старт Top-40 подтверждён для AFLT ALRS CHMF DSKY IRAO ISKJ MAGN MVID NMTP NVTK PIKK ROLO SBERP SELG SFIN SPBE TATN TATNP. В Top-50 добавляются GLTR IRKT KMAZ UNAC.

Во всей выборке проверены 102 857 положительных дневных и 68 296 499 положительных минутных объёмов. Из минут исключены 2 096 строк по коду и обеим включённым границам [окон аномалий](../../configs/dev_minute_units.json). Делимость проверяется только на интервалах с доступным лотом. Остаток от деления НОД за день равен нулю для каждой проверенной группы. Месячные изменения НОД минут сопоставляются с событием в месяце перехода или предыдущем месяце из-за смешения старых и новых объёмов. Необъяснённых изменений не найдено. НОД не доказывает лот и не исключает кратковременных пропусков. Полная непрерывность официальных условий и допуск H-019 остаются открытыми.

## Основания новых записей

| Коды | Дата действия | Публикация и проверка |
|---|---|---|
| DSKY | 10.02.2017 | [08.02.2017](https://www.moex.com/n15099), лот 10 |
| AFLT ALRS SBERP | 06.11.2018 | [24.10.2018](https://www.moex.com/n21334), 100 → 10 |
| CHMF NMTP NVTK TATN TATNP KMAZ UNAC | 02.09.2019 | [31.07.2019](https://www.moex.com/n24501), полная HTML-таблица нужна из-за обрезки ISS |
| GLTR | 28.10.2020 | [27.10.2020](https://www.moex.com/n30782), А-7, 10 расписок в лоте |
| MAGN | 30.11.2020 | [19.11.2020](https://www.moex.com/n31269), 100 → 10 |
| SPBE | 19.11.2021 | [Параметры TQBR](https://www.moex.com/n37904) и [решение о старте](https://www.moex.com/n37901) от 18.11.2021, лот 1 |
| IRKT | 01.09.2023 | [Уточнение 28.08.2023](https://www.moex.com/n63464) сохраняет 100. [План 24.08.2023](https://www.moex.com/n63388) 100 → 10 отменён, изменение осталось только для SFIN |
| OZON | 11.11.2025 | [10.11.2025](https://www.moex.com/n95178), RU000A10CW95, лот 1 без lot_before. Стартового покрытия нет |

Текущий [ISS TQBR](https://iss.moex.com/iss/engines/stock/markets/shares/boards/TQBR/securities.json) служит контрольной точкой. Из 33 кодов каталога совпали 29, у DSKY GLTR ISKJ строки отсутствуют. У FESH переход 10 → 1 подтверждён [после Dev](https://www.moex.com/n104659). В ответе из 83 совпавших по SECID строк универсума у AMEZ и PIKK STATUS=N. Отсутствие строки само по себе не доказывает делистинг.

## Независимая сверка за 2025 год

[Приложение MOEX](https://www.moex.com/ru/iratraderesults) и [архив ISS](https://iss.moex.com/iss/archives/files/stock_dra_trade_params_archive.json) дают lot_size для основного режима Т+ в рублях. В 12 CSV проверены размер ZIP и число строк. Из 3 236 628 записей отобраны 27 456 для 88 кодов. С объёмами совпали 26 224 пары код-дата, 21 309 дневных и 18 547 776 минутных строк без остатка. За [06.02.2025](https://iss.moex.com/iss/statistics/engines/stock/dra_trade_params.json?date=2025-02-06) нет строк для 85 кодов с оборотом, пропущены 85 дневных и 65 398 минутных записей. Этот известный пробел выводится отдельно. Остальные пропуски останавливают проверку.

У OZON в архиве ISIN меняется с US69269L1044 на RU000A10CW95 до возобновления торгов. Дата спецификации не разрешает исполнение. SYSTIME не подтверждает время первоначальной публикации. Строки DRA не попадают в конфиг.

## Следующий добор

Первый приоритет — полная таблица А-7 приложения к дополнительным условиям на рынке акций до 01.04.2021 и её исторические редакции. Проверять режим, ISIN, дату публикации и вступления в силу. Приведённые ниже кандидаты не создают торгового допуска.

| Остаток Top-40 | SECID | Что искать |
|---|---|---|
| 31 | AFKS AKRN BANEP BELU BSPB CBOM FEES FLOT GAZP GTRK HYDR LIFE LKOH LSRG MGNT MOEX MSNG MTLR MTLRP MTSS NLMK OGKB PHOR RASP RNFT RTKM SGZH SMLT SNGS TRMK UPRO | А-7 либо окончательные условия старта |
| 4 | GMKN VTBR TRNFP PLZL | Первичные лоты до сплитов |
| 6 | FESH ROSN SBER SIBN SNGSP SVAV | Ранняя публикация до первого членства |
| 7 | ASTR EUTR POSI SVCB UGLD WUSH YDEX | Окончательные параметры IPO |
| 4 | HEAD RAGR X5 T | Первые спецификации с подтверждённой публикацией |
| 4 | RUAL OZON VKCO ENPG | Проверить прежние выпуски и смену ISIN |
| 8 | AGRO FIVE MAIL POLY QIWI RSTI TCSG YNDX | Условия прежних кодов до выбытия |

Дополнительно в Top-50 остаются AMEZ BLNG FIXP IVAT LNTA LNZL LSNG OZPH POGR SOFL TGKA UWGN. У AMEZ отмена опубликована после первого членства. Выпавшие коды сохраняем в исторической выборке.

Предварительные уведомления для сверки с окончательными решениями — [ASTR](https://www.moex.com/n64562), [EUTR](https://www.moex.com/n65107), [POSI](https://www.moex.com/n38914), [SVCB](https://www.moex.com/n65794), [UGLD](https://www.moex.com/n65320), [WUSH](https://www.moex.com/n53365), [YDEX](https://www.moex.com/n69475), [IVAT](https://www.moex.com/n69785), [OZPH](https://www.moex.com/n73907).

## Итог schema v2 (2026-12-19)

Каталог расширен до 98 Top-50 кодов и 112 событий. Разбивка якорей: 45 direct_publication, 7 moex_lot_before, 49 moex_dra_2025, 11 stationary_volume_gcd. Офлайн-аудит даёт 82/82 Top-40 и 98/98 Top-50, `remainders=0`, `unexplained_monthly_minute_gcd={}`. Tier 1 содержит прямые публикации, включая девять IPO. Tier 2 содержит только первую запись SECID и разделён на `moex_lot_before`, `moex_dra_2025` и `stationary_volume_gcd`. OZPH имеет DRA lot 10. Месячный НОД минут равен 10 до и после 2025-10, кроме 2025-10-27, где локальные 59 утренних баров имеют единичные объёмы. Это окно покрывается `configs/dev_minute_units.json` и не является сменой лота.
