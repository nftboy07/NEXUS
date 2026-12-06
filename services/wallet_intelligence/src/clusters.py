"""Related-wallet HYPOTHESES. Emitted ONLY when >=2 independent signal
types are present among: shared funding source; same-token transfers
within a block window; direct prior interaction; repeated similar
timing/size pattern. One signal alone -> no output.

Always a hypothesis: every output ships with evidence AND alternative
explanations (exchange batching, common infrastructure, coincidence).
Never 'same owner' / 'controlled by' language.

Scale: find_hypotheses() builds one RelationIndex per refresh (O(rows)) and
only evaluates candidate pairs that already share a funder, a direct
transfer, or a same-token block bucket — any pair with >=2 signals has at
least one of those three, so no qualifying pair is missed. Groups larger
than MAX_GROUP_SIZE (hub funders such as routers, mint address 0x0, or a
token bucket with hundreds of recipients) are not expanded into pairs:
pairing every wallet a router touched is the "common infrastructure"
alternative, not a relation clue. Such pairs can still surface via a
direct transfer. Skipped groups are counted in the refresh log.
"""
from __future__ import annotations

import bisect
from itertools import combinations
from typing import Optional

from models import RelationHypothesis, RelationSignal

ALTERNATIVES = [
    "exchange batching (a custodian may originate both funding paths)",
    "common infrastructure (shared RPC/relayer/market-maker flows)",
    "coincidence (shared funding sources and timing occur by chance at scale)",
]

SAME_TOKEN_WINDOW_BLOCKS = 500
SIMILAR_PATTERN_TOLERANCE = 0.25
FUNDING_DEPTH = 3  # first N inbound transfers count as funding
MAX_GROUP_SIZE = 50


class RelationIndex:
    """Per-refresh lookup tables over one chain's transfer rows."""

    def __init__(self, rows: list[dict]):
        self.inbound: dict[str, list[dict]] = {}
        self.outbound: dict[str, list[dict]] = {}
        self.direct: dict[tuple[str, str], list[dict]] = {}
        for r in rows:
            self.inbound.setdefault(r["recipient"], []).append(r)
            self.outbound.setdefault(r["sender"], []).append(r)
            s, d = r["sender"], r["recipient"]
            if s != d:
                self.direct.setdefault((s, d) if s < d else (d, s), []).append(r)
        for v in self.inbound.values():
            v.sort(key=lambda r: int(r["block_number"]))
        # wallet -> token -> inbound (block, sender), sorted by block; the
        # parallel token_block_nums map keeps the bare block lists _min_gap
        # bisects on, so they are built once per refresh, not per pair.
        self.token_blocks: dict[str, dict[str, list[tuple[int, str]]]] = {}
        self.token_block_nums: dict[str, dict[str, list[int]]] = {}
        self._funders: dict[str, frozenset[str]] = {}
        for w, rs in self.inbound.items():
            tb: dict[str, list[tuple[int, str]]] = {}
            for r in rs:
                tb.setdefault(r["token"], []).append((int(r["block_number"]), r["sender"]))
            self.token_blocks[w] = tb
            self.token_block_nums[w] = {t: [b for b, _ in es] for t, es in tb.items()}
            self._funders[w] = frozenset(r["sender"] for r in rs[:FUNDING_DEPTH])
        self.out_avg: dict[str, tuple[int, float]] = {
            w: (len(rs), sum(int(r["amount"]) for r in rs) / len(rs))
            for w, rs in self.outbound.items()
        }

    def funders(self, w: str) -> frozenset[str]:
        return self._funders.get(w, frozenset())


def _min_gap(
    xs: list[tuple[int, str]], ys: list[tuple[int, str]], ys_blocks: list[int],
    excluded: set[str], window: int,
) -> Optional[int]:
    """Smallest block gap <= window between an inbound to a (xs) and an
    inbound to b (ys, with precomputed ys_blocks) that came from DIFFERENT
    senders, neither of which is in `excluded`. One sender paying both
    wallets is a single event — it is the shared-funding signal, not a
    second independent one."""
    best: Optional[int] = None
    for xb, xs_ in xs:
        if xs_ in excluded:
            continue
        i = bisect.bisect_left(ys_blocks, xb)
        for step, j in ((-1, i - 1), (1, i)):
            while 0 <= j < len(ys):
                yb, ys_ = ys[j]
                g = abs(xb - yb)
                if g > window or (best is not None and g >= best):
                    break
                if ys_ != xs_ and ys_ not in excluded:
                    best = g
                    break
                j += step
    return best


def _detect(a: str, b: str, idx: RelationIndex, window_blocks: int, hypotheses_only: bool = False):
    """Which of the four signal kinds exist between a and b, with the raw
    material needed to build their evidence. Cheap detection runs for every
    candidate pair; evidence is materialized only for pairs that qualify.

    hypotheses_only: skip the token-window scan when no other kind exists —
    one kind alone can never reach the 2-signal hypothesis threshold, so the
    pair is dead regardless of what the scan would find."""

    # 1) shared funding source: same sender among both wallets' first inbounds
    fa = idx._funders.get(a)
    fb = idx._funders.get(b)
    shared = fa & fb if (fa and fb) else frozenset()

    # 3) direct prior interaction (a->b or b->a transfer exists)
    direct = idx.direct.get((a, b) if a < b else (b, a), []) if a != b else []

    # 4) similar size pattern across both wallets' outbound activity
    a_n, a_avg = idx.out_avg.get(a, (0, 0.0))
    b_n, b_avg = idx.out_avg.get(b, (0, 0.0))
    pattern = (
        a_n >= 2 and b_n >= 2 and a_avg > 0
        and abs(a_avg - b_avg) / a_avg <= SIMILAR_PATTERN_TOLERANCE
    )

    gaps: dict[str, int] = {}
    if not hypotheses_only or shared or direct or pattern:
        # 2) same-token inbound transfers within a block window (both sides),
        # from distinct senders other than a/b/shared funders, so the evidence
        # never re-uses the transfers behind signals 1 or 3.
        a_tb = idx.token_blocks.get(a, {})
        b_tb = idx.token_blocks.get(b, {})
        excluded = (shared | {a, b}) if shared else {a, b}
        for token in a_tb.keys() & b_tb.keys():
            g = _min_gap(a_tb[token], b_tb[token], idx.token_block_nums[b][token], excluded, window_blocks)
            if g is not None:
                gaps[token] = g
    return shared, gaps, direct, pattern, a_n, a_avg, b_n, b_avg


def _materialize(a: str, b: str, idx: RelationIndex, detected, window_blocks: int) -> list[RelationSignal]:
    shared, gaps, direct, pattern, a_n, a_avg, b_n, b_avg = detected
    signals: list[RelationSignal] = []
    if shared:
        evid = [
            r for r in idx.inbound.get(a, []) + idx.inbound.get(b, [])
            if r["sender"] in shared
        ]
        signals.append(RelationSignal(
            kind="shared_funding_source",
            evidence={
                "funders": sorted(shared),
                "tx_hashes": list(dict.fromkeys(r["tx_hash"] for r in evid))[:10],
            },
        ))
    if gaps:
        signals.append(RelationSignal(
            kind="same_token_window",
            evidence={
                "tokens": sorted(gaps),
                "min_block_gap": min(gaps.values()),
                "window_blocks": window_blocks,
                "independence": "only inbound pairs from distinct senders, excluding a, b and shared funders",
            },
        ))
    if direct:
        signals.append(RelationSignal(
            kind="direct_interaction",
            evidence={
                "direction": f"{direct[0]['sender']}->{direct[0]['recipient']}",
                "tx_hashes": list(dict.fromkeys(r["tx_hash"] for r in direct))[:10],
                "count": len(direct),
            },
        ))
    if pattern:
        signals.append(RelationSignal(
            kind="similar_pattern",
            evidence={
                "a_avg_amount": int(a_avg),
                "b_avg_amount": int(b_avg),
                "a_txs": a_n,
                "b_txs": b_n,
                "tolerance": SIMILAR_PATTERN_TOLERANCE,
            },
        ))
    return signals


def _signals(a: str, b: str, idx: RelationIndex, window_blocks: int) -> list[RelationSignal]:
    return _materialize(a, b, idx, _detect(a, b, idx, window_blocks), window_blocks)


def find_signals(
    a: str,
    b: str,
    rows: list[dict],
    window_blocks: int = SAME_TOKEN_WINDOW_BLOCKS,
    index: Optional[RelationIndex] = None,
) -> list[RelationSignal]:
    """All detectable relation signals between wallets a and b."""
    return _signals(a.lower(), b.lower(), index or RelationIndex(rows), window_blocks)


def _build(a: str, b: str, chain_id: int, signals: list[RelationSignal]) -> Optional[RelationHypothesis]:
    if len(signals) < 2:
        return None
    confidence = "high" if len(signals) >= 3 else "medium"
    return RelationHypothesis(
        address_a=min(a, b),
        address_b=max(a, b),
        chain_id=chain_id,
        signals=signals,
        confidence=confidence,
        alternatives=ALTERNATIVES,
        description=(
            f"HYPOTHESIS: {a} and {b} show {len(signals)} independent relation "
            f"signals ({', '.join(s.kind for s in signals)}). This is a clue, "
            "not evidence of common ownership; see alternatives."
        ),
    )


def hypothesize(
    a: str, b: str, chain_id: int, rows: list[dict], index: Optional[RelationIndex] = None,
) -> Optional[RelationHypothesis]:
    """Return a hypothesis only with >=2 independent signal types."""
    return _build(a, b, chain_id, find_signals(a, b, rows, index=index))


def candidate_pairs(
    idx: RelationIndex,
    window_blocks: int = SAME_TOKEN_WINDOW_BLOCKS,
    max_group: int = MAX_GROUP_SIZE,
) -> tuple[set[tuple[str, str]], int]:
    """Pairs sharing a funder, a direct transfer, or a same-token block
    bucket. Returns (pairs, groups_skipped_as_hubs)."""
    pairs: set[tuple[str, str]] = set()
    skipped = 0

    def expand(group: set[str]) -> None:
        nonlocal skipped
        if len(group) < 2:
            return
        if len(group) > max_group:
            skipped += 1
            return
        pairs.update(combinations(sorted(group), 2))

    for key in idx.direct:
        pairs.add(key)

    by_funder: dict[str, set[str]] = {}
    for w in idx.inbound:
        for f in idx._funders.get(w, ()):
            by_funder.setdefault(f, set()).add(w)
    for g in by_funder.values():
        expand(g)

    # |ba - bb| <= window  =>  bucket(ba), bucket(bb) differ by at most 1.
    # The union g_b | g_{b+1} decides hub-skipping exactly as a wholesale
    # expand would, but intra-bucket pairs are emitted once per bucket
    # (when either adjacent union qualifies) and cross pairs once per
    # qualifying boundary, instead of regenerating C(union, 2) per bucket.
    w = max(1, window_blocks)
    buckets: dict[tuple[str, int], set[str]] = {}
    for wallet, tb in idx.token_blocks.items():
        for token, blocks in tb.items():
            for blk, _ in blocks:
                buckets.setdefault((token, blk // w), set()).add(wallet)
    prev_token, prev_bkt, prev_ok = None, -1, False
    for (token, bkt), g in sorted(buckets.items()):
        if token != prev_token or bkt != prev_bkt + 1:
            prev_ok = False
        nxt = buckets.get((token, bkt + 1))
        union = g | nxt if nxt is not None else g
        ok = len(union) <= max_group
        if not ok:
            skipped += 1
        if (prev_ok or ok) and len(g) >= 2:
            pairs.update(combinations(sorted(g), 2))
        if ok and nxt:
            pairs.update(
                (x, y) if x < y else (y, x)
                for x in g for y in nxt if x != y
            )
        prev_token, prev_bkt, prev_ok = token, bkt, ok
    return pairs, skipped


def find_hypotheses(
    chain_id: int,
    rows: list[dict],
    stats: Optional[dict] = None,
) -> list[RelationHypothesis]:
    idx = RelationIndex(rows)
    pairs, skipped = candidate_pairs(idx)
    out = []
    for a, b in sorted(pairs):
        det = _detect(a, b, idx, SAME_TOKEN_WINDOW_BLOCKS, hypotheses_only=True)
        shared, gaps, direct, pattern = det[0], det[1], det[2], det[3]
        if bool(shared) + bool(gaps) + bool(direct) + pattern < 2:
            continue
        h = _build(a, b, chain_id, _materialize(a, b, idx, det, SAME_TOKEN_WINDOW_BLOCKS))
        if h:
            out.append(h)
    if stats is not None:
        stats.update({"candidate_pairs": len(pairs), "hub_groups_skipped": skipped,
                      "hypotheses": len(out)})
    return out
