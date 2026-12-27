"""CDN 优选的静态配置：域名、测速地址、DNS 来源与 hosts 标记。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


# ============== 基础配置 ==============

#: 打包版 exe 所在目录，或开发版仓库根目录（本文件位于 functions/web_tool/cdn_optimizer/config.py）。
_PROJECT_ROOT = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[3]
)

#: cfst 工具目录候选：优先独立资源目录，再回退到包内目录与旧版目录。
_WEB_TOOL_DIR = Path(__file__).resolve().parents[1]
_CFST_DIR_CANDIDATES = (
    _PROJECT_ROOT / "resources" / "cfst",
    _WEB_TOOL_DIR / "cfst",
    _PROJECT_ROOT / "resources" / "llc_babel" / "CFST",
)

#: Cloudflare 下载 CDN 域名；优选得到的同一个 IP 会写入全部域名。
CF_DOMAINS = (
    "download.limbuscompanycdn.org",
    "downloadcommon.limbuscompanycdn.org",
    "downloadfmod.limbuscompanycdn.org",
)

#: 下载测速地址备选；单个地址失败或速度为 0 时按顺序切换。
CF_TEST_URLS = (
    "https://cf.xiu2.xyz/url",
    "https://speed.cloudflare.com/__down?bytes=25000000",
    "https://speed.cloudflare.com/__down?bytes=10000000",
)

#: 当 cfst 自带的 ip.txt 缺失时补写的精简 Cloudflare IP 段。
CF_DEFAULT_IP_RANGES = (
    "173.245.48.0/20",
    "103.21.244.0/22",
    "103.22.200.0/22",
    "103.31.4.0/22",
    "141.101.64.0/18",
    "108.162.192.0/18",
    "190.93.240.0/20",
    "188.114.96.0/20",
    "197.234.240.0/22",
    "198.41.128.0/17",
    "162.158.0.0/15",
    "104.16.0.0/13",
    "104.24.0.0/14",
    "172.64.0.0/13",
    "131.0.72.0/22",
)

#: CloudFront API 端点配置，probe_url 用于 HTTPS 探针的 Host 与请求路径。
CFRONT_ENDPOINTS = {
    "www": {
        "domain": "www.limbuscompanyapi.com",
        "probe_url": "https://www.limbuscompanyapi.com/",
    },
    "notice": {
        "domain": "notice.limbuscompanyapi.com",
        "probe_url": "https://notice.limbuscompanyapi.com/",
    },
}

#: 常用 CloudFront IP 段；DNS 解析全部失败时从中随机抽样作为候选。
CFRONT_IP_RANGES = (
    "13.32.0.0/15",
    "13.224.0.0/14",
    "13.249.0.0/16",
    "18.64.0.0/14",
    "18.244.0.0/15",
    "52.84.0.0/15",
    "52.222.128.0/17",
    "54.182.0.0/16",
    "54.192.0.0/16",
    "54.230.0.0/16",
    "54.233.0.0/16",
    "54.239.128.0/18",
    "54.240.128.0/18",
    "64.252.64.0/18",
    "99.84.0.0/16",
    "99.86.0.0/16",
    "130.176.0.0/16",
    "143.204.0.0/16",
    "204.246.164.0/22",
    "204.246.168.0/22",
    "204.246.172.0/24",
    "204.246.173.0/24",
    "204.246.174.0/23",
    "204.246.176.0/20",
    "205.251.200.0/21",
    "205.251.208.0/20",
    "205.251.249.0/24",
    "205.251.250.0/23",
    "205.251.252.0/23",
    "205.251.254.0/24",
    "216.137.32.0/19",
    "223.71.71.0/25",
    "223.71.71.96/27",
)

#: DNS 解析来源；系统 DNS 与多个 DoH 并行聚合，单个失败不影响其它来源。
DOH_SOURCES = (
    {"name": "系统 DNS", "type": "system", "url": "", "timeout": 3.0},
    {
        "name": "阿里 DoH",
        "type": "doh",
        "url": "https://dns.alidns.com/resolve",
        "timeout": 3.0,
    },
    {
        "name": "DNSPod DoH",
        "type": "doh",
        "url": "https://doh.pub/dns-query",
        "timeout": 3.0,
    },
    {
        "name": "360 DoH",
        "type": "doh",
        "url": "https://doh.360.cn/resolve",
        "timeout": 3.0,
    },
)

#: 写入系统 hosts 时使用的受管区块标记。
HOSTS_MARKERS = {
    "cf": ("# START-OF-LLC-BABEL-CF", "# END-OF-LLC-BABEL-CF"),
    "amazon": ("# START-OF-LLC-BABEL-AMAZON", "# END-OF-LLC-BABEL-AMAZON"),
}

DEFAULT_MAX_CANDIDATES = 24
DEFAULT_FINALIST_COUNT = 5
DEFAULT_FINAL_ATTEMPTS = 3
DEFAULT_PROBE_TIMEOUT = 4.0
DEFAULT_MAX_CONCURRENCY = 6
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
