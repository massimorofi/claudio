"""Surgical fix for gen_seed.py: replace only the outdated seed tuple line."""
from pathlib import Path

path = Path(__file__).resolve().parent / "gen_seed.py"
old_line = "print((2024, 1, 1))\n"
new_line = "print((2026, 12, 4))\n"

text = path.read_text(encoding="utf-8")
if old_line not in text:
    raise SystemExit("outdated tuple line not found in gen_seed.py")
path.write_text(text.replace(old_line, new_line, 1), encoding="utf-8")
print(f"patched {path}")
