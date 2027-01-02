"""AutoDL 网页控制台 API 异步客户端（支持实时调用与 Demo 演示模式）。"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from autogpu.models import (
    BYTES_PER_GB,
    CloneOptions,
    CloneResult,
    GpuStockOption,
    Instance,
    InstanceSnapshot,
    Machine,
    Region,
    milli_yuan_to_rmb,
)

BASE_URL = "https://www.autodl.com"
DEFAULT_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Origin": "https://www.autodl.com",
    "Referer": "https://www.autodl.com/console/instance/list",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
}

CAPTCHA_OR_LIMIT_KEYWORDS = (
    "captcha",
    "验证码",
    "频繁",
    "频率",
    "限流",
    "风控",
    "too many",
    "rate limit",
    "人机",
)


class AutoDLError(Exception):
    """AutoDL 客户端基础异常。"""


class AuthError(AutoDLError):
    """Token 无效或已过期。"""


class RateLimitOrCaptchaError(AutoDLError):
    """触发频率限制或人机验证，需要暂停并人工介入。"""


class APIError(AutoDLError):
    """普通业务接口错误。"""


def build_clone_payg_payload(
    options: CloneOptions,
    machine: Machine,
) -> dict[str, Any]:
    """构造与 AutoDL 前端完全一致的按量付费克隆实例请求体。"""
    src = options.source_instance
    snap = options.snapshot

    expand_bytes = 0
    if options.copy_data_disk and options.expand_data_disk_gb > 0:
        requested = options.expand_data_disk_gb * BYTES_PER_GB
        if machine.available_data_disk_bytes < requested:
            raise APIError(
                f"目标机器 {machine.machine_alias} 可扩容数据盘不足："
                f"需要 {options.expand_data_disk_gb}GB，仅可扩容 {machine.available_data_disk_gb}GB。"
            )
        expand_bytes = requested

    base_image_uuid = snap.base_image_uuid if snap else ""
    cg_app_uuid = snap.cg_application_uuid if snap else ""
    cg_app_info = snap.cg_application_info if snap else {}

    return {
        "instance_uuid": src.uuid,
        "instance_info": {
            "machine_id": machine.machine_id,
            "charge_type": "payg",
            "req_gpu_amount": int(options.req_gpu_amount),
            "base_image_uuid": base_image_uuid,
            "instance_name": options.instance_name,
            "private_image_uuid": src.private_image_uuid,
            "reproduction_uuid": src.reproduction_uuid,
            "cg_application_uuid": cg_app_uuid,
            "cg_application_info": cg_app_info,
            "expand_data_disk": expand_bytes,
            "copy_data_disk_after_clone": bool(options.copy_data_disk),
            "keep_src_user_service_address_after_clone": bool(
                options.keep_service_address
            ),
            "reproduction_id": int(src.reproduction_id),
            "ft_sparse": False,
        },
        "price_info": {
            "coupon_id_list": [],
            "machine_id": machine.machine_id,
            "charge_type": "payg",
            "duration": 1,
            "num": int(options.req_gpu_amount),
            "expand_data_disk": expand_bytes,
        },
    }


def filter_and_sort_machines(
    machines: list[Machine],
    *,
    req_gpu_amount: int = 1,
    gpu_types: list[str] | None = None,
    max_price_per_gpu: float | None = None,
    min_expand_data_disk_gb: int = 0,
    min_total_data_disk_gb: int = 0,
    exclude_machine_id: str = "",
) -> list[Machine]:
    """根据可用性、卡型、价格上限与可扩容磁盘空间过滤并按单价升序排序。"""
    wanted_gpus = [g.strip().lower() for g in (gpu_types or []) if g.strip()]
    matched: list[Machine] = []

    for m in machines:
        if not m.is_available_for(req_gpu_amount):
            continue
        if exclude_machine_id and m.machine_id == exclude_machine_id:
            continue
        if wanted_gpus:
            name_low = m.gpu_name.lower()
            if name_low not in wanted_gpus:
                continue
        if (
            max_price_per_gpu is not None
            and max_price_per_gpu > 0
            and m.price_per_gpu_hour > max_price_per_gpu + 1e-6
        ):
            continue
        if (
            min_expand_data_disk_gb > 0
            and m.available_data_disk_gb < min_expand_data_disk_gb
        ):
            continue
        if (
            min_total_data_disk_gb > 0
            and m.free_data_disk_gb > 0
            and m.total_data_disk_gb < min_total_data_disk_gb
        ):
            continue
        matched.append(m)

    matched.sort(key=lambda x: (x.payg_price_milli, -x.gpu_idle_num, x.machine_id))
    return matched


class AutoDLClient:
    """AutoDL 控制台接口异步客户端。"""

    def __init__(self, token: str = "", base_url: str = BASE_URL) -> None:
        self.token = token.strip()
        self.base_url = base_url.rstrip("/")
        self._client: httpx.AsyncClient | None = None

    def set_token(self, token: str) -> None:
        self.token = token.strip()

    async def _get_http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers=DEFAULT_HEADERS,
                timeout=httpx.Timeout(15.0, connect=8.0),
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def _auth_headers(self) -> dict[str, str]:
        if not self.token:
            raise AuthError("尚未配置 AutoDL Token，请按 T 配置。")
        return {"Authorization": self.token}

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        require_auth: bool = True,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        http = await self._get_http()
        headers = self._auth_headers() if require_auth else {}

        try:
            resp = await http.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise APIError(f"网络请求失败: {exc}") from exc

        if resp.status_code in (401,):
            raise AuthError("登录已过期（HTTP 401），请重新复制浏览器中的 Token。")
        if resp.status_code in (403, 429):
            raise RateLimitOrCaptchaError(
                f"触发平台限流或风控拦截（HTTP {resp.status_code}），已暂停，请稍后再试或到网页端检查。"
            )

        try:
            data = resp.json()
        except Exception as exc:
            text_preview = resp.text[:160].replace("\n", " ")
            if any(k in text_preview.lower() for k in CAPTCHA_OR_LIMIT_KEYWORDS):
                raise RateLimitOrCaptchaError(
                    "页面返回风控/验证码提示，已自动暂停，请前往网页端手动验证。"
                ) from exc
            raise APIError(
                f"接口返回非 JSON 内容 (HTTP {resp.status_code}): {text_preview}"
            ) from exc

        if not isinstance(data, dict):
            raise APIError(f"接口响应格式异常 (HTTP {resp.status_code})")
        code = str(data.get("code") or "")
        msg = str(data.get("msg") or "")
        if code == "AuthorizeFailed":
            raise AuthError(f"登录态失效: {msg or '请重新获取浏览器 Authorization Token'}")

        if not resp.is_success or code != "Success":
            lowered = f"{code} {msg}".lower()
            if any(k in lowered for k in CAPTCHA_OR_LIMIT_KEYWORDS):
                raise RateLimitOrCaptchaError(f"触发平台风控/验证 ({code}): {msg}")
            raise APIError(
                f"接口错误 (HTTP {resp.status_code}, {code or '无业务码'}): {msg or '未知错误'}"
            )

        return data

    async def get_regions(self) -> list[Region]:
        res = await self._request_json("GET", "/api/v1/region/list", require_auth=False)
        items = res.get("data") or []
        return [Region.from_api(item) for item in items if isinstance(item, dict)]

    async def get_region_gpu_options(
        self, region_sign_list: list[str]
    ) -> list[GpuStockOption]:
        """获取指定地区的可用 GPU 型号列表与实时库存。"""
        payload = {"region_sign_list": [r for r in region_sign_list if r]}
        res = await self._request_json(
            "POST", "/api/v1/machine/region/gpu_type", json_body=payload
        )
        raw_items = res.get("data") or []
        options: list[GpuStockOption] = []
        seen: set[str] = set()
        if isinstance(raw_items, list):
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                for gpu_name, stock in entry.items():
                    name = str(gpu_name).strip()
                    if not name or name in seen:
                        continue
                    seen.add(name)
                    if isinstance(stock, dict):
                        idle = int(stock.get("idle_gpu_num") or 0)
                        total = int(stock.get("total_gpu_num") or 0)
                    else:
                        idle, total = 0, 0
                    options.append(
                        GpuStockOption(
                            gpu_name=name,
                            idle_gpu_num=idle,
                            total_gpu_num=total,
                        )
                    )
        return options

    async def get_wallet_balance(self) -> float:
        res = await self._request_json("GET", "/api/v1/wallet")
        data = res.get("data") or {}
        if isinstance(data, dict):
            assets = data.get("assets")
            if assets is None:
                assets = data.get("balance")
            return milli_yuan_to_rmb(assets)
        return 0.0

    async def get_user_name(self) -> str:
        res = await self._request_json("GET", "/api/v1/user/detail")
        data = res.get("data") or {}
        if isinstance(data, dict):
            return str(
                data.get("username")
                or data.get("name")
                or data.get("phone")
                or data.get("uuid")
                or "已登录"
            )
        return "已登录"

    async def list_instances(
        self, page_index: int = 1, page_size: int = 50
    ) -> list[Instance]:
        payload = {
            "page_index": page_index,
            "page_size": page_size,
            "status": [],
            "charge_type": [],
        }
        res = await self._request_json("POST", "/api/v1/instance", json_body=payload)
        data = res.get("data") or {}
        raw_list = data.get("list") if isinstance(data, dict) else data
        if not isinstance(raw_list, list):
            return []
        return [Instance.from_api(item) for item in raw_list if isinstance(item, dict)]

    async def get_instance_snapshot(self, instance_uuid: str) -> InstanceSnapshot:
        res = await self._request_json(
            "GET",
            "/api/v1/instance/snapshot",
            params={"instance_uuid": instance_uuid},
        )
        data = res.get("data") or {}
        return InstanceSnapshot.from_api(
            instance_uuid, data if isinstance(data, dict) else {}
        )

    async def list_machines(
        self,
        *,
        region_sign_list: list[str] | None = None,
        gpu_type_name: list[str] | None = None,
        gpu_idle_num: int = 1,
        chip_corp: list[str] | None = None,
        cpu_arch: list[str] | None = None,
        page_index: int = 1,
        page_size: int = 500,
    ) -> list[Machine]:
        """拉取所有匹配地区/卡型的机器（默认单页 500，若总数超出则自动翻页，避免漏掉后排可用机器）。"""
        all_machines: list[Machine] = []
        current_page = page_index
        max_pages = 5

        for _ in range(max_pages):
            payload: dict[str, Any] = {
                "charge_type": "payg",
                "region_sign": "",
                "region_sign_list": [r for r in (region_sign_list or []) if r],
                "gpu_type_name": [g for g in (gpu_type_name or []) if g],
                "machine_tag_name": [],
                "gpu_idle_num": max(0, int(gpu_idle_num)),
                "mount_net_disk": False,
                "instance_disk_size_order": "",
                "date_range": "",
                "date_from": "",
                "date_to": "",
                "page_index": current_page,
                "page_size": page_size,
                "pay_price_order": "",
                "gpu_idle_type": "",
                "default_order": True,
                "cpu_arch": [c for c in (cpu_arch or []) if c],
                "chip_corp": [c for c in (chip_corp or []) if c],
            }
            res = await self._request_json(
                "POST", "/api/v1/user/machine/list", json_body=payload
            )
            data = res.get("data") or {}
            raw_list = data.get("list") if isinstance(data, dict) else data
            if not isinstance(raw_list, list) or not raw_list:
                break
            all_machines.extend(
                Machine.from_api(item) for item in raw_list if isinstance(item, dict)
            )
            total = int(data.get("result_total") or 0) if isinstance(data, dict) else 0
            if len(all_machines) >= total or len(raw_list) < page_size:
                break
            current_page += 1

        return all_machines

    async def clone_instance_payg(
        self,
        options: CloneOptions,
        machine: Machine,
    ) -> CloneResult:
        payload = build_clone_payg_payload(options, machine)
        if options.dry_run:
            return CloneResult(
                success=True,
                new_instance_uuid="dry-run-simulated-uuid",
                message=(
                    f"[试运行 DRY-RUN] 已命中目标机器 {machine.machine_alias} "
                    f"({machine.gpu_name} · ¥{machine.price_per_gpu_hour:.2f}/时)，"
                    "未真实下单扣费。"
                ),
                dry_run=True,
                payload=payload,
            )

        res = await self._request_json(
            "POST", "/api/v1/order/instance/clone/payg", json_body=payload
        )
        raw_data = res.get("data")
        new_uuid = ""
        if isinstance(raw_data, str):
            new_uuid = raw_data
        elif isinstance(raw_data, dict):
            new_uuid = str(
                raw_data.get("instance_uuid") or raw_data.get("uuid") or ""
            )
        return CloneResult(
            success=True,
            new_instance_uuid=new_uuid,
            message=f"克隆订单提交成功！新实例 UUID: {new_uuid or '(创建中)'}",
            dry_run=False,
            payload=payload,
        )

    async def check_instance_exist(self, instance_uuid: str) -> bool:
        if not instance_uuid:
            return False
        res = await self._request_json(
            "GET",
            "/api/v1/instance/exist",
            params={"instance_uuid": instance_uuid},
        )
        return bool(res.get("data"))


class DemoAutoDLClient(AutoDLClient):
    """本地离线演示客户端（使用 `--demo` 启动），用于安全体验完整 TUI 流程。"""

    def __init__(self) -> None:
        super().__init__(token="demo-token")
        self._poll_count = 0

    async def get_regions(self) -> list[Region]:
        return [
            Region("west-B", "西北B区", "westDC3", True),
            Region("west-C", "西北B区", "westDC3", True),
            Region("bj-B1", "北京B区", "beijingDC2", True),
            Region("neimeng-A", "内蒙A区", "neimengDC1", True),
        ]

    async def get_region_gpu_options(
        self, region_sign_list: list[str]
    ) -> list[GpuStockOption]:
        await asyncio.sleep(0.05)
        regions = set(region_sign_list)
        if not regions or regions & {"west-B", "west-C"}:
            return [
                GpuStockOption("RTX 5090", idle_gpu_num=0, total_gpu_num=64),
                GpuStockOption("RTX 5090D", idle_gpu_num=1, total_gpu_num=48),
                GpuStockOption("RTX 4090", idle_gpu_num=1, total_gpu_num=320),
                GpuStockOption("RTX 4090D", idle_gpu_num=2, total_gpu_num=180),
                GpuStockOption("RTX 3090", idle_gpu_num=6, total_gpu_num=240),
            ]
        return [
            GpuStockOption("RTX 5090", idle_gpu_num=2, total_gpu_num=80),
            GpuStockOption("RTX 4090D", idle_gpu_num=4, total_gpu_num=160),
            GpuStockOption("H20", idle_gpu_num=0, total_gpu_num=32),
        ]

    async def get_wallet_balance(self) -> float:
        return 128.50

    async def get_user_name(self) -> str:
        return "DemoUser (离线演示)"

    async def list_instances(
        self, page_index: int = 1, page_size: int = 50
    ) -> list[Instance]:
        await asyncio.sleep(0.1)
        return [
            Instance(
                uuid="inst-demo-4090-001",
                name="llm-finetune-exp03",
                status="shutdown",
                region_sign="west-B",
                region_name="西北B区",
                machine_alias="west-b-node-088",
                machine_id="m-old-088",
                gpu_name="RTX 4090",
                req_gpu_amount=1,
                charge_type="payg",
                expand_data_disk_size=50 * BYTES_PER_GB,
                gpu_idle_num=0,
            ),
            Instance(
                uuid="inst-demo-a100-002",
                name="diffusion-lora-v2",
                status="shutdown",
                region_sign="bj-B1",
                region_name="北京B区",
                machine_alias="bj-b1-node-019",
                machine_id="m-old-019",
                gpu_name="RTX 4090D",
                req_gpu_amount=2,
                charge_type="payg",
                expand_data_disk_size=0,
                gpu_idle_num=0,
            ),
        ]

    async def get_instance_snapshot(self, instance_uuid: str) -> InstanceSnapshot:
        await asyncio.sleep(0.05)
        return InstanceSnapshot(
            instance_uuid=instance_uuid,
            image_type="public",
            base_image_uuid="PyTorch-2.3.0-Python-3.12-CUDA-12.1",
            chip_corp="NVIDIA",
            cpu_arch="x86_64",
            image_cuda="12.1",
        )

    async def list_machines(
        self,
        *,
        region_sign_list: list[str] | None = None,
        gpu_type_name: list[str] | None = None,
        gpu_idle_num: int = 1,
        chip_corp: list[str] | None = None,
        cpu_arch: list[str] | None = None,
        page_index: int = 1,
        page_size: int = 50,
    ) -> list[Machine]:
        await asyncio.sleep(0.15)
        self._poll_count += 1
        machines = [
            Machine(
                machine_id="m-west-c-102",
                machine_alias="west-c-node-102",
                region_sign="west-C",
                region_name="西北B区",
                gpu_name="RTX 4090D",
                gpu_idle_num=2,
                gpu_all_num=8,
                payg_price_milli=1880,
                cpu_per_gpu=16,
                memory_per_gpu_gb=64,
                available_data_disk_bytes=300 * BYTES_PER_GB,
                highest_cuda_version="12.4",
                driver_version="550.90",
                chip_corp="NVIDIA",
                cpu_arch="x86_64",
                on_line=1,
                binding_instance_num=4,
                max_instance_num=16,
                free_data_disk_bytes=50 * BYTES_PER_GB,
            ),
            Machine(
                machine_id="m-west-b-205",
                machine_alias="west-b-node-205",
                region_sign="west-B",
                region_name="西北B区",
                gpu_name="RTX 4090",
                gpu_idle_num=1 if self._poll_count >= 2 else 0,
                gpu_all_num=8,
                payg_price_milli=2180,
                cpu_per_gpu=18,
                memory_per_gpu_gb=80,
                available_data_disk_bytes=500 * BYTES_PER_GB,
                highest_cuda_version="12.4",
                driver_version="550.90",
                chip_corp="NVIDIA",
                cpu_arch="x86_64",
                on_line=1,
                binding_instance_num=6,
                max_instance_num=16,
                free_data_disk_bytes=50 * BYTES_PER_GB,
            ),
            Machine(
                machine_id="m-bj-b1-309",
                machine_alias="bj-b1-node-309",
                region_sign="bj-B1",
                region_name="北京B区",
                gpu_name="RTX 5090",
                gpu_idle_num=2,
                gpu_all_num=8,
                payg_price_milli=3980,
                cpu_per_gpu=20,
                memory_per_gpu_gb=96,
                available_data_disk_bytes=600 * BYTES_PER_GB,
                highest_cuda_version="12.8",
                driver_version="570.86",
                chip_corp="NVIDIA",
                cpu_arch="x86_64",
                on_line=1,
                binding_instance_num=3,
                max_instance_num=16,
                free_data_disk_bytes=50 * BYTES_PER_GB,
            ),
        ]
        if region_sign_list:
            allowed = {r.strip() for r in region_sign_list if r.strip()}
            machines = [m for m in machines if m.region_sign in allowed]
        if gpu_type_name:
            wanted = {g.strip().lower() for g in gpu_type_name if g.strip()}
            machines = [m for m in machines if m.gpu_name.lower() in wanted]
        return [m for m in machines if m.gpu_idle_num >= gpu_idle_num]

    async def clone_instance_payg(
        self,
        options: CloneOptions,
        machine: Machine,
    ) -> CloneResult:
        payload = build_clone_payg_payload(options, machine)
        await asyncio.sleep(0.15)
        if options.dry_run:
            return CloneResult(
                success=True,
                new_instance_uuid="demo-dryrun-uuid",
                message=(
                    f"[试运行 DRY-RUN] 模拟克隆 {options.source_instance.display_name} -> "
                    f"{machine.machine_alias} ({machine.gpu_name} · ¥{machine.price_per_gpu_hour:.2f}/时)，"
                    f"拷贝数据盘={options.copy_data_disk}。"
                ),
                dry_run=True,
                payload=payload,
            )
        return CloneResult(
            success=True,
            new_instance_uuid="inst-demo-cloned-999",
            message=(
                f"[DEMO] 克隆成功！新实例 UUID: inst-demo-cloned-999 "
                f"({machine.gpu_name} @ {machine.machine_alias})"
            ),
            dry_run=False,
            payload=payload,
        )

    async def check_instance_exist(self, instance_uuid: str) -> bool:
        await asyncio.sleep(0.05)
        return True
