"""Параметры модулей BREAKOUT. Значения = протестированные (DECISIONS 23.10–25.10)."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

# Абсолютный путь (аудит v11): запуск из другой папки не должен открыть новую пустую базу.
DB_PATH = str(Path(__file__).resolve().parent.parent / "journal_breakout.db")
# JSON-состояния модулей — в папке бота, а не в текущей папке процесса (аудит Qwen 25.11: при другой WorkingDirectory
# модуль начал бы с нуля). Тесты подменяют папку переменной окружения BREAKOUT_STATE_DIR (не трогают состояния сервера).
STATE_DIR_ENV = "BREAKOUT_STATE_DIR"


def state_path(name: str) -> str:
    return str(Path(os.environ.get(STATE_DIR_ENV) or Path(__file__).resolve().parent.parent) / name)
CRYPTO_FEE_PCT = 0.001   # тейкер аккаунта, USDT-перпы (data_probe 24.10)
STOCK_FEE_PCT = 0.00028  # тейкер аккаунта, токенизированные акции
SLIP_PCT = 0.0005        # проскальзывание на сторону
MAX_NOTIONAL = 0.30      # объём позиции не больше 30% баланса модуля (раунд 5)
FUNDING_LOOKBACK_MS = 3 * 86_400_000
EMA_FAST = 50
EMA_SLOW = 200
ATR_LEN = 20
MOM_BARS = 20            # приоритет при нехватке слотов — доходность за 20 баров
STOCK_TICKER_MAP_FILE = "stock_ticker_map.json"
# Telegram (владелец 9.11): кружок открытой позиции — направление (слово LONG/SHORT не пишется); итог выхода — ✅ / ❌
SIDE_MARK: dict[str, str] = {"LONG": "🟢", "SHORT": "🔴"}
# Метки сделок крипты (DRY-пакет 3.11, телеметрия — на модель не влияют): сжатие раунда 36 хотя бы в один из 10 дней до
# дня входа (ATR14 ≤ 5.12% цены и ранг ATR за 180 дней ≤ 0.124), состояние монеты и BTC накануне входа (39б).
SQUEEZE_ATR_PCT, SQUEEZE_ATR_RANK, SQUEEZE_LOOKBACK_DAYS = 0.0512, 0.124, 10

# REAL (решения владельца 26.10): плечо 5 (маржа на пике ≈ 43% капитала); лот меньше минимума биржи — до минимума,
# если риск ≤ 1.5× целевого; автостоп счёта от максимума: −30% — входы выкл., −35% — закрыть всё (вариант B, 25.11);
# сверка биржи и журнала между циклами модулей.
REAL_LEVERAGE = 5                  # потолок плеча; плечо ноги — real.leg_leverage (152, владелец 17.11)
REAL_LIQ_PAD = 0.01                # запас до ликвидации сверх стопа: плечо = min(5, ⌊1 / (стоп / цена + 1%)⌋), не ниже 1
REAL_ROUND_UP_MAX = 1.5
REAL_KILL_DRAWDOWN = 0.30          # владелец 10.11 (аудит v9): автостоп от МАКСИМУМА счёта; ввод и вывод денег не в счёт
                                   # (индекс доходности, переводы — из журнала единого счёта); история набора REAL: maxDD
                                   # 19.4%, со стрессом стопов 22.2% (раунд 84d)
# Вариант B (владелец 25.11): на REAL_KILL_DRAWDOWN — входы REAL выключены, открытые ноги держат свои стопы на бирже,
# тревога со списком и командой «закрыть все»; на REAL_KILL_HARD (или по команде владельца) — закрыть всё.
REAL_KILL_HARD = 0.35
SPOT_CAP_USD = 500.0               # S2 (141, владелец 17.11): деньги под спот-ноги, не меньше; сверх лимита — перп
SPOT_CAP_SHARE = 0.40              # 171 (25.11), в коде с 459: лимит спота = max($500, 40% капитала) — при $3000 это $1200
REAL_SYNC_MINUTES = 5
# Правило «сломалось»: средний R модели по последним 30 сделкам с закрытой REAL-ногой ниже порога модуля
# (ModuleConfig.breakdown_r) и / или CUSUM по R сделок (ModuleConfig.breakdown_cusum = (k, h): S = max(0, S + k − R),
# тревога при S > h) → REAL модуля выключается. Пороги — раунды 162 / 162b (25.11): блочный бутстрэп сделок, ложная
# тревога в рабочем режиме ≤ 5% за 200 сделок, выбор — что быстрее ловит угасание (средний R = 0). Прежние пороги
# «нижний 1% истории» давали ложную тревогу C41r 38%, 4H 16% за 200 сделок.
BREAKDOWN_TRADES = 30
# Потолок суммарного риска открытых REAL-ног до стопов (новые входы сверх — пропуск): аудит v9 (10.11) — 12% (выше
# максимума истории набора REAL 10.8%, раунд 80c); 25.11 — 8%, как heat счёта J (раунды 140 / 144: риск урезается до
# остатка; в REAL — пропуск).
# 26.12 (460): K+ зарабатывает в обвалах, а потолок 8% / 10% снимал ей докупки у самого дна: доход K+ +$71 в год вместо +$144, просадка $214 вместо $124.
REAL_OPEN_RISK_MAX = 0.20               # потолок риска счёта: вход модулей и докупки K+ (было 8%, для сильных модулей и докупок 10%)
REAL_KP_START_MAX = 0.12                # новая сессия K+ стартует, пока риск счёта вместе с ней не больше этого (было 8%)
REAL_G2_MAX = 0.08                      # старт сеток A7 и K (выключены): допуск G2, как был
# Потолок номинала счёта (аудит v13, ChatGPT 25.11): все позиции перпа на бирже + спот-ноги + новая ≤ доли капитала.
# 160: номинал J к NAV — медиана 0.47, 95% 0.81, максимум 1.05 → 1.5 в истории не срабатывает, но не даёт набрать
# номинал при узких стопах (риск до стопов мал, номинал велик).
REAL_GROSS_MAX = 1.5
# Повтор REAL-входа, не исполненного в своём цикле (сбой API): только пока сделка модели свежая — до 1/4 бара, ≤ 6 ч.
REAL_ENTRY_RETRY_MAX_MS = 6 * 3_600_000

# Акции: тикеры Yahoo, отличающиеся от карты бота, и инструменты вне модулей на дневках Yahoo
# (сырьё и валюты — не акции; pre-IPO и азиатские биржи — V1 на них не проверялся, их ведёт BREAKOUT_STOCK_YOUNG
# на свечах Bybit как наблюдение; азиатские бумаги — раунд 25).
YAHOO_OVERRIDES: dict[str, str] = {"CSTOCK": "C", "NUSTOCK": "NU", "STXX": "STX"}   # STXX — Seagate (владелец 25.11)
MACRO_TOKENS: frozenset[str] = frozenset({"XAU", "XAG", "CL", "BZ", "EURUSD", "GBPUSD", "USDJPY"})
# Крипто-токены в списке акций старого бота: цена AEON на Bybit в ~160 раз ниже акции 8267.T в долларах (раунд 25, шаг 0)
CRYPTO_IN_STOCK_LIST: frozenset[str] = frozenset({"AEON"})
# Плечевые токены акций, которых нет в списке акций старого бота: без этой строки бот считал их монетами (найдено 26.12, раунд 454)
LEVERAGED_TOKENS: frozenset[str] = frozenset({"SKUU", "SKDD", "CSOPSKHYNIX2L", "CSOPSAMSUNG2L"})
STOCK_EXCLUDED: frozenset[str] = MACRO_TOKENS | CRYPTO_IN_STOCK_LIST | LEVERAGED_TOKENS | frozenset({
    "ANTHROPIC", "MINIMAX", "MOONSHOT", "POLYMARKET", "CXMT", "ZHIPU", "SHEIN", "OURA", "GRVT",
    "SAMSUNG", "SKHYNIX", "HYUNDAI", "LGELECTRONICS", "TENCENT", "XIAOMI", "LENOVO", "POPMART",
    "SMIC", "YOFC", "LAOPU", "BYD",
})
PRICE_MATCH_TOLERANCE = 0.2      # Yahoo и Bybit расходятся больше чем на 20% → другой инструмент
# Фонды среди токенов акций (452): в «самых торгуемых акциях» им места нет. Список — на случай, если Yahoo не сказал вид бумаги.
STOCK_FUNDS: frozenset[str] = frozenset(
    "AMDL ANDD ANUU ARKK ARTYSTOCK BITO BMNU BWET CIBR CONL DAMD DRAM EIDO EWJ EWT EWY EWZ EWZS GDX IBIT IGV INTW IVV IWM KORU KRE KSTR MAGS "
    "MSFU MSTU MUU MVLL NCLD NVD NVDL QQQ RAM SMH SNDQ SNXX SOXL SOXS SOXX SPCH SPXL SPY SQQQ SSPC STRC TBT TMF TQQQ TSLL TZA URNM UVXY XBI "
    "XLE XLF XLI XLK XLP XLU XLV YINN ZCSH".split())

# Одна ставка в разной обёртке (02.11.2026, scripts/same_exposure_check.py — принято): ETF с плечом на бумагу или
# индекс → базовый актив, второй ETF на индекс → базовый ETF, ETF на биткоин → BTC. Модуль с same_exposure держит
# одну позицию на актив и в очереди сигналов ставит обёртки после обычных бумаг; REAL — одна позиция на актив на счёт.
# Та же карта в исследовании счёта — scripts/combined_portfolio.SAME_EXPOSURE (менять вместе).
SAME_EXPOSURE: dict[str, str] = {
    "INTW": "INTC", "NVDL": "NVDA", "TSLL": "TSLA", "MSTU": "MSTR", "MSFU": "MSFT", "CONL": "COIN", "MUU": "MU",
    "BMNU": "BMNR", "MVLL": "MRVL", "SNXX": "SNDK",
    "TQQQ": "QQQ", "SPXL": "SPY", "SOXL": "SOXX", "SMH": "SOXX", "KORU": "EWY",
    "IBIT": "BTC", "BITO": "BTC",
}

# Азиатские бумаги (раунд 25, 27.10): токен Bybit → (тикер Yahoo, индекс своего рынка). Токен = 1 акция в долларах:
# дневки биржи (местная валюта) пересчитываются в цену токена множителем ≈ 1 / курс (шаг 0: KRW ≈ 1410, HKD ≈ 7.8).
ASIA_STOCKS: dict[str, tuple[str, str]] = {
    "SAMSUNG": ("005930.KS", "^KS11"), "SKHYNIX": ("000660.KS", "^KS11"), "HYUNDAI": ("005380.KS", "^KS11"),
    "LGELECTRONICS": ("066570.KS", "^KS11"), "TENCENT": ("0700.HK", "^HSI"), "XIAOMI": ("1810.HK", "^HSI"),
    "LENOVO": ("0992.HK", "^HSI"), "POPMART": ("9992.HK", "^HSI"), "SMIC": ("0981.HK", "^HSI"),
    "BYD": ("1211.HK", "^HSI"), "YOFC": ("6869.HK", "^HSI"), "LAOPU": ("6181.HK", "^HSI"),
}
ASIA_UNITS_PER_USD: dict[str, float] = {"KS": 1400.0, "HK": 7.8}   # проверка множителя, допуск PRICE_MATCH_TOLERANCE

# Безубыток с издержками (307 / 307b, владелец 10.12 и 22.12): стоп после +2R — вход + доля цены; для сигналов с BE_LOCK_FROM
BE_LOCK_CRYPTO, BE_LOCK_STOCK = 0.005, 0.00156
BE_LOCK: dict[str, float] = {
    **dict.fromkeys(("BREAKOUT_CRYPTO", "BREAKOUT_CRYPTO_4H"), BE_LOCK_CRYPTO),
    **dict.fromkeys(("BREAKOUT_STOCK", "BREAKOUT_STOCK_NEUTRAL", "BREAKOUT_STOCK_55", "BREAKOUT_STOCK_YOUNG",
                     "BREAKOUT_STOCK_ASIA"), BE_LOCK_STOCK),
}
BE_LOCK_FROM = 1_797_984_000_000          # 2026-12-23 00:00 UTC

CRYPTO_MAJORS: tuple[str, ...] = (
    "BTC", "ETH", "XRP", "ADA", "SOL", "DOGE", "AVAX", "LINK", "DOT",
    "LTC", "BCH", "UNI", "ATOM", "TRX", "ETC", "XLM", "XMR",
)


@dataclass(frozen=True)
class ModuleConfig:
    name: str
    asset: str                       # "crypto" | "stock"
    interval: str                    # "D" | "240"
    directions: tuple[str, ...]      # разрешённые стороны
    entry_n: int                     # канал входа, баров
    exit_n: int                      # канал выхода (трейлинг), баров
    atr_mult: float                  # начальный стоп в ATR
    be_at_r: float | None            # перенос в безубыток после +X R (None — без безубытка)
    market_symbol: str               # инструмент режима рынка ("" у region="asia": индекс бумаги из ASIA_STOCKS)
    fee_pct: float = CRYPTO_FEE_PCT
    funding_filter: float | None = None   # не входить в лонг, если средний фандинг за 3 дня выше (за 8 ч)
    real_candidate: bool = True       # False — модуль только для наблюдения в DRY
    # REAL-вариант модуля (DRY ведёт все сигналы, REAL-нога — только прошедшие исследование; решения владельца 10.11):
    real_max_positions: int | None = None   # не больше стольких открытых REAL-ног модуля (63c: C41r 20; 51a: LAG_DEEP-F 10)
    real_rise90_max: float | None = None    # REAL только при rise90 ≤ X (REBOUND_LONG → C41r, раунд 41 D2)
    real_btc_drop30_min: float | None = None  # REAL только при btc_drop30 > X (LAG_DEEP → F «формальный откат», 48g)
    real_btc_from_max365_min: float | None = None  # REAL только при BTC ≥ X от максимума 365 дней (4H → P48)
    # Фильтры rise90 и btc_from_max365 — только для лонгов (шорты модуля 4H идут в REAL без них)
    real_short_btc_e200_min: float | None = None  # REAL-шорт только при BTC ≥ X ATR14 от EMA200 (341 / 343)
    real_bull_days_min: int | None = None  # REAL-шорт, только если после последнего дня BULL у BTC прошло больше X дней (411)
    entry_at_signal: bool = False     # акции: вход сразу по цене Bybit, не ждать открытия биржи (раунд 12D)
    long_regimes: tuple[str, ...] = ("BULL",)    # режимы рынка, в которых разрешены лонги
    short_regimes: tuple[str, ...] = ("BEAR",)   # ... и шорты
    own_trend: str | None = None      # фильтр по собственному режиму инструмента: "BULL" | "BEAR" | None
    strategy: str = "breakout"        # "breakout" — пробой канала; "dip" — покупка провала (выход по времени);
                                      # "rebound_short" — шорт слома отскока альта (раунд 40 B);
                                      # "rebound_long" — лонг выхода альта из BEAR при BTC BULL (раунд 41 C41);
                                      # "young_short" — шорт выхода альта из BEAR в молодом BTC BEAR (раунд 47b Y5);
                                      # "laggard_long" — лонг альта в BEAR при BTC ОТКАТ глубокий (раунд 48b);
                                      # "ema_trap_long" — лонг-ловушка T* по пучку EMA (раунды 105–109);
                                      # "squeeze_short" — шорт пробоя из сжатия у EMA200 (раунд 113);
                                      # "listing_short" — шорт после листинга на Binance / OKX / Upbit (раунд 150e);
                                      # "unlock_short" — шорт перед разлоком токенов ≥ 3% (раунд 151d);
                                      # "bounce_short" — шорт отскока альта к EMA50 / EMA200 при BTC ОТСКОК (раунд 320)
                                      # "cross_short" — шорт после креста EMA9 / EMA26 вниз с подтверждением (335c)
                                      # "retest_short_200" / "retest_short_100" — шорт на ретесте EMA200 / EMA100 снизу (338f)
                                      # "deep_short" — шорт на закрытии ниже минимума entry_n баров, BTC глубоко внизу (423)
                                      # "cross_ema9" — шорт на возврате к EMA9 после дневного креста EMA9/26 вниз (433)
                                      # "cross_4h" — дневной крест EMA9/26 вниз, шорт на возврате к EMA26 четырёх часов (434)
                                      # "rsi2" — лонг акции после резкого отката: RSI за 2 дня ниже 5, выход выше 60 (452)
                                      # "strong" — лонг монеты по силе: RSI за 2 дня выше 95, ниже своей EMA200; выход ниже 50 (453)
    hold_bars: int | None = None      # dip: выход по close через столько баров, считая бар входа
    daily_cap: int | None = None      # не больше стольких новых входов за цикл (приоритет — сила сигнала)
    candle_source: str = "yahoo"      # акции: "yahoo" — дневки биржи; "bybit" — дневки токена Bybit (раз в сутки)
    market_filter: bool = True        # False — режим рынка не ограничивает входы
    region: str = "us"                # акции: "us" — карта бота, дневки NYSE; "asia" — ASIA_STOCKS, режим по своему индексу
    dip_above_ema200: bool = False    # dip: только провалы выше EMA200 (бумага в своём росте, раунд 27b)
    same_exposure: bool = False       # одна позиция на базовый актив (SAME_EXPOSURE), обёртки — в конце очереди
    risk_pct: float = 0.006
    real_risk_pct: float = 0.0015     # REAL: 0.15% (163, владелец 25.11: DSR 0.685 → только минимальный риск первые 2–3 мес.;
                                      # повышение — по живым результатам). Было 0.3% (DECISIONS 29.10)
    real_long_risk_pct: float | None = None   # REAL: риск лонга, если он не такой, как real_risk_pct (26.12)
    real_yields: tuple[str, str] | None = None   # REAL: (монета, модуль) — монету не брать, пока этот модуль включён в REAL (447)
    real_trigger: str = "LastPrice"   # цена срабатывания стопа на бирже; акции — по замеру ночных проколов
    breakdown_r: float | None = None  # REAL: порог правила «сломалось» (средний R последних BREAKDOWN_TRADES сделок)
    breakdown_trades: int | None = None   # REAL: сколько последних сделок смотрит «сломалось», если не BREAKDOWN_TRADES (472)
    breakdown_cusum: tuple[float, float] | None = None   # REAL: CUSUM «сломалось» (k, h), 162b
    real_spot: bool = False           # REAL: лонги — на споте, если есть пара и лимит (S2, 141; breakout/spot_leg.py)
    real_take: bool = False           # REAL: цель модели (engine.RETEST_TP) стоит на бирже, а не ждёт закрытия свечи (25.12)
    max_positions: int = 10
    start_balance: float = 10_000.0  # виртуальный баланс DRY
    universe: str = "majors"          # крипта: "majors" — CRYPTO_MAJORS; "cap100" — альты топ-100 по капитализации (без BTC);
                                      # "listings" — перпы Bybit монет, вчера залистованных на Binance / OKX / Upbit;
                                      # "unlocks" — перпы Bybit монет с разлоком ≥ 3% через 8 дней после вчера;
                                      # "turn20" — USDT-перпы Bybit топ-20 по медиане оборота 30 дней до дня сигнала;
                                      # на 4H место и оборот — по дням (день режима свечи, engine.regime_day)
                                      # "turn100" — первая сотня перпов Bybit по медиане оборота 30 дней (без акций и BTC)
                                      # "turn1m" — все перпы Bybit с медианой оборота 30 дней от $1 млн (без акций)
                                      # "btc" — один BTC (447)
                                      # акции: "stock10" — десять самых торгуемых акций США без фондов, медиана оборота 60 дней (452)
                                      # "strong20" — первые 20 перпов Bybit по медиане оборота 30 дней с историей от 90 дней (453)
    regime_kind: str = "e50_200"      # режим рынка: "e50_200" — BULL/NEUTRAL/BEAR; "state4" — BULL/ОТКАТ/ОТСКОК/BEAR (39б);
                                      # "btc_state" — state4 с делением ОТКАТА на мелкий / глубокий (по EMA200);
                                      # "deep" — BTC ниже EMA200 и дальше 30% от максимума закрытий 365 дней или нет (423)
                                      # "tide" — ПРИЛИВ: выше EMA50 дня не меньше половины монет топ-100, до падения ниже 40%; иначе ОТЛИВ (425)
                                      # "btc_month" — BTC ЛЕТИТ: за 30 дней вырос больше чем на 15%; иначе BTC НЕ ЛЕТИТ (446)
    max_hold_bars: int | None = None  # пробой и шорт отскока: выход по close через столько баров, считая бар входа
    trail: bool = True                # False — без трейлинга по каналу exit_n (входы с фиксированным выходом)
    max_regime_days: int | None = None  # young_short: режим рынка держится не дольше стольких дней подряд
    stop_pct: float | None = None     # стоп в доле от цены входа (listing_short: 0.10), иначе atr_mult × ATR / уровень сигнала

    @property
    def bar_ms(self) -> int:
        return 86_400_000 if self.interval == "D" else 14_400_000


MODULES: dict[str, ModuleConfig] = {
    "BREAKOUT_STOCK": ModuleConfig(
        "BREAKOUT_STOCK", "stock", "D", ("LONG",), 20, 10, 2.0, 2.0, "QQQ", fee_pct=STOCK_FEE_PCT,
        entry_at_signal=True, breakdown_r=-0.79, same_exposure=True,   # 162b: −0.91 → −0.79
        max_positions=30, real_max_positions=30,  # DRY = REAL, 30 мест при 0.15% (владелец 14.12, 319); владелец 16.11 (127): STOCK в REAL — 20 позиций × 0.15% (аудит Qwen 25.11: не было)
        real_trigger="MarkPrice"),   # владелец 10.11: стоп токена по маркировочной цене (следует за акцией, как бэктест
                                     # на ценах Yahoo), а не по ночному проколу тонкого стакана токена
    # QQQ в NEUTRAL, но сама акция в BULL (EMA50 > EMA200, close > EMA50): раунд 11 — не прошёл по счёту
    # (1.46 < 1.48, dev хуже базы) — только наблюдение по решению владельца 25.10
    "BREAKOUT_STOCK_NEUTRAL": ModuleConfig(
        "BREAKOUT_STOCK_NEUTRAL", "stock", "D", ("LONG",), 20, 10, 2.0, 2.0, "QQQ", fee_pct=STOCK_FEE_PCT,
        entry_at_signal=True, long_regimes=("NEUTRAL",), own_trend="BULL", real_candidate=False),
    # D1 крипта: с фандингом Sharpe 0.65 < 0.8 (раунд 7) — только наблюдение
    "BREAKOUT_CRYPTO": ModuleConfig(
        "BREAKOUT_CRYPTO", "crypto", "D", ("LONG", "SHORT"), 20, 10, 2.0, 2.0, "BTC", real_candidate=False),
    # 4H-бары с D1-горизонтом, вход по рынку, фильтр лонгов по фандингу 0.03%/8ч (раунды 7–8: Sharpe 0.97)
    "BREAKOUT_CRYPTO_4H": ModuleConfig(
        "BREAKOUT_CRYPTO_4H", "crypto", "240", ("LONG", "SHORT"), 120, 60, 5.0, 2.0, "BTC",
        funding_filter=0.0003, breakdown_r=-0.76, real_spot=True,       # 162b: −0.67 → −0.76
        real_rise90_max=0.393, real_btc_from_max365_min=-0.261,    # REAL-лонги — только C49 = R1 и P48 (решение 10.11)
        real_short_btc_e200_min=-8.0,    # 22.12 (владелец, 343): BTC глубже −8 ATR под EMA200 — REAL не шортит
        real_long_risk_pct=0.003,        # 26.12 (405, владелец): в росте BTC лонгам двойной риск; шорты — 0.15%
        real_max_positions=9,            # 26.12 (459): на деньгах до 9 сделок сразу (BTC отдан золотому кресту) — просадка набора $240 вместо $379
        real_yields=("BTC", "BREAKOUT_GOLD_BTC"),   # 447: на монету одна позиция, и у золотого креста BTC зарабатывает больше
        max_positions=20),   # 10.12 (владелец, раунд 309e): потолок DRY (и REAL) 10 → 20 = без потолка (17 монет);
                             # счёт REAL 0.15%: +12.1 → +16.2% в год, просадка 6.9 → 6.3%
    # Акции, канал 55/20 («черепахи» S2), раунд 23: отдельно n=2588, +0.64R, p 0.005, Sharpe 1.30; на счёте вместо 20/10 —
    # Sharpe 1.57 / dev 1.43, но DD 26% (> 24%); 20/10 + 55/20 по 0.3% — 1.47 / 1.30, DD 22%. Найдено после просмотра →
    # только наблюдение (решение 26.10).
    "BREAKOUT_STOCK_55": ModuleConfig(
        "BREAKOUT_STOCK_55", "stock", "D", ("LONG",), 55, 20, 2.0, 2.0, "QQQ", fee_pct=STOCK_FEE_PCT,
        entry_at_signal=True, real_candidate=False),
    # Токены акций без пригодной истории на бирже (pre-IPO, не США, свежие IPO, тикер Yahoo — другой инструмент):
    # свечи Bybit D1 (7 дней в неделю), пробой 20/10, стоп 2 ATR, BE +2R, без фильтра рынка — правила на таких
    # инструментах не проверялись → только наблюдение (решение владельца 26.10).
    "BREAKOUT_STOCK_YOUNG": ModuleConfig(
        "BREAKOUT_STOCK_YOUNG", "stock", "D", ("LONG",), 20, 10, 2.0, 2.0, "QQQ", fee_pct=STOCK_FEE_PCT,
        real_candidate=False, candle_source="bybit", market_filter=False),
    # Покупка провала при QQQ NEUTRAL (раунды 11/13: +0.136R, p 0.005, обе половины > 0; счёт 1.40 < 1.48 — не прошёл):
    # close ниже минимума 20 баров и ниже EMA50, стоп 2 ATR, выход через 10 баров (FIX10), ≤ 3 новых в день,
    # самые глубокие ((минимум 20 − close) / ATR). Только наблюдение (решение владельца 26.10). exit_n/be_at_r не используются.
    "BREAKOUT_STOCK_DIP": ModuleConfig(
        "BREAKOUT_STOCK_DIP", "stock", "D", ("LONG",), 20, 10, 2.0, 0.0, "QQQ", fee_pct=STOCK_FEE_PCT,
        entry_at_signal=True, long_regimes=("NEUTRAL",), real_candidate=False, strategy="dip", hold_bars=10,
        daily_cap=3),
    # DIP только выше EMA200 (раунд 27b, 27.10): по правилу раунда не принят (провалы ниже EMA200 не хуже во второй
    # половине), но DIP с фильтром лучше в обеих половинах: +0.194R против +0.137R (H1 +0.27/+0.17, H2 +0.15/+0.11),
    # сделок 655 против 1071. Найдено после просмотра, разница ≈ 1 стандартная ошибка → наблюдение рядом с DIP.
    "BREAKOUT_STOCK_DIP_UP": ModuleConfig(
        "BREAKOUT_STOCK_DIP_UP", "stock", "D", ("LONG",), 20, 10, 2.0, 0.0, "QQQ", fee_pct=STOCK_FEE_PCT,
        entry_at_signal=True, long_regimes=("NEUTRAL",), real_candidate=False, strategy="dip", hold_bars=10,
        daily_cap=3, dip_above_ema200=True),
    # Азиатские бумаги (Корея, Гонконг), раунд 25 (27.10): режим по своему индексу — n=245, +0.62R, p 0.03, обе половины
    # > 0; счёт 1.58 / dev 1.24, DD 23% (критерий раунда — не хуже базы). Прибыль в основном 2025–26, H1 без топ-5 < 0 →
    # только наблюдение. Запуск по будням после закрытия Гонконга.
    "BREAKOUT_STOCK_ASIA": ModuleConfig(
        "BREAKOUT_STOCK_ASIA", "stock", "D", ("LONG",), 20, 10, 2.0, 2.0, "", fee_pct=STOCK_FEE_PCT,
        entry_at_signal=True, real_candidate=False, region="asia"),
    # Шорт «слом отскока» (раунд 40 B, 3.11): +0.101R на 432 сделках, половины +0.062 / +0.146, без 5 лучших монет +0.063,
    # p 0.09 (у порога 0.05) — DRY-наблюдение по решению владельца. BTC D1 BEAR строго (EMA50 ≤ EMA200 и close ≤ EMA50),
    # альт топ-100 с EMA50 ≤ EMA200 и ОТСКОКОМ в последние 20 дней закрылся ниже EMA20 после закрытия выше → продажа по
    # открытию следующего дня; стоп — максимум 21 дня + 0.5 ATR14; трейлинг по максимуму 10 дней; ≤ 60 дней после входа.
    # Все сигналы (одна позиция на монету) — оценка в R, как в исследовании; в журнале — место в топе.
    "BREAKOUT_REBOUND_SHORT": ModuleConfig(
        "BREAKOUT_REBOUND_SHORT", "crypto", "D", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="rebound_short", universe="cap100", regime_kind="state4", max_hold_bars=61, max_positions=100),
    # Лонг выхода альта из BEAR при BTC BULL (раунд 41, 4.11): C41base +0.30R (908 сделок, обе половины > 0); на счёте вся
    # вселенная хуже базы (те же монеты, что у 4H), на 17 мажорах 4H — +0.09 Sharpe (у порога, зачтено владельцем 4.11);
    # walk-forward D2: rise90 ≤ 28% (C41r) — +1.49 / +1.53R, счёт +0.06 (у порога), на мажорах +0.12. DRY-наблюдение: все
    # сигналы топ-100 с метками места и rise90 — варианты «мажоры 4H», «C41r», «C41r на мажорах» оцениваются по меткам.
    "BREAKOUT_REBOUND_LONG": ModuleConfig(
        "BREAKOUT_REBOUND_LONG", "crypto", "D", ("LONG",), 20, 10, 0.0, None, "BTC",
        strategy="rebound_long", universe="cap100", regime_kind="state4", max_hold_bars=61, max_positions=100,
        real_max_positions=20, real_rise90_max=0.2808, breakdown_r=-0.59, real_risk_pct=0.0015,
        real_spot=True),   # 162b: −0.34 → −0.59
        # 84a: «сломалось» −0.34 (1% среднего 30 сделок подряд, тем же методом, что −0.91 / −0.67); 84b: прибыль C41r —
        # 2 эпизода из 29 (95% суммы) → риск 0.15% до живых эпизодов (владелец 10.11), потолок 20 = риск 10 × 0.3%
    # Шорт A в молодом BEAR (раунд 47b Y5, 4.11): +0.164R, p 0.07 (у порога) — DRY-наблюдение по решению владельца 4.11.
    # BTC D1 BEAR (EMA50 ≤ EMA200, close ≤ EMA50) не дольше 9 дней подряд на день сигнала; альт топ-100 вчера BEAR, сегодня
    # ОТСКОК → продажа по открытию следующего дня; стоп 2 ATR14 (простое среднее TR) от входа; без трейлинга и безубытка;
    # выход по close 5-го дня после дня входа (6 баров, считая бар входа).
    "BREAKOUT_YOUNG_SHORT": ModuleConfig(
        "BREAKOUT_YOUNG_SHORT", "crypto", "D", ("SHORT",), 20, 10, 2.0, None, "BTC", real_candidate=False,
        strategy="young_short", universe="cap100", regime_kind="btc_state", max_hold_bars=6, max_positions=100,
        trail=False, max_regime_days=9),
    # Y-4H-30 (раунд 56 / 56b, 9.11): тот же шорт Y5 на свечах 4H — 739 сделок, +0.360R (+0.128 / +0.605), p 0.001;
    # счёт не прошёл целиком (без лимита: 2021–2023 1.04 < 1.10, DD 26%; ≤ 10 на эпизод BEAR: 1.49 при 1.50, DD 25%) —
    # DRY-наблюдение по решению владельца 9.11 («у порога»). BTC D1 BEAR не дольше 9 дней подряд по день накануне свечи
    # сигнала; альт топ-100 накануне (место и оборот — по дневкам); на 4H свеча назад BEAR, сейчас ОТСКОК (EMA50/200 4H) →
    # продажа по open следующей свечи; стоп 2 ATR14 4H (простое среднее TR) от входа; выход по close 30-й свечи после
    # свечи входа (31 бар, считая бар входа). Все сигналы — оценка «≤ 10 на эпизод» и «без лимита» в сверке по порядку входа.
    "BREAKOUT_YOUNG_SHORT_4H": ModuleConfig(
        "BREAKOUT_YOUNG_SHORT_4H", "crypto", "240", ("SHORT",), 20, 10, 2.0, None, "BTC", real_candidate=True,
        strategy="young_short", universe="cap100", regime_kind="btc_state", max_hold_bars=61, max_positions=100,
        trail=False, max_regime_days=9, real_risk_pct=0.00075, real_max_positions=30,   # 10.12 (309e): 20 → 30; 26.12: риск вполовину
        real_bull_days_min=60,    # 25.12 (владелец, 411): первые 60 дней после BULL у BTC REAL не шортит
        breakdown_r=-0.8, breakdown_trades=60),   # 219 (01.12): кандидат REAL по решению владельца; «сломалось» 472 (27.12): прежние −0.59 за 30
    # сделок считались при 10 местах; при 30 местах 30 сделок — одна-две волны рынка, ложная тревога 2 из 3 за 200 сделок (теперь 1 из 20)
    # 07.12 (владелец, раунд 265): потолок REAL 10 → 20 одновременных — история 2021–2026: +118R / худший эпизод −20.6R
    # при 10, +213R / −33.4R при 20 (риск 0.15% → ≈ −5% счёта за худший эпизод); общие потолки счёта не меняются
    # Отстающие в глубоком откате (раунд 48b, 4.11): 663 сделки, +0.351R (+0.815 / +0.122), без 5 лучших +0.274R, p 0.005,
    # все группы мест > 0 в обеих половинах — прошло → DRY-наблюдение. Первый день сочетания «BTC ОТКАТ глубокий (EMA50 >
    # EMA200, close < EMA200) × альт топ-100 в BEAR» → покупка по открытию следующего дня; аварийный стоп 2 ATR14 от входа;
    # без трейлинга; выход по close 30-го дня после дня сигнала (30 баров, считая бар входа).
    "BREAKOUT_LAG_DEEP": ModuleConfig(
        "BREAKOUT_LAG_DEEP", "crypto", "D", ("LONG",), 20, 10, 2.0, None, "BTC",
        strategy="laggard_long", universe="cap100", regime_kind="btc_state", long_regimes=("ОТКАТ глубокий",),
        max_hold_bars=30, max_positions=100, trail=False, real_max_positions=10, real_btc_drop30_min=-2.0,
        # CUSUM — по сделкам REAL-варианта F (фильтр btc_drop30): 160 сделок +1.875R (48g), k = половина среднего F;
        # +0.351R выше — весь DRY-модуль без фильтра F, в REAL не идёт (аудит Qwen 25.11 спутал)
        breakdown_cusum=(0.937, 34.26), real_risk_pct=0.0015, real_spot=True),   # 162b: правило-30 −0.21 → CUSUM; 84a / 84b: 5 эпизодов, 3 лучших = 99% суммы → риск 0.15% (10.11)
    # Лонг-ловушка T* (раунды 105–109, 11.11): лонг после провалившегося пробития пучка EMA вниз, без устойчиво плохих
    # корзин разбора 106. 52 сделки 2021–2026, +2.9R, в плюсе каждый год с 2023; на счёте B не улучшает (дублирует
    # набор, корр. +0.81) и найдено после просмотра данных → DRY-тень по решению владельца 11.11. Правила — engine.py.
    "BREAKOUT_TRAP_LONG": ModuleConfig(
        "BREAKOUT_TRAP_LONG", "crypto", "D", ("LONG",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="ema_trap_long", universe="cap100", market_filter=False, max_hold_bars=200, max_positions=100,
        trail=False),
    # Шорт пробоя из сжатия у EMA200 (раунд 113, 12.11): правило найдено после просмотра обоих окон (108, 112) →
    # DRY-тень. 468 сделок 2021–2026: +0.48 / +0.34R по окнам (с обрезкой +5R +0.41 / +0.31), в плюсе 52%; счёт B +
    # правило (0.15%) — Sharpe 1.48 → 1.56, DD 16.2 → 14.3%. Правила — engine.squeeze_short_stop.
    "BREAKOUT_SQUEEZE_SHORT": ModuleConfig(
        "BREAKOUT_SQUEEZE_SHORT", "crypto", "D", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="squeeze_short", universe="cap100", regime_kind="btc_state", long_regimes=(),
        short_regimes=("BULL", "ОТКАТ мелкий", "ОТСКОК", "BEAR"), max_hold_bars=200, max_positions=100, trail=False),
    # Шорт после листинга на крупной бирже (раунды 150 / 150c / 150e, 17.11; DRY по решению владельца 17.11): монета уже
    # торгуется на Bybit (≥ 15 дневок до дня L), вчера (день L) её залистовали на Binance / OKX / Upbit (breakout/listings.py:
    # новая база в списке рынков) → шорт по open дня L+1, стоп +10% от входа, выход по close 5-го бара (бар входа — первый);
    # повтор монеты за 10 дней — без сделки; ≤ 5 позиций. 150e: 2025–26 +0.47R (n 134, p 0.000), счёт J 1.85 → 2.08.
    # Метки биржи и роста дня L (pump_l) — для уточнения 150g; на модель не влияют.
    "BREAKOUT_LISTING_SHORT": ModuleConfig(
        "BREAKOUT_LISTING_SHORT", "crypto", "D", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="listing_short", universe="listings", market_filter=False, max_hold_bars=5, max_positions=5,
        trail=False, stop_pct=0.10),
    # Шорт перед разлоком (раунды 151 / 151b–d, 18.11; DRY по решению владельца 18.11 — «зачесть»): разлок ≥ 3%
    # максимального предложения (календарь DefiLlama → unlocks_calendar.json, scripts/unlock_calendar.py по cron) →
    # шорт по open дня U−7, стоп +10% от входа, выход по close дня U+1 (9-й бар, бар входа — первый); ≥ 40 дневок до
    # сигнала; повтор монеты за 20 дней — без сделки; ≤ 5 позиций. 151d: 2025–26 +0.41R (n 45+, p 0.013), 100% из 54
    # вариантов > 0 на проверке; счёт J + LISTING 2.08 → 2.18; 2026 −0.18R (затухание или шум) — смотреть в DRY.
    "BREAKOUT_UNLOCK_SHORT": ModuleConfig(
        "BREAKOUT_UNLOCK_SHORT", "crypto", "D", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="unlock_short", universe="unlocks", market_filter=False, max_hold_bars=9, max_positions=5,
        trail=False, stop_pct=0.10),
    # Шорт отскока альта к EMA50 / EMA200 (раунды 320 / 320b / 320c, DRY по решению владельца 15.12: «только Т, ставка
    # 0.15%»): BTC D1 накануне дня сигнала в ОТСКОКЕ (EMA50 ≤ EMA200, close > EMA50); альт — топ-20 USDT-перпов Bybit по
    # медиане оборота 30 дней до дня сигнала (без BTC и стейблов) в своём нисходящем тренде (EMA50 ≤ EMA200); high дня
    # ≥ EMA200 и close ниже (S200) или high ≥ EMA50 и close ниже (S50) → шорт по open следующего дня; стоп 2 ATR14
    # (простое среднее TR); безубыток после +2R; трейлинг по максимуму 10 дней; одна позиция на монету, ≤ 10 позиций.
    # 320c (T): +$110 / +$148 в год на $10 000 при 0.15% (2021–23 / 2024–10.2026), просадка $222. Бот проверяет стоп и в
    # день входа (исследование — со следующего дня), оценка разницы — раунд 320d.
    "BREAKOUT_BOUNCE_SHORT": ModuleConfig(
        "BREAKOUT_BOUNCE_SHORT", "crypto", "D", ("SHORT",), 20, 10, 2.0, 2.0, "BTC", real_candidate=False,
        strategy="bounce_short", universe="turn20", regime_kind="state4", market_filter=False, max_positions=10,
        risk_pct=0.0015),
    # Шорт после креста EMA9 / EMA26 вниз с подтверждением (раунды 335 / 335b / 335c S-E2-X1, DRY по решению владельца 16.12):
    # 2 289 сделок 2021–2026, +0.148R (до 2024 +0.214 / с 2024 +0.129, без 5 лучших +0.132), контроль — шорт той же монеты
    # в случайный день падения −0.052R, p 0.002; счёт Sharpe 1.74 → 1.84, maxDD 26 → 22%, отдельно +$340 в год на $10 000.
    # Тип графика «пила» (средние пересекались ≥ 2 раз за 60 дн.) — основной плюс; BTC «ОТКАТ глубокий» — минус (метка).
    "BREAKOUT_CROSS_SHORT": ModuleConfig(
        "BREAKOUT_CROSS_SHORT", "crypto", "D", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="cross_short", universe="cap100", regime_kind="btc_state", market_filter=False, max_hold_bars=180,
        max_positions=100, trail=False),
    # Шорт на ретесте снизу (раунды 338e / 338f, приняты 17.12; выбор правил — по сделкам до 2024, проверка — 2024–2026):
    # EMA50/200 — 686 сделок, +0.265R (с 2024 +0.259), случайный шорт после того же креста −0.280R, p 0.001; счёт Sharpe
    # 1.70 → 1.91, maxDD 28 → 25%. EMA50/100 — 1280 сделок, +0.314R (с 2024 +0.303), случайный −0.158R, p 0.001; Sharpe
    # 1.70 → 1.81. Режим BTC: без ОТСКОК и ОТКАТ глубокий. Правила — engine.retest_short_stop.
    "BREAKOUT_RETEST_SHORT_200": ModuleConfig(
        "BREAKOUT_RETEST_SHORT_200", "crypto", "D", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="retest_short_200", universe="cap100", regime_kind="btc_state", long_regimes=(),
        short_regimes=("BULL", "ОТКАТ мелкий", "BEAR"), max_hold_bars=120, max_positions=100, trail=False),
    "BREAKOUT_RETEST_SHORT_100": ModuleConfig(
        "BREAKOUT_RETEST_SHORT_100", "crypto", "D", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="retest_short_100", universe="cap100", regime_kind="btc_state", long_regimes=(),
        short_regimes=("BULL", "ОТКАТ мелкий", "BEAR"), max_hold_bars=120, max_positions=100, trail=False),
    # 338j (21.12): крест EMA26 под EMA50 → ретест EMA50 снизу, цель 3R. 2905 сделок, +0.347R (с 2024 +0.319), случайный
    # +0.096R, p 0.001; Sharpe 1.70 → 2.06. Сочетание с _200 — 2.09, maxDD 26%; _100 с 21.12 — DRY-тень (с _50 пересекается).
    "BREAKOUT_RETEST_SHORT_50": ModuleConfig(
        "BREAKOUT_RETEST_SHORT_50", "crypto", "D", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="retest_short_50", universe="cap100", regime_kind="btc_state", long_regimes=(),
        short_regimes=("BULL", "ОТКАТ мелкий", "BEAR"), max_hold_bars=120, max_positions=100, trail=False),
    # 338n (21.12): лонг акций на откате к EMA200 после креста EMA50 над EMA200, ≤ 30 дн. от креста; стоп EMA200 − 1 ATR,
    # цель 5R, 120 свечей, режим QQQ не фильтруется. 566 сделок, +0.388R (с 2024 +0.489), случайный −0.078R, p 0.001; счёт
    # при 0.3%: Sharpe 1.70 → 1.80, maxDD 28 → 28%. 338o / 338p / 338q — фильтры и управление не улучшили. Правила —
    # engine.retest_long_stop.
    "BREAKOUT_STOCK_RETEST_LONG_200": ModuleConfig(
        "BREAKOUT_STOCK_RETEST_LONG_200", "stock", "D", ("LONG",), 20, 10, 0.0, None, "QQQ", fee_pct=STOCK_FEE_PCT,
        real_candidate=False, strategy="retest_long_200", market_filter=False, same_exposure=True, max_hold_bars=120,
        max_positions=30, trail=False, risk_pct=0.003),
    # Шорт на пробое вниз, пока BTC глубоко внизу (раунды 419 / 423, 25.12.2026). 2018–2026, 9 таких периодов: по кругу +$324
    # за год такого рынка при риске $4.3 на сделку и просадке $300, в плюсе 7 из 9, t по неделям +1.7; не взят один порог —
    # случайный шорт в те же недели почти не хуже (p 0.148), поэтому только DRY. Монета из первой сотни Bybit по медиане
    # оборота 30 дней (≥ 90 дневок, оборот ≥ $1 млн, ATR дня ≥ 2%) закрыла 4 ч ниже минимума 60 баров → шорт по open следующего
    # бара; стоп 2 ATR14 (простое среднее TR), трейлинг по максимуму 18 баров, срок 180 баров после бара входа; ≤ 10 позиций.
    "BREAKOUT_DEEP_SHORT_4H": ModuleConfig(
        "BREAKOUT_DEEP_SHORT_4H", "crypto", "240", ("SHORT",), 60, 18, 2.0, None, "BTC", real_candidate=True,
        strategy="deep_short", universe="turn100", regime_kind="deep", long_regimes=(), short_regimes=("ГЛУБОКО ВНИЗУ",),
        max_hold_bars=181, max_positions=10, risk_pct=0.0015,
        real_risk_pct=0.00075, real_max_positions=10, breakdown_r=-0.97),   # 436 (25.12, владелец): REAL вполовину — вместе с крестом
    # Шорт на возврате к EMA9 после дневного креста смерти (раунд 433, 25.12.2026; идея владельца — торговля от крестов). Форма
    # найдена на свечах 10.2020 … 10.2026. ИТОГ 433 (+$402 за год, просадка $184) НЕВЕРЕН: отливы короче 14 дней были выкинуты, а
    # при входе их длину не знать; с ними на архиве +$58 за год и просадка $451 (реестр, 25.12). Вместо него — BREAKOUT_CROSS_4H,
    # этот модуль держать выключенным. Крест EMA9 под EMA26 ≤ 10 дней назад и не отменён, high ≥ EMA9, close
    # ниже EMA9 и EMA26 — первый такой день → шорт по open следующего; стоп — старшая из средних + 0.25 ATR14 (EMA), не дальше
    # 2 ATR; выход — close дня выше EMA26; в плюсе около трети сделок.
    "BREAKOUT_CROSS_EMA9": ModuleConfig(
        "BREAKOUT_CROSS_EMA9", "crypto", "D", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=False,
        strategy="cross_ema9", universe="turn1m", regime_kind="tide", long_regimes=(), short_regimes=("ОТЛИВ",),
        max_hold_bars=180, max_positions=6, trail=False, risk_pct=0.0022),
    # Дневной крест смерти, вход на 4 часах (раунды 434 и 436, 25.12.2026; идея владельца — точнее вход на младшем таймфрейме).
    # Дневная EMA9 ушла под EMA26 не раньше 10 дней назад и не вернулась; первая свеча 4 ч, где high ≥ EMA26, close ниже EMA26 и
    # EMA9 ниже EMA26 (4 ч) → шорт по open следующей; стоп — старшая из дневных средних + 0.25 ATR14 дня (EMA), от 0.5% до 60%
    # цены; цель 3R; раньше — дневная EMA9 закрылась выше EMA26. 26.12 (446): вместо «только пока большинство монет топ-100 ниже
    # EMA50» — «пока BTC не вырос за 30 дней больше чем на 15%»: при таком росте шорт теряет и в отлив (−0.8R), а без него зарабатывает
    # и в прилив. 2018 … 12.2026, риск $6.5, 6 мест: +$243 в год вместо +$126, просадка $157 вместо $135, 29 периодов из 36.
    "BREAKOUT_CROSS_4H": ModuleConfig(
        "BREAKOUT_CROSS_4H", "crypto", "240", ("SHORT",), 20, 10, 0.0, None, "BTC", real_candidate=True,
        strategy="cross_4h", universe="turn1m", regime_kind="btc_month", long_regimes=(), short_regimes=("BTC НЕ ЛЕТИТ",),
        max_positions=6, trail=False, risk_pct=0.0022,
        real_risk_pct=0.0011, real_max_positions=6, real_take=True, breakdown_r=-0.99),   # 436 (25.12, владелец): REAL вполовину
    # Лонг BTC от дневного золотого креста до обратного (раунды 440 и 447, 26.12.2026; идея владельца — торговля от крестов). На закрытии
    # дня EMA9 вышла выше EMA26 → лонг по open следующего; стоп — младшая из средних − 0.25 ATR14 (EMA); выход — закрытие дня, где EMA9
    # не выше EMA26. Рынок не важен. 2018 … 12.2026: 54 сделки, +207R, в плюсе треть, до 7 минусов подряд; почти весь доход — 7 сделок.
    # Стоит после CROSS_4H: в день креста тот закрывает шорт BTC первым, и монета свободна.
    "BREAKOUT_GOLD_BTC": ModuleConfig(
        "BREAKOUT_GOLD_BTC", "crypto", "D", ("LONG",), 26, 10, 0.0, None, "BTC", real_candidate=True,
        strategy="gold_btc", universe="btc", market_filter=False, max_positions=1, trail=False, risk_pct=0.0022,
        real_spot=True,                  # 459: на споте — точный объём (у перпа шаг 0.001 BTC, $65 и больше) и без фандинга
        real_risk_pct=0.0011, real_max_positions=1, breakdown_r=-0.3),   # 26.12, владелец: REAL вполовину
    # Откуп отката на десяти самых торгуемых акциях США (раунд 452, 26.12.2026; владелец: «акции в росте — почему в лонг нет вариантов?»).
    # RSI за 2 дня на закрытии биржи ниже 5 → лонг сразу, в 21:40 UTC, по цене Bybit; выход — закрытие дня с RSI выше 60 или 10-й день;
    # стоп — 5 ATR14 (EMA по TR). Вид рынка не важен. 2017 … 12.2026: 69 сделок в год, в плюсе 68%, средняя +1% цены, все 10 лет в плюсе;
    # больше зарабатывает, когда акции падают. Сделки приходят пачкой в дни распродаж: мест 10, резать их нельзя (5 мест — доход −35%).
    "BREAKOUT_STOCK_TOP10": ModuleConfig(
        "BREAKOUT_STOCK_TOP10", "stock", "D", ("LONG",), 20, 10, 5.0, None, "QQQ", fee_pct=STOCK_FEE_PCT, real_candidate=True,
        strategy="rsi2", universe="stock10", market_filter=False, entry_at_signal=True, same_exposure=True, max_positions=10, trail=False,
        max_hold_bars=10, risk_pct=0.007, real_trigger="MarkPrice",
        real_risk_pct=0.0035, real_max_positions=10, breakdown_r=-0.13),   # 26.12: REAL вполовину
    # Лонг по силе, пока BTC глубоко внизу (раунды 453б и 456, 26.12.2026; владелец: «нужно найти вариант торговли для этого режима»).
    # Монета из первых 20 по обороту закрыла сутки с RSI за 2 дня выше 95 и ниже своей EMA200 → лонг по open следующих суток; выход —
    # закрытие с RSI ниже 50 или 10-й день; стоп 3 ATR14 (среднее). Внизу резкие отскоки всего рынка продолжаются 2–5 дней: шорты в это
    # время стоят на нуле, лонг зарабатывает. 2018 … 12.2026 (3.4 года такого рынка): ~100 сделок за год, в плюсе 37%, средняя +0.17R,
    # 8 периодов из 10 в плюсе; больше половины денег — выход из спада 2022–2023. В откате и в росте этот модуль не входит.
    "BREAKOUT_STRONG_LONG": ModuleConfig(
        "BREAKOUT_STRONG_LONG", "crypto", "D", ("LONG",), 20, 10, 3.0, None, "BTC", real_candidate=True,
        strategy="strong", universe="strong20", regime_kind="deep", long_regimes=("ГЛУБОКО ВНИЗУ",), short_regimes=(), max_positions=10,
        trail=False, max_hold_bars=10, risk_pct=0.007,
        real_risk_pct=0.0035, real_max_positions=10, breakdown_r=-0.27),   # 26.12: REAL вполовину
}
LISTINGS_STATE_FILE = "listings_state.json"
UNLOCKS_CALENDAR_FILE = "unlocks_calendar.json"


@dataclass(frozen=True)
class BasketConfig:
    """Недельная корзина «лонг / шорт» альтов (breakout/basket.py): DRY-наблюдение, без REAL."""
    name: str
    lookback: int = 28                 # сигнал — рост за столько дней
    edge: float = 0.10                 # доля монет с каждого края
    min_leg: int = 5                   # не меньше монет в ноге
    top_n: int = 100                   # вселенная — альты топ-N по капитализации
    gross: float = 0.25                # брутто корзины в доле виртуального баланса (147c: 25% NAV)
    vt_look: int = 28                  # VT: окно оценки волатильности (147e)
    vt_lo: float = 0.5
    vt_hi: float = 1.5
    regime: str = "BULL"               # пересборка только при этом режиме BTC в воскресенье
    cost: float = 0.00055 + 0.0005     # комиссия + проскальзывание на сторону оборота (147)
    start_balance: float = 10_000.0
    run_utc: tuple[int, int] = (0, 5)  # цикл — раз в сутки после закрытия UTC-дня
    real_candidate: bool = False

    @property
    def state_file(self) -> str:
        return state_path(f"basket_{self.name.lower()}.json")


# Корзина моментума альтов при BTC BULL с объёмом от волатильности (раунды 147b / 147c / 147e; владелец 19.11 «147e ок →
# DRY», 24.11 — устройство отдельным компонентом). 147c: Sharpe корзины 1.05, счёт J + 25% NAV 2.09; VT: 9 / 9 соседей.
BASKETS: dict[str, BasketConfig] = {"BREAKOUT_M28BULL": BasketConfig("BREAKOUT_M28BULL")}


@dataclass(frozen=True)
class StockXsecConfig:
    """Месячная корзина акций «сильные против слабых» (breakout/stock_xsec.py, раунд 173): DRY-наблюдение, без REAL."""
    name: str
    look: int = 126                    # моментум close[t−21] / close[t−126]
    skip: int = 21
    beta_days: int = 60
    vol_days: int = 28
    history: int = 250                 # торговых дней истории у бумаги на день сигнала
    quant: float = 0.10                # доля бумаг с каждого края
    min_leg: int = 5
    w_lo: float = 0.5                  # веса обратно волатильности: множитель к среднему 0.5…1.5
    w_hi: float = 1.5
    b_lo: float = 0.5                  # масштаб шорт-ноги β_лонг / β_шорт: 0.5…2
    b_hi: float = 2.0
    gross: float = 0.25                # брутто в доле виртуального баланса (173b: J + 25%)
    cost: float = 0.00109              # комиссия + половина спреда на сторону (замер 16.11)
    start_balance: float = 10_000.0
    run_utc: tuple[int, int] = (22, 30)   # раз в сутки после закрытия NYSE (21:00 UTC) и обновления Yahoo
    real_candidate: bool = False

    @property
    def state_file(self) -> str:
        return state_path(f"xsec_{self.name.lower()}.json")


# Вне корзины акций (как scripts/xsec_stock_173.py): обёртки с плечом и дубли экспозиции, обратные ETF, сам рынок.
XSEC_EXCLUDED: frozenset[str] = frozenset(SAME_EXPOSURE) | frozenset({
    "SOXS", "SQQQ", "SPXS", "TZA", "SDS", "PSQ", "SH", "SPXU", "QID", "TECS", "LABD", "FAZ", "YANG", "QQQ"})
# Раунд 173: шаг 1 прошёл (Sharpe 0.77, β +0.02, p 0.001), в счёт J — нет (Δ +0.05 [−0.11; +0.22]); владелец 26.11
# «173 давай бумажную торговлю» — DRY-наблюдение месяцами, в REAL не идёт.
STOCK_XSECS: dict[str, StockXsecConfig] = {"BREAKOUT_STOCK_XSEC": StockXsecConfig("BREAKOUT_STOCK_XSEC")}


@dataclass(frozen=True)
class ReboundConfig:
    """Лонг после выхода лонг-сетки вниз при пачке выходов (breakout/rebound.py): DRY-наблюдение, без REAL."""
    name: str
    top_n: int = 100                   # панель учителя — альты топ-N + CRYPTO_MAJORS
    stop_atr: float = 1.5              # стоп — столько ATR% сессии от входа (154n S 1.5)
    hold_days: int = 14                # срок (154u S)
    cluster_n: int = 10                # N10: событий на панели за 24 ч до входа включительно
    max_positions: int = 10
    risk_pct: float = 0.003
    nav_cap: float = 0.05              # позиция ≤ 5% баланса
    start_balance: float = 10_000.0
    run_after_min: int = 3             # цикл — раз в час, через 3 мин после закрытия часа
    depth_cuts: tuple[float, float] | None = (-0.302, -0.212)   # 180: ход 7 дней — ×1.5 / ×1.0 / ×0.5 (DEPTH_MULTS)
    real_candidate: bool = False

    @property
    def state_file(self) -> str:
        return state_path(f"rebound_{self.name.lower()}.json")


# Лонг после стопа лонг-сетки 154d при пачке стопов (154n шаг 1 ДА; 154s / 154t — нет в счёте; 154u — пограничный:
# N10 поднимает R +0.25 → +0.43). Владелец 20.11: «поставь на пн» → DRY-наблюдение, 14 дней, риск 0.3%.
REBOUNDS: dict[str, ReboundConfig] = {"BREAKOUT_GRID_REBOUND_LONG": ReboundConfig("BREAKOUT_GRID_REBOUND_LONG")}


@dataclass(frozen=True)
class PumpConfig:
    """Прострел +50% за сутки при фандинге ≤ −0.9% → лонговый DCA-бот после отката (breakout/pump.py, раунд 181e):
    DRY-тень, без REAL; итог — % депозита виртуального бота на событие."""
    name: str
    rise: float = 1.5                  # прострел: close часа ≥ 1.5 × минимум low 24 прошлых часов
    prefilter: float = 1.4             # кандидаты часа — по тикеру: цена ≥ 1.4 × минимум 24 ч
    min_age_d: int = 14                # монета на Bybit ≥ 14 дней
    min_turnover: float = 1e6          # медиана дневного оборота 30 дней до дня прострела ≥ $1 млн
    pause_d: int = 7                   # новое событие по монете — не раньше 7 дней после прошлого
    fund_max: float = -0.009           # ставка одного расчёта ≤ −0.9%
    fund_from_h: int = 8               # расчёты от 8 ч до прострела
    fund_to_h: int = 24                # … до 24 ч после
    drop: float = 0.20                 # вход RC: close ≤ максимум от прострела × (1 − 20%) …
    confirm_up: float = 1.05           # … затем close ≥ минимум после отката × 1.05
    wait_h: int = 72                   # откат — в пределах 72 ч от сигнала
    confirm_h: int = 72                # подтверждение — в пределах 72 ч от отката
    min_entry_x: float = 1.3           # вход ≥ база × 1.3 (база — минимум low 24 ч до прострела)
    day_cap: float = 1.6               # D16: вход ≤ EMA20 дня (день до входа) × 1.6
    leverage: int = 3
    depth: float = 0.30                # докупки до −30% через 5%, объём × 1.5
    step: float = 0.05
    mult: float = 1.5
    take: float = 0.05                 # тейк от средней
    hours: int = 168                   # выключение через 7 дней …
    base_off: float = 1.20             # … или при close ≤ база × 1.2; после выключения — тейк средняя + 0.3%
    min_take: float = 0.003
    window_h: int = 720                # по рынку — только в конце 30 дней
    start_balance: float = 10_000.0    # для журнала; итог считается в % депозита бота
    run_after_min: int = 4
    real_candidate: bool = False

    @property
    def state_file(self) -> str:
        return state_path(f"pump_{self.name.lower()}.json")


# Раунд 181e (27.11): вход RC + D16 + T168 — отбор +14.0% (n 30), проверка +14.9% (n 52), ликв. 0 / 2%, контроль −3.6%;
# не слепо (фильтр D16 найден по таблицам, где видна проверка). Владелец 27.11 «да» → DRY-тень на новых событиях.
PUMPS: dict[str, PumpConfig] = {"BREAKOUT_PUMP_FUNDING": PumpConfig("BREAKOUT_PUMP_FUNDING")}


@dataclass(frozen=True)
class ShortGridConfig:
    """Шорт-сетка на крупных монетах (breakout/short_grid.py): DRY-наблюдение, в REAL — с NAV ≈ $2.5k."""
    name: str
    top_rank: int = 20                 # монеты — мажоры бота (без BTC) и места CMC 1–20 на день сигнала
    corridor_atr: float = 2.0          # коридор ±2 ATR% (154r K)
    lo_cap: float = 0.35               # низ не дальше 35%
    hi_cap: float = 0.60               # верх не дальше 60%
    leverage: int = 3
    days: int = 14
    wait_days: int = 5                 # вход E2 — в пределах 5 дней от сигнала
    max_sessions: int = 3
    budget: float = 0.01               # худший случай сессии ≤ 1% баланса
    nav_cap: float = 0.05              # маржа ≤ 5% баланса
    start_balance: float = 10_000.0
    run_after_min: int = 3
    real_candidate: bool = False

    @property
    def state_file(self) -> str:
        return state_path(f"shortgrid_{self.name.lower()}.json")


# Шорт-сетка K (154r; после выравнивания дней 156h: J 1.83 → 2.00, DD 16.2 → 12.5%, Δ +0.17 [+0.05; +0.30]).
# Владелец 19.11: «154r да» → DRY.
SHORT_GRIDS: dict[str, ShortGridConfig] = {"BREAKOUT_SHORT_GRID_K": ShortGridConfig("BREAKOUT_SHORT_GRID_K")}


@dataclass(frozen=True)
class LongGridConfig:
    """Лонг-сетка K+ с фильтром R1 (breakout/long_grid.py): только DRY-наблюдение (REAL для лонг-сеток нет)."""
    name: str
    universe: str = "turn"             # откуда места: "turn" — медиана оборота 30 дней (так считались раунды 217–454), "cap" — CoinMarketCap
    top_rank: int = 100                # места 1–100 на день, без BTC; фильтр панели 36
    atr_min: float = 0.18              # R1: ATRд последнего дня в [atr_min; 30%]; было от 10%, поднято по 413 / 417 (patch_kptake)
    atr_max: float = 0.30
    step_atr: float = 0.5              # K+ (grid_217): докупки через 0.5 ATRд
    take_atr: float = 1.0              # тейк новой сессии, ATRд от средней; сессия помнит свой (patch_kptake)
    parts: int = 6                     # 6 частей, веса 1.6^i
    mult: float = 1.6
    stop_atr: float = 4.0              # стоп сделки min(4 ATRд, 60%) от её старта
    stop_cap: float = 0.60
    hours: int = 168                   # сессия до 7 дней
    risk: float = 0.01                 # худший случай сделки = 1% баланса на старте сессии
    max_notional: float = 0.15         # объём сделки ≤ 15% баланса
    fee: float = 0.001                 # 0.1% на сторону, как 217
    max_sessions: int = 30             # живых сессий одновременно (в 217 потолка не было; порядок — по месту)
    start_balance: float = 10_000.0
    run_after_min: int = 6
    real_candidate: bool = False

    @property
    def state_file(self) -> str:
        return state_path(f"longgrid_{self.name.lower()}.json")

    @property
    def places_file(self) -> str:
        """Списки монет по дням (universe "turn"): что видел бот — для сверки."""
        return state_path("breakout_turn_places.json")


# Лонг-сетка K+ R1 (217: R1 прошёл B, +0.011R, t 3.3; 262: на 28 крупных монетах 2021–2024 в плюсе почти во всех
# режимах BTC, в т. ч. ОТКАТ +0.026R). Владелец 03.12: «пишем оба патча, сначала B» → DRY.
LONG_GRIDS: dict[str, LongGridConfig] = {"BREAKOUT_LONG_GRID_KPLUS": LongGridConfig("BREAKOUT_LONG_GRID_KPLUS")}


@dataclass(frozen=True)
class TrendGridConfig:
    """Растущая лонг-сетка 285 без сигнала (breakout/trend_grid.py): только DRY-наблюдение (REAL для лонг-сеток нет)."""
    name: str
    rank_lo: int                       # места CMC rank_lo…rank_hi на день, без BTC
    rank_hi: int
    step: float = 0.03                 # шаг уровней и тейк каждой части (r285, шаг 3%)
    base_days: int = 30                # база — минимум теней 31 дневки по день перед стартом
    stop_x: float = 0.97               # стоп — close 4h < база × 0.97
    min_lv: int = 3
    max_lv: int = 25
    days: int = 90                     # срок сессии; выход раньше — дневная EMA9 < EMA26
    fee: float = 0.00055               # на сторону
    slip: float = 0.0005               # у рыночных (первая часть, закрытие)
    fund_8h: float = 0.0001            # фандинг — приближённо, на занятую часть
    slot: float = 1_000.0              # ячейка сессии, без реинвеста
    max_sessions: int = 10
    cooldown_days: int = 14            # монета не стартует чаще раза в 14 дней (291: старт каждые 14 дней)
    start_mode: str = "daily"          # daily — каждый день в свободные ячейки (291); level — пробой уровня + закреп (296)
    level_stop_x: float = 0.95         # level: база сетки — уровень × 0.95
    start_balance: float = 10_000.0
    run_after_min: int = 8
    real_candidate: bool = False
    arith: bool = False                # 325 / 326: арифметическая сетка (шаг и тейк — сумма = цена старта × step)
    g1_dd: float | None = None         # 323b: старт только если close накануне ≥ максимум 90 дней × (1 + g1_dd)
    breadth_min: tuple[tuple[int, float], ...] = ()   # 327: (группа 325, мин. ширина рынка) — иначе группа не стартует

    @property
    def state_file(self) -> str:
        return state_path(f"trendgrid_{self.name.lower()}.json")


# Сетка 285 без сигнала (291: 21–100 +$29.6k, 101–300 +$25.0k за 2021-07 … 2026-10 на $10k; 295: все варианты —
# день старта 7 / 10 / 14 / 21, очередь, 20 × $500, комиссии ×2 + фандинг ×3 — 2024–2026 в плюсе, просадка ≤ $2.8k).
# Владелец 08.12: «291 можно в DRY, просадка $2.4k не пугает» → DRY.
TREND_GRIDS: dict[str, TrendGridConfig] = {
    "BREAKOUT_TREND_GRID_21_100": TrendGridConfig("BREAKOUT_TREND_GRID_21_100", 21, 100),
    "BREAKOUT_TREND_GRID_101_300": TrendGridConfig("BREAKOUT_TREND_GRID_101_300", 101, 300),
    # 296: та же сетка, старт по «пробою уровня + закрепу» (разметка владельца 292 / 296: 11 из 16 «то»), база — уровень ×
    # 0.95; 21–100 +$37.8k, 101–300 +$44.3k за 2021-07 … 2026-10, все годы в плюсе, просадка $2.0k; по статистике не
    # прошло (2021–2022 хуже случайного старта, форвард t 1.4–1.6). Владелец 08.12: «можно в DRY» → DRY для сравнения.
    "BREAKOUT_TREND_GRID_LEVEL": TrendGridConfig("BREAKOUT_TREND_GRID_LEVEL", 21, 300, cooldown_days=30,
                                                 start_mode="level"),
    # 325–327 (владелец 15.12): арифметическая сетка — 326 прошла 4 условия замены (+$5 254 / +$6 715 в год против
    # +$2 844 / +$3 690, просадка ×1.13); старт только с G1 (323b); пороги ширины групп 4 / 8 (327, прибавка мала). DRY рядом
    # с нынешними; справка — G на том же старте.
    "BREAKOUT_TREND_GRID_A_21_100": TrendGridConfig("BREAKOUT_TREND_GRID_A_21_100", 21, 100, arith=True, g1_dd=-0.21,
                                                    breadth_min=((4, 0.90), (8, 0.50))),
    "BREAKOUT_TREND_GRID_A_101_300": TrendGridConfig("BREAKOUT_TREND_GRID_A_101_300", 101, 300, arith=True, g1_dd=-0.21,
                                                     breadth_min=((4, 0.90), (8, 0.50))),
}
TREND_GRID_CAP_FILE = "breakout_cap_snapshots_360.json"     # снимки CMC на 360 строк (места до 300)
TREND_GRID_CAP_KEEP = 360


@dataclass(frozen=True)
class StockGridConfig:
    """Сетка от уровня на акциях (breakout/stock_grid.py, раунды 304 / 304b / 304c): только DRY-наблюдение."""
    name: str
    step: float = 0.015                # шаг уровней и тейк каждой части (304b: шаг 1.5%)
    level_stop_x: float = 0.95         # база сетки — уровень × 0.95
    stop_x: float = 0.97               # стоп — close дня < база × 0.97
    min_lv: int = 3
    max_lv: int = 25
    cap: int = 63                      # срок — 63 торговых дня; выход раньше — EMA9 < EMA26
    atr_n: int = 14
    atr_min: float = 0.04              # ATR дня сигнала > 4% от close (сегмент 304)
    fee: float = 0.00055               # на сторону (как в исследовании)
    slip: float = 0.0005               # у рыночных (первая часть, закрытие)
    fund_8h: float = 0.0001            # фандинг перпа Bybit — приближённо, на занятую часть (только колонка Bybit)
    slot: float = 10_000.0 / 30        # ячейка сессии, без реинвеста; 22.12 (владелец): 30 ячеек по $333 вместо 10 по $1 000
    max_sessions: int = 30
    start_balance: float = 10_000.0
    run_utc: tuple[int, int] = (22, 40)   # раз в сутки после закрытия NYSE и обновления Yahoo (после XSEC 22:30)
    real_candidate: bool = False

    @property
    def state_file(self) -> str:
        return state_path(f"stockgrid_{self.name.lower()}.json")


# 304b / 304c (09.12): сетка от уровня 296 на акциях с ATR > 4%, шаг 1.5%, строгое исполнение — +$30.3k за 2022 … 2026-10
# на $10k, все годы в плюсе, просадка $0.9k, сверх случайного старта t 5.3; худшая половина бумаг +$20.8k, издержки ×2
# +$28.0k. Владелец 09.12: «делай DRY-модуль».
STOCK_GRIDS: dict[str, StockGridConfig] = {"BREAKOUT_STOCK_LEVEL_GRID": StockGridConfig("BREAKOUT_STOCK_LEVEL_GRID")}


@dataclass(frozen=True)
class ProvalConfig:
    """Лонг «провал» на крупных монетах (breakout/proval.py): только DRY-наблюдение."""
    name: str
    coins: tuple[str, ...] = ("SOL", "XRP", "BNB", "DOGE", "AVAX", "LINK", "AAVE", "ADA", "APT", "ARB", "ATOM", "BCH",
                              "CLANKER", "DOT", "DYDX", "ETC", "ETH", "FIL", "HBAR", "INJ", "LDO", "LTC", "OP", "PENDLE",
                              "SUI", "UNI", "XLM", "NEAR")          # 28 монет раундов 254–258
    stop: float = 0.12                 # стоп −12% от входа (1R)
    be_trigger: float = 0.10           # после +10% — безубыток
    be_offset: float = 0.002           # безубыток = вход +0.2% (комиссии)
    take: float = 0.20                 # тейк +20% от входа
    hold_days: int = 30
    fee_taker: float = 0.00055
    fee_maker: float = 0.0002
    risk: float = 0.006                # 1R = 0.6% баланса на старте (DRY, как у остальных модулей)
    start_balance: float = 10_000.0
    run_after_min: int = 8
    real_candidate: bool = False

    @property
    def state_file(self) -> str:
        return state_path(f"proval_{self.name.lower()}.json")


# «Провал» 248b на 28 крупных монетах (254–258): рынок + BE после +10% + тейк +20%, x4: +$897 (A +214 / B +683),
# ≈ +0.14R на сделку; фильтры «нет» и бюджет даты не прошли. Владелец 03.12: «пишем оба патча» → DRY.
PROVALS: dict[str, ProvalConfig] = {"BREAKOUT_PROVAL_LONG": ProvalConfig("BREAKOUT_PROVAL_LONG")}


@dataclass(frozen=True)
class GridRealConfig:
    """REAL-сетка (breakout/grid_real.py): зеркало сессий DRY-модели model лимитными ордерами (владелец 25.11, вариант А)."""
    model: str                                # DRY-модуль; его флаг REAL в module_state включает REAL сетки
    kind: str                                 # "A7" — лонг-сетка с докупками; "K" — шорт-сетка 21 уровень; "KP" — K+
    symbols: tuple[str, ...] | None = None    # None — все монеты модели
    max_sessions: int = 3
    budget: float = 0.01                      # худший случай сессии ≤ 1% капитала (145 G1 / 154r)
    nav_cap: float = 0.05                     # депозит (A7) / маржа (K) ≤ 5% капитала
    start_late_ms: int = 3 * 3_600_000        # сессия модели старше — в REAL не начинается
    round_up_max: float = 1.25                # меньше минимума биржи — до минимума, если ≤ ×1.25 (правило 142)
    min_nav: float = 0.0                      # капитал ниже — сессии в REAL не начинаются (171: K с $2.5k, A7 с ~$5k)


# A7 в счёте J — 8 монет, исполнимых по лотам при $871 (раунды 144 / 145, account_144.GRID_COINS); K — как модель (154r).
GRID_REAL: dict[str, GridRealConfig] = {
    "BREAKOUT_GRID_MAJORS": GridRealConfig("BREAKOUT_GRID_MAJORS", "A7",
                                           symbols=("ADA", "ATOM", "AVAX", "DOGE", "DOT", "TRX", "XLM", "XRP"),
                                           min_nav=5000.0),
    "BREAKOUT_SHORT_GRID_K": GridRealConfig("BREAKOUT_SHORT_GRID_K", "K", min_nav=2500.0),
    # K+ R1 (217 / 321 / 322; владелец 14.12 «3. ок»): 1R = 1% капитала, объём ≤ 15%; до 30 сессий (321); старт — не позже
    # часа после старта модели; части до минимума биржи, худший случай ≤ 1.1R (grid_kp.WORST_MAX); риск — общий лимит.
    "BREAKOUT_LONG_GRID_KPLUS": GridRealConfig("BREAKOUT_LONG_GRID_KPLUS", "KP", max_sessions=30, budget=0.01,
                                               nav_cap=0.15, start_late_ms=3_600_000),
}


# Бот усреднения (372 / 379 / 380; владелец 24.12). Мест: 2 на старте, 5 — как в 380, после первых закрытых сделок REAL.
AVG_SLOTS = 2


@dataclass(frozen=True)
class AvgGridConfig:
    """REAL-бот усреднения (breakout/grid_avg.py): сетка «×3» раунда 372, тейк по времени — 380."""
    name: str
    deposit: float = 200.0            # $ на бота = потеря по стопу (владелец 23.12: не больше $200)
    leverage: int = 3
    orders: int = 8                   # докупок
    mult: float = 1.4
    step: float = 0.011152159522542395  # до первой докупки; глубина всей сетки 38.36%
    widen: float = 1.4
    take: float = 0.03
    easy_days: int = 10               # с этого дня тейк — easy_take
    easy_take: float = 0.003
    min_order: float = 6.0            # владелец 23.12
    rsi_level: float = 30.0
    candidates: int = 80              # столько монет по обороту 24 ч проверяются при сборке пула
    top: int = 20
    pool_days: int = 1                # 386: каждый день лучше, чем раз в 7 / 14 / 28, в обеих половинах
    min_age_days: int = 365
    min_turn: float = 5e6
    btc_fall: float = 0.3             # новых сделок нет, пока BTC ниже максимума года больше чем на столько (407); 0 — правило выключено
    start_balance: float = 0.0        # DRY-счёта нет


AVG_GRIDS: dict[str, AvgGridConfig] = {"BREAKOUT_AVG_GRID": AvgGridConfig("BREAKOUT_AVG_GRID")}
GRID_REAL["BREAKOUT_AVG_GRID"] = GridRealConfig("BREAKOUT_AVG_GRID", "AVG", max_sessions=AVG_SLOTS, nav_cap=0.35,
                                                start_late_ms=30 * 60_000)


# Порядок монет нон-стопа: признак и куда смотреть (1 — чем больше, тем лучше), все поровну.
FADED_MARKS = (("two_months", 1), ("turn7", -1), ("turn1", -1), ("funding", -1), ("week", -1))      # памп выдохся (442)
LEADER_MARKS = (("two_weeks", 1), ("month", 1), ("two_months", 1), ("line", 1), ("range", 1))      # лидеры прилива (443)


@dataclass(frozen=True)
class NonstopConfig:
    """REAL-бот «нон-стоп» (breakout/nonstop.py), неделя на монету. По умолчанию — шорт в отлив, монеты «памп выдохся» (442)."""
    name: str
    title: str = "нон-стоп"
    side: str = "SHORT"               # SHORT — в отлив, монеты ниже EMA50 дня; LONG — в прилив, монеты выше
    marks: tuple[tuple[str, int], ...] = FADED_MARKS
    btc_month: float | None = None    # BTC за 30 дней вырос больше — иначе места не открываются
    starts: tuple[tuple[int, int], ...] = ((0, 4),)          # (день запуска от понедельника, мест в этот день)
    state_file: str = "nonstop.json"
    brake_name: str = "НОНСТОП"       # имя тормоза в команде avgok
    deposit: float = 100.0            # $ на место: первый ордер $6.1
    leverage: int = 3
    orders: int = 8                   # докупок в сетке; те, что дальше стопа, не ставятся
    mult: float = 1.4
    step: float = 0.011152159522542395
    widen: float = 1.4
    stop_share: float = 0.40          # стоп на бирже: сделка с комиссиями теряет столько депозита
    take: float = 0.06
    easy_days: int = 5                # с этого дня сделки тейк — easy_take; 0 — никогда
    easy_take: float = 0.003
    day_cut: float = 0.0              # на конец суток потеряна такая доля депозита — неделя монеты кончена; 0 — не проверять
    min_order: float = 6.0            # владелец 23.12
    rsi_level: float | None = 55.0    # вход — RSI 4 ч закрытой свечи выше; None — вход сразу
    days: int = 7                     # срок места от дня запуска
    min_turn: float = 3e5             # медиана оборота 30 дней, $ в сутки
    min_range: float = 0.02           # размах дня за 14 дней
    line: int = 300                   # EMA50 дня по свечам 4 ч
    brake: float = 200.0              # закрытые недели упали от максимума на столько $ — новых нет до разбора
    start_balance: float = 0.0        # DRY-счёта нет


# Шорт: мест 4 — как в раунде 442, стопы всех мест ≤ 6% капитала. Лонг (444): два места, понедельник и четверг, стоп — весь
# депозит места, стопы ≤ 8% капитала. Опоздать к открытию дня запуска можно на 12 часов.
NONSTOPS: dict[str, NonstopConfig] = {
    "BREAKOUT_NONSTOP_SHORT": NonstopConfig("BREAKOUT_NONSTOP_SHORT"),
    "BREAKOUT_NONSTOP_LONG": NonstopConfig("BREAKOUT_NONSTOP_LONG", title="нон-стоп лонг", side="LONG", marks=LEADER_MARKS, btc_month=0.15,
                                           starts=((0, 1), (3, 1)), state_file="nonstop_long.json", brake_name="НОНСТОПЛОНГ", stop_share=1.0,
                                           take=0.03, easy_days=0, day_cut=0.25, rsi_level=None, min_turn=5e6),
}
GRID_REAL["BREAKOUT_NONSTOP_SHORT"] = GridRealConfig("BREAKOUT_NONSTOP_SHORT", "NS", max_sessions=4, nav_cap=0.06,
                                                     start_late_ms=12 * 3_600_000)
GRID_REAL["BREAKOUT_NONSTOP_LONG"] = GridRealConfig("BREAKOUT_NONSTOP_LONG", "NS", max_sessions=2, nav_cap=0.08,
                                                    start_late_ms=12 * 3_600_000)


@dataclass(frozen=True)
class LadderConfig:
    """Модуль с докупками (breakout/ladder.py): правила зашиты в ladder.py один в один с исследованием, здесь — счёт."""
    name: str
    kind: str                        # "dca" — бот усреднения (раунд 32); "grid" — сетка (раунд 36)
    slots: int = 3                   # ботов / сессий одновременно, одна на монету
    slot_share: float = 0.10         # полный объём цикла бота / депозит сессии — доля баланса модуля на старте
    top_n: int = 100                 # монеты топ-N по капитализации
    start_balance: float = 10_000.0  # виртуальный баланс DRY
    real_candidate: bool = False     # только наблюдение: REAL для модулей с докупками не предусмотрен
    btc_state: str | None = "ОТКАТ глубокий"  # grid: состояние BTC D1 (btc_state) в день сигнала; None — любое (137)
    symbols: tuple[str, ...] | None = None    # grid: своя вселенная вместо топ-N (137: мажоры); место — для порядка
    exclude: tuple[str, ...] = ()             # grid: убрать из топ-N (138: GRID_BULL без мажоров — их ведёт GRID_MAJORS)
    grid_corridor_atr: float = 4.0            # grid: коридор ± ATR от старта (= ladder.GRID_CORRIDOR_ATR; 149 C — 3)
    grid_bars: int = 168                      # grid: срок сессии, часов (= ladder.GRID_BARS; 149 C — 336)
    grid_regrid: bool = False                 # grid: после стопа — одна повторная сессия с цены стопа (149 C)
    depth_cuts: tuple[float, float] | None = None   # grid: размер по ходу 7 дней (180) — ×1.5 / ×1.0 / ×0.5 (DEPTH_MULTS)


# Размер по глубине падения (раунд 180, владелец 26.11 «ок»): ход цены за 7 дней к дню сигнала; терцили 2021–23 модуля →
# глубокая треть ×1.5, средняя ×1.0, мелкая ×0.5 (в среднем ×1). Найдено после просмотра 179 — проверка вперёд в DRY.
DEPTH_MULTS: tuple[float, float, float] = (1.5, 1.0, 0.5)

LADDERS: dict[str, LadderConfig] = {
    # Бот усреднения N40bull (раунд 32, диагностика 3.11): новые боты только при BTC D1 BULL накануне; 2024–2026 счёт да,
    # модуль 2-я половина −$1; на двух окнах вместе $857 против $791 у N40nb — DRY-наблюдение (решение владельца 3.11).
    "BREAKOUT_DCA_BULL": LadderConfig("BREAKOUT_DCA_BULL", "dca"),
    # Сетка A7 только при глубоком откате BTC (раунд 36, разбор 3.11: плюс в 11 из 12 сочетаний; найдено на всей
    # истории — честная проверка только вперёд) — DRY-наблюдение (решение владельца 3.11).
    "BREAKOUT_GRID_DEEP": LadderConfig("BREAKOUT_GRID_DEEP", "grid"),
    # Та же сетка A7 только при мелком откате BTC (EMA50 > EMA200, close ≤ EMA50 и ≥ EMA200; раунд 60e, 9.11): модуль да —
    # 917 сессий, +1.55% (2021–2023 +0.80% на 87, 2024–2026 +1.63%), контроль −0.26%; счёт у порога (1.47 при 1.48, DD 24%
    # при 22.6%) — DRY-наблюдение по решению владельца 9.11; найдено после просмотра справки 03.11 — проверка только вперёд.
    "BREAKOUT_GRID_SHALLOW": LadderConfig("BREAKOUT_GRID_SHALLOW", "grid", btc_state="ОТКАТ мелкий"),
    # Та же сетка A7 на 17 мажорах при любом состоянии BTC (раунд 137, 16.11: 422 сессии +1.94%, 2021–2023 +2.32% /
    # 2024–2026 +1.34%, контроль +0.69% p 0.002; счёт с набором REAL при депозите 5% — Sharpe 1.79 против 1.69, DD 16.7%
    # против 17.2%) — DRY-наблюдение (решение владельца 16.11); найдено после просмотра страницы 133 — оценка только
    # вперёд. Метка в note: сколько мажоров дали сигнал в тот же день (137 C: одиночные падения хуже общей паники).
    "BREAKOUT_GRID_MAJORS": LadderConfig("BREAKOUT_GRID_MAJORS", "grid", slot_share=0.05, btc_state=None,
                                         symbols=CRYPTO_MAJORS, depth_cuts=(-0.182, -0.062)),   # 180: ПРОШЛО
    # Та же сетка A7 на альтах топ-100 без мажоров при BTC BULL (раунд 138, 16.11: A1 — 2630 сессий при любом режиме,
    # +0.94%, контроль −0.15% p 0.001; при BULL 653 сессии +1.25% — 2021–2023 +1.45% / 2024–2026 +1.23%; счёт альтов при
    # любом режиме не прошёл) — DRY-наблюдение (решение владельца 16.11); режим выбран после просмотра — только вперёд.
    "BREAKOUT_GRID_BULL": LadderConfig("BREAKOUT_GRID_BULL", "grid", btc_state="BULL", exclude=CRYPTO_MAJORS),
    # Сетка C на тех же 17 мажорах (раунд 149, 17.11): коридор 3 ATR, срок 336 ч, повторная сетка после стопа; при равном
    # худшем риске R на сессию +0.161 / +0.156 (A7 +0.046 / +0.031), счёт J 1.93 против 1.85; подстройка набора (153) не
    # лучше. DRY-наблюдение рядом с GRID_MAJORS (A7 не меняется посреди DRY) — решение владельца 17.11.
    "BREAKOUT_GRID_MAJORS_C": LadderConfig("BREAKOUT_GRID_MAJORS_C", "grid", slot_share=0.05, btc_state=None,
                                           symbols=CRYPTO_MAJORS, grid_corridor_atr=3.0, grid_bars=336,
                                           grid_regrid=True, depth_cuts=(-0.235, -0.137)),   # 180: нет на волос — решение владельца
}
