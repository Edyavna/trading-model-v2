---
date: 2026-12-21
date_kind: created
updated: 2026-12-21
---

# H-037–H-040. Короткий горизонт акций и позиции Si

Предрегистрация Stage 1. По одной попытке на гипотезу, без оптимизации. Использовано 0. [Модуль](../../experiments/h037_h040_short_horizon_futoi.py) и [синтетические проверки](../../tests/test_h037_h040_short_horizon_futoi.py).

## Данные

Только Dev. Упорядоченные даты IMOEX из indices_daily за 2022-03-28…2025-12-30 включительно. Сдвиги в сессиях IMOEX. Сигнал на t с 2022-06-01 по 2025-12-30, выход не позже 2025-12-30. Направление +1. Пропуски не заполняем. Точные secid, TCSG и T раздельно. Для отношений цен нужны положительные конечные закрытия на обоих концах. В выборку входят только конечные тройки s, c, y.

До чтения Parquet verify(root) сверяет SHA-256 по data/manifest.json. Все шесть входов обязательны. Для первых трёх дополнительно проверяем PINS из [H-033–H-036](../../experiments/h033_h036_macro_algopack.py).

| Витрина data/processed | SHA-256 при регистрации |
|---|---|
| stocks_daily_adjusted | 5c247577036a3bcc666618a1f3727071e058d1cd617e14e32564c59de45a93d1 |
| algopack_tradestats_daily | e55959dcf6f5bde6cab4c00b328892c247761998f2667d6999adc6138e93cd2d |
| algopack_obstats_daily | 581dafa94d58af15e0dbb98c5d54f9881cac2da3c9dd74e2cf2330cda63ae9ce |
| indices_daily | 3b830dafff79a10a7d0f6108bf116cc7459d84622b606deb080f3cc04ff62c6b |
| universe_pit | ec35ad648645dd251f748ff927ddd7f46e0a6f499d3fa770548e4806a79d3651 |
| futoi_daily | c77497f6940758a6a3cb536921d37665075ed7050beaf545c07c0fa972072478 |

## Акции, H = 2

Последний снимок universe_pit с effective_date ≤ t, liquidity_rank от 1 до 20. Состав на t определяет бумаги для всего окна. P — поле close в stocks_daily_adjusted. Цель y = P[t+3]/P[t+1] − 1. Обозначим m = P[t]/P[t−3] − 1.

- [H-037](../../experiments/hypotheses/H-037.md). s = среднее ln(main_avg_b/main_avg_s) из tradestats за t−2, t−1, t. Оба аргумента положительны и конечны каждый день. c = m.
- [H-038](../../experiments/hypotheses/H-038.md). s = −main_imbalance из tradestats на t, c = −m. Проверяем реверсал потока относительно ценового реверсала.
- [H-039](../../experiments/hypotheses/H-039.md). s = main_imbalance_val_mean из obstats только на t, c = m.

В каждой гипотезе отдельно требуем ≥ 10 валидных бумаг и np.ptp > 0 для каждого из s, c, y. На дату считаем Spearman(s,y), Spearman(c,y) и Q5−Q1 = mean(y при s ≥ P80) − mean(y при s ≤ P20). При P80 ≤ P20 пропускаем только спред. Общие оценки — равновесные средние по датам. spread_dates считает даты с определённым спредом. В бутстрап входят все даты IC. Повторы без спреда исключаются из его ДИ.

Вне решения повторяем расчёт на same_day_systime. На t у всех валидных бумаг даты main_max_systime[:10] совпадает с tradedate соответствующей витрины. Для H-037 отдельно same_day_systime_window требует совпадения у тех же бумаг на всех трёх датах. Совпадение дат не доказывает доступность к моменту решения.

## [H-040](../../experiments/hypotheses/H-040.md). Временной ряд, H = 10

Из futoi_daily берём ticker Si по trade_session_date. Используем snapshot и zscore из [H-028](../../experiments/h028_h030_futoi_commodities.py). На последней tradedate нужны ровно YUR и FIZ с одним tradetime до 00:00:00 следующей сессии IMOEX. Доля q = YUR.pos / (YUR.pos_long + FIZ.pos_long), знаменатель строго положителен. Все 20 значений q за t−19…t конечны. s = (q[t] − mean(q)) / std(q), ddof=1, std > 0.

Для индекса X определим R(X,a,b) = close_X[b]/close_X[a] − 1. Относительная доходность D(a,b) = 0,5 × (R(MOEXOG,a,b) + R(MOEXMM,a,b)) − R(MOEXFN,a,b). Цель y = D(t+1,t+11), контроль c = D(t−20,t).

Общая metrics считает Spearman(s,y), Spearman(c,y) и Q5−Q1 по всему ряду с теми же включительными границами квантилей. При бутстрапе ранги и границы фиксированы. Вне решения certified_2025 требует t−19 ≥ 2025-01-01 и непустой systime обеих групп до 00:00:00 следующей сессии на каждом из 20 дней.

## Неопределённость и решение

Для основной выборки и диагностических срезов считаем число дат и наблюдений, Rank IC, Control Rank IC, ΔIC = IC − Control IC, спред и 95% ДИ IC и спреда. Круговой бутстрап целых дат, 10 000 повторов, seed=37, квантили 2,5% и 97,5%. Блок 5 дат для акций, 10 для Si. При числе дат меньше блока обе границы null. Отдельно приводим оценки основной выборки без ДИ по году сигнала за 2022–2025.

diagnostic_pass требует одновременно IC ≥ 0,05, нижнюю границу ДИ IC > 0, положительный IC минимум в 3 из 4 лет и IC > Control IC. Иначе diagnostic_fail. Диагностические срезы на решение не влияют. Допуск по [ADR-005](../adr/ADR-005.md) не устанавливается.

Для всех действуют uncertified_publication_timing, gross_only, no_trading_permission. Для акций дополнительно partial_adjustment. Издержки и исполнение не моделируются. При H = 2 последующая оценка экономической жизнеспособности потребует Q5−Q1 заметно выше ориентировочных издержек полного оборота (~15–25 б.п.). Этот ориентир не меняет пороги Stage 1. Торгового допуска нет.

Только после отдельного разрешения — `uv run --locked --extra dev python -m experiments.h037_h040_short_horizon_futoi <run_id>`. Формат sh-YYYYMMDD-<tag>. Новый artifacts/runs/<run_id>/report.json содержит четыре evaluated=true. Повторная запись запрещена.
