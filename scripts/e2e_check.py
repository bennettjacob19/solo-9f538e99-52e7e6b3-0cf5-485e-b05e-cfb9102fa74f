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
    parser.add_argument("mode", choices=["wait", "core", "quota", "seedcheck", "all"])
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    parser.add_argument("--timeout", type=float, default=40.0)
    args = parser.parse_args()

    if args.mode == "wait":
        return mode_wait(args.base, args.timeout)
    if args.mode == "core":
        return mode_core(args.base)
    if args.mode == "quota":
        return mode_quota(args.base)
    if args.mode == "seedcheck":
        return mode_seedcheck(args.base)
    rc = 0
    rc |= mode_core(args.base)
    rc |= mode_seedcheck(args.base)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
