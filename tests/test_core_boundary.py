"""The core must work when copied into a project without PavDesk."""
import ast
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


CORE = Path(__file__).resolve().parents[1] / "pavlusha_core"


class CoreBoundaryTests(unittest.TestCase):
    def test_imports_stay_within_core_stdlib_and_jsonschema(self):
        allowed = sys.stdlib_module_names | {"pavlusha_core", "jsonschema"}
        for path in CORE.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        self.assertLessEqual(node.level, len(path.relative_to(CORE).parts), str(path))
                        continue
                    names = [node.module]
                else:
                    continue
                for name in names:
                    self.assertIn(name.split(".")[0], allowed, f"{path.name}:{node.lineno} imports {name}")

    def test_standalone_agent(self):
        # A previous installation in site-packages must not mask a missing dependency.
        script = """
import sys
class NoPavDesk:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith("pavdesk"):
            raise AssertionError(fullname)

sys.meta_path.insert(0, NoPavDesk())
sys.path.insert(0, sys.argv[1])
from pavlusha_core import Agent, AllowTools, TaskLoop
from pavlusha_core.tools import finish_tool
from pavlusha_core.types import ProviderTurn

class Model:
    def worker_completion(self, messages, **options):
        return ProviderTurn('{"action":"finish","summary":"ok"}', "", "stop")

agent = Agent(Model(), loop=TaskLoop(), tools=[finish_tool()], policy=AllowTools("finish"))
assert agent.chat("hello") == "ok"
agent.reset_context()
other = Agent(None)
other.import_state(agent.export_state())
assert other.read_history() == agent.read_history()
assert other.committed_turn_id == agent.committed_turn_id > 0
"""
        with TemporaryDirectory() as root:
            shutil.copytree(CORE, Path(root) / CORE.name, ignore=shutil.ignore_patterns("__pycache__"))
            result = subprocess.run([sys.executable, "-IB", "-c", script, root], cwd=root,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_paths_are_resolved_by_the_application(self):
        from pavlusha_core import Agent
        with self.assertRaisesRegex(TypeError, "SessionStorage"):
            Agent(None, storage="data")
