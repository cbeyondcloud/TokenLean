"""The plugin's scripts are plain files, not a package: put their directory on sys.path."""
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[3] / "plugins" / "delegate"
sys.path.insert(0, str(PLUGIN / "scripts"))
