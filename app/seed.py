"""播种两个内置服务的样例转储（走完整的 初始化→分段→核验→归档 链路）。

用法：
    python -m app.seed                # 幂等：已有首份的组跳过
    DATA_DIR=/data python -m app.seed
"""
from __future__ import annotations

import hashlib
import random
import time

from .catalog import SERVICE_CATALOG
from .config import Settings
from .server import create_app  # noqa: F401  (确保包可导入)
from .storage import ApiError, Storage

SAMPLE_SIZE = 128 * 1024  # 每个样例默认 128 KiB，足够展示分段且不占空间


def adaptive_sample_size(quota_bytes: int, default: int = SAMPLE_SIZE) -> int:
    """小额度部署时缩小样例，保证至少两个内置组能各播一份（各占一半上限内）。"""
    if quota_bytes >= 2 * default:
        return default
    return max(4096, min(default, quota_bytes // 2))


def make_sample_blob(service: str, build: str, variant: str, size: int = SAMPLE_SIZE) -> bytes:
    """生成带可读头部与确定性填充的“崩溃转储”样例字节。"""
    seed_material = f"{service}|{build}|{variant}".encode()
    seed = int.from_bytes(hashlib.sha256(seed_material).digest()[:8], "big")
    rng = random.Random(seed)
    ts = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    header = (
        "===== CRASH DUMP ARCHIVE · SAMPLE DUMP =====\n"
        f"service      : {service}\n"
        f"build        : {build}\n"
        f"variant      : {variant}\n"
        f"generated_at : {ts}\n"
        "signal       : SIGSEGV (11) at 0x00007f3a2c1d8e40\n"
        "pid          : 4242\n"
        "threads      : 37\n"
        "--- stack (top 12 frames) ---\n"
        "  #00 libc.so.6!memcpy+0x120\n"
        "  #01 libsystem.so!parse_frame+0x2a\n"
        f"  #02 {service}!handle_request+0x8f\n"
        "  #03 {service}!worker_loop+0x1c4\n"
        "  #04 libpthread.so.0!start_thread+0x81\n"
        "--- registers ---\n"
        "  rax=0x0000000000000000 rbx=0x00007f3a2c1d8e40 rcx=0x0000000000000020\n"
        "--- memory preview follows (deterministic fill) ---\n"
    ).encode()
    if len(header) >= size:
        return header[:size]
    body = rng.randbytes(size - len(header))
    return header + body


def seed_samples(storage: Storage, sample_size: int = SAMPLE_SIZE) -> list[dict]:
    created: list[dict] = []
    for item in SERVICE_CATALOG:
        service = str(item["slug"])
        build = str(item["seed_build"])
        variant = str(item["seed_variant"])
        existing = storage.db.execute(
            "SELECT canonical_dump_id FROM groups WHERE service=? AND build=?",
            (service, build),
        ).fetchone()
        if existing is not None and existing["canonical_dump_id"]:
            created.append({"service": service, "build": build, "skipped": True})
            continue

        try:
            blob = make_sample_blob(service, build, variant, size=sample_size)
            sha = hashlib.sha256(blob).hexdigest()
            chunk_size = 32 * 1024
            status = storage.create_upload(
                service=service,
                build=build,
                size=len(blob),
                sha256=sha,
                chunk_size=chunk_size,
                reporter="seed",
                note="内置样例转储（随 Compose 启动播种）",
            )
            uid = status["upload_id"]
            for seq in range(status["chunk_count"]):
                start = seq * chunk_size
                storage.put_chunk(uid, seq, blob[start : start + chunk_size])
            result = storage.complete_upload(uid)
            created.append(
                {
                    "service": service,
                    "build": build,
                    "upload_id": uid,
                    "result": result["result"],
                    "sha256": sha,
                    "size": len(blob),
                    "skipped": False,
                }
            )
        except ApiError as exc:
            # 额度极小等情况下播种失败不应阻止服务启动
            created.append(
                {
                    "service": service,
                    "build": build,
                    "skipped": True,
                    "reason": f"{exc.code}: {exc.message}",
                }
            )
    return created


def main() -> int:
    settings = Settings.from_env()
    sample_size = adaptive_sample_size(settings.quota_bytes)
    storage = Storage(settings)
    try:
        results = seed_samples(storage, sample_size=sample_size)
    finally:
        storage.close()
    print(f"种子样例处理完成（样例大小 {sample_size} B，额度 {settings.quota_bytes} B）：")
    for r in results:
        if r.get("skipped"):
            reason = f"（{r['reason']}）" if r.get("reason") else "已存在首份，跳过"
            print(f"  - {r['service']}/{r['build']}: {reason}")
        else:
            print(
                f"  + {r['service']}/{r['build']}: {r['result']} "
                f"{r['size']}B sha256={r['sha256'][:16]}…"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
