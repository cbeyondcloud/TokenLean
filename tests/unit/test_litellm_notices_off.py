"""#248: litellm prints "Provider List" notices on OpenRouter calls, between the request
lines an operator reads. Run in a fresh interpreter so no other test's import decides it."""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent


def test_the_proxy_switches_litellm_notices_off():
    code = "import main, litellm; print(litellm.suppress_debug_info)"
    out = subprocess.run([sys.executable, "-c", code], cwd=str(REPO / "src" / "proxy"),
                         capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "True"
