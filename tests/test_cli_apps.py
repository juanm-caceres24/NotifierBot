"""CLI tests (clean auto-bootstrap, --with-demo idempotency, flags) and domain-agnostic core audit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"


def _run_cli(script_rel: str, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{SRC_DIR}:{env.get('PYTHONPATH', '')}".rstrip(":")
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / script_rel), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


class TestCliApps(unittest.TestCase):
    def test_clean_clone_auto_bootstrap_then_with_demo_idempotent_and_run_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            cfg_path = workdir / "configs" / "notifier.json"
            self.assertFalse(cfg_path.exists())

            # 1) Running notifier_app.py --once in an empty dir auto-bootstraps configs/notifier.json
            p1 = _run_cli("apps/notifier_app.py", ["--once"], cwd=workdir)
            self.assertEqual(p1.returncode, 0, msg=p1.stderr)
            self.assertTrue(cfg_path.is_file())
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(raw["sources"], [])
            self.assertEqual(raw["channels"], [])
            self.assertEqual(raw["routes"], [])

            # 2) Run init_config_app.py --with-demo on top of existing empty notifier.json (twice -> idempotent)
            p2 = _run_cli("apps/init_config_app.py", ["--with-demo"], cwd=workdir)
            self.assertEqual(p2.returncode, 0, msg=p2.stderr)
            p3 = _run_cli("apps/init_config_app.py", ["--with-demo"], cwd=workdir)
            self.assertEqual(p3.returncode, 0, msg=p3.stderr)
            self.assertIn("already registered", p3.stdout)

            raw_after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(len(raw_after["sources"]), 1)
            self.assertEqual(len(raw_after["channels"]), 1)
            self.assertEqual(len(raw_after["routes"]), 1)

            # 3) --dry-run --once outputs synthetic demo event without persisting state.json
            p4 = _run_cli("apps/notifier_app.py", ["--dry-run", "--once", "--quiet"], cwd=workdir)
            self.assertEqual(p4.returncode, 0, msg=p4.stderr)
            self.assertIn("[DRY-RUN]", p4.stdout)
            self.assertIn("Synthetic event #1", p4.stdout)
            self.assertFalse((workdir / "data" / "state.json").exists())

            # 4) Real --once delivers event #1 and persists atomic state.json
            p5 = _run_cli("apps/notifier_app.py", ["--once", "--quiet"], cwd=workdir)
            self.assertEqual(p5.returncode, 0, msg=p5.stderr)
            self.assertIn("Synthetic event #1", p5.stdout)
            self.assertTrue((workdir / "data" / "state.json").is_file())

            # 5) --test-send sends diagnostic notification to console channel
            p6 = _run_cli("apps/notifier_app.py", ["--test-send", "--quiet"], cwd=workdir)
            self.assertEqual(p6.returncode, 0, msg=p6.stderr)
            self.assertIn("NotifierBot — Test Notification", p6.stdout)

            # 6) --max-cycles 1 exits cleanly with code 0
            p7 = _run_cli("apps/notifier_app.py", ["--max-cycles", "1", "--quiet"], cwd=workdir)
            self.assertEqual(p7.returncode, 0, msg=p7.stderr)
            self.assertIn("Synthetic event #2", p7.stdout)

    def test_invalid_config_exits_with_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            bad_cfg = workdir / "bad.json"
            bad_cfg.write_text('{"unknown_key": true, "sources": [], "channels": [], "routes": []}', encoding="utf-8")
            proc = _run_cli("apps/notifier_app.py", [str(bad_cfg)], cwd=workdir)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Configuration error", proc.stderr)

            missing = _run_cli("apps/notifier_app.py", [str(workdir / "does_not_exist.json")], cwd=workdir)
            self.assertEqual(missing.returncode, 2)
            self.assertIn("not found", missing.stderr)


class TestDomainAgnosticCoreAudit(unittest.TestCase):
    """Guarantee src/notifierbot/ contains zero domain-specific trading terms."""

    def test_core_source_contains_no_trading_terminology(self) -> None:
        forbidden = (
            "tradingbot",
            "binance",
            "ohlcv",
            "candle",
            "triple_barrier",
            "btcusdt",
            "timeframe",
            "take_profit",
            "stop_loss",
        )
        py_files = sorted((SRC_DIR / "notifierbot").rglob("*.py"))
        self.assertGreaterEqual(len(py_files), 10)
        for py_file in py_files:
            content = py_file.read_text(encoding="utf-8").lower()
            for term in forbidden:
                self.assertNotIn(
                    term,
                    content,
                    msg=f"Domain-specific term '{term}' leaked into core file {py_file}",
                )


if __name__ == "__main__":
    unittest.main()
