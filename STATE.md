---
date: 2026-12-10
date_kind: created
updated: 2026-12-30
---

# Состояние ML Geek v2

[H-052–H-055](docs/research/h052-h055-rates-basis-funding-eve-protocol.md#результаты) — `rb-20261230-dev`, 4/4 `diagnostic_fail`, без допуска.

[Облигации, БПИФ, ставки, ZCYC и вечные фьючерсы Dev](docs/research/dev-bonds-zcyc-etfs-funding.md)

[RVI и GLDRUB_TOM](docs/research/rvi-gldrub-dev-data.md)

[H-048–H-051](docs/research/h048-h051-intraday-hi2-futoi-protocol.md#результаты) — `ih-20261230-dev`, H-048 `diagnostic_pass`, остальные `diagnostic_fail`. Без допуска.

[H-045–H-047](docs/research/h045-h047-vol-gold-protocol.md#результаты) — Stage 1, `vg-20261230-dev`, 3/3 `diagnostic_fail`, без допуска.

[Итоги H-027–H-044](docs/research/governance-history.md#h-027h-044)

[AlgoPack EQ за Dev](docs/research/algopack-eq-dev-collector.md) — обе витрины собраны, 36 498/36 498 активных пар PIT по точному коду. Время публикации не подтверждено.
[Снимки MOEX ISS и AlgoPack через AlpineProxy](docs/research/moex-forward-logger.md)
[Снимки MOEX и справочники T-Invest](docs/research/forward-data-vacuum-v2.md)
[ЦБ РФ, CNYRUB, FUTOI и HI2](docs/research/cbr-and-dev-hi2-futoi-cny.md)

## Текущая цель

Закрыть пробелы данных и исполнения до новых экономических повторов. Lockbox 2026 закрыт до шага 3.2. [Хроника волн и задач 1–9](docs/research/governance-history.md).

## Данные

- Дневные акции Dev 2021–2025 приняты с ограничениями. RUSFAR до сессии доступен в 99,60% случаев. [Приёмка](docs/research/h005-coverage-followup.md).
- FORTS заморожен. На 12 декабря 0/397 полных исторических спецификаций. IMOEXF сверён на 544 датах, карточки ISS на 216 кодах. Нужны датированные ГО, шаг и его стоимость. [Сверка](docs/research/h005-coverage-followup.md#повторная-сверка-forts).
- Шаг 1.2 акционная часть Dev закрыта: 82/82 Top-40 и 98/98 Top-50, schema v2 с четырьмя типами доказательств. Выборочная сверка минут с T-Invest закрыта. [Покрытие](docs/research/step12-acceptance-followup.md).
- В Dev исправлен масштаб T, исключено перекрытие с TCSG. Переход TCSG → T подтверждён. [Стартовые лоты](docs/research/dev-equity-lot-coverage.md) подтверждены для 82/82 и 98/98 кодов Top-40 и Top-50. Сплиты и 289 выплат подключены. [Аудит](docs/research/dev-corporate-actions-audit.md).

## Исследования и исполнение

- [H-023–H-026](docs/research/stage1-h023-h026-prereg.md#результаты) — 4 из 4 `failed_adr005`. У H-026 годовой критерий выполнен в 2 из 4 лет.
- Stage 1 без допуска. H-005 на паузе. Учитывать исправление клиппинга и [повторы](docs/research/stage1-first-five-results.md) по [ADR-005](docs/adr/ADR-005.md).
- [H-019](docs/research/h019-controlled-rerun.md) — контролируемый повтор завершён, `inconclusive`. Все парные 95% интервалы включают ноль.
- [H-021](docs/research/h021-reproducibility.md) остаётся диагностикой с закреплённым входом. [H-022](experiments/hypotheses/H-022.md) предзарегистрирована на forward 2027, 0 попыток.
- [Движок](docs/research/step22-backtest-engine.md) учитывает пустые бары, часы тикеров, L2-стресс и CPCV/PBO. [Учёт](docs/research/step25-portfolio-accounting.md) разделяет право и выплату, кэш 0%, LQDT, долг НДФЛ и маржин-колл.
- Live L2. Сессия 16.12.2026 исключена из профиля из-за отставания часов и потерь связи. 18.12 через Alpine прошли Probe, Warmup и история SBER. [Порог A](docs/research/governance-history.md#порог-a) закрыт 30.12.2026 (3/3). Порог B — 7/10–20 сессий L2, 6 с успешным PostMarket, нужен живой L2 денежного фонда. Paper заблокирован. [Preflight](docs/research/step21-live-execution.md#preflight).

## Приёмка

[Инженерный аудит](docs/roles/engineering-critic.md) перед коммитом. [Проверки веток](README.md#проверки-веток) сверяют документацию от общего предка. Для вершины PR база берётся из события, при push в `fix/**`, `feat/**`, `chore/**` — `origin/main`. Pre-commit вне `main` требует локальную ветку `main`. Режим detached HEAD блокирует запуск. На `main` push и хук работают без `--diff-base`. [Правила реестра](docs/adr/ADR-004.md).

<!-- registry:start -->
## Реестр экспериментов

Прогонов: 22. `N_trials=65`.
<!-- registry:end -->
