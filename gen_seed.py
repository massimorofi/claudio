from pathlib import Path

seed = (2026, 12, 4)
print(seed)
Path(__file__).with_name("seed_data.txt").write_text(f"{seed}\n", encoding="utf-8")
