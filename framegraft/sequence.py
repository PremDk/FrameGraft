"""Bounded exact sequence diff and conservative snapshot-based three-way merge."""
from __future__ import annotations

from array import array
from typing import Sequence

from .models import ConflictError, DiffHunk, FrameRef

MAX_MYERS_DISTANCE = 512
MAX_MYERS_WORK = 2_000_000
MAX_ALIGNMENT_CELLS = 1_000_000

Key = tuple[str, str | None]
Run = tuple[int, int, int, int]
Edit = tuple[int, int, tuple[FrameRef, ...]]


def _key(ref: FrameRef) -> Key:
    return ref.frame_hash, ref.audio_hash


def _same(a: Sequence[FrameRef], b: Sequence[FrameRef]) -> bool:
    return len(a) == len(b) and all(_key(x) == _key(y) for x, y in zip(a, b))


def _myers_runs(a: Sequence[Key], b: Sequence[Key]) -> list[Run] | None:
    """Shortest insert/delete script as equal runs, or None on budget exhaustion.

    Myers's farthest-reaching frontier, retaining only the explored diagonals
    for backtracking. Deletion wins ties; equal runs are in forward order.
    """
    n, m = len(a), len(b)
    if not n or not m:
        return []
    if abs(n-m) > MAX_MYERS_DISTANCE:
        return None
    previous = {1: 0}
    trace: list[dict[int, int]] = []
    work = 0
    for d in range(min(n+m, MAX_MYERS_DISTANCE)+1):
        trace.append(previous)
        current: dict[int, int] = {}
        for k in range(-d, d+1, 2):
            work += 1
            if work > MAX_MYERS_WORK:
                return None
            if k == -d or (k != d and previous[k-1] < previous[k+1]):
                x = previous[k+1]
            else:
                x = previous[k-1] + 1
            y = x-k
            while x < n and y < m:
                work += 1
                if work > MAX_MYERS_WORK:
                    return None
                if a[x] != b[y]:
                    break
                x += 1
                y += 1
            current[k] = x
            if x >= n and y >= m:
                # Walk each snake in reverse, skipping the intervening edit.
                runs: list[Run] = []
                x, y = n, m
                for depth in range(d, 0, -1):
                    old = trace[depth]
                    diagonal = x-y
                    insertion = (diagonal == -depth or
                                 (diagonal != depth and old[diagonal-1] < old[diagonal+1]))
                    before_k = diagonal+1 if insertion else diagonal-1
                    before_x = old[before_k]
                    before_y = before_x-before_k
                    start_x = before_x if insertion else before_x+1
                    start_y = before_y+1 if insertion else before_y
                    if x > start_x:
                        runs.append((start_x, x, start_y, y))
                    x, y = before_x, before_y
                if x:
                    runs.append((0, x, 0, y))
                return list(reversed(runs))
        previous = current
    return None


def _change(a0: int, a1: int, b0: int, b1: int, *, coarse: bool = False) -> DiffHunk:
    op = "insert" if a0 == a1 else "delete" if b0 == b1 else "replace"
    return DiffHunk(op=op, start_a=a0, end_a=a1, start_b=b0, end_b=b1, coarse=coarse)


def diff_frames(a: Sequence[FrameRef], b: Sequence[FrameRef]) -> list[DiffHunk]:
    """Exact reconstruction; positional if equal length, bounded Myers otherwise."""
    if len(a) == len(b):
        # A same-duration repair is intentionally a positional comparison,
        # not an attempt to infer moves from identical/repeated frames.
        result: list[DiffHunk] = []
        start = 0
        while start < len(a):
            equal = _key(a[start]) == _key(b[start])
            end = start+1
            while end < len(a) and (_key(a[end]) == _key(b[end])) == equal:
                end += 1
            result.append(DiffHunk(op="equal" if equal else "replace",
                                   start_a=start, end_a=end, start_b=start, end_b=end))
            start = end
        return result

    prefix = 0
    while prefix < min(len(a), len(b)) and _key(a[prefix]) == _key(b[prefix]):
        prefix += 1
    suffix = 0
    while suffix < min(len(a), len(b))-prefix and _key(a[-suffix-1]) == _key(b[-suffix-1]):
        suffix += 1
    end_a, end_b = len(a)-suffix, len(b)-suffix
    result = []
    if prefix:
        result.append(DiffHunk(op="equal", start_a=0, end_a=prefix, start_b=0, end_b=prefix))
    runs = _myers_runs([_key(f) for f in a[prefix:end_a]], [_key(f) for f in b[prefix:end_b]])
    if runs is None:
        # An exact transformation, but not a claim of minimal alignment.
        result.append(_change(prefix, end_a, prefix, end_b, coarse=True))
    else:
        i = j = prefix
        for x0, x1, y0, y1 in runs:
            x0, x1, y0, y1 = x0+prefix, x1+prefix, y0+prefix, y1+prefix
            if i != x0 or j != y0:
                result.append(_change(i, x0, j, y0))
            result.append(DiffHunk(op="equal", start_a=x0, end_a=x1, start_b=y0, end_b=y1))
            i, j = x1, y1
        if i != end_a or j != end_b:
            result.append(_change(i, end_a, j, end_b))
    if suffix:
        result.append(DiffHunk(op="equal", start_a=end_a, end_a=len(a), start_b=end_b, end_b=len(b)))
    return result


def _unique_alignment(a: Sequence[FrameRef], b: Sequence[FrameRef], distance: int) -> bool | None:
    """Prove uniqueness of *matched index pairs* on shortest edit paths.

    Return None when the certificate is too expensive. Unlike comparing two
    tie-breaks, this considers all shortest paths, including matches across the
    trimmed common prefix/suffix. Edit order inside a replacement is irrelevant.
    """
    if len(a) > len(b):
        a, b = b, a
    n, m = len(a), len(b)
    matches = (n+m-distance)//2
    if matches == 0:
        return True  # All optimal paths have no matched pairs.
    # Every shortest path's diagonal k satisfies |k| + |k-(n-m)| <= D.
    k_min = (n-m-distance)//2
    k_max = (n-m+distance)//2
    width = min(m+1, distance+1)
    cells = (n+1)*width
    if cells > MAX_ALIGNMENT_CELLS:
        return None
    x, y = [_key(f) for f in a], [_key(f) for f in b]
    inf = distance+1
    forward = array("I", [inf])*cells

    def bounds(i: int) -> tuple[int, int]:
        return max(0, i-k_max), min(m, i-k_min)

    prev_lo, prev_hi = 0, -1
    for i in range(n+1):
        lo, hi = bounds(i)
        offset = i*width
        prev = offset-width
        for j in range(lo, hi+1):
            if i == 0 and j == 0:
                forward[offset+j-lo] = 0
                continue
            cost = inf
            if j > lo:
                cost = min(cost, forward[offset+j-lo-1]+1)
            if i and prev_lo <= j <= prev_hi:
                cost = min(cost, forward[prev+j-prev_lo]+1)
            if i and j and prev_lo <= j-1 <= prev_hi and x[i-1] == y[j-1]:
                cost = min(cost, forward[prev+j-1-prev_lo])
            forward[offset+j-lo] = cost
        prev_lo, prev_hi = lo, hi
    if forward[n*width+m-prev_lo] != distance:
        return None  # Never authorize a merge if the certificate is inconsistent.

    # An equal edge is on some optimal path iff its prefix and suffix
    # distances add to D. Any extra possible pair beyond the LCS length
    # proves a different matching. Count them without storing the pairs.
    possible = 0
    next_cost: list[int] = []
    next_lo, next_hi = 0, -1
    for i in range(n, -1, -1):
        lo, hi = bounds(i)
        row = [inf]*width
        for j in range(hi, lo-1, -1):
            if i == n and j == m:
                row[j-lo] = 0
                continue
            cost = inf
            if j < hi:
                cost = min(cost, row[j-lo+1]+1)
            if i < n and next_lo <= j <= next_hi:
                cost = min(cost, next_cost[j-next_lo]+1)
            if i < n and j < m and next_lo <= j+1 <= next_hi and x[i] == y[j]:
                tail = next_cost[j+1-next_lo]
                cost = min(cost, tail)
                if forward[i*width+j-lo]+tail == distance:
                    possible += 1
                    if possible > matches:
                        return False
            row[j-lo] = cost
        next_cost, next_lo, next_hi = row, lo, hi
    return True if possible == matches else None


def _require_unique(base: Sequence[FrameRef], side: Sequence[FrameRef], hunks: list[DiffHunk]) -> None:
    if len(base) == len(side):
        return  # Explicit positional semantics for same-duration snapshots.
    if any(h.coarse for h in hunks):
        raise ConflictError("Sequence diff budget exceeded; cannot safely align length-changing edits")
    distance = sum(h.end_a-h.start_a+h.end_b-h.start_b for h in hunks if h.op != "equal")
    unique = _unique_alignment(base, side, distance)
    if unique is None:
        raise ConflictError("Alignment proof budget exceeded; cannot safely merge length-changing edits")
    if not unique:
        raise ConflictError("Ambiguous sequence alignment; multiple optimal frame matchings require explicit review")


def _edits(side: Sequence[FrameRef], hunks: list[DiffHunk]) -> list[Edit]:
    return [(h.start_a, h.end_a, tuple(side[h.start_b:h.end_b]))
            for h in hunks if h.op != "equal"]


def _combine(left: list[Edit], right: list[Edit]) -> list[Edit]:
    # Each input is already sorted and internally disjoint. Compare only the
    # next pending edits; once disjoint the earlier one cannot overlap a later one.
    combined: list[Edit] = []
    i = j = 0
    while i < len(left) and j < len(right):
        l, r = left[i], right[j]
        if l == r:
            combined.append(l)
            i += 1
            j += 1
            continue
        a, b, _ = l
        c, d, _ = r
        if (a == b and c <= a <= d) or (c == d and a <= c <= b) or max(a, c) < min(b, d):
            raise ConflictError(f"Overlapping edits in base ranges [{a},{b}) and [{c},{d})")
        if (a, b) < (c, d):
            combined.append(l)
            i += 1
        else:
            combined.append(r)
            j += 1
    combined.extend(left[i:])
    combined.extend(right[j:])
    return combined


def three_way(base: Sequence[FrameRef], left: Sequence[FrameRef],
              right: Sequence[FrameRef]) -> list[FrameRef]:
    # Identical snapshots or a single changed side need no alignment inference.
    if _same(left, right) or _same(base, right):
        return list(left)
    if _same(base, left):
        return list(right)
    ldiff, rdiff = diff_frames(base, left), diff_frames(base, right)
    if any(h.coarse for h in (*ldiff, *rdiff)):
        raise ConflictError("Sequence diff budget exceeded; cannot safely align length-changing edits")
    combined = _combine(_edits(left, ldiff), _edits(right, rdiff))
    # A selected alignment may hide overlaps when a repeated frame matches
    # several locations. Prove both length-changing alignments are unique.
    _require_unique(base, left, ldiff)
    _require_unique(base, right, rdiff)
    result: list[FrameRef] = []
    pos = 0
    for start, end, replacement in combined:
        result.extend(base[pos:start])
        result.extend(replacement)
        pos = end
    result.extend(base[pos:])
    return result
