"""AutoGPU Textual TUI 主界面：查看实例 -> 选择源实例 -> 克隆（系统盘+数据盘）-> 手动选卡 / 自动蹲守抢卡。"""

from __future__ import annotations

import asyncio
import json
import random
from datetime import datetime
from typing import Any

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    RichLog,
    SelectionList,
    Static,
    Switch,
)
from textual.widgets.selection_list import Selection

from autogpu.client import (
    APIError,
    AuthError,
    AutoDLClient,
    DemoAutoDLClient,
    RateLimitOrCaptchaError,
    filter_and_sort_machines,
)
from autogpu.config import CONFIG_FILE, UserConfig, load_config, save_config
from autogpu.models import (
    CloneOptions,
    GpuStockOption,
    Instance,
    InstanceSnapshot,
    Machine,
    Region,
)
from autogpu.notifier import notify_all

MIN_POLL_INTERVAL = 5.0


def _now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _parse_csv(text: str) -> list[str]:
    normalized = text.replace("，", ",")
    return [part.strip() for part in normalized.split(",") if part.strip()]


class TokenModal(ModalScreen[tuple[str, str] | None]):
    """配置 AutoDL Authorization Token 与可选 Webhook 的弹窗。"""

    BINDINGS = [Binding("escape", "cancel", "取消")]

    def __init__(self, current_token: str = "", current_webhook: str = "") -> None:
        super().__init__()
        self._current_token = current_token
        self._current_webhook = current_webhook

    def compose(self) -> ComposeResult:
        with Container(id="token-dialog"):
            yield Static("配置 AutoDL 登录凭证（Authorization Token）", classes="modal-title")
            yield Static(
                "获取方法：\n"
                "1. 在浏览器登录 https://www.autodl.com/console/instance/list\n"
                "2. 按 F12 打开开发者工具 -> Network，任选一个 api/v1 请求，复制 Request Header 中的 Authorization\n"
                "   （或在 Console 执行：copy(localStorage.getItem('token'))）\n"
                f"3. 凭证将仅保存在本地 {CONFIG_FILE}（权限 0600）",
                classes="modal-help",
            )
            yield Label("Authorization Token:")
            yield Input(
                value=self._current_token,
                placeholder="粘贴你的 AutoDL Authorization Token...",
                password=True,
                id="token-input",
            )
            yield Label("通知 Webhook URL（可选，支持飞书 / 钉钉机器人）:")
            yield Input(
                value=self._current_webhook,
                placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/...",
                id="webhook-input",
            )
            with Horizontal(classes="modal-actions"):
                yield Button("保存并连接", variant="primary", id="token-save")
                yield Button("取消", variant="default", id="token-cancel")

    def on_mount(self) -> None:
        self.query_one("#token-input", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#token-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#token-save")
    def _on_save(self) -> None:
        token = self.query_one("#token-input", Input).value.strip()
        webhook = self.query_one("#webhook-input", Input).value.strip()
        self.dismiss((token, webhook))


class ConfirmCloneModal(ModalScreen[bool]):
    """真实下单（非 Dry-Run）前的二次确认弹窗。"""

    BINDINGS = [Binding("escape", "cancel", "取消")]

    def __init__(self, options: CloneOptions, machine: Machine) -> None:
        super().__init__()
        self._options = options
        self._machine = machine

    def compose(self) -> ComposeResult:
        src = self._options.source_instance
        m = self._machine
        total_price = m.price_per_gpu_hour * self._options.req_gpu_amount
        disk_text = (
            f"拷贝系统盘 + 数据盘（扩容 {self._options.expand_data_disk_gb} GB）"
            if self._options.copy_data_disk
            else "仅拷贝系统盘（不拷贝数据盘）"
        )
        with Container(id="confirm-dialog"):
            yield Static("确认提交按量付费克隆订单？", classes="modal-title")
            yield Static(
                f"源实例：{src.display_name} ({src.uuid})\n"
                f"克隆内容：{disk_text}\n"
                f"目标机器：{m.machine_alias} ({m.region_name} / {m.region_sign})\n"
                f"目标 GPU：{m.gpu_name} × {self._options.req_gpu_amount} 卡（当前空闲 {m.gpu_idle_num}/{m.gpu_all_num}）\n"
                f"预估单价：¥{total_price:.2f} / 小时（按量付费 payg）\n\n"
                "提示：提交后将按 AutoDL 按量计费规则开始计费。",
                classes="modal-help",
            )
            with Horizontal(classes="modal-actions"):
                yield Button("确认立即克隆", variant="error", id="confirm-ok")
                yield Button("取消", variant="default", id="confirm-cancel")

    def action_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#confirm-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#confirm-ok")
    def _on_ok(self) -> None:
        self.dismiss(True)


class AutoGPUApp(App[None]):
    """AutoDL 实例克隆与抢卡 TUI 应用。"""

    TITLE = "AutoGPU · AutoDL 克隆实例与自动抢卡"
    SUB_TITLE = "选择无卡实例 -> 克隆（系统盘+数据盘）-> 手动选卡 / 自动蹲守"

    BINDINGS = [
        Binding("r", "refresh_instances", "刷新实例"),
        Binding("g", "refresh_gpu_options", "拉取GPU选项"),
        Binding("m", "query_machines", "查可用GPU"),
        Binding("c", "clone_selected", "克隆选中"),
        Binding("s", "toggle_snipe", "开始/停止抢卡"),
        Binding("t", "open_token_modal", "配置Token"),
        Binding("q", "quit", "退出"),
    ]

    CSS = """
    Screen {
        layout: vertical;
        background: $surface;
    }

    #status-bar {
        height: 3;
        padding: 0 1;
        background: $panel;
        border-bottom: solid $primary-darken-2;
        align-vertical: middle;
    }

    #status-account {
        width: 1fr;
        content-align-vertical: middle;
    }

    #status-mode {
        width: auto;
        padding: 0 2;
        text-style: bold;
        content-align-vertical: middle;
    }

    .mode-dry {
        background: $warning-darken-2;
        color: $text;
    }

    .mode-live {
        background: $error-darken-1;
        color: $text;
    }

    #status-snipe {
        width: auto;
        padding: 0 2;
        content-align-vertical: middle;
        color: $accent;
    }

    #main-body {
        height: 1fr;
        layout: horizontal;
    }

    #left-pane {
        width: 40%;
        min-width: 40;
        border-right: solid $primary-darken-2;
        padding: 0 1;
    }

    #right-pane {
        width: 60%;
        padding: 0 1;
    }

    .section-title {
        height: 1;
        margin-top: 1;
        text-style: bold;
        color: $accent;
    }

    #instances-table {
        height: 1fr;
        min-height: 10;
        border: round $primary-darken-1;
    }

    #selected-instance-box {
        height: auto;
        max-height: 9;
        margin-top: 1;
        margin-bottom: 1;
        padding: 0 1;
        border: round $secondary;
        background: $boost;
    }

    #config-box {
        height: auto;
        max-height: 24;
        border: round $primary-darken-1;
        padding: 0 1;
        background: $panel;
    }

    .form-row {
        height: 3;
        align-vertical: middle;
    }

    .field-label {
        width: 15;
        content-align-vertical: middle;
        color: $text-muted;
    }

    .field-label-short {
        width: 13;
        content-align-vertical: middle;
        color: $text-muted;
        padding-left: 1;
    }

    .field-input {
        width: 1fr;
    }

    .field-input-sm {
        width: 12;
    }

    #switch-row {
        height: 3;
        align-vertical: middle;
    }

    .switch-label {
        width: auto;
        padding: 0 1 0 1;
        content-align-vertical: middle;
    }

    #gpu-header-row {
        height: 3;
        align-vertical: middle;
    }

    #gpu-selected-summary {
        width: 1fr;
        content-align-vertical: middle;
        color: $accent;
    }

    .mini-btn {
        min-width: 10;
        height: 3;
        margin-left: 1;
    }

    #gpu-selector {
        height: 6;
        border: round $secondary;
        margin-bottom: 1;
    }

    #action-row {
        height: 3;
        margin-top: 1;
        align-vertical: middle;
    }

    #action-row Button {
        margin-right: 1;
    }

    #machines-table {
        height: 1fr;
        min-height: 8;
        border: round $primary-darken-1;
    }

    #log-box {
        height: 10;
        border: round $primary-darken-2;
        background: $surface-darken-1;
    }

    TokenModal, ConfirmCloneModal {
        align: center middle;
    }

    #token-dialog, #confirm-dialog {
        width: 78;
        height: auto;
        padding: 1 2;
        border: thick $primary;
        background: $surface;
    }

    .modal-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }

    .modal-help {
        color: $text-muted;
        margin-bottom: 1;
    }

    .modal-actions {
        height: 3;
        margin-top: 1;
        align-horizontal: right;
    }

    .modal-actions Button {
        margin-left: 1;
    }
    """

    def __init__(
        self,
        *,
        demo: bool = False,
        client: AutoDLClient | None = None,
        config: UserConfig | None = None,
    ) -> None:
        super().__init__()
        self.demo = demo
        self.cfg = config if config is not None else load_config()
        if client is not None:
            self.client = client
        elif demo:
            self.client = DemoAutoDLClient()
        else:
            self.client = AutoDLClient(token=self.cfg.token)

        self.regions: list[Region] = []
        self.gpu_options: list[GpuStockOption] = []
        self.instances: list[Instance] = []
        self.machines: list[Machine] = []
        self.selected_instance: Instance | None = None
        self.selected_snapshot: InstanceSnapshot | None = None
        self.selected_machine: Machine | None = None
        self.user_name: str = "未登录"
        self.balance: float | None = None

        self._snipe_task: asyncio.Task[None] | None = None
        self._snipe_round: int = 0
        self._gpu_options_loaded_once: bool = False

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="status-bar"):
            yield Static("账号: 加载中...", id="status-account")
            yield Static("试运行 DRY-RUN", id="status-mode", classes="mode-dry")
            yield Static("状态: 待命", id="status-snipe")

        with Horizontal(id="main-body"):
            with Vertical(id="left-pane"):
                yield Static("1. 我的容器实例 (/console/instance/list)", classes="section-title")
                yield DataTable(id="instances-table", cursor_type="row")
                yield Static(
                    "请从上方选择要克隆的源实例（默认开启拷贝系统盘 + 数据盘）",
                    id="selected-instance-box",
                )

            with Vertical(id="right-pane"):
                yield Static("2. 克隆与抢卡配置（系统盘必选）", classes="section-title")
                with VerticalScroll(id="config-box"):
                    with Horizontal(id="switch-row"):
                        yield Switch(value=self.cfg.copy_data_disk, id="sw-copy-data")
                        yield Label("同时拷贝数据盘", classes="switch-label")
                        yield Switch(value=self.cfg.dry_run, id="sw-dry-run")
                        yield Label("试运行(Dry-Run)", classes="switch-label")
                        yield Switch(value=self.cfg.keep_service_address, id="sw-keep-addr")
                        yield Label("保留服务地址", classes="switch-label")

                    with Horizontal(classes="form-row"):
                        yield Label("目标地区列表:", classes="field-label")
                        yield Input(
                            value="",
                            placeholder="选实例后自动填充同数据中心区，修改后按回车刷新可选GPU",
                            id="inp-regions",
                            classes="field-input",
                        )

                    with Horizontal(id="gpu-header-row"):
                        yield Static(
                            "目标 GPU（空格/点击多选，留空=不限）: 加载中...",
                            id="gpu-selected-summary",
                        )
                        yield Button("刷新GPU选项 (g)", id="btn-gpu-refresh", classes="mini-btn")
                        yield Button("清空已选", id="btn-gpu-clear", classes="mini-btn")

                    yield SelectionList[str](id="gpu-selector")

                    with Horizontal(classes="form-row"):
                        yield Label("GPU 卡数:", classes="field-label")
                        yield Input(
                            value=str(self.cfg.default_gpu_count),
                            id="inp-gpu-num",
                            classes="field-input-sm",
                        )
                        yield Label("最高单价¥/h:", classes="field-label-short")
                        yield Input(
                            value="" if self.cfg.default_max_price is None else str(self.cfg.default_max_price),
                            placeholder="不限",
                            id="inp-max-price",
                            classes="field-input-sm",
                        )
                        yield Label("数据盘扩容GB:", classes="field-label-short")
                        yield Input(
                            value="0",
                            id="inp-expand-gb",
                            classes="field-input-sm",
                        )

                    with Horizontal(classes="form-row"):
                        yield Label("轮询间隔(秒):", classes="field-label")
                        yield Input(
                            value=str(int(self.cfg.default_poll_interval)),
                            id="inp-interval",
                            classes="field-input-sm",
                        )
                        yield Label("新实例名称:", classes="field-label-short")
                        yield Input(
                            value="",
                            placeholder="可选备注名（留空默认）",
                            id="inp-new-name",
                            classes="field-input",
                        )

                with Horizontal(id="action-row"):
                    yield Button("刷新实例 (r)", id="btn-refresh", variant="default")
                    yield Button("查可用GPU (m)", id="btn-query", variant="primary")
                    yield Button("立即克隆选中 (c)", id="btn-clone-now", variant="warning")
                    yield Button("开始自动抢卡 (s)", id="btn-snipe", variant="success")
                    yield Button("Token (t)", id="btn-token", variant="default")

                yield Static("3. 当前可用 GPU 机器（按单价从低到高排序）", classes="section-title")
                yield DataTable(id="machines-table", cursor_type="row")

                yield Static("4. 运行日志", classes="section-title")
                yield RichLog(id="log-box", highlight=True, markup=True)

        yield Footer()

    def on_mount(self) -> None:
        inst_table = self.query_one("#instances-table", DataTable)
        inst_table.add_columns("实例名", "状态", "原GPU", "地区", "节点余卡", "扩容盘")

        mach_table = self.query_one("#machines-table", DataTable)
        mach_table.add_columns(
            "GPU型号", "空闲/总", "单价(¥/h)", "地区", "可用盘", "CUDA", "CPU/内存", "节点"
        )

        self._refresh_mode_badge()
        if self.demo:
            self._log("[bold cyan]已启动离线演示模式（--demo），所有操作均为本地模拟，不会访问真实账户。[/]")
        elif not self.cfg.token:
            self._log("[yellow]尚未检测到 AutoDL Token，请点击右上角 Token (t) 按钮配置浏览器登录凭证。[/]")

        self.run_worker(self._initial_load(), exclusive=False)

    async def on_unmount(self) -> None:
        self._stop_snipe_task(update_ui=False)
        await self.client.close()

    def _log(self, message: str) -> None:
        log = self.query_one("#log-box", RichLog)
        log.write(f"[dim]{_now_str()}[/] {message}")

    def _refresh_mode_badge(self) -> None:
        dry_run = self.query_one("#sw-dry-run", Switch).value
        badge = self.query_one("#status-mode", Static)
        badge.remove_class("mode-dry", "mode-live")
        if dry_run:
            badge.update("试运行 DRY-RUN（不真实扣费）")
            badge.add_class("mode-dry")
        else:
            badge.update("真实下单 LIVE（命中即克隆扣费）")
            badge.add_class("mode-live")

    def _refresh_account_bar(self) -> None:
        bal_text = f"¥{self.balance:.2f}" if self.balance is not None else "--"
        mode_tag = " [DEMO]" if self.demo else ""
        self.query_one("#status-account", Static).update(
            f"账号: {self.user_name}{mode_tag}   |   余额: {bal_text}"
        )

    def _set_snipe_status(self, text: str) -> None:
        self.query_one("#status-snipe", Static).update(f"状态: {text}")

    async def _initial_load(self) -> None:
        try:
            self.regions = await self.client.get_regions()
            self._log(f"已加载 {len(self.regions)} 个可用区元数据。")
        except Exception as exc:
            self._log(f"[yellow]拉取可用区列表失败（不影响手动输入）: {exc}[/]")

        if not self.demo and not self.cfg.token:
            self.action_open_token_modal()
            return

        await self._load_account_and_instances()

    async def _load_account_and_instances(self) -> None:
        self._log("正在拉取账号余额与容器实例列表...")
        try:
            user_name, balance, instances = await asyncio.gather(
                self.client.get_user_name(),
                self.client.get_wallet_balance(),
                self.client.list_instances(),
            )
            self.user_name = user_name
            self.balance = balance
            self.instances = instances
            self._refresh_account_bar()
            self._render_instances_table()
            self._log(f"[green]加载完成：共 {len(instances)} 个实例，余额 ¥{balance:.2f}。[/]")
            if instances:
                await self._select_instance(instances[0])
        except AuthError as exc:
            self._log(f"[bold red]{exc}[/]")
            self.user_name = "Token无效/过期"
            self._refresh_account_bar()
        except Exception as exc:
            self._log(f"[red]加载实例列表失败: {exc}[/]")

    def _render_instances_table(self) -> None:
        table = self.query_one("#instances-table", DataTable)
        table.clear()
        for inst in self.instances:
            idle_str = "-" if inst.gpu_idle_num is None else f"{inst.gpu_idle_num}卡"
            disk_str = f"+{inst.expand_data_disk_gb}G" if inst.expand_data_disk_gb > 0 else "默认"
            table.add_row(
                inst.display_name,
                inst.status_label,
                f"{inst.gpu_name}×{inst.req_gpu_amount}",
                f"{inst.region_name}",
                idle_str,
                disk_str,
                key=inst.uuid,
            )

    def _render_machines_table(self, machines: list[Machine]) -> None:
        self.machines = machines
        self.selected_machine = machines[0] if machines else None
        table = self.query_one("#machines-table", DataTable)
        table.clear()
        for m in machines:
            table.add_row(
                m.gpu_name,
                f"{m.gpu_idle_num}/{m.gpu_all_num}",
                f"¥{m.price_per_gpu_hour:.2f}",
                f"{m.region_name}({m.region_sign})",
                f"{m.available_data_disk_gb}G" if m.available_data_disk_gb else "-",
                m.highest_cuda_version or "-",
                f"{m.cpu_per_gpu}C/{m.memory_per_gpu_gb}G" if m.cpu_per_gpu else "-",
                m.machine_alias,
                key=m.machine_id,
            )

    def _peer_regions_for(self, region_sign: str) -> list[str]:
        """找到与源实例同 data_center 且支持克隆的区域列表（与 AutoDL 克隆规则一致）。"""
        if not region_sign:
            return []
        target_dc = ""
        for r in self.regions:
            if r.region_sign == region_sign:
                target_dc = r.data_center
                break
        if not target_dc:
            return [region_sign]
        peers = [
            r.region_sign
            for r in self.regions
            if r.data_center == target_dc and r.clone_instance
        ]
        return peers or [region_sign]

    async def _select_instance(self, inst: Instance) -> None:
        self.selected_instance = inst
        self.selected_snapshot = None

        # 自动填充同数据中心可克隆地区 & 源实例数据盘扩容大小 & GPU 卡数
        peer_regions = self._peer_regions_for(inst.region_sign)
        self.query_one("#inp-regions", Input).value = ", ".join(peer_regions)
        self.query_one("#inp-expand-gb", Input).value = str(inst.expand_data_disk_gb)
        self.query_one("#inp-gpu-num", Input).value = str(max(1, inst.req_gpu_amount))

        self._update_selected_instance_card("正在读取镜像快照信息...")
        await asyncio.gather(
            self._load_snapshot_for(inst),
            self._load_gpu_options(peer_regions),
        )

    async def _load_snapshot_for(self, inst: Instance) -> None:
        try:
            snap = await self.client.get_instance_snapshot(inst.uuid)
            # 防止快速切换时竞态覆盖
            if self.selected_instance and self.selected_instance.uuid == inst.uuid:
                self.selected_snapshot = snap
                self._update_selected_instance_card()
        except Exception as exc:
            self._update_selected_instance_card(f"快照读取失败（仍可尝试克隆）: {exc}")

    def _update_gpu_summary(self) -> None:
        selector = self.query_one("#gpu-selector", SelectionList)
        selected = [str(v) for v in selector.selected]
        summary = self.query_one("#gpu-selected-summary", Static)
        if selected:
            summary.update(f"已选目标 GPU ({len(selected)}): {', '.join(selected)}")
        else:
            summary.update("已选目标 GPU: 不限（点击下方复选框可多选具体型号）")

    async def _load_gpu_options(self, region_sign_list: list[str] | None = None) -> None:
        regions = (
            region_sign_list
            if region_sign_list is not None
            else _parse_csv(self.query_one("#inp-regions", Input).value)
        )
        selector = self.query_one("#gpu-selector", SelectionList)
        previous_selected = (
            [str(v) for v in selector.selected]
            if self._gpu_options_loaded_once
            else list(self.cfg.default_gpu_types)
        )
        try:
            options = await self.client.get_region_gpu_options(regions)
        except Exception as exc:
            self._log(f"[yellow]拉取地区可用 GPU 选项失败: {exc}[/]")
            self._update_gpu_summary()
            return

        # 若用户之前勾选的卡型暂未出现在列表中，补一条 (0/0) 以便保留勾选状态
        existing_names = {opt.gpu_name for opt in options}
        for prev in previous_selected:
            if prev and prev not in existing_names:
                options.append(GpuStockOption(prev, 0, 0))
                existing_names.add(prev)

        self.gpu_options = options
        self._gpu_options_loaded_once = True

        prev_set = set(previous_selected)
        selector.clear_options()
        selector.add_options(
            [
                Selection(opt.display_label, opt.gpu_name, opt.gpu_name in prev_set)
                for opt in options
            ]
        )
        self._update_gpu_summary()
        self._log(
            f"[green]已获取当前地区 {len(options)} 种可选 GPU 型号"
            f"（地区: {', '.join(regions) or '全部'}）。[/]"
        )

    def _update_selected_instance_card(self, extra: str = "") -> None:
        box = self.query_one("#selected-instance-box", Static)
        inst = self.selected_instance
        if inst is None:
            box.update("尚未选择源实例")
            return
        snap = self.selected_snapshot
        img_line = ""
        if extra:
            img_line = extra
        elif snap:
            img_name = snap.base_image_uuid or snap.image_type or "私有/自定义镜像"
            img_line = f"镜像: {img_name}  |  CUDA: {snap.image_cuda or '-'}  |  架构: {snap.cpu_arch or '-'}"
        idle_str = "无卡(0)" if inst.gpu_idle_num == 0 else (
            f"{inst.gpu_idle_num}张空闲" if inst.gpu_idle_num is not None else "未知"
        )
        box.update(
            f"[bold]已选源实例:[/] {inst.display_name}  [dim]({inst.uuid})[/]\n"
            f"原配置: {inst.gpu_name} × {inst.req_gpu_amount}  |  地区: {inst.region_name} ({inst.region_sign})  |  原节点余卡: {idle_str}\n"
            f"数据盘扩容: {inst.expand_data_disk_gb} GB  |  克隆策略: 系统盘 + {'数据盘' if self.query_one('#sw-copy-data', Switch).value else '仅系统盘'}\n"
            f"{img_line}"
        )

    def _read_clone_options(self) -> CloneOptions:
        if self.selected_instance is None:
            raise ValueError("请先在左侧列表选择一个要克隆的源实例。")

        gpu_types = [
            str(v) for v in self.query_one("#gpu-selector", SelectionList).selected
        ]
        regions = _parse_csv(self.query_one("#inp-regions", Input).value)

        try:
            gpu_num = int(self.query_one("#inp-gpu-num", Input).value.strip() or "1")
            if gpu_num < 1 or gpu_num > 8:
                raise ValueError
        except ValueError:
            raise ValueError("GPU 卡数必须是 1~8 之间的整数。")

        max_price_raw = self.query_one("#inp-max-price", Input).value.strip()
        max_price: float | None = None
        if max_price_raw:
            try:
                max_price = float(max_price_raw)
                if max_price <= 0:
                    raise ValueError
            except ValueError:
                raise ValueError("最高单价必须是大于 0 的数字（单位：元/卡·小时）。")

        try:
            expand_gb = int(self.query_one("#inp-expand-gb", Input).value.strip() or "0")
            if expand_gb < 0:
                raise ValueError
        except ValueError:
            raise ValueError("数据盘扩容 GB 必须是非负整数。")

        try:
            interval = float(self.query_one("#inp-interval", Input).value.strip() or "10")
        except ValueError:
            raise ValueError("轮询间隔必须是数字（秒）。")
        if interval < MIN_POLL_INTERVAL:
            interval = MIN_POLL_INTERVAL
            self.query_one("#inp-interval", Input).value = str(int(MIN_POLL_INTERVAL))

        copy_data = self.query_one("#sw-copy-data", Switch).value
        keep_addr = self.query_one("#sw-keep-addr", Switch).value
        dry_run = self.query_one("#sw-dry-run", Switch).value
        new_name = self.query_one("#inp-new-name", Input).value.strip()

        # 持久化用户常用偏好
        self.cfg.default_gpu_types = gpu_types
        self.cfg.default_gpu_count = gpu_num
        self.cfg.default_max_price = max_price
        self.cfg.default_poll_interval = interval
        self.cfg.copy_data_disk = copy_data
        self.cfg.keep_service_address = keep_addr
        self.cfg.dry_run = dry_run
        if not self.demo:
            save_config(self.cfg)

        return CloneOptions(
            source_instance=self.selected_instance,
            snapshot=self.selected_snapshot,
            region_sign_list=regions,
            gpu_types=gpu_types,
            req_gpu_amount=gpu_num,
            copy_data_disk=copy_data,
            expand_data_disk_gb=expand_gb,
            keep_service_address=keep_addr,
            max_price_per_gpu=max_price,
            poll_interval_sec=interval,
            dry_run=dry_run,
            instance_name=new_name,
        )

    async def _query_matching_machines(self, options: CloneOptions) -> list[Machine]:
        chip_corp = (
            [options.snapshot.chip_corp]
            if options.snapshot and options.snapshot.chip_corp
            else []
        )
        cpu_arch = (
            [options.snapshot.cpu_arch]
            if options.snapshot and options.snapshot.cpu_arch
            else []
        )
        raw_machines = await self.client.list_machines(
            region_sign_list=options.region_sign_list,
            gpu_type_name=options.gpu_types,
            gpu_idle_num=options.req_gpu_amount,
            chip_corp=chip_corp,
            cpu_arch=cpu_arch,
        )
        matched = filter_and_sort_machines(
            raw_machines,
            req_gpu_amount=options.req_gpu_amount,
            gpu_types=options.gpu_types,
            max_price_per_gpu=options.max_price_per_gpu,
        )
        self._render_machines_table(matched)
        return matched

    async def _execute_clone(self, options: CloneOptions, machine: Machine) -> bool:
        self._log(
            f"[bold yellow]正在发起克隆[/]: {options.source_instance.display_name} -> "
            f"{machine.gpu_name} × {options.req_gpu_amount} @ {machine.machine_alias} "
            f"(¥{machine.price_per_gpu_hour:.2f}/h, 拷贝数据盘={options.copy_data_disk})"
        )
        result = await self.client.clone_instance_payg(options, machine)
        if result.dry_run:
            self._log(f"[bold cyan]{result.message}[/]")
            payload_preview = json.dumps(result.payload, ensure_ascii=False)
            self._log(f"[dim]Dry-Run Payload: {payload_preview}[/]")
            await notify_all(
                "AutoGPU 试运行命中目标卡",
                f"{machine.gpu_name} @ {machine.machine_alias} ¥{machine.price_per_gpu_hour:.2f}/h",
                self.cfg.webhook_url,
            )
            return True

        self._log(f"[bold green]{result.message}[/]")
        await notify_all(
            "AutoGPU 克隆抢卡成功！",
            f"已将 {options.source_instance.display_name} 克隆至 {machine.gpu_name} ({machine.machine_alias})，UUID: {result.new_instance_uuid}",
            self.cfg.webhook_url,
        )

        # 轮询确认实例已落库（与 AutoDL 前端 checkExist 逻辑一致）
        if result.new_instance_uuid:
            self._log("正在等待 AutoDL 确认新实例创建完成...")
            for _ in range(30):
                try:
                    if await self.client.check_instance_exist(result.new_instance_uuid):
                        self._log("[bold green]✓ 新实例已出现在控制台！正在刷新实例列表...[/]")
                        await self._load_account_and_instances()
                        break
                except Exception:
                    pass
                await asyncio.sleep(1.0)
        return True

    def _stop_snipe_task(self, *, update_ui: bool = True) -> None:
        if self._snipe_task is not None and not self._snipe_task.done():
            self._snipe_task.cancel()
        self._snipe_task = None
        if update_ui:
            try:
                btn = self.query_one("#btn-snipe", Button)
                btn.label = "开始自动抢卡 (s)"
                btn.variant = "success"
                self._set_snipe_status("待命")
            except Exception:
                pass

    async def _snipe_loop(self, options: CloneOptions) -> None:
        self._snipe_round = 0
        mode_label = "DRY-RUN 试运行" if options.dry_run else "LIVE 真实自动克隆"
        self._log(
            f"[bold green]>>> 开始自动蹲守抢卡 ({mode_label})[/] | "
            f"源实例: {options.source_instance.display_name} | "
            f"目标GPU: {', '.join(options.gpu_types) or '不限'} | "
            f"地区: {', '.join(options.region_sign_list) or '全部'} | "
            f"卡数: {options.req_gpu_amount} | "
            f"最高单价: {f'¥{options.max_price_per_gpu:.2f}/h' if options.max_price_per_gpu else '不限'} | "
            f"拷贝数据盘: {'是' if options.copy_data_disk else '否'}"
        )
        try:
            while True:
                self._snipe_round += 1
                self._set_snipe_status(f"监控中 · 第 {self._snipe_round} 轮")
                try:
                    matched = await self._query_matching_machines(options)
                except AuthError as exc:
                    self._log(f"[bold red]认证失效，自动停止抢卡: {exc}[/]")
                    await notify_all("AutoGPU 登录失效", str(exc), self.cfg.webhook_url)
                    break
                except RateLimitOrCaptchaError as exc:
                    self._log(f"[bold red]触发限流/验证码，自动暂停抢卡: {exc}[/]")
                    await notify_all("AutoGPU 触发验证码/风控", str(exc), self.cfg.webhook_url)
                    break
                except APIError as exc:
                    self._log(f"[yellow]第 {self._snipe_round} 轮查询失败（稍后重试）: {exc}[/]")
                    matched = []

                if matched:
                    best = matched[0]
                    self._log(
                        f"[bold green]第 {self._snipe_round} 轮命中 {len(matched)} 台机器！[/] "
                        f"最优: {best.gpu_name} ({best.gpu_idle_num}/{best.gpu_all_num}) "
                        f"¥{best.price_per_gpu_hour:.2f}/h @ {best.machine_alias}"
                    )
                    try:
                        await self._execute_clone(options, best)
                        self._log("[bold green]任务已完成，自动停止监控（防止重复扣费）。[/]")
                        break
                    except (AuthError, RateLimitOrCaptchaError) as exc:
                        self._log(f"[bold red]克隆时触发风控/认证错误，自动停止: {exc}[/]")
                        await notify_all("AutoGPU 需要人工介入", str(exc), self.cfg.webhook_url)
                        break
                    except APIError as exc:
                        self._log(f"[yellow]提交克隆失败（可能已被他人抢走），继续蹲守: {exc}[/]")
                else:
                    self._log(f"第 {self._snipe_round} 轮：暂无符合条件的空闲 GPU。")

                # 加入随机抖动，降低固定周期请求特征
                jitter = random.uniform(0.85, 1.25)
                sleep_sec = max(MIN_POLL_INTERVAL, options.poll_interval_sec * jitter)
                await asyncio.sleep(sleep_sec)
        except asyncio.CancelledError:
            self._log("[yellow]已手动停止自动抢卡监控。[/]")
        finally:
            self._snipe_task = None
            try:
                btn = self.query_one("#btn-snipe", Button)
                btn.label = "开始自动抢卡 (s)"
                btn.variant = "success"
                self._set_snipe_status("待命")
            except Exception:
                pass

    # ---- 事件与快捷键处理 ----

    @on(Switch.Changed, "#sw-dry-run")
    def _on_dry_run_changed(self) -> None:
        self._refresh_mode_badge()

    @on(Switch.Changed, "#sw-copy-data")
    def _on_copy_data_changed(self) -> None:
        self._update_selected_instance_card()

    @on(SelectionList.SelectedChanged, "#gpu-selector")
    def _on_gpu_selection_changed(self) -> None:
        self._update_gpu_summary()

    @on(Input.Submitted, "#inp-regions")
    def _on_regions_submitted(self) -> None:
        self.action_refresh_gpu_options()

    @on(DataTable.RowHighlighted, "#instances-table")
    def _on_instance_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row_key = str(event.row_key.value) if event.row_key else ""
        for inst in self.instances:
            if inst.uuid == row_key:
                if self.selected_instance is None or self.selected_instance.uuid != inst.uuid:
                    self.run_worker(self._select_instance(inst), exclusive=False)
                break

    @on(DataTable.RowSelected, "#instances-table")
    def _on_instance_selected(self, event: DataTable.RowSelected) -> None:
        row_key = str(event.row_key.value) if event.row_key else ""
        for inst in self.instances:
            if inst.uuid == row_key:
                self.run_worker(self._select_instance(inst), exclusive=False)
                break

    @on(DataTable.RowHighlighted, "#machines-table")
    def _on_machine_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row_key = str(event.row_key.value) if event.row_key else ""
        for m in self.machines:
            if m.machine_id == row_key:
                self.selected_machine = m
                break

    @on(DataTable.RowSelected, "#machines-table")
    def _on_machine_selected(self, event: DataTable.RowSelected) -> None:
        row_key = str(event.row_key.value) if event.row_key else ""
        for m in self.machines:
            if m.machine_id == row_key:
                self.selected_machine = m
                break

    @on(Button.Pressed)
    def _on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "btn-refresh":
            self.action_refresh_instances()
        elif bid == "btn-gpu-refresh":
            self.action_refresh_gpu_options()
        elif bid == "btn-gpu-clear":
            self.query_one("#gpu-selector", SelectionList).deselect_all()
            self._update_gpu_summary()
        elif bid == "btn-query":
            self.action_query_machines()
        elif bid == "btn-clone-now":
            self.action_clone_selected()
        elif bid == "btn-snipe":
            self.action_toggle_snipe()
        elif bid == "btn-token":
            self.action_open_token_modal()

    def action_refresh_instances(self) -> None:
        self.run_worker(self._load_account_and_instances(), exclusive=False)

    def action_refresh_gpu_options(self) -> None:
        self.run_worker(self._load_gpu_options(), exclusive=False)

    def action_query_machines(self) -> None:
        try:
            options = self._read_clone_options()
        except ValueError as exc:
            self._log(f"[red]参数校验失败: {exc}[/]")
            return

        async def _run() -> None:
            self._log(
                f"正在查询可用 GPU（地区: {', '.join(options.region_sign_list) or '全部'}，"
                f"型号: {', '.join(options.gpu_types) or '不限'}，空闲≥{options.req_gpu_amount}卡）..."
            )
            try:
                matched = await self._query_matching_machines(options)
                self._log(f"[green]查询完成：找到 {len(matched)} 台符合条件的机器。[/]")
            except Exception as exc:
                self._log(f"[red]查询可用机器失败: {exc}[/]")

        self.run_worker(_run(), exclusive=False)

    def action_clone_selected(self) -> None:
        try:
            options = self._read_clone_options()
        except ValueError as exc:
            self._log(f"[red]参数校验失败: {exc}[/]")
            return

        machine = self.selected_machine
        if machine is None:
            self._log("[yellow]请先点击「查可用GPU (m)」并在机器列表中选中一台目标机器。[/]")
            return

        if options.dry_run:
            self.run_worker(self._run_manual_clone(options, machine), exclusive=False)
            return

        def _after_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self.run_worker(self._run_manual_clone(options, machine), exclusive=False)
            else:
                self._log("已取消本次克隆。")

        self.push_screen(ConfirmCloneModal(options, machine), _after_confirm)

    async def _run_manual_clone(self, options: CloneOptions, machine: Machine) -> None:
        try:
            await self._execute_clone(options, machine)
        except Exception as exc:
            self._log(f"[bold red]克隆失败: {exc}[/]")

    def action_toggle_snipe(self) -> None:
        if self._snipe_task is not None and not self._snipe_task.done():
            self._stop_snipe_task()
            return

        try:
            options = self._read_clone_options()
        except ValueError as exc:
            self._log(f"[red]参数校验失败: {exc}[/]")
            return

        btn = self.query_one("#btn-snipe", Button)
        btn.label = "停止抢卡 (s)"
        btn.variant = "error"
        self._snipe_task = asyncio.create_task(self._snipe_loop(options))

    def action_open_token_modal(self) -> None:
        def _after_modal(res: tuple[str, str] | None) -> None:
            if res is None:
                return
            token, webhook = res
            self.cfg.token = token
            self.cfg.webhook_url = webhook
            if not self.demo:
                save_config(self.cfg)
                self.client.set_token(token)
            self._log("[green]凭证配置已保存，正在重新连接 AutoDL...[/]")
            self.run_worker(self._load_account_and_instances(), exclusive=False)

        self.push_screen(
            TokenModal(self.cfg.token, self.cfg.webhook_url),
            _after_modal,
        )
