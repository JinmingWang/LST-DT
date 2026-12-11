"""Run a configured study from a checkout without an editable installation."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from lstdt.studies.__main__ import main

if __name__ == '__main__':
    raise SystemExit(main())
