"""运行配置：全部可通过环境变量覆盖，便于容器与测试。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 必须是整数，当前值: {raw!r}") from exc
    if value <= 0:
        raise RuntimeError(f"环境变量 {name} 必须为正整数，当前值: {raw!r}")
    return value


@dataclass(frozen=True)
class Settings:
    # 数据根目录：SQLite 账本 + 归档 + 暂存
    data_dir: Path
    # 正文容量上限（字节），归档实存与在途暂存共用
    quota_bytes: int = 256 * 1024 * 1024
    # 网页默认分段大小
    default_chunk_size: int = 512 * 1024
    # 单个分段允许的最大字节数（服务端硬限制）
    max_chunk_bytes: int = 8 * 1024 * 1024
    # 会话多久没有任何活动（分段/心跳）后被回收并归还空间
    stale_seconds: int = 300
    # 后台回收线程扫描间隔
    reaper_interval_seconds: int = 20
    # 是否启动后台回收线程（测试可关闭）
    reaper_enabled: bool = True
    # 启动时是否播种两个内置服务的样例转储
    seed_samples: bool = True
    # 稀疏上报：单份逻辑大小上限与固定分段大小（题目要求 64 MiB / 64 KiB）
    sparse_max_bytes: int = 64 * 1024 * 1024
    sparse_chunk_size: int = 64 * 1024

    @property
    def max_request_bytes(self) -> int:
        # 给 JSON 初始化请求与分段帧留出余量
        return self.max_chunk_bytes + 1024 * 1024

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        data_dir = Path(
            env.get("DATA_DIR")
            or env.get("ARCHIVE_DATA_DIR")
            or str(Path.cwd() / "data")
        )
        return cls(
            data_dir=data_dir,
            quota_bytes=_env_int_from(env, "BODY_QUOTA_BYTES", 256 * 1024 * 1024),
            default_chunk_size=_env_int_from(env, "DEFAULT_CHUNK_SIZE", 512 * 1024),
            max_chunk_bytes=_env_int_from(env, "MAX_CHUNK_BYTES", 8 * 1024 * 1024),
            stale_seconds=_env_int_from(env, "UPLOAD_STALE_SECONDS", 300),
            reaper_interval_seconds=_env_int_from(env, "REAPER_INTERVAL_SECONDS", 20),
            reaper_enabled=env.get("REAPER_ENABLED", "1") not in ("0", "false", "False"),
            seed_samples=env.get("SEED_SAMPLES", "1") not in ("0", "false", "False"),
            sparse_max_bytes=_env_int_from(env, "SPARSE_MAX_LOGICAL_BYTES", 64 * 1024 * 1024),
            sparse_chunk_size=_env_int_from(env, "SPARSE_CHUNK_BYTES", 64 * 1024),
        )


def _env_int_from(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 必须是整数，当前值: {raw!r}") from exc
    if value <= 0:
        raise RuntimeError(f"环境变量 {name} 必须为正整数，当前值: {raw!r}")
    return value
