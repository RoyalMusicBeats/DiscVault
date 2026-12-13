"""Generate sample source data: ~90 MB of incompressible files plus a small text tree."""
import os
import sys
from pathlib import Path

root = Path(sys.argv[1] if len(sys.argv) > 1 else "testenv/data")
(root / "videos").mkdir(parents=True, exist_ok=True)
(root / "documents/notes").mkdir(parents=True, exist_ok=True)
for index in range(1, 4):
    path = root / "videos" / f"clip-{index}.bin"
    if not path.exists():
        path.write_bytes(os.urandom(30 * 1024 * 1024))
for index in range(1, 6):
    (root / "documents" / f"report-{index}.txt").write_text(f"Report {index}\n" * 500)
    (root / "documents/notes" / f"note-{index}.md").write_text(f"# Note {index}\nSample text.\n")
(root / "readme.txt").write_text("Sample data for the fake-disc test environment.\n")
print("Sample data ready in", root)
