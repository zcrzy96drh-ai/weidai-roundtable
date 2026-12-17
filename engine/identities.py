"""
模型身份与 Token 估算（审计修复#23：从 server.py 拆出）
"""
import os
import time
from pathlib import Path


def _bundled_tiktoken_cache(base=None) -> str:
    """F13：随包内置的 tiktoken 缓存目录（存在才返回，否则空串）。

    背景：`tiktoken.get_encoding` 首次调用会**联网**下载 BPE 表
    （openaipublic.blob.core.windows.net）——在访问不了该主机的网络下，
    副本首启要卡约 40 秒，且失败后**每次启动都会重试**（Docker 真机验证实测）。
    打包中心把缓存随包放在 `data/tiktoken-cache/`；此处优先使用它。
    母平台/开发机无该目录 → 行为完全不变。base 参数仅供测试注入。
    """
    root = Path(base) if base else Path(__file__).resolve().parent.parent
    d = root / "data" / "tiktoken-cache"
    return str(d) if d.is_dir() else ""


_tt_cache = _bundled_tiktoken_cache()
if _tt_cache:
    os.environ.setdefault("TIKTOKEN_CACHE_DIR", _tt_cache)

try:
    import tiktoken
    _enc = tiktoken.get_encoding("cl100k_base")
    def estimate_tokens(text: str) -> int:
        return len(_enc.encode(text))
except Exception:
    def estimate_tokens(text: str) -> int:
        return max(1, len(text) // 4)


_identities_cache = None
_identities_cache_ts = 0.0
_IDENTITIES_CACHE_TTL = 5.0


def get_identities() -> dict:
    """返回所有可用模型的显示身份（含自定义名称），带 5 秒 TTL 缓存。"""
    global _identities_cache, _identities_cache_ts
    now = time.time()
    if _identities_cache is not None and now - _identities_cache_ts < _IDENTITIES_CACHE_TTL:
        return _identities_cache

    from config.settings import load_model_configs
    identities = {}
    load_failed = False
    try:
        configs = load_model_configs()
        for c in configs:
            # 2026-10-13（P1-29）：直接下标在旧库缺列时抛 KeyError，会被下面的
            # 宽 except 吞成「身份表构建失败」——结果是前端一个模型都不显示。
            identities[c["id"]] = {
                "brand": c.get("display_name") or c["id"],
                "icon": c.get("icon") or "🤖",
                "color": c.get("color") or "#6B7280",
                "specialty": c.get("specialty", ""),
            }
    except Exception as e:
        # F-6 修复：加载失败留痕且**不缓存**残缺结果——残缺进 5s 缓存会让
        # 刚修好的配置 5 秒内不可用，调用方按 [backend] 索引还会 KeyError
        load_failed = True
        print(f"[identities] 模型身份加载失败（本次不缓存，5s 内重试）: {str(e)[:120]}")
    # 确保 moderator（主持人语义字）始终存在
    identities.setdefault("moderator", {"brand": "主持人", "icon": "🎤", "color": "#E8A850",
                          "specialty": "讨论引导与质量控制（身份匿名）"})
    if not load_failed:
        _identities_cache = identities
        _identities_cache_ts = now
    return identities


def invalidate_identities_cache():
    """管理后台更新模型配置后调用，使身份缓存立即失效。"""
    global _identities_cache, _identities_cache_ts
    _identities_cache = None
    _identities_cache_ts = 0.0


def storage_name(name: str) -> str:
    """N6：落库时用哪个标识。母平台：真名原样写入（无匿名开关），恒等映射。"""
    return name or ""
