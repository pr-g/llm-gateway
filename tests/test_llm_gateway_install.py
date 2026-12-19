from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "install.sh"


class PlatformDetectionTests(unittest.TestCase):
    """用假的 uname / sysctl 验证 Linux/macOS 平台选择，不实际安装。"""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.bin_dir = Path(self.temporary.name)
        self._write(
            "uname",
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  -s) echo "$FAKE_UNAME_S" ;;\n'
            '  -m) echo "$FAKE_UNAME_M" ;;\n'
            '  *)  echo "$FAKE_UNAME_S" ;;\n'
            "esac\n",
        )
        self._write(
            "sysctl",
            "#!/bin/sh\n"
            "case \"$2\" in\n"
            '  sysctl.proc_translated) echo "${FAKE_TRANSLATED:-0}" ;;\n'
            '  hw.optional.arm64)      echo "${FAKE_ARM64:-0}" ;;\n'
            "  *) echo 0 ;;\n"
            "esac\n",
        )

    def _write(self, name: str, content: str) -> None:
        path = self.bin_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def platform(self, uname_s: str, uname_m: str, **extra: str) -> str:
        env = {
            **os.environ,
            "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
            "FAKE_UNAME_S": uname_s,
            "FAKE_UNAME_M": uname_m,
            **extra,
        }
        result = subprocess.run(
            ["bash", str(INSTALL), "--print-platform"],
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_linux_amd64(self):
        self.assertEqual(self.platform("Linux", "x86_64"), "linux-amd64")

    def test_linux_arm64(self):
        self.assertEqual(self.platform("Linux", "aarch64"), "linux-arm64")

    def test_darwin_arm64(self):
        self.assertEqual(self.platform("Darwin", "arm64"), "darwin-arm64")

    def test_darwin_intel(self):
        self.assertEqual(self.platform("Darwin", "x86_64"), "darwin-amd64")

    def test_darwin_rosetta_detects_arm64(self):
        self.assertEqual(
            self.platform("Darwin", "x86_64", FAKE_TRANSLATED="1"),
            "darwin-arm64",
        )

    def test_darwin_arm64_capable_detects_arm64(self):
        self.assertEqual(
            self.platform("Darwin", "x86_64", FAKE_ARM64="1"),
            "darwin-arm64",
        )


class DeployCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        temp = Path(self.temporary.name)
        self.home = temp / "home"
        self.source = temp / "llm-gateway"
        shutil.copytree(
            INSTALL.parent,
            self.source,
            ignore=shutil.ignore_patterns(".git", "tests", "skills", "__pycache__"),
        )
        self.bin_dir = temp / "bin"
        self.bin_dir.mkdir()
        self._write(
            "uname",
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  -s) echo Linux ;;\n'
            '  -m) echo x86_64 ;;\n'
            "  *) echo Linux ;;\n"
            "esac\n",
        )
        self._write("systemctl", "#!/bin/sh\nexit 0\n")
        self._write("curl", "#!/bin/sh\nexit 0\n")
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
        }

    def _write(self, name: str, content: str) -> None:
        path = self.bin_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def test_deploy_resyncs_source_without_overwriting_config(self):
        first = subprocess.run(
            ["bash", str(self.source / "install.sh")],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)

        source_root = self.home / ".local" / "state" / "llm-gateway" / "source-root"
        self.assertEqual(source_root.read_text(encoding="utf-8").strip(), str(self.source))
        config = self.home / ".config" / "llm-gateway" / "config.json"
        config.write_text('{"listen": {"port": 8787}, "custom": true}', encoding="utf-8")

        installed_root = self.home / ".local" / "share" / "llm-gateway"
        stale_files = (
            "providers.py",
            "pricing.py",
            "stats.py",
            "dashboard.html",
            "admin.html",
        )
        for name in stale_files:
            (installed_root / name).write_text("stale", encoding="utf-8")

        cache_dir = self.source / "llm_gateway" / "__pycache__"
        cache_dir.mkdir()
        (cache_dir / "cli.cpython-312.pyc").write_bytes(b"stale")

        marker = "\n# deploy marker\n"
        with (self.source / "gateway.py").open("a", encoding="utf-8") as handle:
            handle.write(marker)

        deployed = subprocess.run(
            [str(self.home / ".local" / "bin" / "llm-gateway-service"), "deploy"],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(deployed.returncode, 0, deployed.stderr)
        installed = installed_root / "gateway.py"
        self.assertTrue(installed.read_text(encoding="utf-8").endswith(marker))
        self.assertTrue((installed_root / "llm_gateway" / "cli.py").is_file())
        self.assertTrue(
            (
                installed_root
                / "web"
                / "pages"
                / "dashboard.html"
            ).is_file()
        )
        self.assertTrue(
            (
                installed_root
                / "web"
                / "static"
                / "dashboard"
                / "dashboard.js"
            ).is_file()
        )
        for name in stale_files:
            self.assertFalse((installed_root / name).exists(), name)
        self.assertFalse((installed_root / "llm_gateway" / "__pycache__").exists())
        self.assertIn('"custom": true', config.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
