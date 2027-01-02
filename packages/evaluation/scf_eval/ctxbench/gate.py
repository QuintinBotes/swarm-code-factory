"""Gates over a live summary or a proxy result: exit 0 pass, 1 fail, 2 invalid.

The live score is held to one committed bar, ``live-bar.json`` beside this file
(:func:`load_score_bar`), stored with the baseline it was derived from (#249).
Without the file no live run passes; a bar from another question set or corpus
has to be set again. Hallucination keeps spec J's figures: at most 5.6%
(:data:`ACCEPTANCE`) or 7% (:data:`FLOOR`). The median ask may use at most
:data:`TOKENS_P50_CEILING` tokens, set from the same baseline. The figures are
compared as they are, never rounded to the published precision. A run also fails
when its score falls more than ``noise`` (0.05) below a given baseline run. The proxy fails when
any question's evidence hit goes from true to false, or when p50 bundle tokens
rise more than 10% over the baseline; a baseline from another bank or corpus
is invalid. It also holds p50 to :data:`PROXY_TOKENS_P50_CEILING`, but a proxy
bundle is assembled within an 8,000-token budget and cannot reach it: it only
matters if that budget is raised.

An invalid run is never a pass: a run with invalid asks, one that does not
cover every question of the bank with :data:`ASKS_PER_QUESTION` asks, or a
baseline without the arm's score or taken on another bank.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "ACCEPTANCE",
    "ASKS_PER_QUESTION",
    "FLOOR",
    "PROXY_TOKENS_P50_CEILING",
    "TOKENS_P50_CEILING",
    "Bar",
    "GateResult",
    "ScoreBar",
    "gate_live",
    "gate_proxy",
    "load_score_bar",
]

ASKS_PER_QUESTION = 3
#: The live lane's ceiling on the median ask: every token the agent used, over all its turns
#: (owner decision on #249, from a baseline of 49,552).
TOKENS_P50_CEILING = 60_000
#: Spec J §2.4's ceiling on the median context size, for one assembled bundle.
PROXY_TOKENS_P50_CEILING = 17_800


@dataclass(frozen=True)
class Bar:
    max_hallucination: float
    max_tokens_p50: int


ACCEPTANCE = Bar(max_hallucination=0.056, max_tokens_p50=TOKENS_P50_CEILING)
FLOOR = Bar(max_hallucination=0.07, max_tokens_p50=TOKENS_P50_CEILING)

SCORE_BAR_PATH = Path(__file__).with_name("live-bar.json")


@dataclass(frozen=True)
class ScoreBar:
    """The lowest passing score, and the baseline it was derived from."""

    min_score: float
    baseline_score: float
    baseline_runs: int
    content_hash: str
    corpus_hash: str
    commit: str
    model: str
    date: str

    def __str__(self) -> str:
        return (
            f"score bar {self.min_score} from baseline {self.baseline_score}"
            f" ({self.baseline_runs} run(s), {self.model}, commit {self.commit}, {self.date})"
        )


def load_score_bar() -> ScoreBar | None:
    """The committed bar, or ``None`` while none is set."""
    if not SCORE_BAR_PATH.exists():
        return None
    return ScoreBar(**json.loads(SCORE_BAR_PATH.read_text(encoding="utf-8")))


_EXIT = {"pass": 0, "fail": 1, "invalid": 2}


@dataclass(frozen=True)
class GateResult:
    status: Literal["pass", "fail", "invalid"]
    reasons: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return _EXIT[self.status]


def _verdict(failures: list[str]) -> GateResult:
    return GateResult("fail", tuple(failures)) if failures else GateResult("pass")


def gate_live(
    summary: Mapping[str, Any],
    *,
    score_bar: ScoreBar | None,
    bar: Bar = FLOOR,
    baseline: Mapping[str, Any] | None = None,
    arm: str = "forge",
    noise: float = 0.05,
) -> GateResult:
    """Gate ``summary.json``'s ``arm`` against the bars and an optional baseline summary."""
    if not summary.get("valid"):
        return GateResult("invalid", ("the run has invalid asks",))
    figures = (summary.get("arms") or {}).get(arm)
    if not figures or figures.get("tokens_p50") is None:
        return GateResult("invalid", (f"no {arm} arm with token figures in the summary",))
    asks = {qid: len(str(v).split("/")) for qid, v in (figures.get("verdicts") or {}).items()}
    expected = summary.get("questions")
    if not expected or asks != dict.fromkeys(expected, ASKS_PER_QUESTION):
        reason = f"the {arm} arm does not cover every question with {ASKS_PER_QUESTION} asks"
        return GateResult("invalid", (reason,))
    if score_bar is None:
        return GateResult("invalid", ("no score bar is set yet (#249)",))
    for name, key, taken_on in (
        ("question set", "content_hash", score_bar.content_hash),
        ("corpus", "corpus_hash", score_bar.corpus_hash),
    ):
        if summary.get(key) != taken_on:
            reason = f"the score bar was set on another {name}: it must be set again"
            return GateResult("invalid", (reason,))
    base = None
    if baseline is not None:
        base = ((baseline.get("arms") or {}).get(arm) or {}).get("score")
        if base is None:
            return GateResult("invalid", (f"the baseline has no {arm} score",))
        if baseline.get("content_hash") != summary.get("content_hash"):
            return GateResult("invalid", ("the baseline was taken on a different bank",))
    score, hallucination = figures["score"], figures["hallucination"]
    failures = []
    # shortcut: summary.json holds four decimals, which cannot flip a comparison on a bank
    # under 100 questions (the first is at 113); store more decimals before gating a larger one.
    if score < score_bar.min_score:
        failures.append(f"score {score:.4f} below {score_bar.min_score}")
    if hallucination > bar.max_hallucination:
        failures.append(f"hallucination {hallucination:.2%} above {bar.max_hallucination:.1%}")
    if figures["tokens_p50"] > bar.max_tokens_p50:
        failures.append(f"p50 tokens {figures['tokens_p50']:.0f} above {bar.max_tokens_p50}")
    if base is not None and score < base - noise:
        failures.append(f"score {score:.4f} regressed more than {noise} from {base:.4f}")
    return _verdict(failures)


def gate_proxy(
    result: Mapping[str, Any],
    *,
    baseline: Mapping[str, Any] | None = None,
    token_slack: float = 0.10,
) -> GateResult:
    """Gate a ``proxy-result.json`` against a committed ``proxy-baseline.json``."""
    if result.get("kind") != "ctxbench-proxy" or not result.get("hits"):
        return GateResult("invalid", ("not a ctxbench proxy result",))
    failures = []
    if result["tokens_p50"] > PROXY_TOKENS_P50_CEILING:
        failures.append(
            f"p50 bundle tokens {result['tokens_p50']} above {PROXY_TOKENS_P50_CEILING}"
        )
    if baseline is None:
        return _verdict(failures)
    if baseline.get("content_hash") != result.get("content_hash"):
        return GateResult("invalid", ("the baseline was taken on a different bank",))
    if baseline.get("corpus_hash") != result.get("corpus_hash"):
        return GateResult("invalid", ("the baseline was taken on another corpus",))
    failures += [
        f"{qid}: evidence hit lost"
        for qid, hit in sorted(baseline["hits"].items())
        if hit and not result["hits"].get(qid)
    ]
    limit = baseline["tokens_p50"] * (1 + token_slack)
    if result["tokens_p50"] > limit:
        failures.append(f"p50 bundle tokens {result['tokens_p50']} above {limit:.1f}")
    return _verdict(failures)
