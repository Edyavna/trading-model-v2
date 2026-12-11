---
date: 2026-12-04
date_kind: created
kind: experiment
---

# Lead–lag после задержки исполнения

**Область** · [[research/areas/06 Исполнение и перенос результатов]]

**Источник вывода и условий** · [[результаты-тестов#Lead–lag после задержки исполнения|Раздел журнала]]

## Вопрос и наблюдение

На архивных данных за июнь–ноябрь 2026 при каждой задержке 0 / 1 / 5 минут критерий net и просадки выполнен в 2 из 3 блоков на исходной корзине и в 0 из 3 на новой. На новой в первом блоке штатный lead–lag дал более высокий net и худшую просадку. Ни один сигнал не пересёкся по времени со снимками стакана. Для проверки исполнения нужны заранее зафиксированные решения и синхронные котировки.

## Происхождение

- [[research/experiments/R060 Запаздывающая реакция между акциями|R060]] — контроль или процедура, указанные в протоколе.

## Продолжения

Решение по применению и необходимые данные указаны выше. Открытые вопросы собраны в [[гипотезы]].

## Материалы

- [[lead-lag-fresh-execution-protocol|Протокол]]
- [run_lead_lag_fresh_execution.py](../../run_lead_lag_fresh_execution.py)
- [lead-lag-fresh-execution-coverage.csv](../../data/lead-lag-fresh-execution-coverage.csv)
- [lead-lag-fresh-execution-trades.csv](../../data/lead-lag-fresh-execution-trades.csv)
- [lead-lag-fresh-execution.json](../../data/lead-lag-fresh-execution.json)
