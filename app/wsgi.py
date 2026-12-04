"""gunicorn / flask 入口：``gunicorn app.wsgi:app``。"""
from __future__ import annotations

from .config import Settings
from .server import create_app

settings = Settings.from_env()
app = create_app(settings)

if __name__ == "__main__":
    # 本地直跑：python -m app.wsgi
    app.run(host="0.0.0.0", port=8000, threaded=True)
