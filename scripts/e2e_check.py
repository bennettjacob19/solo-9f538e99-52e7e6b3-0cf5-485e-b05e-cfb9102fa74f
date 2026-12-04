#!/usr/bin/env python3
"""对运行中的归档服务做真实 HTTP 演练（仅用标准库，可在容器外直接跑）。

子命令：
  wait       等待 /healthz 就绪
  core       同组上报交错并发 + 传到一半断开（题目要求的两个情形）
  quota      小额度下：慢传半途占位 → 另一服务先入档 → 慢传途中被退回 → 取走后恢复
  seedcheck  校验两个内置服务的种子样例已归档且可下载、哈希一致
  all        core + seedcheck

示例：
  python scripts/e2e_check.py wait  --base http://127.0.0.1:8000
  python scripts/e2e_check.py core  --base http://127.0.0.1:8000
  python scripts/e2e_check.py quota --base http://127.0.0.1:8012
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

CHUNK = 32_768


# ----------------------------------------------------------------- HTTP utils
def request(
    base: str,
    method: str,
    path: str,
    json_body: dict[str, Any] | None = None,
    raw: bytes | None = None,
    timeout: float = 120,
) -> tuple[int, dict[str, str], Any]:
    url = base.rstrip("/") + path
    headers: dict[str, str] = {}
    data: bytes | None = None
    if raw is not None:
        data = raw
        headers["Content-Type"] = "application/octet-stream"
    elif json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            payload = json.loads(text.decode()) if "json" in ctype and text else (
                json.loads(text) if text else None
            )
            return resp.status, dict(resp.headers), payload
    except urllib.error.HTTPError as exc:
        text = exc.read()
        try:
            payload = json.loads(text.decode()) if text else None
        except json.JSONDecodeError:
            payload = {"raw": text.decode(errors="replace")}
        return exc.code, dict(exc.headers), payload


def blob(n: int, seed: int) -> bytes:
    return random.Random(seed).randbytes(n)


# ----------------------------------------------------------------- check book
@dataclass
class Report:
    name: str
    ok: bool
    detail: str = ""

    def line(self) -> str:
        mark = "PASS" if self.ok else "FAIL"
        return f"[{mark}] {self.name}" + (f" — {self.detail}" if self.detail else "")


class Checks:
    def __init__(self, title: str) -> None:
        self.title = title
        self.items: list[Report] = []

    def expect(self, cond: bool, name: str, detail: str = "") -> bool:
        self.items.append(Report(name, bool(cond), detail))
        print(self.items[-1].line(), flush=True)
        return bool(cond)

    def summary(self) -> int:
        failed = [r for r in self.items if not r.ok]
        print(f"\n==== {self.title}: {len(self.items) - len(failed)}/{len(self.items)} 通过 ====", flush=True)
        return 1 if failed else 0


# ----------------------------------------------------------------- upload helper
def init_upload(base: str, service: str, build: str, data: bytes, chunk_size: int,
                reporter: str = "e2e") -> str:
    sha = hashlib.sha256(data).hexdigest()
    status, _, body = request(
        base, "POST", "/api/uploads",
        json_body={
            "service": service, "build": build, "size": len(data),
            "sha256": sha, "chunk_size": chunk_size, "reporter": reporter,
            "note": "e2e 演练",
        },
    )
    if status != 201:
        raise RuntimeError(f"init 失败 {status}: {body}")
    return body["upload_id"]


def send_all(base: str, uid: str, data: bytes, chunk_size: int,
             seqs: range | None = None, delay: float = 0.0) -> None:
    count = (len(data) + chunk_size - 1) // chunk_size
    for seq in (range(count) if seqs is None else seqs):
        part = data[seq * chunk_size : (seq + 1) * chunk_size]
        status, _, body = request(
            base, "POST", f"/api/uploads/{uid}/chunks/{seq}", raw=part
        )
        if status != 200:
            raise RuntimeError(f"chunk {seq} 失败 {status}: {body}")
        if delay:
            time.sleep(delay)


def complete(base: str, uid: str) -> tuple[int, Any]:
    return request(base, "POST", f"/api/uploads/{uid}/complete")


SPARSE_CS = 65_536  # 稀疏上报固定 64 KiB 分段


def sparse_blob(size: int, data_ranges: list[tuple[int, int]], seed: int) -> bytes:
    buf = bytearray(size)
    rng = random.Random(seed)
    for start, end in data_ranges:
        n = min(end, size) - start
        if n > 0:
            buf[start : start + n] = rng.randbytes(n)
    return bytes(buf)


def sparse_init(base: str, service: str, build: str, logical_size: int, sha: str,
                holes: list[int] | None = None) -> str:
    body: dict[str, Any] = {
        "service": service, "build": build, "size": logical_size,
        "sha256": sha, "sparse": True, "reporter": "e2e",
        "note": "稀疏上报 e2e",
    }
    if holes is not None:
        body["hole_seqs"] = holes
    status, _, payload = request(base, "POST", "/api/uploads", json_body=body)
    if status != 201:
        raise RuntimeError(f"sparse init 失败 {status}: {payload}")
    return payload["upload_id"]


def put_hole(base: str, uid: str, seq: int) -> tuple[int, Any]:
    return request(base, "POST", f"/api/uploads/{uid}/holes/{seq}")


def put_chunk(base: str, uid: str, seq: int, part: bytes) -> tuple[int, Any]:
    return request(base, "POST", f"/api/uploads/{uid}/chunks/{seq}", raw=part)


def get_quota(base: str) -> dict[str, Any]:
    status, _, q = request(base, "GET", "/api/quota")
    assert status == 200, q
    return q


def find_group(base: str, service: str, build: str) -> dict[str, Any] | None:
    status, _, arc = request(base, "GET", "/api/archive")
    assert status == 200, arc
    for g in arc["groups"]:
        if g["service"] == service and g["build"] == build:
            return g
    return None


# ----------------------------------------------------------------- modes
def mode_wait(base: str, timeout: float) -> int:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            status, _, body = request(base, "GET", "/healthz", timeout=3)
            if status == 200 and body and body.get("status") == "ok":
                print(f"[wait] 服务就绪: {base}")
                return 0
            last = f"HTTP {status}"
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(0.5)
    print(f"[wait] 等待超时: {last}", file=sys.stderr)
    return 1


def mode_core(base: str) -> int:
    checks = Checks("核心场景：同组交错上报 + 半途断开")
    ts = int(time.time())

    # ---- 场景 1：同服务/同构建两份不同转储，分段级交错并发 ----
    service, build = "pay-gateway", f"e2e-interleave-{ts}"
    size = 300_000
    data_a = blob(size, 1001)
    data_b = blob(size, 2002)
    assert hashlib.sha256(data_a).digest() != hashlib.sha256(data_b).digest()

    uid_a = init_upload(base, service, build, data_a, CHUNK)
    uid_b = init_upload(base, service, build, data_b, CHUNK)
    count = (size + CHUNK - 1) // CHUNK
    barrier = threading.Barrier(2, timeout=30)
    outcomes: dict[str, tuple[int, Any]] = {}
    thread_errors: list[BaseException] = []

    def worker(tag: str, uid: str, data: bytes) -> None:
        try:
            for seq in range(count):
                barrier.wait()
                part = data[seq * CHUNK : (seq + 1) * CHUNK]
                st, _, body = request(base, "POST", f"/api/uploads/{uid}/chunks/{seq}", raw=part)
                if st != 200:
                    raise RuntimeError(f"{tag} chunk {seq} -> {st}: {body}")
            barrier.wait()
            st, _, body = complete(base, uid)
            outcomes[tag] = (st, body)
        except BaseException as exc:  # noqa: BLE001
            thread_errors.append(exc)

    ta = threading.Thread(target=worker, args=("A", uid_a, data_a))
    tb = threading.Thread(target=worker, args=("B", uid_b, data_b))
    ta.start(); tb.start(); ta.join(60); tb.join(60)

    checks.expect(not thread_errors, "两个交错上传线程无异常",
                  "; ".join(map(str, thread_errors)))
    checks.expect(set(outcomes) == {"A", "B"}, "两份上报都完成核验")
    if set(outcomes) == {"A", "B"} and not thread_errors:
        st_a, comp_a = outcomes["A"]
        st_b, comp_b = outcomes["B"]
        res_a = comp_a.get("result")
        res_b = comp_b.get("result")
        checks.expect(st_a == 200 and st_b == 200, "两次 complete 均为 HTTP 200",
                      f"A={st_a}, B={st_b}")
        checks.expect(sorted([res_a, res_b]) == ["archived", "duplicate"],
                      "同组两份恰好一份 archived、一份 duplicate",
                      f"A={res_a}, B={res_b}")
        winner_tag = "A" if res_a == "archived" else "B"
        winner_uid = uid_a if winner_tag == "A" else uid_b
        winner_data = data_a if winner_tag == "A" else data_b
        loser_uid = uid_b if winner_tag == "A" else uid_a

        g = find_group(base, service, build)
        checks.expect(g is not None, "归档列表出现该服务/构建组")
        if g:
            checks.expect(g["canonical"]["id"] == winner_uid, "归档组 canonical 指向首份赢家")
            checks.expect(g["canonical"]["sha256"] == hashlib.sha256(winner_data).hexdigest(),
                          "canonical SHA-256 与赢家字节一致")
            checks.expect([d["id"] for d in g["duplicates"]] == [loser_uid],
                          "另一份登记为同组重复")
            checks.expect(g["record_count"] == 2, "组内记录数为 2")

        raw_status, raw_bytes = raw_download(base, winner_uid)
        checks.expect(raw_status == 200 and raw_bytes == winner_data,
                      "首份转储可下载且字节逐位一致",
                      f"status={raw_status}, bytes={len(raw_bytes) if raw_bytes else 0}")
        dup_status, _ = raw_download(base, loser_uid)
        checks.expect(dup_status == 409, "重复件下载被拒绝（409）", f"status={dup_status}")

    # ---- 场景 2：另一个服务的大转储传到一半断开，额度归还 ----
    svc2, bld2 = "auth-core", f"e2e-disconnect-{ts}"
    size2 = 1_500_000
    data2 = blob(size2, 3003)
    cs2 = 65_536
    uid2 = init_upload(base, svc2, bld2, data2, cs2)
    sent_seqs = list(range(8))  # 8 段 = 512 KiB，约三分之一
    send_all(base, uid2, data2, cs2, seqs=range(8), delay=0.01)
    q_mid = get_quota(base)
    checks.expect(q_mid["reserved_bytes"] >= 8 * cs2 - 1,
                  "半途时预留字节随已收分段增长",
                  f"reserved={q_mid['reserved_bytes']}")

    st, _, ab = request(base, "POST", f"/api/uploads/{uid2}/abort",
                        json_body={"reason": "e2e_mid_disconnect"})
    checks.expect(st == 200 and ab["status"] == "aborted", "断开接口将会话置为 aborted")
    q_after = get_quota(base)
    checks.expect(q_after["reserved_bytes"] == 0,
                  "断开后未入档暂存全部归还（预留=0）",
                  f"reserved={q_after['reserved_bytes']}")
    st, _, status_body = request(base, "GET", f"/api/uploads/{uid2}")
    checks.expect(status_body["status"] == "aborted", "状态查询确认会话已断开")
    # 暂存目录在服务端被删除（通过后续分段 409 侧面验证）
    st, _, _ = request(base, "POST", f"/api/uploads/{uid2}/chunks/8",
                       raw=data2[8 * cs2 : 9 * cs2])
    checks.expect(st == 409, "断开后迟到分段被拒绝（409）")

    return checks.summary()


def raw_download(base: str, did: str) -> tuple[int, bytes]:
    req = urllib.request.Request(base.rstrip("/") + f"/api/dumps/{did}/download")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def mode_quota(base: str) -> int:
    checks = Checks("额度场景：慢传半途占位 / 跨服务先入档 / 途中退回 / 取走恢复")
    q0 = get_quota(base)
    limit = q0["limit_bytes"]
    # 本脚本的分段算术（A 80k / B 40k / 每段 10k）按 100000 上限设计，
    # 与 tests/test_archive.py 的同名场景一致。
    checks.expect(limit == 100_000, "小额度服务器上限为 100000 字节", f"limit={limit}")
    if limit != 100_000:
        return checks.summary()

    cs = 10_000
    ts = int(time.time())
    a_svc, a_bld = "pay-gateway", f"e2e-quota-slow-{ts}"
    b_svc, b_bld = "auth-core", f"e2e-quota-fast-{ts}"
    data_a = blob(80_000, 4040)   # A 声明 80k（8 段）
    data_b = blob(40_000, 5050)   # B 声明 40k（4 段）

    uid_a = init_upload(base, a_svc, a_bld, data_a, cs)
    send_all(base, uid_a, data_a, cs, seqs=range(5))  # A 停在 50k
    q = get_quota(base)
    checks.expect(q["reserved_bytes"] == 50_000 and q["stored_bytes"] == 0,
                  "A 半途暂存 50k 计入预留", f"quota={q}")
    request(base, "POST", f"/api/uploads/{uid_a}/pause")

    # B 准入：0 + 50k + 40k = 90k <= 120k
    uid_b = init_upload(base, b_svc, b_bld, data_b, cs)
    send_all(base, uid_b, data_b, cs)
    st, _, comp_b = complete(base, uid_b)
    checks.expect(st == 200 and comp_b["result"] == "archived",
                  "B（另一服务）有足够空间先核验入档", f"status={st}, comp={comp_b}")
    q = get_quota(base)
    checks.expect(q["stored_bytes"] == 40_000 and q["reserved_bytes"] == 50_000,
                  "入档后实存 40k、A 预留仍 50k 分开记账", f"quota={q}")
    checks.expect(q["available_bytes"] == 10_000, "可用=10k（100k 上限 - 40k 实存 - 50k 预留）",
                  f"available={q['available_bytes']}")

    request(base, "POST", f"/api/uploads/{uid_a}/resume")
    st, _, r5 = request(base, "POST", f"/api/uploads/{uid_a}/chunks/5",
                        raw=data_a[50_000:60_000])
    checks.expect(st == 200, "A 第 6 段恰好把占用推到 100k，仍被接受", f"status={st}")
    st, _, r6 = request(base, "POST", f"/api/uploads/{uid_a}/chunks/6",
                       raw=data_a[60_000:70_000])
    checks.expect(st == 413 and r6.get("error") == "quota_exceeded",
                  "A 第 7 段在接收途中被额度退回（413）",
                  f"status={st}, body={r6}")
    if st == 413:
        checks.expect(r6["details"]["stage"] == "chunk" and r6["details"]["seq"] == 6,
                      "退回明细标注 stage=chunk/seq=6")
        checks.expect(r6["quota"]["used_bytes"] == 100_000,
                      "退回响应回带额度快照 used=100k")
    st, _, sa = request(base, "GET", f"/api/uploads/{uid_a}")
    checks.expect(sa["received_bytes"] == 60_000, "被拒段未计入，A 保留 60k 已收")

    # 值班员取走 B → 释放 40k
    st, _, pk = request(base, "POST", f"/api/dumps/{uid_b}/pickup")
    checks.expect(st == 200 and pk["quota"]["stored_bytes"] == 0,
                  "确认取走 B 后实存归零", f"status={st}")

    st, _, _ = request(base, "POST", f"/api/uploads/{uid_a}/chunks/6",
                       raw=data_a[60_000:70_000])
    checks.expect(st == 200, "空间释放后 A 重试被退段成功")
    st, _, _ = request(base, "POST", f"/api/uploads/{uid_a}/chunks/7",
                       raw=data_a[70_000:80_000])
    checks.expect(st == 200, "A 最后一段发送成功")
    st, _, comp_a = complete(base, uid_a)
    checks.expect(st == 200 and comp_a["result"] == "archived",
                  "A 最终核验入档", f"status={st}, result={comp_a.get('result')}")
    q = get_quota(base)
    checks.expect(q["stored_bytes"] == 80_000 and q["reserved_bytes"] == 0,
                  "最终实存 80k、预留 0", f"quota={q}")

    # 开传退回：200k 声明 > 80k 实存 + 上限
    st, _, big = request(
        base, "POST", "/api/uploads",
        json_body={"service": "auth-core", "build": f"e2e-init-reject-{ts}",
                   "size": 200_000, "sha256": "a" * 64, "chunk_size": cs},
    )
    checks.expect(st == 413 and big.get("error") == "quota_exceeded"
                  and big["details"]["stage"] == "init",
                  "新上报在开传预检时被退回（stage=init）", f"status={st}")

    return checks.summary()


def mode_sparse(base: str) -> int:
    """稀疏上报：逻辑大小远超额度 + 末尾空洞；空洞标记、占额、核验与下载一致。"""
    checks = Checks("稀疏上报：末尾空洞 + 逻辑大小超额度 + 空洞/数据不可互换")
    q0 = get_quota(base)
    limit = q0["limit_bytes"]
    ts = int(time.time())
    service, build = "pay-gateway", f"e2e-sparse-{ts}"

    # 逻辑 4 MiB（64 段 64KiB），只在头 n 段有数据，其余（含末段）全为空洞。
    # n 按当前可用额度自适应，保证“逻辑大小超额度但数据段放得下”。
    size = 4 * 1024 * 1024
    avail = max(0, limit - q0["used_bytes"])
    n_data = max(1, min(4, int(avail) // SPARSE_CS))
    if n_data * SPARSE_CS > avail:
        checks.expect(False, "当前可用额度不足一个 64KiB 数据段，无法执行稀疏演练",
                      f"available={avail}")
        return checks.summary()
    data = sparse_blob(size, [(0, n_data * SPARSE_CS)], seed=9001)
    sha = hashlib.sha256(data).hexdigest()
    assert len(data) == size
    stored_before = q0["stored_bytes"]

    uid = sparse_init(base, service, build, size, sha)
    status, _, st0 = request(base, "GET", f"/api/uploads/{uid}")
    checks.expect(status == 200 and st0["sparse"] and st0["chunk_size"] == SPARSE_CS,
                  "稀疏会话建立：固定 64KiB 分段", f"chunk_size={st0.get('chunk_size')}")
    checks.expect(st0["chunk_count"] == size // SPARSE_CS,
                  "逻辑 4MiB 切成 64 段", f"count={st0.get('chunk_count')}")
    checks.expect(size > limit,
                  "稀疏件逻辑大小超过额度上限", f"size={size}, limit={limit}")

    # 随传随报：n_data 个数据段 + 其余空洞
    for seq in range(n_data):
        status, _, body = put_chunk(base, uid, seq, data[seq * SPARSE_CS : (seq + 1) * SPARSE_CS])
        if status != 200:
            raise RuntimeError(f"chunk {seq} 失败 {status}: {body}")
    for seq in range(n_data, 64):
        status, _, body = put_hole(base, uid, seq)
        if status != 200:
            raise RuntimeError(f"hole {seq} 失败 {status}: {body}")

    st = request(base, "GET", f"/api/uploads/{uid}")[2]
    q = get_quota(base)
    checks.expect(st["received_bytes"] == n_data * SPARSE_CS,
                  "进度按逻辑覆盖推进，正文只收数据段",
                  f"received={st['received_bytes']}, data_seqs={n_data}")
    checks.expect(st["hole_seq_count"] == 64 - n_data and
                  st["hole_bytes"] == size - n_data * SPARSE_CS,
                  "其余段登记为空洞", f"holes={st['hole_seq_count']}")
    checks.expect(q["reserved_bytes"] == n_data * SPARSE_CS,
                  "预留额度只计数据段，逻辑 4MiB 不占额",
                  f"reserved={q['reserved_bytes']}, limit={limit}")

    # 空洞与数据不可互换
    status, _, body = put_chunk(base, uid, n_data, data[n_data * SPARSE_CS : (n_data + 1) * SPARSE_CS])
    checks.expect(status == 409 and body.get("error") == "chunk_kind_conflict",
                  "已报空洞的段不能改发数据段（409）", f"status={status}")
    status, _, body = put_hole(base, uid, 0)
    checks.expect(status == 409 and body.get("error") == "chunk_kind_conflict",
                  "已收数据的段不能改判空洞（409）", f"status={status}")
    # 同号重报空洞幂等、不重复计额度
    put_hole(base, uid, n_data + 1)
    q_again = get_quota(base)
    checks.expect(q_again["reserved_bytes"] == q["reserved_bytes"],
                  "同号空洞重报不重复计额度", f"reserved={q_again['reserved_bytes']}")

    status, _, comp = complete(base, uid)
    checks.expect(status == 200 and comp["result"] == "archived",
                  "末尾空洞的稀疏转储核验入档（空洞按零值算 SHA-256）",
                  f"status={status}, result={comp.get('result')}")
    dump = comp.get("dump") or {}
    checks.expect(dump.get("size") == size and dump.get("charged_bytes") == n_data * SPARSE_CS,
                  "归档逻辑大小 4MiB、占用按数据段", f"dump={dump}")
    q = get_quota(base)
    checks.expect(q["stored_bytes"] - stored_before == n_data * SPARSE_CS,
                  "入档后实存只按数据段计", f"stored={q['stored_bytes']} (before={stored_before})")

    status, raw = raw_download(base, uid)
    checks.expect(status == 200 and len(raw) == size and raw == data,
                  "下载取得完整逻辑字节且与源文件逐位一致（空洞为 0）",
                  f"status={status}, bytes={len(raw) if raw else 0}")

    # 取走按占额归还
    status, _, pk = request(base, "POST", f"/api/dumps/{uid}/pickup")
    checks.expect(status == 200 and get_quota(base)["stored_bytes"] == stored_before,
                  "取走后按数据段占额归还", f"status={status}")

    # 数据段放不下：全数据段稀疏件可开传（逻辑大小不参与准入），
    # 但数据段受逐段额度约束，应在途中被退回；退回保留已收进度，可暂停后续传。
    service2, build2 = "auth-core", f"e2e-sparse-over-{ts}"
    big = sparse_blob(2 * 1024 * 1024, [(0, 2 * 1024 * 1024)], seed=9002)
    uid2 = sparse_init(base, service2, build2, len(big), hashlib.sha256(big).hexdigest())
    st2 = request(base, "GET", f"/api/uploads/{uid2}")[2]
    checks.expect(st2["chunk_size"] == SPARSE_CS,
                  "全数据段稀疏件也可开传（逻辑大小不参与准入）", f"chunk_size={st2['chunk_size']}")
    accepted = 0
    bounced = None
    for seq in range(4):
        status, _, body = put_chunk(base, uid2, seq, big[seq * SPARSE_CS : (seq + 1) * SPARSE_CS])
        if status == 200:
            accepted += 1
        else:
            bounced = (status, body, seq)
            break
    if bounced is not None:
        checks.expect(bounced[0] == 413 and bounced[1].get("error") == "quota_exceeded"
                      and bounced[1]["details"].get("stage") == "chunk",
                      "数据段总长放不下时在接收途中被退回（413）",
                      f"seq={bounced[2]}, status={bounced[0]}")
    else:
        checks.expect(False, "全数据段稀疏件未被额度挡住（额度可能过大，无法演练途中退回）",
                      f"accepted={accepted}")
    st2b = request(base, "GET", f"/api/uploads/{uid2}")[2]
    checks.expect(st2b["received_bytes"] == accepted * SPARSE_CS and st2b["status"] == "active",
                  "途中退回保留已收数据段进度", f"received={st2b['received_bytes']}")
    # 暂停 → 沿原会话继续（next_seq 从被退段开始）
    pr = request(base, "POST", f"/api/uploads/{uid2}/pause")[2]
    checks.expect(pr["status"] == "paused", "稀疏会话可暂停", f"status={pr.get('status')}")
    rr = request(base, "POST", f"/api/uploads/{uid2}/resume")[2]
    checks.expect(rr["status"] == "active" and rr["next_seq"] == accepted,
                  "继续后沿原会话从首个缺失段续传", f"next_seq={rr.get('next_seq')}")
    request(base, "POST", f"/api/uploads/{uid2}/abort", json_body={"reason": "e2e_sparse_cleanup"})
    st2c = request(base, "GET", f"/api/uploads/{uid2}")[2]
    checks.expect(st2c["status"] == "aborted",
                  "断开未完成稀疏会话并归还其暂存", f"status={st2c.get('status')}")
    q = get_quota(base)
    checks.expect(q["reserved_bytes"] == 0, "断开后该服务预留归零",
                  f"reserved={q['reserved_bytes']}")
    return checks.summary()


def mode_seedcheck(base: str) -> int:
    checks = Checks("内置样例播种校验")
    expected = [("pay-gateway", "v2.1.0-rc3"), ("auth-core", "v1.8.2")]
    for service, build in expected:
        g = find_group(base, service, build)
        checks.expect(g is not None, f"存在内置组 {service}/{build}")
        if not g or not g.get("canonical"):
            continue
        c = g["canonical"]
        checks.expect(c["state"] == "archived" and c["size"] == 128 * 1024,
                      f"{service} 首份样例已归档且 128KiB", f"state={c['state']} size={c['size']}")
        status, data = raw_download(base, c["id"])
        checks.expect(status == 200 and hashlib.sha256(data).hexdigest() == c["sha256"],
                      f"{service} 样例下载字节与 SHA-256 一致", f"status={status}")
    return checks.summary()


def main() -> int:
    parser = argparse.ArgumentParser(description="归档服务 HTTP 演练")
    parser.add_argument("mode", choices=["wait", "core", "quota", "sparse", "seedcheck", "all"])
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    parser.add_argument("--timeout", type=float, default=40.0)
    args = parser.parse_args()

    if args.mode == "wait":
        return mode_wait(args.base, args.timeout)
    if args.mode == "core":
        return mode_core(args.base)
    if args.mode == "quota":
        return mode_quota(args.base)
    if args.mode == "sparse":
        return mode_sparse(args.base)
    if args.mode == "seedcheck":
        return mode_seedcheck(args.base)
    rc = 0
    rc |= mode_core(args.base)
    rc |= mode_sparse(args.base)
    rc |= mode_seedcheck(args.base)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
