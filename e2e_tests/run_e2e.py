"""Unified CLI runner for AquaSense Industrial SCADA v4.0 4-Tier E2E Suite."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


def parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        description="AquaSense Industrial SCADA v4.0 — Opaque-Box 4-Tier E2E Runner"
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Target an already-running AquaSense server (e.g. http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--contract-mock",
        action="store_true",
        help="Run E2E harness self-test strictly against isolated contract_mock_server.py",
    )
    parser.add_argument(
        "--tier",
        choices=["1", "2", "3", "4", "all"],
        default="all",
        help="Filter execution to a specific verification tier (default: all)",
    )
    parser.add_argument(
        "--firmware-only",
        action="store_true",
        help="Run only opaque-box ESP32-S3 firmware tests (-m firmware)",
    )
    parser.add_argument(
        "--junit-xml",
        default=None,
        help="Optional path for JUnit XML test report",
    )
    return parser.parse_known_args(argv)


def main(argv: list[str] | None = None) -> int:
    args, extra = parse_args(argv if argv is not None else sys.argv[1:])
    e2e_dir = Path(__file__).resolve().parent

    env = os.environ.copy()
    pytest_cmd = [sys.executable, "-m", "pytest"]

    if args.base_url:
        env["AQUASENSE_URL"] = args.base_url
        pytest_cmd.extend(["--base-url", args.base_url])
        print(f"[E2E TARGET: LIVE_URL] {args.base_url}")
    elif args.contract_mock:
        env["AQUASENSE_CONTRACT_MOCK"] = "1"
        pytest_cmd.append("--contract-mock")
        print(
            "[E2E MODE: CONTRACT_MOCK] Self-testing E2E harness against contract fixture "
            "(NOT a production/M1/M3 pass)."
        )
    else:
        print("[E2E TARGET: AUTO_LOCAL_BACKEND] Checking c:\\Hackaton\\SDG\\backend\\app.py")

    if args.firmware_only:
        pytest_cmd.extend(["-m", "firmware", "--firmware-only"])
    elif args.tier != "all":
        pytest_cmd.extend(["-m", f"tier{args.tier}"])

    if args.junit_xml:
        pytest_cmd.extend([f"--junitxml={args.junit_xml}"])

    if extra:
        # Strip leading '--' separator if caller passed it
        if extra[0] == "--":
            extra = extra[1:]
        pytest_cmd.extend(extra)

    proc = subprocess.run(pytest_cmd, cwd=str(e2e_dir), env=env)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
