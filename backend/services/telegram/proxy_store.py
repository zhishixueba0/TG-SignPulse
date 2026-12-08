"""代理池存储与路由服务（fork 新增）。

代理池是一张 SQLAlchemy 表（backend/models/proxy.py）；账号绑定存在
accounts.json 的账号条目里（proxy_mode + proxy_id + proxy URL 字符串）：
  * proxy_mode: inherit（默认，继承全局代理）/ direct（直连）
    / pool（指定池子里的代理，proxy_id 指向池子行）
    / custom（自由填写的 URL 字符串，存在 proxy 字段）
  * 旧账号没有 proxy_mode 时按 proxy 字符串推断：
    有字符串 → custom，没有 → inherit。
账号生效代理的唯一解析入口是 resolve_account_proxy_url()，
_client/_resolve_proxy_and_device_kwargs 与 verify_account_proxy 都走它。
在线账号改代理会被拒绝（先断开再改），绝不静默回落直连。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import socket
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

from backend.core.config import get_settings
from backend.models.proxy import Proxy
from backend.services.telegram.proxy_geo import (
    _resolve_ip,
    is_auto_label,
    is_blocked_geo,
    lookup_geo,
    region_name,
)
from backend.utils.atomic_io import write_json_atomic
from backend.utils.proxy import build_proxy_dict, format_proxy_url, probe_proxy_exit
from backend.utils.tg_session import (
    _load_account_store,
    get_account_profile,
    list_account_names,
    set_account_profile,
)
from backend.utils.time import utc_now_iso

logger = logging.getLogger("backend.proxy_store")

DEFAULT_SUBSCRIPTION_URL = (
    "https://freeproxydb.com/api/proxy/subscribe"
    "?country=&protocol=socks5,socks4,http,mtproto&anonymity=&speed=0,60"
    "&https=0&count=500&subscribe_format=original"
)

PROXY_MODES = ("inherit", "direct", "pool", "custom")

# 故障转移的“临近地区”分组（国家码 -> 地区组）：代理挂了先找同国家，
# 没有再找同组国家，最后才找任意空闲代理、直连兜底。
_REGION_GROUPS: dict[str, str] = {
    # 西欧
    "DE": "EU_WEST",
    "NL": "EU_WEST",
    "BE": "EU_WEST",
    "LU": "EU_WEST",
    "FR": "EU_WEST",
    "AT": "EU_WEST",
    "CH": "EU_WEST",
    "IE": "EU_WEST",
    "GB": "EU_WEST",
    "MC": "EU_WEST",
    # 北欧
    "FI": "EU_NORTH",
    "SE": "EU_NORTH",
    "NO": "EU_NORTH",
    "DK": "EU_NORTH",
    "IS": "EU_NORTH",
    "EE": "EU_NORTH",
    "LV": "EU_NORTH",
    "LT": "EU_NORTH",
    # 东欧
    "PL": "EU_EAST",
    "CZ": "EU_EAST",
    "SK": "EU_EAST",
    "HU": "EU_EAST",
    "RO": "EU_EAST",
    "BG": "EU_EAST",
    "HR": "EU_EAST",
    "SI": "EU_EAST",
    "RS": "EU_EAST",
    "UA": "EU_EAST",
    "BY": "EU_EAST",
    "RU": "EU_EAST",
    "MD": "EU_EAST",
    # 南欧
    "ES": "EU_SOUTH",
    "PT": "EU_SOUTH",
    "IT": "EU_SOUTH",
    "GR": "EU_SOUTH",
    "TR": "EU_SOUTH",
    "MT": "EU_SOUTH",
    "CY": "EU_SOUTH",
    "AL": "EU_SOUTH",
    "BA": "EU_SOUTH",
    "ME": "EU_SOUTH",
    # 北美
    "US": "NORTH_AM",
    "CA": "NORTH_AM",
    "MX": "NORTH_AM",
    # 东亚
    "JP": "EAST_ASIA",
    "KR": "EAST_ASIA",
    "CN": "EAST_ASIA",
    "TW": "EAST_ASIA",
    "HK": "EAST_ASIA",
    "MO": "EAST_ASIA",
    # 东南亚
    "SG": "SE_ASIA",
    "MY": "SE_ASIA",
    "TH": "SE_ASIA",
    "VN": "SE_ASIA",
    "PH": "SE_ASIA",
    "ID": "SE_ASIA",
    "KH": "SE_ASIA",
    "MM": "SE_ASIA",
    # 大洋洲
    "AU": "OCEANIA",
    "NZ": "OCEANIA",
    # 南美
    "BR": "SOUTH_AM",
    "AR": "SOUTH_AM",
    "CL": "SOUTH_AM",
    "CO": "SOUTH_AM",
    "PE": "SOUTH_AM",
    "VE": "SOUTH_AM",
    "UY": "SOUTH_AM",
    "PY": "SOUTH_AM",
    "BO": "SOUTH_AM",
    "EC": "SOUTH_AM",
    # 中东
    "IL": "MIDDLE_EAST",
    "AE": "MIDDLE_EAST",
    "SA": "MIDDLE_EAST",
    "QA": "MIDDLE_EAST",
    "BH": "MIDDLE_EAST",
    "KW": "MIDDLE_EAST",
    "OM": "MIDDLE_EAST",
    "JO": "MIDDLE_EAST",
    "LB": "MIDDLE_EAST",
    "IQ": "MIDDLE_EAST",
    "IR": "MIDDLE_EAST",
    # 非洲
    "ZA": "AFRICA",
    "EG": "AFRICA",
    "NG": "AFRICA",
    "KE": "AFRICA",
    "MA": "AFRICA",
    "DZ": "AFRICA",
    "TN": "AFRICA",
    "GH": "AFRICA",
    "CI": "AFRICA",
    "SN": "AFRICA",
}

_SUBSCRIPTION_FILE = ".proxy_subscription.json"
_GEO_ENRICH_BATCH = 100
_GEO_ENRICH_INTERVAL = 1.4

# 单测历史 sidecar（Drive 1.0.129 的 history 结构，每条 {t, ok, ms, c, s}）。
# 不进 SQLAlchemy 表：create_all 不会给已建库补列，改表需手工迁移；
# 历史只是展示用数据，放 workdir 下的 JSON 文件足够。
# 每代理只留最近 _PROXY_HISTORY_LIMIT 条，列表展示 _PROXY_HISTORY_SHOWN 条。
_PROXY_TEST_HISTORY_FILE = ".proxy_test_history.json"
_PROXY_HISTORY_LIMIT = 30
_PROXY_HISTORY_SHOWN = 20

# 后台任务状态（进程内，与 telegram-manager 的 _proxy_sync_job 同款做法）
_sync_job: dict[str, Any] = {
    "status": "idle",
    "fetched": 0,
    "tested": 0,
    "added": 0,
    "kept": 0,
    "removed": 0,
    "blocked_removed": 0,
    "started_at": None,
    "finished_at": None,
    "error": None,
}
_test_all_job: dict[str, Any] = {
    "status": "idle",
    "mode": None,
    "total": 0,
    "done": 0,
    "ok": 0,
    "fail": 0,
    "started_at": None,
    "finished_at": None,
    "error": None,
}
_cleanup_job: dict[str, Any] = {
    "status": "idle",
    "total": 0,
    "done": 0,
    "removed": 0,
    "started_at": None,
    "finished_at": None,
    "error": None,
}
_sync_loop_started = False


# ---------- DB 会话 ----------


def _db():
    from backend.core.database import get_session_local

    return get_session_local()()


# ---------- 凭据加解密 ----------


def _encrypt(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    from tg_signer.security import encrypt_secret

    return encrypt_secret(value)


def _decrypt(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    from tg_signer.security import decrypt_secret

    try:
        return decrypt_secret(value)
    except Exception:
        logger.warning("代理凭据解密失败（密钥不匹配或数据损坏），视为无凭据")
        return None


# ---------- 序列化（永不回传密码 / secret 明文） ----------


def accounts_count_by_proxy() -> dict[str, int]:
    counts: dict[str, int] = {}
    for name in list_account_names():
        profile = get_account_profile(name) or {}
        pid = profile.get("proxy_id")
        if pid:
            counts[str(pid)] = counts.get(str(pid), 0) + 1
    return counts


def _proxy_test_history_path() -> Path:
    return get_settings().resolve_workdir() / _PROXY_TEST_HISTORY_FILE


def _load_proxy_test_history() -> dict[str, Any]:
    """Load history sidecar, memoized on file mtime (list serializes per row)."""
    from backend.utils.atomic_io import read_json_safe

    path = _proxy_test_history_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return {}
    cached_mtime = _HISTORY_CACHE.get("mtime")
    if cached_mtime == mtime and isinstance(_HISTORY_CACHE.get("data"), dict):
        return _HISTORY_CACHE["data"]
    data = read_json_safe(path, default={})
    if not isinstance(data, dict):
        data = {}
    _HISTORY_CACHE["mtime"] = mtime
    _HISTORY_CACHE["data"] = data
    return data


_HISTORY_CACHE: dict[str, Any] = {"mtime": None, "data": {}}


def record_proxy_test(
    proxy_id: str,
    *,
    ok: bool,
    latency_ms: Optional[int] = None,
    code: Optional[str] = None,
    source: str = "manual",
) -> None:
    """Append one probe result to the per-proxy history (cap 30)."""
    if not proxy_id:
        return
    try:
        data = _load_proxy_test_history()
        entries = data.get(proxy_id)
        if not isinstance(entries, list):
            entries = []
        entries.append(
            {
                "t": utc_now_iso(),
                "ok": bool(ok),
                "ms": latency_ms,
                "c": code or ("OK" if ok else "PROXY_PROBE_UNAVAILABLE"),
                "s": source,
            }
        )
        data[proxy_id] = entries[-_PROXY_HISTORY_LIMIT:]
        write_json_atomic(_proxy_test_history_path(), data)
    except Exception as exc:
        logger.warning("记录代理测试历史失败 proxy=%s: %s", proxy_id, exc)


def get_proxy_test_history(proxy_id: str, limit: int = _PROXY_HISTORY_SHOWN) -> list:
    """Latest probe history entries for one proxy (newest last)."""
    if not proxy_id:
        return []
    try:
        entries = _load_proxy_test_history().get(proxy_id)
        if not isinstance(entries, list):
            return []
        return entries[-max(1, limit) :]
    except Exception:
        return []


def get_proxy_last_test_code(proxy_id: str) -> Optional[str]:
    history = get_proxy_test_history(proxy_id, limit=1)
    if not history:
        return None
    code = history[-1].get("c")
    return str(code) if code else None


def serialize_proxy(row: Proxy, accounts_count: int = 0) -> dict:
    return {
        "id": row.id,
        "label": row.label or "",
        "ptype": row.ptype,
        "host": row.host,
        "port": row.port,
        "has_password": bool(row.password),
        "has_secret": bool(row.secret),
        "source": row.source,
        "country_code": row.country_code,
        "reg_country": row.reg_country,
        "isp": row.isp,
        "org": row.org,
        "is_hosting": row.is_hosting,
        "announced_asn": row.announced_asn,
        "announced_prefix": row.announced_prefix,
        "latency_ms": row.latency_ms,
        "last_tested_at": row.last_tested_at.isoformat()
        if row.last_tested_at
        else None,
        "last_test_ok": row.last_test_ok,
        "last_test_code": get_proxy_last_test_code(row.id),
        "history": get_proxy_test_history(row.id),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "display_url": canonical_display_url(row),
        "accounts_count": accounts_count,
        "enrich_pending": bool(row.enrich_pending),
        # 解析 IP 快照（域名解析出的 IP，host 本身是 IP 时就是它自己；
        # 解析失败或还没解析过为 None，resolved_at 标明快照时间）
        "resolved_ip": getattr(row, "resolved_ip", None),
        "resolved_at": row.resolved_at.isoformat()
        if getattr(row, "resolved_at", None)
        else None,
    }


def canonical_url(row: Proxy) -> str:
    """从存储字段重建完整代理 URL（含凭据，供连接/探测内部使用）。"""
    if row.ptype == "mtproto":
        secret = _decrypt(row.secret) or ""
        return f"mtproto://{urllib.parse.quote(secret, safe='')}@{row.host}:{row.port}"
    auth = ""
    if row.username:
        password = _decrypt(row.password) or ""
        auth = (
            urllib.parse.quote(row.username, safe="")
            + (f":{urllib.parse.quote(password, safe='')}" if password else "")
            + "@"
        )
    return f"{row.ptype}://{auth}{row.host}:{row.port}"


def canonical_display_url(row: Proxy) -> str:
    """展示用 URL：不含任何凭据（用户名、密码、secret 全不出现）。

    优先用解析出的 IP（必须是合法 IP，否则可能是域名本身被误存进
    resolved_ip，如 212.108.98.8.aprawod.ir），无效或为空才回落 host，
    避免卡片第二行出现域名。分享链接不受影响（见 build_proxy_share_link）。
    """
    host = row.host or ""
    resolved = (row.resolved_ip or "").strip()
    if resolved:
        try:
            ipaddress.ip_address(resolved)
            host = resolved
        except ValueError:
            pass
    return f"{row.ptype}://{host}:{row.port}"


def build_proxy_share_link(row: Proxy) -> str:
    """用户点卡片“复制链接”时返回的可分享节点链接（按需单条返回，不进列表响应）。

    MTProto 用 tg://proxy 链接（粘贴导入与 Telegram 都认，secret 经 urlencode）；
    其余类型用完整 URL（含用户名/密码，与粘贴导入接受的格式一致）。
    """
    if row.ptype == "mtproto":
        secret = _decrypt(row.secret) or ""
        qs = urllib.parse.urlencode(
            {"server": row.host, "port": row.port, "secret": secret}
        )
        return f"tg://proxy?{qs}"
    return canonical_url(row)


def proxy_dict_for_row(row: Proxy) -> Optional[dict]:
    return build_proxy_dict(canonical_url(row))


def _proxy_dict_for_candidate(cand: dict) -> Optional[dict]:
    """从解析出的候选字典拼出探测用的 proxy dict（不写库）。

    导入时用：先做 Telegram 连通探测，TCP 通但 Telegram 握手失败的
    直接剔除，不入库。拼法与 canonical_url 一致。
    """
    ptype = cand["ptype"]
    host = cand["host"]
    port = cand["port"]
    if ptype == "mtproto":
        secret = cand.get("secret") or ""
        url = f"mtproto://{urllib.parse.quote(secret, safe='')}@{host}:{port}"
    else:
        auth = ""
        if cand.get("username"):
            auth = urllib.parse.quote(str(cand["username"]), safe="")
            if cand.get("password"):
                auth += f":{urllib.parse.quote(str(cand['password']), safe='')}"
            auth += "@"
        url = f"{ptype}://{auth}{host}:{port}"
    return build_proxy_dict(url)


# ---------- CRUD ----------


def _new_proxy_id() -> str:
    return uuid.uuid4().hex[:12]


def list_proxy_rows() -> list[Proxy]:
    with _db() as db:
        rows = db.query(Proxy).order_by(Proxy.created_at.asc()).all()
        for row in rows:
            db.expunge(row)
        return rows


def list_proxies() -> list[dict]:
    counts = accounts_count_by_proxy()
    return [serialize_proxy(r, counts.get(r.id, 0)) for r in list_proxy_rows()]


def get_proxy_row(proxy_id: str) -> Optional[Proxy]:
    with _db() as db:
        row = db.query(Proxy).filter(Proxy.id == proxy_id).first()
        if row is None:
            return None
        db.expunge(row)
        return row


def _dedup_key(ptype: str, host: str, port: int, secret: Optional[str]) -> tuple:
    if ptype == "mtproto":
        return ("mtproto", host.lower(), port, secret or "")
    return (ptype, host.lower(), port)


def _existing_keys(source: Optional[str] = None) -> dict[tuple, str]:
    keys: dict[tuple, str] = {}
    for row in list_proxy_rows():
        if source and row.source != source:
            continue
        keys[_dedup_key(row.ptype, row.host, row.port, _decrypt(row.secret))] = row.id
    return keys


def create_proxy(
    *,
    ptype: str,
    host: str,
    port: int,
    username: Optional[str] = None,
    password: Optional[str] = None,
    secret: Optional[str] = None,
    label: Optional[str] = None,
    source: str = "manual",
    auto_name: bool = True,
    region: Optional[str] = None,
) -> Proxy:
    """创建一行代理：校验类型/端口/secret 并去重，非法直接抛 ValueError。"""
    from backend.utils.mtproxy import normalize_mtproto_secret
    from backend.utils.time import utc_now_naive

    ptype = (ptype or "").strip().lower()
    if ptype not in ("socks5", "socks4", "http", "mtproto"):
        raise ValueError(f"不支持的代理类型: {ptype}")
    host = (host or "").strip().lower()
    if not host:
        raise ValueError("服务器地址不能为空")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("端口必须是 1-65535 的整数")
    secret_clean = (secret or "").strip() or None
    if ptype == "mtproto":
        if not secret_clean:
            raise ValueError("MTProto 代理必须提供 Secret")
        try:
            secret_clean = normalize_mtproto_secret(secret_clean)
        except ValueError as exc:
            raise ValueError(f"Secret 无效: {exc}") from exc
    if _dedup_key(ptype, host, port, secret_clean) in _existing_keys():
        raise ValueError("该代理已存在")

    with _db() as db:
        row = Proxy(
            id=_new_proxy_id(),
            label=(label or "").strip() or None,
            ptype=ptype,
            host=host,
            port=port,
            username=(username or "").strip() or None,
            password=_encrypt((password or "").strip() or None),
            secret=_encrypt(secret_clean),
            source=source,
            country_code=(region or "").strip().upper() or None,
            enrich_pending=True,
            created_at=utc_now_naive(),
            updated_at=utc_now_naive(),
        )
        if not auto_name and not row.label:
            row.label = "待命名"
        db.add(row)
        db.commit()
        db.refresh(row)
        db.expunge(row)
        return row


def delete_proxy_row(proxy_id: str) -> list[str]:
    """删除一行代理；绑了它的账号改回直连。返回被重置的账号名。"""
    reset = reset_accounts_bound_to(proxy_id)
    with _db() as db:
        row = db.query(Proxy).filter(Proxy.id == proxy_id).first()
        if row is not None:
            db.delete(row)
            db.commit()
    return reset


def pick_failover_proxy(
    dead_country: Optional[str],
    exclude_ids: Optional[set[str]] = None,
) -> Optional[Any]:
    """给挂掉的代理挑一个接替者（空闲代理，一账号一代理）。

    优先级：同国家 -> 同地区组 -> 任意空闲代理；每档内先取测通过的、
    再按延迟最低。只挑没有账号绑定的（保证一账号一代理），
    找不到返回 None（调用方再改直连兜底）。
    """
    exclude = exclude_ids or set()
    bound = accounts_count_by_proxy()
    rows = [
        r
        for r in list_proxy_rows()
        if str(r.id) not in bound and str(r.id) not in exclude
    ]
    if not rows:
        return None

    def _rank(row: Any) -> tuple:
        return (
            row.last_test_ok is not True,
            row.latency_ms if row.latency_ms is not None else 10**9,
        )

    cc = (dead_country or "").upper()
    if cc:
        same_country = [r for r in rows if (r.country_code or "").upper() == cc]
        if same_country:
            return sorted(same_country, key=_rank)[0]
        group = _REGION_GROUPS.get(cc)
        if group:
            same_group = [
                r
                for r in rows
                if _REGION_GROUPS.get((r.country_code or "").upper()) == group
            ]
            if same_group:
                return sorted(same_group, key=_rank)[0]
    return sorted(rows, key=_rank)[0]


def reset_accounts_bound_to(proxy_id: str) -> list[str]:
    """把绑定了某代理的账号转移到别的代理（删代理 / 中伊剔除时调用）。

    故障转移：先找同国家空闲代理，再找同地区组，最后找任意空闲代理；
    实在没有才改回直连兜底。全程保持一账号一代理，不设账号连接数上限。
    返回受影响的账号名。
    """
    reset: list[str] = []
    dead_country: Optional[str] = None
    with _db() as db:
        dead_row = db.query(Proxy).filter(Proxy.id == str(proxy_id)).first()
        if dead_row is not None:
            dead_country = dead_row.country_code
    taken: set[str] = set()
    for name in list_account_names():
        profile = get_account_profile(name) or {}
        if str(profile.get("proxy_id") or "") == str(proxy_id):
            target = pick_failover_proxy(dead_country, exclude_ids=taken)
            if target is not None:
                taken.add(str(target.id))
                set_account_profile(name, proxy_id=str(target.id))
                logger.info(
                    "账号 %s 代理故障转移: %s -> %s (%s)",
                    name,
                    proxy_id,
                    target.id,
                    target.label,
                )
            else:
                set_account_profile(name, proxy_mode="direct", proxy_id=None, proxy="")
                logger.info("账号 %s 代理故障转移无可用代理，改直连", name)
            reset.append(name)
    return reset


def rename_proxy(proxy_id: str, label: str) -> Optional[dict]:
    """重命名代理。名字留空时按已存归属地自动命名（旗帜-地区-IP类型，
    如 🇩🇪-DE-机房）；尚未补归属地时先用“其他-未知”占位，补全时再自动改名。
    返回 None 仅表示代理不存在。"""
    label = (label or "").strip()
    counts = accounts_count_by_proxy()
    with _db() as db:
        row = db.query(Proxy).filter(Proxy.id == proxy_id).first()
        if row is None:
            return None
        if not label:
            labels = [r.label or "" for r in db.query(Proxy).all()]
            label = region_name(
                row.country_code,
                row.is_hosting,
                existing_labels=labels,
                exclude_label=row.label,
            )
        row.label = label
        db.commit()
        db.refresh(row)
        result = serialize_proxy(row, counts.get(row.id, 0))
        db.expunge(row)
        return result


def update_proxy_enrichment(proxy_id: str, **fields: Any) -> None:
    with _db() as db:
        row = db.query(Proxy).filter(Proxy.id == proxy_id).first()
        if row is None:
            return
        for key, value in fields.items():
            if hasattr(row, key):
                setattr(row, key, value)
        db.commit()


# ---------- TCP 连通测试（仅端口连通性，不证明能登录 Telegram） ----------


def tcp_test(host: str, port: int, timeout: float = 3.0) -> tuple[bool, Optional[int]]:
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, int((time.monotonic() - t0) * 1000)
    except Exception:
        return False, None


async def tcp_test_async(
    host: str, port: int, timeout: float = 3.0
) -> tuple[bool, Optional[int]]:
    return await asyncio.to_thread(tcp_test, host, port, timeout)


# ---------- 归属地补全（后台） ----------


async def enrich_proxy(proxy_id: str) -> dict:
    """单条代理的归属地补全：TCP 测速 + geo 查询 + 自动命名。

    中伊代理直接删除（返回 blocked=True）。查不到归属地不阻塞，
    只留未知，等下次同步/清理再补。
    """
    from backend.utils.time import utc_now_naive

    row = get_proxy_row(proxy_id)
    if row is None:
        return {"ok": False, "blocked": False, "reason": "not_found"}
    ok, latency = await tcp_test_async(row.host, row.port)
    geo = await lookup_geo(row.host)
    now = utc_now_naive()
    if geo and is_blocked_geo(geo):
        # 已被账号绑定的不删：用户显式选中的代理，不因归属地被后台删掉。
        if accounts_count_by_proxy().get(str(proxy_id), 0) > 0:
            return {
                "ok": ok,
                "latency_ms": latency,
                "blocked": True,
                "country_code": geo.get("country_code"),
                "reg_country": geo.get("reg_country"),
                "kept_in_use": True,
            }
        delete_proxy_row(proxy_id)
        return {
            "ok": ok,
            "latency_ms": latency,
            "blocked": True,
            "country_code": geo.get("country_code"),
            "reg_country": geo.get("reg_country"),
        }
    label = row.label
    if (not label or is_auto_label(label)) and geo:
        labels = [r.label or "" for r in list_proxy_rows()]
        label = region_name(
            geo.get("country_code"),
            geo.get("is_hosting"),
            existing_labels=labels,
            exclude_label=row.label,
        )
    elif not label:
        label = "待命名"
    enrich_fields: dict[str, Any] = {
        "latency_ms": latency,
        "last_tested_at": now,
        "last_test_ok": ok,
        "country_code": (geo or {}).get("country_code") or row.country_code,
        "reg_country": (geo or {}).get("reg_country"),
        "isp": (geo or {}).get("isp"),
        "org": (geo or {}).get("org"),
        "is_hosting": (geo or {}).get("is_hosting"),
        "announced_asn": (geo or {}).get("announced_asn"),
        "announced_prefix": (geo or {}).get("announced_prefix"),
        "label": label,
        "enrich_pending": False,
    }
    # 解析 IP 快照：geo 里有 ip 才写，解析失败不覆盖旧值。
    if geo and geo.get("ip"):
        enrich_fields["resolved_ip"] = geo["ip"]
        enrich_fields["resolved_at"] = now
    update_proxy_enrichment(proxy_id, **enrich_fields)
    return {
        "ok": ok,
        "latency_ms": latency,
        "blocked": False,
        "country_code": (geo or {}).get("country_code"),
        "label": label,
    }


async def enrich_unknown_proxies(limit: int = _GEO_ENRICH_BATCH) -> int:
    """给还没有归属地的代理补归属地（每轮最多 limit 条，间隔节流）。"""
    rows = [r for r in list_proxy_rows() if not r.country_code][:limit]
    for row in rows:
        await enrich_proxy(row.id)
        await asyncio.sleep(_GEO_ENRICH_INTERVAL)
    return len(rows)


# ---------- 账号绑定 ----------


def get_account_proxy_binding(account_name: str) -> dict:
    """账号当前的代理绑定（mode / proxy_id / 展示标签 / 生效 URL）。"""
    from backend.services.config import get_config_service

    profile = get_account_profile(account_name) or {}
    mode = (profile.get("proxy_mode") or "").strip().lower()
    if mode not in PROXY_MODES:
        # 旧账号没有 proxy_mode：有字符串 → custom，没有 → inherit
        mode = "custom" if (profile.get("proxy") or "").strip() else "inherit"
    proxy_id = profile.get("proxy_id")
    proxy_url = (profile.get("proxy") or "").strip() or None
    global_proxy = get_config_service().get_global_proxy()

    if mode == "pool" and proxy_id:
        row = get_proxy_row(str(proxy_id))
        if row is None:
            return {
                "mode": "pool",
                "proxy_id": str(proxy_id),
                "proxy_label": None,
                "effective_url": None,
                "effective_label": "代理已删除，请重新选择",
                "dangling": True,
            }
        return {
            "mode": "pool",
            "proxy_id": str(proxy_id),
            "proxy_label": row.label or canonical_display_url(row),
            "effective_url": canonical_url(row),
            "effective_label": row.label or canonical_display_url(row),
            "dangling": False,
        }
    if mode == "custom" and proxy_url:
        display = format_proxy_url(proxy_url) or proxy_url
        return {
            "mode": "custom",
            "proxy_id": None,
            "proxy_label": None,
            "effective_url": proxy_url,
            "effective_label": display,
            "dangling": False,
        }
    if mode == "direct":
        return {
            "mode": "direct",
            "proxy_id": None,
            "proxy_label": None,
            "effective_url": None,
            "effective_label": "直连",
            "dangling": False,
        }
    # inherit
    if global_proxy and str(global_proxy).strip():
        display = format_proxy_url(str(global_proxy).strip()) or "全局代理"
        return {
            "mode": "inherit",
            "proxy_id": None,
            "proxy_label": None,
            "effective_url": str(global_proxy).strip(),
            "effective_label": f"继承全局代理（{display}）",
            "dangling": False,
        }
    return {
        "mode": "inherit",
        "proxy_id": None,
        "proxy_label": None,
        "effective_url": None,
        "effective_label": "继承全局代理（未设置）",
        "dangling": False,
    }


def resolve_account_proxy_url(account_name: str) -> Optional[str]:
    """账号生效代理 URL（None = 直连）。池子行被删则视为直连并记警告。"""
    binding = get_account_proxy_binding(account_name)
    if binding.get("dangling"):
        logger.warning("账号 %s 绑定的代理已被删除，视为直连", account_name)
    return binding.get("effective_url")


def is_account_online(account_name: str) -> bool:
    """账号当前是否有已连接的客户端（内存里）或正被任务持有。"""
    try:
        from tg_signer.core.client import (
            _CLIENT_INSTANCES,
            get_client_refcount,
        )
    except Exception:
        return False
    try:
        session_dir = get_settings().resolve_session_dir()
        base_key = str(Path(session_dir).joinpath(account_name).resolve())
    except Exception:
        return False
    for key, client in list(_CLIENT_INSTANCES.items()):
        if key != base_key and not key.startswith(base_key + "::"):
            continue
        if getattr(client, "is_connected", False):
            return True
        if get_client_refcount(key) > 0:
            return True
    return False


async def ensure_proxy_dict_usable(
    proxy_dict: Optional[dict], *, label: str = "代理"
) -> None:
    """绑定前探活拦截：对要绑定的代理做一次真实握手探活。

    proxy_dict 为 None（直连）直接放行。pool/custom 走
    probe_proxy_exit（force=True 强制 fresh 探测，manual=True 不计
    熔断），握手不通过就抛 ValueError，调用方拒绝绑定。
    只做探测，不写库、不改绑定。
    """
    if not proxy_dict:
        return
    from backend.utils.proxy import probe_proxy_exit

    outcome = await probe_proxy_exit(proxy_dict, force=True, manual=True)
    if outcome.status.name != "OK":
        raise ValueError(
            f"PROXY_PROBE_BLOCKED: {label}探活失败"
            f"（{outcome.code}：{outcome.detail}），请换一个代理或改直连"
        )


def set_account_proxy_binding(
    account_name: str,
    mode: str,
    proxy_id: Optional[str] = None,
    proxy_url: Optional[str] = None,
) -> dict:
    """设置账号代理绑定。账号正忙（有操作正在用它）时拒绝修改，稍后再试。"""
    mode = (mode or "").strip().lower()
    if mode not in PROXY_MODES:
        raise ValueError(f"proxy_mode 必须是 {PROXY_MODES} 之一")
    if is_account_online(account_name):
        raise RuntimeError(
            "ONLINE_PROXY_CHANGE_BLOCKED: 账号正忙（正在执行操作），请稍后再试"
        )
    if mode == "pool":
        if not proxy_id:
            raise ValueError("指定代理需要 proxy_id")
        row = get_proxy_row(str(proxy_id))
        if row is None:
            raise ValueError("指定的代理不存在")
        set_account_profile(
            account_name, proxy_mode="pool", proxy_id=str(proxy_id), proxy=""
        )
        return get_account_proxy_binding(account_name)
    if mode == "custom":
        url = (proxy_url or "").strip()
        if not url:
            raise ValueError("自定义线路需要填写代理 URL")
        if build_proxy_dict(url) is None:
            raise ValueError("PROXY_INVALID_BLOCKED: 代理 URL 无效")
        set_account_profile(account_name, proxy_mode="custom", proxy_id=None, proxy=url)
        return get_account_proxy_binding(account_name)
    if mode == "direct":
        set_account_profile(account_name, proxy_mode="direct", proxy_id=None, proxy="")
        return get_account_proxy_binding(account_name)
    set_account_profile(account_name, proxy_mode="inherit", proxy_id=None, proxy="")
    return get_account_proxy_binding(account_name)


def _route_display_name(account_name: str, profile: dict) -> str:
    """路由列表上行展示名：profile 的 label → username → name → account key。"""
    for key in ("label", "username", "name"):
        value = profile.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return account_name


def _route_phone(account_name: str, profile: dict) -> Optional[str]:
    """路由列表下行手机号：profile 的 phone，没有则 account key 本身是
    手机号（全数字且长度 >= 10）时用它，否则为 None。"""
    phone = profile.get("phone")
    if isinstance(phone, str) and phone.strip():
        return phone.strip()
    if isinstance(phone, int):
        return str(phone)
    key = (account_name or "").strip()
    if key.isdigit() and len(key) >= 10:
        return key
    return None


def list_account_routes() -> list[dict]:
    """账号路由列表：每个账号一行，含当前线路与在线状态。"""
    routes = []
    try:
        store_accounts = _load_account_store().get("accounts") or {}
    except Exception:
        store_accounts = {}
    for name in list_account_names():
        binding = get_account_proxy_binding(name)
        entry = store_accounts.get(name)
        profile = (
            entry if isinstance(entry, dict) else (get_account_profile(name) or {})
        )
        routes.append(
            {
                "account_name": name,
                "display_name": _route_display_name(name, profile),
                "phone": _route_phone(name, profile),
                "mode": binding["mode"],
                "proxy_id": binding.get("proxy_id"),
                "proxy_label": binding.get("proxy_label"),
                "effective_label": binding["effective_label"],
                "online": is_account_online(name),
            }
        )
    return routes


# ---------- 订阅设置 ----------


def _subscription_file() -> Path:
    return get_settings().resolve_workdir() / _SUBSCRIPTION_FILE


def get_subscription_url() -> Optional[str]:
    try:
        data = json.loads(_subscription_file().read_text(encoding="utf-8"))
        url = (data or {}).get("url")
        return url.strip() if isinstance(url, str) and url.strip() else None
    except Exception:
        return None


def get_effective_subscription_url() -> str:
    return get_subscription_url() or DEFAULT_SUBSCRIPTION_URL


def set_subscription_url(url: Optional[str]) -> Optional[str]:
    """保存订阅链接；传空恢复默认链接。"""
    cleaned = (url or "").strip() or None
    write_json_atomic(
        _subscription_file(),
        {"url": cleaned, "updated_at": utc_now_iso()},
    )
    return cleaned


# ---------- 订阅同步（后台任务） ----------


def sync_job_state() -> dict:
    return dict(_sync_job)


def test_all_job_state() -> dict:
    return dict(_test_all_job)


def cleanup_job_state() -> dict:
    return dict(_cleanup_job)


async def _fetch_subscription_text(url: str) -> str:
    import httpx

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(url, headers={"User-Agent": "tg-signpulse-proxy-sync"})
        resp.raise_for_status()
        return resp.text


async def run_proxy_sync() -> dict:
    """订阅同步：拉取 → 解析 → 20 并发 TCP 测试 → 只保留连通的自动代理。

    手动代理永不删改；不在新列表里的自动代理删除（绑了它的账号先实测，
    通的留着）；还在订阅里、只是这轮 TCP 没通过的，先实测 Telegram 握手
    再定生死，不因单次 TCP 抖动误删；中伊自动代理直接剔除。
    """
    from backend.services.telegram.proxy_parse import parse_subscription_text
    from backend.utils.time import utc_now_naive

    global _sync_job
    if _sync_job.get("status") == "running":
        return dict(_sync_job)
    _sync_job.update(
        {
            "status": "running",
            "fetched": 0,
            "tested": 0,
            "added": 0,
            "kept": 0,
            "removed": 0,
            "blocked_removed": 0,
            "telegram_failed": 0,
            "dedup_skipped": 0,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
    )
    try:
        sync_url = get_effective_subscription_url()
        text = await _fetch_subscription_text(sync_url)
        candidates = parse_subscription_text(text)
        _sync_job["fetched"] = len(candidates)
        # 订阅里全部候选的去重 key（不管 TCP 过没过）：删代理时用它区分
        # “供应商下架了”和“还在订阅里、只是这轮 TCP 没通过”。
        sub_keys = {
            _dedup_key(c["ptype"], c["host"], c["port"], c.get("secret"))
            for c in candidates
        }

        # 手动代理按短键（不含 secret）也跳过，避免同址不同 secret 的重复
        manual_short_keys = {
            (r.ptype, r.host.lower(), r.port)
            for r in list_proxy_rows()
            if r.source != "freeproxydb"
        }
        auto_map = {
            _dedup_key(r.ptype, r.host, r.port, _decrypt(r.secret)): r.id
            for r in list_proxy_rows()
            if r.source == "freeproxydb"
        }

        sem = asyncio.Semaphore(20)

        async def _test_one(cand: dict) -> tuple[bool, Optional[int]]:
            async with sem:
                return await tcp_test_async(cand["host"], cand["port"], timeout=3.0)

        results = await asyncio.gather(*[_test_one(c) for c in candidates])
        # TCP 通之后，对新候选（不在池子里）再做 Telegram 连通探测；
        # TCP 通但 Telegram 握手失败的直接剔除，不入库。已在池子里的
        # 只按原来更新延迟，不在这里删（删死节点是“全部检测/清理”的事）。
        from backend.utils.proxy import ProxyProbeStatus, probe_proxy_exit

        async def _probe_one(cand: dict) -> bool:
            async with sem:
                pd = _proxy_dict_for_candidate(cand)
                if pd is None:
                    return False
                try:
                    outcome = await probe_proxy_exit(pd, force=True, manual=True)
                    return outcome.status == ProxyProbeStatus.OK
                except Exception:
                    return False

        new_cands = []
        for cand, (reachable, _lat) in zip(candidates, results, strict=True):
            key = _dedup_key(
                cand["ptype"], cand["host"], cand["port"], cand.get("secret")
            )
            short_key = (cand["ptype"], cand["host"].lower(), cand["port"])
            if not reachable or short_key in manual_short_keys or key in auto_map:
                continue
            new_cands.append(cand)
        probe_ok_map: dict[int, bool] = {}
        if new_cands:
            probe_results = await asyncio.gather(*[_probe_one(c) for c in new_cands])
            probe_ok_map = {
                id(c): ok for c, ok in zip(new_cands, probe_results, strict=True)
            }
        passed_auto_keys: set[tuple] = set()
        # 池子里已有的入口 IP（resolved_ip = DNS 解析 host 得到的接入地址）：
        # 同一入口只留一个代理，不同端口也算重复。
        # 同步只认 (类型, host, 端口, secret) 会把同 IP 不同端口的重复项
        # 全加回来（2026-12-01 去重 490→180 后一轮同步就加回 272 条）。
        import ipaddress

        existing_ips: set[str] = set()
        for _row in list_proxy_rows():
            _rip = (_row.resolved_ip or "").strip()
            if not _rip:
                continue
            try:
                ipaddress.ip_address(_rip)
            except ValueError:
                continue
            existing_ips.add(_rip)
        now = utc_now_naive()
        for cand, (reachable, latency) in zip(candidates, results, strict=True):
            key = _dedup_key(
                cand["ptype"], cand["host"], cand["port"], cand.get("secret")
            )
            short_key = (cand["ptype"], cand["host"].lower(), cand["port"])
            if short_key in manual_short_keys:
                continue
            _sync_job["tested"] += 1
            if not reachable:
                continue
            if key in auto_map:
                passed_auto_keys.add(key)
                _sync_job["kept"] += 1
                update_proxy_enrichment(
                    auto_map[key],
                    latency_ms=latency,
                    last_tested_at=now,
                    last_test_ok=True,
                )
                continue
            if not probe_ok_map.get(id(cand), False):
                # TCP 通但 Telegram 不通：直接剔除，不入库
                _sync_job["telegram_failed"] = _sync_job.get("telegram_failed", 0) + 1
                continue
            # 同入口 IP 跳过：池子里已有这个 IP（不管端口），不再重复入库。
            # 解析失败（对面网络死了）时不猜 IP，走正常入库，归属地补全时再定。
            _cand_ip = await _resolve_ip(cand["host"])
            if _cand_ip and _cand_ip in existing_ips:
                _sync_job["dedup_skipped"] = _sync_job.get("dedup_skipped", 0) + 1
                continue
            try:
                row = create_proxy(
                    ptype=cand["ptype"],
                    host=cand["host"],
                    port=cand["port"],
                    username=cand.get("username"),
                    password=cand.get("password"),
                    secret=cand.get("secret"),
                    label=f"自动 {cand['ptype']} {cand['host']}",
                    source="freeproxydb",
                    auto_name=False,
                )
            except ValueError as exc:
                # 订阅源里的个别脏数据（如非法 MTProto secret）只跳过这一条，
                # 绝不能让整轮同步报错中断（之前一个坏 secret 就把整轮标 error，
                # 后面的补归属地/中伊剔除/过期清理全都没跑）。
                logger.warning(
                    "订阅同步跳过无效代理 %s:%s: %s",
                    cand["host"],
                    cand["port"],
                    exc,
                )
                continue
            passed_auto_keys.add(key)
            _sync_job["added"] += 1
            if _cand_ip:
                existing_ips.add(_cand_ip)
            # 新加的自动代理后台补归属地（不阻塞同步结果）
            asyncio.create_task(enrich_proxy(row.id))

        # 补归属地（只补还没有的，每轮最多 100 条）
        await enrich_unknown_proxies()

        # 已绑定账号数的快照：同步删代理时，已被账号绑定的跳过
        # （中伊）或先实测（不在新列表），不因“不在新列表”误删用户选中的代理。
        bound_counts = accounts_count_by_proxy()

        # 已知中伊的自动代理剔除，不管它在不在新列表里
        # （已被账号绑定的跳过，不删用户选中的代理）
        for row in list_proxy_rows():
            if row.source != "freeproxydb":
                continue
            if is_blocked_geo(
                {"country_code": row.country_code, "reg_country": row.reg_country}
            ):
                if bound_counts.get(str(row.id), 0) > 0:
                    _sync_job["kept_in_use"] = _sync_job.get("kept_in_use", 0) + 1
                    continue
                delete_proxy_row(row.id)
                _sync_job["blocked_removed"] += 1
        # 不在新列表里或这次 TCP 没通过的自动代理删除。
        # 已绑定的先实测 Telegram 握手：通的留着，只删真死了的。
        # 没人用的：如果还在订阅里（只是这轮 TCP 没通过），也先实测再定
        # 生死——单次 TCP 抖动不直接删（2026-12-03 同步误删 111 个 DE 的
        # 教训：都在订阅里、TCP 也活着，只因那轮测试没通过就被删了）。
        # 只有供应商真下架了（不在订阅里）且没人用的，才直接删。
        for row in list_proxy_rows():
            if row.source != "freeproxydb":
                continue
            key = _dedup_key(row.ptype, row.host, row.port, _decrypt(row.secret))
            if key not in passed_auto_keys:
                bound = bound_counts.get(str(row.id), 0) > 0
                if bound or key in sub_keys:
                    pd = proxy_dict_for_row(row)
                    alive = False
                    if pd is not None:
                        try:
                            outcome = await probe_proxy_exit(
                                pd, force=True, manual=True
                            )
                            alive = outcome.status == ProxyProbeStatus.OK
                        except Exception:
                            alive = False
                    if alive:
                        if bound:
                            _sync_job["kept_in_use"] = (
                                _sync_job.get("kept_in_use", 0) + 1
                            )
                        else:
                            _sync_job["kept"] = _sync_job.get("kept", 0) + 1
                        continue
                    # 死了：删，绑它的号故障转移（同国家->同地区组->任意空闲->直连兜底）
                delete_proxy_row(row.id)
                _sync_job["removed"] += 1
        _sync_job["status"] = "done"
    except Exception as exc:
        logger.exception("代理订阅同步失败: %s", exc)
        _sync_job["status"] = "error"
        _sync_job["error"] = str(exc)[:300]
    finally:
        _sync_job["finished_at"] = utc_now_iso()
    return dict(_sync_job)


async def run_proxy_dedup() -> dict:
    """按入口 IP 去重：同一入口只留一个代理（优先绑了账号的，再延迟最低、
    最早创建），其余没人用的删掉。先把 resolved_ip 为空/非法的补解析出来。

    原来是宿主机 cron 用独立进程跑（docker exec），与面板进程同时写同一个
    SQLite WAL 库，跨进程 WAL 状态对不上会让面板连接报 disk I/O error
    （2026-12-08）。搬进面板进程后只有一个写者，消除这个隐患。
    """
    result = {
        "backfilled": 0,
        "dup_groups": 0,
        "removed": 0,
        "remaining": 0,
        "skipped": False,
    }
    # 同步正在跑时不去重，避免删掉同步刚加进来还没处理完的代理
    if _sync_job.get("status") == "running":
        result["skipped"] = True
        logger.info("代理去重跳过：订阅同步正在运行")
        return result

    def _valid_ip(value: str) -> bool:
        try:
            ipaddress.ip_address(value)
            return True
        except ValueError:
            return False

    # 1) 补解析空/非法 resolved_ip（动态 DNS 域名解析时好时坏，漏网的在这里补）
    for row in list_proxy_rows():
        rip = (row.resolved_ip or "").strip()
        if rip and _valid_ip(rip):
            continue
        ip = await _resolve_ip(row.host)
        if ip:
            update_proxy_enrichment(row.id, resolved_ip=ip)
            result["backfilled"] += 1

    # 2) 按入口 IP 分组，找重复组（同一入口 = 同一台服务器，不同端口也算重复）
    groups: dict[str, list] = {}
    for row in list_proxy_rows():
        rip = (row.resolved_ip or "").strip()
        if not _valid_ip(rip):
            continue
        groups.setdefault(rip, []).append(row)
    dups = {ip: group for ip, group in groups.items() if len(group) > 1}
    result["dup_groups"] = len(dups)
    if not dups:
        result["remaining"] = len(list_proxy_rows())
        logger.info(
            "代理去重：补解析 %s，无重复，池子 %s 条",
            result["backfilled"],
            result["remaining"],
        )
        return result

    # 3) 每组留一个：优先绑了账号的，再延迟最低、最早创建；只删没人用的
    counts = accounts_count_by_proxy()

    def _rank(row: Any) -> tuple:
        return (
            0 if counts.get(str(row.id), 0) > 0 else 1,
            row.latency_ms if row.latency_ms is not None else 10**9,
            row.created_at.isoformat() if row.created_at else "9999",
        )

    victims = []
    for ip, group in dups.items():
        ordered = sorted(group, key=_rank)
        keeper = ordered[0]
        for victim in ordered[1:]:
            if counts.get(str(victim.id), 0) > 0:
                # 同一入口下有多个绑了账号的代理：都不删，避免把账号挤走
                logger.warning(
                    "代理去重保留绑定的重复代理 %s (%s) -> IP %s",
                    victim.label,
                    victim.host,
                    ip,
                )
                continue
            victims.append(victim)
            logger.info(
                "代理去重删 %s (%s) -> IP %s | 留 %s",
                victim.label,
                victim.host,
                ip,
                keeper.label,
            )

    for victim in victims:
        delete_proxy_row(str(victim.id))
        result["removed"] += 1

    result["remaining"] = len(list_proxy_rows())
    logger.info(
        "代理去重：补解析 %s，重复组 %s，删除 %s，池子剩 %s 条",
        result["backfilled"],
        result["dup_groups"],
        result["removed"],
        result["remaining"],
    )
    return result


async def _proxy_sync_loop() -> None:
    """启动约 5 分钟后首轮同步，之后每 24 小时一轮。"""
    await asyncio.sleep(300)
    while True:
        try:
            await run_proxy_sync()
        except Exception as exc:
            logger.warning("代理订阅同步失败: %s", exc)
        await asyncio.sleep(24 * 3600)


def start_proxy_sync_loop() -> None:
    """在应用启动时调用一次；重复调用不重复启动。"""
    global _sync_loop_started
    if _sync_loop_started:
        return
    _sync_loop_started = True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(_proxy_sync_loop())


# ---------- 检测全部 / 测速（后台任务） ----------


async def run_test_all(mode: str = "probe") -> dict:
    """检测全部代理：probe = 真实探测（出口 IP / mtproto 握手），
    tcp = 仅 TCP 端口测速（只更新延迟，不改通断判定）。"""
    global _test_all_job
    if _test_all_job.get("status") == "running":
        return dict(_test_all_job)
    rows = list_proxy_rows()
    _test_all_job.update(
        {
            "status": "running",
            "mode": mode,
            "total": len(rows),
            "done": 0,
            "ok": 0,
            "fail": 0,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
    )
    try:
        sem = asyncio.Semaphore(10)

        async def _test_one(row: Proxy) -> None:
            from backend.utils.time import utc_now_naive

            async with sem:
                now = utc_now_naive()
                if mode == "tcp":
                    ok, latency = await tcp_test_async(row.host, row.port)
                    update_proxy_enrichment(
                        row.id, latency_ms=latency, last_tested_at=now
                    )
                    record_proxy_test(
                        row.id,
                        ok=ok,
                        latency_ms=latency,
                        code="TCP_OK" if ok else "PROXY_CONNECT_FAILED",
                        source="auto",
                    )
                else:
                    proxy_dict = proxy_dict_for_row(row)
                    if proxy_dict is None:
                        ok = False
                        record_proxy_test(
                            row.id,
                            ok=False,
                            code="PROXY_NOT_CONFIGURED",
                            source="auto",
                        )
                    else:
                        outcome = await probe_proxy_exit(proxy_dict)
                        ok = outcome.status.name == "OK"
                        update_proxy_enrichment(
                            row.id,
                            latency_ms=outcome.latency_ms if ok else None,
                            last_tested_at=now,
                            last_test_ok=ok,
                        )
                        record_proxy_test(
                            row.id,
                            ok=ok,
                            latency_ms=outcome.latency_ms if ok else None,
                            code=outcome.code,
                            source="auto",
                        )
                _test_all_job["done"] += 1
                _test_all_job["ok" if ok else "fail"] += 1

        await asyncio.gather(*[_test_one(r) for r in rows])
        _test_all_job["status"] = "done"
    except Exception as exc:
        logger.exception("检测全部代理失败: %s", exc)
        _test_all_job["status"] = "error"
        _test_all_job["error"] = str(exc)[:300]
    finally:
        _test_all_job["finished_at"] = utc_now_iso()
    return dict(_test_all_job)


async def run_cleanup_blocked() -> dict:
    """一键清理中伊代理：扫全部代理（含手动），宣告或注册任一是 CN/IR
    就删，绑了它的账号改回直连；没归属地的先查一次再判断，
    查不到的不乱删。"""
    global _cleanup_job
    if _cleanup_job.get("status") == "running":
        return dict(_cleanup_job)
    rows = list_proxy_rows()
    _cleanup_job.update(
        {
            "status": "running",
            "total": len(rows),
            "done": 0,
            "removed": 0,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
    )
    try:
        for row in rows:
            geo = None
            if not row.country_code and not row.reg_country:
                geo = await lookup_geo(row.host)
                await asyncio.sleep(_GEO_ENRICH_INTERVAL)
            known = {
                "country_code": row.country_code,
                "reg_country": row.reg_country,
            }
            if geo:
                known = {
                    "country_code": geo.get("country_code"),
                    "reg_country": geo.get("reg_country"),
                }
            if is_blocked_geo(known):
                delete_proxy_row(row.id)
                _cleanup_job["removed"] += 1
            _cleanup_job["done"] += 1
        _cleanup_job["status"] = "done"
    except Exception as exc:
        logger.exception("清理中伊代理失败: %s", exc)
        _cleanup_job["status"] = "error"
        _cleanup_job["error"] = str(exc)[:300]
    finally:
        _cleanup_job["finished_at"] = utc_now_iso()
    return dict(_cleanup_job)
