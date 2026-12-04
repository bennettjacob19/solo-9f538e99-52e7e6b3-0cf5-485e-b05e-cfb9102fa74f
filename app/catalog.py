"""两个内置服务的样例目录（网页下拉、种子数据、文档共用）。"""
from __future__ import annotations

SERVICE_CATALOG: list[dict[str, object]] = [
    {
        "slug": "pay-gateway",
        "label": "支付网关",
        "description": "支付链路网关：订单、扣款、回调与对账",
        "suggested_builds": ["v2.1.0-rc3", "v2.1.0", "hotfix-20261120"],
        "seed_build": "v2.1.0-rc3",
        "seed_variant": "pay",
    },
    {
        "slug": "auth-core",
        "label": "认证服务",
        "description": "统一登录、令牌签发与鉴权核心",
        "suggested_builds": ["v1.8.2", "v1.9.0-beta1", "hotfix-20261128"],
        "seed_build": "v1.8.2",
        "seed_variant": "auth",
    },
]

SERVICE_LABELS: dict[str, str] = {
    str(item["slug"]): str(item["label"]) for item in SERVICE_CATALOG
}


def service_label(slug: str) -> str:
    return SERVICE_LABELS.get(slug, slug)
