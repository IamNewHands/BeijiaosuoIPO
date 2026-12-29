#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
北交所打新钉钉机器人通知。

在缴款/回款提醒到点时，通过钉钉自定义机器人 Webhook 推送消息。
所有配置都从环境变量读取（GitHub Actions Secrets / Variables），脚本不会输出密钥。

敏感配置（请放在 GitHub Secrets，不要写进代码或 Variables）：
  DINGTALK_WEBHOOK       自定义机器人 Webhook 完整地址（含 access_token），必填
  DINGTALK_SECRET        机器人「加签」密钥，可选；开启加签时必须填写
  DINGTALK_AT_MOBILES    逗号分隔的手机号，可选；用于 @指定人
非敏感配置（可放在 GitHub Variables）：
  DINGTALK_ENABLED       设为 false/0/off 可临时关闭通知，默认开启
  DINGTALK_KEYWORD       机器人「自定义关键词」，可选；设置后自动加到消息开头
  DINGTALK_AT_ALL        设为 true 时 @所有人，默认 false
依赖：requests、icalendar（复用 bse_ipo_calendar 的抓取与排期逻辑）
"""

import argparse
import base64
import hashlib
import hmac
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote_plus, urlsplit

import requests

import bse_ipo_calendar as calendar

DINGTALK_TIMEOUT = 15              # 钉钉 Webhook 请求超时（秒）
DEFAULT_MAX_DELAY_MINUTES = 240    # 定时触发晚于计划超过该分钟数时，不补发过期提醒


def _env(name: str, default: str = "") -> str:
    """读取环境变量；空字符串按未配置处理。"""
    return (os.environ.get(name) or default).strip()


def _is_enabled() -> bool:
    return _env("DINGTALK_ENABLED", "true").lower() not in {"0", "false", "no", "off", "disabled"}


def _is_truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_mobiles(raw: str) -> list[str]:
    """解析逗号/分号/空白分隔的手机号，去重并保持顺序。"""
    result: list[str] = []
    for item in re.split(r"[,，;；\s]+", raw.strip()):
        if item and item not in result:
            result.append(item)
    return result


def sign_webhook(webhook: str, secret: str, timestamp_ms: int | None = None) -> str:
    """
    按钉钉自定义机器人「加签」规则生成最终请求地址。
    secret 为空时原样返回 Webhook。返回值含签名，禁止写入日志。
    """
    if not secret:
        return webhook
    ts = str(timestamp_ms if timestamp_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000))
    string_to_sign = f"{ts}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
    sign = quote_plus(base64.b64encode(digest))
    separator = "&" if "?" in webhook else "?"
    return f"{webhook}{separator}timestamp={ts}&sign={sign}"


def _mention_lines(at_mobiles: list[str], at_all: bool) -> list[str]:
    lines: list[str] = []
    if at_mobiles:
        lines.append(" ".join(f"@{mobile}" for mobile in at_mobiles))
    if at_all:
        lines.append("@所有人")
    return lines


def build_payload(content: str, at_mobiles: list[str], at_all: bool) -> dict:
    return {
        "msgtype": "text",
        "text": {"content": content},
        "at": {"atMobiles": at_mobiles, "isAtAll": at_all},
    }


def format_test_message(keyword: str, at_mobiles: list[str], at_all: bool) -> str:
    lines: list[str] = []
    if keyword:
        lines.append(f"【{keyword}】")
    lines.append("北交所打新钉钉通知测试")
    lines.append("配置正常。正式提醒会在 T 日 17:00、T+1 日 17:00、T+2 日 08:30（北京时间）发送。")
    lines.extend(_mention_lines(at_mobiles, at_all))
    return "\n".join(lines)


def format_due_message(due: list[dict], keyword: str, at_mobiles: list[str], at_all: bool) -> str:
    lines: list[str] = []
    if keyword:
        lines.append(f"【{keyword}】")
    lines.append(f"北交所打新提醒（{due[0]['when'].strftime('%Y-%m-%d %H:%M')}）")
    for item in due:
        lines.append("")
        lines.append(item["stock"])
        lines.append(item["message"])
    mentions = _mention_lines(at_mobiles, at_all)
    if mentions:
        lines.append("")
        lines.extend(mentions)
    return "\n".join(lines)


def _mask_mobiles(text: str, at_mobiles: list[str]) -> str:
    """日志脱敏：dry-run 打印消息时遮住手机号。"""
    for mobile in at_mobiles:
        masked = f"{mobile[:3]}****{mobile[-4:]}" if len(mobile) >= 8 else "****"
        text = text.replace(mobile, masked)
    return text


def resolve_slot(cron: str | None, now_utc: datetime) -> datetime:
    """
    返回本次应处理的提醒时点（北京时间）。
    - 定时触发：按 cron 的分/时字段（UTC）取不晚于当前时间的最近一次计划时点，
      这样 GitHub Actions 排队延迟几分钟仍能对应到原定时点。
    - 手动触发：取当前北京时间之前最近的 08:30 或 17:00 时点。
    """
    if cron:
        parts = cron.split()
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            raise ValueError("不支持的 cron 表达式")
        minute, hour = int(parts[0]), int(parts[1])
        if minute > 59 or hour > 23:
            raise ValueError("不支持的 cron 表达式")
        candidate = now_utc.astimezone(timezone.utc).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if candidate > now_utc:
            candidate -= timedelta(days=1)
        return candidate.astimezone(calendar.TZ)

    local = now_utc.astimezone(calendar.TZ)
    today_slots = [
        local.replace(hour=8, minute=30, second=0, microsecond=0),
        local.replace(hour=17, minute=0, second=0, microsecond=0),
    ]
    past = [slot for slot in today_slots if slot <= local]
    if past:
        return max(past)
    return (local - timedelta(days=1)).replace(hour=17, minute=0, second=0, microsecond=0)


def collect_due_reminders(stocks: list[dict], trading_days: set, slot: datetime) -> list[dict]:
    """筛出提醒时点恰好等于 slot 的缴款/回款提醒。"""
    due: list[dict] = []
    for stock in stocks:
        purchase_day = calendar.to_date(stock.get("purchaseDate"))
        if not purchase_day:
            continue
        name = stock.get("stockName", "未知")
        code = calendar.pick_code(stock)
        for phase, day, at, message in calendar.reminder_schedule(stock, purchase_day, trading_days):
            when = datetime.combine(day, at, tzinfo=calendar.TZ)
            if when == slot:
                due.append({
                    "phase": phase,
                    "when": when,
                    "stock": f"{name}({code})",
                    "message": message,
                })
    due.sort(key=lambda item: (item["when"], item["stock"], item["phase"]))
    return due


def _redact(text: str, *sensitive_values: str) -> str:
    """从准备写入日志的文本中抹掉敏感值。"""
    for value in sensitive_values:
        if value:
            text = text.replace(value, "***")
    return text


def _webhook_token(webhook: str) -> str:
    """取出 Webhook 查询参数里的 access_token，仅用于日志脱敏，绝不输出。"""
    try:
        return (parse_qs(urlsplit(webhook).query).get("access_token") or [""])[0]
    except ValueError:
        return ""


def send_dingtalk(webhook: str, secret: str, payload: dict) -> bool:
    """发送钉钉消息；任何日志都不输出 Webhook、签名或密钥。"""
    url = sign_webhook(webhook, secret)
    try:
        resp = requests.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            timeout=DINGTALK_TIMEOUT,
        )
    except requests.RequestException as exc:
        # 不打印异常原文：requests 的异常信息可能包含带 access_token / sign 的完整 URL
        print(f"[错误] 钉钉 Webhook 请求异常：{type(exc).__name__}", file=sys.stderr)
        return False
    if resp.status_code != 200:
        print(f"[错误] 钉钉 Webhook 返回 HTTP {resp.status_code}", file=sys.stderr)
        return False
    try:
        data = resp.json()
    except ValueError:
        print("[错误] 钉钉 Webhook 返回了非 JSON 响应", file=sys.stderr)
        return False
    if data.get("errcode") != 0:
        errmsg = _redact(str(data.get("errmsg", "")), secret, webhook, _webhook_token(webhook))[:200]
        print(f"[错误] 钉钉 Webhook 拒绝消息：errcode={data.get('errcode')}, errmsg={errmsg}", file=sys.stderr)
        return False
    return True


def _load_due_reminders() -> tuple[list[dict], set]:
    session = requests.Session()
    session.headers.update(calendar.HEADERS)
    stocks = calendar.fetch_latest_stocks(session)
    if not stocks:
        raise ValueError("未抓取到任何新股数据")
    purchase_days = [
        day for day in (calendar.to_date(stock.get("purchaseDate")) for stock in stocks) if day
    ]
    trading_days = calendar.fetch_trading_days(session, purchase_days) if purchase_days else set()
    return stocks, trading_days


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="北交所打新钉钉通知")
    parser.add_argument("--mode", choices=("due", "test", "dry-run"), default=os.environ.get("NOTIFY_MODE", "due"))
    parser.add_argument("--cron", default=os.environ.get("NOTIFY_CRON", ""), help="定时触发时的 cron（UTC）")
    parser.add_argument("--now", default="", help="调试用：指定当前时间（ISO 8601，带时区）")
    parser.add_argument("--max-delay-minutes", type=int, default=DEFAULT_MAX_DELAY_MINUTES)
    args = parser.parse_args(argv)

    mode = args.mode
    dry_run = mode == "dry-run"
    if dry_run:
        mode = "due"

    if not dry_run and not _is_enabled():
        print("[跳过] 钉钉通知已关闭（DINGTALK_ENABLED=false）")
        return 0

    webhook = _env("DINGTALK_WEBHOOK")
    secret = _env("DINGTALK_SECRET")
    keyword = _env("DINGTALK_KEYWORD")
    at_mobiles = _parse_mobiles(_env("DINGTALK_AT_MOBILES"))
    at_all = _is_truthy(_env("DINGTALK_AT_ALL", "false"))

    if mode == "test":
        content = format_test_message(keyword, at_mobiles, at_all)
        if dry_run:
            print("[dry-run] 将发送以下钉钉测试消息（未实际调用 Webhook）：")
            print(_mask_mobiles(content, at_mobiles))
            return 0
        if not webhook:
            print("[错误] 未配置 DINGTALK_WEBHOOK，无法发送测试消息。", file=sys.stderr)
            return 1
        ok = send_dingtalk(webhook, secret, build_payload(content, at_mobiles, at_all))
        print("钉钉测试消息发送成功。" if ok else "[错误] 钉钉测试消息发送失败。", file=sys.stderr if not ok else sys.stdout)
        return 0 if ok else 1

    # mode == "due"
    if not dry_run and not webhook:
        print("[跳过] 未配置 DINGTALK_WEBHOOK，不发送钉钉提醒。")
        return 0

    now_utc = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    try:
        slot = resolve_slot(args.cron or None, now_utc)
    except ValueError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    delay = now_utc.astimezone(calendar.TZ) - slot
    if args.cron and delay > timedelta(minutes=args.max_delay_minutes):
        minutes = int(delay.total_seconds() // 60)
        print(f"[跳过] 本次运行比计划时点 {slot.strftime('%Y-%m-%d %H:%M')} 晚 {minutes} 分钟，超过 {args.max_delay_minutes} 分钟，不发送过期提醒。")
        return 0

    try:
        stocks, trading_days = _load_due_reminders()
    except requests.RequestException as exc:
        print(f"[错误] 数据请求失败：{type(exc).__name__}", file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError) as exc:
        print(f"[错误] 数据解析失败：{exc}", file=sys.stderr)
        return 1

    due = collect_due_reminders(stocks, trading_days, slot)
    if not due:
        print(f"{slot.strftime('%Y-%m-%d %H:%M')} 没有到期的缴款/回款提醒。")
        return 0

    content = format_due_message(due, keyword, at_mobiles, at_all)
    if dry_run:
        print(f"[dry-run] {slot.strftime('%Y-%m-%d %H:%M')} 应发送 {len(due)} 条钉钉提醒（未实际调用 Webhook）：")
        print(_mask_mobiles(content, at_mobiles))
        return 0

    ok = send_dingtalk(webhook, secret, build_payload(content, at_mobiles, at_all))
    if ok:
        print(f"钉钉提醒发送成功：{len(due)} 条（计划时点 {slot.strftime('%Y-%m-%d %H:%M')}）。")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
