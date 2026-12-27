"""回归：零协会 CDN 优选分模块包的配置、测速、探针、hosts、服务与独立窗口。"""

import asyncio
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from functions.web_tool import cdn_optimizer as co
from functions.web_tool.cdn_optimizer import service as co_service


def check_modular_package_exports():
    package_dir = Path(co.__file__).resolve().parent
    assert Path(co.__file__).name == "__init__.py"
    assert package_dir.name == "cdn_optimizer"
    for module_name in (
        "config",
        "models",
        "common",
        "cfst",
        "dns",
        "cloudfront",
        "hosts",
        "service",
        "cli",
    ):
        module_path = package_dir / f"{module_name}.py"
        assert module_path.is_file(), f"缺少子模块: {module_path}"
        assert len(module_path.read_text(encoding="utf-8").splitlines()) < 1200
    from functions.web_tool.cdn_optimizer import config as co_config

    assert (co_config._PROJECT_ROOT / "functions").is_dir()
    assert co_config._CFST_DIR_CANDIDATES[0] == co_config._PROJECT_ROOT / "functions" / "web_tool" / "cfst"
    import ipaddress

    for cidr in co_config.CFRONT_IP_RANGES:
        ipaddress.ip_network(cidr)
    for name in (
        "CfstRunner",
        "DnsResolver",
        "CloudFrontProbe",
        "CloudFrontOptimizer",
        "HostsManager",
        "CdnOptimizerService",
        "BabelOptimizer",
        "get_cdn_config",
        "get_cdn_status",
        "get_cdn_logs",
        "start_cdn_optimization",
        "cancel_cdn_optimization",
        "apply_cdn_hosts",
        "restore_cdn_hosts",
        "get_cdn_hosts",
        "main",
    ):
        assert hasattr(co, name), f"缺少导出: {name}"


def check_unverified_ssl_policy():
    context = co._unverified_ssl_context()
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False
    package_dir = Path(co.__file__).resolve().parent
    for source_path in package_dir.glob("*.py"):
        source = source_path.read_text(encoding="utf-8")
        assert "CERT_REQUIRED" not in source, source_path.name
        assert "verify=True" not in source, source_path.name


def check_cfst_build_args_and_parse():
    with tempfile.TemporaryDirectory() as temp_dir:
        temp = Path(temp_dir)
        runner = co.CfstRunner(cfst_dir=temp)
        quick_args = runner.build_arguments(temp / "q.csv", quick_mode=True)
        assert "-dd" in quick_args
        assert "-o" in quick_args

        full_args = runner.build_arguments(
            temp / "f.csv",
            quick_mode=False,
            test_url="https://speed.example/url",
        )
        assert "-dn" in full_args and "-dt" in full_args
        assert "https://speed.example/url" in full_args

        csv_path = temp / "result.csv"
        csv_path.write_text(
            "地区码,下载速度(MB/s),平均延迟,丢包率,已接收,已发送,IP 地址\n"
            "HKG,1.40,136.68,0.00,2,2,162.159.141.158\n",
            encoding="utf-8-sig",
        )
        result = runner.parse_result(csv_path)
        assert result is not None
        assert result.ip == "162.159.141.158"
        assert result.region == "HKG"
        assert abs(result.download_mbps - 1.40) < 1e-6
        assert abs(result.avg_latency_ms - 136.68) < 1e-6


def check_cfst_switches_test_url():
    runner = co.CfstRunner(
        cfst_dir=tempfile.gettempdir(),
        test_urls=["https://one.invalid", "https://two.invalid"],
    )
    calls = []

    async def fake_single(**kwargs):
        calls.append(runner.test_url)
        if len(calls) == 1:
            return co.CfstResult("1.2.3.4", 10.0, 0.0, 0.0)
        return co.CfstResult("5.6.7.8", 20.0, 3.5, 0.0)

    async def scenario():
        with patch.object(runner, "ensure_cfst", return_value=True), patch.object(
            runner, "_run_single", side_effect=fake_single
        ):
            return await runner.run_async(quick_mode=False, timeout=1)

    result = asyncio.run(scenario())
    assert calls == ["https://one.invalid", "https://two.invalid"]
    assert result is not None and result.ip == "5.6.7.8"


def check_cfst_cancel_stops_early():
    runner = co.CfstRunner(cfst_dir=tempfile.gettempdir())
    cancel = threading.Event()
    cancel.set()
    result = asyncio.run(
        runner.run_async(quick_mode=False, cancel_event=cancel)
    )
    assert result is None


def check_doh_resolution_and_fallback():
    resolver = co.DnsResolver(
        sources=[
            {
                "name": "测试DoH",
                "type": "doh",
                "url": "https://doh.invalid/resolve",
                "timeout": 0.5,
            }
        ]
    )

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return (
                '{"Status": 0, "Answer": ['
                '{"type": 1, "data": "52.84.1.10"},'
                '{"type": 28, "data": "ignored"},'
                '{"type": 1, "data": "10.0.0.1"}]}'
            ).encode("utf-8")

    with patch("urllib.request.urlopen", return_value=FakeResponse()) as urlopen:
        ips = asyncio.run(resolver.resolve("www.limbuscompanyapi.com"))
    assert ips == ["52.84.1.10"]
    assert urlopen.call_args.kwargs["context"].verify_mode == ssl.CERT_NONE

    failing = co.DnsResolver(
        sources=[
            {
                "name": "失败DoH",
                "type": "doh",
                "url": "https://doh.invalid/resolve",
                "timeout": 0.5,
            }
        ],
        max_candidates=8,
    )
    with patch("urllib.request.urlopen", side_effect=OSError("offline")):
        fallback = asyncio.run(failing.resolve("www.limbuscompanyapi.com"))
    assert fallback and len(fallback) <= 8
    assert all(co._is_public_ipv4(ip) for ip in fallback)


def check_cloudfront_probe_success_and_error():
    class FakeReader:
        def __init__(self, payload):
            self.payload = payload

        async def read(self, _size):
            return self.payload

    class FakeWriter:
        def __init__(self):
            self.data = b""
            self.closed = False

        def write(self, data):
            self.data += data

        async def drain(self):
            return None

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

    writer = FakeWriter()
    payload = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"

    async def fake_open(*args, **kwargs):
        assert kwargs["server_hostname"] == "www.limbuscompanyapi.com"
        assert kwargs["ssl"].verify_mode == ssl.CERT_NONE
        return FakeReader(payload), writer

    probe = co.CloudFrontProbe(timeout=1.0)
    with patch("asyncio.open_connection", side_effect=fake_open):
        ok = asyncio.run(
            probe.probe(
                "www.limbuscompanyapi.com",
                "52.84.1.10",
                "https://www.limbuscompanyapi.com/",
            )
        )
    assert ok.success is True and ok.status_code == 200
    assert writer.closed is True
    assert b"Host: www.limbuscompanyapi.com" in writer.data

    async def fail_open(*args, **kwargs):
        raise OSError("refused")

    with patch("asyncio.open_connection", side_effect=fail_open):
        bad = asyncio.run(
            probe.probe(
                "www.limbuscompanyapi.com",
                "52.84.1.10",
                "https://www.limbuscompanyapi.com/",
            )
        )
    assert bad.success is False and "refused" in (bad.error or "")


def check_cloudfront_optimizer_median_selection():
    domain = "www.limbuscompanyapi.com"
    solver = co.DnsResolver(
        sources=[{"name": "空", "type": "system", "timeout": 0.1}],
        use_fallback=False,
    )
    solver.resolve = AsyncMock(return_value=["52.84.1.10", "52.84.1.20"])

    class FakeProbe:
        def __init__(self):
            self.calls = {}

        async def probe(self, probe_domain, ip, probe_url):
            count = self.calls.get(ip, 0) + 1
            self.calls[ip] = count
            if ip == "52.84.1.10":
                latency = 80.0 if count == 1 else 400.0
            else:
                latency = 70.0 if count == 1 else 72.0
            return co.ProbeResult(ip=ip, success=True, latency_ms=latency)

    optimizer = co.CloudFrontOptimizer(
        endpoints={
            "www": {
                "domain": domain,
                "probe_url": f"https://{domain}/",
            }
        },
        resolver=solver,
        probe=FakeProbe(),
        max_concurrency=2,
        finalist_count=2,
        final_attempts=2,
    )
    results = asyncio.run(optimizer.optimize_all())
    assert "www" in results
    assert results["www"].ip == "52.84.1.20"


def check_hosts_write_restore_and_cleanup():
    with tempfile.TemporaryDirectory() as temp_dir:
        temp = Path(temp_dir)
        hosts = temp / "hosts"
        backup = temp / "hosts.llcbabel.bak"
        original = "127.0.0.1 localhost\n"
        hosts.write_text(original, encoding="utf-8")
        manager = co.HostsManager(
            hosts_path=hosts,
            backup_path=backup,
            cf_domains=("download.limbuscompanycdn.org",),
            endpoints={
                "www": {
                    "domain": "www.limbuscompanyapi.com",
                    "probe_url": "https://www.limbuscompanyapi.com/",
                },
                "notice": {
                    "domain": "notice.limbuscompanyapi.com",
                    "probe_url": "https://notice.limbuscompanyapi.com/",
                },
            },
        )

        # 两个域名都写入；重复写入时旧区块必须被替换而不是叠加。
        result = manager.write_hosts(
            cf_ip="162.159.141.158",
            cloudfront_results={
                "www": co.CloudFrontSelection(
                    domain="www.limbuscompanyapi.com",
                    ip="52.84.1.10",
                    median_latency_ms=70,
                    worst_latency_ms=80,
                    success_count=2,
                    endpoint="www",
                    attempts=2,
                ),
                "notice": {
                    "ip": "52.84.1.20",
                    "domain": "notice.limbuscompanyapi.com",
                },
            },
        )
        assert result["ok"] is True
        assert backup.read_text(encoding="utf-8") == original
        text = hosts.read_text(encoding="utf-8")
        assert text.count("# START-OF-LLC-BABEL-CF") == 1
        assert "162.159.141.158 download.limbuscompanycdn.org" in text
        assert "52.84.1.10 www.limbuscompanyapi.com" in text
        assert "52.84.1.20 notice.limbuscompanyapi.com" in text

        # 失败的 CloudFront 域名不再保留旧映射，回退系统 DNS。
        result = manager.write_hosts(cf_ip="162.159.141.158", cloudfront_results={})
        assert result["ok"] is True
        text = hosts.read_text(encoding="utf-8")
        assert "www.limbuscompanyapi.com" not in text
        assert "# START-OF-LLC-BABEL-AMAZON" in text

        info = manager.inspect()
        assert info["entries"]["cf"] == [
            "162.159.141.158 download.limbuscompanycdn.org"
        ]
        assert info["entries"]["amazon"] == []

        restored = manager.restore_backup()
        assert restored["ok"] is True
        assert hosts.read_text(encoding="utf-8") == original

        invalid = manager.write_hosts(cf_ip="not-an-ip")
        assert invalid["ok"] is False

    # 原子写失败后同目录临时文件必须清理干净。
    with tempfile.TemporaryDirectory() as temp_dir:
        temp = Path(temp_dir)
        target = temp / "hosts"
        target.write_text("old\n", encoding="utf-8")
        with patch("os.replace", side_effect=OSError("disk full")):
            try:
                co._atomic_write_bytes(target, b"new\n")
            except OSError:
                pass
            else:
                raise AssertionError("应抛出 OSError")
        leftovers = list(temp.glob(".hosts.*.tmp"))
        assert leftovers == []
        assert target.read_text(encoding="utf-8") == "old\n"


def check_service_worker_events_and_apply():
    with tempfile.TemporaryDirectory() as temp_dir:
        temp = Path(temp_dir)
        hosts = temp / "hosts"
        hosts.write_text("127.0.0.1 localhost\n", encoding="utf-8")
        service = co.CdnOptimizerService(hosts_path=hosts)
        events = []
        service.set_event_listener(lambda event, payload: events.append((event, payload)))

        async def fake_run_optimization(**kwargs):
            kwargs["log_callback"]("[CDN] 测试日志")
            kwargs["progress_callback"]("cloudfront", 1, 2, "www.limbuscompanyapi.com")
            return co.OptimizationOutcome(
                cf_result=co.CfstResult("162.159.141.158", 20.0, 2.5, 0.0),
                cloudfront_results={
                    "www": co.CloudFrontSelection(
                        domain="www.limbuscompanyapi.com",
                        ip="52.84.1.10",
                        median_latency_ms=70,
                        worst_latency_ms=80,
                        success_count=2,
                        endpoint="www",
                        attempts=2,
                    )
                },
            )

        assert service.start_optimize("bad-mode")["ok"] is False
        with patch.object(co_service, "run_optimization", side_effect=fake_run_optimization):
            started = service.start_optimize("full")
            assert started["ok"] is True
            deadline = time.time() + 5
            while service.get_status()["status"] in ("starting", "running") and time.time() < deadline:
                time.sleep(0.02)

        status = service.get_status()
        assert status["status"] == "done"
        assert status["cf_result"]["ip"] == "162.159.141.158"
        assert status["cloudfront_results"]["www"]["ip"] == "52.84.1.10"
        event_names = [name for name, _ in events]
        assert "cdn_optimizer_state" in event_names
        assert "cdn_optimizer_progress" in event_names
        assert "cdn_optimizer_log" in event_names
        assert service.get_logs()["logs"]

        applied = service.apply_hosts()
        assert applied["ok"] is True
        info = service.get_hosts()
        assert "52.84.1.10 www.limbuscompanyapi.com" in info["entries"]["amazon"]

        restored = service.restore_hosts()
        assert restored["ok"] is True
        assert hosts.read_text(encoding="utf-8") == "127.0.0.1 localhost\n"

        empty_service = co.CdnOptimizerService(hosts_path=hosts)
        assert empty_service.apply_hosts()["ok"] is False
        assert empty_service.cancel_optimize()["ok"] is False


def check_launcher_wiring_and_cli():
    package_dir = Path(co.__file__).resolve().parent
    for source_path in package_dir.glob("*.py"):
        assert "LLC_BABEL.exe" not in source_path.read_text(encoding="utf-8")

    launch_source = Path(
        "functions/web_tool/launch_babel.py"
    ).read_text(encoding="utf-8")
    assert "Popen" not in launch_source
    assert "open_cdn_optimizer_window" in launch_source
    assert "start_cdn_optimization" in launch_source

    app_source = Path("functions/pages/app/app_web.py").read_text(encoding="utf-8")
    for method in (
        "def get_cdn_config",
        "def get_cdn_status",
        "def get_cdn_logs",
        "def start_cdn_optimization",
        "def cancel_cdn_optimization",
        "def apply_cdn_hosts",
        "def restore_cdn_hosts",
        "def get_cdn_hosts",
    ):
        assert method in app_source, f"AppApi 缺少接口: {method}"
    assert "open_cdn_optimizer_window" in app_source

    initializer_source = Path(
        "functions/base/startup/app_initializer.py"
    ).read_text(encoding="utf-8")
    assert "run_cdn_optimizer_window" in initializer_source
    assert '"--cdn-optimizer-window": run_cdn_optimizer_window' in initializer_source

    parser = co._build_arg_parser()
    args = parser.parse_args(["--cf-only", "--quick", "--apply"])
    assert args.cf_only and args.quick and args.apply
    args = parser.parse_args(["--cfront-only", "--show"])
    assert args.cfront_only and args.show


def check_window_frontend_and_api():
    from functions.pages.tools import cdn_optimizer_window as win

    html_path = Path("web/cdn_optimizer/index.html")
    style_path = Path("web/cdn_optimizer/style.css")
    script_path = Path("web/cdn_optimizer/app.js")
    for path in (html_path, style_path, script_path):
        assert path.is_file(), f"缺少前端资源: {path}"
        assert path.stat().st_size > 1000
    script = script_path.read_text(encoding="utf-8")
    for api_name in (
        "get_bootstrap",
        "get_status",
        "start_optimization",
        "cancel_optimization",
        "apply_hosts",
        "restore_hosts",
    ):
        assert api_name in script, f"前端未调用接口: {api_name}"
    assert "__cdnOnEvent" in script
    html = html_path.read_text(encoding="utf-8")
    assert 'href="style.css"' in html and 'src="app.js"' in html

    window_source = Path(win.__file__).read_text(encoding="utf-8")
    for token in (
        "frameless=True",
        "hidden=True",
        "apply_window_chrome",
        "child_window_size",
        "window_icon_path",
        "window_background",
        "--cdn-optimizer-window",
        "window.__cdnOnEvent",
    ):
        assert token in window_source, f"独立窗口缺少: {token}"

    class FakeWindow:
        def __init__(self):
            self.calls = []

        def evaluate_js(self, code):
            self.calls.append(code)

    api = win.CdnOptimizerWindowApi()
    fake_window = FakeWindow()
    api.attach_window(fake_window)
    listener = {}

    def fake_bind(callback):
        listener["callback"] = callback

    with (
        patch.object(co, "set_cdn_event_listener", side_effect=fake_bind),
        patch.object(co, "get_cdn_config", return_value={"cfst_ready": True}),
        patch.object(co, "get_cdn_status", return_value={"status": "idle"}),
        patch.object(co, "start_cdn_optimization", return_value={"ok": True}) as start,
        patch.object(co, "cancel_cdn_optimization", return_value={"ok": True}),
        patch.object(co, "apply_cdn_hosts", return_value={"ok": True}),
        patch.object(co, "restore_cdn_hosts", return_value={"ok": True}),
    ):
        boot = api.get_bootstrap()
        assert boot["ok"] is True and boot["config"]["cfst_ready"] is True
        assert api.get_status() == {"status": "idle"}
        assert api.start_optimization("quick") == {"ok": True}
        start.assert_called_once_with("quick")
        assert api.cancel_optimization()["ok"] is True
        assert api.apply_hosts()["ok"] is True
        assert api.restore_hosts()["ok"] is True

        callback = listener["callback"]
        callback("cdn_optimizer_log", {"line": "[12:00:00] 测试"})

        deadline = time.time() + 2
        while time.time() < deadline:
            if any("__cdnOnEvent" in code for code in fake_window.calls):
                break
            time.sleep(0.01)
        assert any(
            '__cdnOnEvent' in code and "cdn_optimizer_log" in code and "测试" in code
            for code in fake_window.calls
        )

    with api._js_lock:
        api._js_closed = True
    api._js_wakeup.set()


def check_window_process_launch():
    from functions.pages.tools import cdn_optimizer_window as win

    # 独立脚本由 pythonw 启动时不在仓库根目录，必须自行补全 sys.path；
    # 用临时 cwd 直接执行脚本，覆盖「点击后子进程导入失败导致无反应」的回归。
    script_path = Path(win.__file__).resolve()
    with tempfile.TemporaryDirectory() as temp_dir:
        observed = subprocess.run(
            [sys.executable, "-X", "utf8", str(script_path), "--check"],
            cwd=temp_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
    assert observed.returncode == 0, observed.stderr
    assert "cdn_optimizer_window ready" in observed.stdout

    fake_proc = object()
    with patch.object(win.subprocess, "Popen", return_value=fake_proc) as popen:
        assert win.open_cdn_optimizer_window() is True
        cmd = popen.call_args.args[0]
        assert cmd[-1].endswith("cdn_optimizer_window.py")
        assert "cdn_optimizer_window.py" in cmd[-1]

    with (
        patch.object(sys, "frozen", True, create=True),
        patch.object(win.subprocess, "Popen", return_value=fake_proc) as popen,
    ):
        assert win.open_cdn_optimizer_window() is True
        cmd = popen.call_args.args[0]
        assert cmd[-1] == "--cdn-optimizer-window"


def run_all():
    checks = [
        check_modular_package_exports,
        check_unverified_ssl_policy,
        check_cfst_build_args_and_parse,
        check_cfst_switches_test_url,
        check_cfst_cancel_stops_early,
        check_doh_resolution_and_fallback,
        check_cloudfront_probe_success_and_error,
        check_cloudfront_optimizer_median_selection,
        check_hosts_write_restore_and_cleanup,
        check_service_worker_events_and_apply,
        check_launcher_wiring_and_cli,
        check_window_frontend_and_api,
        check_window_process_launch,
    ]
    for check in checks:
        check()
        print(f"OK {check.__name__}")


if __name__ == "__main__":
    run_all()
