"""本地配置与 Token 安全读写。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from pydantic import BaseModel, Field

CONFIG_DIR = Path.home() / ".config" / "autogpu"
CONFIG_FILE = CONFIG_DIR / "config.json"
LOG_FILE = CONFIG_DIR / "autodl.log"


class UserConfig(BaseModel):
    token: str = ""
    default_gpu_types: list[str] = Field(default_factory=list)
    default_gpu_count: int = 1
    default_max_price: float | None = None
    default_poll_interval: float = 10.0
    copy_data_disk: bool = True
    keep_service_address: bool = False
    dry_run: bool = Field(default=True, exclude=True)
    webhook_url: str = ""


def load_config(path: Path = CONFIG_FILE) -> UserConfig:
    """加载配置；若存在环境变量 AUTODL_TOKEN 则优先覆盖 token。"""
    cfg = UserConfig()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            # LIVE 只在当前会话有效，忽略旧版本保存的实单模式。
            raw.pop("dry_run", None)
            cfg = UserConfig.model_validate(raw)
        except Exception:
            cfg = UserConfig()

    env_token = os.environ.get("AUTODL_TOKEN", "").strip()
    if env_token:
        cfg.token = env_token
    return cfg


def save_config(cfg: UserConfig, path: Path = CONFIG_FILE) -> None:
    """保存配置并以 0600 权限保护敏感 Token。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = cfg.model_dump_json(indent=2)
    path.write_text(data, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
