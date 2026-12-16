def duration(seconds: float | None) -> str:
    """`45s`, `12m 03s` or `1h 02m`; empty for a time nobody recorded."""
    if seconds is None:
        return ""
    whole = round(seconds)
    if whole < 60:
        return f"{whole}s"
    if whole < 3600:
        return f"{whole // 60}m {whole % 60:02d}s"
    return f"{whole // 3600}h {whole % 3600 // 60:02d}m"
