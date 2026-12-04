"""归档台端到端测试：Flask test client + 临时目录 + 小额度账本。

覆盖：
- 页面/服务目录/健康检查
- 开传额度预检退回、接收途中逐段额度退回、跨服务优先入档
- 正常分段上传 → 核验 → 归档 → 下载 → 确认取走释放
- 同组交错上报竞争首份（多线程真实并发）、重复登记
- 暂停/继续/幂等重传/断点对齐
- 断开归还暂存、超时回收
- SHA-256 核验失败释放
- 路径校验、超大段、取走后再报仍为重复
- 内置样例播种与幂等
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import dataclass

import pytest

from app.config import Settings
from app.seed import seed_samples
from app.server import create_app
from app.storage import Storage


def blob(n: int, seed: int = 0) -> bytes:
    import random

    return random.Random(seed).randbytes(n)


def sparse_blob(size: int, data_ranges: list[tuple[int, int]], seed: int = 0) -> bytes:
    """构造稀疏转储：只在给定 [start, end) 区间写非零字节，其余为 0。"""
    import random

    buf = bytearray(size)
    rng = random.Random(seed)
    for start, end in data_ranges:
        n = min(end, size) - start
        if n > 0:
            buf[start : start + n] = rng.randbytes(n)
    return bytes(buf)


SPARSE_CS = 64 * 1024


def sparse_init(client, service, build, data, holes=None, sha=None, **extra):
    return client.post(
        "/api/uploads",
        json={
            "service": service,
            "build": build,
            "size": len(data),
            "sha256": sha or hashlib.sha256(data).hexdigest(),
            "sparse": True,
            "hole_seqs": holes,
            **extra,
        },
    )


def sparse_send(client, uid, data, hole_seqs, data_seqs=None):
    """按 64KiB 分段：hole_seqs 报空洞，其余（或 data_seqs 指定）发数据段。"""
    count = (len(data) + SPARSE_CS - 1) // SPARSE_CS
    targets = sorted(set(range(count) if data_seqs is None else data_seqs) | set(hole_seqs))
    out = []
    for seq in targets:
        if seq in hole_seqs:
            r = client.post(f"/api/uploads/{uid}/holes/{seq}")
        else:
            part = data[seq * SPARSE_CS : (seq + 1) * SPARSE_CS]
            r = client.post(
                f"/api/uploads/{uid}/chunks/{seq}",
                data=part,
                content_type="application/octet-stream",
            )
        out.append((seq, r))
    return out


@dataclass
class Env:
    app: object
    client: object
    storage: Storage
    settings: Settings


@pytest.fixture()
def env(tmp_path) -> Env:
    settings = Settings(
        data_dir=tmp_path / "data",
        quota_bytes=200_000,
        default_chunk_size=4096,
        max_chunk_bytes=65_536,
        stale_seconds=30,
        reaper_interval_seconds=60,
        reaper_enabled=False,
        seed_samples=False,
    )
    app = create_app(settings)
    app.config["TESTING"] = True
    client = app.test_client()
    storage = app.extensions["storage"]
    return Env(app=app, client=client, storage=storage, settings=settings)


def init_upload(client, service="pay-gateway", build="b1", data=b"",
                chunk_size=4096, sha=None, **extra):
    return client.post(
        "/api/uploads",
        json={
            "service": service,
            "build": build,
            "size": len(data),
            "sha256": sha or hashlib.sha256(data).hexdigest(),
            "chunk_size": chunk_size,
            **extra,
        },
    )


def send_chunks(client, uid, data, chunk_size, seqs=None):
    count = (len(data) + chunk_size - 1) // chunk_size
    chosen = range(count) if seqs is None else seqs
    out = []
    for seq in chosen:
        start = seq * chunk_size
        part = data[start : start + chunk_size]
        r = client.post(
            f"/api/uploads/{uid}/chunks/{seq}",
            data=part,
            content_type="application/octet-stream",
        )
        out.append((seq, r))
    return out


def full_upload(client, service, build, data, chunk_size=4096, **init_kw):
    r = init_upload(client, service, build, data, chunk_size, **init_kw)
    assert r.status_code == 201, r.get_data(as_text=True)
    uid = r.get_json()["upload_id"]
    send_chunks(client, uid, data, chunk_size)
    c = client.post(f"/api/uploads/{uid}/complete")
    return uid, c


# ---------------------------------------------------------------- basics
def test_page_services_health_quota(env: Env):
    r = env.client.get("/")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "崩溃转储归档台" in html
    assert "pay-gateway" in html and "auth-core" in html

    r = env.client.get("/api/services")
    slugs = [s["slug"] for s in r.get_json()["services"]]
    assert slugs == ["pay-gateway", "auth-core"]

    r = env.client.get("/healthz")
    assert r.status_code == 200 and r.get_json()["status"] == "ok"

    r = env.client.get("/api/quota")
    q = r.get_json()
    assert q["limit_bytes"] == 200_000
    assert q["stored_bytes"] == 0 and q["reserved_bytes"] == 0
    assert q["available_bytes"] == 200_000


def test_unknown_paths_return_404_not_500(env: Env):
    r = env.client.get("/api/does-not-exist")
    assert r.status_code == 404 and r.get_json()["error"] == "not_found"
    r = env.client.get("/no-such-page")
    assert r.status_code == 404 and "归档台" in r.get_data(as_text=True)
    r = env.client.get("/favicon.ico")
    assert r.status_code == 204


def test_invalid_slug_rejected(env: Env):
    r = init_upload(env.client, service="../etc", build="b1", data=b"x" * 10)
    assert r.status_code == 400 and r.get_json()["error"] == "invalid_slug"
    r = init_upload(env.client, service="pay-gateway", build="a/b", data=b"x" * 10)
    assert r.status_code == 400
    r = init_upload(env.client, service="pay-gateway", build="bad build", data=b"x" * 10)
    assert r.status_code == 400


def test_bad_sha_and_size_rejected(env: Env):
    r = env.client.post(
        "/api/uploads",
        json={"service": "pay-gateway", "build": "b1", "size": 10, "sha256": "nope", "chunk_size": 4096},
    )
    assert r.status_code == 400 and r.get_json()["error"] == "bad_sha256"
    r = env.client.post(
        "/api/uploads",
        json={"service": "pay-gateway", "build": "b1", "size": 0,
              "sha256": "0" * 64, "chunk_size": 4096},
    )
    assert r.status_code == 400 and r.get_json()["error"] == "bad_size"


# ------------------------------------------------- init quota rejection
def test_init_rejects_when_declared_exceeds_quota(env: Env):
    data = blob(300_000, 1)
    r = init_upload(env.client, build="too-big", data=data, chunk_size=4096)
    assert r.status_code == 413
    body = r.get_json()
    assert body["error"] == "quota_exceeded"
    # 错误处理器把 payload 平铺到响应体：额度快照与阶段明细
    assert body["quota"]["limit_bytes"] == 200_000
    assert body["details"]["stage"] == "init"
    assert body["details"]["incoming_bytes"] == 300_000
    q = env.storage.quota()
    assert q["reserved_bytes"] == 0 and q["stored_bytes"] == 0
    # 暂存目录没有为被拒会话建任何东西
    assert list(env.storage.staging_dir.iterdir()) == []


# --------------------------------------------- happy path + delivery + pickup
def test_full_archive_download_pickup_flow(env: Env):
    data = blob(50_000, 7)
    uid, complete = full_upload(env.client, "pay-gateway", "v2.1.0-test", data, chunk_size=8192)
    assert complete.status_code == 200, complete.get_data(as_text=True)
    comp = complete.get_json()
    assert comp["result"] == "archived"
    assert comp["dump"]["sha256"] == hashlib.sha256(data).hexdigest()

    q = env.storage.quota()
    assert q["stored_bytes"] == 50_000
    assert q["reserved_bytes"] == 0

    arc = env.client.get("/api/archive").get_json()
    assert len(arc["groups"]) == 1
    g = arc["groups"][0]
    assert (g["service"], g["build"]) == ("pay-gateway", "v2.1.0-test")
    assert g["canonical"]["id"] == uid and g["duplicates"] == []

    # 下载内容与哈希一致
    dl = env.client.get(f"/api/dumps/{uid}/download")
    assert dl.status_code == 200
    assert dl.data == data
    assert dl.headers["X-SHA256"] == hashlib.sha256(data).hexdigest()
    assert "attachment" in dl.headers["Content-Disposition"]

    # 重复下载幂等
    assert env.client.get(f"/api/dumps/{uid}/download").status_code == 200

    # 确认取走 → 删载荷、释放实存
    pk = env.client.post(f"/api/dumps/{uid}/pickup")
    assert pk.status_code == 200 and pk.get_json()["idempotent"] is False
    q = env.storage.quota()
    assert q["stored_bytes"] == 0
    assert not env.storage.archive_path("pay-gateway", "v2.1.0-test", uid).exists()

    # 已取走不可再下载
    dl2 = env.client.get(f"/api/dumps/{uid}/download")
    assert dl2.status_code == 410 and dl2.get_json()["error"] == "dump_already_picked"

    # 再次确认幂等
    pk2 = env.client.post(f"/api/dumps/{uid}/pickup")
    assert pk2.status_code == 200 and pk2.get_json()["idempotent"] is True

    arc = env.client.get("/api/archive").get_json()
    assert arc["groups"][0]["canonical"]["state"] == "picked"
    assert arc["groups"][0]["picked"] is True


# ----------------------------- interleaved same-group race: first wins, rest dup
def test_same_group_interleaved_parallel_first_wins(env: Env):
    size = 60_000
    data_a = blob(size, 11)
    data_b = blob(size, 22)
    cs = 8192
    count = (size + cs - 1) // cs

    r_a = init_upload(env.client, "pay-gateway", "interleave", data_a, cs)
    r_b = init_upload(env.client, "pay-gateway", "interleave", data_b, cs)
    assert r_a.status_code == 201 and r_b.status_code == 201
    uid_a = r_a.get_json()["upload_id"]
    uid_b = r_b.get_json()["upload_id"]

    client_a = env.app.test_client()
    client_b = env.app.test_client()
    barrier = threading.Barrier(2, timeout=15)
    results: dict[str, object] = {}
    errors: list[BaseException] = []

    def worker(client, uid, data, tag):
        try:
            for seq in range(count):
                barrier.wait()  # 两段线程在每个分段上真正交错并发
                start = seq * cs
                part = data[start : start + cs]
                rr = client.post(
                    f"/api/uploads/{uid}/chunks/{seq}",
                    data=part, content_type="application/octet-stream",
                )
                assert rr.status_code == 200, rr.get_data(as_text=True)
            barrier.wait()  # 同时进入完成核验
            cr = client.post(f"/api/uploads/{uid}/complete")
            results[tag] = (cr.status_code, cr.get_json())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t_a = threading.Thread(target=worker, args=(client_a, uid_a, data_a, "A"))
    t_b = threading.Thread(target=worker, args=(client_b, uid_b, data_b, "B"))
    t_a.start(); t_b.start(); t_a.join(30); t_b.join(30)
    assert not errors, errors
    assert set(results) == {"A", "B"}

    outcomes = {tag: payload["result"] for tag, (_, payload) in results.items()}
    assert sorted(outcomes.values()) == ["archived", "duplicate"], outcomes

    winner_tag = next(t for t, v in outcomes.items() if v == "archived")
    winner_data = data_a if winner_tag == "A" else data_b
    winner_uid = uid_a if winner_tag == "A" else uid_b
    loser_uid = uid_b if winner_tag == "A" else uid_a

    arc = env.client.get("/api/archive").get_json()
    assert len(arc["groups"]) == 1
    g = arc["groups"][0]
    assert g["canonical"]["id"] == winner_uid
    assert g["canonical"]["sha256"] == hashlib.sha256(winner_data).hexdigest()
    assert len(g["duplicates"]) == 1
    assert g["duplicates"][0]["id"] == loser_uid
    assert g["record_count"] == 2

    # 首份可下载且字节正确；重复件拒绝下载
    dl = env.client.get(f"/api/dumps/{winner_uid}/download")
    assert dl.status_code == 200 and dl.data == winner_data
    dl_dup = env.client.get(f"/api/dumps/{loser_uid}/download")
    assert dl_dup.status_code == 409
    pk_dup = env.client.post(f"/api/dumps/{loser_uid}/pickup")
    assert pk_dup.status_code == 409

    # 只有首份占实存；重复载荷已删除
    q = env.storage.quota()
    assert q["stored_bytes"] == size and q["reserved_bytes"] == 0
    assert env.storage.archive_path("pay-gateway", "interleave", winner_uid).exists()
    assert not env.storage.archive_path("pay-gateway", "interleave", loser_uid).exists()


# --------------------------------------------- pause / resume / idempotent retry
def test_pause_resume_and_idempotent_chunk(env: Env):
    data = blob(40_000, 3)
    cs = 4096
    r = init_upload(env.client, "auth-core", "pause-build", data, cs)
    uid = r.get_json()["upload_id"]
    send_chunks(env.client, uid, data, cs, seqs=range(5))  # 前 5 段 = 20480

    st = env.client.get(f"/api/uploads/{uid}").get_json()
    assert st["received_bytes"] == 20_480 and st["next_seq"] == 5

    # 幂等重传第 0 段：长度一致，不重复计额度
    dup = env.client.post(
        f"/api/uploads/{uid}/chunks/0", data=data[:cs],
        content_type="application/octet-stream",
    )
    assert dup.status_code == 200
    assert dup.get_json()["received_bytes"] == 20_480

    # 暂停
    pr = env.client.post(f"/api/uploads/{uid}/pause")
    assert pr.status_code == 200 and pr.get_json()["status"] == "paused"
    q = env.storage.quota()
    assert q["reserved_bytes"] == 20_480  # 暂停不归还，仍占额度

    # 续传剩余段（依据服务端 missing_seqs）
    st = env.client.get(f"/api/uploads/{uid}").get_json()
    assert st["missing_seqs"] == list(range(5, 10))
    rr = env.client.post(f"/api/uploads/{uid}/resume")
    assert rr.get_json()["status"] == "active"
    for seq in st["missing_seqs"]:
        part = data[seq * cs : (seq + 1) * cs]
        cr = env.client.post(
            f"/api/uploads/{uid}/chunks/{seq}", data=part,
            content_type="application/octet-stream",
        )
        assert cr.status_code == 200, cr.get_data(as_text=True)

    comp = env.client.post(f"/api/uploads/{uid}/complete")
    assert comp.status_code == 200 and comp.get_json()["result"] == "archived"


# ------------------------------------------------------- disconnect releases
def test_abort_disconnect_returns_staging_space(env: Env):
    data = blob(80_000, 5)
    cs = 10_000
    r = init_upload(env.client, "pay-gateway", "disconnect", data, cs)
    uid = r.get_json()["upload_id"]
    send_chunks(env.client, uid, data, cs, seqs=range(3))
    assert env.storage.quota()["reserved_bytes"] == 30_000
    assert env.storage.upload_dir(uid).exists()

    ab = env.client.post(f"/api/uploads/{uid}/abort", json={"reason": "web_disconnect"})
    assert ab.status_code == 200
    assert ab.get_json()["status"] == "aborted"
    q = env.storage.quota()
    assert q["reserved_bytes"] == 0 and q["used_bytes"] == 0
    assert not env.storage.upload_dir(uid).exists()

    # 断开后再发分段被拒；重复 abort 幂等
    late = env.client.post(
        f"/api/uploads/{uid}/chunks/3", data=data[30_000:40_000],
        content_type="application/octet-stream",
    )
    assert late.status_code == 409
    again = env.client.post(f"/api/uploads/{uid}/abort")
    assert again.status_code == 200 and again.get_json()["status"] == "aborted"


# ----------------- the headline scenario: slow A half-staged, B archives first,
#                    then A hits mid-receive quota bounce; pickup frees room and A finishes
def test_cross_service_priority_mid_receive_bounce_and_recovery(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "quota-data",
        quota_bytes=100_000,
        default_chunk_size=10_000,
        max_chunk_bytes=65_536,
        reaper_enabled=False,
        seed_samples=False,
    )
    app = create_app(settings)
    c = app.test_client()
    storage = app.extensions["storage"]
    cs = 10_000

    # A：支付网关的慢传，声明 80k
    a = blob(80_000, 101)
    ra = init_upload(c, "pay-gateway", "slow-half", a, cs)
    assert ra.status_code == 201
    uid_a = ra.get_json()["upload_id"]
    send_chunks(c, uid_a, a, cs, seqs=range(5))  # 半途：50k 暂存
    assert storage.quota()["reserved_bytes"] == 50_000
    pr = c.post(f"/api/uploads/{uid_a}/pause")
    assert pr.status_code == 200 and pr.get_json()["status"] == "paused"

    # B：认证服务的上报 40k；准入：0 实存 + 50k 预留 + 40k 声明 = 90k <= 100k
    b = blob(40_000, 202)
    rb = init_upload(c, "auth-core", "fast-first", b, cs)
    assert rb.status_code == 201, rb.get_data(as_text=True)
    uid_b = rb.get_json()["upload_id"]
    send_chunks(c, uid_b, b, cs)
    cb = c.post(f"/api/uploads/{uid_b}/complete")
    assert cb.status_code == 200, cb.get_data(as_text=True)
    assert cb.get_json()["result"] == "archived"
    q = storage.quota()
    assert q["stored_bytes"] == 40_000 and q["reserved_bytes"] == 50_000
    assert q["available_bytes"] == 10_000

    # A 恢复，第 6 段（seq=5）刚好把额度用到 100k
    c.post(f"/api/uploads/{uid_a}/resume")
    r5 = c.post(
        f"/api/uploads/{uid_a}/chunks/5", data=a[50_000:60_000],
        content_type="application/octet-stream",
    )
    assert r5.status_code == 200, r5.get_data(as_text=True)
    # 第 7 段（seq=6）途中超额 → 接收途中退回
    r6 = c.post(
        f"/api/uploads/{uid_a}/chunks/6", data=a[60_000:70_000],
        content_type="application/octet-stream",
    )
    assert r6.status_code == 413
    body = r6.get_json()
    assert body["error"] == "quota_exceeded"
    assert body["details"]["stage"] == "chunk" and body["details"]["seq"] == 6
    assert body["quota"]["used_bytes"] == 100_000
    # 被拒段未落盘，A 仍保留 60k 已收
    st = c.get(f"/api/uploads/{uid_a}").get_json()
    assert st["received_bytes"] == 60_000 and st["status"] == "active"

    # 值班员取走 B → 释放 40k 实存
    pk = c.post(f"/api/dumps/{uid_b}/pickup")
    assert pk.status_code == 200
    assert storage.quota()["stored_bytes"] == 0

    # A 重试被退的 seq6 与最后一段，随后入档
    r6b = c.post(
        f"/api/uploads/{uid_a}/chunks/6", data=a[60_000:70_000],
        content_type="application/octet-stream",
    )
    assert r6b.status_code == 200, r6b.get_data(as_text=True)
    r7 = c.post(
        f"/api/uploads/{uid_a}/chunks/7", data=a[70_000:80_000],
        content_type="application/octet-stream",
    )
    assert r7.status_code == 200
    ca = c.post(f"/api/uploads/{uid_a}/complete")
    assert ca.status_code == 200 and ca.get_json()["result"] == "archived"
    q = storage.quota()
    assert q["stored_bytes"] == 80_000 and q["reserved_bytes"] == 0

    # 开传退回：新声明 200k 超出当前 80k 实存 + 上限
    big = init_upload(c, "auth-core", "too-big-now", blob(10), cs)
    # 用真实 200k 声明：size 字段直接给 200_000（数据体不必存在，init 不读内容）
    rbig = c.post(
        "/api/uploads",
        json={"service": "auth-core", "build": "too-big-now", "size": 200_000,
              "sha256": "a" * 64, "chunk_size": cs},
    )
    assert rbig.status_code == 413 and rbig.get_json()["details"]["stage"] == "init"
    assert big.status_code == 201  # 10 字节的小会话是合法的


# ------------------------------------------------------------- verify failure
def test_checksum_mismatch_fails_and_releases(env: Env):
    data = blob(20_000, 9)
    wrong_sha = hashlib.sha256(blob(20_000, 99)).hexdigest()
    r = init_upload(env.client, "pay-gateway", "bad-hash", data, 4096, sha=wrong_sha)
    uid = r.get_json()["upload_id"]
    send_chunks(env.client, uid, data, 4096)
    comp = env.client.post(f"/api/uploads/{uid}/complete")
    assert comp.status_code == 422
    body = comp.get_json()
    assert body["error"] == "verify_failed"
    assert body["details"]["expected_sha256"] == wrong_sha
    st = env.client.get(f"/api/uploads/{uid}").get_json()
    assert st["status"] == "failed"
    assert env.storage.quota()["reserved_bytes"] == 0
    assert not env.storage.upload_dir(uid).exists()


def test_missing_chunks_complete_rejected(env: Env):
    data = blob(30_000, 4)
    r = init_upload(env.client, "pay-gateway", "missing", data, 4096)
    uid = r.get_json()["upload_id"]
    send_chunks(env.client, uid, data, 4096, seqs=range(3))
    comp = env.client.post(f"/api/uploads/{uid}/complete")
    assert comp.status_code == 409 and comp.get_json()["error"] == "chunks_missing"
    # 补齐后可完成
    st = env.client.get(f"/api/uploads/{uid}").get_json()
    for seq in st["missing_seqs"]:
        part = data[seq * 4096 : (seq + 1) * 4096]
        cr = env.client.post(
            f"/api/uploads/{uid}/chunks/{seq}", data=part,
            content_type="application/octet-stream",
        )
        assert cr.status_code == 200
    comp2 = env.client.post(f"/api/uploads/{uid}/complete")
    assert comp2.status_code == 200 and comp2.get_json()["result"] == "archived"


# ------------------------------------------------------------- reaper
def test_reaper_reaps_stale_session(env: Env):
    data = blob(12_000, 13)
    status = env.storage.create_upload(
        service="pay-gateway", build="stale", size=len(data),
        sha256=hashlib.sha256(data).hexdigest(), chunk_size=4096,
    )
    uid = status["upload_id"]
    env.storage.put_chunk(uid, 0, data[:4096])
    assert env.storage.quota()["reserved_bytes"] == 4096

    # 时间还没到 → 不回收
    assert env.storage.reap_stale(now=time.time()) == 0
    assert env.storage.upload_dir(uid).exists()

    # 模拟很久以前更新 → 回收并归还
    reaped = env.storage.reap_stale(now=time.time() + env.settings.stale_seconds + 10)
    assert reaped == 1
    st = env.storage.upload_status(uid)
    assert st["status"] == "aborted"
    assert env.storage.quota()["reserved_bytes"] == 0
    assert not env.storage.upload_dir(uid).exists()


def test_chunk_too_large_rejected(env: Env):
    r = init_upload(env.client, "pay-gateway", "big-chunk", b"x" * 1000, 4096)
    uid = r.get_json()["upload_id"]
    huge = b"y" * (env.settings.max_chunk_bytes + 10)
    resp = env.client.post(
        f"/api/uploads/{uid}/chunks/0", data=huge,
        content_type="application/octet-stream",
    )
    assert resp.status_code == 413
    assert resp.get_json()["error"] == "chunk_too_large"


# ----------------------- after first picked, a later verified report is still duplicate
def test_later_report_after_pickup_is_duplicate(env: Env):
    a = blob(10_000, 31)
    uid_a, ca = full_upload(env.client, "auth-core", "ever-first", a, 4096)
    assert ca.get_json()["result"] == "archived"
    assert env.client.post(f"/api/dumps/{uid_a}/pickup").status_code == 200

    b = blob(10_000, 32)  # 不同内容
    uid_b, cb = full_upload(env.client, "auth-core", "ever-first", b, 4096)
    assert cb.status_code == 200
    assert cb.get_json()["result"] == "duplicate"
    arc = env.client.get("/api/archive").get_json()
    g = arc["groups"][0]
    assert g["canonical"]["id"] == uid_a and g["canonical"]["state"] == "picked"
    assert [d["id"] for d in g["duplicates"]] == [uid_b]


# ------------------------------------------------------------- seed
def test_seed_samples_creates_two_builtin_groups(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "seed-data",
        quota_bytes=64 * 1024 * 1024,
        reaper_enabled=False,
    )
    storage = Storage(settings)
    results = seed_samples(storage)
    assert len(results) == 2
    assert {r["service"] for r in results} == {"pay-gateway", "auth-core"}
    assert all(r["result"] == "archived" and not r["skipped"] for r in results)

    arc = storage.list_archive()
    keys = {(g["service"], g["build"]) for g in arc["groups"]}
    assert ("pay-gateway", "v2.1.0-rc3") in keys
    assert ("auth-core", "v1.8.2") in keys
    for g in arc["groups"]:
        c = g["canonical"]
        path = storage.archive_path(g["service"], g["build"], c["id"])
        assert path.exists()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == c["sha256"]
        assert c["size"] == 128 * 1024

    # 再跑一次全部跳过（幂等）
    again = seed_samples(storage)
    assert all(r["skipped"] for r in again)
    storage.close()


# ================================================================= sparse upload
def test_sparse_trailing_hole_logical_over_quota_archives(tmp_path):
    """逻辑大小超额度、末尾是空洞：按数据段长度计占用，仍可入档且下载字节一致。"""
    settings = Settings(
        data_dir=tmp_path / "sparse-data",
        quota_bytes=200_000,  # 200KB 额度，逻辑大小 8MiB 远超额度
        default_chunk_size=4096,
        max_chunk_bytes=65_536,
        reaper_enabled=False,
        seed_samples=False,
    )
    app = create_app(settings)
    c = app.test_client()
    storage = app.extensions["storage"]

    size = 8 * 1024 * 1024  # 8 MiB 逻辑大小，128 个 64KiB 段
    # 仅前 2 段有数据（128KiB），第 2 段起直到末尾全部是空洞
    data = sparse_blob(size, [(0, 128 * 1024)], seed=71)
    sha = hashlib.sha256(data).hexdigest()

    r = sparse_init(c, "pay-gateway", "sparse-tail", data)
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    uid = body["upload_id"]
    assert body["sparse"] is True
    assert body["chunk_size"] == SPARSE_CS
    assert body["chunk_count"] == 128

    q = storage.quota()
    # 开传不按逻辑大小预检，数据段够放即可
    assert q["reserved_bytes"] == 0

    # 两个数据段 + 126 个空洞（随传随报）
    send_chunks_res = sparse_send(c, uid, data, set(range(2, 128)), data_seqs=range(2))
    for seq, rr in send_chunks_res:
        assert rr.status_code == 200, (seq, rr.get_data(as_text=True))

    q = storage.quota()
    assert q["reserved_bytes"] == 128 * 1024  # 只计数据段
    st = c.get(f"/api/uploads/{uid}").get_json()
    assert st["received_bytes"] == 128 * 1024
    assert st["hole_seq_count"] == 126
    assert st["hole_bytes"] == (size - 128 * 1024)
    assert st["next_seq"] == 128 and st["missing_seqs"] == []

    comp = c.post(f"/api/uploads/{uid}/complete")
    assert comp.status_code == 200, comp.get_data(as_text=True)
    assert comp.get_json()["result"] == "archived"

    # 归档占用按数据段长度（128KiB），而非 8MiB
    q = storage.quota()
    assert q["stored_bytes"] == 128 * 1024
    assert q["stored_logical_bytes"] == size

    dump = storage._get_dump_row(uid)
    assert dump["sparse"] == 1
    assert dump["charged_bytes"] == 128 * 1024

    # 下载：完整逻辑大小 8MiB，且字节与源文件逐位一致（空洞为 0）
    dl = c.get(f"/api/dumps/{uid}/download")
    assert dl.status_code == 200
    assert dl.headers["X-Content-Size"] == str(size)
    assert len(dl.data) == size
    assert dl.data == data
    assert dl.headers["X-SHA256"] == sha
    # 归档载荷本身保持空洞（不因下载而物化）
    path = storage.archive_path("pay-gateway", "sparse-tail", uid)
    assert path.stat().st_size == size

    # 取走：按 charged_bytes 释放（128KiB）
    pk = c.post(f"/api/dumps/{uid}/pickup")
    assert pk.status_code == 200
    assert storage.quota()["stored_bytes"] == 0


def test_sparse_data_segments_over_quota_rejected_mid_receive(tmp_path):
    """数据段总长超过额度：开传可以（逻辑大小不预检），但接收途中某数据段被 413 退回。"""
    settings = Settings(
        data_dir=tmp_path / "sparse-quota-data",
        quota_bytes=100_000,
        reaper_enabled=False,
        seed_samples=False,
    )
    app = create_app(settings)
    c = app.test_client()
    storage = app.extensions["storage"]

    size = 2 * 1024 * 1024
    data = sparse_blob(size, [(0, size)], seed=72)  # 全是数据段，无空洞
    r = sparse_init(c, "auth-core", "sparse-over", data)
    assert r.status_code == 201, r.get_data(as_text=True)
    uid = r.get_json()["upload_id"]

    sent = []
    for seq in range(4):
        part = data[seq * SPARSE_CS : (seq + 1) * SPARSE_CS]
        rr = c.post(
            f"/api/uploads/{uid}/chunks/{seq}",
            data=part, content_type="application/octet-stream",
        )
        sent.append(rr.status_code)
        if rr.status_code != 200:
            break
    # 100000 额度：1 段=65536 接受，2 段=131072 退回
    assert sent[0] == 200
    assert sent[1] == 413
    err = rr.get_json()
    assert err["error"] == "quota_exceeded" and err["details"]["stage"] == "chunk"
    st = c.get(f"/api/uploads/{uid}").get_json()
    assert st["received_bytes"] == SPARSE_CS
    assert st["status"] == "active"  # 途中退回保留进度，可暂停后继续

    # 暂停 → 沿原会话继续（重试被退段仍超额；这里验证暂停与续传接口）
    pr = c.post(f"/api/uploads/{uid}/pause")
    assert pr.get_json()["status"] == "paused"
    rr2 = c.post(f"/api/uploads/{uid}/resume")
    assert rr2.get_json()["status"] == "active"
    assert c.get(f"/api/uploads/{uid}").get_json()["next_seq"] == 1

    # 断开归还额度
    ab = c.post(f"/api/uploads/{uid}/abort")
    assert ab.status_code == 200
    assert storage.quota()["reserved_bytes"] == 0


def test_sparse_hole_and_data_cannot_be_swapped(env: Env):
    """空洞与数据段不能互换：已报空洞不能改发数据；已收数据不能改判空洞。"""
    data = sparse_blob(4 * SPARSE_CS, [(SPARSE_CS, 2 * SPARSE_CS)], seed=73)
    r = sparse_init(env.client, "pay-gateway", "sparse-kinds", data, holes=[0])
    uid = r.get_json()["upload_id"]
    # 第 0 段已是空洞 → 发数据段被拒
    rr = env.client.post(
        f"/api/uploads/{uid}/chunks/0",
        data=data[:SPARSE_CS], content_type="application/octet-stream",
    )
    assert rr.status_code == 409
    assert rr.get_json()["error"] == "chunk_kind_conflict"
    # 重报同号空洞幂等，不重复计进度/额度
    h0 = env.client.post(f"/api/uploads/{uid}/holes/0")
    assert h0.status_code == 200
    st = h0.get_json()
    assert st["received_bytes"] == 0 and st["hole_seq_count"] == 1
    # 第 1 段发数据
    r1 = env.client.post(
        f"/api/uploads/{uid}/chunks/1",
        data=data[SPARSE_CS : 2 * SPARSE_CS], content_type="application/octet-stream",
    )
    assert r1.status_code == 200
    # 已收数据的第 1 段不能改判空洞
    hbad = env.client.post(f"/api/uploads/{uid}/holes/1")
    assert hbad.status_code == 409 and hbad.get_json()["error"] == "chunk_kind_conflict"
    # 空洞重报不增加额度
    assert env.storage.quota()["reserved_bytes"] == SPARSE_CS


def test_sparse_zero_data_segment_rejected(env: Env):
    """全零数据段必须走空洞标记，直接发零值正文会被拒。"""
    data = sparse_blob(2 * SPARSE_CS, [(0, SPARSE_CS)], seed=74)
    r = sparse_init(env.client, "pay-gateway", "sparse-zero", data)
    uid = r.get_json()["upload_id"]
    rr = env.client.post(
        f"/api/uploads/{uid}/chunks/1",
        data=b"\x00" * SPARSE_CS, content_type="application/octet-stream",
    )
    assert rr.status_code == 400
    assert rr.get_json()["error"] == "zero_data_segment"
    ok = env.client.post(f"/api/uploads/{uid}/holes/1")
    assert ok.status_code == 200


def test_sparse_size_limit_and_plain_compat(env: Env):
    """稀疏件逻辑大小超 64MiB 被拒；普通上报不受稀疏规则影响。"""
    r = env.client.post(
        "/api/uploads",
        json={"service": "pay-gateway", "build": "too-large-sparse",
              "size": 65 * 1024 * 1024, "sha256": "a" * 64, "sparse": True},
    )
    assert r.status_code == 400 and r.get_json()["error"] == "sparse_size_too_large"

    # 普通上报照用（能正常走完整链路），且 chunk_size 自选
    data = blob(20_000, 75)
    uid, comp = full_upload(env.client, "auth-core", "plain-still-works", data, 4096)
    assert comp.get_json()["result"] == "archived"
    assert comp.get_json()["dump"]["sparse"] is False


def test_sparse_verify_sha_mismatch_with_holes(env: Env):
    """空洞按零值参与 SHA-256：声明哈希不对时核验失败并释放。"""
    size = 3 * SPARSE_CS
    data = sparse_blob(size, [(0, SPARSE_CS)], seed=76)
    wrong = hashlib.sha256(blob(size, 999)).hexdigest()
    r = sparse_init(env.client, "pay-gateway", "sparse-badsha", data,
                    holes=[1, 2], sha=wrong)
    uid = r.get_json()["upload_id"]
    for seq in range(3):
        if seq == 0:
            rr = env.client.post(
                f"/api/uploads/{uid}/chunks/0",
                data=data[:SPARSE_CS], content_type="application/octet-stream",
            )
            assert rr.status_code == 200
    comp = env.client.post(f"/api/uploads/{uid}/complete")
    assert comp.status_code == 422
    assert comp.get_json()["error"] == "verify_failed"
    assert env.storage.quota()["reserved_bytes"] == 0
    assert not env.storage.upload_dir(uid).exists()


def test_sparse_duplicate_and_pickup_release(env: Env):
    """稀疏件同组判重与取走同样按占额归还。"""
    size = SPARSE_CS
    data = sparse_blob(size, [], seed=77)  # 全空洞
    r1 = sparse_init(env.client, "pay-gateway", "sparse-dup", data, holes=[0])
    uid1 = r1.get_json()["upload_id"]
    assert env.client.post(f"/api/uploads/{uid1}/complete").get_json()["result"] == "archived"
    q = env.storage.quota()
    assert q["stored_bytes"] == 0  # 全空洞：数据段 0 字节，逻辑大小不计占用

    data2 = sparse_blob(size, [], seed=78)
    r2 = sparse_init(env.client, "pay-gateway", "sparse-dup", data2, holes=[0])
    uid2 = r2.get_json()["upload_id"]
    comp = env.client.post(f"/api/uploads/{uid2}/complete")
    assert comp.status_code == 200 and comp.get_json()["result"] == "duplicate"
    assert env.storage.quota()["reserved_bytes"] == 0
    assert env.client.get(f"/api/dumps/{uid1}/download").status_code == 200
    assert env.client.get(f"/api/dumps/{uid2}/download").status_code == 409

