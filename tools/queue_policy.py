"""Shared decision for continuing a finite queue, independent of who plays it."""


def can_continue(enabled, repeat, spotify_only):
    # Unknown mode is unsafe at a handoff. Never compete with a repeating player.
    return bool(enabled and repeat == 'off' and spotify_only)
