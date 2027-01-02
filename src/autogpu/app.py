"""AutoGPU Textual TUI（Claude Code / Codex 风格极简单栏工作流）。

流程：
  [1] 源实例 -> [2] 目标 GPU（自动锁定源实例所在区，大视窗多选）-> [3] 机台与自动抢卡监控
底部提供类 Codex/Claude Code 的 `❯` 斜杠命令栏与单键快捷键。
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from datetime import datetime
from typing import Literal

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    ContentSwitcher,
    DataTable,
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
from autogpu.config import CONFIG_FILE, LOG_FILE, UserConfig, load_config, save_config
from autogpu.models import (
    CloneOptions,
    GpuStockOption,
    Instance,
    InstanceSnapshot,
    Machine,
    Region,
)
from autogpu.notifier import notify_all

MIN_POLL_INTERVAL = 1.0
StepId = Literal["step-instances", "step-gpus", "step-monitor"]
_RICH_TAG_RE = re.compile(r"\[/?[a-zA-Z0-9_ #.-]*\]")


def _now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _append_file_log(message: str) -> None:
    """将活动日志同步写入本地日志文件，便于事后排查风控与选卡记录。"""
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        plain = _RICH_TAG_RE.sub("", message).replace("\n", " | ")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {plain}\n")
    except Exception:
        pass


class TokenModal(ModalScreen[tuple[str, str] | None]):
    """配置 AutoDL Authorization Token 与可选 Webhook 的极简弹窗。"""

    BINDINGS = [Binding("escape", "cancel", "取消")]

    def __init__(self, current_token: str = "", current_webhook: str = "") -> None:
        super().__init__()
        self._current_token = current_token
        self._current_webhook = current_webhook

    def compose(self) -> ComposeResult:
        with Container(id="token-dialog"):
            yield Static("◆ 配置 AutoDL 登录凭证", classes="modal-title")
            yield Static(
                "1. 浏览器登录 https://www.autodl.com/console/instance/list\n"
                "2. F12 -> Network 任选 api/v1 请求复制 Authorization 请求头\n"
                "   （或在 Console 执行：copy(localStorage.getItem('token'))）\n"
                f"3. 仅保存在本地 {CONFIG_FILE}（权限 0600）",
                classes="modal-help",
            )
            yield Label("Authorization Token", classes="modal-label")
            yield Input(
                value=self._current_token,
                placeholder="粘贴 AutoDL Authorization Token...",
                password=True,
                id="token-input",
            )
            yield Label("通知 Webhook URL（可选，支持飞书 / 钉钉）", classes="modal-label")
            yield Input(
                value=self._current_webhook,
                placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/...",
                id="webhook-input",
            )
            with Horizontal(classes="modal-actions"):
                yield Button("取消", id="token-cancel")
                yield Button("保存并连接", variant="primary", id="token-save")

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
    """真实下单（LIVE）前的二次确认弹窗。"""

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
            f"系统盘 + 数据盘（扩容 {self._options.expand_data_disk_gb} GB）"
            if self._options.copy_data_disk
            else "仅系统盘（不拷贝数据盘）"
        )
        with Container(id="confirm-dialog"):
            yield Static("◆ 确认提交按量付费克隆订单", classes="modal-title")
            yield Static(
                f"源实例    {src.display_name} ({src.uuid})\n"
                f"克隆内容  {disk_text}\n"
                f"目标机器  {m.machine_alias} ({m.region_name})\n"
                f"目标 GPU  {m.gpu_name} × {self._options.req_gpu_amount} 卡"
                f"（空闲 {m.gpu_idle_num}/{m.gpu_all_num}）\n"
                f"预估单价  ¥{total_price:.2f} / 小时（payg）\n\n"
                "确认后将立即提交按量付费订单并开始计费。",
                classes="modal-help",
            )
            with Horizontal(classes="modal-actions"):
                yield Button("取消", id="confirm-cancel")
                yield Button("确认克隆", variant="error", id="confirm-ok")

    def action_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#confirm-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#confirm-ok")
    def _on_ok(self) -> None:
        self.dismiss(True)


class AutoGPUApp(App[None]):
    """Claude Code / Codex 风格 AutoDL 实例克隆与抢卡 TUI。"""

    TITLE = "autodl"

    BINDINGS = [
        Binding("1", "goto_step_1", "1:源实例", show=False),
        Binding("2", "goto_step_2", "2:选GPU", show=False),
        Binding("3", "goto_step_3", "3:抢卡", show=False),
        Binding("slash", "focus_command", "/命令", show=False),
        Binding("escape", "blur_command", "返回列表", show=False),
        Binding("r", "refresh_instances", "刷新实例", show=False),
        Binding("g", "refresh_gpu_options", "刷新GPU", show=False),
        Binding("m", "query_machines", "查可用GPU", show=False),
        Binding("c", "clone_selected", "克隆选中", show=False),
        Binding("s", "toggle_snipe", "开始/停止抢卡", show=False),
        Binding("d", "toggle_dry_run", "切Dry/Live", show=False),
        Binding("k", "toggle_copy_disk", "切拷贝数据盘", show=False),
        Binding("t", "open_token_modal", "Token", show=False),
        Binding("q", "quit", "退出", show=False),
    ]

    CSS = """
    Screen {
        layout: vertical;
        background: #0d1117;
        color: #e6edf3;
    }

    /* 顶部极简状态栏（Claude Code / Codex 风格） */
    #top-bar {
        height: 3;
        padding: 0 2;
        background: #161b22;
        border-bottom: solid #30363d;
        align-vertical: middle;
    }

    #brand {
        width: auto;
        color: #d97757;
        text-style: bold;
        padding-right: 2;
    }

    #status-account {
        width: 1fr;
        color: #8b949e;
    }

    #status-mode {
        width: auto;
        padding: 0 2;
        text-style: bold;
    }

    .mode-dry {
        color: #e3b341;
        background: #2d2410;
    }

    .mode-live {
        color: #ff7b72;
        background: #3b1718;
    }

    #status-snipe {
        width: auto;
        padding-left: 2;
        color: #58a6ff;
    }

    /* 步骤导航条 */
    #step-nav {
        height: 3;
        padding: 0 2;
        background: #0d1117;
        border-bottom: solid #21262d;
        align-vertical: middle;
    }

    .step-tab {
        width: auto;
        min-width: 14;
        height: 1;
        margin-right: 2;
        padding: 0 1;
        border: none;
        background: transparent;
        color: #8b949e;
    }

    .step-tab:hover {
        color: #e6edf3;
        background: #161b22;
    }

    .step-tab-active {
        color: #0d1117;
        background: #d97757;
        text-style: bold;
    }

    #context-pill {
        width: 1fr;
        content-align-horizontal: right;
        color: #8b949e;
    }

    /* 主单栏工作区 */
    #stage {
        height: 1fr;
        padding: 1 2 0 2;
    }

    .pane {
        height: 1fr;
    }

    .pane-header {
        height: 2;
        align-vertical: middle;
        margin-bottom: 1;
    }

    .pane-title {
        width: 1fr;
        color: #e6edf3;
        text-style: bold;
    }

    .pane-sub {
        width: auto;
        color: #8b949e;
    }

    /* Step 1: 源实例表（全宽大视窗） */
    #instances-table {
        height: 1fr;
        background: #0d1117;
        border: solid #21262d;
    }

    #instance-detail-strip {
        height: 3;
        margin-top: 1;
        padding: 0 1;
        background: #161b22;
        border-left: thick #d97757;
        content-align-vertical: middle;
        color: #c9d1d9;
    }

    /* Step 2: 大视窗 GPU 多选列表 + 紧凑配置条 */
    #gpu-summary-bar {
        height: 2;
        align-vertical: middle;
        margin-bottom: 1;
    }

    #gpu-selected-summary {
        width: 1fr;
        color: #58a6ff;
        text-style: bold;
    }

    #gpu-region-badge {
        width: auto;
        padding: 0 1;
        background: #161b22;
        color: #7ee787;
    }

    #gpu-selector {
        height: 1fr;
        min-height: 10;
        background: #161b22;
        border: solid #30363d;
        padding: 0 1;
    }

    #inline-settings {
        height: auto;
        margin-top: 1;
        padding: 1 1 0 1;
        background: #161b22;
        border-top: solid #30363d;
    }

    .settings-row {
        height: 3;
        align-vertical: middle;
    }

    .cfg-label {
        width: auto;
        padding: 0 1;
        color: #8b949e;
        content-align-vertical: middle;
    }

    .cfg-input-xs {
        width: 9;
    }

    .cfg-input-sm {
        width: 12;
    }

    .cfg-input-md {
        width: 1fr;
    }

    /* Step 3: 可用机器 + 流式日志 */
    #machines-table {
        height: 1fr;
        min-height: 8;
        background: #0d1117;
        border: solid #21262d;
    }

    #monitor-actions {
        height: 3;
        margin: 1 0;
        align-vertical: middle;
    }

    .inline-btn {
        height: 3;
        margin-right: 1;
        min-width: 12;
    }

    #log-header {
        height: 1;
        color: #8b949e;
        margin-top: 1;
    }

    #log-box {
        height: 11;
        background: #0a0d12;
        border-top: solid #21262d;
        padding: 0 1;
    }

    /* 底部 Claude Code / Codex 风格命令输入栏 */
    #prompt-wrap {
        height: 3;
        padding: 0 2;
        background: #161b22;
        border-top: solid #30363d;
        align-vertical: middle;
    }

    #prompt-glyph {
        width: 3;
        color: #d97757;
        text-style: bold;
        content-align-vertical: middle;
    }

    #cmd-input {
        width: 1fr;
        border: none;
        background: #161b22;
        color: #e6edf3;
    }

    #cmd-input:focus {
        border: none;
    }

    #hint-bar {
        height: 1;
        padding: 0 2;
        background: #0d1117;
        color: #6e7681;
    }

    /* 弹窗样式 */
    TokenModal, ConfirmCloneModal {
        align: center middle;
        background: rgba(0, 0, 0, 0.7);
    }

    #token-dialog, #confirm-dialog {
        width: 76;
        height: auto;
        padding: 1 2;
        border: solid #d97757;
        background: #161b22;
    }

    .modal-title {
        text-style: bold;
        color: #d97757;
        margin-bottom: 1;
    }

    .modal-label {
        color: #c9d1d9;
        margin-top: 1;
    }

    .modal-help {
        color: #8b949e;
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

        self.active_step: StepId = "step-instances"
        self.regions: list[Region] = []
        self.locked_regions: list[str] = []
        self.gpu_options: list[GpuStockOption] = []
        self.instances: list[Instance] = []
        self.machines: list[Machine] = []
        self.selected_instance: Instance | None = None
        self._source_selection_required = False
        self.selected_snapshot: InstanceSnapshot | None = None
        self.selected_machine: Machine | None = None
        self.user_name: str = "未登录"
        self.balance: float | None = None

        self._snipe_task: asyncio.Task[None] | None = None
        self._live_pending = False
        self._snipe_round: int = 0
        self._gpu_options_loaded_once: bool = False

    def compose(self) -> ComposeResult:
        # 1. 顶部极简状态条
        with Horizontal(id="top-bar"):
            yield Static("◆ autodl", id="brand")
            yield Static("账号: 加载中...", id="status-account")
            yield Static("● DRY-RUN", id="status-mode", classes="mode-dry")
            yield Static("待命", id="status-snipe")

        # 2. 步骤导航条
        with Horizontal(id="step-nav"):
            yield Button("1. 源实例", id="tab-1", classes="step-tab step-tab-active")
            yield Button("2. 目标 GPU", id="tab-2", classes="step-tab")
            yield Button("3. 抢卡监控", id="tab-3", classes="step-tab")
            yield Static("未选择源实例", id="context-pill")

        # 3. 单栏聚焦主视窗（每次专注当前步骤，空间充分）
        with ContentSwitcher(initial="step-instances", id="stage"):
            # ---- Step 1: 源实例 ----
            with Vertical(id="step-instances", classes="pane"):
                with Horizontal(classes="pane-header"):
                    yield Static("选择要克隆的源实例（↑↓ 移动，Enter 进入选 GPU）", classes="pane-title")
                    yield Button("刷新 (r)", id="btn-refresh", classes="inline-btn")
                    yield Button("下一步: 选GPU →", id="btn-next-gpus", variant="primary", classes="inline-btn")
                yield DataTable(id="instances-table", cursor_type="row")
                yield Static("请从上方选择一台容器实例...", id="instance-detail-strip")

            # ---- Step 2: 大视窗 GPU 选择 + 克隆参数 ----
            with Vertical(id="step-gpus", classes="pane"):
                with Horizontal(id="gpu-summary-bar"):
                    yield Static("已选目标 GPU: 不限（空格/点击多选）", id="gpu-selected-summary")
                    yield Static("所在区: --", id="gpu-region-badge")
                yield SelectionList[str](id="gpu-selector")
                with Vertical(id="inline-settings"):
                    with Horizontal(classes="settings-row"):
                        yield Switch(value=self.cfg.copy_data_disk, id="sw-copy-data")
                        yield Label("拷贝数据盘(系统盘必选)", classes="cfg-label")
                        yield Switch(value=self.cfg.dry_run, id="sw-dry-run")
                        yield Label("试运行(Dry-Run)", classes="cfg-label")
                        yield Switch(value=self.cfg.keep_service_address, id="sw-keep-addr")
                        yield Label("保留服务地址", classes="cfg-label")
                    with Horizontal(classes="settings-row"):
                        yield Label("卡数", classes="cfg-label")
                        yield Input(
                            value=str(self.cfg.default_gpu_count),
                            id="inp-gpu-num",
                            classes="cfg-input-xs",
                        )
                        yield Label("最高¥/h", classes="cfg-label")
                        yield Input(
                            value="" if self.cfg.default_max_price is None else str(self.cfg.default_max_price),
                            placeholder="不限",
                            id="inp-max-price",
                            classes="cfg-input-sm",
                        )
                        yield Label("扩容盘GB", classes="cfg-label")
                        yield Input(value="0", id="inp-expand-gb", classes="cfg-input-xs")
                        yield Label("间隔(秒)", classes="cfg-label")
                        yield Input(
                            value=str(int(self.cfg.default_poll_interval)),
                            id="inp-interval",
                            classes="cfg-input-xs",
                        )
                        yield Label("备注名", classes="cfg-label")
                        yield Input(value="", placeholder="可选", id="inp-new-name", classes="cfg-input-md")
                    with Horizontal(classes="settings-row"):
                        yield Button("刷新GPU列表 (g)", id="btn-gpu-refresh", classes="inline-btn")
                        yield Button("清空已选", id="btn-gpu-clear", classes="inline-btn")
                        yield Button("查可用机台 (m)", id="btn-query-from-2", variant="primary", classes="inline-btn")
                        yield Button("直接开始抢卡 (s)", id="btn-snipe-from-2", variant="success", classes="inline-btn")

            # ---- Step 3: 实时机台与流式日志 ----
            with Vertical(id="step-monitor", classes="pane"):
                with Horizontal(id="monitor-actions"):
                    yield Button("查可用GPU (m)", id="btn-query", variant="primary", classes="inline-btn")
                    yield Button("立即克隆选中 (c)", id="btn-clone-now", variant="warning", classes="inline-btn")
                    yield Button("开始自动抢卡 (s)", id="btn-snipe", variant="success", classes="inline-btn")
                    yield Button("← 修改GPU", id="btn-back-gpus", classes="inline-btn")
                    yield Button("Token (t)", id="btn-token", classes="inline-btn")
                yield DataTable(id="machines-table", cursor_type="row")
                yield Static("▸ 实时活动流", id="log-header")
                yield RichLog(id="log-box", highlight=True, markup=True)

        # 4. 底部 Claude Code / Codex 风格命令输入栏
        with Horizontal(id="prompt-wrap"):
            yield Static("❯", id="prompt-glyph")
            yield Input(
                placeholder="输入斜杠命令（/help /snipe /live /dry /price 2.5 /num 1 /token）或直接按快捷键",
                id="cmd-input",
            )

        yield Static(
            "1-3 切步骤 │ ↑↓ 移动 │ Space 勾选GPU │ Enter 下一步 │ m 查机台 │ s 抢卡 │ c 克隆 │ d 切Dry/Live │ / 命令 │ t Token │ q 退出",
            id="hint-bar",
        )

    def on_mount(self) -> None:
        inst_table = self.query_one("#instances-table", DataTable)
        inst_table.add_columns("实例名", "状态", "原GPU配置", "所在地区", "原节点余卡", "数据盘扩容", "UUID")

        mach_table = self.query_one("#machines-table", DataTable)
        mach_table.add_columns(
            "GPU型号", "空闲/总", "单价(¥/h)", "地区", "免费/+可扩", "CUDA", "CPU/内存", "机器节点"
        )

        # 同步响应开关变更，避免等待 Switch.Changed 消息期间仍按旧模式下单。
        self.watch(self.query_one("#sw-dry-run", Switch), "value", self._on_dry_run_changed)
        if self.demo:
            self._log("[cyan]●[/] 离线演示模式已就绪（--demo），不会触碰真实账号。")
        elif not self.cfg.token:
            self._log("[yellow]⚠[/] 尚未配置 AutoDL Token，请按 [bold]t[/] 或输入 [bold]/token[/]。")

        self.query_one("#instances-table", DataTable).focus()
        self.run_worker(self._initial_load(), exclusive=False)

    async def on_unmount(self) -> None:
        self._stop_snipe_task(update_ui=False)
        await self.client.close()

    # ---- 步骤切换与状态刷新 ----

    def _switch_step(self, step: StepId) -> None:
        self.active_step = step
        self.query_one("#stage", ContentSwitcher).current = step

        tab_map: dict[StepId, str] = {
            "step-instances": "tab-1",
            "step-gpus": "tab-2",
            "step-monitor": "tab-3",
        }
        for s_id, t_id in tab_map.items():
            btn = self.query_one(f"#{t_id}", Button)
            btn.set_class(s_id == step, "step-tab-active")

        if step == "step-instances":
            self.query_one("#instances-table", DataTable).focus()
        elif step == "step-gpus":
            self.query_one("#gpu-selector", SelectionList).focus()
        elif step == "step-monitor":
            self.query_one("#machines-table", DataTable).focus()

    def _log(self, message: str) -> None:
        if not self.demo:
            _append_file_log(message)
        try:
            log = self.query_one("#log-box", RichLog)
            log.write(f"[dim]{_now_str()}[/] {message}")
        except Exception:
            pass

    def _on_dry_run_changed(self, dry_run: bool) -> None:
        if self._snipe_task is not None or self._live_pending:
            self._stop_snipe_task()
        self.cfg.dry_run = dry_run
        badge = self.query_one("#status-mode", Static)
        badge.remove_class("mode-dry", "mode-live")
        if dry_run:
            badge.update("● DRY-RUN 试运行")
            badge.add_class("mode-dry")
        else:
            badge.update("● LIVE 真实下单")
            badge.add_class("mode-live")

    def _refresh_account_bar(self) -> None:
        bal_text = f"¥{self.balance:.2f}" if self.balance is not None else "--"
        mode_tag = " [DEMO]" if self.demo else ""
        self.query_one("#status-account", Static).update(
            f"{self.user_name}{mode_tag}  │  余额 {bal_text}"
        )

    def _refresh_context_pill(self) -> None:
        inst = self.selected_instance
        pill = self.query_one("#context-pill", Static)
        if inst is None:
            pill.update("未选择源实例")
            return
        copy_txt = "系统盘+数据盘" if self.query_one("#sw-copy-data", Switch).value else "仅系统盘"
        selected_gpus = [str(v) for v in self.query_one("#gpu-selector", SelectionList).selected]
        gpu_txt = ", ".join(selected_gpus) if selected_gpus else "不限GPU"
        pill.update(f"{inst.display_name} · {inst.region_name} · {copy_txt} · {gpu_txt}")

    def _set_snipe_status(self, text: str) -> None:
        try:
            self.query_one("#status-snipe", Static).update(text)
        except Exception:
            pass

    # ---- 数据加载 ----

    async def _initial_load(self) -> None:
        try:
            self.regions = await self.client.get_regions()
        except Exception as exc:
            self._log(f"[yellow]⚠[/] 拉取可用区元数据失败: {exc}")

        if not self.demo and not self.cfg.token:
            self.action_open_token_modal()
            return

        await self._load_account_and_instances()

    async def _load_account_and_instances(self) -> None:
        self._log("▸ 正在拉取账号余额与容器实例列表...")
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
            previous = self.selected_instance
            source = None
            if previous is not None:
                source = next((i for i in instances if i.uuid == previous.uuid), None)
            elif instances and not self._source_selection_required:
                source = instances[0]

            # 清空后插入首行会触发高亮事件，不能让它替用户切换克隆源。
            table = self.query_one("#instances-table", DataTable)
            with table.prevent(DataTable.RowHighlighted):
                self._render_instances_table(table)
                if source is not None:
                    table.move_cursor(row=table.get_row_index(source.uuid))
            self._log(f"[green]✓[/] 已加载 {len(instances)} 个实例，账户余额 ¥{balance:.2f}。")
            if source is not None:
                await self._select_instance(source)
            elif previous is not None:
                await self._select_instance(None)
                warning = "刷新后找不到之前选中的源实例，请在第 1 步重新选择并按回车。"
                self._log(f"[bold yellow]⚠ {warning}[/]")
                self.notify(warning, severity="warning")
        except AuthError as exc:
            self._log(f"[bold red]✗[/] {exc}")
            self.user_name = "Token无效/过期"
            self._refresh_account_bar()
        except Exception as exc:
            self._log(f"[red]✗[/] 加载实例列表失败: {exc}")

    def _render_instances_table(self, table: DataTable) -> None:
        table.clear()
        for inst in self.instances:
            idle_str = "-" if inst.gpu_idle_num is None else (
                "无卡 (0)" if inst.gpu_idle_num == 0 else f"{inst.gpu_idle_num} 卡空闲"
            )
            disk_str = f"+{inst.expand_data_disk_gb} GB" if inst.expand_data_disk_gb > 0 else "默认"
            table.add_row(
                inst.display_name,
                inst.status_label,
                f"{inst.gpu_name} × {inst.req_gpu_amount}",
                f"{inst.region_name}",
                idle_str,
                disk_str,
                inst.uuid,
                key=inst.uuid,
            )

    def _render_machines_table(self, machines: list[Machine]) -> None:
        self.machines = machines
        self.selected_machine = machines[0] if machines else None
        table = self.query_one("#machines-table", DataTable)
        table.clear()
        for m in machines:
            if m.free_data_disk_gb and m.available_data_disk_gb:
                disk_col = f"{m.free_data_disk_gb}G/+{m.available_data_disk_gb}G"
            elif m.available_data_disk_gb:
                disk_col = f"+{m.available_data_disk_gb}G"
            else:
                disk_col = "-"
            table.add_row(
                m.gpu_name,
                f"{m.gpu_idle_num}/{m.gpu_all_num}",
                f"¥{m.price_per_gpu_hour:.2f}",
                f"{m.region_name} ({m.region_sign})",
                disk_col,
                m.highest_cuda_version or "-",
                f"{m.cpu_per_gpu}C/{m.memory_per_gpu_gb}G" if m.cpu_per_gpu else "-",
                m.machine_alias,
                key=m.machine_id,
            )

    def _peer_regions_for(self, region_sign: str) -> list[str]:
        """自动定位源实例当前所在数据中心（AutoDL 克隆默认限定在当前区/同数据中心）。"""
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

    async def _select_instance(self, inst: Instance | None) -> None:
        if self.selected_instance and (inst is None or inst.uuid != self.selected_instance.uuid):
            if self._snipe_task is not None and self._snipe_task is not asyncio.current_task():
                self._stop_snipe_task()
            self._render_machines_table([])
        self.selected_instance = inst
        self.selected_snapshot = None
        self._source_selection_required = inst is None
        if inst is None:
            self.locked_regions = []
            self.query_one("#gpu-region-badge", Static).update("当前区：未选择")
            self._update_instance_strip()
            self._refresh_context_pill()
            return

        self.locked_regions = self._peer_regions_for(inst.region_sign)

        self.query_one("#inp-expand-gb", Input).value = str(inst.expand_data_disk_gb)
        self.query_one("#inp-gpu-num", Input).value = str(max(1, inst.req_gpu_amount))
        self.query_one("#gpu-region-badge", Static).update(
            f"当前区(自动锁定): {inst.region_name}"
        )

        self._update_instance_strip("正在读取镜像快照...")
        self._refresh_context_pill()
        await asyncio.gather(
            self._load_snapshot_for(inst),
            self._load_gpu_options(self.locked_regions),
        )

    async def _load_snapshot_for(self, inst: Instance) -> None:
        try:
            snap = await self.client.get_instance_snapshot(inst.uuid)
            if self.selected_instance and self.selected_instance.uuid == inst.uuid:
                self.selected_snapshot = snap
                self._update_instance_strip()
        except Exception as exc:
            self._update_instance_strip(f"快照读取失败（仍可克隆）: {exc}")

    def _update_instance_strip(self, extra: str = "") -> None:
        strip = self.query_one("#instance-detail-strip", Static)
        inst = self.selected_instance
        if inst is None:
            strip.update("请从上方选择一台容器实例...")
            return
        if extra:
            meta = extra
        elif self.selected_snapshot:
            img = self.selected_snapshot.base_image_uuid or self.selected_snapshot.image_type or "私有镜像"
            meta = f"镜像 {img}  │  CUDA {self.selected_snapshot.image_cuda or '-'}"
        else:
            meta = ""
        strip.update(
            f"[bold]{inst.display_name}[/]  │  {inst.region_name}  │  "
            f"原配置 {inst.gpu_name}×{inst.req_gpu_amount}  │  数据盘扩容 {inst.expand_data_disk_gb}GB"
            + (f"  │  {meta}" if meta else "")
        )

    def _update_gpu_summary(self) -> None:
        selector = self.query_one("#gpu-selector", SelectionList)
        selected = [str(v) for v in selector.selected]
        summary = self.query_one("#gpu-selected-summary", Static)
        if selected:
            summary.update(f"已选目标 GPU ({len(selected)}): {', '.join(selected)}")
        else:
            summary.update("已选目标 GPU: 不限（按 Space / 点击复选框勾选具体型号）")
        self._refresh_context_pill()

    async def _load_gpu_options(self, region_sign_list: list[str] | None = None) -> None:
        regions = region_sign_list if region_sign_list is not None else self.locked_regions
        selector = self.query_one("#gpu-selector", SelectionList)
        previous_selected = (
            [str(v) for v in selector.selected]
            if self._gpu_options_loaded_once
            else list(self.cfg.default_gpu_types)
        )
        try:
            options = await self.client.get_region_gpu_options(regions)
        except Exception as exc:
            self._log(f"[yellow]⚠[/] 拉取当前区可选 GPU 失败: {exc}")
            self._update_gpu_summary()
            return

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
        region_label = (
            self.selected_instance.region_name
            if self.selected_instance
            else (", ".join(regions) or "当前区")
        )
        self._log(f"[green]✓[/] 已获取 {region_label} 共 {len(options)} 种可选 GPU 型号。")

    # ---- 读取配置与执行查卡/克隆 ----

    def _read_clone_options(self) -> CloneOptions:
        if self.selected_instance is None:
            raise ValueError("请先在 [1. 源实例] 选择要克隆的容器实例。")

        gpu_types = [
            str(v) for v in self.query_one("#gpu-selector", SelectionList).selected
        ]
        regions = list(self.locked_regions) or (
            [self.selected_instance.region_sign] if self.selected_instance.region_sign else []
        )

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
                raise ValueError("最高单价必须是大于 0 的数字（¥/卡·小时）。")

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
            self.query_one("#inp-interval", Input).value = f"{MIN_POLL_INTERVAL:g}"

        copy_data = self.query_one("#sw-copy-data", Switch).value
        keep_addr = self.query_one("#sw-keep-addr", Switch).value
        dry_run = self.query_one("#sw-dry-run", Switch).value
        new_name = self.query_one("#inp-new-name", Input).value.strip()

        self.cfg.default_gpu_types = gpu_types
        self.cfg.default_gpu_count = gpu_num
        self.cfg.default_max_price = max_price
        self.cfg.default_poll_interval = interval
        self.cfg.copy_data_disk = copy_data
        self.cfg.keep_service_address = keep_addr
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

    async def _query_matching_machines(
        self, options: CloneOptions
    ) -> tuple[list[Machine], int, int]:
        """返回 (符合条件的机器列表, 服务端原始返回数, 因可扩容磁盘不足被过滤掉的数量)。"""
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
        min_expand_gb = options.expand_data_disk_gb if options.copy_data_disk else 0
        min_total_gb = (
            options.source_instance.data_disk_used_gb if options.copy_data_disk else 0
        )

        # 先算不限制磁盘的候选数，用于统计被磁盘条件过滤的数量
        pre_disk = filter_and_sort_machines(
            raw_machines,
            req_gpu_amount=options.req_gpu_amount,
            gpu_types=options.gpu_types,
            max_price_per_gpu=options.max_price_per_gpu,
        )
        matched = filter_and_sort_machines(
            raw_machines,
            req_gpu_amount=options.req_gpu_amount,
            gpu_types=options.gpu_types,
            max_price_per_gpu=options.max_price_per_gpu,
            min_expand_data_disk_gb=min_expand_gb,
            min_total_data_disk_gb=min_total_gb,
        )
        disk_filtered = max(0, len(pre_disk) - len(matched))
        if self.selected_instance and self.selected_instance.uuid == options.source_instance.uuid:
            self._render_machines_table(matched)
        return matched, len(raw_machines), disk_filtered

    async def _execute_clone(self, options: CloneOptions, machine: Machine) -> bool:
        if not self.selected_instance or self.selected_instance.uuid != options.source_instance.uuid:
            self._log("[yellow]源实例已改变，已取消本次克隆。[/]")
            return False
        if options.dry_run != self.query_one("#sw-dry-run", Switch).value:
            self._log("[yellow]模式已改变，已取消本次克隆。[/]")
            return False
        if self._live_pending or (
            self._snipe_task is not None and self._snipe_task is not asyncio.current_task()
        ):
            self._log("[yellow]已有抢卡或下单任务，已跳过本次克隆。[/]")
            return False
        self._log(
            f"[bold yellow]▸ 发起克隆[/] {options.source_instance.display_name} → "
            f"{machine.gpu_name}×{options.req_gpu_amount} @ {machine.machine_alias} "
            f"(¥{machine.price_per_gpu_hour:.2f}/h, 拷贝数据盘={options.copy_data_disk})"
        )
        # 一旦开始提交，响应丢失也不能推断订单未创建。手动和自动克隆共用此边界。
        self._live_pending = not options.dry_run
        if self._live_pending:
            self._set_snipe_status("LIVE 订单待确认")
        try:
            result = await self.client.clone_instance_payg(options, machine)
        except (AuthError, RateLimitOrCaptchaError) as exc:
            self._log(f"[bold red]⚠ 克隆触发风控/认证错误，已停止:[/] {exc}")
            await notify_all("AutoGPU 需要人工介入", str(exc), self.cfg.webhook_url)
            return False
        except Exception as exc:
            if options.dry_run:
                self._log(f"[red]试运行失败：{exc}[/]")
                return False
            warning = "未确认下单成功，不会自动重试。请先到 AutoDL 控制台核对实例和订单。"
            self._log(f"[bold red]⚠ {warning}[/] {exc}")
            self.notify(warning, severity="error", timeout=15)
            await notify_all("AutoGPU 克隆订单待核对", warning, self.cfg.webhook_url)
            return False
        finally:
            if self._live_pending:
                self._live_pending = False
                self._set_snipe_status("待命")
        if result.dry_run:
            self._log(f"[bold cyan]✓[/] {result.message}")
            payload_preview = json.dumps(result.payload, ensure_ascii=False)
            self._log(f"[dim]  payload: {payload_preview}[/]")
            await notify_all(
                "AutoGPU 试运行命中目标卡",
                f"{machine.gpu_name} @ {machine.machine_alias} ¥{machine.price_per_gpu_hour:.2f}/h",
                self.cfg.webhook_url,
            )
            return True

        self._log(f"[bold green]✓[/] {result.message}")
        await notify_all(
            "AutoGPU 克隆抢卡成功！",
            f"已将 {options.source_instance.display_name} 克隆至 {machine.gpu_name} ({machine.machine_alias})",
            self.cfg.webhook_url,
        )

        if result.new_instance_uuid:
            self._log("▸ 等待 AutoDL 确认新实例落库...")
            for _ in range(30):
                try:
                    if await self.client.check_instance_exist(result.new_instance_uuid):
                        self._log("[bold green]✓[/] 新实例已就绪！正在刷新实例列表...")
                        await self._load_account_and_instances()
                        break
                except Exception:
                    pass
                await asyncio.sleep(1.0)
        return True

    def _stop_snipe_task(self, *, update_ui: bool = True) -> None:
        if self._live_pending:
            self._log("[bold yellow]⚠ 已发出的 LIVE 请求无法撤回，请到 AutoDL 控制台核对订单。[/]")
            if update_ui:
                # 保留正在等待的响应，提交结束后任务必定退出。
                return
        if self._snipe_task is not None and not self._snipe_task.done():
            self._snipe_task.cancel()
            self._log("[yellow]● 已停止自动抢卡。[/]")
        self._snipe_task = None
        if update_ui:
            self._reset_snipe_ui()

    def _reset_snipe_ui(self) -> None:
        btn = self.query_one("#btn-snipe", Button)
        btn.label = "开始自动抢卡 (s)"
        btn.variant = "success"
        self._set_snipe_status("待命")

    async def _snipe_loop(self, options: CloneOptions) -> None:
        self._snipe_round = 0
        mode_label = "DRY-RUN" if options.dry_run else "LIVE"
        self._log(
            f"[bold green]● 启动自动抢卡 ({mode_label})[/]  "
            f"源: {options.source_instance.display_name} ({options.source_instance.region_name}) │ "
            f"GPU: {', '.join(options.gpu_types) or '不限'} × {options.req_gpu_amount} │ "
            f"最高价: {f'¥{options.max_price_per_gpu:.2f}/h' if options.max_price_per_gpu else '不限'} │ "
            f"拷贝数据盘: {'是' if options.copy_data_disk else '否'}"
            + (
                f" (需可扩容≥{options.expand_data_disk_gb}GB)"
                if options.copy_data_disk and options.expand_data_disk_gb > 0
                else ""
            )
            + f" │ 间隔: {options.poll_interval_sec:g}s"
        )
        try:
            while True:
                self._snipe_round += 1
                self._set_snipe_status(f"抢卡中 #{self._snipe_round}")
                raw_cnt = 0
                disk_filtered = 0
                try:
                    matched, raw_cnt, disk_filtered = await self._query_matching_machines(
                        options
                    )
                except AuthError as exc:
                    self._log(f"[bold red]✗ 登录失效，自动停止:[/] {exc}")
                    await notify_all("AutoGPU 登录失效", str(exc), self.cfg.webhook_url)
                    break
                except RateLimitOrCaptchaError as exc:
                    self._log(f"[bold red]⚠ 触发限流/验证码，自动暂停:[/] {exc}")
                    await notify_all("AutoGPU 触发风控/验证", str(exc), self.cfg.webhook_url)
                    break
                except APIError as exc:
                    self._log(f"[yellow]⚠[/] 第 {self._snipe_round} 轮查询失败（稍后重试）: {exc}")
                    matched = []

                # 查询返回前可能已停止并重启，即使新旧任务都是 LIVE 也不能继续。
                if self._snipe_task is not asyncio.current_task():
                    break
                if matched:
                    best = matched[0]
                    self._log(
                        f"[bold green]✓ 第 {self._snipe_round} 轮命中 {len(matched)} 台[/] → "
                        f"{best.gpu_name} ({best.gpu_idle_num}/{best.gpu_all_num}) "
                        f"可扩+{best.available_data_disk_gb}G "
                        f"¥{best.price_per_gpu_hour:.2f}/h @ {best.machine_alias}"
                    )
                    if await self._execute_clone(options, best):
                        self._log("[bold green]● 任务完成，已自动停止监控（防止重复扣费）。[/]")
                    break
                else:
                    extra_reason = (
                        f"（其中 {disk_filtered} 台可扩容盘不足 <{options.expand_data_disk_gb}GB 已跳过）"
                        if disk_filtered > 0
                        else (f"（服务端返回 {raw_cnt} 台）" if raw_cnt > 0 else "")
                    )
                    self._log(
                        f"[dim]· 第 {self._snipe_round} 轮：暂无符合条件的空闲 GPU{extra_reason}[/]"
                    )

                jitter = random.uniform(0.85, 1.25)
                sleep_sec = max(MIN_POLL_INTERVAL, options.poll_interval_sec * jitter)
                await asyncio.sleep(sleep_sec)
        finally:
            if self._snipe_task is asyncio.current_task():
                self._snipe_task = None
                self._reset_snipe_ui()

    # ---- 斜杠命令解析（Claude Code / Codex 风格） ----

    async def _handle_slash_command(self, raw: str) -> None:
        text = raw.strip()
        if not text:
            return
        parts = text.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in ("/help", "/h", "help"):
            self._switch_step("step-monitor")
            self._log(
                "[bold cyan]可用命令：[/]\n"
                "  /1  /2  /3          切换步骤（源实例 / 目标GPU / 抢卡监控）\n"
                "  /live  /dry         切换模式并停止当前抢卡，已发订单无法撤回\n"
                "  /disk on|off        开关同时拷贝数据盘\n"
                "  /price <元|none>    设置最高单价，如 /price 2.5 或 /price none\n"
                "  /num <1-8>          设置 GPU 卡数\n"
                "  /interval <秒>      设置轮询间隔（最低 1 秒）\n"
                "  /name <备注>        设置新实例名称\n"
                "  /query              立即查询当前可用 GPU 机台\n"
                "  /snipe  /stop       开始 / 停止自动抢卡\n"
                "  /refresh            刷新实例与当前区 GPU 选项\n"
                "  /token              配置 AutoDL Token 与 Webhook\n"
                "  /quit               退出程序"
            )
        elif cmd == "/1":
            self._switch_step("step-instances")
        elif cmd == "/2":
            self._switch_step("step-gpus")
        elif cmd == "/3":
            self._switch_step("step-monitor")
        elif cmd == "/live":
            self.query_one("#sw-dry-run", Switch).value = False
            self._log("[bold red]● 已切换为 LIVE 真实下单模式（请确认目标 GPU 与最高单价）。[/]")
        elif cmd == "/dry":
            self.query_one("#sw-dry-run", Switch).value = True
            self._log("[yellow]● 已切换为 DRY-RUN 试运行模式。[/]")
        elif cmd == "/disk":
            val = args[0].lower() if args else "toggle"
            sw = self.query_one("#sw-copy-data", Switch)
            if val in ("on", "true", "1"):
                sw.value = True
            elif val in ("off", "false", "0"):
                sw.value = False
            else:
                sw.value = not sw.value
            self._refresh_context_pill()
            self._log(f"● 同时拷贝数据盘已设为: {'开启' if sw.value else '关闭'}")
        elif cmd == "/price":
            inp = self.query_one("#inp-max-price", Input)
            if not args or args[0].lower() in ("none", "clear", "0", "不限"):
                inp.value = ""
                self._log("● 最高单价已设为：不限")
            else:
                inp.value = args[0]
                self._log(f"● 最高单价已设为：¥{args[0]}/h")
        elif cmd == "/num" and args:
            self.query_one("#inp-gpu-num", Input).value = args[0]
            self._log(f"● 目标 GPU 卡数已设为：{args[0]}")
        elif cmd == "/interval" and args:
            self.query_one("#inp-interval", Input).value = args[0]
            self._log(f"● 轮询间隔已设为：{args[0]} 秒")
        elif cmd == "/name":
            name = " ".join(args)
            self.query_one("#inp-new-name", Input).value = name
            self._log(f"● 新实例名称已设为：{name or '(默认)'}")
        elif cmd == "/query":
            self.action_query_machines()
        elif cmd == "/snipe":
            if self._snipe_task is None or self._snipe_task.done():
                self.action_toggle_snipe()
        elif cmd == "/stop":
            self._stop_snipe_task()
        elif cmd == "/refresh":
            self.action_refresh_instances()
        elif cmd == "/token":
            self.action_open_token_modal()
        elif cmd in ("/quit", "/q", "exit"):
            self.exit()
        else:
            self._switch_step("step-monitor")
            self._log(f"[yellow]⚠ 未知命令: {text}（输入 /help 查看全部命令）[/]")

    # ---- 事件与快捷键 ----

    @on(Switch.Changed, "#sw-copy-data")
    def _on_copy_data_changed(self) -> None:
        self._refresh_context_pill()

    @on(SelectionList.SelectedChanged, "#gpu-selector")
    def _on_gpu_selection_changed(self) -> None:
        self._update_gpu_summary()

    @on(Input.Submitted, "#cmd-input")
    async def _on_cmd_submitted(self, event: Input.Submitted) -> None:
        val = event.value
        event.input.value = ""
        await self._handle_slash_command(val)
        # 提交后焦点回到当前主视窗，方便继续按单键操作
        self._switch_step(self.active_step)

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
                self._switch_step("step-gpus")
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
        if bid == "tab-1":
            self._switch_step("step-instances")
        elif bid in ("tab-2", "btn-next-gpus", "btn-back-gpus"):
            self._switch_step("step-gpus")
        elif bid == "tab-3":
            self._switch_step("step-monitor")
        elif bid == "btn-refresh":
            self.action_refresh_instances()
        elif bid == "btn-gpu-refresh":
            self.action_refresh_gpu_options()
        elif bid == "btn-gpu-clear":
            self.query_one("#gpu-selector", SelectionList).deselect_all()
            self._update_gpu_summary()
        elif bid in ("btn-query", "btn-query-from-2"):
            self.action_query_machines()
        elif bid == "btn-clone-now":
            self.action_clone_selected()
        elif bid in ("btn-snipe", "btn-snipe-from-2"):
            self.action_toggle_snipe()
        elif bid == "btn-token":
            self.action_open_token_modal()

    def action_goto_step_1(self) -> None:
        self._switch_step("step-instances")

    def action_goto_step_2(self) -> None:
        self._switch_step("step-gpus")

    def action_goto_step_3(self) -> None:
        self._switch_step("step-monitor")

    def action_focus_command(self) -> None:
        inp = self.query_one("#cmd-input", Input)
        inp.focus()
        if not inp.value:
            inp.value = "/"
            inp.cursor_position = 1

    def action_blur_command(self) -> None:
        inp = self.query_one("#cmd-input", Input)
        if inp.has_focus:
            inp.value = ""
            self._switch_step(self.active_step)

    def action_toggle_dry_run(self) -> None:
        sw = self.query_one("#sw-dry-run", Switch)
        sw.value = not sw.value
        self._log(
            f"● 当前模式已切换为: {'DRY-RUN 试运行' if sw.value else 'LIVE 真实下单'}"
        )

    def action_toggle_copy_disk(self) -> None:
        sw = self.query_one("#sw-copy-data", Switch)
        sw.value = not sw.value
        self._refresh_context_pill()
        self._log(f"● 同时拷贝数据盘: {'开启' if sw.value else '关闭'}")

    def action_refresh_instances(self) -> None:
        self.run_worker(self._load_account_and_instances(), exclusive=False)

    def action_refresh_gpu_options(self) -> None:
        self.run_worker(self._load_gpu_options(), exclusive=False)

    def action_query_machines(self) -> None:
        self._switch_step("step-monitor")
        try:
            options = self._read_clone_options()
        except ValueError as exc:
            self._log(f"[red]✗ 参数错误:[/] {exc}")
            return

        async def _run() -> None:
            self._log(
                f"▸ 查询可用 GPU（{options.source_instance.region_name} │ "
                f"型号: {', '.join(options.gpu_types) or '不限'} │ 空闲≥{options.req_gpu_amount}卡）..."
            )
            try:
                matched, raw_cnt, disk_filtered = await self._query_matching_machines(
                    options
                )
                extra = (
                    f"（另有 {disk_filtered} 台因可扩容数据盘不足已过滤）"
                    if disk_filtered > 0
                    else ""
                )
                self._log(
                    f"[green]✓[/] 找到 {len(matched)} 台符合条件的机器"
                    f"（服务端返回 {raw_cnt} 台）{extra}。"
                )
            except Exception as exc:
                self._log(f"[red]✗ 查询失败:[/] {exc}")

        self.run_worker(_run(), exclusive=False)

    def action_clone_selected(self) -> None:
        self._switch_step("step-monitor")
        if self._snipe_task is not None or self._live_pending:
            self._log("[yellow]请先停止自动抢卡并等待当前订单返回，再手动克隆。[/]")
            return
        try:
            options = self._read_clone_options()
        except ValueError as exc:
            self._log(f"[red]✗ 参数错误:[/] {exc}")
            return

        machine = self.selected_machine
        if machine is None:
            self._log("[yellow]⚠ 请先按 m 查询可用 GPU 并选中一台机器。[/]")
            return

        if options.dry_run:
            self.run_worker(self._run_manual_clone(options, machine), exclusive=False)
            return

        def _after_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self.run_worker(self._run_manual_clone(options, machine), exclusive=False)
            else:
                self._log("● 已取消克隆。")

        self.push_screen(ConfirmCloneModal(options, machine), _after_confirm)

    async def _run_manual_clone(self, options: CloneOptions, machine: Machine) -> None:
        try:
            await self._execute_clone(options, machine)
        except Exception as exc:
            self._log(f"[bold red]✗ 克隆失败:[/] {exc}")

    def action_toggle_snipe(self) -> None:
        if self._live_pending or self._snipe_task is not None:
            self._stop_snipe_task()
            return

        self._switch_step("step-monitor")
        try:
            options = self._read_clone_options()
        except ValueError as exc:
            self._log(f"[red]✗ 参数错误:[/] {exc}")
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
            self._log("[green]✓[/] 凭证已保存，正在重新连接 AutoDL...")
            self.run_worker(self._load_account_and_instances(), exclusive=False)

        self.push_screen(
            TokenModal(self.cfg.token, self.cfg.webhook_url),
            _after_modal,
        )
