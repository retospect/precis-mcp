"""Rebuild the generated call-form edits after a rebase.

Each layer plans edits against the original UTF-8 source. The CLI uses the
same result for dry runs, hand-work lists and writes, so a coordinator can
inspect a batch without maintaining a separate survey implementation.
"""
