---
date: 2026-12-30
date_kind: created
updated: 2026-12-30
---

# Расширение ежедневных снимков MOEX и T-Invest

База b8a4e4f1d30c048c5fe676ec31cd35208051ef08. 30.12.2026 около 16:47–16:49 МСК,
N_trials=0. Временная Python-проба в памяти через ForwardClient и TInvest с Futures.
Сырые ответы пробы не сохранялись. Время сервера и время доступности снимка различаются.
Ни один срез не доказывает историческую доступность или возможность исполнения.

## ISS

Размер тела в байтах после HTTP-декодирования. SYSTIME — максимум поля 30.12, без конверсии.
Для досок числа относятся к securities/marketdata, ключ SECID. Параметры iss.meta=off,
iss.only=securities,marketdata. Пути см. [сборщик](../../src/trading_model/live/collect_moex_forward.py).

|Набор|HTTP|Байт|Строки, поля|SYSTIME|
|---|---|---|---|---|
|ROPT|200|21980501|40038/40038 BOARDID, PREVSETTLEPRICE, BID, OFFER|16:46:43|
|TQOB|200|70456|63/63 PREVWAPRICE, YIELDATPREVWAPRICE, BIDDEPTH|16:46:46|
|TQCB|200|3133484|3034/3034 те же|16:46:50|
|indices_all|200|477888|961/961 CURRENTVALUE, LASTVALUE|16:46:52|
|RFUD|200|299202|516/516 см. ниже|16:46:48|
|engines/stock/zcyc.json|200|6760|maxdates 1, params 1 (B1–B3), securities 26, yearyields 11 (PERIOD, VALUE), три .dates по 1|TRADEDATE/TRADETIME|
|statistics/engines/stock/markets/bonds/zcyc|404|14673|нет|—|
|sitenews|200|13691|50 ID, TAG, TITLE, PUBLISHED_AT, MODIFIED_AT, cursor 1 из 65555 записей|—|
|events|200|186|0 ID, TAG, TITLE, FROM, MODIFIED_AT, cursor 1|—|
|indicativerates|200|3309|securities 11 RATE, CLEARING, .list 20, .dates 1|TRADEDATE/TRADETIME|
|statistics/engines/futures/markets/forts/funding|404|14673|нет|—|
|statistics/engines/stock/markets/index/rusfar|200|1963|analytics 7 NUMTRADES, AVGTRADESVOL, MINTRADEPRICE, .columns 10, .dates 1|TRADEDATE|

indices_all содержит RUSFAR, RUSFARCNY, RUSFAR3M, RUCBTRNS, RVI, IMOEX, MCFTR, RGBI.
RUONIA и RUGBTR не найдены под этими точными кодами. Повторная сверка marketdata в 16:56:04
(HTTP 200, 478114 байт, 961/961) подтвердила [RGBITR](https://www.moex.com/ru/index/RGBITR).
Добавлены отдельные RUSFAR analytics
для статистики сделок и ZCYC. Отдельная лента фандинга не подтверждена.
RFUD отдаёт PREVOPENPOSITION, INITIALMARGIN, MINSTEP, STEPPRICE, LASTTRADEDATE
(2100-01-01 у шести вечных), OPENPOSITION и две ставки. SWAPRATE_CURR получен
вторым запросом marketdata (HTTP 200, 149000 байт, 516 строк, 16:48:32).

|SECID|SWAPRATE|SWAPRATE_CURR|OPENPOSITION|INITIALMARGIN|MINSTEP/STEPPRICE|
|---|---|---|---|---|---|
|IMOEXF|0.98807|0.98759|1946360|2188.88|0.5/5|
|USDRUBF|0|0|880324|12389.77|0.01/10|
|CNYRUBF|-0.00002|0|16032640|1001.6|0.001/1|
|GLDRUBF|2.92756|2.92655|1791706|965.63|0.1/0.1|
|SBERF|0.16009|0.16022|217390|4699.47|0.01/1|
|GAZPF|0.04253|0.04246|603868|1555.91|0.01/1|

## FUTOI и APIM

futoi_all_latest HTTP 200. ISS 18000 байт, futoi 143 + dates 1, SYSTIME 15.12 23:50:12.
APIM 17701 байт, 141 + 1, 30.12 16:45:07. Без cursor. start=143/141 вернул тот же
размер и число строк. Оба дали 72 кода, признаков обрезки по 100 нет. Полнота групп
не гарантирована (141 < 144). Полный перечень с исходным регистром:

AF AK AL AU BM BR BT CC CE CNYRUBF CR DX ED EH
EURRUBF Eu FF GAZPF GD GK GL GLDRUBF GZ HS HY IB IMOEXF KC
LK MC ME MG MM MN MT MX MY NA NG NM NR NV
OJ ON PD PT PX RB RI RL RM RN SBERF SE SF SN
SO SP SR SS SV Si TN TT UC USDRUBF VB VI VK W4
X5 YD

Добавки к исходным 12. Позиции = сумма POS_LONG, участники по сторонам =
суммы POS_LONG_NUM и POS_SHORT_NUM без дедупликации. Это показатели интереса,
не оборот. Все 12 отдельных APIM from=till=2026-12-30 дали HTTP 200, по 232 строки
futoi и одну dates, SYSTIME 16:45:07.

|Код|Long|Участники L/S|Байт|
|---|---|---|---|
|GLDRUBF|895946|6970/1591|30598|
|SBERF|108686|1900/543|29322|
|GAZPF|301830|2883/595|29670|
|MM|129108|4667/3815|28743|
|RB|683182|1389/1883|29438|
|SV|485725|7723/1231|29322|
|Eu|738959|1058/425|28702|
|EURRUBF|58268|834/287|29670|
|NR|2611776|6013/695|29466|
|GL|1109207|1925/930|29356|
|CC|493629|3212/1764|29074|
|BT|927914|2502/847|29322|

Вне лимита 24 остались, например, SS 993790, IB 844702, GK 764472, VB 373884,
YD 318470, TN 135679, RN 23703. OZ, NK, GM, PL не найдены. У MM сумма
POS_SHORT по модулю 129104 отличается от long на 4, данные не корректировались.

APIM date=2026-12-30, latest=1, iss.meta=off. Токен принят. В каждом ответе data,
data.cursor и data.dates (последние две по одной строке), INDEX=0, PAGESIZE=1000.

|Продукт|HTTP|Байт|data/TOTAL|SYSTIME|Проверка start → строк/байт|
|---|---|---|---|---|---|
|eq/tradestats|200|42405|227/227|16:45:10|227 → 0/540|
|eq/obstats|200|43956|251/251|16:45:14|251 → 0/514|
|eq/hi2|200|312|0/0|нет|1 → 0/312|
|fo/tradestats|200|26461|108/108|16:45:12|108 → 0/604|

HI2 без latest тоже пуст. За 29.12 latest=1 дал HTTP 200, 1288 байт, 11 строк,
18:47:11. Время публикации сегодня не установлено. Общие поля SECID, TRADEDATE,
TRADETIME. EQ/FO tradestats содержат PR_OPEN, VOL, VAL, FO также ASSET_CODE,
obstats — SPREAD_BBO, LEVELS_B, HI2 — METRIC, VALUE.

## T-Invest

BASE/ALL: Shares 1901/8184, Etfs 277/2305, Currencies 14/29, Futures 605/3293.
В Futures BASE у всех есть uid, ticker, basicAsset, classCode, lot, обе даты,
четыре флага, оба поля ГО, шаг, стоимость шага, dlong/dshort. ALL имеет те же поля
с исключениями: шаг у 1799, стоимость у 745, дисконты у 610. klong/kshort отсутствуют
в обеих выборках. Наличие поля не гарантирует ненулевое значение.

Выборка BASE, SPBFUT, lot=1, API/buy/sell/short=1111. Шаг/стоимость шага и
initialMarginOnBuy/Sell в исходных единицах API. Даты — UTC-префиксы expirationDate
и lastTradeDate. Квартальные H/M/U/Z по ближайшей экспирации, NGZ6 исключён
из-за lastTradeDate 29.12.

|Тикер|UID|Шаг/цена шага|ГО B/S|dlong/dshort|Экспирация/торги|
|---|---|---|---|---|---|
|IMOEXF|5bcff194-f10d-4314-b9ee-56b7fdb344fd|0.5/5|2186.49/2188.88|0.1282/0.3133|2099-12-31/2099-12-31|
|USDRUBF|48706c30-0bd7-42ad-a936-150287cd9de4|0.01/10|12369.47/12389.77|0.1/0.1|2099-12-31/2099-12-31|
|CNYRUBF|c300543d-aa18-4249-b110-615409dde036|0.001/1|998.89/1001.6|0.1/0.1076|2099-12-31/2099-12-31|
|GLDRUBF|b347fe28-0d2a-45bf-b3bd-cda8a6ac64e6|0.1/0.1|961.97/965.63|0.137/0.13|2099-12-31/2099-12-31|
|SBERF|9e9c5921-43ac-47a8-b537-ccf32ebc6da3|0.01/1|4694.33/4699.47|0.1212/0.1181|2099-12-31/2099-12-31|
|GAZPF|82b34e5c-30c3-4be2-ba9d-5ba3b37ca99b|0.01/1|1554.21/1555.91|0.1529/0.1491|2099-12-31/2099-12-31|
|MXH7|13e09a7a-13f8-422c-878a-8d2e7b68b2d4|25/25|25760.28/26609.47|0.1198/0.11|2027-03-19/2027-03-18|
|MMH7|6b2805fd-9619-451f-821f-a27f8aaba3d2|0.05/0.5|2576.49/2661.43|0.1298/0.1101|2027-03-19/2027-03-18|
|SiH7|76d6a73e-c555-4de6-a66d-be99d96ed449|1/1|12946.7/13174.43|0.1/0.1|2027-03-19/2027-03-18|
|CRH7|10444a10-c6e0-47b7-ba71-a61673f1ac17|0.001/1|1198.76/1240.18|0.1/0.1|2027-03-19/2027-03-18|
|GDH7|e81e6b67-b41e-4ae5-9803-fa9857676113|0.1/8.2081|23437.92/23830.34|0.13/0.13|2027-03-22/2027-03-19|
|BRH7|97e06205-2cb6-42ff-ac42-35868954a742|0.01/8.2081|16415.21/16944.76|0.33/0.33|2027-03-02/2027-03-01|
|NGH7|294bc2cf-60f2-42a8-b345-2632a69e7603|0.001/8.2081|5976.71/6239.31|0.33/0.4674|2027-03-30/2027-03-29|

Etfs ALL. Только EQMX и SBMX на TQBR из этих строк присутствовали в BASE.

|Тикер|Борд|UID|lot|API/B/S/Short|dlong|
|---|---|---|---|---|---|
|TMOS|TQBR|8a6af80e-1db8-4264-944d-d70e4b715341|1|0001|0.1616|
|TMOS|PTTF|94a4cb4e-a409-46eb-8ae2-5cabeb4f2fdb|1|0001|0.1616|
|SBMX|TQBR|f4f153b0-a730-44e7-b1f5-9c5229536df7|1|1110|-|
|EQMX|TQTF|edf66981-8206-408a-886b-c0421dbfb29e|1|0000|-|
|EQMX|PTTF|17a8b9db-1275-49e3-ab91-0c6913cc0432|1|0000|-|
|SBMX|PTTF|4e99a067-76da-4dae-af39-88ba268ca089|1|0000|-|
|SBMX|TQTF|0e2b0050-d21a-408d-bae3-1e1a353d5308|1|0000|-|
|EQMX|PTEQ|6eaeba90-22c6-4b56-ad31-d14a11a612d3|1|0010|-|
|TMOS|PTEQ|e648a857-732c-4e65-a533-9de907dc7967|1|0011|0.1616|
|TMOS|TQTF|9654c2dd-6993-427e-80fa-04e80a1cf4da|1|0001|0.1616|
|EQMX|TQBR|1c9d472c-975c-4212-8fb9-fb30639dc01f|1|1110|-|
|SBMX|PTEQ|fed7f730-875e-4f2c-aaef-027592086d4a|1|0010|-|

## Эксплуатация

[Штатный запуск](../../scripts/windows/run_moex_forward.ps1) передаёт --extended во всех
слотах. Старый CLI без флага сохраняет 7/19 запросов. Добавляются семь ISS-наборов,
включая TQCB, пустой events и только первую страницу новостей. В post_evening или с
--include-intraday при --extended собираются 24 кода. ROPT около 22 МБ до сжатия.
Фактическое время расширенного слота не замерялось.

В post_main (18:55) и post_evening при --extended либо явно с --include-algopack
четыре снимка APIM при наличии ключа. Каждая страница имеет файл, SHA-256 исходных
байт и received_at_utc. Для объединения читать pages по порядку, верхний file
указывает на первую страницу. Контроль INDEX, TOTAL, схемы и прогресса. Неверный SYSTIME даёт InvalidSystime без остановки ISS.
В health и meta status/errors_count относятся к основному сбору, algopack_status
(disabled, missing_token, empty, ok, error) и algopack_errors отдельно.
При 401/403 на FUTOI latest в расширенном режиме — публичный ISS, futoi_apim_denied
и лаг MX. Для обновления ключа использовать [штатный скрипт](../../scripts/windows/save_moex_algopack_token.ps1).

[Отдельный сборщик](../../src/trading_model/live/collect_tinvest_reference.py):
`python -m trading_model.live.collect_tinvest_reference [--date YYYY-MM-DD] [--output-dir PATH]`.
Четыре ALL плюс TradingSchedules MOEX. Дата задаёт календарь и раздел, справочники
текущие. ALL нужен для TMOS и LQDT TQBR. Сохраняются также LQDT SPBRU и GLDRUB_TOM.
Только внутри `data/live_tinvest_ref/`, день МСК / UTC-метка / json.gz и meta.json,
health_status.json в корне вывода. SHA-256 до gzip. Атомарная замена файлов.
Частичный сбой сохраняет успешные ответы, status=error и exit 1, успех 0.
[Скрипт](../../scripts/windows/run_tinvest_reference.ps1) с -Install регистрирует
`\MLGeekForward\TInvestRef` по будням 09:10 МСК, без флага запускает сбор.
Установка отложена до аудита и мержа. [Проверки](../../tests/test_forward_data_vacuum.py).
