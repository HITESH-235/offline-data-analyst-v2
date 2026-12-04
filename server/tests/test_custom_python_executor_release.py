"""The retained standalone executor fails closed in the release build."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from app.core.constants import CUSTOM_PYTHON_UNAVAILABLE
from app.sandbox.executor import run_isolated


class CustomPythonExecutorReleaseTest(unittest.TestCase):
    def test_direct_function_refuses_before_reading_input_or_creating_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing_input = root / 'missing.csv'
            output = root / 'output'
            with patch('app.sandbox.executor.pd.read_csv') as read_csv, \
                 patch('app.sandbox.executor.os.makedirs') as make_directory:
                with self.assertRaisesRegex(RuntimeError, CUSTOM_PYTHON_UNAVAILABLE):
                    run_isolated(str(missing_input), "open('sentinel','w').write('ran')", str(output))
                read_csv.assert_not_called()
                make_directory.assert_not_called()
            self.assertFalse(output.exists())
            self.assertFalse((root / 'sentinel').exists())

    def test_cli_refuses_before_opening_code_or_creating_result_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            code_file = root / 'code.py'
            output = root / 'output'
            code_file.write_text("open('sentinel','w').write('ran')")
            env = {key: value for key, value in os.environ.items() if key != 'CUSTOM_PYTHON_ENABLED'}
            result = subprocess.run(
                [sys.executable, '-m', 'app.sandbox.executor',
                 '--data-path', str(root / 'missing.csv'),
                 '--code-file', str(code_file), '--output-dir', str(output)],
                cwd=Path(__file__).resolve().parents[1], env=env,
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn(CUSTOM_PYTHON_UNAVAILABLE, result.stderr)
            self.assertFalse(output.exists())
            self.assertFalse((root / 'sentinel').exists())

    def test_release_policy_cannot_be_enabled_by_environment(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {'CUSTOM_PYTHON_ENABLED': 'true'}):
            with self.assertRaisesRegex(RuntimeError, CUSTOM_PYTHON_UNAVAILABLE):
                run_isolated(str(Path(directory) / 'missing.csv'), 'pass', str(Path(directory) / 'output'))
            self.assertFalse((Path(directory) / 'output').exists())


if __name__ == '__main__':
    unittest.main()
