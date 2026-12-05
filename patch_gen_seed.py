"""Surgical fix for gen_seed.py: replace only the outdated seed tuple line."""
from pathlib import Path

path = Path(__file__).resolve().parent / "gen_seed.py"
old_line = "seed = (2024, 1, 1)\n"
new_line = "seed = (2026, 12, 4)\n"

text = path.read_text(encoding="utf-8")
if new_line in text:
    print(f"already patched: {path}")
elif old_line in text:
    path.write_text(text.replace(old_line, new_line, 1), encoding="utf-8")
    print(f"patched {path}")
else:
    raise SystemExit("seed tuple line not found in gen_seed.py")
