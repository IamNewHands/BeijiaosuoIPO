#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
北交所打新日历生成脚本

抓取北京证券交易所（北交所）最新 10 只新股的申购日与上市日，
生成标准 .ics 日历文件，供 iPhone / Google 日历订阅，实现打新日程自动提醒。
同时按交易所交易日历，为每只新股生成 T 日缴款提醒、T+1 日回款预告、T+2 日回款确认。

数据源：
- 新股数据：https://www.bse.cn/newShareController/infoResult.do （JSONP 接口，
  北交所官网「公开发行日历」页面 https://www.bse.cn/issue/issue_calendar.html 使用的同一接口）
- 交易日历：深交所官网月度交易日历接口（见 TRADING_CALENDAR_URL）
依赖：requests、icalendar
"""

import re
import sys
import json
import random
from collections.abc import Callable
from time import sleep
import hashlib
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo

import requests
from icalendar import Calendar, Event, Alarm

# ---------------------------------------------------------------------------
# 可调参数
# ---------------------------------------------------------------------------
API_URL = "https://www.bse.cn/newShareController/infoResult.do"
TRADING_CALENDAR_URL = (
    "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList"
)
PAGE_SIZE = 20            # 每页条数（接口默认 20）
LATEST_COUNT = 10         # 只保留最新的 N 只新股
TIMEOUT = 15              # 网络请求超时（秒）
FETCH_MAX_ATTEMPTS = 5       # 上游接口瞬时失败（5xx/429/超时/连接异常）最多尝试次数
FETCH_RETRY_DELAYS = (2, 4, 8, 16)  # 每次重试前等待的秒数（指数退避）
OUTPUT_FILE = "bse_ipo_calendar.ics"
CALENDAR_NAME = "北交所打新日历"
TIMEZONE = "Asia/Shanghai"
TZ = ZoneInfo(TIMEZONE)

# 事件显示时段（北京时间）：申购 8:30-9:00，上市 9:30-10:00
PURCHASE_START = time(8, 30)
PURCHASE_END = time(9, 0)
LISTING_START = time(9, 30)
LISTING_END = time(10, 0)

# 缴款 / 回款提醒时间（北京时间）：T 日 17:00、T+1 日 8:30、T+2 日 8:30
PAYMENT_REMINDER_TIME = time(17, 0)
REFUND_EVE_REMINDER_TIME = time(8, 30)
REFUND_DAY_REMINDER_TIME = time(8, 30)
REMINDER_DURATION = timedelta(minutes=15)

PAYMENT_REMINDER_TEXT = "明天北交所打新-缴款，注意自动划款路径。"
REFUND_EVE_REMINDER_TEXT = "明天北交所打新回款，普通三方交收需要在9点前完成划款。"
REFUND_DAY_REMINDER_TEXT = "请查询北交所回款，9点前完成普通三方交收，并确认到账。"

# 顶格资金估算系数：单账户申购上限约为初始发行量的 5%
CAP_RATIO = 0.05

# 必需请求头（缺失会被 CDN 拦截）
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
    ),
    "Referer": "https://www.bse.cn/issue/issue_calendar.html",
}

# 深交所交易日历接口要求的来源页
TRADING_CALENDAR_HEADERS = {
    "Referer": "https://www.szse.cn/aboutus/calendar/",
}


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------
def _is_transient_status(status: int) -> bool:
    """限流与 5xx 才值得重试；4xx（参数错误、接口变更）重试没有意义。"""
    return status == 429 or status >= 500


def _get_with_retry(
    session: requests.Session,
    url: str,
    *,
    params: dict | Callable[[], dict],
    what: str,
    headers: dict | None = None,
) -> requests.Response:
    """
    GET 上游接口，对连接错误、超时、429 与 5xx 做指数退避重试；其余 4xx 立即抛出。

    北交所与深交所接口在 GitHub Actions 出口都会偶发瞬时失败（500、连接重置、
    Network is unreachable、读超时），短时间重试即可恢复；参数错误等 4xx 重试
    没有意义，直接暴露问题。params 可传函数，每次尝试重新生成参数（如缓存破坏参数）。
    what 仅用于日志定位。
    """
    last_error: Exception | None = None
    for attempt in range(1, FETCH_MAX_ATTEMPTS + 1):
        request_params = params() if callable(params) else params
        try:
            resp = session.get(
                url,
                params=request_params,
                headers=headers,
                timeout=TIMEOUT,
            )
            resp.raise_for_status()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status is None or not _is_transient_status(status):
                raise
            last_error = exc
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_error = exc
        else:
            return resp

        if attempt < FETCH_MAX_ATTEMPTS:
            delay = FETCH_RETRY_DELAYS[min(attempt - 1, len(FETCH_RETRY_DELAYS) - 1)]
            print(
                f"[提示] {what}请求失败，第 {attempt} 次重试（{delay}s 后）：{last_error}",
                file=sys.stderr,
            )
            sleep(delay)

    assert last_error is not None
    raise last_error


def fetch_page(session: requests.Session, page: int) -> dict:
    """
    请求指定页码，返回剥壳并解析后的 listInfo 字典。

    接口返回是 JSONP（cb([{...}])），且首次请求会被 CDN 以 302 + Set-Cookie
    做一次"cookie 挑战"；使用 requests.Session 可自动携带 cookie 并跟随重定向。

    北交所接口偶发 500 或读超时（重试即成功），由 _get_with_retry 统一重试；
    4xx 与 JSONP 解析失败不重试，直接暴露问题。
    """
    resp = _get_with_retry(
        session,
        API_URL,
        params={"callback": "cb", "page": page, "pageSize": PAGE_SIZE},
        what=f"新股接口（page={page}）",
    )
    return parse_jsonp(resp.text)


def parse_jsonp(text: str) -> dict:
    """
    剥离 JSONP 外壳并解析，返回 listInfo 字典。

    剥离正则：^[^(]*\\((.*)\\)\\s*$，配合 re.S（单行模式）匹配跨行内容。
    剥离后的结构为 [ { "listInfo": {...} } ]。
    """
    match = re.match(r"^[^(]*\((.*)\)\s*$", text, re.S)
    if not match:
        raise ValueError("JSONP 剥壳失败：返回内容不符合 cb(...) 格式")

    payload = json.loads(match.group(1))
    if not payload or "listInfo" not in payload[0]:
        raise ValueError("解析失败：返回数据中缺少 listInfo 字段")

    return payload[0]["listInfo"]


def fetch_latest_stocks(session: requests.Session) -> list:
    """
    抓取最新的 LATEST_COUNT 只新股。

    数据按时间升序排列：page=0 为最早的历史新股，最新数据在最后一页
    （totalPages - 1）。因此先读 page=0 拿到 totalPages，再请求最后一页，
    取其 content 的最后 LATEST_COUNT 条。
    """
    first = fetch_page(session, 0)
    total_pages = first.get("totalPages", 1)

    last_page = max(total_pages - 1, 0)
    last = first if last_page == 0 else fetch_page(session, last_page)

    content = last.get("content", []) or []
    return content[-LATEST_COUNT:]


# ---------------------------------------------------------------------------
# 交易日历（深交所官网）
# ---------------------------------------------------------------------------
def _month_key(day: date, offset: int) -> str:
    """返回 day 所在月份往后偏移 offset 个月的 YYYY-MM。"""
    index = day.year * 12 + (day.month - 1) + offset
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def fetch_trading_days(session: requests.Session, purchase_days: list[date]) -> set[date]:
    """
    抓取深交所官网月度交易日历，返回打新日所在月及后续两个月内的全部交易日。

    接口每天一条记录，jybz == "1" 表示交易日，jybz == "0" 表示周末/节假日。
    每个月都要有数据且至少包含一个交易日，否则抛错，绝不按自然日猜测顺延结果。
    """
    months = sorted({_month_key(day, offset) for day in purchase_days for offset in range(3)})
    trading_days: set[date] = set()
    for month in months:
        # GitHub Actions 出口访问深交所偶发 Connection reset / Network is unreachable，
        # 由 _get_with_retry 统一重试；random 是缓存破坏参数，每次尝试重新生成，
        # 避免 CDN 命中异常缓存。
        resp = _get_with_retry(
            session,
            TRADING_CALENDAR_URL,
            params=lambda: {"month": month, "random": f"{random.random():.16f}"},
            headers=TRADING_CALENDAR_HEADERS,
            what=f"交易日历（{month}）",
        )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ValueError(f"交易日历接口返回非 JSON（{month}）") from exc
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"交易日历缺少 {month} 的数据")
        month_days = {
            date.fromisoformat(row["jyrq"])
            for row in rows
            if isinstance(row, dict) and str(row.get("jybz")) == "1"
        }
        if not month_days:
            raise ValueError(f"交易日历 {month} 没有交易日数据")
        trading_days.update(month_days)
    return trading_days


def next_trading_days(day: date, count: int, trading_days: set[date]) -> list[date]:
    """返回 day 之后（不含 day）的 count 个交易日；日历数据不足时抛错。"""
    later = sorted(d for d in trading_days if d > day)
    if len(later) < count:
        raise ValueError(f"交易日历不足：无法确定 {day.isoformat()} 之后的 {count} 个交易日")
    return later[:count]


# ---------------------------------------------------------------------------
# 日期转换
# ---------------------------------------------------------------------------
def to_date(field) -> date | None:
    """
    将接口的日期对象转换为 date。

    日期字段是对象（形如 {"time": 1751817600000, ...}），取 time（毫秒时间戳）
    转换。时间戳是北京时间 0 点，必须按 Asia/Shanghai 解析：若用运行机器的本地
    时区（GitHub Actions 为 UTC），会被算成前一天。
    字段可能为 null（如上市日未定），返回 None 由调用方跳过。
    """
    if not field or not isinstance(field, dict):
        return None
    ts = field.get("time")
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts / 1000, TZ).date()
    except (ValueError, OSError, TypeError):
        return None


# ---------------------------------------------------------------------------
# 事件生成
# ---------------------------------------------------------------------------
def make_uid(title: str, day: date) -> str:
    """基于"标题 + 日期"生成稳定 UID，保证重复运行不产生重复事件。"""
    digest = hashlib.md5(f"{title}|{day.isoformat()}".encode("utf-8")).hexdigest()
    return f"{digest}@bse-ipo-calendar"


def _fmt_num(value) -> str:
    """安全格式化数字字段，缺失时返回占位符。"""
    return "—" if value is None else str(value)


def pick_code(stock: dict) -> str:
    """
    返回用于展示的交易代码。

    fxCode 是北交所上市后的交易代码（920 开头），是投资者实际下单用的代码；
    stockCode 是新三板原始代码（如 874640），仅作备注。优先用 fxCode，
    缺失时回退到 stockCode。
    """
    fx = (stock.get("fxCode") or "").strip()
    return fx if fx else (stock.get("stockCode") or "").strip()


def build_purchase_event(stock: dict, day: date) -> Event:
    """构建申购日全天事件（提醒：前一天晚上，提前约 13 小时）。"""
    name = stock.get("stockName", "未知")
    code = pick_code(stock)
    price = stock.get("issuePrice")
    pe = stock.get("peRatio")
    amount = stock.get("initialIssueAmount")

    # 估算顶格资金 = 初始发行量 × 5% × 发行价，换算为万元
    cap_text = "—"
    if amount is not None and price is not None:
        try:
            cap_wan = float(amount) * CAP_RATIO * float(price) / 10000
            cap_text = f"约 {cap_wan:.2f} 万元"
        except (TypeError, ValueError):
            pass

    title = f"🔔申购 {name}({code})"
    desc = (
        f"代码：{code}\n"
        f"发行价：{_fmt_num(price)} 元\n"
        f"发行市盈率：{_fmt_num(pe)}\n"
        f"估算顶格资金：{cap_text}\n"
        f"申购时段 8:35-15:00，资金需提前全额到位冻结"
    )

    start = datetime.combine(day, PURCHASE_START, tzinfo=TZ)
    end = datetime.combine(day, PURCHASE_END, tzinfo=TZ)
    event = _new_timed_event(title, start, end, desc)
    # 提醒：前一天晚上（申购当日 8:30 往前 13 小时 = 前一天 19:30）
    _add_alarm(event, timedelta(hours=-13), f"明日申购 {name}")
    return event


def build_listing_event(stock: dict, day: date) -> Event:
    """构建上市日全天事件（提醒：当天早上，提前约 1.5 小时）。"""
    name = stock.get("stockName", "未知")
    code = pick_code(stock)

    title = f"📈上市 {name}({code})"
    desc = f"代码：{code}\n策略提示：首日分批卖出、尾盘清仓"

    start = datetime.combine(day, LISTING_START, tzinfo=TZ)
    end = datetime.combine(day, LISTING_END, tzinfo=TZ)
    event = _new_timed_event(title, start, end, desc)
    # 提醒：当天早上（上市当日 9:30 往前 1.5 小时 = 当天 8:00）
    _add_alarm(event, timedelta(hours=-1, minutes=-30), f"今日上市 {name}")
    return event


def _reminder_text(base_text: str, from_day: date, target_day: date) -> str:
    """
    生成提醒文案：target_day 就是 from_day 的次日时保留原文“明天”；
    若中间隔着周末/节假日（target_day 不是次日），把“明天”换成具体日期，
    避免周五 17:00 还提示“明天缴款/回款”造成误解。
    """
    if target_day == from_day + timedelta(days=1):
        return base_text
    return base_text.replace(
        "明天", f"下一交易日（{target_day.month}月{target_day.day}日）", 1
    )


def reminder_schedule(
    stock: dict, purchase_day: date, trading_days: set[date]
) -> list[tuple[str, date, time, str]]:
    """
    返回一只新股的三条缴款/回款提醒排期：(阶段, 日期, 时间, 文案)。
    - T 日 17:00：提醒 T+1 日缴款
    - T+1 日 8:30：提醒 T+2 日回款
    - T+2 日 8:30：提醒当天查询回款并确认到账
    T+1、T+2 是 T 之后的第 1、2 个交易日，遇周末/节假日自动顺延。
    日历事件与钉钉通知共用此排期，保证两边文案和日期一致。
    """
    name = stock.get("stockName", "未知")
    code = pick_code(stock)
    if purchase_day not in trading_days:
        raise ValueError(f"{name}({code}) 的申购日 {purchase_day.isoformat()} 不是交易日历中的交易日")
    t1, t2 = next_trading_days(purchase_day, 2, trading_days)

    payment_text = _reminder_text(PAYMENT_REMINDER_TEXT, purchase_day, t1)
    refund_eve_text = _reminder_text(REFUND_EVE_REMINDER_TEXT, t1, t2)
    return [
        ("payment", purchase_day, PAYMENT_REMINDER_TIME, payment_text),
        ("refund-eve", t1, REFUND_EVE_REMINDER_TIME, refund_eve_text),
        ("refund-day", t2, REFUND_DAY_REMINDER_TIME, REFUND_DAY_REMINDER_TEXT),
    ]


def build_reminder_events(stock: dict, purchase_day: date, trading_days: set[date]) -> list[Event]:
    """按交易所交易日历生成三条缴款/回款提醒的日历事件。"""
    name = stock.get("stockName", "未知")
    code = pick_code(stock)
    events: list[Event] = []
    for phase, day, at, message in reminder_schedule(stock, purchase_day, trading_days):
        start = datetime.combine(day, at, tzinfo=TZ)
        end = start + REMINDER_DURATION
        desc = f"{name}({code})\n{message}"
        event = _new_timed_event(
            message,
            start,
            end,
            desc,
            uid_key=f"reminder|{phase}|{name}|{code}|{day.isoformat()}",
        )
        # 事件开始时立即弹出提醒（手机日历本地通知）
        _add_alarm(event, timedelta(0), message)
        events.append(event)
    return events


def _new_timed_event(
    title: str,
    start: datetime,
    end: datetime,
    desc: str,
    uid_key: str | None = None,
) -> Event:
    """创建一个定时事件（DTSTART/DTEND 为带时区的 datetime）。"""
    event = Event()
    event.add("uid", make_uid(uid_key or title, start.date()))
    event.add("summary", title)
    event.add("description", desc)
    event.add("dtstart", start)             # 带 tzinfo 的 datetime => 定时事件
    event.add("dtend", end)
    event.add("transp", "OPAQUE")
    return event


def _add_alarm(event: Event, trigger: timedelta, text: str) -> None:
    """为事件添加相对提醒。"""
    alarm = Alarm()
    alarm.add("action", "DISPLAY")
    alarm.add("description", text)
    alarm.add("trigger", trigger)
    event.add_component(alarm)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def build_calendar(stocks: list, trading_days: set[date]) -> Calendar:
    """根据新股列表与交易所交易日历生成日历对象。"""
    cal = Calendar()
    cal.add("prodid", "-//BeijiaosuoIPO//bse_ipo_calendar//CN")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", CALENDAR_NAME)
    cal.add("x-wr-timezone", TIMEZONE)
    cal.add("calscale", "GREGORIAN")

    for stock in stocks:
        purchase_day = to_date(stock.get("purchaseDate"))
        listing_day = to_date(stock.get("enterPremiumDate"))

        # 日期为 null 的事件自动跳过，不报错
        if purchase_day:
            cal.add_component(build_purchase_event(stock, purchase_day))
            for reminder in build_reminder_events(stock, purchase_day, trading_days):
                cal.add_component(reminder)
        if listing_day:
            cal.add_component(build_listing_event(stock, listing_day))

    # 补齐 VTIMEZONE 组件，保证各日历客户端正确解析时区
    cal.add_missing_timezones()
    return cal


def print_summary(stocks: list) -> None:
    """在控制台打印抓到的新股清单供核对。"""
    print(f"共抓取 {len(stocks)} 只最新新股：")
    print(f"{'名称':<10}{'代码':<10}{'申购日':<14}{'上市日':<14}")
    for stock in stocks:
        name = stock.get("stockName", "未知")
        code = pick_code(stock)
        pd = to_date(stock.get("purchaseDate"))
        ld = to_date(stock.get("enterPremiumDate"))
        pd_s = pd.isoformat() if pd else "—"
        ld_s = ld.isoformat() if ld else "—"
        print(f"{name:<10}{code:<10}{pd_s:<14}{ld_s:<14}")


def main() -> int:
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        stocks = fetch_latest_stocks(session)
    except requests.RequestException as exc:
        print(f"[错误] 网络请求失败：{exc}", file=sys.stderr)
        return 1
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"[错误] 数据解析失败：{exc}", file=sys.stderr)
        return 1

    if not stocks:
        print("[错误] 未抓取到任何新股数据", file=sys.stderr)
        return 1

    print_summary(stocks)

    purchase_days = [
        day for day in (to_date(stock.get("purchaseDate")) for stock in stocks) if day
    ]
    trading_days: set[date] = set()
    if purchase_days:
        try:
            trading_days = fetch_trading_days(session, purchase_days)
        except requests.RequestException as exc:
            print(f"[错误] 交易日历网络请求失败：{exc}", file=sys.stderr)
            return 1
        except (ValueError, KeyError, TypeError) as exc:
            print(f"[错误] 交易日历数据解析失败：{exc}", file=sys.stderr)
            return 1
        print(f"交易日历：已获取 {len(trading_days)} 个交易日。")

    try:
        cal = build_calendar(stocks, trading_days)
    except ValueError as exc:
        print(f"[错误] 生成日历失败：{exc}", file=sys.stderr)
        return 1
    with open(OUTPUT_FILE, "wb") as fp:
        fp.write(cal.to_ical())

    event_count = len(cal.walk("VEVENT"))
    print(f"\n已生成 {OUTPUT_FILE}，共 {event_count} 个事件。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
