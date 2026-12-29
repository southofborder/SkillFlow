"""Read JavaScript member paths without invoking the analyzed source."""
import re


_ID = r"[A-Za-z_$][\w$]*"


def direct_member_path(raw):
    
    direct = re.fullmatch(rf"(?:(?:(?:const|let|var)\s+)?{_ID}\s*=\s*|return\s+)"
                          rf"{_ID}((?:\s*\.\s*{_ID})+)(?:\s+as\s+{_ID})?\s*;?", raw)
    return re.findall(_ID, direct[1]) if direct else []
