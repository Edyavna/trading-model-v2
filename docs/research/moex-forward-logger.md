---
date: 2026-12-20
date_kind: created
updated: 2026-12-20
---

# Снимки MOEX ISS и AlgoPack

Windows-раннер берёт необязательный `MOEX_HTTPS_PROXY` из процесса, при отсутствии — из `%LOCALAPPDATA%\ml-geek\live_env.json`.
В отчёте `transport_mode` равен `explicit_proxy` для CONNECT и `direct` при пустом значении.

По будням МСК pre_open в 08:45, post_main в 18:55, post_evening в 23:55.
Названия обозначают время опроса. Праздники не фильтруются, пропущенная задача
может стартовать позже. Нужен вход пользователя в Windows и checkout со сборщиком.
Установка из корня проекта через `powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/windows/install_moex_forward_tasks.ps1`.
Только `\MLGeekForward\`, отдельные окружение build/moex-venv, блокировка и логи
logs/moex_forward. Задачи `\MLGeek\L2` не используются. ISS вызывается
с проверкой TLS и российским корнем. Для оповещения о сбое runner читает
необязательные TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID из локального live_env.json.

Ручной сбор семи ответов в `data/live_moex/` выполняет
`uv run --locked python -m trading_model.live.collect_moex_forward --slot smoke`.
Это последние позиции FUTOI, спецификации и рынок RFUD, индексы, TQBR,
TQTF, CETS и индикативные курсы. Вечером или с --include-intraday добавляются
дневные ленты MX, IMOEXF, Si, USDRUBF, CR, CNYRUBF, BR, GD, NG, SR, GZ и LK.
Пустые таблицы допустимы. --date задаёт каталог и дату лент, остальные запросы
всё равно возвращают текущий снимок.

Внутри даты МСК и слота каждый запуск получает каталог по UTC с микросекундами.
В нём лежат исходные ответы json.gz и meta.json с URL, HTTP Date, локальным
received_at_utc после чтения, SHA-256 распакованных байтов, размерами, числом
строк по таблицам и ошибками. Хеш проверяет содержимое, время не заверено.
Данные доступны только с момента получения. Полноту сессии и свежесть это
не гарантирует. highlights содержит позиции MX, число контрактов и доступные
котировки (null при отсутствии значения, ключ отсутствует без строки).
health_status-<slot>.json сохраняет последний успех при частичном сбое.
Код 1 означает ошибку. Торговых решений нет.

## Доступ к FUTOI

В Windows выполните `powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/windows/save_moex_algopack_token.ps1`
и введите ключ в скрытом приглашении. Export-Clixml сохраняет PSCredential с DPAPI
в `%LOCALAPPDATA%\ml-geek\MoexAlgoPackToken.xml`. Для чтения нужны тот же пользователь и компьютер.
Запуск `powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/windows/run_moex_forward.ps1 -Slot smoke`
использует непустую MOEX_ALGOPACK_TOKEN процесса или читает XML, затем восстанавливает переменную.
Прямой Python-запуск читает только переменную, отбрасывая пробелы по краям.

С ключом последние позиции и ленты FUTOI идут на https://apim.moex.com/iss/
с Bearer без перенаправлений. В meta.json futoi_source равен algopack_apim.
Остальные шесть запросов остаются публичными. Без ключа все запросы публичные
(iss_public), возможна задержка. При отказе APIM публичного повтора нет.
Колонка ERROR_MESSAGE означает MoexApiError даже при HTTP 200.
В highlights.MX поле lag_calendar_days равно разности session_date_msk и tradedate
в календарных днях, при неизвестной дате равно null. Это не число торговых сессий.
