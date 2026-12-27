"""零协会 CDN 优选：分模块实现与前端/CLI 兼容导出。

子模块职责：
- ``config``：域名、测速地址、DNS 来源与 hosts 标记
- ``models``：结果数据模型
- ``common``：日志、IP 校验、SSL 上下文与进程清理
- ``cfst``：Cloudflare CDN（cfst.exe）测速
- ``dns``：CloudFront 候选 IP 与多来源 DNS 解析
- ``cloudfront``：CloudFront HTTPS 探针与优选
- ``hosts``：hosts 受管区块与备份还原
- ``elevation``：Windows UAC 自动提权执行 hosts 操作
- ``service``：后台任务服务与前端接口
- ``cli``：兼容旧版入口与命令行
"""

from __future__ import annotations

from .cfst import *  # noqa: F401,F403
from .cli import *  # noqa: F401,F403
from .cloudfront import *  # noqa: F401,F403
from .common import *  # noqa: F401,F403
from .config import *  # noqa: F401,F403
from .dns import *  # noqa: F401,F403
from .elevation import *  # noqa: F401,F403
from .hosts import *  # noqa: F401,F403
from .models import *  # noqa: F401,F403
from .service import *  # noqa: F401,F403

# 下划线开头的内部工具也按旧单文件入口保留，供测试与兼容调用。
from .common import (  # noqa: F401
    _call_callback,
    _decode_bytes,
    _emit_log,
    _is_public_ipv4,
    _is_valid_ip,
    _now_text,
    _resolve_cfst_dir,
    _safe_float,
    _safe_int,
    _stop_process,
    _unverified_ssl_context,
)
from .cli import _build_arg_parser  # noqa: F401
from .config import (  # noqa: F401
    _CFST_DIR_CANDIDATES,
    _PROJECT_ROOT,
)
from .hosts import (  # noqa: F401
    _atomic_write_bytes,
    _replace_managed_block,
)
from .service import _normalize_mode  # noqa: F401
