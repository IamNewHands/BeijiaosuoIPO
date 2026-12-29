#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
北交所打新钉钉机器人通知。

在缴款/回款提醒到点时，通过一个或多个钉钉自定义机器人 Webhook 推送消息。
所有配置都从环境变量读取（GitHub Actions Secrets / Variables），脚本不会输出密钥。

推荐配置（多机器人，放 GitHub Secret）：
  DINGTALK_ROBOTS        JSON 数组；每个机器人可单独设置 webhook、secret、keyword、
                         atMobiles、atAll、enabled、name，字段说明见 README
单机器人兼容配置（未设置 DINGTALK_ROBOTS 时生效）：
  DINGTALK_WEBHOOK       自定义机器人 Webhook 完整地址（含 access_token），必填
  DINGTALK_SECRET        机器人「加签」密钥，可选；开启加签时必须填写
  DINGTALK_AT_MOBILES    逗号分隔的手机号，可选；用于 @指定人
通用非敏感配置（可放在 GitHub Variables）：
  DINGTALK_ENABLED       设为 false/0/off 可临时关闭全部通知，默认开启
  DINGTALK_KEYWORD       单机器人「自定义关键词」，可选；设置后自动加到消息开头
  DINGTALK_AT_ALL        单机器人设为 true 时 @所有人，默认 false
依赖：requests、icalendar（复用 bse_ipo_calendar 的抓取与排期逻辑）
"""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote_plus, urlsplit

import requests

import bse_ipo_calendar as calendar

DINGTALK_TIMEOUT = 15              # 钉钉 Webhook 请求超时（秒）
DEFAULT_MAX_DELAY_MINUTES = 240    # 定时触发晚于计划超过该分钟数时，不补发过期提醒
MAX_SEND_WORKERS = 8               # 多机器人并发发送的最大并发数
ROBOT_CONFIG_FIELDS = {"name", "webhook", "secret", "keyword", "atMobiles", "atAll", "enabled"}


@dataclass(frozen=True)
class DingTalkRobot:
    """一个钉钉机器人配置；Webhook 与加签密钥不进入 repr。"""

    index: int
    webhook: str = field(repr=False)
    secret: str = field(default="", repr=False)
    name: str = ""
    keyword: str = ""
    at_mobiles: tuple[str, ...] = ()
    at_all: bool = False

    @property
    def label(self) -> str:
        return f"机器人#{self.index}（{self.name}）" if self.name else f"机器人#{self.index}"


def _env(name: str, default: str = "") -> str:
    """读取环境变量；空字符串按未配置处理。"""
    return (os.environ.get(name) or default).strip()


def _is_enabled() -> bool:
    return _env("DINGTALK_ENABLED", "true").lower() not in {"0", "false", "no", "off", "disabled"}


def _is_truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _clean_name(value: str) -> str:
    """机器人名称只用于日志标识，去掉控制字符并限制长度。"""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()[:40]


def _parse_mobiles(raw: str) -> list[str]:
    """解析逗号/分号/空白分隔的手机号，去重并保持顺序。"""
    result: list[str] = []
    for item in re.split(r"[,，;；\s]+", raw.strip()):
        if item and item not in result:
            result.append(item)
    return result


def _parse_at_mobiles_value(value: object) -> tuple[str, ...]:
    """解析 JSON 机器人的 atMobiles：字符串数组，也兼容逗号分隔的字符串。"""
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(_parse_mobiles(value))
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        result: list[str] = []
        for item in value:
            for mobile in _parse_mobiles(item):
                if mobile not in result:
                    result.append(mobile)
        return tuple(result)
    raise ValueError("atMobiles 必须是字符串数组")


def parse_robots_json(raw: str) -> tuple[list[DingTalkRobot], list[str]]:
    """
    解析 DINGTALK_ROBOTS 的 JSON 数组。
    返回（启用的机器人列表，逐条配置错误）；错误信息只描述字段，不回显任何配置值。
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"DINGTALK_ROBOTS 不是合法 JSON（第 {exc.lineno} 行第 {exc.colno} 列）") from None
    if not isinstance(data, list):
        raise ValueError("DINGTALK_ROBOTS 必须是 JSON 数组")

    robots: list[DingTalkRobot] = []
    errors: list[str] = []
    for index, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            errors.append(f"机器人#{index}：配置必须是 JSON 对象")
            continue
        try:
            enabled = item.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValueError("enabled 必须是 true 或 false")
            if not enabled:
                continue
            if set(item) - ROBOT_CONFIG_FIELDS:
                raise ValueError("包含不支持的字段，仅支持 " + "、".join(sorted(ROBOT_CONFIG_FIELDS)))
            webhook_raw = item.get("webhook")
            if not isinstance(webhook_raw, str) or not webhook_raw.strip():
                raise ValueError("webhook 必须是非空字符串")
            secret_raw = item.get("secret", "")
            if not isinstance(secret_raw, str):
                raise ValueError("secret 必须是字符串")
            keyword_raw = item.get("keyword", "")
            if not isinstance(keyword_raw, str):
                raise ValueError("keyword 必须是字符串")
            at_all = item.get("atAll", False)
            if not isinstance(at_all, bool):
                raise ValueError("atAll 必须是 true 或 false")
            name_raw = item.get("name", "")
            if not isinstance(name_raw, str):
                raise ValueError("name 必须是字符串")
            at_mobiles = _parse_at_mobiles_value(item.get("atMobiles"))
        except ValueError as exc:
            errors.append(f"机器人#{index}：{exc}")
            continue
        robots.append(DingTalkRobot(
            index=index,
            webhook=webhook_raw.strip(),
            secret=secret_raw.strip(),
            name=_clean_name(name_raw),
            keyword=keyword_raw.strip(),
            at_mobiles=at_mobiles,
            at_all=at_all,
        ))
    return robots, errors


def load_robots() -> tuple[list[DingTalkRobot], list[str]]:
    """
    读取机器人配置。
    DINGTALK_ROBOTS 一旦设置就优先使用；否则兼容旧的单机器人环境变量。
    """
    raw_robots = _env("DINGTALK_ROBOTS")
    if raw_robots:
        return parse_robots_json(raw_robots)
    webhook = _env("DINGTALK_WEBHOOK")
    if not webhook:
        return [], []
    return [DingTalkRobot(
        index=1,
        webhook=webhook,
        secret=_env("DINGTALK_SECRET"),
        keyword=_env("DINGTALK_KEYWORD"),
        at_mobiles=tuple(_parse_mobiles(_env("DINGTALK_AT_MOBILES"))),
        at_all=_is_truthy(_env("DINGTALK_AT_ALL", "false")),
    )], []


def _preview_robot() -> DingTalkRobot:
    """dry-run 且未配置机器人时，沿用旧的全局关键词/@配置做通用预览。"""
    return DingTalkRobot(
        index=0,
        webhook="",
        keyword=_env("DINGTALK_KEYWORD"),
        at_mobiles=tuple(_parse_mobiles(_env("DINGTALK_AT_MOBILES"))),
        at_all=_is_truthy(_env("DINGTALK_AT_ALL", "false")),
    )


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


def _query_param(url: str, name: str) -> str:
    """取出 URL 查询参数，仅用于日志脱敏，绝不输出。"""
    try:
        return (parse_qs(urlsplit(url).query).get(name) or [""])[0]
    except ValueError:
        return ""


def _raw_query_param(url: str, name: str) -> str:
    """取出 URL 中未经解码的查询参数，仅用于日志脱敏。"""
    try:
        query = urlsplit(url).query
    except ValueError:
        return ""
    for part in query.split("&"):
        key, _, value = part.partition("=")
        if key == name:
            return value
    return ""


def _webhook_token(webhook: str) -> str:
    """取出 Webhook 查询参数里的 access_token，仅用于日志脱敏，绝不输出。"""
    return _query_param(webhook, "access_token")


def _sensitive_values(robots: list[DingTalkRobot]) -> tuple[str, ...]:
    """收集全部机器人的敏感值，用于互相之间也能脱敏错误响应。"""
    values: list[str] = []
    for robot in robots:
        for value in (robot.webhook, robot.secret, _webhook_token(robot.webhook), *robot.at_mobiles):
            if value and value not in values:
                values.append(value)
    return tuple(values)


def send_dingtalk(
    webhook: str,
    secret: str,
    payload: dict,
    *,
    label: str = "钉钉机器人",
    redact_values: tuple[str, ...] = (),
) -> bool:
    """向单个钉钉机器人发送消息；任何日志都不输出 Webhook、签名或密钥。"""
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
        print(f"[错误] {label} Webhook 请求异常：{type(exc).__name__}", file=sys.stderr)
        return False
    if resp.status_code != 200:
        print(f"[错误] {label} Webhook 返回 HTTP {resp.status_code}", file=sys.stderr)
        return False
    try:
        data = resp.json()
    except ValueError:
        print(f"[错误] {label} Webhook 返回了非 JSON 响应", file=sys.stderr)
        return False
    if not isinstance(data, dict):
        print(f"[错误] {label} Webhook 返回了非对象 JSON 响应", file=sys.stderr)
        return False
    if data.get("errcode") != 0:
        errmsg = _redact(
            str(data.get("errmsg", "")),
            url,
            webhook,
            secret,
            _webhook_token(webhook),
            _raw_query_param(url, "sign"),
            _query_param(url, "sign"),
            *redact_values,
        )[:200]
        print(f"[错误] {label} Webhook 拒绝消息：errcode={data.get('errcode')}, errmsg={errmsg}", file=sys.stderr)
        return False
    return True


def _send_robot(robot: DingTalkRobot, content: str, redact_values: tuple[str, ...]) -> bool:
    payload = build_payload(content, list(robot.at_mobiles), robot.at_all)
    try:
        return send_dingtalk(
            robot.webhook,
            robot.secret,
            payload,
            label=robot.label,
            redact_values=redact_values,
        )
    except Exception as exc:
        # 单个机器人出现意外异常也不能中断其他机器人的发送；不输出异常原文。
        print(f"[错误] {robot.label} 发送异常：{type(exc).__name__}", file=sys.stderr)
        return False


def broadcast_dingtalk(robots: list[DingTalkRobot], contents: list[str]) -> list[bool]:
    """并发向多个机器人发送各自的消息；单个失败只影响该机器人，不中断其他机器人。"""
    if len(robots) != len(contents):
        raise ValueError("机器人数量与消息数量不一致")
    if not robots:
        return []
    redact_values = _sensitive_values(robots)

    def task(pair: tuple[DingTalkRobot, str]) -> bool:
        return _send_robot(pair[0], pair[1], redact_values)

    workers = min(MAX_SEND_WORKERS, len(robots))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dingtalk") as executor:
        return list(executor.map(task, zip(robots, contents)))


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


def _preview_due(due: list[dict], robots: list[DingTalkRobot], has_config_errors: bool) -> int:
    """dry-run：按机器人各自的 keyword/@ 配置预览消息，手机号打码，不调用 Webhook。"""
    targets = robots or [_preview_robot()]
    mobiles: list[str] = []
    grouped: dict[str, list[str]] = {}
    for robot in targets:
        content = format_due_message(due, robot.keyword, list(robot.at_mobiles), robot.at_all)
        label = robot.label if robots else "通用预览"
        grouped.setdefault(content, []).append(label)
        for mobile in robot.at_mobiles:
            if mobile not in mobiles:
                mobiles.append(mobile)

    slot_text = due[0]["when"].strftime("%Y-%m-%d %H:%M")
    if robots:
        print(f"[dry-run] {slot_text} 应发送 {len(due)} 条钉钉提醒到 {len(robots)} 个机器人（未实际调用 Webhook）：")
    else:
        print(f"[dry-run] {slot_text} 应发送 {len(due)} 条钉钉提醒（当前未配置可用机器人，仅通用预览，未实际调用 Webhook）：")
    for content, labels in grouped.items():
        if robots:
            print(f"--- {'、'.join(labels)} ---")
        print(_mask_mobiles(content, mobiles))
    return 1 if has_config_errors else 0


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

    try:
        robots, config_errors = load_robots()
    except ValueError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    for error in config_errors:
        print(f"[配置错误] {error}", file=sys.stderr)
    has_config_errors = bool(config_errors)

    if mode == "test":
        if not robots:
            print("[错误] 没有可用的钉钉机器人配置，无法发送测试消息。", file=sys.stderr)
            return 1
        contents = [
            format_test_message(robot.keyword, list(robot.at_mobiles), robot.at_all)
            for robot in robots
        ]
        results = broadcast_dingtalk(robots, contents)
        ok_count = sum(results)
        for robot, ok in zip(robots, results):
            if ok:
                print(f"[成功] {robot.label} 测试消息已发送。")
        if ok_count == len(robots):
            print(f"钉钉测试消息发送成功：{ok_count}/{len(robots)} 个机器人。")
        else:
            print(f"[错误] 钉钉测试消息未全部发送成功：成功 {ok_count}/{len(robots)} 个机器人。", file=sys.stderr)
        return 0 if ok_count == len(robots) and not has_config_errors else 1

    # mode == "due"（含 dry-run）
    if not dry_run and not robots:
        if has_config_errors:
            print("[错误] 没有可用的钉钉机器人配置，请修正上述配置错误。", file=sys.stderr)
            return 1
        print("[跳过] 未配置可用的钉钉机器人，不发送钉钉提醒。")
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
        return 1 if has_config_errors else 0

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
        return 1 if has_config_errors else 0

    if dry_run:
        return _preview_due(due, robots, has_config_errors)

    contents = [
        format_due_message(due, robot.keyword, list(robot.at_mobiles), robot.at_all)
        for robot in robots
    ]
    results = broadcast_dingtalk(robots, contents)
    ok_count = sum(results)
    for robot, ok in zip(robots, results):
        if ok:
            print(f"[成功] {robot.label} 提醒已提交。")
    slot_text = slot.strftime("%Y-%m-%d %H:%M")
    if ok_count == len(robots):
        print(f"钉钉提醒发送成功：{len(due)} 条提醒已推送到 {len(robots)} 个机器人（计划时点 {slot_text}）。")
    else:
        print(f"[错误] 钉钉提醒未全部发送成功：成功 {ok_count}/{len(robots)} 个机器人（计划时点 {slot_text}）。", file=sys.stderr)
    return 0 if ok_count == len(robots) and not has_config_errors else 1


if __name__ == "__main__":
    sys.exit(main())
