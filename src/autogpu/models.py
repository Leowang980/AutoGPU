"""AutoDL 接口数据模型与克隆配置定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BYTES_PER_GB = 1024 * 1024 * 1024


def milli_yuan_to_rmb(value: int | float | None) -> float:
    """AutoDL 金额字段以厘（1/1000 元）为单位，转换为元。"""
    if value is None:
        return 0.0
    try:
        return float(value) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def bytes_to_gb(value: int | float | None) -> int:
    if not value:
        return 0
    try:
        return max(0, int(float(value) // BYTES_PER_GB))
    except (TypeError, ValueError):
        return 0


@dataclass(slots=True)
class Region:
    region_sign: str
    region_name: str
    data_center: str
    clone_instance: bool = True
    visible: str = "all"

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Region":
        setting = raw.get("setting") or {}
        return cls(
            region_sign=str(raw.get("region_sign") or ""),
            region_name=str(raw.get("region_name") or raw.get("region_sign") or ""),
            data_center=str(raw.get("data_center") or ""),
            clone_instance=bool(setting.get("clone_instance", True)),
            visible=str(raw.get("visible") or "all"),
        )


@dataclass(slots=True)
class GpuStockOption:
    """指定地区下可供筛选的 GPU 型号及实时库存。"""

    gpu_name: str
    idle_gpu_num: int = 0
    total_gpu_num: int = 0

    @property
    def display_label(self) -> str:
        return f"{self.gpu_name}  (空闲 {self.idle_gpu_num}/{self.total_gpu_num})"


@dataclass(slots=True)
class Instance:
    uuid: str
    name: str
    status: str
    region_sign: str
    region_name: str
    machine_alias: str
    machine_id: str
    gpu_name: str
    req_gpu_amount: int
    charge_type: str
    expand_data_disk_size: int  # bytes
    gpu_idle_num: int | None
    free_data_disk_size: int = 0  # bytes (max_instance_disk_size)
    data_disk_used_size: int = 0  # bytes (data_disk_used_size)
    private_image_uuid: str = ""
    reproduction_uuid: str = ""
    reproduction_id: int = 0
    clone_status: str = ""
    copy_data_disk_status: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def expand_data_disk_gb(self) -> int:
        return bytes_to_gb(self.expand_data_disk_size)

    @property
    def data_disk_used_gb(self) -> int:
        if not self.data_disk_used_size:
            return 0
        # 向上取整 GB，确保目标盘一定装得下已用数据
        return int((self.data_disk_used_size + BYTES_PER_GB - 1) // BYTES_PER_GB)

    @property
    def display_name(self) -> str:
        return self.name or self.uuid[:12]

    @property
    def status_label(self) -> str:
        mapping = {
            "running": "开机中",
            "shutdown": "已关机",
            "starting": "正在开机",
            "stopping": "正在关机",
            "creating": "创建中",
            "cloning": "克隆中",
            "init_failed": "初始化失败",
            "clone_failed": "克隆失败",
        }
        base = mapping.get(self.status, self.status)
        if self.copy_data_disk_status == "Running":
            return f"{base}·拷贝数据盘"
        return base

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Instance":
        add_info = raw.get("additional_info") or {}
        gpu_name = (
            raw.get("gpu_name")
            or raw.get("snapshot_gpu_alias_name")
            or raw.get("machine_gpu_name")
            or "-"
        )
        idle_val = raw.get("gpu_idle_num")
        if idle_val is None:
            idle_val = raw.get("machine_gpu_idle_num")
        return cls(
            uuid=str(raw.get("uuid") or ""),
            name=str(raw.get("name") or raw.get("instance_name") or ""),
            status=str(raw.get("status") or ""),
            region_sign=str(raw.get("region_sign") or ""),
            region_name=str(raw.get("region_name") or raw.get("region_sign") or ""),
            machine_alias=str(raw.get("machine_alias") or raw.get("machine_id") or ""),
            machine_id=str(raw.get("machine_id") or ""),
            gpu_name=str(gpu_name),
            req_gpu_amount=int(raw.get("req_gpu_amount") or 1),
            charge_type=str(raw.get("charge_type") or "payg"),
            expand_data_disk_size=int(raw.get("expand_data_disk_size") or 0),
            gpu_idle_num=int(idle_val) if idle_val is not None else None,
            free_data_disk_size=int(raw.get("max_instance_disk_size") or 0),
            data_disk_used_size=int(raw.get("data_disk_used_size") or 0),
            private_image_uuid=str(raw.get("private_image_uuid") or ""),
            reproduction_uuid=str(raw.get("reproduction_uuid") or ""),
            reproduction_id=int(raw.get("reproduction_id") or 0),
            clone_status=str(raw.get("clone_status") or ""),
            copy_data_disk_status=str(
                add_info.get("copy_data_disk_after_clone_status") or ""
            ),
            raw=raw,
        )


@dataclass(slots=True)
class InstanceSnapshot:
    instance_uuid: str
    image_type: str = ""
    base_image_uuid: str = ""
    chip_corp: str = ""
    cpu_arch: str = ""
    image_cuda: str = ""
    cg_application_uuid: str = ""
    cg_application_info: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api(cls, instance_uuid: str, raw: dict[str, Any]) -> "InstanceSnapshot":
        img = raw.get("image") or {}
        image_type = str(img.get("image_type") or "")
        base_image_uuid = (
            str(img.get("image_name") or img.get("image_uuid") or "")
            if image_type == "public"
            else ""
        )
        cg_info = raw.get("cg_application_info")
        if not isinstance(cg_info, dict):
            cg_info = {}
        return cls(
            instance_uuid=instance_uuid,
            image_type=image_type,
            base_image_uuid=base_image_uuid,
            chip_corp=str(img.get("chip_corp") or ""),
            cpu_arch=str(img.get("cpu_arch") or ""),
            image_cuda=str(img.get("cuda_v") or img.get("image_cuda") or ""),
            cg_application_uuid=str(raw.get("cg_application_uuid") or ""),
            cg_application_info=cg_info,
            raw=raw,
        )


@dataclass(slots=True)
class Machine:
    machine_id: str
    machine_alias: str
    region_sign: str
    region_name: str
    gpu_name: str
    gpu_idle_num: int
    gpu_all_num: int
    payg_price_milli: int  # 1/1000 RMB per GPU per hour
    cpu_per_gpu: int
    memory_per_gpu_gb: int
    available_data_disk_bytes: int  # max_data_disk_expand_size (可扩容上限)
    highest_cuda_version: str
    driver_version: str
    chip_corp: str
    cpu_arch: str
    on_line: int
    binding_instance_num: int
    max_instance_num: int | None
    free_data_disk_bytes: int = 0  # max_instance_disk_size (免费数据盘)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def price_per_gpu_hour(self) -> float:
        return milli_yuan_to_rmb(self.payg_price_milli)

    @property
    def free_data_disk_gb(self) -> int:
        return bytes_to_gb(self.free_data_disk_bytes)

    @property
    def available_data_disk_gb(self) -> int:
        """最大可扩容数据盘容量（GB，与 AutoDL 前端 Math.floor 一致）。"""
        return bytes_to_gb(self.available_data_disk_bytes)

    @property
    def total_data_disk_gb(self) -> int:
        return self.free_data_disk_gb + self.available_data_disk_gb

    def is_available_for(self, req_gpu_amount: int) -> bool:
        """与 AutoDL 前端 ve() 校验逻辑保持一致。"""
        if self.on_line in (3, 4, 5, 6):
            return False
        if self.gpu_idle_num < req_gpu_amount:
            return False
        if (
            self.max_instance_num is not None
            and self.max_instance_num > 0
            and self.binding_instance_num >= self.max_instance_num
        ):
            return False
        return True

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Machine":
        # 兼容不同字段命名：payg_price / price / payg_price_origin
        price = raw.get("payg_price")
        if price is None:
            price = raw.get("price") or 0

        # 数据盘可扩容上限（AutoDL 真实字段为 max_data_disk_expand_size，单位字节）
        disk_bytes = (
            raw.get("max_data_disk_expand_size")
            or raw.get("data_disk_available_size")
            or raw.get("available_data_disk_size")
            or raw.get("max_expand_data_disk_size")
            or 0
        )
        free_disk_bytes = int(raw.get("max_instance_disk_size") or 0)

        # 内存字段（AutoDL 真实字段 mem_per_gpu 为字节，兼容 MB/GB）
        mem_raw = int(raw.get("mem_per_gpu") or raw.get("memory_per_gpu") or 0)
        if mem_raw >= 1024 * 1024:
            mem_gb = bytes_to_gb(mem_raw)
        elif mem_raw > 2048:
            mem_gb = mem_raw // 1024
        else:
            mem_gb = mem_raw

        max_inst = raw.get("max_instance_num")
        if max_inst is None:
            max_inst = raw.get("max_binding_instance_num")

        return cls(
            machine_id=str(raw.get("machine_id") or raw.get("uuid") or ""),
            machine_alias=str(
                raw.get("machine_alias")
                or raw.get("machine_name")
                or raw.get("machine_id")
                or ""
            ),
            region_sign=str(raw.get("region_sign") or ""),
            region_name=str(raw.get("region_name") or raw.get("region_sign") or ""),
            gpu_name=str(raw.get("gpu_name") or raw.get("gpu_alias_name") or "-"),
            gpu_idle_num=int(raw.get("gpu_idle_num") or 0),
            gpu_all_num=int(
                raw.get("gpu_number")
                or raw.get("gpu_all_num")
                or raw.get("gpu_order_num")
                or 0
            ),
            payg_price_milli=int(price),
            cpu_per_gpu=int(raw.get("cpu_per_gpu") or raw.get("vcpu_per_gpu") or 0),
            memory_per_gpu_gb=mem_gb,
            available_data_disk_bytes=int(disk_bytes),
            highest_cuda_version=str(raw.get("highest_cuda_version") or ""),
            driver_version=str(raw.get("driver_version") or ""),
            chip_corp=str(raw.get("chip_corp") or ""),
            cpu_arch=str(raw.get("cpu_arch") or ""),
            on_line=int(raw.get("on_line") or 0),
            binding_instance_num=int(raw.get("binding_instance_num") or 0),
            max_instance_num=int(max_inst) if max_inst is not None else None,
            free_data_disk_bytes=free_disk_bytes,
            raw=raw,
        )


@dataclass(slots=True)
class CloneOptions:
    """用户选择的克隆与抢卡参数。"""

    source_instance: Instance
    snapshot: InstanceSnapshot | None
    region_sign_list: list[str]
    gpu_types: list[str]
    req_gpu_amount: int = 1
    copy_data_disk: bool = True
    expand_data_disk_gb: int = 0
    keep_service_address: bool = False
    max_price_per_gpu: float | None = None
    poll_interval_sec: float = 10.0
    dry_run: bool = True
    instance_name: str = ""


@dataclass(slots=True)
class CloneResult:
    success: bool
    new_instance_uuid: str = ""
    message: str = ""
    dry_run: bool = False
    payload: dict[str, Any] = field(default_factory=dict)
