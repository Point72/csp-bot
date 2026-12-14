"""csp-bot imports without the dashboard extra installed."""

import subprocess
import sys


def test_csp_bot_imports_without_nh3():
    code = "import sys; sys.modules['nh3'] = None; import csp_bot; from csp_bot import BotDashboard; print('ok')"
    result = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().endswith("ok")
