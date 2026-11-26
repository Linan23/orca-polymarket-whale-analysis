"""Install and run the checksum-pinned prospective price recorder locally."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time


ENTRYPOINT = Path(__file__).resolve()
REPO = ENTRYPOINT.parents[1]
RUNS = REPO / "data_platform" / "runtime" / "verified-token-datasets"
PACKAGED_RECORDER = ENTRYPOINT.with_name("prospective_capture_runtime.py")
PACKAGE_MANIFEST = REPO / "data_platform" / "config" / "prospective_capture_package.json"
DIGEST = re.compile(r"[0-9a-f]{64}")


def sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def read_private(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        mode = os.fstat(source.fileno()).st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise ValueError("Capture inputs must be owner-only regular files.")
        return source.read()


def install_once(path: Path, payload: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.") as pending:
        pending.write(payload)
        pending.flush()
        os.fsync(pending.fileno())
        os.link(pending.name, path)


def run_directory(path: Path) -> Path:
    run = path.resolve()
    if RUNS.resolve() != RUNS or run.parent != RUNS or not run.is_dir() or run.stat().st_mode & 0o077:
        raise ValueError("Use an owner-only direct subdirectory of the ignored dataset runtime.")
    return run


def deadline_from(protocol: dict) -> datetime:
    deadline = datetime.fromisoformat(protocol["follow_up_through_utc"])
    if deadline.utcoffset() is None:
        raise ValueError("The capture deadline must include a time zone.")
    return deadline.astimezone(timezone.utc)


def verify_enrollment(path: Path, protocol_sha: str, recorder_sha: str, enrollment_sha: str | None) -> str:
    raw = read_private(path)
    digest = sha256(raw)
    metadata = json.loads(raw)
    if (
        (enrollment_sha is not None and digest != enrollment_sha)
        or metadata["protocol_sha256"] != protocol_sha
        or metadata["capture_code_sha256"] != recorder_sha
        or not metadata["markets"]
    ):
        raise ValueError("The frozen enrollment does not match its pinned inputs.")
    return digest


def execute_capture(run: Path, enrollment: Path, pending_enrollment: bool, pinned: str | None) -> dict:
    command = [sys.executable, str(run / "capture.py")]
    if pending_enrollment:
        command.append("--enroll")
    process = subprocess.run(
        command, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=240, check=False,
    )
    if process.returncode:
        raise ValueError("The bounded recorder exited without a verified capture summary.")
    result = json.loads(process.stdout)
    actual = sha256(read_private(enrollment))
    if result["enrollment_sha256"] != actual or (pinned is not None and actual != pinned):
        raise ValueError("The capture reported a different enrollment.")
    return result


def verify_package() -> bytes:
    manifest = json.loads(PACKAGE_MANIFEST.read_bytes())
    recorder_key = str(PACKAGED_RECORDER.relative_to(REPO))
    checksums = manifest["files"]
    if manifest["schema_version"] != 1 or recorder_key not in checksums:
        raise ValueError("The collector package manifest is invalid.")
    recorder = PACKAGED_RECORDER.read_bytes()
    for name, expected in checksums.items():
        path = (REPO / name).resolve()
        if not path.is_relative_to(REPO):
            raise ValueError("A collector dependency falls outside the checkout.")
        payload = recorder if name == recorder_key else path.read_bytes()
        if sha256(payload) != expected:
            raise ValueError(f"Collector package checksum mismatch for {name}.")
    return recorder


def run_capture(args) -> int:
    run = run_directory(args.run_dir)
    protocol_path, enrollment = run / "protocol.json", run / "enrollment.json"
    protocol_bytes = read_private(protocol_path)
    protocol_sha = sha256(protocol_bytes)
    if protocol_sha != args.protocol_sha256:
        raise ValueError("The protocol does not match the supplied checksum.")
    protocol = json.loads(protocol_bytes)
    deadline = deadline_from(protocol)
    lookback = protocol["capture"]["lookback_minutes"]
    if (
        type(lookback) is not int or lookback <= 0 or args.interval_seconds <= 0
        or (args.poll and args.interval_seconds >= lookback * 60)
    ):
        raise ValueError("Use a positive polling interval shorter than the capture lookback.")
    compiled = verify_package()
    recorder_sha = sha256(compiled)
    finished = run / "packaged-polling-finished.json"
    descriptor = os.open(run / ".packaged-polling.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if finished.exists():
            marker = json.loads(read_private(finished))
            if marker["protocol_sha256"] != protocol_sha or marker["enrollment_sha256"] != args.enrollment_sha256:
                raise ValueError("The completed polling marker belongs to a different run.")
            outcome = marker["summary"]["status"]
            status = "follow_up_complete" if outcome == "capture_finished" else "follow_up_attempt_failed"
            print(json.dumps({"status": status, "deadline_utc": deadline.isoformat(),
                              "terminal_capture_status": outcome}), flush=True)
            return 0 if outcome == "capture_finished" else 2
        pending_enrollment = not enrollment.exists()
        if pending_enrollment:
            if not args.enroll or args.enrollment_sha256 is not None:
                raise ValueError("New enrollment requires --enroll and a protocol checksum.")
            if datetime.now(timezone.utc) >= deadline:
                raise ValueError("The collection deadline has already passed.")
            pinned = None
        else:
            if args.enroll or args.enrollment_sha256 is None:
                raise ValueError("An existing cohort requires its frozen enrollment checksum.")
            pinned = verify_enrollment(enrollment, protocol_sha, recorder_sha, args.enrollment_sha256)
        installed = run / "capture.py"
        if installed.exists():
            if read_private(installed) != compiled:
                raise ValueError("The local recorder differs from the checksum-pinned package.")
        else:
            install_once(installed, compiled)

        while True:
            started = datetime.now(timezone.utc)
            terminal = started >= deadline
            tick = time.monotonic()
            if (sha256(read_private(protocol_path)) != protocol_sha or read_private(installed) != compiled
                    or verify_package() != compiled):
                raise ValueError("Frozen protocol or recorder changed during collection.")
            if not pending_enrollment:
                verify_enrollment(enrollment, protocol_sha, recorder_sha, pinned)
            try:
                capture = execute_capture(run, enrollment, pending_enrollment, pinned)
                pinned = verify_enrollment(enrollment, protocol_sha, recorder_sha, capture["enrollment_sha256"])
                pending_enrollment = False
                failed = capture["capture"]["failed_batches"] > 0
                status = "partial_capture" if failed else "capture_finished"
                summary = {**capture, "status": status, "captured_at_utc": started.isoformat(),
                           "terminal": terminal}
            except (ValueError, OSError, KeyError, subprocess.TimeoutExpired):
                failed = True
                summary = {"status": "capture_failed", "captured_at_utc": started.isoformat(),
                           "terminal": terminal, "enrollment_sha256": pinned}
            print(json.dumps(summary, sort_keys=True), flush=True)
            if terminal:
                data = json.dumps({"protocol_sha256": protocol_sha, "enrollment_sha256": pinned,
                                   "summary": summary}, sort_keys=True).encode() + b"\n"
                install_once(finished, data)
            if terminal or not args.poll or pending_enrollment:
                return 2 if failed else 0
            delay = min(args.interval_seconds - (time.monotonic() - tick),
                        (deadline - datetime.now(timezone.utc)).total_seconds())
            time.sleep(max(0, delay))


def pinned_hash(value: str) -> str:
    if not DIGEST.fullmatch(value):
        raise argparse.ArgumentTypeError("Supply a 64-character lowercase SHA-256 digest.")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--protocol-sha256", type=pinned_hash, required=True)
    parser.add_argument("--enrollment-sha256", type=pinned_hash)
    parser.add_argument("--enroll", action="store_true")
    parser.add_argument("--poll", action="store_true")
    parser.add_argument("--interval-seconds", type=int, default=300)
    args = parser.parse_args()
    try:
        os.umask(0o077)
        return run_capture(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError):
        print("The private capture inputs or runner lock could not be verified.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
