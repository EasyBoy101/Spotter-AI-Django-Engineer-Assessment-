import re
import unicodedata


def normalize_city(value):
    normalized = unicodedata.normalize("NFKD", value)
    normalized = normalized.encode("ascii", "ignore").decode("ascii").casefold()
    normalized = re.sub(r"\bsaint\b", "st", normalized)
    normalized = re.sub(r"\bfort\b", "ft", normalized)
    return re.sub(r"[^a-z0-9]+", " ", normalized).strip()
