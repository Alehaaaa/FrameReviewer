"""Qt-free planning for resident decoded frames."""

LOOKAHEAD_SECONDS = 4.0
MAX_LOOKAHEAD_FRAMES = 96


def planned_frames(frame, direction, low, high, count, fps, capacity,
                   mode, loop, *, prefetch_only=False, scrub=False):
    """Return playback-priority order, including a small scrub-back tail."""
    if mode == 'off':
        return [frame]
    if not low <= frame <= high:
        # An explicit scrub outside the marks is still a valid request.
        low, high, loop = 0, count - 1, False
        mode = 'lookahead'
    span = high - low + 1
    if mode == 'region' and span <= capacity:
        # Keep the entire explicit region only when it fits the budget.
        return [frame] + [i for i in range(low, high + 1) if i != frame]
    limit = min(span, capacity, MAX_LOOKAHEAD_FRAMES,
                max(2, int(LOOKAHEAD_SECONDS * fps)))
    behind = min(limit // (2 if scrub else 4), (frame - low if direction > 0 else high - frame))
    result = [frame]
    step = direction
    current = frame
    for _ in range(limit - behind - 1):
        current += step
        if not low <= current <= high:
            if not loop:
                break
            current = low if step > 0 else high
        result.append(current)
    if prefetch_only:
        return result
    seen = set(result)
    # Near an unlooped endpoint, use the spare space for recent frames.
    current = frame - step
    while len(result) < limit and low <= current <= high and current not in seen:
        result.append(current)
        current -= step
    return result
