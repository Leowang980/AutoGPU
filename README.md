# AutoGPU — AutoDL 实例克隆与自动抢卡 TUI

针对 AutoDL 控制台（`https://www.autodl.com/console/instance/list`）中「原节点无可用 GPU → 克隆实例（同时拷贝系统盘和数据盘）→ 选择可用 GPU」场景打造的终端图形界面（TUI）。

## 核心功能

- **Claude Code / Codex 风格极简单栏 TUI**：暗色高对比度布局 + 3 步聚焦视图（`1. 源实例` → `2. 目标 GPU` → `3. 抢卡监控`）+ 底部 `❯` 斜杠命令栏，告别拥挤分栏，每一页都拥有完整宽度和充足高度。
- **自动锁定当前所在地区**：选中源实例后自动识别其当前数据中心（如西北B区）并锁定克隆范围，无需手动填写地区代码。
- **大视窗动态 GPU 多选**：调用 `POST /api/v1/machine/region/gpu_type` 自动获取当前地区支持的所有 GPU 型号与实时库存（如 `RTX 5090 (空闲 0/64)`），空格/点击直接多选（精确匹配，不会把 `RTX 5090` 误匹配为 `RTX 5090D`）。
- **默认同时拷贝系统盘 + 数据盘**：自动拉取源实例镜像快照与数据盘扩容大小，完整构造 `POST /api/v1/order/instance/clone/payg` 所需的 `copy_data_disk_after_clone: true` 与 `expand_data_disk` 参数。
- **双模式支持**：
  - **手动即时克隆**：查询当前可用 GPU（按单价升序），选中机器后二次确认立即克隆。
  - **自动蹲守抢卡**：按设定的 GPU 型号、卡数、最高单价与**可扩容数据盘校验**定时轮询（最低支持 1 秒 + 随机抖动），命中即自动克隆并**立即停止**防止重复扣费；所有活动记录同步写入 `~/.config/autogpu/autodl.log`。
- **安全保护**：
  - 每次启动都进入 **试运行（Dry-Run）**，即使旧配置里保存了 LIVE。确认参数后输入 `/live` 开启本次会话的真实下单。
  - 检测到登录失效（`AuthorizeFailed`）或限流/验证码风控时，**自动暂停**并触发终端响铃 + macOS 系统通知（支持可选飞书/钉钉 Webhook）。

## 快速开始

### 1. 安装全局命令 `autodl`

在项目根目录执行：

```bash
uv tool install --editable .
```

安装完成后，在任意终端目录直接输入 `autodl` 即可启动：

### 2. 先用离线演示模式体验界面（不触碰真实账号）

```bash
autodl --demo
```

### 3. 正式运行

```bash
autodl
```

首次运行会弹出 Token 配置窗（也可通过环境变量 `AUTODL_TOKEN` 传入）：

1. 在浏览器登录 `https://www.autodl.com/console/instance/list`
2. 按 `F12` 打开开发者工具 → `Network`，任选一个 `api/v1/` 请求，复制 Request Header 里的 `Authorization`（或在 `Console` 执行 `copy(localStorage.getItem('token'))`）
3. 粘贴到 TUI 的 Token 弹窗中保存（仅保存在本地 `~/.config/autogpu/config.json`，文件权限 `0600`）。

## 常用快捷键与斜杠命令

| 按键 / 命令 | 功能 |
| :--- | :--- |
| `1` / `2` / `3` | 切换步骤：`1. 源实例` / `2. 目标 GPU` / `3. 抢卡监控` |
| `Enter` / `Space` | 实例列表按回车进入选 GPU；GPU 列表按空格勾选/取消 |
| `r` | 刷新实例列表与余额 |
| `g` | 重新拉取当前地区的可用 GPU 型号与库存选项 |
| `m` | 查询当前符合条件的可用 GPU 机器 |
| `c` | 立即克隆到当前选中的机器 |
| `s` | 开始 / 停止自动蹲守抢卡 |
| `d` / `k` | 快速切换 Dry-Run/LIVE、开启/关闭拷贝数据盘 |
| `/` | 聚焦底部 `❯` 命令栏（支持 `/live` `/dry` `/price 2.5` `/num 2` `/disk on` `/snipe` `/stop` `/token` `/help`） |
| `t` | 打开 Token 与通知 Webhook 配置窗 |
| `q` | 退出程序 |

## 项目结构

```text
AutoGPU/
├── pyproject.toml              # 项目元数据、依赖与 autodl/autogpu 命令入口
├── uv.lock                     # 依赖锁文件
├── LICENSE                     # MIT 开源协议
├── README.md                   # 使用说明
├── src/autogpu/
│   ├── __init__.py
│   ├── __main__.py             # CLI 入口（autodl / autodl --demo）
│   ├── app.py                  # Textual TUI 界面、弹窗与抢卡循环
│   ├── client.py               # AutoDL 异步 API 客户端与克隆请求构造
│   ├── config.py               # 本地配置与 Token 读写（~/.config/autogpu/config.json）
│   ├── models.py               # 实例、快照、机器、区域与克隆参数模型
│   └── notifier.py             # 终端响铃、macOS 桌面通知与 Webhook
└── tests/
    └── test_client_and_tui.py  # 单元测试与 TUI 端到端测试
```

## 注意事项

- **切换模式会停止当前抢卡**。输入 `/dry`、`/live`，按 `d` 或点击试运行开关使模式发生变化后，需按 `s` 或输入 `/snipe` 重新开始。
- **已发出的订单无法通过切换模式或 `/stop` 撤回**。如果顶部显示“LIVE 订单待确认”，程序会等待这次请求的结果，并阻止同时发起其他克隆。
- **每次自动抢卡最多提交一次克隆请求**。查库存遇到临时网络错误会重试。一旦提交克隆，无论返回失败、超时或响应异常，程序都不会自动补单。未确认成功时，请先到 [AutoDL 控制台](https://www.autodl.com/console/instance/list) 核对实例和订单，再决定是否重新开始。
- 轮询间隔最低可设为 `1` 秒（过短可能增加触发频率限制的风险；一旦触发限流或验证码，程序会自动暂停并通知）。
- 真实下单（关闭 `试运行(Dry-Run)`）会直接创建按量付费（`payg`）实例并开始计费，请务必核对目标卡型与最高单价上限。
