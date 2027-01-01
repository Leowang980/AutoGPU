"""AutoGPU 核心逻辑与 Textual TUI 集成测试。"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from textual.widgets import Button, DataTable, Input, SelectionList, Switch

from autogpu.app import AutoGPUApp, ConfirmCloneModal
from autogpu.client import (
    AuthError,
    AutoDLClient,
    DemoAutoDLClient,
    RateLimitOrCaptchaError,
    build_clone_payg_payload,
    filter_and_sort_machines,
)
from autogpu.config import UserConfig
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
    machine = _sample_machine(disk_gb=30)
    opts = CloneOptions(
        source_instance=src,
        snapshot=snap,
        region_sign_list=["west-B", "west-C"],
        gpu_types=["RTX 4090"],
        req_gpu_amount=2,
        copy_data_disk=True,
        expand_data_disk_gb=50,  # 超过目标机器 30GB，自动截断为 30GB
        keep_service_address=False,
        dry_run=False,
    )

    payload = build_clone_payg_payload(opts, machine)
    assert payload["instance_uuid"] == "inst-src-001"
    info = payload["instance_info"]
    assert info["machine_id"] == "m-new-01"
    assert info["charge_type"] == "payg"
    assert info["req_gpu_amount"] == 2
    assert info["base_image_uuid"] == "PyTorch-2.3-CUDA12.1"
    assert info["copy_data_disk_after_clone"] is True
    assert info["expand_data_disk"] == 30 * BYTES_PER_GB
    assert payload["price_info"]["num"] == 2
    assert payload["price_info"]["expand_data_disk"] == 30 * BYTES_PER_GB


def test_filter_and_sort_machines() -> None:
    machines = [
        _sample_machine("m-expensive", "RTX 4090", idle=2, price_milli=2990),
        _sample_machine("m-cheap", "RTX 4090", idle=1, price_milli=1980),
        _sample_machine("m-4090d", "RTX 4090D", idle=2, price_milli=1700),
        _sample_machine("m-offline", "RTX 4090", idle=4, price_milli=1500, on_line=4),
        _sample_machine("m-other-gpu", "RTX 3090", idle=4, price_milli=1200),
    ]
    matched = filter_and_sort_machines(
        machines,
        req_gpu_amount=1,
        gpu_types=["RTX 4090"],
        max_price_per_gpu=2.5,
    )
    # 选中 RTX 4090 不应误匹配 RTX 4090D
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

        # 测试 Claude Code / Codex 风格底部斜杠命令 /price 2.5
        await app._handle_slash_command("/price 2.5")
        assert app.query_one("#inp-max-price", Input).value == "2.5"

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
