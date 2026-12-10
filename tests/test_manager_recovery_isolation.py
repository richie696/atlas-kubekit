# SPDX-License-Identifier: MIT
"""Local contract checks for the disposable manager source-isolation wrapper."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "tests/e2e/manager_recovery_catalog_isolated.sh"
SOURCE_ADDRESSES = {
    "10.20.1.22", "10.20.1.23", "10.20.1.24", "10.20.1.25", "10.20.1.30"
}


class ManagerRecoveryIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="atlas-manager-isolation-")
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.state = self.root / "routes.json"
        self.state.write_text("{}", encoding="utf-8")
        self._executable("id", f"#!{sys.executable}\n"
                         "import os, sys\n"
                         "if sys.argv[1:] == ['-u']:\n"
                         "    print('1000')\n"
                         "else:\n"
                         "    os.execv(os.environ['REAL_ID'], [os.environ['REAL_ID']] + sys.argv[1:])\n")
        self._executable("sudo", f"#!{sys.executable}\n"
                           "import os, sys\n"
                           "args = sys.argv[1:]\n"
                           "if args and args[0] == '-n': args = args[1:]\n"
                           "os.execv(os.path.join(os.environ['FAKE_BIN'], args[0]), args)\n")
        self._executable("ip", f"#!{sys.executable}\n"
                         "import json, os, sys\n"
                         "args = sys.argv[1:]\n"
                         "state_path = os.environ['FAKE_ROUTE_STATE']\n"
                         "state = json.load(open(state_path, encoding='utf-8'))\n"
                         "if args[:2] != ['-4', 'route']: sys.exit(80)\n"
                         "op = args[2:]\n"
                         "if op and op[0] == 'show':\n"
                         "    if len(op) == 1: sys.exit(0)\n"
                         "    if len(op) != 3 or op[1] != 'exact': sys.exit(81)\n"
                         "    address = op[2].split('/')[0]\n"
                         "    route = state.get(address)\n"
                         "    if route: print(route)\n"
                         "elif op and op[0] == 'add':\n"
                         "    if len(op) != 5 or op[1] != 'blackhole' or op[3] != 'metric': sys.exit(82)\n"
                         "    address = op[2].split('/')[0]\n"
                         "    if address in state: sys.exit(83)\n"
                         "    state[address] = f'blackhole {address} metric {op[4]}'\n"
                         "    json.dump(state, open(state_path, 'w', encoding='utf-8'))\n"
                         "elif op and op[0] == 'del':\n"
                         "    if len(op) != 5 or op[1] != 'blackhole' or op[3] != 'metric': sys.exit(84)\n"
                         "    address = op[2].split('/')[0]\n"
                         "    if state.get(address) != f'blackhole {address} metric {op[4]}': sys.exit(85)\n"
                         "    del state[address]\n"
                         "    json.dump(state, open(state_path, 'w', encoding='utf-8'))\n"
                         "elif op and op[0] == 'get' and op[1] == '10.20.1.21':\n"
                         "    print('10.20.1.21 dev enp6s18 src 10.20.1.20 uid 1000 cache')\n"
                         "else: sys.exit(86)\n")
        self.environment = os.environ.copy()
        self.environment.update({
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "FAKE_BIN": str(self.bin),
            "FAKE_ROUTE_STATE": str(self.state),
            "REAL_ID": "/usr/bin/id",
        })

    def tearDown(self):
        self.temp.cleanup()

    def _executable(self, name, source):
        path = self.bin / name
        path.write_text(source, encoding="utf-8")
        path.chmod(0o755)

    def _run(self, command="true", preexisting=None):
        if preexisting is not None:
            self.state.write_text(json.dumps({preexisting: f"blackhole {preexisting} metric 1"}), encoding="utf-8")
        return subprocess.run(
            ["bash", str(SCRIPT), "--", "bash", "-c", command],
            cwd=REPO_ROOT,
            env=self.environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )

    def test_isolates_only_source_endpoints_and_restores_routes_after_success(self):
        observed_during_runner = self.root / "during.json"
        self.environment["ROUTE_SNAPSHOT"] = str(observed_during_runner)
        result = self._run(
            "python3 -c 'import json,os; s=json.load(open(os.environ[\"FAKE_ROUTE_STATE\"])); "
            "json.dump(s,open(os.environ[\"ROUTE_SNAPSHOT\"],\"w\")); "
            "assert set(s)==set(\"10.20.1.22 10.20.1.23 10.20.1.24 10.20.1.25 10.20.1.30\".split())'"
        )

        self.assertEqual(0, result.returncode, result.stderr)
        routes = json.loads(observed_during_runner.read_text(encoding="utf-8"))
        self.assertEqual(SOURCE_ADDRESSES, set(routes))
        self.assertEqual({}, json.loads(self.state.read_text(encoding="utf-8")))

    def test_restores_routes_after_runner_failure(self):
        result = self._run("exit 42")

        self.assertEqual(42, result.returncode, result.stderr)
        self.assertEqual({}, json.loads(self.state.read_text(encoding="utf-8")))

    def test_rejects_preexisting_route_without_changing_it(self):
        address = "10.20.1.23"
        route = f"blackhole {address} metric 1"
        result = self._run(preexisting=address)

        self.assertEqual(2, result.returncode)
        self.assertIn("Refusing to replace an existing exact route", result.stderr)
        self.assertEqual({address: route}, json.loads(self.state.read_text(encoding="utf-8")))

    def test_requires_runner_before_any_route_change(self):
        result = subprocess.run(
            ["bash", str(SCRIPT)], cwd=REPO_ROOT, env=self.environment,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10,
        )

        self.assertEqual(2, result.returncode)
        self.assertIn("Expected -- followed", result.stderr)
        self.assertEqual({}, json.loads(self.state.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
