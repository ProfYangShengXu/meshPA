"""L2 检索层：向量 + BM25 双通道，RRF 融合，三态判档。

查询描述由调用方写，这里不生成、不改写、不做语义归一化。
"""

from __future__ import annotations

import json
import math
import os
import re
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from core.models import (
    KIND_GROUP,
    KIND_SKILL,
    KIND_TOOL,
    Candidate,
    Description,
    Entry,
    SearchResult,
    register_tool_sig,
)
from search.group import collapse_groups, dedupe_ranked

try:  # 可选依赖：装了就用，没装用字符 bigram 兜底。
    import warnings

    warnings.filterwarnings("ignore", message="pkg_resources is deprecated.*")
    import jieba  # type: ignore

    jieba.setLogLevel(30)
except Exception:  # pragma: no cover - 兜底路径
    jieba = None

try:
    from rank_bm25 import BM25Okapi  # type: ignore
except Exception:  # pragma: no cover - 兜底路径
    BM25Okapi = None


CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
IDENT_RE = re.compile(r"[A-Za-z0-9_.]+")
CAMEL_RE = re.compile(r"\b[a-z]+[A-Z][A-Za-z0-9]*\b")
CAPS_RE = re.compile(r"\b[A-Z]{2,}\b")
EXT_RE = re.compile(r"\.(pdf|csv|xlsx|xls|docx|pptx|json|yaml|yml|md|py|go|ts|js)\b", re.I)
STOP = {
    "的",
    "了",
    "和",
    "与",
    "或",
    "在",
    "把",
    "从",
    "到",
    "时",
    "是",
    "有",
    "需要",
    "一个",
    "这个",
    "可以",
    "进行",
    "支持",
    "功能",
    "工具",
    "使用",
    "用",
    "做",
    "能",
    "会",
    "the",
    "a",
    "an",
    "to",
    "of",
    "for",
    "and",
    "or",
    "with",
    "tool",
    "tools",
    "using",
}


@dataclass
class RetrievalConfig:
    k: int = 3
    k_rrf: int = 60
    max_descriptions: int = 3
    dense_model: str = "bge-small-zh-v1.5"
    dense_threshold_ok: float = 0.62
    dense_threshold_partial: float = 0.60
    proper_noun_weight: float = 0.5
    group_collapse_min: int = 3
    dedupe_similarity: float = 0.92
    bm25_weights: dict[str, float] | None = None
    token_budget: int = 400
    skill_weight: float = 1.02
    tool_weight: float = 1.0
    degraded_weight: float = 0.5
    unknown_weight: float = 1.0

    def __post_init__(self) -> None:
        if self.bm25_weights is None:
            self.bm25_weights = {"name": 3, "use_when": 1, "param": 2}


def load_config(path: str | Path) -> dict[str, Any]:
    import yaml

    p = Path(path)
    if not p.exists():
        return {}
    with p.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


# ---------------------------------------------------------------------------
# 编码器：默认本地 bge-small-zh-v1.5；模型不可用时退化为确定性 hashing 编码器。
# 两者都只是编码器，不是生成模型，检索链路仍然零模型。
# ---------------------------------------------------------------------------


class HashingEncoder:
    """无网络、无模型文件的确定性向量编码器（512 维）。"""

    name = "hashing-512"

    def __init__(self, dim: int = 512) -> None:
        self.dim = dim

    def _features(self, text: str) -> Iterable[tuple[str, float]]:
        low = text.lower()
        for tok in IDENT_RE.findall(low):
            if tok and tok not in STOP:
                yield "w:" + tok, 1.0
                for part in re.split(r"[._]", tok):
                    if part and part not in STOP:
                        yield "p:" + part, 0.7
        for seg in CJK_RE.findall(text):
            chars = [c for c in seg if c not in STOP]
            for c in chars:
                yield "c:" + c, 1.0
            for i in range(len(chars) - 1):
                yield "b:" + chars[i] + chars[i + 1], 1.2

    def encode(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            for feat, weight in self._features(text):
                idx = zlib.crc32(feat.encode("utf-8")) % self.dim
                out[row, idx] += weight
        norms = np.linalg.norm(out, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return out / norms


class BgeEncoder:
    """本地 bge-small-zh-v1.5。只在启动时加载一次，热路径不联网。"""

    name = "bge-small-zh-v1.5"

    def __init__(self, model_path: str | Path) -> None:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
        from sentence_transformers import SentenceTransformer  # type: ignore

        self._model = SentenceTransformer(str(model_path), device="cpu", local_files_only=True)
        getter = getattr(self._model, "get_embedding_dimension", None) or self._model.get_sentence_embedding_dimension
        self.dim = int(getter())

    def encode(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        vecs = self._model.encode(
            texts,
            batch_size=32,
            normalize_embeddings=True,
            show_progress_bar=False,
            convert_to_numpy=True,
        )
        return np.asarray(vecs, dtype=np.float32)


def _model_candidates(config: dict[str, Any]) -> list[Path]:
    ret = config.get("retrieval", {}) if isinstance(config, dict) else {}
    out: list[Path] = []
    env = os.environ.get("AIMCP_DENSE_MODEL")
    if env:
        out.append(Path(env))
    raw = ret.get("dense_model_paths") or []
    if isinstance(raw, str):
        raw = [raw]
    out.extend(Path(x) for x in raw)
    out.append(Path(__file__).resolve().parent.parent / "data" / "models" / "bge-small-zh-v1.5")
    return out


def build_encoder(config: dict[str, Any], mode: str | None = None) -> Any:
    mode = (mode or os.environ.get("AIMCP_ENCODER") or "auto").lower()
    if mode in {"hashing", "hash", "off"}:
        return HashingEncoder()
    if mode != "auto":
        raise ValueError(f"未知编码器模式: {mode}")
    for cand in _model_candidates(config):
        if cand.exists() and (cand / "config.json").exists():
            try:
                return BgeEncoder(cand)
            except Exception:
                continue
    return HashingEncoder()


def build_token_counter(config: dict[str, Any]) -> Any:
    """用本地 bge 的 tokenizer 记账；没有 tokenizer 就退回估算。"""

    try:
        from tokenizers import Tokenizer  # type: ignore

        for cand in _model_candidates(config):
            tok_file = cand / "tokenizer.json"
            if tok_file.exists():
                tokenizer = Tokenizer.from_file(str(tok_file))
                return lambda text: len(tokenizer.encode(text).ids)
    except Exception:
        pass
    return estimate_tokens


# ---------------------------------------------------------------------------
# 分词（BM25 用）
# ---------------------------------------------------------------------------


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for tok in IDENT_RE.findall(text or ""):
        low = tok.lower().strip("._")
        if not low:
            continue
        if low not in STOP:
            out.append(low)
        for part in re.split(r"[._]", low):
            if part and part not in STOP:
                out.append(part)
    for seg in CJK_RE.findall(text or ""):
        words: list[str]
        if jieba is not None:
            words = list(jieba.lcut(seg))
        else:
            words = list(seg)
        for word in words:
            word = word.strip()
            if len(word) >= 2 and word not in STOP:
                out.append(word)
    return out


def _name_parts(entry: Entry) -> set[str]:
    low = entry.name.lower()
    parts = {low}
    for p in re.split(r"[._\-\s]+", low):
        if p:
            parts.add(p)
    return parts


def _has_suspicious_identifier(text: str, vocab: set[str]) -> bool:
    tokens: set[str] = set()
    tokens.update(CAMEL_RE.findall(text))
    tokens.update(CAP_RE for CAP_RE in CAPS_RE.findall(text))
    for match in EXT_RE.finditer(text):
        tokens.add(match.group(0).lstrip("."))
    for tok in tokens:
        low = tok.lower()
        if low not in vocab and tok.lower() not in STOP:
            return True
    return False


# ---------------------------------------------------------------------------
# 索引
# ---------------------------------------------------------------------------


class HybridIndex:
    def __init__(
        self,
        entries: list[Entry],
        encoder: Any,
        config: dict[str, Any] | None = None,
        token_counter: Any | None = None,
    ) -> None:
        self.config = config or {}
        self.token_counter = token_counter or estimate_tokens
        ret = self.config.get("retrieval", {}) if isinstance(self.config, dict) else {}
        self.cfg = RetrievalConfig(
            **{
                k: v
                for k, v in ret.items()
                if k in RetrievalConfig.__dataclass_fields__ and not isinstance(v, list)
            }
        )
        self.entries = [
            e
            for e in entries
            if e.status == "promoted"
            and e.health != "down"
            # availability 与 status 分离：unavailable/disabled 退出默认执行候选。
            and e.availability not in {"unavailable", "disabled"}
        ]
        self.encoder = encoder
        self.vocab: set[str] = set()
        texts: list[str] = []
        for e in self.entries:
            text = e.text_for_dense()
            texts.append(text)
            self.vocab.update(t.lower() for t in IDENT_RE.findall(text))
            if e.is_tool:
                register_tool_sig(e.name, e.sig)
        self.vectors = self.encoder.encode(texts) if texts else np.zeros((0, 1), dtype=np.float32)
        if len(self.vectors) and self.vectors.shape[0] != len(self.entries):
            raise RuntimeError("编码器返回的向量数量与条目数量不一致")
        self._bm25_corpus: list[list[str]] = []
        weights = self.cfg.bm25_weights or {}
        for e in self.entries:
            toks: list[str] = []
            if e.is_skill:
                toks += tokenize(e.name) * int(weights.get("name", 3))
                toks += tokenize(e.use_when) * int(weights.get("use_when", 1))
                toks += tokenize(e.description) * int(weights.get("use_when", 1))
            else:
                toks += tokenize(e.name) * int(weights.get("name", 3))
                toks += tokenize(e.use_when) * int(weights.get("use_when", 1))
                toks += tokenize(" ".join(s.p for s in e.sig)) * int(weights.get("param", 2))
            self._bm25_corpus.append(toks or ["__empty__"])
        if BM25Okapi is not None and self._bm25_corpus:
            self._bm25 = BM25Okapi(self._bm25_corpus)
        else:
            self._bm25 = None
        self._by_id = {e.id: e for e in self.entries}
        self._warmup()
        self._by_name: dict[str, Entry] = {}
        for e in self.entries:
            self._by_name.setdefault(e.name, e)
            self._by_name.setdefault(e.id, e)

    def _warmup(self) -> None:
        # 把 jieba 首次加载成本挪到装配阶段，热路径只算检索。
        try:
            tokenize("预热")
        except Exception:
            pass

    # -- 公共接口 ---------------------------------------------------------

    def get(self, name_or_id: str) -> Entry | None:
        return self._by_name.get(name_or_id)

    def search(self, descriptions: list[Description], k: int = 3, query_id: str = "") -> SearchResult:
        k = max(1, min(int(k or self.cfg.k), 10))
        descs = [d for d in descriptions if d.text()][: self.cfg.max_descriptions]
        if not descs:
            return SearchResult("none", [], "", query_id=query_id)
        if not self.entries:
            return SearchResult("none", [], "；".join(d.use_when for d in descs), query_id=query_id)

        qvecs = self.encoder.encode([d.text() for d in descs])
        n = len(self.entries)
        rrf = np.zeros(n, dtype=np.float64)
        dense_best = np.full(n, -1.0, dtype=np.float64)
        name_hit = False
        all_parts: set[str] = set()
        for e in self.entries:
            all_parts |= _name_parts(e)

        for i, desc in enumerate(descs):
            dense = np.asarray(self.vectors @ qvecs[i], dtype=np.float64)
            if _has_suspicious_identifier(desc.text(), self.vocab):
                dense = dense * self.cfg.proper_noun_weight
            dense_best = np.maximum(dense_best, dense)
            q_tokens = tokenize(desc.text())
            if any(tok in all_parts for tok in q_tokens):
                name_hit = True
            for rank, idx in enumerate(np.argsort(-dense, kind="stable")):
                rrf[idx] += 1.0 / (self.cfg.k_rrf + rank + 1)
            if self._bm25 is not None and q_tokens:
                sparse = np.asarray(self._bm25.get_scores(q_tokens), dtype=np.float64)
                order = np.argsort(-sparse, kind="stable")
                for rank, idx in enumerate(order):
                    if sparse[idx] <= 0:
                        break
                    rrf[idx] += 1.0 / (self.cfg.k_rrf + rank + 1)

        kind_weight = np.array(
            [self.cfg.skill_weight if e.is_skill else self.cfg.tool_weight for e in self.entries],
            dtype=np.float64,
        )
        # degraded 降权；unknown 不降权但会在回包里明示「未验证」，绝不伪装成 ready。
        availability_weight = np.array(
            [self._availability_weight(e) for e in self.entries], dtype=np.float64
        )
        final = rrf * kind_weight * availability_weight
        order = list(np.argsort(-final, kind="stable"))
        order = [i for i in order if final[i] > 0] or order[:k]
        # 去重只对头部做，否则 1000 条时是 O(n^2) 的点积。
        head_n = max(k * 4, 12)
        head = dedupe_ranked(order[:head_n], self.entries, self.vectors, self.cfg.dedupe_similarity)
        order = head + order[head_n:]
        order = collapse_groups(order, self.entries, self.cfg.group_collapse_min)

        top_dense = float(np.max(dense_best)) if n else 0.0
        if name_hit or top_dense >= self.cfg.dense_threshold_ok:
            match = "ok"
        elif top_dense >= self.cfg.dense_threshold_partial:
            match = "partial"
        else:
            match = "none"

        gap = "；".join(d.use_when for d in descs) if match != "ok" else ""
        candidates: list[Candidate] = []
        if match != "none":
            for item in order:
                if isinstance(item, tuple) and item[0] == "group":
                    _, group_name, members = item
                    candidates.append(
                        Candidate(
                            id=f"group:{group_name}",
                            kind=KIND_GROUP,
                            name=f"{group_name}.*",
                            use_when=f"{group_name} 相关操作（组内 {len(members)} 条）",
                            group=group_name,
                            hint=f'加 scope="{group_name}" 或直接 search 组内工具',
                        )
                    )
                else:
                    e = self.entries[item]
                    candidates.append(self._candidate(e))
                if len(candidates) >= k:
                    break
        candidates, tool_limit, sig_limit, use_when_limit = self._fit_budget(candidates, match, gap, query_id)
        if match == "none":
            candidates = []
        return SearchResult(
            match,
            candidates,
            gap,
            skill_tool_limit=tool_limit,
            sig_limit=sig_limit,
            use_when_limit=use_when_limit,
            query_id=query_id,
        )

    def _availability_weight(self, entry: Entry) -> float:
        if entry.availability == "degraded":
            return float(self.cfg.degraded_weight)
        if entry.availability == "unknown":
            return float(self.cfg.unknown_weight)
        return 1.0

    def nearest(self, text: str, k: int = 3) -> list[Entry]:
        if not self.entries:
            return []
        q = self.encoder.encode([text])[0]
        scores = np.asarray(self.vectors @ q)
        order = np.argsort(-scores)[:k]
        return [self.entries[i] for i in order]

    # -- 内部 -------------------------------------------------------------

    def _candidate(self, e: Entry) -> Candidate:
        if e.is_skill:
            return Candidate(
                id=e.id,
                kind=KIND_SKILL,
                name=e.name,
                use_when=e.use_when,
                files=list(e.files),
                tools=list(e.tools),
                skill_digest=e.skill_digest,
                catalog_digest=e.catalog_digest,
            )
        return Candidate(
            id=e.id,
            kind=KIND_TOOL,
            name=e.name,
            use_when=e.use_when,
            sig=list(e.sig),
            group=e.group,
            availability=e.availability,
        )

    def _fit_budget(
        self, candidates: list[Candidate], match: str, gap: str, query_id: str = ""
    ) -> tuple[list[Candidate], int, int, int]:
        """按真实 tokenizer 记账：先砍附工具，再砍可选签名，最后才砍第 3 条候选。"""
        budget = self.cfg.token_budget

        def payload(cands: list[Candidate], skill_tools: int, sig_limit: int, use_when: int) -> str:
            data = {
                "match": match,
                "candidates": [
                    c.to_dict(max_use_when=use_when, sig_limit=sig_limit, skill_tool_limit=skill_tools)
                    for c in cands
                ],
                "gap": gap or None,
            }
            if query_id:
                data["query_id"] = query_id
            return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

        attempts: list[tuple[int, int, int, int]] = []
        for use_when in (30, 24, 20):
            for sig_limit in (3, 2, 1, 0):
                attempts.append((3, 2, sig_limit, use_when))
        for sig_limit in (3, 2, 1):
            attempts.append((2, 2, sig_limit, 30))
        for sig_limit in (3, 2, 1):
            attempts.append((2, 1, sig_limit, 30))
        attempts.append((1, 1, 1, 30))

        for count, skill_tools, sig_limit, use_when in attempts:
            cands = candidates[:count]
            if not cands:
                continue
            text = payload(cands, skill_tools, sig_limit, use_when)
            if self.token_counter(text) <= budget:
                return cands, skill_tools, sig_limit, use_when
        return candidates[:1], 1, 1, 30


def estimate_tokens(text: str) -> int:
    """保守估算：CJK 按 1 token/字，ASCII 词按 1.4，标点按 0.5。"""
    if not text:
        return 0
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    ascii_words = len(re.findall(r"[A-Za-z0-9_.]+", text))
    rest = len(re.sub(r"[\u4e00-\u9fff]", "", re.sub(r"[A-Za-z0-9_.]+", "", text)))
    return int(math.ceil(cjk + ascii_words * 1.4 + rest * 0.5))
