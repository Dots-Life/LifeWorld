"""Publish and verify the same dataset artifacts used by Engine compilation."""

from __future__ import annotations
import argparse
import json
from .artifacts import load_artifact, publish_dataset, resolve_dataset
from .schema import DatasetError


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish")
    publish.add_argument("source")
    publish.add_argument("--output-root")
    validate = commands.add_parser("validate")
    validate.add_argument("artifact")
    validate.add_argument("--expected-digest")
    resolve = commands.add_parser("resolve")
    resolve.add_argument("ref")
    resolve.add_argument("--root")
    resolve.add_argument("--expected-digest")
    args = parser.parse_args(argv)
    try:
        if args.command == "publish":
            result = publish_dataset(args.source, args.output_root)
        elif args.command == "validate":
            result = load_artifact(args.artifact, args.expected_digest)
        else:
            result = resolve_dataset(args.ref, args.root, args.expected_digest)
        print(
            json.dumps(
                {"status": "ok", "path": str(result.root), **result.lock()},
                ensure_ascii=False,
            )
        )
        return 0
    except (DatasetError, OSError) as error:
        detail = (
            error.as_dict()
            if isinstance(error, DatasetError)
            else {"code": "io_error", "message": str(error)}
        )
        print(json.dumps({"status": "failed", "error": detail}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
