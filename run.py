#!/usr/bin/env python3
"""
Standalone runner for job-apply-mcp.
No Claude needed — just run: python3 run.py
"""

import asyncio
import contextlib
import json
import os
import signal
import socket
import sys
import urllib.request
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from tools.session import interactive_login, SUPPORTED_PLATFORMS
from tools.search import search_jobs, filter_jobs
from tools.apply import bulk_apply
from tools.tracker import get_application_summary, upsert_discovered_jobs
from config import load_config


LEGACY_DASHBOARD_PORT = int(
    os.getenv("JOB_APPLY_LEGACY_DASHBOARD_PORT", "8788")
)


def show_menu():
    print()
    print("=" * 50)
    print("  Job Apply MCP — Standalone Runner")
    print("=" * 50)
    print()
    print("  1. Login to a platform (save session)")
    print("  2. Search & Apply for jobs")
    print("  3. View application status")
    print("  4. Search only (no apply)")
    print("  5. Open legacy saved-jobs dashboard")
    print("  6. Exit")
    print()
    return input("  Choose [1-6]: ").strip()


def get_platforms():
    print(f"\n  Available: {', '.join(SUPPORTED_PLATFORMS)}")
    raw = input("  Platforms (comma-separated, or 'naukri'): ").strip()
    if not raw:
        return ["naukri"]
    return [p.strip().lower() for p in raw.split(",")]


def get_keywords():
    print("\n  Default keywords: Software Engineer, Backend Engineer, Full Stack, Node.js, NestJS, Python Backend")
    raw = input("  Custom keywords (or press Enter for defaults): ").strip()
    if not raw:
        return [
            "Backend Software Engineer", "Software Engineer Backend",
            "Backend Engineer", "Full Stack Software Engineer",
            "Node.js Developer", "NestJS Developer",
            "Python Backend Developer",
        ]
    return [k.strip() for k in raw.split(",")]


def get_search_location(cfg):
    default = str(cfg.search.get("default_location", "India") or "India")
    raw = input(f"  Search location (default '{default}'): ").strip()
    return raw or default


def _platform_counts(jobs):
    return Counter(str(job.get("platform") or "unknown") for job in jobs)


def _print_platform_counts(label, jobs):
    counts = _platform_counts(jobs)
    summary = ", ".join(f"{name}={count}" for name, count in sorted(counts.items()))
    print(f"  {label}: {summary or 'none'}")


def _balanced_by_platform(jobs, requested_platforms):
    """Round-robin ranked jobs so one platform cannot consume every slot."""
    queues = {}
    for job in jobs:
        platform = str(job.get("platform") or "unknown")
        queues.setdefault(platform, []).append(job)

    order = []
    for platform in requested_platforms:
        if platform in queues and platform not in order:
            order.append(platform)
    order.extend(platform for platform in queues if platform not in order)

    balanced = []
    index = 0
    while True:
        added = False
        for platform in order:
            queue = queues[platform]
            if index < len(queue):
                balanced.append(queue[index])
                added = True
        if not added:
            break
        index += 1
    return balanced


def _save_matching_jobs(jobs, cfg, search_location):
    try:
        minimum = float(cfg.search.get("save_min_score", 0.50))
    except (TypeError, ValueError):
        minimum = 0.50
    saved = upsert_discovered_jobs(
        jobs,
        min_score=minimum,
        search_location=search_location,
    )
    print(f"  Saved/updated {saved} jobs scoring {minimum:.2f}+ for the dashboard")
    return saved


async def do_login():
    print(f"\n  Available: {', '.join(SUPPORTED_PLATFORMS)}")
    raw = input("  Platform(s) to login (comma-separated or 'all'): ").strip().lower()
    platforms = (
        list(SUPPORTED_PLATFORMS)
        if raw == "all"
        else [item.strip() for item in raw.split(",") if item.strip()]
    )
    invalid = [platform for platform in platforms if platform not in SUPPORTED_PLATFORMS]
    if not platforms or invalid:
        bad = ", ".join(invalid) if invalid else "empty selection"
        print(f"  Invalid platform selection: {bad}")
        print(f"  Choose from: {', '.join(SUPPORTED_PLATFORMS)}, or all")
        return

    results = []
    for index, platform in enumerate(platforms, 1):
        print(f"\n  [{index}/{len(platforms)}] Opening browser for {platform} login...")
        result = await interactive_login(platform)
        results.append(result)
        print(f"  Result: {json.dumps(result, indent=2)}")

    succeeded = sum(1 for result in results if result.get("success"))
    print(f"\n  Login sessions saved: {succeeded}/{len(platforms)}")


async def do_search_and_apply():
    platforms = get_platforms()
    keywords = get_keywords()
    cfg = load_config()
    search_location = get_search_location(cfg)

    print(f"  Browser mode: {'headless' if cfg.headless else 'visible'}")

    max_apps_raw = input("  Max applications (default 20): ").strip()
    max_apps = int(max_apps_raw) if max_apps_raw.isdigit() else 20

    dry_run_raw = input("  Dry run? (y/N): ").strip().lower()
    dry_run = dry_run_raw in ("y", "yes")

    print(f"\n  Searching {', '.join(platforms)} with {len(keywords)} keyword sets...")
    all_jobs, seen = [], set()
    for kw in keywords:
        jobs = await search_jobs(
            keywords=[kw], location=search_location,
            experience_years=cfg.experience_years, platforms=platforms,
        )
        for j in jobs:
            j["search_keyword"] = kw
            j["search_location"] = search_location
            if j["apply_url"] not in seen:
                seen.add(j["apply_url"])
                all_jobs.append(j)
        print(f"    {kw:30s} +{len(jobs):2d}  total={len(all_jobs)}")

    filtered = filter_jobs(all_jobs, min_match_score=0.25)
    print(f"\n  Found {len(all_jobs)} jobs, {len(filtered)} after filtering")
    _print_platform_counts("Discovered by platform", all_jobs)
    _print_platform_counts("Matched by platform", filtered)

    if not filtered:
        print("  No matching jobs found.")
        return

    try:
        _save_matching_jobs(filtered, cfg, search_location)
    except Exception as exc:
        print(f"  Warning: could not save dashboard jobs: {exc}")

    filtered = _balanced_by_platform(filtered, platforms)

    print(f"\n  Top jobs:")
    for i, j in enumerate(filtered[:10], 1):
        days = j.get("posted_days_ago", -1)
        age = f"{days}d ago" if days >= 0 else ""
        print(f"    {i:2d}. [{j['match_score']:.2f}] {j['title']}")
        print(f"        {j['company']} | {j['location']} {age}")

    action = "Preview" if dry_run else "Apply to"
    confirm = input(f"\n  {action} {min(max_apps, len(filtered))} jobs? (Y/n): ").strip().lower()
    if confirm in ("n", "no"):
        print("  Cancelled.")
        return

    mode = "DRY RUN" if dry_run else "REAL"
    print(f"\n  Applying ({mode})...")
    result = await bulk_apply(
        jobs=filtered, max_applications=max_apps, dry_run=dry_run,
    )
    print(f"\n  {json.dumps(result['summary'], indent=2)}")
    if result["applied"]:
        print("\n  Would apply:" if dry_run else "\n  Applied:")
        for a in result["applied"]:
            print(f"    [OK] {a.get('title','?')} @ {a.get('company','?')}")
            print(f"         {a.get('apply_url', '')}")
    if result.get("manual_required"):
        print("\n  Saved for manual/external apply:")
        for item in result["manual_required"]:
            link = item.get("external_url") or item.get("external_apply_url") or item.get("apply_url", "")
            print(f"    [LINK] {item.get('title','?')} @ {item.get('company','?')}")
            print(f"           {link}")
    if result["failed"]:
        print("\n  Failed:")
        for f_ in result["failed"]:
            print(f"    [X]  {f_.get('title','?')} — {f_.get('error','')[:60]}")
            print(f"         {f_.get('apply_url', '')}")


async def do_search_only():
    platforms = get_platforms()
    keywords = get_keywords()
    cfg = load_config()
    search_location = get_search_location(cfg)

    print(f"  Browser mode: {'headless' if cfg.headless else 'visible'}")

    print(f"\n  Searching...")
    all_jobs, seen = [], set()
    for kw in keywords:
        jobs = await search_jobs(
            keywords=[kw], location=search_location,
            experience_years=cfg.experience_years, platforms=platforms,
        )
        for j in jobs:
            j["search_keyword"] = kw
            j["search_location"] = search_location
            if j["apply_url"] not in seen:
                seen.add(j["apply_url"])
                all_jobs.append(j)

    filtered = filter_jobs(all_jobs, min_match_score=0.25)
    print(f"\n  Found {len(all_jobs)} jobs, {len(filtered)} after filtering\n")
    _print_platform_counts("Discovered by platform", all_jobs)
    _print_platform_counts("Matched by platform", filtered)
    try:
        _save_matching_jobs(filtered, cfg, search_location)
    except Exception as exc:
        print(f"  Warning: could not save dashboard jobs: {exc}")

    filtered = _balanced_by_platform(filtered, platforms)
    for i, j in enumerate(filtered, 1):
        days = j.get("posted_days_ago", -1)
        age = f"({days}d ago)" if days >= 0 else ""
        print(f"  {i:2d}. [{j['match_score']:.2f}] {j['title']}")
        print(f"      {j['company']} | {j['location']} | {j['salary']} {age}")
        print(f"      {j['apply_url'][:80]}")
        print()


async def do_dashboard():
    import uvicorn

    from dashboard import app

    dashboard_url = f"http://127.0.0.1:{LEGACY_DASHBOARD_PORT}"
    try:
        with socket.create_connection(
            ("127.0.0.1", LEGACY_DASHBOARD_PORT), timeout=0.5
        ):
            pass
    except OSError:
        port_in_use = False
    else:
        port_in_use = True

    if port_in_use:
        try:
            with urllib.request.urlopen(f"{dashboard_url}/health", timeout=1) as response:
                is_dashboard = response.status == 200
        except Exception:
            is_dashboard = False

        if is_dashboard:
            print(f"\n  Dashboard is already running: {dashboard_url}")
            print("  Open that address in your browser.\n")
        else:
            print(
                f"\n  Port {LEGACY_DASHBOARD_PORT} is already being used "
                "by another application."
            )
            print("  Stop that application, then choose option 5 again.\n")
        return

    print(f"\n  Dashboard: {dashboard_url}")
    print("  Press Ctrl+C to stop it and return to the runner.\n")
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=LEGACY_DASHBOARD_PORT,
            log_level="info",
        )
    )
    # Uvicorn 0.54 re-raises every captured signal after a graceful shutdown.
    # Inside this interactive runner that cancels asyncio.run() and prints a
    # traceback instead of returning to the menu. Handle Ctrl+C locally and
    # tell Uvicorn to exit without replaying the signal.
    server.capture_signals = contextlib.nullcontext
    previous_sigint = signal.getsignal(signal.SIGINT)

    def _stop_dashboard(_signum, _frame):
        server.should_exit = True

    signal.signal(signal.SIGINT, _stop_dashboard)
    try:
        await server.serve()
    finally:
        signal.signal(signal.SIGINT, previous_sigint)


def do_status():
    days = input("  Look back how many days? (default 7): ").strip()
    days = int(days) if days.isdigit() else 7
    summary = get_application_summary(days=days)
    print(f"\n  Total applications: {summary['total']} (last {days} days)")
    print(f"  By status: {json.dumps(summary['by_status'], indent=4)}")
    for plat, statuses in summary.get("by_platform", {}).items():
        for status, apps in statuses.items():
            print(f"\n  [{plat}] {status}:")
            for a in apps:
                print(f"    - {a['job_title']} @ {a['company']}")
                print(f"      {a.get('apply_url') or a.get('job_url', '')}")


async def main():
    while True:
        choice = show_menu()
        if choice == "1":
            await do_login()
        elif choice == "2":
            await do_search_and_apply()
        elif choice == "3":
            do_status()
        elif choice == "4":
            await do_search_only()
        elif choice == "5":
            await do_dashboard()
        elif choice == "6":
            print("\n  Bye!\n")
            break
        else:
            print("  Invalid choice.")


if __name__ == "__main__":
    asyncio.run(main())
