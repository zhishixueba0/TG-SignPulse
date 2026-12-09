"""TelegramService mixin: accounts."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.core.config import get_settings
from backend.services.sign_task_chats import is_invalid_session_error
from backend.services.telegram.sessions import (
    _login_sessions,
    _qr_login_sessions,
    _release_login_session,
)
from backend.utils.account_locks import (
    AccountLockTimeout,
    acquire_account_lock_with_timeout,
)
from backend.utils.names import natural_sort_key, validate_storage_name
from backend.utils.proxy import build_proxy_dict
from backend.utils.storage import move_storage_path
from backend.utils.tg_session import (
    dc_location_label,
    delete_account_session_string,
    delete_session_string_file,
    get_account_profile,
    get_account_session_identity,
    get_account_session_string,
    get_account_status,
    get_session_mode,
    is_string_session_mode,
    list_account_names,
    load_account_session_string,
    load_session_string_file,
    mark_client_online,
    set_account_identity,
    set_account_profile,
    set_account_status,
)
from backend.utils.time import utc_now_iso_z

# 账号列表缓存 TTL（秒）：profile 变更后最多 N 秒内自动刷新，
# 与登录/删除流程的显式置 None 失效互补
ACCOUNTS_CACHE_TTL_SECONDS = 5.0

settings = get_settings()


logger = logging.getLogger("backend.telegram.accounts")


def _session_file_info(session_file) -> tuple[bool, int]:
    """单次 stat 返回 (exists, size)，避免 exists()+stat() 双重系统调用竞态。"""
    try:
        p = Path(session_file)
        return True, p.stat().st_size
    except (OSError, ValueError, TypeError):
        return False, 0


# 与设备画像池约定的画像字段，注入 Pyrogram Client 时逐项透传
_DEVICE_PROFILE_KEYS = (
    "device_model",
    "system_version",
    "app_version",
    "lang_code",
    "system_lang_code",
)


def _resolve_proxy_and_device_kwargs(
    account_name: str,
) -> tuple[Optional[dict], Dict[str, Any]]:
    """解析账号生效代理与设备画像参数。

    代理字符串非法时抛出 ValueError("PROXY_INVALID_BLOCKED")，而不是静默降级为
    直连——静默降级等价于绕过全局代理策略与出口 IP 校验。
    生效代理走 proxy_store 的绑定解析（池子绑定 / 自定义 URL /
    继承全局 / 直连），不在此处重复拼逻辑。
    """
    from backend.services.telegram.proxy_store import resolve_account_proxy_url

    try:
        profile = get_account_profile(account_name) or {}
    except Exception as e:
        logger.debug("读取账号 profile 失败 %s: %s", account_name, e)
        profile = {}

    proxy_value = resolve_account_proxy_url(account_name)

    proxy_dict = None
    if proxy_value and str(proxy_value).strip():
        proxy_dict = build_proxy_dict(str(proxy_value).strip())
        if not proxy_dict:
            raise ValueError("PROXY_INVALID_BLOCKED")

    device_kwargs: Dict[str, Any] = {}
    device_profile = profile.get("device_profile")
    if isinstance(device_profile, dict):
        for key in _DEVICE_PROFILE_KEYS:
            if device_profile.get(key):
                device_kwargs[key] = device_profile[key]

    return proxy_dict, device_kwargs


def mark_account_connected(account_name: str) -> None:
    """标记账号登录成功（status=connected），供手机号/扫码登录成功路径统一调用。"""
    set_account_status(
        account_name,
        status="connected",
        message="",
        code="OK",
        needs_relogin=False,
    )


class TelegramAccountsMixin:
    @staticmethod
    def _normalize_account_name(account_name: str) -> str:
        return validate_storage_name(account_name, field_name="account_name")

    @staticmethod
    def _account_status_payload(account_name: str) -> Dict[str, Any]:
        status = get_account_status(account_name)
        return {
            "status": status.get("status") or "connected",
            "status_message": status.get("message") or "",
            "status_code": status.get("code"),
            "status_checked_at": status.get("checked_at"),
            "needs_relogin": bool(status.get("needs_relogin", False)),
        }

    @staticmethod
    def _move_path(source, target) -> None:
        # 实现上提至 backend.utils.storage，与签到任务目录改名共用同一份语义
        move_storage_path(source, target)

    @staticmethod
    def _rename_pending_login_records(
        old_account_name: str, new_account_name: str
    ) -> None:
        for store in (_login_sessions, _qr_login_sessions):
            replacements = []
            for key, value in list(store.items()):
                if not isinstance(value, dict):
                    continue
                if str(value.get("account_name") or "").strip() != old_account_name:
                    continue
                next_key = (
                    key.replace(f"{old_account_name}_", f"{new_account_name}_", 1)
                    if isinstance(key, str) and key.startswith(f"{old_account_name}_")
                    else key
                )
                replacements.append(
                    (key, next_key, {**value, "account_name": new_account_name})
                )

            for old_key, next_key, next_value in replacements:
                store.pop(old_key, None)
                store[next_key] = next_value

    @staticmethod
    def _account_entry(
        account_name: str,
        session_file: Path,
        session_exists: bool,
        session_size: int,
        profile: Dict[str, Any],
    ) -> Dict[str, Any]:
        """构造账号列表条目：session 文件、profile 元数据与运行状态合并为单一 dict。

        富信息字段（卡片展示用，全部离线可读，缺失就留空不伪造）：
        user_id / dc_id 来自 .session 的 sessions 表；phone / username /
        first_name 来自上次 get_me 成功后缓存的身份信息；added_at 是
        面板添加时间（老账号没有，返回 None）；proxy_* 来自代理绑定。
        """
        from backend.services.telegram.proxy_store import get_account_proxy_binding
        from backend.utils.registration_estimate import estimate_registration_month

        binding = get_account_proxy_binding(account_name)
        identity = get_account_session_identity(account_name) or {}
        dc_id = identity.get("dc_id")
        # 注册日期第一步：user_id 离线估计（纯函数，零新增调用）。
        # 表外账号只给“之后/之前”（source=bound_after/bound_before），
        # 绝不把钳制值当估计月。
        user_id = identity.get("user_id") or profile.get("user_id")
        est_month, est_status = estimate_registration_month(user_id)
        est_source = (
            "user_id"
            if est_status == "aprox"
            else (
                "bound_after"
                if est_status == "newer_than"
                else ("bound_before" if est_status == "older_than" else None)
            )
        )
        return {
            "name": account_name,
            "session_file": str(session_file),
            "exists": session_exists,
            "size": session_size,
            "remark": profile.get("remark"),
            "proxy": profile.get("proxy"),
            "tags": profile.get("tags") or [],
            "device_family": profile.get("device_family"),
            "device_profile": profile.get("device_profile"),
            "user_id": user_id,
            "dc_id": dc_id,
            "dc_location": dc_location_label(dc_id),
            # 手机号：profile 缓存优先，缺失时用 session 里 peers 表缓存的本人号码
            # （有效会话本地就有，不用等 get_me）。
            "phone": profile.get("phone") or identity.get("phone"),
            "username": profile.get("username"),
            "first_name": profile.get("first_name"),
            "proxy_mode": binding["mode"],
            "proxy_id": binding.get("proxy_id"),
            "proxy_label": binding.get("proxy_label") or binding["effective_label"],
            "added_at": profile.get("created_at"),
            "registered_est_month": est_month,
            "registered_est_source": est_source,
            "registered_est_checked_at": utc_now_iso_z() if est_month else None,
            # 自定义顺序（Batch 2，None=尚未回填）与暂停标志（Batch 5）
            "sort_order": profile.get("sort_order"),
            "paused": bool(profile.get("paused", False)),
            # SpamBot 限制检测（Batch 3，双向检测）：卡片限制行读取
            "spam_status": profile.get("spam_status"),
            "spam_reply": profile.get("spam_reply"),
            "spam_checked_at": profile.get("spam_checked_at"),
            "spam_summary": profile.get("spam_summary"),
            "spam_until": profile.get("spam_until"),
            "bidirectional": profile.get("bidirectional"),
        }

    def list_accounts(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """
        获取所有账号列表（基于 session 文件）

        Returns:
            账号列表，每个账号包含：
            - name: 账号名称
            - session_file: session 文件路径
            - exists: session 文件是否存在
            - size: 文件大小（字节）
        """
        # 账号列表缓存带短 TTL：防止 profile（备注/代理）变更后缓存永久过期，
        # 又不至于让每次请求都重扫 session 目录
        if self._accounts_cache is not None and not force_refresh:
            if (
                time.monotonic() - getattr(self, "_accounts_cache_ts", 0.0)
                < ACCOUNTS_CACHE_TTL_SECONDS
            ):
                return [
                    {**acc, **self._account_status_payload(acc.get("name", ""))}
                    for acc in self._accounts_cache
                ]
            # TTL 过期：降级为强制重扫
            self._accounts_cache = None

        accounts = []

        pending_accounts = set()
        for data in _login_sessions.values():
            name = data.get("account_name")
            if name:
                pending_accounts.add(name)
        for data in _qr_login_sessions.values():
            name = data.get("account_name")
            status = data.get("status")
            if name and status != "success":
                pending_accounts.add(name)

        # 扫描 session 目录
        try:
            if is_string_session_mode():
                seen = set()
                for session_file in self.session_dir.glob("*.session_string"):
                    account_name = session_file.stem
                    if not account_name:
                        continue
                    seen.add(account_name)
                    if account_name in pending_accounts:
                        continue
                    profile = get_account_profile(account_name)
                    # 单次 stat 取两值：避免 exists/stat 双调用的开销与间隙不一致
                    session_exists, session_size = _session_file_info(session_file)
                    accounts.append(
                        {
                            **self._account_entry(
                                account_name,
                                session_file,
                                session_exists,
                                session_size,
                                profile,
                            ),
                            **self._account_status_payload(account_name),
                        }
                    )

                for account_name in list_account_names():
                    if account_name in seen:
                        continue
                    if account_name in pending_accounts:
                        continue
                    session_file = self.session_dir / f"{account_name}.session_string"
                    profile = get_account_profile(account_name)
                    session_exists, session_size = _session_file_info(session_file)
                    accounts.append(
                        {
                            **self._account_entry(
                                account_name,
                                session_file,
                                session_exists,
                                session_size,
                                profile,
                            ),
                            **self._account_status_payload(account_name),
                        }
                    )
            else:
                for session_file in self.session_dir.glob("*.session"):
                    account_name = session_file.stem  # 文件名（不含扩展名）
                    if not account_name:
                        continue
                    profile = get_account_profile(account_name)

                    if account_name in pending_accounts:
                        continue

                    session_exists, session_size = _session_file_info(session_file)
                    if session_size == 0:
                        try:
                            session_file.unlink(missing_ok=True)
                        except Exception:
                            pass
                        continue
                    accounts.append(
                        {
                            **self._account_entry(
                                account_name,
                                session_file,
                                session_exists,
                                session_size,
                                profile,
                            ),
                            **self._account_status_payload(account_name),
                        }
                    )

            # 自定义顺序（Batch 2）：按 sort_order 返回；老账号缺 sort_order 时
            # 按当前顺序（名称自然序，即回填前的服务端顺序）一次性回填 0..n-1
            # 并落盘，此后新账号由 set_account_profile 取 max+1 追加到末尾。
            if any(not isinstance(a.get("sort_order"), int) for a in accounts):
                ordered = sorted(accounts, key=lambda x: natural_sort_key(x["name"]))
                for idx, entry in enumerate(ordered):
                    entry["sort_order"] = idx
                    try:
                        set_account_profile(entry["name"], sort_order=idx)
                    except Exception as exc:
                        logger.warning("回填账号顺序失败 %s: %s", entry["name"], exc)
                accounts = ordered
            self._accounts_cache = sorted(
                accounts,
                key=lambda x: (
                    x["sort_order"]
                    if isinstance(x.get("sort_order"), int)
                    else 1 << 30,
                    natural_sort_key(x["name"]),
                ),
            )
            self._accounts_cache_ts = time.monotonic()
            return [
                {**acc, **self._account_status_payload(acc.get("name", ""))}
                for acc in self._accounts_cache
            ]
        except Exception as exc:
            # 扫描失败返回空列表是降级行为，但必须留痕：
            # 否则权限/IO/profile 损坏会表现为账号「凭空消失」且无法排查
            logger.warning("账号列表扫描失败，按空列表返回: %s", exc, exc_info=True)
            return []

    def account_exists(self, account_name: str) -> bool:
        """检查账号是否存在"""
        # 优先查缓存
        account_name = self._normalize_account_name(account_name)
        if self._accounts_cache is not None:
            for acc in self._accounts_cache:
                if acc["name"] == account_name:
                    return True
            # 如果缓存里没有，可能是缓存过期，也可是真的没有
            # 保险起见，如果没有找到，还是查一下文件，或者信任缓存？
            # 考虑到 start_login 会更新缓存，应该可以信任。
            # 但为了稳妥，如果缓存没命中，再查文件
            pass

        if is_string_session_mode():
            if get_account_session_string(account_name):
                return True
            if load_session_string_file(self.session_dir, account_name):
                return True
            return False

        session_file = self.session_dir / f"{account_name}.session"
        return session_file.is_file() and session_file.stat().st_size > 0

    async def download_account_avatar(self, account_name: str) -> Optional[bytes]:
        """
        下载账号的 Telegram 头像。

        Returns:
            头像的 JPEG 字节数据，如果没有头像则返回 None
        Raises:
            瞬时错误（网络/会话/限流）向上抛出，由调用方决定是否缓存判定
        """

        account_name = self._normalize_account_name(account_name)

        if not self.account_exists(account_name):
            return None

        try:
            client, proxy_dict = self._build_account_client(
                account_name, no_updates=True
            )
            await self.verify_account_proxy(account_name, proxy_dict)
        except ValueError:
            return None

        try:
            async with acquire_account_lock_with_timeout(account_name, timeout=15.0):
                async with client:
                    me = await asyncio.wait_for(client.get_me(), timeout=10)
                    if not me or not getattr(me, "photo", None):
                        return None

                    # Download the small profile photo
                    photo_bytes = await asyncio.wait_for(
                        client.download_media(me.photo.small_file_id, in_memory=True),
                        timeout=15,
                    )
                    if photo_bytes:
                        photo_bytes.seek(0)
                        return photo_bytes.read()
                    return None
        except Exception as e:
            # 瞬时错误（网络/限流/会话失效）不能与"无头像"混为一谈：抛出让路由层区分
            logger.warning("下载账号头像失败 %s: %s", account_name, e, exc_info=True)
            raise

    async def download_chat_avatar(
        self, account_name: str, chat_id: int
    ) -> Optional[bytes]:
        """
        下载 Chat 对象的头像。

        Returns:
            头像的 JPEG 字节数据，如果没有头像则返回 None
        Raises:
            瞬时错误（网络/会话/限流）向上抛出，由调用方决定是否缓存判定
        """

        account_name = self._normalize_account_name(account_name)

        if not self.account_exists(account_name):
            return None

        try:
            client, proxy_dict = self._build_account_client(
                account_name, no_updates=True
            )
            await self.verify_account_proxy(account_name, proxy_dict)
        except ValueError:
            return None

        try:
            async with acquire_account_lock_with_timeout(account_name, timeout=15.0):
                async with client:
                    chat = await asyncio.wait_for(client.get_chat(chat_id), timeout=10)
                    if not chat or not getattr(chat, "photo", None):
                        return None

                    photo_bytes = await asyncio.wait_for(
                        client.download_media(chat.photo.small_file_id, in_memory=True),
                        timeout=15,
                    )
                    if photo_bytes:
                        photo_bytes.seek(0)
                        return photo_bytes.read()
                    return None
        except Exception as e:
            # 瞬时错误不能与"该 chat 无头像"混为一谈：抛出让路由层区分
            logger.warning(
                "下载 Chat 头像失败 %s/%s: %s",
                account_name,
                chat_id,
                e,
                exc_info=True,
            )
            raise

    def _build_account_client(
        self,
        account_name: str,
        no_updates: bool = True,
        api_id: Optional[int] = None,
        api_hash: Optional[str] = None,
    ):
        """
        构建账号客户端（辅助方法，减少代码重复）。

        返回 (client, proxy_dict) 元组。显式传入 api_id/api_hash 时
        （如会话导出：候选与主客户端用同一份解析后的凭据），
        新建客户端用这份凭据；已缓存的客户端仍按原有缓存语义复用
        （跨应用 Accept 本身是允许的，见导出 RCA）。
        """
        from tg_signer.core import get_client

        account_name = self._normalize_account_name(account_name)

        proxy_dict, device_kwargs = _resolve_proxy_and_device_kwargs(account_name)

        session_file = self.session_dir / f"{account_name}.session"
        if not is_string_session_mode() and not (
            session_file.is_file() and session_file.stat().st_size > 0
        ):
            raise FileNotFoundError(f"账号 {account_name} 的 session 文件不存在或为空")

        session_mode = get_session_mode()
        session_string = None
        in_memory = False
        if session_mode == "string":
            session_string = load_account_session_string(
                account_name,
                session_dir=self.session_dir,
                session_mode=session_mode,
            )
            if not session_string:
                raise ValueError("session_string 不存在或已失效")
            in_memory = True

        # 全局硬熔断检查：若开启但无任何代理，立即阻断
        from backend.services.config import get_config_service

        cfg_svc = get_config_service()
        global_settings = (
            cfg_svc.get_global_settings()
            if hasattr(cfg_svc, "get_global_settings")
            else {}
        )
        if (
            bool(global_settings.get("require_proxy_for_telegram", False))
            and not proxy_dict
        ):
            raise RuntimeError("PROXY_REQUIRED_BLOCKED: Global policy requires proxy")

        client = get_client(
            account_name,
            proxy=proxy_dict,
            workdir=self.session_dir,
            session_string=session_string,
            in_memory=in_memory,
            no_updates=no_updates,
            api_id=api_id,
            api_hash=api_hash,
            **device_kwargs,
        )

        return client, proxy_dict

    async def verify_account_proxy(
        self,
        account_name: str,
        proxy_dict: Optional[dict] = None,
    ) -> None:
        """
        连接前置门禁（在取账号锁前执行）：
        1. 若全局 require_proxy_for_telegram 为 True 且无代理，抛出 PROXY_REQUIRED_BLOCKED；
        2. 若配置了代理，调用 probe_proxy_exit 探测出口 IP：
           - FAILED -> 抛出 RuntimeError("PROXY_PROBE_FAILED: Proxy leaks host IP")
           - UNAVAILABLE -> 若账号策略为 "warn"，记录警告并放行；若为 "strict"（默认），抛出 RuntimeError("PROXY_PROBE_UNAVAILABLE: Proxy endpoint unreachable")
           - OK -> 放行
        """
        from backend.utils.proxy import (
            ProxyProbeStatus,
            build_proxy_dict,
            probe_proxy_exit,
        )

        account_name = self._normalize_account_name(account_name)
        profile = get_account_profile(account_name) or {}

        if proxy_dict is None:
            from backend.services.telegram.proxy_store import (
                resolve_account_proxy_url,
            )

            proxy_value = resolve_account_proxy_url(account_name)
            if proxy_value and str(proxy_value).strip():
                proxy_dict = build_proxy_dict(str(proxy_value).strip())
                if not proxy_dict:
                    raise ValueError(
                        "PROXY_INVALID_BLOCKED: Configured proxy string is invalid"
                    )

        from backend.services.config import get_config_service

        cfg_svc = get_config_service()
        global_settings = (
            cfg_svc.get_global_settings()
            if hasattr(cfg_svc, "get_global_settings")
            else {}
        )
        if (
            bool(global_settings.get("require_proxy_for_telegram", False))
            and not proxy_dict
        ):
            raise RuntimeError("PROXY_REQUIRED_BLOCKED: Global policy requires proxy")

        if not proxy_dict:
            return

        status, detail = await probe_proxy_exit(proxy_dict)
        if status == ProxyProbeStatus.FAILED:
            logger.error(
                "代理探测硬熔断：账号 %s 代理出口 IP 泄漏宿主机 IP: %s",
                account_name,
                detail,
            )
            raise RuntimeError("PROXY_PROBE_FAILED: Proxy leaks host IP")
        elif status == ProxyProbeStatus.UNAVAILABLE:
            policy = (profile.get("proxy_probe_policy") or "strict").strip().lower()
            if policy == "warn":
                logger.warning(
                    "代理探测不可达（warn 策略放行 MTProto 连接）：账号 %s, 详情: %s",
                    account_name,
                    detail,
                )
            else:
                logger.error(
                    "代理探测失败阻断（strict 策略）：账号 %s, 详情: %s",
                    account_name,
                    detail,
                )
                raise RuntimeError(
                    f"PROXY_PROBE_UNAVAILABLE: Proxy endpoint unreachable ({detail})"
                )

    async def check_account_status(
        self,
        account_name: str,
        timeout_seconds: float = 8.0,
        no_updates: bool = True,
        mark_online: bool = False,
    ) -> Dict[str, Any]:
        """
        检测账号 session 是否可用。

        设计目标：
        1. 复用共享 Client，不主动关闭正在运行中的任务连接。
        2. 使用单次 get_me 探活，避免执行重操作。
        3. 将“会话失效”与“临时网络错误”分开，前端可据此决定是否引导重新登录。
        """
        from tg_signer.core import get_client

        account_name = self._normalize_account_name(account_name)
        checked_at = utc_now_iso_z()

        if not self.account_exists(account_name):
            return {
                "account_name": account_name,
                "ok": False,
                "status": "not_found",
                "message": "账号不存在",
                "code": "ACCOUNT_NOT_FOUND",
                "checked_at": checked_at,
                "needs_relogin": True,
            }

        session_mode = get_session_mode()
        session_string = None
        in_memory = False
        if session_mode == "string":
            session_string = load_account_session_string(
                account_name,
                session_dir=self.session_dir,
                session_mode=session_mode,
            )
            if not session_string:
                set_account_status(
                    account_name,
                    status="invalid",
                    message="session_string 不存在或已失效",
                    code="ACCOUNT_SESSION_INVALID",
                    needs_relogin=True,
                )
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "invalid",
                    "message": "session_string 不存在或已失效",
                    "code": "ACCOUNT_SESSION_INVALID",
                    "checked_at": checked_at,
                    "needs_relogin": True,
                }
            in_memory = True

        proxy_dict: Optional[dict] = None
        device_kwargs: Dict[str, Any] = {}
        try:
            proxy_dict, device_kwargs = _resolve_proxy_and_device_kwargs(account_name)
            await self.verify_account_proxy(account_name, proxy_dict)
        except (RuntimeError, ValueError) as e:
            err_msg = str(e)
            code = "PROXY_BLOCKED"
            if "PROXY_INVALID_BLOCKED" in err_msg:
                code = "PROXY_INVALID_BLOCKED"
            elif "PROXY_REQUIRED_BLOCKED" in err_msg:
                code = "PROXY_REQUIRED_BLOCKED"
            elif "PROXY_PROBE_FAILED" in err_msg:
                code = "PROXY_PROBE_FAILED"
            elif "PROXY_PROBE_UNAVAILABLE" in err_msg:
                code = "PROXY_PROBE_UNAVAILABLE"
            set_account_status(
                account_name,
                status="blocked",
                message=err_msg,
                code=code,
                needs_relogin=False,
            )
            return {
                "account_name": account_name,
                "ok": False,
                "status": "blocked",
                "message": err_msg,
                "code": code,
                "checked_at": checked_at,
                "needs_relogin": False,
            }

        timeout_seconds = max(1.0, min(float(timeout_seconds or 8.0), 20.0))

        try:
            client = get_client(
                account_name,
                proxy=proxy_dict,
                workdir=self.session_dir,
                session_string=session_string,
                in_memory=in_memory,
                no_updates=no_updates,
                **device_kwargs,
            )
        except Exception as e:
            return {
                "account_name": account_name,
                "ok": False,
                "status": "error",
                "message": str(e) or "client init failed",
                "code": "CLIENT_INIT_FAILED",
                "checked_at": checked_at,
                "needs_relogin": False,
            }

        try:
            # 统一走 async with 管理引用计数：用完即放，计数归零才断开，
            # 不留“连着但计数为 0”的幽灵客户端，避免下次启动撞 session 锁
            # （2026-11-20/21 两次卡死根因）。后台任务在用时计数 >0，
            # 退出只减计数不断开，不会打断任务连接。
            async with acquire_account_lock_with_timeout(
                account_name, timeout=timeout_seconds
            ):
                async with client:
                    me = await asyncio.wait_for(
                        client.get_me(), timeout=timeout_seconds
                    )
                    if mark_online:
                        # 与登录时一致：显式刷一次在线状态（best-effort，
                        # 失败不影响检测结果）。设备保活靠它加带更新通道
                        # 连接一起确保会话活跃被服务器登记。
                        await mark_client_online(client, account_name)
            set_account_status(
                account_name,
                status="connected",
                message="",
                code="OK",
                needs_relogin=False,
            )
            # 检测成功：缓存一次 get_me 身份，供账号卡片离线展示
            if me is not None:
                try:
                    set_account_identity(
                        account_name,
                        user_id=getattr(me, "id", None),
                        first_name=getattr(me, "first_name", None),
                        username=getattr(me, "username", None),
                        phone=getattr(me, "phone", None),
                    )
                except Exception as exc:
                    logger.debug("缓存账号身份失败 %s: %s", account_name, exc)
            return {
                "account_name": account_name,
                "ok": True,
                "status": "connected",
                "message": "",
                "code": "OK",
                "checked_at": checked_at,
                "needs_relogin": False,
                "user_id": getattr(me, "id", None),
            }
        except AccountLockTimeout as e:
            logger.warning("检查账号状态获取锁超时 %s: %s", account_name, e)
            return {
                "account_name": account_name,
                "ok": False,
                "status": "busy",
                "message": "ACCOUNT_BUSY",
                "code": "ACCOUNT_BUSY",
                "checked_at": checked_at,
                "needs_relogin": False,
            }
        except asyncio.TimeoutError:
            return {
                "account_name": account_name,
                "ok": False,
                "status": "checking",
                "message": "Request timed out",
                "code": "TIMEOUT",
                "checked_at": checked_at,
                "needs_relogin": False,
            }
        except ConnectionError as e:
            return {
                "account_name": account_name,
                "ok": False,
                "status": "checking",
                "message": str(e),
                "code": "CONNECTION_ERROR",
                "checked_at": checked_at,
                "needs_relogin": False,
            }
        except Exception as e:
            err_text = str(e) or type(e).__name__
            err_upper = err_text.upper()
            err_lower = err_text.lower()
            if (
                "READONLY DATABASE" in err_upper
                or "PERMISSION DENIED" in err_upper
                or "ATTEMPT TO WRITE A READONLY DATABASE" in err_upper
            ):
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "checking",
                    "message": err_text,
                    "code": "STORAGE_PERMISSION_DENIED",
                    "checked_at": checked_at,
                    "needs_relogin": False,
                }
            # 会话失效判定统一走 is_invalid_session_error，与任务执行路径同集合
            if is_invalid_session_error(e):
                set_account_status(
                    account_name,
                    status="invalid",
                    message=err_text,
                    code="ACCOUNT_SESSION_INVALID",
                    needs_relogin=True,
                )
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "invalid",
                    "message": err_text,
                    "code": "ACCOUNT_SESSION_INVALID",
                    "checked_at": checked_at,
                    "needs_relogin": True,
                }
            if "FLOOD_WAIT" in err_upper or "TRANSPORT FLOOD" in err_lower:
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "checking",
                    "message": err_text,
                    "code": "FLOOD_WAIT",
                    "checked_at": checked_at,
                    "needs_relogin": False,
                }
            if (
                "TIMEOUT" in err_upper
                or "TIMED OUT" in err_upper
                or "REQUEST TIMED OUT" in err_upper
                or "REQUEST TIME OUT" in err_upper
            ):
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "checking",
                    "message": err_text,
                    "code": "TIMEOUT",
                    "checked_at": checked_at,
                    "needs_relogin": False,
                }
            if (
                "CONNECTION" in err_upper
                or "NETWORK" in err_upper
                or "CONNECTION RESET" in err_upper
                or "BROKEN PIPE" in err_upper
            ):
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "checking",
                    "message": err_text,
                    "code": "CONNECTION_ERROR",
                    "checked_at": checked_at,
                    "needs_relogin": False,
                }
            return {
                "account_name": account_name,
                "ok": False,
                "status": "error",
                "message": err_text,
                "code": type(e).__name__.upper(),
                "checked_at": checked_at,
                "needs_relogin": False,
            }

    async def refresh_account_profile(
        self,
        account_name: str,
        timeout_seconds: float = 12.0,
    ) -> Dict[str, Any]:
        """调 get_me 重新拉取名字/用户名/手机号/DC，更新 DB 缓存的身份字段。

        复用状态检测同款取客户端路径（_build_account_client + 账号锁）；
        会话无效时抛 ValueError("ACCOUNT_SESSION_INVALID: ...") 且不改身份
        数据（只像状态检测一样把状态记为 invalid / needs_relogin）。
        """
        account_name = self._normalize_account_name(account_name)
        if not self.account_exists(account_name):
            raise ValueError("ACCOUNT_NOT_FOUND")

        client, proxy_dict = self._build_account_client(account_name, no_updates=True)
        await self.verify_account_proxy(account_name, proxy_dict)

        timeout_seconds = max(1.0, min(float(timeout_seconds or 12.0), 30.0))
        try:
            # 统一走 async with 管理引用计数（见 check_account_status）：
            # 用完即放，计数归零才断开，不留幽灵客户端撞 session 锁。
            async with acquire_account_lock_with_timeout(
                account_name, timeout=timeout_seconds
            ):
                async with client:
                    me = await asyncio.wait_for(
                        client.get_me(), timeout=timeout_seconds
                    )
        except AccountLockTimeout as e:
            raise AccountLockTimeout("ACCOUNT_BUSY") from e
        except Exception as e:
            if is_invalid_session_error(e):
                err_text = str(e) or type(e).__name__
                set_account_status(
                    account_name,
                    status="invalid",
                    message=err_text,
                    code="ACCOUNT_SESSION_INVALID",
                    needs_relogin=True,
                )
                raise ValueError(f"ACCOUNT_SESSION_INVALID: {err_text}") from e
            raise

        if me is None:
            raise ValueError("ACCOUNT_SESSION_INVALID: get_me returned empty")
        try:
            set_account_identity(
                account_name,
                user_id=getattr(me, "id", None),
                first_name=getattr(me, "first_name", None),
                username=getattr(me, "username", None),
                phone=getattr(me, "phone", None),
            )
        except Exception as exc:
            logger.debug("刷新账号身份缓存失败 %s: %s", account_name, exc)
        set_account_status(
            account_name,
            status="connected",
            message="",
            code="OK",
            needs_relogin=False,
        )
        self._accounts_cache = None
        entries = self.list_accounts(force_refresh=True)
        for entry in entries:
            if entry.get("name") == account_name:
                return entry
        raise ValueError("ACCOUNT_NOT_FOUND")

    async def check_spam_status(self, account_name: str) -> Dict[str, Any]:
        """SpamBot 限制检测（Batch 3，双向检测）。

        给官方 @SpamBot 发 /start，读回复按开头分类，判断账号能不能
        主动私聊陌生人。结果存 profile 层，卡片限制行读取。

        全局锁排队，绝不同时批量操作。16 秒内无回复返回 unknown，
        不覆盖上次结果。会话无效抛 ValueError。
        """
        from backend.services.telegram.spam_check import (
            _SPAMBOT_LOCK,
            REPLY_MAX_CHARS,
            SUMMARY_MAX_CHARS,
            bidirectional_of,
            classify_spam_reply,
            extract_until,
            fetch_spambot_reply,
            is_frozen_error,
        )

        account_name = self._normalize_account_name(account_name)
        if not self.account_exists(account_name):
            raise ValueError("ACCOUNT_NOT_FOUND")

        checked_at = utc_now_iso_z()
        async with _SPAMBOT_LOCK:
            client, proxy_dict = self._build_account_client(
                account_name, no_updates=True
            )
            await self.verify_account_proxy(account_name, proxy_dict)
            try:
                # 统一走 async with 管理引用计数（见 check_account_status）。
                async with acquire_account_lock_with_timeout(
                    account_name, timeout=30.0
                ):
                    async with client:
                        reply_text = await fetch_spambot_reply(client)
            except AccountLockTimeout as e:
                raise AccountLockTimeout("ACCOUNT_BUSY") from e
            except Exception as e:
                if is_frozen_error(e):
                    # 冻结：调不允许的接口报 FROZEN_METHOD_INVALID /
                    # FROZEN_PARTICIPANT_MISSING。冻结号能给 SpamBot 发消息，
                    # 所以这里只是兜底；主判定在 SpamBot 回复文案里
                    # （"blocked for violations of the Telegram Terms of
                    # Service"）。结果保存，卡片显示已冻结。
                    summary = "已冻结：账号已被冻结，无法发送任何消息"
                    set_account_profile(
                        account_name,
                        spam_status="frozen",
                        spam_reply="",
                        spam_checked_at=checked_at,
                        spam_summary=summary,
                        spam_until=None,
                        bidirectional="frozen",
                    )
                    return {
                        "account_name": account_name,
                        "status": "frozen",
                        "bidirectional": "frozen",
                        "bidirectional_label": "已冻结",
                        "summary": summary,
                        "message": "",
                        "until": None,
                        "checked_at": checked_at,
                    }
                if is_invalid_session_error(e):
                    err_text = str(e) or type(e).__name__
                    set_account_status(
                        account_name,
                        status="invalid",
                        message=err_text,
                        code="ACCOUNT_SESSION_INVALID",
                        needs_relogin=True,
                    )
                    raise ValueError(f"ACCOUNT_SESSION_INVALID: {err_text}") from e
                raise

        if not reply_text:
            return {
                "account_name": account_name,
                "status": "unknown",
                "bidirectional": "unknown",
                "bidirectional_label": "未测",
                "summary": "未知：16 秒内没收到 SpamBot 回复，请稍后再试一次，不要连续点",
                "message": "",
                "until": None,
                "checked_at": checked_at,
            }

        status, summary = classify_spam_reply(reply_text)
        bidir, bidir_label = bidirectional_of(status)
        until = extract_until(reply_text)
        set_account_profile(
            account_name,
            spam_status=status,
            spam_reply=reply_text[:REPLY_MAX_CHARS],
            spam_checked_at=checked_at,
            spam_summary=summary[:SUMMARY_MAX_CHARS],
            spam_until=until,
            bidirectional=bidir,
        )
        return {
            "account_name": account_name,
            "status": status,
            "bidirectional": bidir,
            "bidirectional_label": bidir_label,
            "summary": summary,
            "message": reply_text,
            "until": until,
            "checked_at": checked_at,
        }

    def move_account(self, account_name: str, direction: str) -> Dict[str, Any]:
        """上移/下移：与相邻账号交换 sort_order（Batch 2）。

        到顶/到底时不报错，返回 moved=False 与明确提示；成功返回更新后的条目。
        """
        account_name = self._normalize_account_name(account_name)
        if direction not in ("up", "down"):
            raise ValueError("direction must be 'up' or 'down'")
        entries = self.list_accounts(force_refresh=True)
        names = [str(e.get("name") or "") for e in entries]
        if account_name not in names:
            raise ValueError("ACCOUNT_NOT_FOUND")
        idx = names.index(account_name)
        neighbor_idx = idx - 1 if direction == "up" else idx + 1
        if neighbor_idx < 0:
            return {
                "moved": False,
                "message": "已经在最上面了",
                "account": entries[idx],
            }
        if neighbor_idx >= len(entries):
            return {
                "moved": False,
                "message": "已经在最下面了",
                "account": entries[idx],
            }
        current = entries[idx]
        neighbor = entries[neighbor_idx]
        current_order = current.get("sort_order")
        neighbor_order = neighbor.get("sort_order")
        if not isinstance(current_order, int) or not isinstance(neighbor_order, int):
            raise ValueError("ACCOUNT_ORDER_NOT_READY")
        set_account_profile(current["name"], sort_order=neighbor_order)
        set_account_profile(neighbor["name"], sort_order=current_order)
        self._accounts_cache = None
        updated = self.list_accounts(force_refresh=True)
        for entry in updated:
            if entry.get("name") == account_name:
                return {"moved": True, "message": "已移动", "account": entry}
        raise ValueError("ACCOUNT_NOT_FOUND")

    def set_account_paused(self, account_name: str, paused: bool) -> Dict[str, Any]:
        """暂停/恢复账号（Batch 5）：只改 paused 标志，不断开在线连接。

        暂停语义：不参与批量检测与自动巡检、任务执行时跳过（不记失败）、
        手动检测与健康检查照常、账号保持在线。
        """
        account_name = self._normalize_account_name(account_name)
        if not self.account_exists(account_name):
            raise ValueError("ACCOUNT_NOT_FOUND")
        set_account_profile(account_name, paused=bool(paused))
        self._accounts_cache = None
        entries = self.list_accounts(force_refresh=True)
        for entry in entries:
            if entry.get("name") == account_name:
                return entry
        raise ValueError("ACCOUNT_NOT_FOUND")

    async def delete_account(self, account_name: str) -> bool:
        """Delete session material while respecting active account work."""
        account_name = self._normalize_account_name(account_name)
        from backend.services.account_lifecycle import _assert_idle
        from backend.services.sign_tasks import get_sign_task_service

        tasks = get_sign_task_service()
        try:
            _assert_idle(tasks, account_name)
        except ValueError as exc:
            raise ValueError(
                "ACCOUNT_BUSY: legacy session deletion requires an idle account"
            ) from exc
        async with acquire_account_lock_with_timeout(account_name, timeout=5.0):
            _assert_idle(tasks, account_name)
            return await self._delete_account_unlocked(account_name)

    async def _delete_account_unlocked(self, account_name: str) -> bool:
        """Delete only Telegram session material for legacy API compatibility."""
        from tg_signer.core import close_client_by_name

        try:
            await close_client_by_name(account_name, workdir=self.session_dir)
        except Exception as exc:
            logger.debug("关闭 Account Client 失败: %s", exc)

        session_files = [
            self.session_dir / f"{account_name}{suffix}"
            for suffix in (
                ".session",
                ".session-journal",
                ".session-shm",
                ".session-wal",
            )
        ]
        session_string_file = self.session_dir / f"{account_name}.session_string"
        has_session = any(path.exists() for path in session_files)
        has_session_string = bool(
            get_account_session_string(account_name)
            or load_session_string_file(self.session_dir, account_name)
            or session_string_file.exists()
        )
        account_in_store = account_name in list_account_names()
        if not (has_session or has_session_string or account_in_store):
            return False

        for path in session_files:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        if has_session_string or account_in_store:
            with contextlib.suppress(Exception):
                delete_account_session_string(account_name)
        with contextlib.suppress(Exception):
            delete_session_string_file(self.session_dir, account_name)

        for store in (_login_sessions, _qr_login_sessions):
            for key, value in list(store.items()):
                if (
                    str((value or {}).get("account_name") or "").strip().lower()
                    != account_name.lower()
                ):
                    continue
                store.pop(key, None)
                await _release_login_session(value)
        self._accounts_cache = None
        return True

    async def rename_account(self, old_name: str, new_name: str) -> str:
        """Rename all account resources or restore their original state."""
        from backend.services.account_lifecycle import (
            apply_account_change_plan,
            build_account_change_plan,
        )

        old_name = self._normalize_account_name(old_name)
        new_name = self._normalize_account_name(new_name)
        if old_name == new_name:
            return new_name
        plan = await build_account_change_plan(
            old_name, "rename", new_name, telegram_service=self
        )
        await apply_account_change_plan(plan, telegram_service=self)
        return new_name

    async def import_session(
        self,
        account_name: str,
        payload: bytes | str,
        *,
        session_type: str = "auto",
        force: bool = False,
        proxy: Optional[str] = None,
        proxy_id: Optional[str] = None,
        proxy_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """导入外部 Telegram 会话（Telethon SQLite, Pyrogram SQLite, Pyrogram StringSession）"""
        from backend.services.telegram.session_importer import (
            import_session as do_import_session,
        )

        res = await do_import_session(
            account_name=account_name,
            payload=payload,
            session_type=session_type,
            force=force,
            proxy=proxy,
            target_dir=self.session_dir,
            proxy_id=proxy_id,
            proxy_mode=proxy_mode,
        )
        self._accounts_cache = None
        return res

    async def import_tdata_session(
        self,
        account_name: str,
        zip_payload: bytes | Path,
        *,
        password: Optional[str] = None,
        force: bool = False,
        proxy: Optional[str] = None,
        proxy_id: Optional[str] = None,
        proxy_mode: Optional[str] = None,
        account_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        """导入 Telegram Desktop (TData) 归档包。

        account_index 为 None 时转主账号；指定下标时只转该账号。
        """
        from backend.services.telegram.tdata_importer import (
            import_tdata_session as do_import_tdata_session,
        )

        res = await do_import_tdata_session(
            account_name=account_name,
            zip_payload=zip_payload,
            password=password,
            force=force,
            proxy=proxy,
            target_dir=self.session_dir,
            proxy_id=proxy_id,
            proxy_mode=proxy_mode,
            account_index=account_index,
        )
        self._accounts_cache = None
        return res

    async def export_standalone_session(
        self,
        account_name: str,
        *,
        device_model: str = "TG-SignPulse Exported Session",
        timeout_seconds: float = 60.0,
    ):
        """派生独立 Session 导出（基于 auth.AcceptLoginToken 握手）。"""
        from backend.services.telegram.session_exporter import (
            create_standalone_session_export,
        )

        return await create_standalone_session_export(
            account_name=account_name,
            device_model=device_model,
            timeout_seconds=timeout_seconds,
            service=self,
        )


def get_telegram_account_service():
    from backend.services.telegram.runtime import get_telegram_service

    return get_telegram_service()
