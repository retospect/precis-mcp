"""Parse stringified selector batches without importing a storage handler."""


def bracketed_id_list(raw: str) -> list[str] | None:
    """Return nonempty selectors from a bracketed batch, or None."""
    value = raw.strip()
    if len(value) < 3 or not (value.startswith("[") and value.endswith("]")):
        return None
    items = [item.strip().strip("'\"").strip() for item in value[1:-1].split(",")]
    return items if items and all(items) else None
