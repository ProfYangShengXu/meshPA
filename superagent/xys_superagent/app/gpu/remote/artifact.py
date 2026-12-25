#!/usr/bin/env python3
"""Stream one published artifact byte range to stdout.

Local ``gpu fetch`` appends from the size of its ``.part`` file, so the second
attempt asks only for the missing tail.  The path is resolved under the job's
artifacts directory and cannot escape it.
"""

from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from remote_lib import job_dir, job_file, read_json, validate_job_id  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read a byte range of a published artifact")
    parser.add_argument("--job-root", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--path", required=True, help="path relative to the artifacts directory")
    parser.add_argument("--offset", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 4
    root = os.path.abspath(args.job_root)
    artifacts = os.path.realpath(os.path.join(job_dir(root, args.job_id), "artifacts"))
    target = os.path.realpath(os.path.join(artifacts, args.path))
    if os.path.commonpath([artifacts, target]) != artifacts:
        print("path escapes the artifacts directory", file=sys.stderr)
        return 4
    if not os.path.isfile(target):
        print("artifact not found: %s" % args.path, file=sys.stderr)
        return 4
    result = read_json(job_file(root, args.job_id, "result.json")) or {}
    known = {item["path"]: item for item in result.get("files", [])}
    if args.path not in known:
        print("artifact is not in the final manifest: %s" % args.path, file=sys.stderr)
        return 3
    offset = max(0, int(args.offset))
    if offset > known[args.path]["size"]:
        print("offset beyond artifact size", file=sys.stderr)
        return 4
    with open(target, "rb") as handle:
        handle.seek(offset)
        out = sys.stdout.buffer
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
