"""Portable packaging smoke tests; temporary files and local-only checks."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent


class PortableSetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="recom-portable-")
        # Deliberately different parent and spaces, with no main app or venv present.
        cls.relocated = Path(cls.temp.name)/"Standalone Capture With Spaces"
        cls.relocated.mkdir()
        shutil.copytree(ROOT/"runtime", cls.relocated/"runtime")
        for name in ("RunPython.bat", "Check.bat", "Prepare REcom Config.bat", "capture_proxy.py", "proxy_config.json", "display_publisher.py", "upstream_wire.py"):
            shutil.copy2(ROOT/name, cls.relocated/name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def env(self):
        env = os.environ.copy()
        env["CAPTURE_NO_PAUSE"] = "1"
        env["PYTHONHOME"] = r"Z:\missing-original-python"
        env["PYTHONPATH"] = r"Z:\missing-original-python\packages"
        env["PATH"] = str(Path(os.environ["SystemRoot"])/"System32")
        return env

    def batch(self, name, *args, root=None):
        root = root or self.relocated
        command = '"' + ' '.join('"'+str(x)+'"' for x in (root/name, *args)) + '"'
        # Pass cmd's quoting directly; list2cmdline escapes quotes for C argv, not cmd.
        invocation = '"'+os.environ["COMSPEC"]+'" /d /s /c '+command
        return subprocess.run(invocation,
                              cwd=self.temp.name, env=self.env(), capture_output=True, text=True, timeout=15)

    def test_relocated_check_without_system_python_or_venv(self):
        result = self.batch("Check.bat")
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        self.assertIn("No sockets opened", result.stdout)
        self.assertIn(str(self.relocated/"captures"), result.stdout)
        self.assertFalse((self.relocated/"captures").exists())

    def test_runtime_uses_only_local_module_paths(self):
        result = subprocess.run([str(self.relocated/"runtime"/"python.exe"), "-B", "-c",
                                 "import sys,json; print(json.dumps(sys.path))"],
                                 env=self.env(), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        for value in json.loads(result.stdout):
            self.assertTrue(Path(value).resolve().is_relative_to(self.relocated))

    def test_prepare_uses_chosen_source_and_preserves_it(self):
        source = Path(self.temp.name)/"Chosen REcom folder"/"REcom01.cfg"
        source.parent.mkdir()
        original = b"[PCTIP]\r\nServer01=198.51.100.13\r\nServer02=198.51.100.14\r\nCsnNumber=13\r\n"
        source.write_bytes(original)
        result = self.batch("Prepare REcom Config.bat", source)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        self.assertEqual(source.read_bytes(), original)
        output = self.relocated/"REcom01-capture-candidate.cfg"
        self.assertIn(b"Server02=127.0.0.1:19992", output.read_bytes())
        repeated = self.batch("Prepare REcom Config.bat", source)
        self.assertNotEqual(repeated.returncode, 0)
        self.assertEqual(source.read_bytes(), original)

    def test_wrapper_preserves_failure_exit_code(self):
        result = self.batch("RunPython.bat", "-c", "import sys; sys.exit(7)")
        self.assertEqual(result.returncode, 7, result.stdout+result.stderr)

    def test_missing_runtime_fails_with_copy_folder_guidance(self):
        empty = Path(self.temp.name)/"Missing runtime"
        empty.mkdir()
        shutil.copy2(ROOT/"RunPython.bat", empty/"RunPython.bat")
        result = self.batch("RunPython.bat", "-V", root=empty)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Copy the entire capture folder", result.stdout)

    def test_launchers_never_reference_main_project_or_venv(self):
        for name in ("Start.bat", "Check.bat", "Test.bat", "Prepare REcom Config.bat"):
            text = (ROOT/name).read_text()
            self.assertNotIn(".venv", text)
            self.assertNotIn("D:\\", text)
            self.assertIn("RunPython.bat", text)


if __name__ == "__main__":
    unittest.main()
