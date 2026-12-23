import sys
from pathlib import Path

# The scripts under test are plain files, not a package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
