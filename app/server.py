"""Flask 应用：归档页 + 分段上传协议 + 下载/取走 API。"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    Response,
    jsonify,
    render_template,
    request,
    send_file,
)

from .catalog import SERVICE_CATALOG
from .config import Settings
from .storage import ApiError, Storage, human_bytes

logger = logging.getLogger("archive")


class ReaperThread(threading.Thread):
    """周期性回收超时未活动的会话，删除暂存并归还额度。"""

    def __init__(self, storage: Storage, interval: int) -> None:
        super().__init__(name="upload-reaper", daemon=True)
        self.storage = storage
        self.interval = max(5, interval)
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        # 启动后稍等，避免与种子/初始化抢资源
        if self._stop.wait(min(5, self.interval)):
            return
        while not self._stop.is_set():
            try:
                count = self.storage.reap_stale()
                if count:
                    logger.warning("reaper 回收 %s 个超时上传会话", count)
            except Exception:  # noqa: BLE001 - 后台线程不能退出
                logger.exception("reaper 扫描失败")
            self._stop.wait(self.interval)


def create_app(settings: Settings | None = None) -> Flask:
    settings = settings or Settings.from_env()
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).parent / "templates"),
        static_folder=str(Path(__file__).parent / "static"),
    )
    app.config["MAX_CONTENT_LENGTH"] = settings.max_request_bytes
    app.config["SETTINGS"] = settings

    storage = Storage(settings)
    app.extensions["storage"] = storage

    reaper: ReaperThread | None = None
    if settings.reaper_enabled:
        reaper = ReaperThread(storage, settings.reaper_interval_seconds)
        reaper.start()
        app.extensions["reaper"] = reaper

    # ----------------------------------------------------------- error handlers
    @app.errorhandler(ApiError)
    def _handle_api_error(err: ApiError):
        return jsonify({"error": err.code, "message": err.message, **err.payload}), err.status

    @app.errorhandler(413)
    def _handle_too_large(err):  # Flask MAX_CONTENT_LENGTH
        return (
            jsonify(
                {
                    "error": "request_body_too_large",
                    "message": "请求体超过服务端允许的最大分段/请求大小",
                }
            ),
            413,
        )

    @app.errorhandler(404)
    def _handle_404(err):
        if request.path.startswith("/api/"):
            return jsonify({"error": "not_found", "message": "接口或资源不存在"}), 404
        return (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<title>404 · 崩溃转储归档台</title></head>"
            "<body style='font-family:sans-serif;padding:48px;color:#172033'>"
            "<h1>404</h1><p>页面不存在。</p>"
            "<p><a href='/'>返回崩溃转储归档台</a></p></body></html>",
            404,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    @app.get("/favicon.ico")
    def favicon():
        return Response(status=204)

    @app.errorhandler(405)
    def _handle_405(err):
        return jsonify({"error": "method_not_allowed", "message": "请求方法不允许"}), 405

    @app.errorhandler(Exception)
    def _handle_500(err):  # noqa: ANN202
        logger.exception("未处理异常: %s", err)
        return jsonify({"error": "internal_error", "message": f"服务器内部错误: {err}"}), 500

    # --------------------------------------------------------------- page/meta
    @app.get("/")
    def index():
        return render_template(
            "index.html",
            services=SERVICE_CATALOG,
            default_chunk_size=settings.default_chunk_size,
            quota_limit=settings.quota_bytes,
            quota_limit_human=human_bytes(settings.quota_bytes),
            sparse_max_bytes=settings.sparse_max_bytes,
            sparse_max_human=human_bytes(settings.sparse_max_bytes),
            sparse_chunk_size=settings.sparse_chunk_size,
            sparse_chunk_human=human_bytes(settings.sparse_chunk_size),
        )

    @app.get("/healthz")
    def healthz():
        q = storage.quota()
        return jsonify(
            {
                "status": "ok",
                "time": time.time(),
                "quota": q,
                "service_count": len(SERVICE_CATALOG),
                "sparse": {
                    "max_logical_bytes": settings.sparse_max_bytes,
                    "chunk_bytes": settings.sparse_chunk_size,
                },
            }
        )

    @app.get("/api/services")
    def api_services():
        return jsonify({"services": SERVICE_CATALOG})

    @app.get("/api/quota")
    def api_quota():
        return jsonify(storage.quota())

    @app.get("/api/archive")
    def api_archive():
        return jsonify(storage.list_archive())

    # ------------------------------------------------------------- upload protocol
    def _json_body() -> dict[str, Any]:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError(400, "bad_json", "请求体必须是 JSON 对象")
        return data

    @app.post("/api/uploads")
    def api_upload_init():
        body = _json_body()
        status = storage.create_upload(
            service=body.get("service"),
            build=body.get("build"),
            size=body.get("size"),
            sha256=body.get("sha256"),
            chunk_size=body.get("chunk_size"),
            reporter=body.get("reporter") if isinstance(body.get("reporter"), str) else None,
            note=body.get("note") if isinstance(body.get("note"), str) else None,
            sparse=body.get("sparse", False),
            hole_seqs=body.get("hole_seqs"),
        )
        return jsonify(status), 201

    @app.post("/api/uploads/<uid>/chunks/<int:seq>")
    def api_chunk(uid: str, seq: int):
        data = request.get_data(cache=False)
        status = storage.put_chunk(uid, seq, data)
        return jsonify(status)

    @app.post("/api/uploads/<uid>/holes/<int:seq>")
    def api_hole(uid: str, seq: int):
        # 稀疏上报：全零段只传空洞标记（无请求体）
        return jsonify(storage.put_hole(uid, seq))

    @app.get("/api/uploads/<uid>")
    def api_upload_status(uid: str):
        return jsonify(storage.upload_status(uid))

    @app.post("/api/uploads/<uid>/complete")
    def api_upload_complete(uid: str):
        return jsonify(storage.complete_upload(uid))

    @app.post("/api/uploads/<uid>/pause")
    def api_upload_pause(uid: str):
        return jsonify(storage.set_paused(uid, True))

    @app.post("/api/uploads/<uid>/resume")
    def api_upload_resume(uid: str):
        return jsonify(storage.set_paused(uid, False))

    @app.post("/api/uploads/<uid>/heartbeat")
    def api_upload_heartbeat(uid: str):
        return jsonify(storage.heartbeat(uid))

    @app.post("/api/uploads/<uid>/abort")
    def api_upload_abort(uid: str):
        body = request.get_json(silent=True) or {}
        reason = body.get("reason") if isinstance(body, dict) else None
        return jsonify(storage.abort_upload(uid, reason or "client_disconnect"))

    # ----------------------------------------------------------------- delivery
    @app.get("/api/dumps/<did>/download")
    def api_dump_download(did: str):
        row, path = storage.downloadable_path(did)
        filename = f"{row['service']}-{row['build']}-{did[:8]}.dump"
        resp: Response = send_file(
            str(path),
            as_attachment=True,
            download_name=filename,
            mimetype="application/octet-stream",
        )
        resp.headers["X-Dump-Id"] = did
        resp.headers["X-SHA256"] = row["sha256"]
        resp.headers["X-Content-Size"] = str(row["size"])
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/dumps/<did>/pickup")
    def api_dump_pickup(did: str):
        return jsonify(storage.pickup_dump(did))

    @app.get("/api/dumps/<did>")
    def api_dump_detail(did: str):
        row = storage._get_dump_row(did)  # noqa: SLF001
        if row is None:
            raise ApiError(404, "dump_not_found", f"转储不存在: {did}")
        return jsonify(storage._dump_dict(row))  # noqa: SLF001

    @app.teardown_appcontext
    def _close_storage(exc):  # noqa: ANN001
        #  gunicorn 长驻进程下不在每个请求关闭；仅在应用上下文销毁时无操作
        return None

    return app
