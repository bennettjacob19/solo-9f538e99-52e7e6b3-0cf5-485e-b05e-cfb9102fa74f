"""归档账本与配额核算。

配额模型（与需求逐条对应）：

* ``limit_bytes``：正文容量上限（环境变量 ``BODY_QUOTA_BYTES``）。
* ``stored_bytes``（实存）：已核验、且仍在档案区等待值班员下载取走的首份转储字节。
  值班员确认取走后删除载荷，计入释放。
* ``reserved_bytes``（预留 / 在途暂存）：所有未结束上传会话已经落到暂存区的分段字节。
  分段一旦写入即占额度；会话完成归档时该字节转入 ``stored``（总量不变），
  被判重复 / 校验失败 / 主动断开 / 超时回收时删除暂存并归还。

开传（init）时用“当前实存 + 当前预留 + 本次声明总长度”做准入预检，超上限直接退回；
接收分段时逐段按真实占用复核，因此并发慢传导致超额时可以在接收途中退回。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .catalog import service_label
from .config import Settings

SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

ACTIVE_STATUSES = ("active", "paused")
TERMINAL_STATUSES = ("archived", "duplicate", "failed", "aborted")


class ApiError(Exception):
    """可直接翻译成 JSON 响应的业务错误。"""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.payload = payload or {}


def validate_slug(value: Any, field: str) -> str:
    if not isinstance(value, str) or not SLUG_RE.match(value):
        raise ApiError(
            400,
            "invalid_slug",
            f"{field} 只能包含字母、数字、点、下划线、连字符，且以字母或数字开头（最长 64）",
            {"field": field, "value": value if isinstance(value, str) else None},
        )
    if value in {".", ".."} or "/" in value or "\\" in value:
        raise ApiError(400, "invalid_slug", f"{field} 含非法路径字符")
    return value


def human_bytes(num: int) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{num} B"


SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    id              TEXT PRIMARY KEY,
    service         TEXT NOT NULL,
    build           TEXT NOT NULL,
    size            INTEGER NOT NULL,          -- 逻辑总长度（稀疏件为声明逻辑大小）
    sha256          TEXT NOT NULL,
    chunk_size      INTEGER NOT NULL,
    chunk_count     INTEGER NOT NULL,
    received_bytes  INTEGER NOT NULL DEFAULT 0, -- 实际上传的正文字节（空洞为 0）
    sparse          INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL,
    error           TEXT,
    reporter        TEXT,
    note            TEXT,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    last_chunk_at   REAL
);
CREATE TABLE IF NOT EXISTS chunks (
    upload_id   TEXT NOT NULL REFERENCES uploads(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    bytes       INTEGER NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'data',   -- data | hole
    PRIMARY KEY (upload_id, seq)
);
CREATE TABLE IF NOT EXISTS groups (
    service            TEXT NOT NULL,
    build              TEXT NOT NULL,
    canonical_dump_id  TEXT,
    claimed_at         REAL,
    PRIMARY KEY (service, build)
);
CREATE TABLE IF NOT EXISTS dumps (
    id            TEXT PRIMARY KEY,
    service       TEXT NOT NULL,
    build         TEXT NOT NULL,
    size          INTEGER NOT NULL,              -- 逻辑大小
    charged_bytes INTEGER,                       -- 额度占用（稀疏件为数据段字节；旧记录为 NULL 时按 size 计）
    sparse        INTEGER NOT NULL DEFAULT 0,
    sha256        TEXT NOT NULL,
    state         TEXT NOT NULL,              -- archived | duplicate | picked
    reporter      TEXT,
    note          TEXT,
    created_at    REAL NOT NULL,               -- 核验完成时间
    archived_at   REAL,
    downloaded_at REAL,
    picked_at     REAL
);
CREATE INDEX IF NOT EXISTS idx_dumps_group ON dumps(service, build);
CREATE INDEX IF NOT EXISTS idx_uploads_status ON uploads(status, updated_at);
"""


class Storage:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.data_dir = Path(settings.data_dir)
        self.archive_dir = self.data_dir / "archive"
        self.staging_dir = self.data_dir / "staging"
        self.db_path = self.data_dir / "archive.db"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self.db = sqlite3.connect(
            str(self.db_path), check_same_thread=False, isolation_level=None
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate_legacy()
        self.reconcile_files()

    def _migrate_legacy(self) -> None:
        """兼容旧数据卷：为既有库补上稀疏相关列，旧普通上报与旧归档照常可用。"""
        self._ensure_column("uploads", "sparse", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("chunks", "kind", "TEXT NOT NULL DEFAULT 'data'")
        self._ensure_column("dumps", "sparse", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("dumps", "charged_bytes", "INTEGER")

    def _ensure_column(self, table: str, column: str, decl: str) -> None:
        try:
            cols = {
                r["name"]
                for r in self.db.execute(f"PRAGMA table_info({table})").fetchall()
            }
        except sqlite3.Error:
            return
        if column not in cols:
            try:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            except sqlite3.Error:
                # 已经被另一进程/旧版本加上，忽略
                pass

    # ------------------------------------------------------------------ paths
    def upload_dir(self, uid: str) -> Path:
        return self.staging_dir / uid

    def part_path(self, uid: str, seq: int) -> Path:
        return self.upload_dir(uid) / "parts" / f"{seq:08d}.part"

    def assembled_path(self, uid: str) -> Path:
        return self.upload_dir(uid) / "assembled.bin"

    def archive_path(self, service: str, build: str, dump_id: str) -> Path:
        return self.archive_dir / service / build / f"{dump_id}.dump"

    # ------------------------------------------------------------------ quota
    def _quota_locked(self) -> dict[str, Any]:
        limit = self.s.quota_bytes
        # 稀疏件按已收数据段长度计占用（忽略磁盘块对齐）；旧记录无 charged_bytes 时按 size 计
        stored = self.db.execute(
            "SELECT COALESCE(SUM(COALESCE(charged_bytes, size)), 0) "
            "FROM dumps WHERE state='archived'"
        ).fetchone()[0]
        stored_logical = self.db.execute(
            "SELECT COALESCE(SUM(size), 0) FROM dumps WHERE state='archived'"
        ).fetchone()[0]
        reserved = self.db.execute(
            "SELECT COALESCE(SUM(received_bytes), 0) FROM uploads "
            "WHERE status IN ('active','paused')"
        ).fetchone()[0]
        # 在途会话声明的总长度（含尚未发送的分段），仅作展示/排障参考
        declared = self.db.execute(
            "SELECT COALESCE(SUM(size), 0) FROM uploads "
            "WHERE status IN ('active','paused')"
        ).fetchone()[0]
        used = int(stored) + int(reserved)
        return {
            "limit_bytes": int(limit),
            "stored_bytes": int(stored),
            "stored_logical_bytes": int(stored_logical),
            "reserved_bytes": int(reserved),
            "used_bytes": used,
            "available_bytes": max(0, int(limit) - used),
            "declared_inflight_bytes": int(declared),
            "limit_human": human_bytes(int(limit)),
            "stored_human": human_bytes(int(stored)),
            "stored_logical_human": human_bytes(int(stored_logical)),
            "reserved_human": human_bytes(int(reserved)),
            "available_human": human_bytes(max(0, int(limit) - used)),
        }

    def quota(self) -> dict[str, Any]:
        with self._lock:
            return self._quota_locked()

    # ----------------------------------------------------------------- helpers
    def _get_upload_row(self, uid: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM uploads WHERE id=?", (uid,)).fetchone()

    def _get_dump_row(self, did: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM dumps WHERE id=?", (did,)).fetchone()

    @staticmethod
    def _dump_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "service": row["service"],
            "service_label": service_label(row["service"]),
            "build": row["build"],
            "size": row["size"],
            "size_human": human_bytes(row["size"]),
            "sha256": row["sha256"],
            "state": row["state"],
            "sparse": bool(row["sparse"]),
            "charged_bytes": int(row["charged_bytes"]) if row["charged_bytes"] is not None else int(row["size"]),
            "charged_human": human_bytes(
                int(row["charged_bytes"]) if row["charged_bytes"] is not None else int(row["size"])
            ),
            "reporter": row["reporter"],
            "note": row["note"],
            "created_at": row["created_at"],
            "archived_at": row["archived_at"],
            "downloaded_at": row["downloaded_at"],
            "picked_at": row["picked_at"],
            "download_url": f"/api/dumps/{row['id']}/download"
            if row["state"] == "archived"
            else None,
        }

    def upload_status(self, uid: str) -> dict[str, Any]:
        with self._lock:
            row = self._get_upload_row(uid)
            if row is None:
                raise ApiError(404, "upload_not_found", f"上传会话不存在: {uid}")
            chunk_rows = self.db.execute(
                "SELECT seq, bytes, kind FROM chunks WHERE upload_id=? ORDER BY seq", (uid,)
            ).fetchall()
            seqs = [r["seq"] for r in chunk_rows]
            hole_rows = [r for r in chunk_rows if r["kind"] == "hole"]
            hole_seqs = [r["seq"] for r in hole_rows]
            hole_bytes = sum(int(r["bytes"]) for r in hole_rows)
            chunk_count = row["chunk_count"]
            received_set = set(seqs)
            missing = [s for s in range(chunk_count) if s not in received_set]
            sparse = bool(row["sparse"])
            received = int(row["received_bytes"])
            covered = received + hole_bytes
            return {
                "upload_id": uid,
                "service": row["service"],
                "service_label": service_label(row["service"]),
                "build": row["build"],
                "size": row["size"],
                "size_human": human_bytes(row["size"]),
                "sha256": row["sha256"],
                "chunk_size": row["chunk_size"],
                "chunk_count": chunk_count,
                "received_bytes": received,
                "covered_bytes": covered,
                "covered_human": human_bytes(covered),
                "data_seq_count": len(seqs) - len(hole_seqs),
                "received_seq_count": len(seqs),
                "hole_seq_count": len(hole_seqs),
                "hole_bytes": hole_bytes,
                "hole_seqs": hole_seqs,
                "next_seq": missing[0] if missing else chunk_count,
                "received_seqs": seqs,
                "missing_seqs": missing,
                "status": row["status"],
                "sparse": sparse,
                "error": row["error"],
                "reporter": row["reporter"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "quota": self._quota_locked(),
            }

    # -------------------------------------------------------------------- init
    def create_upload(
        self,
        service: Any,
        build: Any,
        size: Any,
        sha256: Any,
        chunk_size: Any = None,
        reporter: str | None = None,
        note: str | None = None,
        sparse: Any = False,
        hole_seqs: Any = None,
    ) -> dict[str, Any]:
        service = validate_slug(service, "service")
        build = validate_slug(build, "build")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise ApiError(400, "bad_size", "size 必须是正整数（先报总长度）")
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ApiError(400, "bad_sha256", "sha256 必须是 64 位小写十六进制")

        sparse = bool(sparse)
        if sparse:
            # 稀疏件固定 64 KiB 分段；单份逻辑大小不得超过配置上限（默认 64 MiB）
            if size > self.s.sparse_max_bytes:
                raise ApiError(
                    400,
                    "sparse_size_too_large",
                    f"稀疏上报的逻辑大小 {size} 超过上限 {self.s.sparse_max_bytes}",
                    payload={"details": {"size": size, "limit_bytes": self.s.sparse_max_bytes}},
                )
            chunk_size = self.s.sparse_chunk_size
        else:
            if chunk_size is None:
                chunk_size = self.s.default_chunk_size
            if not isinstance(chunk_size, int) or isinstance(chunk_size, bool):
                raise ApiError(400, "bad_chunk_size", "chunk_size 必须是正整数")
            if chunk_size < 1 or chunk_size > self.s.max_chunk_bytes:
                raise ApiError(
                    400,
                    "chunk_size_out_of_range",
                    f"chunk_size 需在 1..{self.s.max_chunk_bytes} 之间",
                )

        uid = uuid.uuid4().hex
        chunk_count = (size + chunk_size - 1) // chunk_size
        now = time.time()

        # 开传时可选择“批量申报空洞段”（也可以之后随传随报）
        declared_holes: set[int] = set()
        if hole_seqs is not None:
            if not isinstance(hole_seqs, (list, tuple)):
                raise ApiError(400, "bad_hole_seqs", "hole_seqs 必须是整数数组")
            if not sparse:
                raise ApiError(
                    400, "hole_requires_sparse", "只有稀疏上报可以在开传时申报空洞段"
                )
            for s in hole_seqs:
                if not isinstance(s, int) or isinstance(s, bool):
                    raise ApiError(400, "bad_hole_seqs", "hole_seqs 必须全部是整数")
                if s < 0 or s >= chunk_count:
                    raise ApiError(
                        400,
                        "bad_seq",
                        f"空洞段序号越界：seq={s}，合法范围 0..{chunk_count - 1}",
                    )
                declared_holes.add(s)

        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                q = self._quota_locked()
                # 普通件：按声明总长度预检；稀疏件：逻辑大小不是占用，按数据段逐段复核，
                # 因此“逻辑大小超额度但数据段放得下”仍允许开传。
                if (
                    not sparse
                    and q["stored_bytes"] + q["reserved_bytes"] + size > self.s.quota_bytes
                ):
                    self.db.execute("ROLLBACK")
                    raise ApiError(
                        413,
                        "quota_exceeded",
                        "容量不足：按声明总长度预检，本次上报无法开传",
                        payload={
                            "quota": q,
                            "details": {
                                "stage": "init",
                                "incoming_bytes": size,
                                "required_after_admission": q["used_bytes"] + size,
                                "limit_bytes": self.s.quota_bytes,
                            },
                        },
                    )
                self.db.execute(
                    """
                    INSERT INTO uploads (
                        id, service, build, size, sha256, chunk_size, chunk_count,
                        received_bytes, sparse, status, reporter, note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 'active', ?, ?, ?, ?)
                    """,
                    (
                        uid, service, build, size, sha256, chunk_size, chunk_count,
                        1 if sparse else 0, reporter, note, now, now,
                    ),
                )
                for seq in sorted(declared_holes):
                    expected = min(chunk_size, size - seq * chunk_size)
                    self.db.execute(
                        "INSERT INTO chunks (upload_id, seq, bytes, kind) "
                        "VALUES (?, ?, ?, 'hole')",
                        (uid, seq, expected),
                    )
                self.db.execute("COMMIT")
            except ApiError:
                raise
            except Exception:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        (self.upload_dir(uid) / "parts").mkdir(parents=True, exist_ok=True)
        return self.upload_status(uid)


    # ------------------------------------------------------------------ chunk
    def put_chunk(self, uid: str, seq: Any, data: bytes) -> dict[str, Any]:
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise ApiError(400, "bad_seq", "分段序号必须是整数")
        if not isinstance(data, (bytes, bytearray)):
            raise ApiError(400, "bad_body", "分段请求体必须是二进制")
        data = bytes(data)
        n = len(data)
        if n == 0:
            raise ApiError(400, "empty_chunk", "分段不能为空")
        if n > self.s.max_chunk_bytes:
            raise ApiError(
                413,
                "chunk_too_large",
                f"单段 {n} 字节超过上限 {self.s.max_chunk_bytes}",
                payload={"details": {"seq": seq, "incoming_bytes": n}},
            )

        with self._lock:
            row = self._get_upload_row(uid)
            if row is None:
                raise ApiError(404, "upload_not_found", f"上传会话不存在: {uid}")
            if row["status"] in TERMINAL_STATUSES:
                raise ApiError(
                    409,
                    "upload_finished",
                    f"会话已结束（status={row['status']}），不能继续发送分段",
                    payload={"status": row["status"]},
                )
            sparse = bool(row["sparse"])
            chunk_count = row["chunk_count"]
            chunk_size = row["chunk_size"]
            size = row["size"]
            if seq < 0 or seq >= chunk_count:
                raise ApiError(
                    400,
                    "bad_seq",
                    f"分段序号越界：seq={seq}，合法范围 0..{chunk_count - 1}",
                )
            expected_len = min(chunk_size, size - seq * chunk_size)
            if n != expected_len:
                raise ApiError(
                    400,
                    "chunk_length_mismatch",
                    f"第 {seq} 段长度应为 {expected_len}，实际 {n}",
                    payload={"details": {"seq": seq, "expected": expected_len, "actual": n}},
                )

            existing = self.db.execute(
                "SELECT bytes, kind FROM chunks WHERE upload_id=? AND seq=?", (uid, seq)
            ).fetchone()
            if existing is not None and existing["kind"] != "data":
                raise ApiError(
                    409,
                    "chunk_kind_conflict",
                    f"第 {seq} 段已申报为空洞段，不能改发数据段（空洞与数据段不可互换）",
                    payload={"details": {"seq": seq, "existing_kind": existing["kind"]}},
                )
            if sparse and data == b"\x00" * n:
                raise ApiError(
                    400,
                    "zero_data_segment",
                    f"第 {seq} 段全为零值：稀疏上报请用空洞标记，不要发送零值数据段",
                    payload={"details": {"seq": seq, "hint": f"/api/uploads/{uid}/holes/{seq}"}},
                )

            if existing is not None:
                # 幂等重传：同序号同长度直接视为成功（断点续传/网络重试）
                if existing["bytes"] == n:
                    part = self.part_path(uid, seq)
                    if not part.exists():
                        self._write_part(uid, seq, data)
                    return self.upload_status(uid)
                raise ApiError(
                    409,
                    "chunk_conflict",
                    f"第 {seq} 段已以不同长度提交（{existing['bytes']} != {n}）",
                )

            now = time.time()
            self.db.execute("BEGIN IMMEDIATE")
            tmp_path: Path | None = None
            try:
                q = self._quota_locked()
                # 接收途中逐段复核：普通件按分段长度；稀疏件同样只按数据段长度计（空洞 0）
                if q["stored_bytes"] + q["reserved_bytes"] + n > self.s.quota_bytes:
                    self.db.execute("ROLLBACK")
                    raise ApiError(
                        413,
                        "quota_exceeded",
                        "接收途中容量不足：该分段被退回，已收分段仍保留，可暂停、重试或断开",
                        payload={
                            "quota": q,
                            "details": {
                                "stage": "chunk",
                                "seq": seq,
                                "incoming_bytes": n,
                                "used_before_chunk": q["used_bytes"],
                                "required_after_chunk": q["used_bytes"] + n,
                                "limit_bytes": self.s.quota_bytes,
                                "sparse": sparse,
                            },
                        },
                    )
                tmp_path = self._write_part(uid, seq, data, atomic_tmp=True)
                self.db.execute(
                    "INSERT INTO chunks (upload_id, seq, bytes, kind) "
                    "VALUES (?, ?, ?, 'data')",
                    (uid, seq, n),
                )
                self.db.execute(
                    """
                    UPDATE uploads
                       SET received_bytes = received_bytes + ?,
                           updated_at = ?,
                           last_chunk_at = ?,
                           status = 'active'
                     WHERE id = ?
                    """,
                    (n, now, now, uid),
                )
                self.db.execute("COMMIT")
            except ApiError:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
                raise
            except Exception:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
                raise
        return self.upload_status(uid)

    # ------------------------------------------------------------------- hole
    def put_hole(self, uid: str, seq: Any) -> dict[str, Any]:
        """稀疏上报：申报第 seq 段为空洞（全零段只传该标记，0 字节正文）。

        可以是开传时批量申报，也可以随传随报；同号重报幂等，不计额度、不重复计进度。
        已收数据段不能改判为空洞，反之亦然。
        """
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise ApiError(400, "bad_seq", "分段序号必须是整数")
        with self._lock:
            row = self._get_upload_row(uid)
            if row is None:
                raise ApiError(404, "upload_not_found", f"上传会话不存在: {uid}")
            if row["status"] in TERMINAL_STATUSES:
                raise ApiError(
                    409,
                    "upload_finished",
                    f"会话已结束（status={row['status']}），不能再申报空洞",
                    payload={"status": row["status"]},
                )
            if not row["sparse"]:
                raise ApiError(
                    400,
                    "hole_requires_sparse",
                    "普通上报不支持空洞标记；请以 sparse=true 开传",
                )
            chunk_count = row["chunk_count"]
            if seq < 0 or seq >= chunk_count:
                raise ApiError(
                    400,
                    "bad_seq",
                    f"空洞段序号越界：seq={seq}，合法范围 0..{chunk_count - 1}",
                )
            expected_len = min(row["chunk_size"], row["size"] - seq * row["chunk_size"])
            existing = self.db.execute(
                "SELECT bytes, kind FROM chunks WHERE upload_id=? AND seq=?", (uid, seq)
            ).fetchone()
            if existing is not None:
                if existing["kind"] != "hole":
                    raise ApiError(
                        409,
                        "chunk_kind_conflict",
                        f"第 {seq} 段已收到数据段，不能改判为空洞（空洞与数据段不可互换）",
                        payload={"details": {"seq": seq, "existing_kind": existing["kind"]}},
                    )
                return self.upload_status(uid)  # 同号重报：幂等

            now = time.time()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute(
                    "INSERT INTO chunks (upload_id, seq, bytes, kind) "
                    "VALUES (?, ?, ?, 'hole')",
                    (uid, seq, expected_len),
                )
                self.db.execute(
                    "UPDATE uploads SET updated_at=?, last_chunk_at=?, status='active' "
                    "WHERE id=?",
                    (now, now, uid),
                )
                self.db.execute("COMMIT")
            except Exception:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return self.upload_status(uid)


    def _write_part(
        self, uid: str, seq: int, data: bytes, atomic_tmp: bool = False
    ) -> Path | None:
        parts_dir = self.upload_dir(uid) / "parts"
        parts_dir.mkdir(parents=True, exist_ok=True)
        final = self.part_path(uid, seq)
        if atomic_tmp:
            tmp = parts_dir / f"{seq:08d}.part.tmp-{os.getpid()}-{threading.get_ident()}"
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, final)
            return tmp  # 注意：已 rename，返回的 tmp 路径仅用于异常清理（missing_ok）
        with open(final, "wb") as f:
            f.write(data)
        return None

    # ------------------------------------------------------------- pause etc.
    def set_paused(self, uid: str, paused: bool) -> dict[str, Any]:
        with self._lock:
            row = self._get_upload_row(uid)
            if row is None:
                raise ApiError(404, "upload_not_found", f"上传会话不存在: {uid}")
            if row["status"] in TERMINAL_STATUSES:
                raise ApiError(
                    409,
                    "upload_finished",
                    f"会话已结束（status={row['status']}）",
                )
            target = "paused" if paused else "active"
            # 暂停仅在 active->paused；恢复仅在 paused->active，重复调用幂等
            if row["status"] in ("active", "paused"):
                self.db.execute(
                    "UPDATE uploads SET status=?, updated_at=? WHERE id=?",
                    (target, time.time(), uid),
                )
            return self.upload_status(uid)

    def heartbeat(self, uid: str) -> dict[str, Any]:
        with self._lock:
            row = self._get_upload_row(uid)
            if row is None:
                raise ApiError(404, "upload_not_found", f"上传会话不存在: {uid}")
            if row["status"] in ACTIVE_STATUSES:
                self.db.execute(
                    "UPDATE uploads SET updated_at=? WHERE id=?", (time.time(), uid)
                )
            return self.upload_status(uid)

    def abort_upload(self, uid: str, reason: str = "client_disconnect") -> dict[str, Any]:
        with self._lock:
            row = self._get_upload_row(uid)
            if row is None:
                raise ApiError(404, "upload_not_found", f"上传会话不存在: {uid}")
            if row["status"] in TERMINAL_STATUSES:
                return self.upload_status(uid)
            now = time.time()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute(
                    "UPDATE uploads SET status='aborted', error=?, updated_at=? WHERE id=?",
                    (reason, now, uid),
                )
                self.db.execute("DELETE FROM chunks WHERE upload_id=?", (uid,))
                self.db.execute("COMMIT")
            except Exception:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            shutil.rmtree(self.upload_dir(uid), ignore_errors=True)
            return self.upload_status(uid)

    # -------------------------------------------------------------- complete
    def complete_upload(self, uid: str) -> dict[str, Any]:
        with self._lock:
            row = self._get_upload_row(uid)
            if row is None:
                raise ApiError(404, "upload_not_found", f"上传会话不存在: {uid}")
            if row["status"] == "archived":
                dump = self._get_dump_row(uid)
                return {
                    "upload_id": uid,
                    "result": "archived",
                    "idempotent": True,
                    "dump": self._dump_dict(dump) if dump else None,
                    "quota": self._quota_locked(),
                }
            if row["status"] == "duplicate":
                dump = self._get_dump_row(uid)
                return {
                    "upload_id": uid,
                    "result": "duplicate",
                    "idempotent": True,
                    "dump": self._dump_dict(dump) if dump else None,
                    "quota": self._quota_locked(),
                }
            if row["status"] in ("failed", "aborted"):
                raise ApiError(
                    409,
                    "upload_finished",
                    f"会话已结束（status={row['status']}），不能完成核验",
                    payload={"status": row["status"], "error": row["error"]},
                )

            size = row["size"]
            expected_sha = row["sha256"]
            chunk_count = row["chunk_count"]
            chunk_size = row["chunk_size"]
            sparse = bool(row["sparse"])
            declared_bytes = int(row["received_bytes"])

            chunk_rows = self.db.execute(
                "SELECT seq, bytes, kind FROM chunks WHERE upload_id=? ORDER BY seq", (uid,)
            ).fetchall()
            have = {r["seq"]: r for r in chunk_rows}
            missing = [s for s in range(chunk_count) if s not in have]
            if missing:
                raise ApiError(
                    409,
                    "chunks_missing",
                    f"还有 {len(missing)} 个分段未到齐，无法核验",
                    payload={"missing_seqs": missing[:50], "missing_count": len(missing)},
                )

            udir = self.upload_dir(uid)
            udir.mkdir(parents=True, exist_ok=True)
            assembled = self.assembled_path(uid)
            digest = hashlib.sha256()
            total = 0
            zero_block = b"\x00" * min(chunk_size, 1 << 20)
            try:
                with open(assembled, "wb") as out:
                    for seq in range(chunk_count):
                        entry = have[seq]
                        seg_len = min(chunk_size, size - seq * chunk_size)
                        if entry["kind"] == "hole":
                            # 空洞按零值写入摘要；落盘时用 seek 保留真正的稀疏空洞
                            remaining = seg_len
                            while remaining > 0:
                                take = min(len(zero_block), remaining)
                                digest.update(zero_block[:take])
                                remaining -= take
                            out.seek(seg_len, os.SEEK_CUR)
                            total += seg_len
                            continue
                        part = self.part_path(uid, seq)
                        if not part.exists():
                            raise ApiError(
                                409,
                                "part_file_missing",
                                f"第 {seq} 段数据文件丢失",
                                payload={"missing_seqs": [seq]},
                            )
                        with open(part, "rb") as src:
                            while True:
                                # 分块读取，避免大转储整体入内存
                                block = src.read(1 << 20)
                                if not block:
                                    break
                                digest.update(block)
                                out.write(block)
                                total += len(block)
                    # 末尾空洞不会因 seek 自动扩展文件长度，显式截断到声明逻辑大小
                    out.truncate(size)
            except ApiError:
                raise
            except OSError as exc:
                raise ApiError(500, "assemble_failed", f"拼装分段失败: {exc}") from exc


            actual_sha = digest.hexdigest()
            if total != size or actual_sha != expected_sha:
                self._mark_failed_locked(
                    uid,
                    f"核验未通过：size expected {size} got {total}; "
                    f"sha256 expected {expected_sha} got {actual_sha}",
                )
                shutil.rmtree(udir, ignore_errors=True)
                raise ApiError(
                    422,
                    "verify_failed",
                    "转储完整性核验未通过（长度或 SHA-256 不一致），暂存已释放",
                    payload={
                        "details": {
                            "expected_size": size,
                            "actual_size": total,
                            "expected_sha256": expected_sha,
                            "actual_sha256": actual_sha,
                        },
                        "quota": self._quota_locked(),
                    },
                )

            service = row["service"]
            build = row["build"]
            now = time.time()
            final_path = self.archive_path(service, build, uid)
            # 稀疏件按已收数据段长度计占用（忽略磁盘块对齐）；普通件按全长
            charged = declared_bytes if sparse else size

            self.db.execute("BEGIN IMMEDIATE")
            try:
                # 抢占组槽位：同一 (service, build) 只有第一个核验通过者成为 canonical
                cur = self.db.execute(
                    """
                    INSERT INTO groups (service, build, canonical_dump_id, claimed_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(service, build) DO NOTHING
                    """,
                    (service, build, uid, now),
                )
                won = cur.rowcount == 1
                group = self.db.execute(
                    "SELECT canonical_dump_id FROM groups WHERE service=? AND build=?",
                    (service, build),
                ).fetchone()
                canonical_id = group["canonical_dump_id"] if group else None

                if won:
                    final_path.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(assembled, final_path)
                    self.db.execute(
                        """
                        INSERT INTO dumps (
                            id, service, build, size, charged_bytes, sparse, sha256,
                            state, reporter, note, created_at, archived_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'archived', ?, ?, ?, ?)
                        """,
                        (
                            uid, service, build, size, charged, 1 if sparse else 0,
                            actual_sha, row["reporter"], row["note"], now, now,
                        ),
                    )
                    self.db.execute(
                        "UPDATE uploads SET status='archived', updated_at=? WHERE id=?",
                        (now, uid),
                    )
                    result = "archived"
                else:
                    # 同组已有首份：本件核验通过但只登记为重复，载荷不入档案、立即释放
                    assembled.unlink(missing_ok=True)
                    self.db.execute(
                        """
                        INSERT INTO dumps (
                            id, service, build, size, charged_bytes, sparse, sha256,
                            state, reporter, note, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'duplicate', ?, ?, ?)
                        """,
                        (
                            uid, service, build, size, charged, 1 if sparse else 0,
                            actual_sha, row["reporter"], row["note"], now,
                        ),
                    )
                    self.db.execute(
                        "UPDATE uploads SET status='duplicate', updated_at=? WHERE id=?",
                        (now, uid),
                    )
                    result = "duplicate"
                self.db.execute("COMMIT")
            except Exception:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

            shutil.rmtree(udir, ignore_errors=True)
            dump_row = self._get_dump_row(uid)
            return {
                "upload_id": uid,
                "result": result,
                "idempotent": False,
                "canonical_dump_id": canonical_id,
                "dump": self._dump_dict(dump_row) if dump_row else None,
                "quota": self.quota(),
            }

    def _mark_failed_locked(self, uid: str, error: str) -> None:
        now = time.time()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "UPDATE uploads SET status='failed', error=?, updated_at=? WHERE id=?",
                (error[:500], now, uid),
            )
            self.db.execute("DELETE FROM chunks WHERE upload_id=?", (uid,))
            self.db.execute("COMMIT")
        except Exception:
            try:
                self.db.execute("ROLLBACK")
            except sqlite3.Error:
                pass

    # ---------------------------------------------------------------- pickup
    def mark_downloaded(self, did: str) -> dict[str, Any]:
        with self._lock:
            row = self._get_dump_row(did)
            if row is None:
                raise ApiError(404, "dump_not_found", f"转储不存在: {did}")
            if row["state"] == "archived" and row["downloaded_at"] is None:
                self.db.execute(
                    "UPDATE dumps SET downloaded_at=? WHERE id=?", (time.time(), did)
                )
            return self._dump_dict(self._get_dump_row(did))

    def pickup_dump(self, did: str) -> dict[str, Any]:
        """值班员确认取走：删除档案载荷，释放实存额度；记录保留（含重复判定依据）。"""
        with self._lock:
            row = self._get_dump_row(did)
            if row is None:
                raise ApiError(404, "dump_not_found", f"转储不存在: {did}")
            if row["state"] == "duplicate":
                raise ApiError(
                    409,
                    "duplicate_not_deliverable",
                    "该件是同组重复件，不提供下载与取走；请取走首份归档转储",
                )
            if row["state"] == "picked":
                return {"dump": self._dump_dict(row), "quota": self._quota_locked(),
                        "idempotent": True}
            path = self.archive_path(row["service"], row["build"], did)
            if path.exists():
                path.unlink()
            self.db.execute(
                "UPDATE dumps SET state='picked', picked_at=? WHERE id=?",
                (time.time(), did),
            )
            dump = self._dump_dict(self._get_dump_row(did))
            return {"dump": dump, "quota": self._quota_locked(), "idempotent": False}

    def downloadable_path(self, did: str) -> tuple[sqlite3.Row, Path]:
        with self._lock:
            row = self._get_dump_row(did)
            if row is None:
                raise ApiError(404, "dump_not_found", f"转储不存在: {did}")
            if row["state"] == "duplicate":
                raise ApiError(
                    409,
                    "duplicate_not_deliverable",
                    "同组重复件不提供下载，仅首份核验通过的转储可交付",
                )
            if row["state"] == "picked":
                raise ApiError(
                    410,
                    "dump_already_picked",
                    "该首份转储已被值班员取走，档案空间已释放",
                )
            path = self.archive_path(row["service"], row["build"], did)
            if not path.exists():
                raise ApiError(500, "payload_missing", "账本显示归档但载荷文件缺失")
            self.mark_downloaded(did)
            return row, path

    # ----------------------------------------------------------------- listing
    def list_archive(self) -> dict[str, Any]:
        with self._lock:
            groups_rows = self.db.execute(
                "SELECT * FROM groups ORDER BY claimed_at DESC"
            ).fetchall()
            groups: list[dict[str, Any]] = []
            for g in groups_rows:
                dumps = self.db.execute(
                    "SELECT * FROM dumps WHERE service=? AND build=? ORDER BY created_at ASC",
                    (g["service"], g["build"]),
                ).fetchall()
                dump_dicts = [self._dump_dict(d) for d in dumps]
                canonical_id = g["canonical_dump_id"]
                canonical = next(
                    (d for d in dump_dicts if d["id"] == canonical_id), None
                )
                duplicates = [d for d in dump_dicts if d["state"] == "duplicate"]
                picked = canonical is not None and canonical["state"] == "picked"
                groups.append(
                    {
                        "service": g["service"],
                        "service_label": service_label(g["service"]),
                        "build": g["build"],
                        "claimed_at": g["claimed_at"],
                        "canonical": canonical,
                        "duplicates": duplicates,
                        "record_count": len(dump_dicts),
                        "picked": picked,
                        "anchor": f"group-{g['service']}-{g['build']}",
                    }
                )
            return {"quota": self._quota_locked(), "groups": groups}

    # ----------------------------------------------------------------- reaper
    def reap_stale(self, now: float | None = None, stale_seconds: int | None = None) -> int:
        now = time.time() if now is None else now
        stale = self.s.stale_seconds if stale_seconds is None else stale_seconds
        with self._lock:
            rows = self.db.execute(
                "SELECT id FROM uploads WHERE status IN ('active','paused') AND updated_at < ?",
                (now - stale,),
            ).fetchall()
            for r in rows:
                try:
                    self.abort_upload(r["id"], reason="stale_timeout")
                except ApiError:
                    pass
        return len(rows)

    def reconcile_files(self) -> None:
        """启动时清理：删除没有账本记录的归档/暂存残留（崩溃善后）。"""
        try:
            known_dumps = {
                r["id"]
                for r in self.db.execute("SELECT id FROM dumps").fetchall()
            }
            if self.archive_dir.exists():
                for path in self.archive_dir.rglob("*.dump"):
                    if path.stem not in known_dumps:
                        path.unlink(missing_ok=True)
            known_uploads = {
                r["id"]
                for r in self.db.execute("SELECT id FROM uploads").fetchall()
            }
            if self.staging_dir.exists():
                for child in self.staging_dir.iterdir():
                    if child.is_dir() and child.name not in known_uploads:
                        shutil.rmtree(child, ignore_errors=True)
        except sqlite3.Error:
            # 首次初始化时表可能刚建好，忽略对账错误
            pass

    def close(self) -> None:
        with self._lock:
            self.db.close()
