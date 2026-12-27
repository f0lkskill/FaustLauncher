"""CDN 优选的兼容门面、交互菜单与命令行入口。"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Optional

from .cfst import CfstRunner
from .cloudfront import CloudFrontOptimizer
from .hosts import HostsManager
from .models import OptimizationOutcome


# ============== 兼容优化器、交互菜单与 CLI ==============


class BabelOptimizer:
    """兼容旧 wt_main 的优化器门面：串起 cfst、CloudFront 与 hosts 管理。"""

    def __init__(
        self,
        hosts_path: Optional[Path | str] = None,
        cfst_dir: Optional[Path | str] = None,
    ) -> None:
        self.cf_runner = CfstRunner(cfst_dir=cfst_dir)
        self.cfront_optimizer = CloudFrontOptimizer()
        self.hosts_manager = HostsManager(hosts_path=hosts_path)
        self.result = OptimizationOutcome()

    async def run_full_optimization(
        self,
        quick_mode: bool = False,
    ) -> OptimizationOutcome:
        """运行完整优化，把结果保存在 ``self.result`` 并返回。"""
        print("=" * 60)
        print("LLC BABEL Python - 零协会 CDN 优选工具")

        if quick_mode:
            print("[快速模式] 仅测试延迟，不测试下载速度")

        print("=" * 60)

        # 阶段一：Cloudflare CDN 延迟与下载速度测速。
        print("\n" + "-" * 60)
        print("[阶段 1/2] Cloudflare CDN 优选")
        print("-" * 60)
        cf_result = await self.cf_runner.run_async(quick_mode=quick_mode)

        if cf_result:
            self.result.cf_result = cf_result
            print(f"[Cloudflare] 最优 IP: {cf_result.ip}")
            print(f"[Cloudflare] 平均延迟: {cf_result.avg_latency_ms:.2f} ms")

            if not quick_mode:
                print(f"[Cloudflare] 下载速度: {cf_result.download_mbps:.2f} MB/s")

            print(f"[Cloudflare] 丢包率: {cf_result.loss_rate * 100:.2f}%")
        else:
            print("[警告] Cloudflare 测速失败")

        # 阶段二：CloudFront API 多 DNS 聚合与 HTTPS 探针优选。
        print("\n" + "-" * 60)
        print("[阶段 2/2] CloudFront API 优选")
        print("-" * 60)
        cfront_results = await self.cfront_optimizer.optimize_all()
        self.result.cloudfront_results = cfront_results

        # 汇总展示两个阶段的结果，便于 CLI 直接确认。
        print("\n" + "=" * 60)
        print("优化结果汇总")
        print("=" * 60)

        if self.result.cf_result:
            print(f"[Cloudflare CDN] {self.result.cf_result.ip}")

        if self.result.cloudfront_results:
            print("[CloudFront API]")

            for item in self.result.cloudfront_results.values():
                print(
                    f"  {item.domain} -> {item.ip} "
                    f"(中位延迟 {item.median_latency_ms:.1f}ms)"
                )

        return self.result


def interactive_menu() -> None:
    """交互式 CLI 菜单，覆盖完整/快速/单独优选与 hosts 操作。"""
    optimizer = BabelOptimizer()

    while True:
        print("\n" + "=" * 50)
        print("LLC BABEL - 零协会 CDN 优选")
        print("=" * 50)
        print("1. 开始完整优化")
        print("2. 快速优化（仅延迟测试）")
        print("3. 仅优化 Cloudflare CDN")
        print("4. 仅优化 CloudFront API")
        print("5. 查看当前 hosts 配置")
        print("6. 应用优化结果到 hosts")
        print("7. 还原 hosts 备份")
        print("0. 退出")

        choice = input("请选择操作: ").strip()

        if choice == "1":
            asyncio.run(optimizer.run_full_optimization(quick_mode=False))
        elif choice == "2":
            asyncio.run(optimizer.run_full_optimization(quick_mode=True))
        elif choice == "3":
            result = asyncio.run(optimizer.cf_runner.run_async(quick_mode=False))

            if result:
                optimizer.result.cf_result = result
        elif choice == "4":
            optimizer.result.cloudfront_results = asyncio.run(
                optimizer.cfront_optimizer.optimize_all()
            )
        elif choice == "5":
            optimizer.hosts_manager.show_current()
        elif choice == "6":
            if not optimizer.result.cf_result and not optimizer.result.cloudfront_results:
                print("[错误] 没有可用的优化结果，请先运行优化")
                continue

            confirm = input("确认写入 hosts 文件? (y/N): ").strip().lower()

            if confirm == "y":
                cf_ip = (
                    optimizer.result.cf_result.ip
                    if optimizer.result.cf_result
                    else None
                )
                optimizer.hosts_manager.write_hosts(
                    cf_ip=cf_ip,
                    cloudfront_results=optimizer.result.cloudfront_results or None,
                )
        elif choice == "7":
            confirm = input("确认还原 hosts 备份? (y/N): ").strip().lower()

            if confirm == "y":
                optimizer.hosts_manager.restore_backup()
        elif choice == "0":
            print("再见!")
            break
        else:
            print("无效选择，请重试")


def _build_arg_parser() -> argparse.ArgumentParser:
    """构建与旧版兼容的命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        description="LLC BABEL - 边狱公司网络连接优选工具"
    )
    parser.add_argument("--optimize", "-o", action="store_true", help="运行完整优化")
    parser.add_argument(
        "--quick",
        "-q",
        action="store_true",
        help="快速模式：仅测试延迟，不测试下载速度",
    )
    parser.add_argument("--cf-only", action="store_true", help="仅优化 Cloudflare")
    parser.add_argument("--cfront-only", action="store_true", help="仅优化 CloudFront")
    parser.add_argument("--apply", "-a", action="store_true", help="自动应用结果到 hosts")
    parser.add_argument("--restore", "-r", action="store_true", help="还原 hosts 备份")
    parser.add_argument("--show", action="store_true", help="显示当前 hosts 配置")
    parser.add_argument("--interactive", "-i", action="store_true", help="交互式模式（默认）")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """CLI 入口：按参数执行优选、应用、还原或显示 hosts。"""
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = _build_arg_parser()
    args = parser.parse_args(arguments)

    if not arguments or args.interactive:
        interactive_menu()
        return 0

    optimizer = BabelOptimizer()

    if args.restore:
        result = optimizer.hosts_manager.restore_backup()
        print(result.get("message") or result.get("error"))
        return 0 if result.get("ok") else 1

    if args.show:
        optimizer.hosts_manager.show_current()
        return 0

    if args.optimize:
        outcome = asyncio.run(
            optimizer.run_full_optimization(quick_mode=args.quick)
        )

        if args.apply:
            cf_ip = outcome.cf_result.ip if outcome.cf_result else None
            optimizer.hosts_manager.write_hosts(
                cf_ip=cf_ip,
                cloudfront_results=outcome.cloudfront_results or None,
            )

        return 0

    if args.cf_only:
        cf_result = asyncio.run(
            optimizer.cf_runner.run_async(quick_mode=args.quick)
        )

        if cf_result and args.apply:
            optimizer.hosts_manager.write_hosts(cf_ip=cf_result.ip)

        return 0

    if args.cfront_only:
        results = asyncio.run(optimizer.cfront_optimizer.optimize_all())

        if results and args.apply:
            optimizer.hosts_manager.write_hosts(cloudfront_results=results)

        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
