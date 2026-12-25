"""量一次 search 回包的 token 数；超过 400 直接退出码 1。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.main import build_gateway  # noqa: E402
from search.index import estimate_tokens  # noqa: E402

BUDGET = 400


def count_tokens(text: str) -> tuple[int, str]:
    """优先用本地 bge 的 tokenizer；没有就退回保守估算。"""

    candidates = [
        ROOT / "data" / "models" / "bge-small-zh-v1.5",
        Path("C:/Users/45140/Desktop/code/memory-bridge/models/bge-small-zh-v1.5"),
        Path("/mnt/c/Users/45140/Desktop/code/memory-bridge/models/bge-small-zh-v1.5"),
    ]
    try:
        from tokenizers import Tokenizer  # type: ignore

        for base in candidates:
            tok_file = base / "tokenizer.json"
            if tok_file.exists():
                tok = Tokenizer.from_file(str(tok_file))
                return len(tok.encode(text).ids), f"bge-tokenizer:{base.name}"
    except Exception:
        pass
    return estimate_tokens(text), "heuristic"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("query", nargs="?", default="把 PDF 表格转成 csv")
    parser.add_argument("--encoder", default=None)
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    gateway = build_gateway(encoder_mode=args.encoder)
    outcome = gateway.search(args.query, k=3)
    if outcome.failure:
        print(json.dumps(outcome.failure.to_dict(), ensure_ascii=False))
        return 2
    payload = json.dumps(outcome.data, ensure_ascii=False, separators=(",", ":"))
    tokens, method = count_tokens(payload)
    print(f"query: {args.query}")
    print(f"match: {outcome.data['match']}")
    print(f"candidates: {[c['name'] for c in outcome.data['candidates']]}")
    print(f"response_bytes: {len(payload.encode('utf-8'))}")
    print(f"tokens: {tokens} ({method})  budget: {BUDGET}")
    print(payload)
    return 0 if tokens <= BUDGET else 1


if __name__ == "__main__":
    raise SystemExit(main())
