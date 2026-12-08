"""代理池存储测试：密钥不外泄、去重、中伊规则、绑定解析。"""

from __future__ import annotations

import pytest

from backend.services.telegram import proxy_store
from backend.services.telegram.proxy_geo import is_blocked_geo
from backend.utils.tg_session import set_account_profile


@pytest.fixture(autouse=True)
def _reset_proxy_jobs():
    yield
    proxy_store._sync_job.update({"status": "idle"})
    proxy_store._test_all_job.update({"status": "idle"})
    proxy_store._cleanup_job.update({"status": "idle"})


def test_secret_never_leaked_in_serialization(memory_session_local):
    # dd + 32 hex = 17 字节合法 secret（ee 需另带 SNI 域名才合法）
    row = proxy_store.create_proxy(
        ptype="mtproto",
        host="1.2.3.4",
        port=443,
        secret="dd0123456789abcdef0123456789abcdef",
        label="test",
    )
    data = proxy_store.serialize_proxy(row)
    dumped = str(data)
    assert "dd0123456789abcdef0123456789abcdef" not in dumped
    assert data["has_secret"] is True
    assert data["has_password"] is False
    assert data["display_url"].startswith("mtproto://1.2.3.4:443")
    assert "dd" not in data["display_url"]


def test_serialize_includes_resolved_ip(memory_session_local):
    # 解析 IP 快照：serialize_proxy 返回 resolved_ip / resolved_at，
    # 前端靠它区分“域名不同但解析到同一 IP”的节点。
    from datetime import datetime

    row = proxy_store.create_proxy(
        ptype="mtproto",
        host="example.com",
        port=443,
        secret="dd0123456789abcdef0123456789abcdef",
        label="test",
    )
    data = proxy_store.serialize_proxy(row)
    assert "resolved_ip" in data
    assert "resolved_at" in data
    assert data["resolved_ip"] is None
    assert data["resolved_at"] is None
    proxy_store.update_proxy_enrichment(
        row.id,
        resolved_ip="88.198.67.154",
        resolved_at=datetime(2026, 11, 6, 0, 0, 0),
    )
    data = proxy_store.serialize_proxy(proxy_store.get_proxy_row(row.id))
    assert data["resolved_ip"] == "88.198.67.154"
    assert data["resolved_at"] == "2026-11-06T00:00:00"


def test_password_never_leaked(memory_session_local):
    row = proxy_store.create_proxy(
        ptype="socks5",
        host="1.2.3.4",
        port=1080,
        username="alice",
        password="s3cret-pw",
        label="pw",
    )
    data = proxy_store.serialize_proxy(row)
    assert "s3cret-pw" not in str(data)
    assert data["has_password"] is True
    assert "alice" not in data["display_url"]
    assert "s3cret-pw" not in data["display_url"]


def test_mtproto_without_secret_rejected(memory_session_local):
    with pytest.raises(ValueError):
        proxy_store.create_proxy(ptype="mtproto", host="1.2.3.4", port=443)


def test_dedupe_same_address(memory_session_local):
    proxy_store.create_proxy(ptype="socks5", host="1.2.3.4", port=1080, label="a")
    with pytest.raises(ValueError):
        proxy_store.create_proxy(ptype="socks5", host="1.2.3.4", port=1080, label="b")
    assert len(proxy_store.list_proxy_rows()) == 1


def test_cn_ir_blocked_rule():
    assert is_blocked_geo({"country_code": "CN", "reg_country": "US"})
    assert is_blocked_geo({"country_code": "US", "reg_country": "CN"})
    assert is_blocked_geo({"country_code": "IR", "reg_country": None})
    assert is_blocked_geo({"country_code": None, "reg_country": "IR"})
    assert not is_blocked_geo({"country_code": "US", "reg_country": "US"})
    assert not is_blocked_geo({"country_code": None, "reg_country": None})


def test_binding_modes(memory_session_local, isolated_env):
    row = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.8", port=1080, label="pool-one"
    )
    # 默认继承全局（测试环境未设全局代理，显示带“未设置”后缀）
    binding = proxy_store.get_account_proxy_binding("acct1")
    assert binding["mode"] == "inherit"
    assert binding["effective_label"].startswith("继承全局代理")

    # 指定池子代理
    set_account_profile("acct1", proxy_mode="pool", proxy_id=row.id)
    binding = proxy_store.get_account_proxy_binding("acct1")
    assert binding["mode"] == "pool"
    assert binding["proxy_id"] == row.id
    assert binding["proxy_label"] == "pool-one"
    url = proxy_store.resolve_account_proxy_url("acct1")
    assert url == "socks5://5.6.7.8:1080"

    # 直连
    set_account_profile("acct1", proxy_mode="direct", proxy_id=None)
    assert proxy_store.resolve_account_proxy_url("acct1") is None

    # 自定义 URL
    set_account_profile("acct1", proxy_mode="custom", proxy="socks5://9.9.9.9:1080")
    assert proxy_store.resolve_account_proxy_url("acct1") == "socks5://9.9.9.9:1080"

    # 老账号：只有代理字符串 → 推断为自定义
    set_account_profile("acct2", proxy="http://3.3.3.3:8080")
    binding = proxy_store.get_account_proxy_binding("acct2")
    assert binding["mode"] == "custom"
    assert proxy_store.resolve_account_proxy_url("acct2") == "http://3.3.3.3:8080"


def test_deleted_pool_proxy_resets_account_to_direct(
    memory_session_local, isolated_env
):
    row = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.8", port=1080, label="pool-one"
    )
    set_account_profile("acct1", proxy_mode="pool", proxy_id=row.id)
    reset = proxy_store.delete_proxy_row(row.id)
    assert "acct1" in reset
    binding = proxy_store.get_account_proxy_binding("acct1")
    assert binding["mode"] == "direct"
    assert proxy_store.resolve_account_proxy_url("acct1") is None


def test_canonical_url_roundtrip(memory_session_local):
    row = proxy_store.create_proxy(
        ptype="mtproto",
        host="1.2.3.4",
        port=443,
        secret="dd0123456789abcdef0123456789abcdef",
        label="mt",
    )
    url = proxy_store.canonical_url(row)
    assert url.startswith("mtproto://dd0123456789abcdef0123456789abcdef@1.2.3.4:443")
    proxy_dict = proxy_store.proxy_dict_for_row(row)
    assert proxy_dict is not None
    assert proxy_dict["scheme"] == "mtproxy"


def test_rename_empty_label_auto_names_from_geo(memory_session_local):
    """重命名留空：按已存归属地自动命名（旗帜-地区-IP类型），不是报错。"""
    row = proxy_store.create_proxy(
        ptype="http", host="6.6.6.8", port=8080, label="old-name"
    )
    proxy_store.update_proxy_enrichment(row.id, country_code="DE", is_hosting=True)
    result = proxy_store.rename_proxy(row.id, "   ")
    assert result is not None
    assert result["label"] == "🇩🇪-DE-机房"
    # 同地区第二条自动加序号
    row2 = proxy_store.create_proxy(
        ptype="http", host="6.6.6.9", port=8080, label="old-name-2"
    )
    proxy_store.update_proxy_enrichment(row2.id, country_code="DE", is_hosting=True)
    result2 = proxy_store.rename_proxy(row2.id, "")
    assert result2 is not None
    assert result2["label"] == "🇩🇪-DE-机房-02"
    # 没有归属地时先用占位名（补全时再自动改名），不报错
    row3 = proxy_store.create_proxy(
        ptype="http", host="6.6.6.10", port=8080, label="old-name-3"
    )
    result3 = proxy_store.rename_proxy(row3.id, "")
    assert result3 is not None
    assert result3["label"] == "其他-未知"
    # 代理不存在仍返回 None（路由层据此报 404）
    assert proxy_store.rename_proxy("no-such-id", "") is None
    assert proxy_store.rename_proxy("no-such-id", "x") is None


def test_build_proxy_share_link(memory_session_local):
    """卡片“复制链接”：MTProto 给 tg://proxy 链接（含 secret），其余给完整 URL。"""
    mt = proxy_store.create_proxy(
        ptype="mtproto",
        host="9.9.9.9",
        port=8443,
        secret="ddfedcba9876543210fedcba98765432",
        label="mt-share",
    )
    link = proxy_store.build_proxy_share_link(mt)
    assert link.startswith("tg://proxy?")
    assert "server=9.9.9.9" in link
    assert "port=8443" in link
    assert "secret=ddfedcba9876543210fedcba98765432" in link
    # 粘贴导入能认回这个链接，且解析回同一条 mtproto URL
    from backend.utils.mtproxy import parse_mtproxy_link

    assert (
        parse_mtproxy_link(link)
        == "mtproto://ddfedcba9876543210fedcba98765432@9.9.9.9:8443"
    )
    http_row = proxy_store.create_proxy(
        ptype="http", host="6.6.6.6", port=8080, label="h-share"
    )
    assert proxy_store.build_proxy_share_link(http_row) == "http://6.6.6.6:8080"
    auth_row = proxy_store.create_proxy(
        ptype="http",
        host="6.6.6.7",
        port=8080,
        username="u",
        password="p",
        label="ha-share",
    )
    assert proxy_store.build_proxy_share_link(auth_row) == "http://u:p@6.6.6.7:8080"


@pytest.mark.asyncio
async def test_sync_skips_invalid_mtproto_secret(memory_session_local, monkeypatch):
    """订阅源里混进一个非法 MTProto secret 时，整轮同步不能报错中断。

    回归：freeproxydb 曾返回过解不出 16 字节的 secret，create_proxy 抛
    ValueError 后 run_proxy_sync 整轮标 error，后面的补归属地/中伊剔除/
    过期清理全都没跑。非法条目只跳过，好条目照常入库，job 正常 done。
    """

    async def fake_fetch(url):
        return "\n".join(
            [
                "socks5://127.0.0.1:1080",
                "tg://proxy?server=1.2.3.4&port=443&secret=ZZZNOTHEX",
                "tg://proxy?server=5.6.7.8&port=443&secret=0123456789abcdef0123456789abcdef",
            ]
        )

    async def fake_tcp(host, port, timeout=3.0):
        return (True, 10)

    async def fake_probe(*args, **kwargs):
        from backend.utils.proxy import ProxyProbeOutcome, ProxyProbeStatus

        return ProxyProbeOutcome(status=ProxyProbeStatus.OK, detail="ok", code="OK")

    async def fake_enrich(proxy_id):
        return {}

    async def fake_enrich_unknown(limit=100):
        return 0

    monkeypatch.setattr(proxy_store, "_fetch_subscription_text", fake_fetch)
    monkeypatch.setattr(proxy_store, "tcp_test_async", fake_tcp)
    monkeypatch.setattr("backend.utils.proxy.probe_proxy_exit", fake_probe)
    monkeypatch.setattr(proxy_store, "enrich_proxy", fake_enrich)
    monkeypatch.setattr(proxy_store, "enrich_unknown_proxies", fake_enrich_unknown)

    job = await proxy_store.run_proxy_sync()

    assert job["status"] == "done"
    assert job["error"] is None
    assert job["added"] == 2
    rows = proxy_store.list_proxy_rows()
    assert {r.host for r in rows} == {"127.0.0.1", "5.6.7.8"}


@pytest.mark.asyncio
async def test_sync_keeps_bound_proxy_not_in_new_list_when_alive(
    memory_session_local, isolated_env, monkeypatch
):
    """已绑定账号的代理不在新订阅列表里、但实测还活着：同步不删。

    回归 2026-11-22：用户 12:46 选中的代理 15:07 被同步删了（只因不在新
    列表里），9 个号被批量改直连。规则：绑定的代理先实测，通的留着。
    """
    row = proxy_store.create_proxy(
        ptype="socks5",
        host="5.6.7.8",
        port=1080,
        label="bound-one",
        source="freeproxydb",
    )
    set_account_profile("acct1", proxy_mode="pool", proxy_id=row.id)

    async def fake_fetch(url):
        # 新列表里没有 5.6.7.8（旧逻辑会删它）
        return "socks5://9.9.9.9:1080"

    async def fake_tcp(host, port, timeout=3.0):
        return (True, 10)

    async def fake_probe(*args, **kwargs):
        from backend.utils.proxy import ProxyProbeOutcome, ProxyProbeStatus

        return ProxyProbeOutcome(status=ProxyProbeStatus.OK, detail="ok", code="OK")

    async def fake_enrich(proxy_id):
        return {}

    async def fake_enrich_unknown(limit=100):
        return 0

    monkeypatch.setattr(proxy_store, "_fetch_subscription_text", fake_fetch)
    monkeypatch.setattr(proxy_store, "tcp_test_async", fake_tcp)
    monkeypatch.setattr("backend.utils.proxy.probe_proxy_exit", fake_probe)
    monkeypatch.setattr(proxy_store, "enrich_proxy", fake_enrich)
    monkeypatch.setattr(proxy_store, "enrich_unknown_proxies", fake_enrich_unknown)

    job = await proxy_store.run_proxy_sync()

    assert job["status"] == "done"
    assert proxy_store.get_proxy_row(row.id) is not None
    binding = proxy_store.get_account_proxy_binding("acct1")
    assert binding["mode"] == "pool"
    assert binding["proxy_id"] == row.id
    assert job.get("kept_in_use", 0) >= 1


@pytest.mark.asyncio
async def test_sync_deletes_bound_proxy_not_in_new_list_when_dead(
    memory_session_local, isolated_env, monkeypatch
):
    """已绑定账号的代理不在新列表里、实测也死了：同步照样删，号改直连。

    绑定的号不是免死金牌，死了照样删（用户原话：不是不让删除，
    只是删除死了的）。删后账号按现有规则改直连，保证保活能继续。
    """
    row = proxy_store.create_proxy(
        ptype="socks5",
        host="5.6.7.8",
        port=1080,
        label="bound-dead",
        source="freeproxydb",
    )
    set_account_profile("acct1", proxy_mode="pool", proxy_id=row.id)

    async def fake_fetch(url):
        return "socks5://9.9.9.9:1080"

    async def fake_tcp(host, port, timeout=3.0):
        return (True, 10)

    async def fake_probe(*args, **kwargs):
        from backend.utils.proxy import ProxyProbeOutcome, ProxyProbeStatus

        return ProxyProbeOutcome(
            status=ProxyProbeStatus.FAILED, detail="dead", code="FAILED"
        )

    async def fake_enrich(proxy_id):
        return {}

    async def fake_enrich_unknown(limit=100):
        return 0

    monkeypatch.setattr(proxy_store, "_fetch_subscription_text", fake_fetch)
    monkeypatch.setattr(proxy_store, "tcp_test_async", fake_tcp)
    monkeypatch.setattr("backend.utils.proxy.probe_proxy_exit", fake_probe)
    monkeypatch.setattr(proxy_store, "enrich_proxy", fake_enrich)
    monkeypatch.setattr(proxy_store, "enrich_unknown_proxies", fake_enrich_unknown)

    job = await proxy_store.run_proxy_sync()

    assert job["status"] == "done"
    assert proxy_store.get_proxy_row(row.id) is None
    binding = proxy_store.get_account_proxy_binding("acct1")
    assert binding["mode"] == "direct"


@pytest.mark.asyncio
async def test_sync_keeps_unbound_proxy_in_list_when_tcp_failed_but_alive(
    memory_session_local, isolated_env, monkeypatch
):
    """没绑定的代理还在订阅里、这轮 TCP 没通过、但实测还活着：同步不删。

    回归 2026-12-03：同步误删 111 个 DE——都在订阅里、TCP 也活着，只因
    那轮测试没通过就被删了（没绑定的直接删，不复核）。规则：还在订阅里
    的先实测，通的留着，只删真死了的。
    """
    row = proxy_store.create_proxy(
        ptype="socks5",
        host="5.6.7.8",
        port=1080,
        label="unbound-in-list",
        source="freeproxydb",
    )

    async def fake_fetch(url):
        # 新列表里有 5.6.7.8（只是在这轮 TCP 测试里没通过）
        return "socks5://5.6.7.8:1080"

    async def fake_tcp(host, port, timeout=3.0):
        if host == "5.6.7.8":
            return (False, None)
        return (True, 10)

    async def fake_probe(*args, **kwargs):
        from backend.utils.proxy import ProxyProbeOutcome, ProxyProbeStatus

        return ProxyProbeOutcome(status=ProxyProbeStatus.OK, detail="ok", code="OK")

    async def fake_enrich(proxy_id):
        return {}

    async def fake_enrich_unknown(limit=100):
        return 0

    monkeypatch.setattr(proxy_store, "_fetch_subscription_text", fake_fetch)
    monkeypatch.setattr(proxy_store, "tcp_test_async", fake_tcp)
    monkeypatch.setattr("backend.utils.proxy.probe_proxy_exit", fake_probe)
    monkeypatch.setattr(proxy_store, "enrich_proxy", fake_enrich)
    monkeypatch.setattr(proxy_store, "enrich_unknown_proxies", fake_enrich_unknown)

    job = await proxy_store.run_proxy_sync()

    assert job["status"] == "done"
    assert proxy_store.get_proxy_row(row.id) is not None


@pytest.mark.asyncio
async def test_sync_deletes_unbound_proxy_in_list_when_tcp_failed_and_dead(
    memory_session_local, isolated_env, monkeypatch
):
    """没绑定的代理还在订阅里、TCP 没通过、实测也死了：同步照样删。"""
    row = proxy_store.create_proxy(
        ptype="socks5",
        host="5.6.7.8",
        port=1080,
        label="unbound-in-list-dead",
        source="freeproxydb",
    )

    async def fake_fetch(url):
        return "socks5://5.6.7.8:1080"

    async def fake_tcp(host, port, timeout=3.0):
        if host == "5.6.7.8":
            return (False, None)
        return (True, 10)

    async def fake_probe(*args, **kwargs):
        from backend.utils.proxy import ProxyProbeOutcome, ProxyProbeStatus

        return ProxyProbeOutcome(
            status=ProxyProbeStatus.FAILED, detail="dead", code="FAILED"
        )

    async def fake_enrich(proxy_id):
        return {}

    async def fake_enrich_unknown(limit=100):
        return 0

    monkeypatch.setattr(proxy_store, "_fetch_subscription_text", fake_fetch)
    monkeypatch.setattr(proxy_store, "tcp_test_async", fake_tcp)
    monkeypatch.setattr("backend.utils.proxy.probe_proxy_exit", fake_probe)
    monkeypatch.setattr(proxy_store, "enrich_proxy", fake_enrich)
    monkeypatch.setattr(proxy_store, "enrich_unknown_proxies", fake_enrich_unknown)

    job = await proxy_store.run_proxy_sync()

    assert job["status"] == "done"
    assert proxy_store.get_proxy_row(row.id) is None


@pytest.mark.asyncio
async def test_dedup_keeps_bound_and_deletes_unbound_duplicates(
    memory_session_local, isolated_env
):
    """同一入口 IP 的重复代理：留绑了账号的，删没人用的。

    去重原来是宿主机 cron 独立进程跑，与面板同时写同一个 SQLite WAL 库，
    跨进程 WAL 状态对不上会让面板连接报 disk I/O error（2026-12-08）。
    搬进面板进程后只有一个写者，逻辑不变。
    """
    bound = proxy_store.create_proxy(
        ptype="socks5",
        host="a.example.com",
        port=1080,
        label="bound",
        source="freeproxydb",
    )
    dup1 = proxy_store.create_proxy(
        ptype="socks5",
        host="b.example.com",
        port=1080,
        label="dup1",
        source="freeproxydb",
    )
    dup2 = proxy_store.create_proxy(
        ptype="socks5",
        host="c.example.com",
        port=8443,
        label="dup2",
        source="freeproxydb",
    )
    for row in (bound, dup1, dup2):
        proxy_store.update_proxy_enrichment(row.id, resolved_ip="94.130.69.33")
    set_account_profile("acct1", proxy_mode="pool", proxy_id=bound.id)

    result = await proxy_store.run_proxy_dedup()

    assert result["dup_groups"] == 1
    assert result["removed"] == 2
    assert proxy_store.get_proxy_row(bound.id) is not None
    assert proxy_store.get_proxy_row(dup1.id) is None
    assert proxy_store.get_proxy_row(dup2.id) is None
    binding = proxy_store.get_account_proxy_binding("acct1")
    assert binding["proxy_id"] == bound.id


@pytest.mark.asyncio
async def test_dedup_keeps_both_when_two_bound_same_ip(
    memory_session_local, isolated_env
):
    """同一入口 IP 下两个代理都绑了账号：都不删，避免把账号挤走。"""
    p1 = proxy_store.create_proxy(
        ptype="socks5",
        host="a.example.com",
        port=1080,
        label="p1",
        source="freeproxydb",
    )
    p2 = proxy_store.create_proxy(
        ptype="socks5",
        host="b.example.com",
        port=1080,
        label="p2",
        source="freeproxydb",
    )
    for row in (p1, p2):
        proxy_store.update_proxy_enrichment(row.id, resolved_ip="94.130.69.33")
    set_account_profile("acct1", proxy_mode="pool", proxy_id=p1.id)
    set_account_profile("acct2", proxy_mode="pool", proxy_id=p2.id)

    result = await proxy_store.run_proxy_dedup()

    assert result["removed"] == 0
    assert proxy_store.get_proxy_row(p1.id) is not None
    assert proxy_store.get_proxy_row(p2.id) is not None


@pytest.mark.asyncio
async def test_dedup_backfills_resolved_ip_then_dedups(
    memory_session_local, isolated_env, monkeypatch
):
    """resolved_ip 为空的先补解析，补完发现跟已有代理同 IP 就去重。"""
    existing = proxy_store.create_proxy(
        ptype="socks5",
        host="a.example.com",
        port=1080,
        label="existing",
        source="freeproxydb",
    )
    proxy_store.update_proxy_enrichment(existing.id, resolved_ip="94.130.69.33")
    newcomer = proxy_store.create_proxy(
        ptype="socks5",
        host="dyn.example.com",
        port=1080,
        label="newcomer",
        source="freeproxydb",
    )
    # newcomer 的 resolved_ip 为空，补解析后跟 existing 同 IP
    set_account_profile("acct1", proxy_mode="pool", proxy_id=existing.id)

    async def fake_resolve(host):
        return "94.130.69.33"

    monkeypatch.setattr(proxy_store, "_resolve_ip", fake_resolve)

    result = await proxy_store.run_proxy_dedup()

    assert result["backfilled"] == 1
    assert result["removed"] == 1
    assert proxy_store.get_proxy_row(existing.id) is not None
    assert proxy_store.get_proxy_row(newcomer.id) is None


@pytest.mark.asyncio
async def test_dedup_skips_when_sync_running(memory_session_local, isolated_env):
    """订阅同步正在跑时去重跳过，避免删掉同步刚加进来的代理。"""
    p1 = proxy_store.create_proxy(
        ptype="socks5",
        host="a.example.com",
        port=1080,
        label="p1",
        source="freeproxydb",
    )
    p2 = proxy_store.create_proxy(
        ptype="socks5",
        host="b.example.com",
        port=1080,
        label="p2",
        source="freeproxydb",
    )
    for row in (p1, p2):
        proxy_store.update_proxy_enrichment(row.id, resolved_ip="94.130.69.33")

    proxy_store._sync_job["status"] = "running"
    result = await proxy_store.run_proxy_dedup()

    assert result["skipped"] is True
    assert result["removed"] == 0
    assert proxy_store.get_proxy_row(p1.id) is not None
    assert proxy_store.get_proxy_row(p2.id) is not None


@pytest.mark.asyncio
async def test_ensure_proxy_dict_usable_blocks_dead_proxy(monkeypatch):
    """绑定前探活拦截：死代理拒绑、活代理放行、直连（None）直接放行。"""

    async def fake_probe_dead(*args, **kwargs):
        from backend.utils.proxy import ProxyProbeOutcome, ProxyProbeStatus

        return ProxyProbeOutcome(
            status=ProxyProbeStatus.UNAVAILABLE,
            detail="endpoint unreachable",
            code="PROXY_PROBE_UNAVAILABLE",
        )

    async def fake_probe_ok(*args, **kwargs):
        from backend.utils.proxy import ProxyProbeOutcome, ProxyProbeStatus

        return ProxyProbeOutcome(status=ProxyProbeStatus.OK, detail="ok", code="OK")

    # 直连（None）不探活，直接放行
    await proxy_store.ensure_proxy_dict_usable(None)

    # 探活失败 → 抛 PROXY_PROBE_BLOCKED
    monkeypatch.setattr("backend.utils.proxy.probe_proxy_exit", fake_probe_dead)
    with pytest.raises(ValueError, match="PROXY_PROBE_BLOCKED"):
        await proxy_store.ensure_proxy_dict_usable(
            {"type": "mtproto", "hostname": "1.2.3.4", "port": 443, "secret": "aa" * 16}
        )

    # 探活通过 → 放行
    monkeypatch.setattr("backend.utils.proxy.probe_proxy_exit", fake_probe_ok)
    await proxy_store.ensure_proxy_dict_usable(
        {"type": "mtproto", "hostname": "1.2.3.4", "port": 443, "secret": "aa" * 16}
    )


def test_deleted_proxy_fails_over_to_same_country_free_proxy(
    memory_session_local, isolated_env
):
    """代理挂了：先转移到同国家空闲代理，不直接改直连。"""
    dead = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.8", port=1080, label="dead-de"
    )
    proxy_store.update_proxy_enrichment(dead.id, country_code="DE", is_hosting=True)
    spare = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.9", port=1080, label="spare-de"
    )
    proxy_store.update_proxy_enrichment(
        spare.id,
        country_code="DE",
        is_hosting=True,
        latency_ms=120,
        last_test_ok=True,
    )
    set_account_profile("acct1", proxy_mode="pool", proxy_id=dead.id)
    reset = proxy_store.delete_proxy_row(dead.id)
    assert "acct1" in reset
    binding = proxy_store.get_account_proxy_binding("acct1")
    assert binding["proxy_id"] == spare.id
    assert binding["mode"] != "direct"
    assert proxy_store.resolve_account_proxy_url("acct1") is not None


def test_deleted_proxy_fails_over_to_same_region_when_no_same_country(
    memory_session_local, isolated_env
):
    """同国家没有空闲代理：转移到同地区组（DE -> NL，同属 EU_WEST）。"""
    dead = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.8", port=1080, label="dead-de"
    )
    proxy_store.update_proxy_enrichment(dead.id, country_code="DE", is_hosting=True)
    spare_nl = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.10", port=1080, label="spare-nl"
    )
    proxy_store.update_proxy_enrichment(
        spare_nl.id,
        country_code="NL",
        is_hosting=True,
        latency_ms=150,
        last_test_ok=True,
    )
    spare_us = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.11", port=1080, label="spare-us"
    )
    proxy_store.update_proxy_enrichment(
        spare_us.id,
        country_code="US",
        is_hosting=True,
        latency_ms=50,
        last_test_ok=True,
    )
    set_account_profile("acct1", proxy_mode="pool", proxy_id=dead.id)
    proxy_store.delete_proxy_row(dead.id)
    binding = proxy_store.get_account_proxy_binding("acct1")
    # NL 与 DE 同组，优先于延迟更低但不同组的 US
    assert binding["proxy_id"] == spare_nl.id


def test_failover_keeps_one_account_per_proxy(memory_session_local, isolated_env):
    """同一批故障转移不把两个号分到同一个空闲代理上。"""
    dead = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.8", port=1080, label="dead-de"
    )
    proxy_store.update_proxy_enrichment(dead.id, country_code="DE", is_hosting=True)
    spare1 = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.9", port=1080, label="spare-de-1"
    )
    proxy_store.update_proxy_enrichment(
        spare1.id,
        country_code="DE",
        is_hosting=True,
        latency_ms=100,
        last_test_ok=True,
    )
    spare2 = proxy_store.create_proxy(
        ptype="socks5", host="5.6.7.10", port=1080, label="spare-de-2"
    )
    proxy_store.update_proxy_enrichment(
        spare2.id,
        country_code="DE",
        is_hosting=True,
        latency_ms=200,
        last_test_ok=True,
    )
    set_account_profile("acct1", proxy_mode="pool", proxy_id=dead.id)
    set_account_profile("acct2", proxy_mode="pool", proxy_id=dead.id)
    proxy_store.delete_proxy_row(dead.id)
    b1 = proxy_store.get_account_proxy_binding("acct1")
    b2 = proxy_store.get_account_proxy_binding("acct2")
    assert b1["proxy_id"] != b2["proxy_id"]
    assert {b1["proxy_id"], b2["proxy_id"]} == {spare1.id, spare2.id}
