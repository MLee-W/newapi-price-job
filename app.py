#!/usr/bin/env python3
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import math
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


ROOT = Path(__file__).resolve().parent
load_env_file(ROOT / ".env")

APP_NAME = "分组价格监控后台"
DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))
DB_PATH = Path(os.getenv("DB_PATH", DATA_DIR / "monitor.db"))
LEGACY_SCRIPT = ROOT / "mofang_ratio_monitor.sh"
TZ = timezone(timedelta(hours=int(os.getenv("TZ_OFFSET_HOURS", "8"))))

RUN_LOCK = threading.Lock()
SCHEDULER_STATE = {"next_run_at": None, "last_tick": 0.0}


def now() -> datetime:
    return datetime.now(TZ)


def now_text() -> str:
    return now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def db() -> sqlite3.Connection:
    ensure_data_dir()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 260000)
    return f"pbkdf2_sha256${salt}${base64.b64encode(digest).decode('ascii')}"


def verify_password(password: str, stored: str) -> bool:
    try:
        method, salt, digest = stored.split("$", 2)
    except ValueError:
        return False
    if method != "pbkdf2_sha256":
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def parse_legacy_script() -> dict[str, str]:
    if not LEGACY_SCRIPT.exists():
        return {}
    text = LEGACY_SCRIPT.read_text(encoding="utf-8", errors="ignore")
    values: dict[str, str] = {}
    for key, value in re.findall(r'^([A-Z0-9_]+)="([^"]*)"', text, re.M):
        values[key] = value
    return values


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, "" if value is None else str(value)),
    )


def init_db() -> None:
    ensure_data_dir()
    legacy = parse_legacy_script()
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS platforms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                groups_url TEXT NOT NULL DEFAULT '',
                option_url TEXT NOT NULL DEFAULT '',
                option_key TEXT NOT NULL DEFAULT 'GroupRatio',
                auth_header TEXT NOT NULL DEFAULT 'Authorization',
                token_scheme TEXT NOT NULL DEFAULT 'bearer',
                token TEXT NOT NULL DEFAULT '',
                user_header TEXT NOT NULL DEFAULT 'New-Api-User',
                user_id TEXT NOT NULL DEFAULT '',
                timeout_seconds INTEGER NOT NULL DEFAULT 30,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                source_platform_id INTEGER NOT NULL REFERENCES platforms(id) ON DELETE CASCADE,
                source_group TEXT NOT NULL,
                target_platform_id INTEGER NOT NULL REFERENCES platforms(id) ON DELETE CASCADE,
                target_group TEXT NOT NULL,
                markup REAL NOT NULL DEFAULT 0,
                step REAL NOT NULL DEFAULT 0.05,
                rounding TEXT NOT NULL DEFAULT 'ceil',
                notice_enabled INTEGER NOT NULL DEFAULT 0,
                notice_mode TEXT NOT NULL DEFAULT 'replace',
                notice_text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS run_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                status TEXT NOT NULL,
                dry_run INTEGER NOT NULL,
                changed_count INTEGER NOT NULL DEFAULT 0,
                summary TEXT NOT NULL,
                details TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                level TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                run_id INTEGER
            );
            """
        )
        existing_rule_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(rules)").fetchall()
        }
        if "notice_enabled" not in existing_rule_columns:
            conn.execute("ALTER TABLE rules ADD COLUMN notice_enabled INTEGER NOT NULL DEFAULT 0")
        if "notice_mode" not in existing_rule_columns:
            conn.execute("ALTER TABLE rules ADD COLUMN notice_mode TEXT NOT NULL DEFAULT 'replace'")
        if "notice_text" not in existing_rule_columns:
            conn.execute("ALTER TABLE rules ADD COLUMN notice_text TEXT NOT NULL DEFAULT ''")
        conn.execute("UPDATE platforms SET name='模方上游' WHERE name='魔方上游'")

        defaults = {
            "secret_key": os.getenv("SECRET_KEY") or secrets.token_urlsafe(32),
            "scheduler_enabled": os.getenv("SCHEDULER_ENABLED", "1"),
            "interval_seconds": os.getenv("INTERVAL_SECONDS", "300"),
            "mail_enabled": os.getenv("MAIL_ENABLED", "1"),
            "smtp_host": os.getenv("SMTP_HOST", legacy.get("SMTP_HOST", "")),
            "smtp_port": os.getenv("SMTP_PORT", legacy.get("SMTP_PORT", "587")),
            "smtp_user": os.getenv("SMTP_USER", legacy.get("SMTP_USER", "")),
            "smtp_pass": os.getenv("SMTP_PASS", legacy.get("SMTP_PASS", "")),
            "mail_from": os.getenv("MAIL_FROM", legacy.get("MAIL_FROM", "")),
            "mail_to": os.getenv("MAIL_TO", legacy.get("MAIL_TO", "")),
            "mail_subject": os.getenv("MAIL_SUBJECT", "分组倍率监控与自动调价提醒"),
        }
        for key, value in defaults.items():
            if not conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
                set_setting(conn, key, value)

        admin_user_env = os.getenv("ADMIN_USER", "").strip()
        admin_password_env = os.getenv("ADMIN_PASSWORD", "").strip()
        admin_hash_row = conn.execute("SELECT value FROM settings WHERE key='admin_password_hash'").fetchone()
        admin_user = get_setting(conn, "admin_user", "admin")
        default_admin_detected = bool(
            admin_hash_row
            and admin_user == "admin"
            and verify_password("admin123", str(admin_hash_row["value"]))
        )
        if admin_user_env and admin_password_env:
            set_setting(conn, "admin_user", admin_user_env)
            set_setting(conn, "admin_password_hash", hash_password(admin_password_env))
            set_setting(conn, "setup_required", "0")
        elif not admin_hash_row or default_admin_detected:
            conn.execute("DELETE FROM settings WHERE key='admin_password_hash'")
            set_setting(conn, "admin_user", admin_user_env or "")
            set_setting(conn, "setup_required", "1")

        if not conn.execute("SELECT 1 FROM platforms LIMIT 1").fetchone():
            stamp = now_text()
            upstream_token = os.getenv("UPSTREAM_TOKEN", legacy.get("UPSTREAM_TOKEN", ""))
            local_token = os.getenv("LOCAL_ADMIN_TOKEN", legacy.get("LOCAL_ADMIN_TOKEN", ""))
            upstream = conn.execute(
                """
                INSERT INTO platforms
                (name, enabled, groups_url, option_url, option_key, auth_header, token_scheme, token,
                 user_header, user_id, timeout_seconds, created_at, updated_at)
                VALUES (?, 1, ?, '', 'GroupRatio', 'Authorization', 'bearer', ?,
                        'New-Api-User', ?, 30, ?, ?)
                """,
                (
                    "模方上游",
                    os.getenv("UPSTREAM_URL", legacy.get("UPSTREAM_URL", "https://aicodelink.top/api/user/self/groups")),
                    upstream_token,
                    os.getenv("UPSTREAM_USER_ID", legacy.get("UPSTREAM_USER_ID", "")),
                    stamp,
                    stamp,
                ),
            ).lastrowid
            local = conn.execute(
                """
                INSERT INTO platforms
                (name, enabled, groups_url, option_url, option_key, auth_header, token_scheme, token,
                 user_header, user_id, timeout_seconds, created_at, updated_at)
                VALUES (?, 1, '', ?, 'GroupRatio', 'Authorization', 'raw', ?,
                        'New-Api-User', ?, 60, ?, ?)
                """,
                (
                    "本地平台",
                    os.getenv("LOCAL_OPTION_URL", legacy.get("LOCAL_OPTION_URL", "https://api.mofbox.top/api/option/")),
                    local_token,
                    os.getenv("LOCAL_ADMIN_USER_ID", legacy.get("LOCAL_ADMIN_USER_ID", "")),
                    stamp,
                    stamp,
                ),
            ).lastrowid
            conn.executemany(
                """
                INSERT INTO rules
                (name, enabled, source_platform_id, source_group, target_platform_id, target_group,
                 markup, step, rounding, created_at, updated_at)
                VALUES (?, 1, ?, ?, ?, ?, ?, 0.05, 'ceil', ?, ?)
                """,
                [
                    ("codex 低价渠道", upstream, "codex", local, "codex-低价渠道", 0.30, stamp, stamp),
                    ("codex 稳定渠道", upstream, "codex-稳", local, "codex-稳定渠道", 0.35, stamp, stamp),
                ],
            )


def ceil_to_step(value: float, step: float) -> float:
    return round(math.ceil((value - 1e-12) / step) * step, 4)


def floor_to_step(value: float, step: float) -> float:
    return round(math.floor((value + 1e-12) / step) * step, 4)


def round_to_step(value: float, step: float, mode: str) -> float:
    if step <= 0:
        return round(value, 4)
    if mode == "floor":
        return floor_to_step(value, step)
    if mode == "round":
        return round(round(value / step) * step, 4)
    return ceil_to_step(value, step)


def platform_headers(platform: sqlite3.Row, json_body: bool = False) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Cache-Control": "no-store",
    }
    token = platform["token"].strip()
    if token:
        if platform["token_scheme"] == "bearer":
            token = f"Bearer {token}"
        headers[platform["auth_header"] or "Authorization"] = token
    user_id = platform["user_id"].strip()
    if user_id and platform["user_header"]:
        headers[platform["user_header"]] = user_id
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def http_json(method: str, url: str, headers: dict[str, str], body: Any = None, timeout: int = 30) -> Any:
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} HTTP {exc.code}: {detail[:1000]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{method} {url} 网络错误: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{method} {url} 返回内容不是 JSON") from exc


def fetch_groups(platform: sqlite3.Row) -> dict[str, dict[str, Any]]:
    if not platform["groups_url"]:
        raise RuntimeError(f"平台 {platform['name']} 未配置分组接口 URL")
    payload = http_json(
        "GET",
        platform["groups_url"],
        platform_headers(platform),
        timeout=int(platform["timeout_seconds"] or 30),
    )
    if isinstance(payload, dict) and payload.get("success") is False:
        raise RuntimeError(f"平台 {platform['name']} 返回 success=false: {payload}")
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(data, dict):
        raise RuntimeError(f"平台 {platform['name']} 分组数据格式不是对象")
    return data


def fetch_group_ratio(platform: sqlite3.Row) -> dict[str, Any]:
    if not platform["option_url"]:
        raise RuntimeError(f"平台 {platform['name']} 未配置配置接口 URL")
    payload = http_json(
        "GET",
        platform["option_url"],
        platform_headers(platform),
        timeout=int(platform["timeout_seconds"] or 30),
    )
    if isinstance(payload, dict) and payload.get("success") is False:
        raise RuntimeError(f"平台 {platform['name']} 返回 success=false: {payload}")
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        raise RuntimeError(f"平台 {platform['name']} 配置数据格式不是列表")
    for item in data:
        if isinstance(item, dict) and item.get("key") == platform["option_key"]:
            value = item.get("value", "{}")
            parsed = json.loads(value) if isinstance(value, str) else value
            if not isinstance(parsed, dict):
                raise RuntimeError(f"平台 {platform['name']} 的 {platform['option_key']} 不是 JSON 对象")
            return parsed
    raise RuntimeError(f"平台 {platform['name']} 未找到 {platform['option_key']} 配置")


def fetch_option_value(platform: sqlite3.Row, key: str, default: str = "") -> str:
    if not platform["option_url"]:
        raise RuntimeError(f"平台 {platform['name']} 未配置配置接口 URL")
    payload = http_json(
        "GET",
        platform["option_url"],
        platform_headers(platform),
        timeout=int(platform["timeout_seconds"] or 30),
    )
    if isinstance(payload, dict) and payload.get("success") is False:
        raise RuntimeError(f"平台 {platform['name']} 返回 success=false: {payload}")
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        raise RuntimeError(f"平台 {platform['name']} 配置数据格式不是列表")
    for item in data:
        if isinstance(item, dict) and item.get("key") == key:
            return str(item.get("value", default))
    return default


def update_option_value(platform: sqlite3.Row, key: str, value: str) -> None:
    payload = http_json(
        "PUT",
        platform["option_url"],
        platform_headers(platform, json_body=True),
        {"key": key, "value": value},
        timeout=int(platform["timeout_seconds"] or 30),
    )
    if isinstance(payload, dict) and payload.get("success") is False:
        raise RuntimeError(f"平台 {platform['name']} 更新 {key} 失败: {payload}")


def update_group_ratio(platform: sqlite3.Row, group_ratio: dict[str, Any]) -> None:
    update_option_value(
        platform,
        platform["option_key"],
        json.dumps(group_ratio, ensure_ascii=False, indent=2),
    )


def build_notice_value(current: str, text: str, mode: str) -> str:
    if mode == "prepend":
        return current if current.startswith(text) else text + current
    if mode == "append":
        return current if current.endswith(text) else current + text
    return text


def fmt_ratio(value: Any) -> str:
    try:
        return f"{float(value):.4f}".rstrip("0").rstrip(".")
    except Exception:
        return str(value)


def render_notice_template(template: str, current_vars: dict[str, Any], global_vars: dict[str, Any]) -> str:
    values = {key: fmt_ratio(value) for key, value in global_vars.items()}
    values.update({key: fmt_ratio(value) for key, value in current_vars.items()})

    def replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        return values.get(key, match.group(0))

    return re.sub(r"\{([^{}]+)\}", replace, template)


def state_get(conn: sqlite3.Connection, key: str) -> Any:
    row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else None


def state_set(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO state(key, value, updated_at) VALUES(?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, json.dumps(value, ensure_ascii=False), now_text()),
    )


def send_mail(conn: sqlite3.Connection, subject: str, body: str) -> str:
    host = get_setting(conn, "smtp_host")
    port = int(get_setting(conn, "smtp_port", "587") or "587")
    user = get_setting(conn, "smtp_user")
    password = get_setting(conn, "smtp_pass")
    mail_from = get_setting(conn, "mail_from", user)
    mail_to = get_setting(conn, "mail_to")
    if not host or not mail_to:
        raise RuntimeError("邮件未配置 SMTP_HOST 或 MAIL_TO")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = mail_from
    msg["To"] = mail_to
    msg.set_content(body)

    def send_ssl(target_port: int) -> str:
        with smtplib.SMTP_SSL(host, target_port, context=ssl.create_default_context(), timeout=30) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
        return f"{target_port} SSL"

    def send_starttls(target_port: int) -> str:
        with smtplib.SMTP(host, target_port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
        return f"{target_port} STARTTLS"

    attempts: list[str] = []
    if port == 465:
        try:
            return send_ssl(465)
        except Exception as exc:
            attempts.append(f"465 SSL: {exc}")
    else:
        try:
            return send_starttls(port)
        except Exception as exc:
            attempts.append(f"{port} STARTTLS: {exc}")
        try:
            with smtplib.SMTP_SSL(host, 465, context=ssl.create_default_context(), timeout=30) as smtp:
                if user:
                    smtp.login(user, password)
                smtp.send_message(msg)
            return "465 SSL"
        except Exception as exc:
            attempts.append(f"465 SSL: {exc}")

    raise RuntimeError("邮件发送失败；" + "；".join(attempts))


def run_monitor(dry_run: bool = False, triggered_by: str = "manual") -> int:
    if not RUN_LOCK.acquire(blocking=False):
        raise RuntimeError("已有监控任务正在执行")
    started = now_text()
    details: list[str] = [f"触发方式: {triggered_by}", f"预演模式: {'是' if dry_run else '否'}"]
    messages: list[str] = []
    mail_error: str | None = None
    changed_count = 0
    status = "success"
    summary = "无变化"
    run_id = 0
    try:
        with db() as conn:
            rules = conn.execute(
                """
                SELECT r.*,
                       sp.name AS source_name, sp.enabled AS source_enabled,
                       tp.name AS target_name, tp.enabled AS target_enabled
                FROM rules r
                JOIN platforms sp ON sp.id = r.source_platform_id
                JOIN platforms tp ON tp.id = r.target_platform_id
                WHERE r.enabled = 1
                ORDER BY r.id
                """
            ).fetchall()
            if not rules:
                raise RuntimeError("没有启用的监控规则")

            platforms = {
                row["id"]: row
                for row in conn.execute("SELECT * FROM platforms WHERE enabled=1").fetchall()
            }
            group_cache: dict[int, dict[str, dict[str, Any]]] = {}
            target_cache: dict[int, dict[str, Any]] = {}
            notice_cache: dict[int, str] = {}
            notice_updates: dict[int, str] = {}
            notice_jobs: list[tuple[sqlite3.Row, sqlite3.Row, dict[str, Any]]] = []
            notice_vars: dict[str, Any] = {}
            touched_targets: set[int] = set()

            for rule in rules:
                if rule["source_platform_id"] not in platforms:
                    raise RuntimeError(f"规则 {rule['name']} 的上游平台未启用")
                if rule["target_platform_id"] not in platforms:
                    raise RuntimeError(f"规则 {rule['name']} 的目标平台未启用")

                source = platforms[rule["source_platform_id"]]
                target = platforms[rule["target_platform_id"]]
                if source["id"] not in group_cache:
                    group_cache[source["id"]] = fetch_groups(source)
                    details.append(f"已获取上游分组: {source['name']}")
                if target["id"] not in target_cache:
                    target_cache[target["id"]] = fetch_group_ratio(target)
                    details.append(f"已获取目标配置: {target['name']} / {target['option_key']}")

                item = group_cache[source["id"]].get(rule["source_group"])
                if not isinstance(item, dict) or "ratio" not in item:
                    raise RuntimeError(f"规则 {rule['name']} 未找到上游分组 {rule['source_group']} 或 ratio")

                upstream_ratio = float(item["ratio"])
                desc = str(item.get("desc", ""))
                state_key = f"upstream:{source['id']}:{rule['source_group']}"
                old_state = state_get(conn, state_key)
                if old_state:
                    old_ratio = float(old_state.get("ratio", 0))
                    if old_ratio != upstream_ratio:
                        delta = upstream_ratio - old_ratio
                        pct = (delta / old_ratio * 100) if old_ratio else 0
                        messages.append(
                            f"[上游倍率变化] {source['name']} / {rule['source_group']}: "
                            f"{old_ratio} -> {upstream_ratio} ({delta:+.4g}, {pct:+.2f}%)"
                        )

                target_ratio = round_to_step(
                    upstream_ratio + float(rule["markup"]),
                    float(rule["step"]),
                    rule["rounding"],
                )
                current_notice_vars = {
                    "rule_name": rule["name"],
                    "source_platform": source["name"],
                    "source_group": rule["source_group"],
                    "target_platform": target["name"],
                    "target_group": rule["target_group"],
                    "upstream_ratio": upstream_ratio,
                    "source_ratio": upstream_ratio,
                    "target_ratio": target_ratio,
                    "ratio": target_ratio,
                    "old_target_ratio": float(target_cache[target["id"]].get(rule["target_group"], 0)),
                    "markup": float(rule["markup"]),
                    "step": float(rule["step"]),
                }
                notice_vars.update({
                    f"ratio:{rule['target_group']}": target_ratio,
                    f"target_ratio:{rule['target_group']}": target_ratio,
                    f"price:{rule['target_group']}": target_ratio,
                    f"upstream:{rule['source_group']}": upstream_ratio,
                    f"source:{rule['source_group']}": upstream_ratio,
                    f"rule:{rule['name']}": target_ratio,
                })
                group_ratio = target_cache[target["id"]]
                old_local_ratio = float(group_ratio.get(rule["target_group"], 0))
                if old_local_ratio != target_ratio:
                    group_ratio[rule["target_group"]] = target_ratio
                    touched_targets.add(target["id"])
                    changed_count += 1
                    messages.append(
                        f"[本地倍率调整] {target['name']} / {rule['target_group']}: "
                        f"{old_local_ratio} -> {target_ratio} "
                        f"({source['name']} / {rule['source_group']}={upstream_ratio} + {rule['markup']})"
                    )
                else:
                    details.append(
                        f"{target['name']} / {rule['target_group']}: 当前 {old_local_ratio}, 目标 {target_ratio}, 无需调整"
                    )

                if int(rule["notice_enabled"] or 0) and str(rule["notice_text"]).strip():
                    notice_jobs.append((rule, target, current_notice_vars))

                if not dry_run:
                    state_set(conn, state_key, {"ratio": upstream_ratio, "desc": desc})

            for rule, target, current_notice_vars in notice_jobs:
                    target_id = int(target["id"])
                    current_notice = notice_updates.get(target_id)
                    if current_notice is None:
                        if target_id not in notice_cache:
                            notice_cache[target_id] = fetch_option_value(target, "Notice", "")
                        current_notice = notice_cache[target_id]
                    rendered_notice = render_notice_template(
                        str(rule["notice_text"]),
                        current_notice_vars,
                        notice_vars,
                    )
                    next_notice = build_notice_value(
                        current_notice,
                        rendered_notice,
                        str(rule["notice_mode"] or "replace"),
                    )
                    if next_notice != current_notice:
                        notice_updates[target_id] = next_notice
                        messages.append(f"[平台公告调整] {target['name']} / Notice 按规则 {rule['name']} 更新")
                    else:
                        details.append(f"{target['name']} / Notice: 规则 {rule['name']} 无需调整")

            if touched_targets:
                if dry_run:
                    details.append("预演模式已跳过 PUT 更新")
                else:
                    for target_id in sorted(touched_targets):
                        update_group_ratio(platforms[target_id], target_cache[target_id])
                        details.append(f"已更新目标平台: {platforms[target_id]['name']}")

            if notice_updates:
                if dry_run:
                    details.append("预演模式已跳过 Notice 更新")
                else:
                    for target_id in sorted(notice_updates):
                        update_option_value(platforms[target_id], "Notice", notice_updates[target_id])
                        details.append(f"已更新平台公告: {platforms[target_id]['name']} / Notice")

            if messages:
                summary = f"{len(messages)} 条变更，{changed_count} 个本地分组调整"
                if not dry_run and get_setting(conn, "mail_enabled", "1") == "1":
                    try:
                        method = send_mail(conn, get_setting(conn, "mail_subject", "分组倍率监控提醒"), "\n".join(messages))
                        details.append(f"邮件提醒已发送: {method}")
                    except Exception as exc:
                        mail_error = str(exc)
                        details.append(f"邮件提醒发送失败，不影响本次同步结果: {mail_error}")
            else:
                summary = "上游倍率无变化，本地倍率无需调整"

            finished = now_text()
            cur = conn.execute(
                """
                INSERT INTO run_logs(started_at, finished_at, status, dry_run, changed_count, summary, details)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (started, finished, status, int(dry_run), changed_count, summary, "\n".join(details + messages)),
            )
            run_id = int(cur.lastrowid)
            if messages:
                conn.execute(
                    "INSERT INTO events(created_at, level, title, body, run_id) VALUES (?, ?, ?, ?, ?)",
                    (finished, "info", summary, "\n".join(messages), run_id),
                )
            if mail_error:
                conn.execute(
                    "INSERT INTO events(created_at, level, title, body, run_id) VALUES (?, ?, ?, ?, ?)",
                    (finished, "warn", "邮件提醒发送失败", mail_error, run_id),
                )
            return run_id
    except Exception as exc:
        status = "failed"
        summary = str(exc)
        details.append(traceback.format_exc())
        with db() as conn:
            cur = conn.execute(
                """
                INSERT INTO run_logs(started_at, finished_at, status, dry_run, changed_count, summary, details)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (started, now_text(), status, int(dry_run), changed_count, summary, "\n".join(details)),
            )
            run_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO events(created_at, level, title, body, run_id) VALUES (?, ?, ?, ?, ?)",
                (now_text(), "error", "监控任务失败", summary, run_id),
            )
        raise
    finally:
        RUN_LOCK.release()


def scheduler_loop() -> None:
    while True:
        try:
            with db() as conn:
                enabled = get_setting(conn, "scheduler_enabled", "1") == "1"
                interval = max(30, int(get_setting(conn, "interval_seconds", "300") or "300"))
            current = time.time()
            if not enabled:
                SCHEDULER_STATE["next_run_at"] = None
                time.sleep(5)
                continue
            if not SCHEDULER_STATE["next_run_at"]:
                SCHEDULER_STATE["next_run_at"] = current + interval
            if current >= float(SCHEDULER_STATE["next_run_at"]):
                try:
                    run_monitor(dry_run=False, triggered_by="scheduler")
                except Exception:
                    pass
                SCHEDULER_STATE["next_run_at"] = time.time() + interval
            time.sleep(3)
        except Exception:
            time.sleep(10)


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def checked(value: Any) -> str:
    return " checked" if str(value) in {"1", "true", "True", "on", "yes"} else ""


def option(value: str, label: str, selected: Any) -> str:
    return f'<option value="{esc(value)}"{" selected" if str(selected) == value else ""}>{esc(label)}</option>'


def signed_session(username: str, secret_key: str) -> str:
    exp = str(int(time.time()) + 86400 * 7)
    payload = f"{username}|{exp}"
    sig = hmac.new(secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}|{sig}".encode("utf-8")).decode("ascii")


def verify_session(cookie_value: str, secret_key: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(cookie_value.encode("ascii")).decode("utf-8")
        username, exp, sig = raw.rsplit("|", 2)
        payload = f"{username}|{exp}"
        expected = hmac.new(secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected) or int(exp) < int(time.time()):
            return None
        return username
    except Exception:
        return None


def page(title: str, body: str, active: str = "") -> str:
    nav = [
        ("/", "概览", "dashboard"),
        ("/platforms", "平台", "platforms"),
        ("/rules", "规则", "rules"),
        ("/settings", "设置", "settings"),
        ("/logs", "日志", "logs"),
        ("/help", "使用帮助", "help"),
    ]
    nav_html = "".join(
        f'<a class="{"active" if key == active else ""}" href="{href}">{label}</a>'
        for href, label, key in nav
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(title)} - {APP_NAME}</title>
  <style>
    :root {{
      color-scheme: light;
      --bg: #f6f7f9;
      --panel: #ffffff;
      --text: #1f2937;
      --muted: #667085;
      --line: #d8dee8;
      --accent: #0f766e;
      --accent-dark: #0b5d57;
      --danger: #b42318;
      --warn: #b54708;
      --ok: #027a48;
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); }}
    header {{ background: #12201f; color: white; padding: 16px 28px; display: flex; align-items: center; justify-content: space-between; gap: 20px; }}
    header h1 {{ margin: 0; font-size: 18px; font-weight: 700; }}
    header .user {{ color: #c7d7d5; font-size: 13px; }}
    nav {{ background: #ffffff; border-bottom: 1px solid var(--line); padding: 0 28px; display: flex; gap: 4px; overflow-x: auto; }}
    nav a {{ color: #344054; text-decoration: none; padding: 13px 14px; border-bottom: 3px solid transparent; white-space: nowrap; font-size: 14px; }}
    nav a.active {{ border-color: var(--accent); color: var(--accent-dark); font-weight: 700; }}
    main {{ max-width: 1180px; margin: 24px auto 48px; padding: 0 18px; }}
    .grid {{ display: grid; gap: 16px; }}
    .grid.two {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    .grid.three {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }}
    .panel {{ background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 18px; }}
    .panel h2 {{ margin: 0 0 14px; font-size: 17px; }}
    .stat {{ display: grid; gap: 6px; }}
    .stat strong {{ font-size: 28px; }}
    .muted {{ color: var(--muted); font-size: 13px; }}
    table {{ width: 100%; border-collapse: collapse; background: white; border: 1px solid var(--line); border-radius: 8px; overflow: hidden; }}
    th, td {{ padding: 11px 12px; text-align: left; border-bottom: 1px solid var(--line); vertical-align: top; font-size: 14px; }}
    th {{ background: #f0f3f6; font-size: 12px; letter-spacing: .02em; color: #475467; }}
    tr:last-child td {{ border-bottom: 0; }}
    label {{ display: block; font-size: 13px; color: #344054; margin: 10px 0 6px; font-weight: 650; }}
    input, select, textarea {{ width: 100%; border: 1px solid #c7cfda; border-radius: 6px; padding: 9px 10px; font: inherit; background: white; color: var(--text); }}
    textarea {{ min-height: 86px; resize: vertical; }}
    .row {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }}
    .row.three {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }}
    .actions {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-top: 14px; }}
    .panel-head {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 14px; }}
    .panel-head h2 {{ margin: 0; }}
    .table-actions {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }}
    button, .button {{ appearance: none; border: 1px solid var(--accent); background: var(--accent); color: white; border-radius: 6px; padding: 9px 13px; font: inherit; font-weight: 700; cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; justify-content: center; min-height: 38px; }}
    button.secondary, .button.secondary {{ background: white; color: var(--accent-dark); }}
    button.small, .button.small {{ min-height: 32px; padding: 6px 10px; font-size: 13px; }}
    button.danger {{ background: white; border-color: #f3b6b1; color: var(--danger); }}
    form.inline {{ margin: 0; }}
    .switch-button {{ width: 48px; height: 26px; min-height: 26px; padding: 0; border-radius: 999px; border: 0; background: #98a2b3; position: relative; text-indent: -9999px; overflow: hidden; box-shadow: inset 0 0 0 1px rgba(15,23,42,.08); }}
    .switch-button::after {{ content: ""; position: absolute; top: 3px; left: 3px; width: 20px; height: 20px; border-radius: 50%; background: white; box-shadow: 0 1px 4px rgba(15,23,42,.25); transition: transform .18s ease; }}
    .switch-button.on {{ background: var(--accent); }}
    .switch-button.on::after {{ transform: translateX(22px); }}
    .switch-button:focus-visible {{ outline: 3px solid rgba(15,118,110,.25); outline-offset: 2px; }}
    .badge {{ display: inline-flex; border-radius: 999px; padding: 3px 9px; font-size: 12px; font-weight: 700; background: #e6f4f1; color: var(--accent-dark); }}
    .badge.off {{ background: #f2f4f7; color: #667085; }}
    .badge.error {{ background: #fee4e2; color: var(--danger); }}
    .badge.warn {{ background: #fff3cd; color: var(--warn); }}
    pre {{ white-space: pre-wrap; word-break: break-word; background: #101828; color: #e7edf5; border-radius: 8px; padding: 14px; overflow: auto; }}
    .flash {{ border-left: 4px solid var(--accent); background: #e6f4f1; padding: 10px 12px; border-radius: 6px; margin-bottom: 16px; }}
    .empty {{ color: var(--muted); padding: 18px; text-align: center; }}
    .modal {{ position: fixed; inset: 0; display: none; align-items: flex-start; justify-content: center; padding: 32px 16px; background: rgba(15, 23, 42, .45); z-index: 20; overflow-y: auto; }}
    .modal:target {{ display: flex; }}
    .modal-dialog {{ width: min(760px, 100%); max-height: calc(100vh - 64px); overflow: auto; background: white; border: 1px solid var(--line); border-radius: 8px; padding: 18px; box-shadow: 0 20px 50px rgba(15, 23, 42, .24); }}
    .modal-head {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }}
    .modal-head h2 {{ margin: 0; font-size: 17px; }}
    .modal-close {{ width: 34px; height: 34px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; color: #475467; text-decoration: none; font-size: 22px; line-height: 1; }}
    .modal-close:hover {{ background: #f2f4f7; }}
    .loading-overlay {{ position: fixed; inset: 0; display: none; align-items: center; justify-content: center; flex-direction: column; gap: 12px; background: rgba(246,247,249,.78); backdrop-filter: blur(2px); z-index: 50; color: #344054; font-weight: 700; }}
    body.is-loading .loading-overlay {{ display: flex; }}
    .spinner {{ width: 42px; height: 42px; border: 4px solid #c7d7d5; border-top-color: var(--accent); border-radius: 50%; animation: spin .8s linear infinite; }}
    .help-tabs {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }}
    .help-tabs a {{ border: 1px solid var(--line); background: white; color: #344054; border-radius: 6px; padding: 8px 12px; text-decoration: none; font-weight: 700; }}
    .help-tabs a.active {{ border-color: var(--accent); color: var(--accent-dark); background: #e6f4f1; }}
    .help-frame {{ width: 100%; min-height: calc(100vh - 240px); border: 1px solid var(--line); border-radius: 8px; background: white; }}
    @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
    @media (max-width: 760px) {{
      header {{ padding: 14px 16px; align-items: flex-start; flex-direction: column; }}
      nav {{ padding: 0 12px; }}
      .grid.two, .grid.three, .row, .row.three {{ grid-template-columns: 1fr; }}
      table {{ display: block; overflow-x: auto; }}
      .panel-head {{ align-items: stretch; flex-direction: column; }}
      .panel-head .button {{ width: 100%; }}
    }}
  </style>
</head>
<body>
  <header>
    <h1>{APP_NAME}</h1>
    <div class="user"><a href="/logout" style="color:#d8fffa;text-decoration:none">退出登录</a></div>
  </header>
  <nav>{nav_html}</nav>
  <main>{body}</main>
  <div class="loading-overlay" aria-live="polite"><div class="spinner"></div><div>正在执行，请稍候...</div></div>
  <script>
    document.addEventListener('submit', function (event) {{
      if (!event.target.matches('[data-loading]')) return;
      document.body.classList.add('is-loading');
      event.target.querySelectorAll('button').forEach(function (button) {{
        button.disabled = true;
      }});
    }});
  </script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "RatioMonitor/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}")

    def send_text(self, status: int, text: str, content_type: str = "text/html; charset=utf-8", headers: dict[str, str] | None = None) -> None:
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def parse_form(self) -> dict[str, str]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        data = urllib.parse.parse_qs(raw, keep_blank_values=True)
        return {key: values[-1] for key, values in data.items()}

    def current_user(self) -> str | None:
        cookie = self.headers.get("Cookie", "")
        cookies = {}
        for part in cookie.split(";"):
            if "=" in part:
                key, value = part.strip().split("=", 1)
                cookies[key] = value
        with db() as conn:
            secret_key = get_setting(conn, "secret_key")
        token = cookies.get("session", "")
        return verify_session(token, secret_key) if token else None

    def setup_required(self) -> bool:
        with db() as conn:
            return (
                get_setting(conn, "setup_required", "0") == "1"
                or not get_setting(conn, "admin_password_hash", "")
            )

    def require_auth(self) -> bool:
        if self.setup_required():
            self.redirect("/setup")
            return False
        if self.current_user():
            return True
        self.redirect("/login")
        return False

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path == "/setup":
            self.setup_page(query)
            return
        if path == "/login":
            if self.setup_required():
                self.redirect("/setup")
                return
            self.login_page(query)
            return
        if not self.require_auth():
            return
        if path.startswith("/docs/"):
            self.docs_asset(path)
            return
        routes = {
            "/": self.dashboard,
            "/platforms": self.platforms_page,
            "/rules": self.rules_page,
            "/settings": self.settings_page,
            "/logs": self.logs_page,
            "/help": self.help_page,
            "/logout": self.logout,
        }
        handler = routes.get(path)
        if handler:
            handler(query)
        else:
            self.send_text(404, page("未找到", "<div class='panel'>页面不存在</div>"))

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/setup":
            self.setup_submit()
            return
        if path == "/login":
            if self.setup_required():
                self.redirect("/setup")
                return
            self.login_submit()
            return
        if not self.require_auth():
            return
        routes = {
            "/run": self.run_submit,
            "/platforms/save": self.platform_save,
            "/platforms/toggle": self.platform_toggle,
            "/platforms/delete": self.platform_delete,
            "/rules/save": self.rule_save,
            "/rules/toggle": self.rule_toggle,
            "/rules/delete": self.rule_delete,
            "/settings/save": self.settings_save,
            "/settings/password": self.password_save,
            "/settings/test-mail": self.test_mail_submit,
        }
        handler = routes.get(path)
        if handler:
            handler()
        else:
            self.send_text(404, page("未找到", "<div class='panel'>接口不存在</div>"))

    def setup_page(self, query: dict[str, list[str]]) -> None:
        if not self.setup_required():
            self.redirect("/login")
            return
        msg = query.get("msg", [""])[0]
        with db() as conn:
            suggested_user = get_setting(conn, "admin_user", "") or os.getenv("ADMIN_USER", "") or "admin"
        body = f"""
        <main style="max-width:480px;margin:70px auto;padding:0 18px">
          <div class="panel">
            <h2>初始化管理员</h2>
            {'<div class="flash">' + esc(msg) + '</div>' if msg else ''}
            <form method="post" action="/setup">
              <label>管理员账号</label>
              <input name="username" value="{esc(suggested_user)}" autocomplete="username" autofocus required>
              <label>管理员密码</label>
              <input name="password" type="password" autocomplete="new-password" required minlength="8">
              <label>确认密码</label>
              <input name="password_confirm" type="password" autocomplete="new-password" required minlength="8">
              <div class="actions"><button>完成初始化</button></div>
              <p class="muted">首次部署需要自行设置管理员账号密码；也可以在 Docker 环境变量中设置 ADMIN_USER 和 ADMIN_PASSWORD 自动初始化。</p>
            </form>
          </div>
        </main>
        """
        html_doc = page("初始化", body).replace("<nav>", "<nav style=\"display:none\">")
        self.send_text(200, html_doc)

    def setup_submit(self) -> None:
        if not self.setup_required():
            self.redirect("/login")
            return
        form = self.parse_form()
        username = form.get("username", "").strip()
        password = form.get("password", "")
        password_confirm = form.get("password_confirm", "")
        if not username:
            self.redirect("/setup?msg=" + urllib.parse.quote("请填写管理员账号"))
            return
        if len(password) < 8:
            self.redirect("/setup?msg=" + urllib.parse.quote("密码至少需要 8 位"))
            return
        if password != password_confirm:
            self.redirect("/setup?msg=" + urllib.parse.quote("两次输入的密码不一致"))
            return
        with db() as conn:
            set_setting(conn, "admin_user", username)
            set_setting(conn, "admin_password_hash", hash_password(password))
            set_setting(conn, "setup_required", "0")
            secret_key = get_setting(conn, "secret_key")
        token = signed_session(username, secret_key)
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/")
        self.send_header("Set-Cookie", f"session={token}; Path=/; HttpOnly; SameSite=Lax")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def login_page(self, query: dict[str, list[str]]) -> None:
        msg = query.get("msg", [""])[0]
        body = f"""
        <main style="max-width:420px;margin:80px auto;padding:0 18px">
          <div class="panel">
            <h2>登录</h2>
            {'<div class="flash">' + esc(msg) + '</div>' if msg else ''}
            <form method="post" action="/login">
              <label>用户名</label>
              <input name="username" autocomplete="username" autofocus>
              <label>密码</label>
              <input name="password" type="password" autocomplete="current-password">
              <div class="actions"><button>登录</button></div>
              <p class="muted">如果这是首次部署，请先完成初始化向导。</p>
            </form>
          </div>
        </main>
        """
        html_doc = page("登录", body).replace("<nav>", "<nav style=\"display:none\">")
        self.send_text(200, html_doc)

    def login_submit(self) -> None:
        form = self.parse_form()
        with db() as conn:
            user = get_setting(conn, "admin_user", "admin")
            stored = get_setting(conn, "admin_password_hash")
            secret_key = get_setting(conn, "secret_key")
        if form.get("username") == user and verify_password(form.get("password", ""), stored):
            token = signed_session(user, secret_key)
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", f"session={token}; Path=/; HttpOnly; SameSite=Lax")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.redirect("/login?msg=" + urllib.parse.quote("用户名或密码错误"))

    def logout(self, query: dict[str, list[str]] | None = None) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/login?msg=" + urllib.parse.quote("已退出登录"))
        self.send_header("Set-Cookie", "session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def flash(self, query: dict[str, list[str]]) -> str:
        msg = query.get("msg", [""])[0]
        return f'<div class="flash">{esc(msg)}</div>' if msg else ""

    def dashboard(self, query: dict[str, list[str]]) -> None:
        with db() as conn:
            platform_count = conn.execute("SELECT COUNT(*) n FROM platforms").fetchone()["n"]
            rule_count = conn.execute("SELECT COUNT(*) n FROM rules WHERE enabled=1").fetchone()["n"]
            last_run = conn.execute("SELECT * FROM run_logs ORDER BY id DESC LIMIT 1").fetchone()
            events = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 8").fetchall()
            scheduler_enabled = get_setting(conn, "scheduler_enabled", "1") == "1"
            interval = get_setting(conn, "interval_seconds", "300")
        next_run = SCHEDULER_STATE.get("next_run_at")
        next_text = datetime.fromtimestamp(float(next_run), TZ).strftime("%Y-%m-%d %H:%M:%S") if next_run else "未计划"
        last_badge = ""
        if last_run:
            cls = "error" if last_run["status"] != "success" else ""
            last_badge = f'<span class="badge {cls}">{esc(last_run["status"])}</span>'
        event_rows = "".join(
            f"<tr><td>{esc(e['created_at'])}</td><td><span class='badge {'error' if e['level']=='error' else ''}'>{esc(e['level'])}</span></td><td>{esc(e['title'])}<div class='muted'>{esc(e['body'])}</div></td></tr>"
            for e in events
        ) or "<tr><td colspan='3' class='empty'>暂无事件</td></tr>"
        body = f"""
        {self.flash(query)}
        <div class="grid three">
          <div class="panel stat"><span class="muted">平台数量</span><strong>{platform_count}</strong></div>
          <div class="panel stat"><span class="muted">启用规则</span><strong>{rule_count}</strong></div>
          <div class="panel stat"><span class="muted">定时任务</span><strong>{'已开启' if scheduler_enabled else '已关闭'}</strong><span class="muted">间隔 {esc(interval)} 秒，下次 {esc(next_text)}</span></div>
        </div>
        <div class="grid two" style="margin-top:16px">
          <div class="panel">
            <h2>手动执行</h2>
            <p class="muted">立即按当前后台配置拉取上游倍率，并按规则计算目标平台 GroupRatio。</p>
            <form method="post" action="/run" class="actions" data-loading="1">
              <button name="dry_run" value="0">执行并同步</button>
              <button class="secondary" name="dry_run" value="1">预演</button>
            </form>
          </div>
          <div class="panel">
            <h2>最近一次</h2>
            {last_badge}
            <p>{esc(last_run['summary']) if last_run else '尚未执行'}</p>
            <p class="muted">{esc(last_run['finished_at']) if last_run else ''}</p>
          </div>
        </div>
        <div class="panel" style="margin-top:16px">
          <h2>事件</h2>
          <table><thead><tr><th>时间</th><th>级别</th><th>内容</th></tr></thead><tbody>{event_rows}</tbody></table>
        </div>
        """
        self.send_text(200, page("概览", body, "dashboard"))

    def platforms_page(self, query: dict[str, list[str]]) -> None:
        with db() as conn:
            rows = conn.execute("SELECT * FROM platforms ORDER BY id").fetchall()
        table_rows = "".join(
            f"""
            <tr>
              <td>{row['id']}</td>
              <td>{esc(row['name'])}<div>{'<span class="badge">启用</span>' if row['enabled'] else '<span class="badge off">停用</span>'}</div></td>
              <td><div class="muted">分组</div>{esc(row['groups_url'])}<div class="muted">配置</div>{esc(row['option_url'])}</td>
              <td>{esc(row['token_scheme'])}<div class="muted">{esc(row['user_header'])}: {esc(row['user_id'])}</div></td>
              <td>
                <form method="post" action="/platforms/delete" onsubmit="return confirm('确认删除该平台及相关规则？')">
                  <input type="hidden" name="id" value="{row['id']}">
                  <button class="danger">删除</button>
                </form>
              </td>
            </tr>
            """
            for row in rows
        ) or "<tr><td colspan='5' class='empty'>暂无平台</td></tr>"
        edit_forms = "".join(self.platform_form(row) for row in rows)
        body = f"""
        {self.flash(query)}
        <div class="panel">
          <h2>新增平台</h2>
          {self.platform_form(None)}
        </div>
        <div class="panel" style="margin-top:16px">
          <h2>平台列表</h2>
          <table><thead><tr><th>ID</th><th>名称</th><th>接口</th><th>认证</th><th>操作</th></tr></thead><tbody>{table_rows}</tbody></table>
        </div>
        <div class="grid" style="margin-top:16px">{edit_forms}</div>
        """
        self.send_text(200, page("平台", body, "platforms"))

    def platform_form(self, row: sqlite3.Row | None) -> str:
        r = dict(row) if row else {
            "id": "",
            "name": "",
            "enabled": 1,
            "groups_url": "",
            "option_url": "",
            "option_key": "GroupRatio",
            "auth_header": "Authorization",
            "token_scheme": "bearer",
            "token": "",
            "user_header": "New-Api-User",
            "user_id": "",
            "timeout_seconds": 30,
        }
        title = f"编辑平台 #{r['id']}" if r["id"] else "填写平台信息"
        return f"""
        <form method="post" action="/platforms/save" class="panel">
          <h2>{esc(title)}</h2>
          <input type="hidden" name="id" value="{esc(r['id'])}">
          <label><input style="width:auto" type="checkbox" name="enabled" value="1"{checked(r['enabled'])}> 启用</label>
          <div class="row">
            <div><label>名称</label><input name="name" value="{esc(r['name'])}" required></div>
            <div><label>超时秒数</label><input name="timeout_seconds" type="number" min="5" value="{esc(r['timeout_seconds'])}"></div>
          </div>
          <label>分组接口 URL</label><input name="groups_url" value="{esc(r['groups_url'])}" placeholder="https://example.com/api/user/self/groups">
          <label>配置接口 URL</label><input name="option_url" value="{esc(r['option_url'])}" placeholder="https://example.com/api/option/">
          <div class="row three">
            <div><label>配置项 Key</label><input name="option_key" value="{esc(r['option_key'])}"></div>
            <div><label>认证 Header</label><input name="auth_header" value="{esc(r['auth_header'])}"></div>
            <div><label>Token 模式</label><select name="token_scheme">{option('bearer','Bearer token',r['token_scheme'])}{option('raw','原始 token',r['token_scheme'])}{option('none','不发送',r['token_scheme'])}</select></div>
          </div>
          <label>Token</label><input name="token" type="password" value="{esc(r['token'])}" autocomplete="off">
          <div class="row">
            <div><label>用户 Header</label><input name="user_header" value="{esc(r['user_header'])}"></div>
            <div><label>用户 ID</label><input name="user_id" value="{esc(r['user_id'])}"></div>
          </div>
          <div class="actions"><button>保存平台</button></div>
        </form>
        """

    def platform_save(self) -> None:
        f = self.parse_form()
        stamp = now_text()
        values = (
            f.get("name", "").strip(),
            1 if f.get("enabled") == "1" else 0,
            f.get("groups_url", "").strip(),
            f.get("option_url", "").strip(),
            f.get("option_key", "GroupRatio").strip() or "GroupRatio",
            f.get("auth_header", "Authorization").strip() or "Authorization",
            f.get("token_scheme", "bearer"),
            f.get("token", "").strip(),
            f.get("user_header", "New-Api-User").strip(),
            f.get("user_id", "").strip(),
            int(f.get("timeout_seconds", "30") or "30"),
            stamp,
        )
        with db() as conn:
            if f.get("id"):
                conn.execute(
                    """
                    UPDATE platforms SET name=?, enabled=?, groups_url=?, option_url=?, option_key=?,
                    auth_header=?, token_scheme=?, token=?, user_header=?, user_id=?, timeout_seconds=?,
                    updated_at=? WHERE id=?
                    """,
                    values + (int(f["id"]),),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO platforms
                    (name, enabled, groups_url, option_url, option_key, auth_header, token_scheme, token,
                     user_header, user_id, timeout_seconds, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values + (stamp,),
                )
        self.redirect("/platforms?msg=" + urllib.parse.quote("平台已保存"))

    def platform_delete(self) -> None:
        f = self.parse_form()
        with db() as conn:
            conn.execute("DELETE FROM platforms WHERE id=?", (int(f["id"]),))
        self.redirect("/platforms?msg=" + urllib.parse.quote("平台已删除"))

    def platform_toggle(self) -> None:
        f = self.parse_form()
        with db() as conn:
            conn.execute(
                "UPDATE platforms SET enabled = CASE enabled WHEN 1 THEN 0 ELSE 1 END, updated_at=? WHERE id=?",
                (now_text(), int(f["id"])),
            )
        self.redirect("/platforms?msg=" + urllib.parse.quote("平台状态已更新"))

    def rules_page(self, query: dict[str, list[str]]) -> None:
        with db() as conn:
            rules = conn.execute(
                """
                SELECT r.*, sp.name source_name, tp.name target_name
                FROM rules r
                JOIN platforms sp ON sp.id = r.source_platform_id
                JOIN platforms tp ON tp.id = r.target_platform_id
                ORDER BY r.id
                """
            ).fetchall()
            platforms = conn.execute("SELECT * FROM platforms ORDER BY id").fetchall()
        table_rows = "".join(
            f"""
            <tr>
              <td>{r['id']}</td>
              <td>{esc(r['name'])}<div>{'<span class="badge">启用</span>' if r['enabled'] else '<span class="badge off">停用</span>'}</div></td>
              <td>{esc(r['source_name'])} / {esc(r['source_group'])}</td>
              <td>{esc(r['target_name'])} / {esc(r['target_group'])}</td>
              <td>+{esc(r['markup'])}, {esc(r['rounding'])} 到 {esc(r['step'])}</td>
              <td>
                <form method="post" action="/rules/delete" onsubmit="return confirm('确认删除该规则？')">
                  <input type="hidden" name="id" value="{r['id']}">
                  <button class="danger">删除</button>
                </form>
              </td>
            </tr>
            """
            for r in rules
        ) or "<tr><td colspan='6' class='empty'>暂无规则</td></tr>"
        forms = self.rule_form(None, platforms) + "".join(self.rule_form(r, platforms) for r in rules)
        body = f"""
        {self.flash(query)}
        <div class="panel">
          <h2>规则列表</h2>
          <table><thead><tr><th>ID</th><th>名称</th><th>上游</th><th>目标</th><th>计算</th><th>操作</th></tr></thead><tbody>{table_rows}</tbody></table>
        </div>
        <div class="grid" style="margin-top:16px">{forms}</div>
        """
        self.send_text(200, page("规则", body, "rules"))

    def platform_options(self, platforms: list[sqlite3.Row], selected: Any) -> str:
        return "".join(option(str(p["id"]), f"#{p['id']} {p['name']}", selected) for p in platforms)

    def rule_form(self, row: sqlite3.Row | None, platforms: list[sqlite3.Row]) -> str:
        first_id = platforms[0]["id"] if platforms else ""
        r = dict(row) if row else {
            "id": "",
            "name": "",
            "enabled": 1,
            "source_platform_id": first_id,
            "source_group": "",
            "target_platform_id": first_id,
            "target_group": "",
            "markup": "0.30",
            "step": "0.05",
            "rounding": "ceil",
        }
        title = f"编辑规则 #{r['id']}" if r["id"] else "新增规则"
        return f"""
        <form method="post" action="/rules/save" class="panel">
          <h2>{esc(title)}</h2>
          <input type="hidden" name="id" value="{esc(r['id'])}">
          <label><input style="width:auto" type="checkbox" name="enabled" value="1"{checked(r['enabled'])}> 启用</label>
          <label>名称</label><input name="name" value="{esc(r['name'])}" required>
          <div class="row">
            <div><label>上游平台</label><select name="source_platform_id">{self.platform_options(platforms, r['source_platform_id'])}</select></div>
            <div><label>上游分组</label><input name="source_group" value="{esc(r['source_group'])}" required></div>
          </div>
          <div class="row">
            <div><label>目标平台</label><select name="target_platform_id">{self.platform_options(platforms, r['target_platform_id'])}</select></div>
            <div><label>目标分组</label><input name="target_group" value="{esc(r['target_group'])}" required></div>
          </div>
          <div class="row three">
            <div><label>加价倍率</label><input name="markup" type="number" step="0.0001" value="{esc(r['markup'])}"></div>
            <div><label>步进</label><input name="step" type="number" step="0.0001" value="{esc(r['step'])}"></div>
            <div><label>取整方式</label><select name="rounding">{option('ceil','向上取整',r['rounding'])}{option('round','四舍五入',r['rounding'])}{option('floor','向下取整',r['rounding'])}</select></div>
          </div>
          <div class="actions"><button>保存规则</button></div>
        </form>
        """

    def rule_save(self) -> None:
        f = self.parse_form()
        stamp = now_text()
        values = (
            f.get("name", "").strip(),
            1 if f.get("enabled") == "1" else 0,
            int(f.get("source_platform_id", "0") or "0"),
            f.get("source_group", "").strip(),
            int(f.get("target_platform_id", "0") or "0"),
            f.get("target_group", "").strip(),
            float(f.get("markup", "0") or "0"),
            float(f.get("step", "0.05") or "0.05"),
            f.get("rounding", "ceil"),
            stamp,
        )
        with db() as conn:
            if f.get("id"):
                conn.execute(
                    """
                    UPDATE rules SET name=?, enabled=?, source_platform_id=?, source_group=?,
                    target_platform_id=?, target_group=?, markup=?, step=?, rounding=?, updated_at=?
                    WHERE id=?
                    """,
                    values + (int(f["id"]),),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO rules
                    (name, enabled, source_platform_id, source_group, target_platform_id, target_group,
                     markup, step, rounding, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values + (stamp,),
                )
        self.redirect("/rules?msg=" + urllib.parse.quote("规则已保存"))

    def rule_delete(self) -> None:
        f = self.parse_form()
        with db() as conn:
            conn.execute("DELETE FROM rules WHERE id=?", (int(f["id"]),))
        self.redirect("/rules?msg=" + urllib.parse.quote("规则已删除"))

    def rule_toggle(self) -> None:
        f = self.parse_form()
        with db() as conn:
            conn.execute(
                "UPDATE rules SET enabled = CASE enabled WHEN 1 THEN 0 ELSE 1 END, updated_at=? WHERE id=?",
                (now_text(), int(f["id"])),
            )
        self.redirect("/rules?msg=" + urllib.parse.quote("规则状态已更新"))

    def platforms_page(self, query: dict[str, list[str]]) -> None:
        with db() as conn:
            rows = conn.execute("SELECT * FROM platforms ORDER BY id").fetchall()
        table_rows = "".join(
            f"""
            <tr>
              <td>{row['id']}</td>
              <td>{esc(row['name'])}<div>{'<span class="badge">启用</span>' if row['enabled'] else '<span class="badge off">停用</span>'}</div></td>
              <td><div class="muted">分组</div>{esc(row['groups_url'])}<div class="muted">配置</div>{esc(row['option_url'])}</td>
              <td>{esc(row['token_scheme'])}<div class="muted">{esc(row['user_header'])}: {esc(row['user_id'])}</div></td>
              <td>
                <div class="table-actions">
                  <a class="button secondary small" href="#platform-{row['id']}">修改</a>
                  <form class="inline" method="post" action="/platforms/delete" onsubmit="return confirm('确认删除该平台及相关规则？')">
                    <input type="hidden" name="id" value="{row['id']}">
                    <button class="danger small">删除</button>
                  </form>
                </div>
              </td>
            </tr>
            """
            for row in rows
        ) or "<tr><td colspan='5' class='empty'>暂无平台</td></tr>"
        modals = self.platform_form(None) + "".join(self.platform_form(row) for row in rows)
        body = f"""
        {self.flash(query)}
        <div class="panel">
          <div class="panel-head">
            <h2>平台列表</h2>
            <a class="button" href="#platform-new">新增平台</a>
          </div>
          <table><thead><tr><th>ID</th><th>名称</th><th>接口</th><th>认证</th><th>操作</th></tr></thead><tbody>{table_rows}</tbody></table>
        </div>
        {modals}
        """
        self.send_text(200, page("平台", body, "platforms"))

    def platform_form(self, row: sqlite3.Row | None) -> str:
        r = dict(row) if row else {
            "id": "",
            "name": "",
            "enabled": 1,
            "groups_url": "",
            "option_url": "",
            "option_key": "GroupRatio",
            "auth_header": "Authorization",
            "token_scheme": "bearer",
            "token": "",
            "user_header": "New-Api-User",
            "user_id": "",
            "timeout_seconds": 30,
        }
        modal_id = f"platform-{r['id']}" if r["id"] else "platform-new"
        title = f"修改平台 #{r['id']}" if r["id"] else "新增平台"
        return f"""
        <div class="modal" id="{esc(modal_id)}" aria-modal="true" role="dialog">
          <form method="post" action="/platforms/save" class="modal-dialog">
            <div class="modal-head">
              <h2>{esc(title)}</h2>
              <a class="modal-close" href="#" aria-label="关闭">&times;</a>
            </div>
            <input type="hidden" name="id" value="{esc(r['id'])}">
            <label><input style="width:auto" type="checkbox" name="enabled" value="1"{checked(r['enabled'])}> 启用</label>
            <div class="row">
              <div><label>名称</label><input name="name" value="{esc(r['name'])}" required></div>
              <div><label>超时秒数</label><input name="timeout_seconds" type="number" min="5" value="{esc(r['timeout_seconds'])}"></div>
            </div>
            <label>分组接口 URL</label><input name="groups_url" value="{esc(r['groups_url'])}" placeholder="https://example.com/api/user/self/groups">
            <label>配置接口 URL</label><input name="option_url" value="{esc(r['option_url'])}" placeholder="https://example.com/api/option/">
            <div class="row three">
              <div><label>配置项 Key</label><input name="option_key" value="{esc(r['option_key'])}"></div>
              <div><label>认证 Header</label><input name="auth_header" value="{esc(r['auth_header'])}"></div>
              <div><label>Token 模式</label><select name="token_scheme">{option('bearer','Bearer token',r['token_scheme'])}{option('raw','原始 token',r['token_scheme'])}{option('none','不发送',r['token_scheme'])}</select></div>
            </div>
            <label>Token</label><input name="token" type="password" value="{esc(r['token'])}" autocomplete="off">
            <div class="row">
              <div><label>用户 Header</label><input name="user_header" value="{esc(r['user_header'])}"></div>
              <div><label>用户 ID</label><input name="user_id" value="{esc(r['user_id'])}"></div>
            </div>
            <div class="actions">
              <button>保存平台</button>
              <a class="button secondary" href="#">取消</a>
            </div>
          </form>
        </div>
        """

    def rules_page(self, query: dict[str, list[str]]) -> None:
        with db() as conn:
            rules = conn.execute(
                """
                SELECT r.*, sp.name source_name, tp.name target_name
                FROM rules r
                JOIN platforms sp ON sp.id = r.source_platform_id
                JOIN platforms tp ON tp.id = r.target_platform_id
                ORDER BY r.id
                """
            ).fetchall()
            platforms = conn.execute("SELECT * FROM platforms ORDER BY id").fetchall()
        table_rows = "".join(
            f"""
            <tr>
              <td>{r['id']}</td>
              <td>{esc(r['name'])}<div>{'<span class="badge">启用</span>' if r['enabled'] else '<span class="badge off">停用</span>'}</div></td>
              <td>{esc(r['source_name'])} / {esc(r['source_group'])}</td>
              <td>{esc(r['target_name'])} / {esc(r['target_group'])}</td>
              <td>+{esc(r['markup'])}, {esc(r['rounding'])} 到 {esc(r['step'])}</td>
              <td>
                <div class="table-actions">
                  <a class="button secondary small" href="#rule-{r['id']}">修改</a>
                  <form class="inline" method="post" action="/rules/delete" onsubmit="return confirm('确认删除该规则？')">
                    <input type="hidden" name="id" value="{r['id']}">
                    <button class="danger small">删除</button>
                  </form>
                </div>
              </td>
            </tr>
            """
            for r in rules
        ) or "<tr><td colspan='6' class='empty'>暂无规则</td></tr>"
        modals = self.rule_form(None, platforms) + "".join(self.rule_form(r, platforms) for r in rules)
        body = f"""
        {self.flash(query)}
        <div class="panel">
          <div class="panel-head">
            <h2>规则列表</h2>
            <a class="button" href="#rule-new">新增规则</a>
          </div>
          <table><thead><tr><th>ID</th><th>名称</th><th>上游</th><th>目标</th><th>计算</th><th>操作</th></tr></thead><tbody>{table_rows}</tbody></table>
        </div>
        {modals}
        """
        self.send_text(200, page("规则", body, "rules"))

    def rule_form(self, row: sqlite3.Row | None, platforms: list[sqlite3.Row]) -> str:
        first_id = platforms[0]["id"] if platforms else ""
        r = dict(row) if row else {
            "id": "",
            "name": "",
            "enabled": 1,
            "source_platform_id": first_id,
            "source_group": "",
            "target_platform_id": first_id,
            "target_group": "",
            "markup": "0.30",
            "step": "0.05",
            "rounding": "ceil",
        }
        modal_id = f"rule-{r['id']}" if r["id"] else "rule-new"
        title = f"修改规则 #{r['id']}" if r["id"] else "新增规则"
        return f"""
        <div class="modal" id="{esc(modal_id)}" aria-modal="true" role="dialog">
          <form method="post" action="/rules/save" class="modal-dialog">
            <div class="modal-head">
              <h2>{esc(title)}</h2>
              <a class="modal-close" href="#" aria-label="关闭">&times;</a>
            </div>
            <input type="hidden" name="id" value="{esc(r['id'])}">
            <label><input style="width:auto" type="checkbox" name="enabled" value="1"{checked(r['enabled'])}> 启用</label>
            <label>名称</label><input name="name" value="{esc(r['name'])}" required>
            <div class="row">
              <div><label>上游平台</label><select name="source_platform_id">{self.platform_options(platforms, r['source_platform_id'])}</select></div>
              <div><label>上游分组</label><input name="source_group" value="{esc(r['source_group'])}" required></div>
            </div>
            <div class="row">
              <div><label>目标平台</label><select name="target_platform_id">{self.platform_options(platforms, r['target_platform_id'])}</select></div>
              <div><label>目标分组</label><input name="target_group" value="{esc(r['target_group'])}" required></div>
            </div>
            <div class="row three">
              <div><label>加价倍率</label><input name="markup" type="number" step="0.0001" value="{esc(r['markup'])}"></div>
              <div><label>步进</label><input name="step" type="number" step="0.0001" value="{esc(r['step'])}"></div>
              <div><label>取整方式</label><select name="rounding">{option('ceil','向上取整',r['rounding'])}{option('round','四舍五入',r['rounding'])}{option('floor','向下取整',r['rounding'])}</select></div>
            </div>
            <div class="actions">
              <button>保存规则</button>
              <a class="button secondary" href="#">取消</a>
            </div>
          </form>
        </div>
        """

    def platforms_page(self, query: dict[str, list[str]]) -> None:
        with db() as conn:
            rows = conn.execute("SELECT * FROM platforms ORDER BY id").fetchall()
        table_rows = "".join(
            f"""
            <tr>
              <td>{row['id']}</td>
              <td>{esc(row['name'])}</td>
              <td>
                <span class="badge {'off' if not row['enabled'] else ''}">{'启用' if row['enabled'] else '停用'}</span>
                <form class="inline" method="post" action="/platforms/toggle" style="margin-top:8px">
                  <input type="hidden" name="id" value="{row['id']}">
                  <button class="switch-button {'on' if row['enabled'] else 'off'}" title="{'停用' if row['enabled'] else '启用'}平台">{'停用' if row['enabled'] else '启用'}</button>
                </form>
              </td>
              <td><div class="muted">分组</div>{esc(row['groups_url'])}<div class="muted">配置</div>{esc(row['option_url'])}</td>
              <td>{esc(row['token_scheme'])}<div class="muted">{esc(row['user_header'])}: {esc(row['user_id'])}</div></td>
              <td>
                <div class="table-actions">
                  <a class="button secondary small" href="#platform-{row['id']}">修改</a>
                  <form class="inline" method="post" action="/platforms/delete" onsubmit="return confirm('确认删除该平台及相关规则？')">
                    <input type="hidden" name="id" value="{row['id']}">
                    <button class="danger small">删除</button>
                  </form>
                </div>
              </td>
            </tr>
            """
            for row in rows
        ) or "<tr><td colspan='6' class='empty'>暂无平台</td></tr>"
        modals = self.platform_form(None) + "".join(self.platform_form(row) for row in rows)
        body = f"""
        {self.flash(query)}
        <div class="panel">
          <div class="panel-head">
            <h2>平台列表</h2>
            <a class="button" href="#platform-new">新增平台</a>
          </div>
          <table><thead><tr><th>ID</th><th>名称</th><th>状态</th><th>接口</th><th>认证</th><th>操作</th></tr></thead><tbody>{table_rows}</tbody></table>
        </div>
        {modals}
        """
        self.send_text(200, page("平台", body, "platforms"))

    def rules_page(self, query: dict[str, list[str]]) -> None:
        with db() as conn:
            rules = conn.execute(
                """
                SELECT r.*, sp.name source_name, tp.name target_name
                FROM rules r
                JOIN platforms sp ON sp.id = r.source_platform_id
                JOIN platforms tp ON tp.id = r.target_platform_id
                ORDER BY r.id
                """
            ).fetchall()
            platforms = conn.execute("SELECT * FROM platforms ORDER BY id").fetchall()
        table_rows = "".join(
            f"""
            <tr>
              <td>{r['id']}</td>
              <td>{esc(r['name'])}</td>
              <td>
                <span class="badge {'off' if not r['enabled'] else ''}">{'启用' if r['enabled'] else '停用'}</span>
                <form class="inline" method="post" action="/rules/toggle" style="margin-top:8px">
                  <input type="hidden" name="id" value="{r['id']}">
                  <button class="switch-button {'on' if r['enabled'] else 'off'}" title="{'停用' if r['enabled'] else '启用'}规则">{'停用' if r['enabled'] else '启用'}</button>
                </form>
              </td>
              <td>{esc(r['source_name'])} / {esc(r['source_group'])}</td>
              <td>{esc(r['target_name'])} / {esc(r['target_group'])}</td>
              <td>+{esc(r['markup'])}, {esc(r['rounding'])} 到 {esc(r['step'])}<div class="muted">公告：{'启用' if r['notice_enabled'] else '关闭'}</div></td>
              <td>
                <div class="table-actions">
                  <a class="button secondary small" href="#rule-{r['id']}">修改</a>
                  <form class="inline" method="post" action="/rules/delete" onsubmit="return confirm('确认删除该规则？')">
                    <input type="hidden" name="id" value="{r['id']}">
                    <button class="danger small">删除</button>
                  </form>
                </div>
              </td>
            </tr>
            """
            for r in rules
        ) or "<tr><td colspan='7' class='empty'>暂无规则</td></tr>"
        modals = self.rule_form(None, platforms) + "".join(self.rule_form(r, platforms) for r in rules)
        body = f"""
        {self.flash(query)}
        <div class="panel">
          <div class="panel-head">
            <h2>规则列表</h2>
            <a class="button" href="#rule-new">新增规则</a>
          </div>
          <table><thead><tr><th>ID</th><th>名称</th><th>状态</th><th>上游</th><th>目标</th><th>计算</th><th>操作</th></tr></thead><tbody>{table_rows}</tbody></table>
        </div>
        {modals}
        """
        self.send_text(200, page("规则", body, "rules"))

    def rule_form(self, row: sqlite3.Row | None, platforms: list[sqlite3.Row]) -> str:
        first_id = platforms[0]["id"] if platforms else ""
        r = dict(row) if row else {
            "id": "",
            "name": "",
            "enabled": 1,
            "source_platform_id": first_id,
            "source_group": "",
            "target_platform_id": first_id,
            "target_group": "",
            "markup": "0.30",
            "step": "0.05",
            "rounding": "ceil",
            "notice_enabled": 0,
            "notice_mode": "replace",
            "notice_text": "",
        }
        r.setdefault("notice_enabled", 0)
        r.setdefault("notice_mode", "replace")
        r.setdefault("notice_text", "")
        modal_id = f"rule-{r['id']}" if r["id"] else "rule-new"
        title = f"修改规则 #{r['id']}" if r["id"] else "新增规则"
        return f"""
        <div class="modal" id="{esc(modal_id)}" aria-modal="true" role="dialog">
          <form method="post" action="/rules/save" class="modal-dialog">
            <div class="modal-head">
              <h2>{esc(title)}</h2>
              <a class="modal-close" href="#" aria-label="关闭">&times;</a>
            </div>
            <input type="hidden" name="id" value="{esc(r['id'])}">
            <label><input style="width:auto" type="checkbox" name="enabled" value="1"{checked(r['enabled'])}> 启用规则</label>
            <label>名称</label><input name="name" value="{esc(r['name'])}" required>
            <div class="row">
              <div><label>上游平台</label><select name="source_platform_id">{self.platform_options(platforms, r['source_platform_id'])}</select></div>
              <div><label>上游分组</label><input name="source_group" value="{esc(r['source_group'])}" required></div>
            </div>
            <div class="row">
              <div><label>目标平台</label><select name="target_platform_id">{self.platform_options(platforms, r['target_platform_id'])}</select></div>
              <div><label>目标分组</label><input name="target_group" value="{esc(r['target_group'])}" required></div>
            </div>
            <div class="row three">
              <div><label>加价倍率</label><input name="markup" type="number" step="0.0001" value="{esc(r['markup'])}"></div>
              <div><label>步进</label><input name="step" type="number" step="0.0001" value="{esc(r['step'])}"></div>
              <div><label>取整方式</label><select name="rounding">{option('ceil','向上取整',r['rounding'])}{option('round','四舍五入',r['rounding'])}{option('floor','向下取整',r['rounding'])}</select></div>
            </div>
            <label><input style="width:auto" type="checkbox" name="notice_enabled" value="1"{checked(r['notice_enabled'])}> 同步平台公告 Notice</label>
            <div class="row">
              <div><label>公告处理方式</label><select name="notice_mode">{option('prepend','加在原公告开头',r['notice_mode'])}{option('append','加在原公告末尾',r['notice_mode'])}{option('replace','完整替换原公告',r['notice_mode'])}</select></div>
              <div><label>接口 Key</label><input value="Notice" disabled></div>
            </div>
            <label>公告内容</label><textarea name="notice_text" placeholder="新用户注册免费领取 5$额度。&#10;当前低价渠道：{ratio:codex-低价渠道}&#10;当前稳定渠道：{ratio:codex-稳定渠道}&#10;">{esc(r['notice_text'])}</textarea>
            <div class="muted">变量：当前规则可用 {esc('{target_ratio}')}、{esc('{upstream_ratio}')}、{esc('{target_group}')}；跨渠道可用 {esc('{ratio:目标分组名}')}、{esc('{upstream:上游分组名}')}，例如 {esc('{ratio:codex-低价渠道}')}。</div>
            <div class="actions">
              <button>保存规则</button>
              <a class="button secondary" href="#">取消</a>
            </div>
          </form>
        </div>
        """

    def rule_save(self) -> None:
        f = self.parse_form()
        stamp = now_text()
        values = (
            f.get("name", "").strip(),
            1 if f.get("enabled") == "1" else 0,
            int(f.get("source_platform_id", "0") or "0"),
            f.get("source_group", "").strip(),
            int(f.get("target_platform_id", "0") or "0"),
            f.get("target_group", "").strip(),
            float(f.get("markup", "0") or "0"),
            float(f.get("step", "0.05") or "0.05"),
            f.get("rounding", "ceil"),
            1 if f.get("notice_enabled") == "1" else 0,
            f.get("notice_mode", "replace"),
            f.get("notice_text", ""),
            stamp,
        )
        with db() as conn:
            if f.get("id"):
                conn.execute(
                    """
                    UPDATE rules SET name=?, enabled=?, source_platform_id=?, source_group=?,
                    target_platform_id=?, target_group=?, markup=?, step=?, rounding=?,
                    notice_enabled=?, notice_mode=?, notice_text=?, updated_at=?
                    WHERE id=?
                    """,
                    values + (int(f["id"]),),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO rules
                    (name, enabled, source_platform_id, source_group, target_platform_id, target_group,
                     markup, step, rounding, notice_enabled, notice_mode, notice_text, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values + (stamp,),
                )
        self.redirect("/rules?msg=" + urllib.parse.quote("规则已保存"))

    def settings_page(self, query: dict[str, list[str]]) -> None:
        with db() as conn:
            s = {row["key"]: row["value"] for row in conn.execute("SELECT * FROM settings").fetchall()}
        body = f"""
        {self.flash(query)}
        <div class="grid two">
          <form class="panel" method="post" action="/settings/save">
            <h2>任务与邮件</h2>
            <label><input style="width:auto" type="checkbox" name="scheduler_enabled" value="1"{checked(s.get('scheduler_enabled','1'))}> 开启定时任务</label>
            <label>执行间隔秒数</label><input name="interval_seconds" type="number" min="30" value="{esc(s.get('interval_seconds','300'))}">
            <label><input style="width:auto" type="checkbox" name="mail_enabled" value="1"{checked(s.get('mail_enabled','1'))}> 有变化时发送邮件</label>
            <div class="row">
              <div><label>SMTP 主机</label><input name="smtp_host" value="{esc(s.get('smtp_host',''))}"></div>
              <div><label>SMTP 端口</label><input name="smtp_port" type="number" value="{esc(s.get('smtp_port','587'))}"></div>
            </div>
            <label>SMTP 用户</label><input name="smtp_user" value="{esc(s.get('smtp_user',''))}">
            <label>SMTP 密码</label><input name="smtp_pass" type="password" value="{esc(s.get('smtp_pass',''))}" autocomplete="off">
            <div class="row">
              <div><label>发件人</label><input name="mail_from" value="{esc(s.get('mail_from',''))}"></div>
              <div><label>收件人</label><input name="mail_to" value="{esc(s.get('mail_to',''))}"></div>
            </div>
            <label>邮件标题</label><input name="mail_subject" value="{esc(s.get('mail_subject','分组倍率监控提醒'))}">
            <div class="actions"><button>保存设置</button></div>
          </form>
          <div class="panel">
            <h2>账号安全</h2>
            <form method="post" action="/settings/password">
              <label>管理员用户名</label><input name="admin_user" value="{esc(s.get('admin_user','admin'))}">
              <label>新密码</label><input name="admin_password" type="password" placeholder="留空则不修改">
              <div class="actions"><button>保存账号</button></div>
            </form>
            <form method="post" action="/settings/test-mail" class="actions">
              <button class="secondary">发送测试邮件</button>
            </form>
          </div>
        </div>
        """
        self.send_text(200, page("设置", body, "settings"))

    def settings_save(self) -> None:
        f = self.parse_form()
        keys = ["smtp_host", "smtp_port", "smtp_user", "smtp_pass", "mail_from", "mail_to", "mail_subject", "interval_seconds"]
        with db() as conn:
            for key in keys:
                set_setting(conn, key, f.get(key, ""))
            set_setting(conn, "scheduler_enabled", "1" if f.get("scheduler_enabled") == "1" else "0")
            set_setting(conn, "mail_enabled", "1" if f.get("mail_enabled") == "1" else "0")
        SCHEDULER_STATE["next_run_at"] = None
        self.redirect("/settings?msg=" + urllib.parse.quote("设置已保存"))

    def password_save(self) -> None:
        f = self.parse_form()
        with db() as conn:
            set_setting(conn, "admin_user", f.get("admin_user", "admin").strip() or "admin")
            if f.get("admin_password"):
                set_setting(conn, "admin_password_hash", hash_password(f["admin_password"]))
        self.redirect("/settings?msg=" + urllib.parse.quote("账号已保存"))

    def test_mail_submit(self) -> None:
        try:
            with db() as conn:
                method = send_mail(conn, "分组价格监控测试邮件", f"这是一封测试邮件。\n发送时间: {now_text()}")
            msg = f"测试邮件已发送: {method}"
        except Exception as exc:
            msg = f"测试邮件失败: {exc}"
        self.redirect("/settings?msg=" + urllib.parse.quote(msg))

    def run_submit(self) -> None:
        f = self.parse_form()
        dry_run = f.get("dry_run") == "1"
        try:
            run_id = run_monitor(dry_run=dry_run, triggered_by="manual")
            msg = f"任务已完成，日志 #{run_id}"
        except Exception as exc:
            msg = f"任务失败: {exc}"
        self.redirect("/logs?msg=" + urllib.parse.quote(msg))

    def logs_page(self, query: dict[str, list[str]]) -> None:
        selected = query.get("id", [""])[0]
        with db() as conn:
            logs = conn.execute("SELECT * FROM run_logs ORDER BY id DESC LIMIT 80").fetchall()
            current = conn.execute("SELECT * FROM run_logs WHERE id=?", (int(selected),)).fetchone() if selected.isdigit() else (logs[0] if logs else None)
        rows = "".join(
            f"""
            <tr>
              <td><a href="/logs?id={log['id']}">#{log['id']}</a></td>
              <td>{esc(log['finished_at'])}</td>
              <td><span class="badge {'error' if log['status']!='success' else ''}">{esc(log['status'])}</span></td>
              <td>{'预演' if log['dry_run'] else '同步'}</td>
              <td>{esc(log['summary'])}</td>
            </tr>
            """
            for log in logs
        ) or "<tr><td colspan='5' class='empty'>暂无日志</td></tr>"
        detail = f"<pre>{esc(current['details'])}</pre>" if current else "<div class='empty'>暂无详情</div>"
        body = f"""
        {self.flash(query)}
        <div class="panel">
          <h2>运行日志</h2>
          <table><thead><tr><th>ID</th><th>完成时间</th><th>状态</th><th>模式</th><th>摘要</th></tr></thead><tbody>{rows}</tbody></table>
        </div>
        <div class="panel" style="margin-top:16px">
          <h2>详情</h2>
          {detail}
        </div>
        """
        self.send_text(200, page("日志", body, "logs"))

    def docs_asset(self, path: str) -> None:
        allowed = {
            "/docs/install.html": ROOT / "docs" / "install.html",
            "/docs/usage.html": ROOT / "docs" / "usage.html",
        }
        file_path = allowed.get(path)
        if not file_path or not file_path.exists():
            self.send_text(404, "文档不存在", "text/plain; charset=utf-8")
            return
        self.send_text(200, file_path.read_text(encoding="utf-8"), "text/html; charset=utf-8")

    def help_page(self, query: dict[str, list[str]]) -> None:
        doc = query.get("doc", ["usage"])[0]
        if doc not in {"usage", "install"}:
            doc = "usage"
        frame_src = "/docs/usage.html" if doc == "usage" else "/docs/install.html"
        body = f"""
        <div class="panel">
          <div class="panel-head">
            <h2>使用帮助</h2>
            <div class="muted">内置安装教学和使用教学，适合部署与配置时随时查阅。</div>
          </div>
          <div class="help-tabs">
            <a class="{'active' if doc == 'usage' else ''}" href="/help?doc=usage">使用教学</a>
            <a class="{'active' if doc == 'install' else ''}" href="/help?doc=install">安装教学</a>
          </div>
          <iframe class="help-frame" src="{frame_src}" title="使用帮助"></iframe>
        </div>
        """
        self.send_text(200, page("使用帮助", body, "help"))


def main() -> None:
    init_db()
    scheduler = threading.Thread(target=scheduler_loop, daemon=True)
    scheduler.start()
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    if "--host" in sys.argv:
        idx = sys.argv.index("--host")
        if idx + 1 < len(sys.argv):
            host = sys.argv[idx + 1]
    if "--port" in sys.argv:
        idx = sys.argv.index("--port")
        if idx + 1 < len(sys.argv):
            port = int(sys.argv[idx + 1])
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"{APP_NAME} 已启动: http://{host}:{port}")
    print(f"数据库: {DB_PATH}")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
