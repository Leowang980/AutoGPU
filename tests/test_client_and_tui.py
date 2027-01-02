"""AutoGPU 核心逻辑与 Textual TUI 集成测试。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from textual.widgets import Button, DataTable, Input, SelectionList, Switch

from autogpu.app import AutoGPUApp, ConfirmCloneModal
from autogpu.client import (
    APIError,
    AuthError,
    AutoDLClient,
    DemoAutoDLClient,
    RateLimitOrCaptchaError,
    build_clone_payg_payload,
    filter_and_sort_machines,
)
from autogpu.config import UserConfig, load_config, save_config
from autogpu.models import BYTES_PER_GB, CloneOptions, Instance, InstanceSnapshot, Machine


def _sample_instance() -> Instance:
    return Instance(
        uuid="inst-src-001",
        name="train-llm",
        status="shutdown",
        region_sign="west-B",
        region_name="西北B区",
        machine_alias="west-b-01",
        machine_id="m-old-01",
        gpu_name="RTX 4090",
        req_gpu_amount=1,
        charge_type="payg",
        expand_data_disk_size=50 * BYTES_PER_GB,
        gpu_idle_num=0,
        private_image_uuid="",
        reproduction_uuid="",
        reproduction_id=0,
    )


def _sample_machine(
    machine_id: str = "m-new-01",
    gpu_name: str = "RTX 4090",
    idle: int = 2,
    price_milli: int = 2180,
    disk_gb: int = 200,
    on_line: int = 1,
) -> Machine:
    return Machine(
        machine_id=machine_id,
        machine_alias=f"alias-{machine_id}",
        region_sign="west-C",
        region_name="西北B区",
        gpu_name=gpu_name,
        gpu_idle_num=idle,
        gpu_all_num=8,
        payg_price_milli=price_milli,
        cpu_per_gpu=16,
        memory_per_gpu_gb=64,
        available_data_disk_bytes=disk_gb * BYTES_PER_GB,
        highest_cuda_version="12.4",
        driver_version="550.90",
        chip_corp="NVIDIA",
        cpu_arch="x86_64",
        on_line=on_line,
        binding_instance_num=2,
        max_instance_num=16,
    )


def test_build_clone_payg_payload_copies_system_and_data_disk() -> None:
    src = _sample_instance()
    snap = InstanceSnapshot(
        instance_uuid=src.uuid,
        image_type="public",
        base_image_uuid="PyTorch-2.3-CUDA12.1",
        chip_corp="NVIDIA",
        cpu_arch="x86_64",
        image_cuda="12.1",
    )
    machine_small = _sample_machine(disk_gb=30)
    machine_ok = _sample_machine(disk_gb=120)
    opts = CloneOptions(
        source_instance=src,
        snapshot=snap,
        region_sign_list=["west-B", "west-C"],
        gpu_types=["RTX 4090"],
        req_gpu_amount=2,
        copy_data_disk=True,
        expand_data_disk_gb=50,
        keep_service_address=False,
        dry_run=False,
    )

    # 目标机器可扩容盘不足（30GB < 50GB）应直接拒绝，不能静默截断
    with pytest.raises(APIError, match="可扩容数据盘不足"):
        build_clone_payg_payload(opts, machine_small)

    payload = build_clone_payg_payload(opts, machine_ok)
    assert payload["instance_uuid"] == "inst-src-001"
    info = payload["instance_info"]
    assert info["machine_id"] == "m-new-01"
    assert info["charge_type"] == "payg"
    assert info["req_gpu_amount"] == 2
    assert info["base_image_uuid"] == "PyTorch-2.3-CUDA12.1"
    assert info["copy_data_disk_after_clone"] is True
    assert info["expand_data_disk"] == 50 * BYTES_PER_GB
    assert payload["price_info"]["num"] == 2
    assert payload["price_info"]["expand_data_disk"] == 50 * BYTES_PER_GB


def test_machine_from_api_parses_real_autodl_disk_and_memory_fields() -> None:
    m = Machine.from_api(
        {
            "machine_id": "m-real-01",
            "machine_alias": "west-b-real",
            "region_sign": "west-B",
            "region_name": "西北B区",
            "gpu_name": "RTX 5090 D",
            "gpu_idle_num": 1,
            "gpu_number": 8,
            "payg_price": 3280,
            "cpu_per_gpu": 16,
            "mem_per_gpu": 90 * BYTES_PER_GB,
            "max_instance_disk_size": 50 * BYTES_PER_GB,
            "max_data_disk_expand_size": 250 * BYTES_PER_GB,
            "on_line": 1,
            "binding_instance_num": 2,
            "max_instance_num": 16,
        }
    )
    assert m.gpu_all_num == 8
    assert m.memory_per_gpu_gb == 90
    assert m.free_data_disk_gb == 50
    assert m.available_data_disk_gb == 250
    assert m.total_data_disk_gb == 300


@pytest.mark.asyncio
async def test_list_machines_paginates_all_results() -> None:
    pages_seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/user/machine/list":
            body = json.loads(request.content.decode())
            page = body["page_index"]
            pages_seen.append(page)
            if page == 1:
                items = [
                    {"machine_id": "m1", "gpu_name": "RTX 5090", "gpu_idle_num": 0, "gpu_number": 8, "payg_price": 3140},
                    {"machine_id": "m2", "gpu_name": "RTX 5090", "gpu_idle_num": 0, "gpu_number": 8, "payg_price": 3140},
                ]
            else:
                items = [
                    {"machine_id": "m3", "gpu_name": "RTX 5090", "gpu_idle_num": 1, "gpu_number": 8, "payg_price": 3140, "on_line": 2, "max_data_disk_expand_size": 700 * BYTES_PER_GB},
                ]
            return httpx.Response(
                200,
                content=json.dumps(
                    {"code": "Success", "data": {"result_total": 3, "list": items}}
                ).encode(),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = AutoDLClient(token="fake-token")
    client._client = httpx.AsyncClient(
        base_url="https://www.autodl.com", transport=transport
    )
    machines = await client.list_machines(region_sign_list=["west-B"], page_size=2)
    assert pages_seen == [1, 2]
    assert [m.machine_id for m in machines] == ["m1", "m2", "m3"]
    assert machines[2].available_data_disk_gb == 700
    await client.close()


def test_filter_and_sort_machines() -> None:
    machines = [
        _sample_machine("m-expensive", "RTX 4090", idle=2, price_milli=2990, disk_gb=200),
        _sample_machine("m-small-disk", "RTX 4090", idle=2, price_milli=1800, disk_gb=20),
        _sample_machine("m-cheap", "RTX 4090", idle=1, price_milli=1980, disk_gb=80),
        _sample_machine("m-4090d", "RTX 4090D", idle=2, price_milli=1700, disk_gb=200),
        _sample_machine("m-offline", "RTX 4090", idle=4, price_milli=1500, on_line=4),
        _sample_machine("m-other-gpu", "RTX 3090", idle=4, price_milli=1200),
    ]
    matched = filter_and_sort_machines(
        machines,
        req_gpu_amount=1,
        gpu_types=["RTX 4090"],
        max_price_per_gpu=2.5,
        min_expand_data_disk_gb=50,
    )
    # 选中 RTX 4090 不应误匹配 RTX 4090D，且必须过滤掉可扩容盘 < 50GB 的 m-small-disk
    assert [m.machine_id for m in matched] == ["m-cheap"]


@pytest.mark.asyncio
async def test_client_parses_region_gpu_options() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/machine/region/gpu_type":
            body = json.loads(request.content.decode())
            assert body == {"region_sign_list": ["west-B", "west-C"]}
            return httpx.Response(
                200,
                content=json.dumps(
                    {
                        "code": "Success",
                        "data": [
                            {"RTX 5090": {"idle_gpu_num": 0, "total_gpu_num": 64}},
                            {"RTX 5090D": {"idle_gpu_num": 3, "total_gpu_num": 48}},
                            {"RTX 4090": {"idle_gpu_num": 12, "total_gpu_num": 320}},
                        ],
                    }
                ).encode(),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = AutoDLClient(token="fake-token")
    client._client = httpx.AsyncClient(
        base_url="https://www.autodl.com", transport=transport
    )

    opts = await client.get_region_gpu_options(["west-B", "west-C"])
    assert [o.gpu_name for o in opts] == ["RTX 5090", "RTX 5090D", "RTX 4090"]
    assert opts[1].idle_gpu_num == 3
    assert opts[1].total_gpu_num == 48
    assert "空闲 3/48" in opts[1].display_label

    await client.close()


@pytest.mark.asyncio
async def test_client_classifies_auth_and_captcha_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/wallet":
            return httpx.Response(
                200,
                content=json.dumps(
                    {"code": "AuthorizeFailed", "msg": "登录超时，请重新登录"}
                ).encode(),
            )
        if request.url.path == "/api/v1/user/machine/list":
            return httpx.Response(
                200,
                content=json.dumps(
                    {"code": "RiskControl", "msg": "请求过于频繁，请完成验证码"}
                ).encode(),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = AutoDLClient(token="fake-token")
    client._client = httpx.AsyncClient(
        base_url="https://www.autodl.com", transport=transport
    )

    with pytest.raises(AuthError):
        await client.get_wallet_balance()

    with pytest.raises(RateLimitOrCaptchaError):
        await client.list_machines(region_sign_list=["west-B"])

    await client.close()


@pytest.fixture(autouse=True)
def notifications(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("autogpu.app.notify_all", mock)
    return mock


def test_live_mode_is_session_only(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text('{"dry_run": false, "default_gpu_count": 2}')
    cfg = load_config(path)
    assert cfg.dry_run and cfg.default_gpu_count == 2
    cfg.dry_run = False
    save_config(cfg, path)
    assert json.loads(path.read_text()).get("dry_run", True) is True


@pytest.fixture
def order_request():
    return AsyncMock(return_value=httpx.Response(200, json={"code": "Success"}))


@pytest.fixture
async def offline_app(monkeypatch, order_request):
    client = AutoDLClient(token="fake-token")
    client._client = httpx.AsyncClient(
        base_url="https://test.invalid", transport=httpx.MockTransport(order_request)
    )
    monkeypatch.setattr(client, "list_machines", AsyncMock(return_value=[_sample_machine()]))
    app = AutoGPUApp(demo=True, client=client, config=UserConfig())
    monkeypatch.setattr(app, "_initial_load", AsyncMock())
    app.selected_instance = _sample_instance()
    async with app.run_test(size=(120, 38)) as pilot:
        await app._handle_slash_command("/live")
        yield app, pilot


@pytest.mark.parametrize("control", ["command", "key", "switch", "restart"])
async def test_switch_to_dry_stops_live_before_order(offline_app, order_request, control) -> None:
    app, pilot = offline_app
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_query(**kwargs):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            pass  # 即使查询忽略取消并返回了命中的机器，也不能下单
        return [_sample_machine()]

    app.client.list_machines.side_effect = slow_query
    await app._handle_slash_command("/snipe")
    old = app._snipe_task
    await asyncio.wait_for(started.wait(), 1)
    if control == "key":
        await pilot.press("d")
    elif control == "switch":
        app.query_one("#sw-dry-run", Switch).value = True
    else:
        await app._handle_slash_command("/dry")
    assert app.query_one("#sw-dry-run", Switch).value
    assert app._snipe_task is None

    if control == "restart":
        # 在旧任务退出之前，立即启动同样是 LIVE 的新任务。
        app.client.list_machines.side_effect = None
        app.client.list_machines.return_value = []
        await app._handle_slash_command("/live")
        await app._handle_slash_command("/snipe")
        new = app._snipe_task
    release.set()
    await asyncio.wait_for(old, 1)
    order_request.assert_not_awaited()
    if control == "restart":
        assert app._snipe_task is new and new is not old
        assert str(app.query_one("#btn-snipe", Button).label) == "停止抢卡 (s)"
        await app._handle_slash_command("/stop")
        await asyncio.gather(new, return_exceptions=True)


async def test_manual_clone_rechecks_mode_after_confirmation(offline_app, order_request) -> None:
    app, _ = offline_app
    options = app._read_clone_options()
    assert not options.dry_run
    await app._handle_slash_command("/dry")
    await app._run_manual_clone(options, _sample_machine())
    order_request.assert_not_awaited()


async def test_source_change_invalidates_pending_clones(offline_app, order_request) -> None:
    app, _ = offline_app
    options = app._read_clone_options()
    started = asyncio.Event()

    async def slow_query(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return [_sample_machine()]

    app.client.list_machines.side_effect = slow_query
    await app._handle_slash_command("/snipe")
    task = app._snipe_task
    await asyncio.wait_for(started.wait(), 1)
    await app._select_instance(None)
    await asyncio.wait_for(task, 1)
    assert app._snipe_task is None
    assert app.selected_machine is None
    await app._run_manual_clone(options, _sample_machine())
    order_request.assert_not_awaited()


@pytest.mark.parametrize(
    "response",
    [
        httpx.ReadTimeout("response lost"),
        httpx.Response(502, text="Bad Gateway"),
        httpx.Response(200, json=[]),
        httpx.Response(503, json={"code": "Success"}),
        httpx.Response(200, json={"code": "UnknownError"}),
    ],
    ids=["timeout", "gateway", "malformed", "http_error", "unknown_code"],
)
async def test_lost_clone_response_never_retries(
    offline_app, order_request, notifications, response
) -> None:
    app, _ = offline_app
    order_request.side_effect = [response]
    await app._handle_slash_command("/snipe")
    await asyncio.wait_for(app._snipe_task, 1)
    order_request.assert_awaited_once()
    request = order_request.await_args.args[0]
    assert request.method == "POST"
    assert request.url.path == "/api/v1/order/instance/clone/payg"
    assert app._snipe_task is None
    assert "核对" in notifications.await_args.args[1]


async def test_dry_after_post_preserves_response_and_blocks_second_order(
    offline_app, order_request, notifications
) -> None:
    app, _ = offline_app
    sent = asyncio.Event()
    release = asyncio.Event()

    async def delayed_response(request):
        sent.set()
        await release.wait()
        return httpx.Response(200, json={"code": "Success"})

    order_request.side_effect = delayed_response
    await app._handle_slash_command("/snipe")
    task = app._snipe_task
    await asyncio.wait_for(sent.wait(), 1)
    await app._handle_slash_command("/dry")
    await app._handle_slash_command("/stop")
    await app._handle_slash_command("/live")
    await app._handle_slash_command("/snipe")
    app.action_clone_selected()
    assert not isinstance(app.screen, ConfirmCloneModal)
    assert app._snipe_task is task
    release.set()
    await asyncio.wait_for(task, 1)
    order_request.assert_awaited_once()
    assert "成功" in notifications.await_args.args[0]
    assert app._snipe_task is None


async def test_query_error_retries_before_single_order(
    offline_app, order_request, monkeypatch
) -> None:
    app, _ = offline_app
    app.client.list_machines.side_effect = [APIError("network error"), [_sample_machine()]]
    monkeypatch.setattr("autogpu.app.MIN_POLL_INTERVAL", 0)
    app.query_one("#inp-interval", Input).value = "0"
    await app._handle_slash_command("/snipe")
    await asyncio.wait_for(app._snipe_task, 1)
    assert app.client.list_machines.await_count == 2
    order_request.assert_awaited_once()


async def test_clone_refresh_keeps_original_source_for_next_live_order(monkeypatch) -> None:
    source = _sample_instance()
    updated = replace(source, gpu_idle_num=2)
    clone = replace(source, uuid="inst-demo-cloned-999", status="running")
    client = DemoAutoDLClient()
    lists = AsyncMock(side_effect=[[source], [clone, updated], [updated, clone]])
    monkeypatch.setattr(client, "list_instances", lists)
    app = AutoGPUApp(demo=True, client=client, config=UserConfig())
    async with app.run_test(size=(120, 38)) as pilot:
        await app.workers.wait_for_complete()
        await app._handle_slash_command("/live")
        assert await app._execute_clone(app._read_clone_options(), _sample_machine())
        await pilot.pause()
        table = app.query_one("#instances-table", DataTable)
        assert app.selected_instance is updated
        assert table.cursor_row == 1
        assert app.selected_snapshot.instance_uuid == source.uuid
        payload = build_clone_payg_payload(app._read_clone_options(), _sample_machine())
        assert payload["instance_uuid"] == source.uuid

        # 用户明确选择新实例后，手动刷新也要跟随 UUID，而不是固定某一行。
        await pilot.press("1", "up")
        await app.workers.wait_for_complete()
        assert app.selected_instance is clone
        await app._handle_slash_command("/refresh")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.selected_instance is clone
        assert table.cursor_row == 1


async def test_missing_source_requires_explicit_reselection(monkeypatch) -> None:
    source = _sample_instance()
    other = replace(source, uuid="other")
    client = DemoAutoDLClient()
    lists = AsyncMock(side_effect=[[source], [other], [other]])
    monkeypatch.setattr(client, "list_instances", lists)
    app = AutoGPUApp(demo=True, client=client, config=UserConfig())
    async with app.run_test(size=(120, 38)) as pilot:
        await app.workers.wait_for_complete()
        assert app.selected_instance is source
        for _ in range(2):
            await app._load_account_and_instances()
            await pilot.pause()
            assert app.selected_instance is None
            assert app.selected_snapshot is None
            with pytest.raises(ValueError, match="选择"):
                app._read_clone_options()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        assert app.selected_instance is other


@pytest.mark.asyncio
async def test_tui_demo_flow_query_and_dry_run_snipe() -> None:
    cfg = UserConfig(
        token="demo-token",
        copy_data_disk=True,
        dry_run=True,
        default_poll_interval=5.0,
    )
    app = AutoGPUApp(demo=True, client=DemoAutoDLClient(), config=cfg)

    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause(0.4)

        # Step 1: 验证实例表已加载并自动选中第一个实例 & 自动锁定同数据中心所在区
        assert app.active_step == "step-instances"
        inst_table = app.query_one("#instances-table", DataTable)
        assert inst_table.row_count == 2
        assert app.selected_instance is not None
        assert app.selected_instance.uuid == "inst-demo-4090-001"
        assert app.locked_regions == ["west-B", "west-C"]
        assert app.query_one("#inp-expand-gb", Input).value == "50"
        assert app.query_one("#sw-copy-data", Switch).value is True

        # 切换到 Step 2（目标 GPU 大视窗）
        await pilot.press("2")
        await pilot.pause(0.1)
        assert app.active_step == "step-gpus"

        # 验证已动态抓取当前地区的 GPU 可选列表
        selector = app.query_one("#gpu-selector", SelectionList)
        assert selector.option_count == 5
        assert [o.gpu_name for o in app.gpu_options] == [
            "RTX 5090",
            "RTX 5090D",
            "RTX 4090",
            "RTX 4090D",
            "RTX 3090",
        ]

        # 在多选列表中勾选 RTX 4090D
        selector.select("RTX 4090D")
        await pilot.pause(0.1)
        assert list(selector.selected) == ["RTX 4090D"]

        # 测试 Claude Code / Codex 风格底部斜杠命令 /price 2.5 与 /interval 1
        await app._handle_slash_command("/price 2.5")
        await app._handle_slash_command("/interval 1")
        assert app.query_one("#inp-max-price", Input).value == "2.5"
        assert app._read_clone_options().poll_interval_sec == 1.0

        # 按 m 查询可用 GPU 机器并自动跳到 Step 3 监控页
        await pilot.press("m")
        await pilot.pause(0.3)
        assert app.active_step == "step-monitor"
        mach_table = app.query_one("#machines-table", DataTable)
        assert mach_table.row_count == 1
        assert app.selected_machine is not None
        assert app.selected_machine.gpu_name == "RTX 4090D"

        # 按 s 开启自动抢卡（Dry-Run 模式下应立即命中并自动停止）
        await pilot.press("s")
        await pilot.pause(0.5)
        assert app._snipe_task is None
        assert str(app.query_one("#btn-snipe", Button).label) == "开始自动抢卡 (s)"

        # 通过斜杠命令 /live 切换真实下单，再按 c 应弹出二次确认框
        await app._handle_slash_command("/live")
        assert app.query_one("#sw-dry-run", Switch).value is False
        await pilot.press("c")
        await pilot.pause(0.2)
        assert isinstance(app.screen, ConfirmCloneModal)

        # 在弹窗中点击确认克隆
        await pilot.click("#confirm-ok")
        await pilot.pause(0.4)
        assert not isinstance(app.screen, ConfirmCloneModal)
