import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import ConfigError, Configurator, build_agent, defaults
from pavdesk_conversations import Conversations
from pavdesk_modules import gpu_shell, orchestration, processes
from pavdesk_modules.sandbox import Workspace
from pavlusha_core.adapters import ChatProvider
from pavlusha_core.types import AgentError, ProviderTurn


def response(name, **args):
    return ProviderTurn(json.dumps(dict(action=name, **args)), "", "stop")


def profile(*names, allow=()):
    return dict(defaults(), loop="task", modules={n: {} for n in (*names, "finish")}, allow=[*allow, "finish"])


DONE = response("finish", summary="done")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = Workspace(self.root)

    def test_gpu_requires_launch_selection(self):
        p = profile("gpu_shell", allow=["shell_gpu"])
        with self.assertRaises(ConfigError):
            Configurator(defaults(), workdir=self.root).build(p)
        with patch("subprocess.Popen") as popen:
            gpu = gpu_shell.create_extension(settings={}, context={"workspace": self.workspace})
            self.assertIn("error", gpu.contribution.tools[0].invoke({"command": "true"}, None).result)
            popen.assert_not_called()

    def test_gpu_conversation_bound_to_selected_device(self):
        p = profile("gpu_shell", allow=["shell_gpu"])
        with TemporaryDirectory() as storage:
            def manager(uuid):
                cfg = Configurator(defaults(), workdir=self.root, gpu_uuid=uuid)
                return Conversations(Mock(), storage=storage, configurator=cfg)
            with manager("first") as chats:
                key = chats.create(profile=p)
            for device in (None, "second"):
                with manager(device) as chats:
                    self.assertEqual(chats.snapshot(key)["turns"], [])
                    with self.assertRaises(RuntimeError):
                        chats.command(key, "chat", {"text": "test"})

    def test_cancel_child_restores_parent(self):
        model = Mock(ninfer_snapshots=True)
        child = orchestration.Orchestration({"workspace": self.workspace, "backend": model})
        (self.root / "work").mkdir()
        ctx = Mock(should_cancel=lambda: True)
        result = child._run(self.root, "stop", ctx)
        self.assertEqual(result, {"status": "interrupted", "kv_status": "restored"})
        model.worker_completion.assert_not_called()
        model.restore_context.assert_called_once_with(model.save_context.return_value)
        model.restore_context.side_effect = AgentError("missing slot")
        model.worker_completion.return_value = DONE
        result = child._run(self.root, "finish", Mock(should_cancel=None))
        self.assertEqual(result["kv_status"], "restore_failed_history_only")

    def test_process_cleanup_on_delete(self):
        p = profile("processes", allow=["process_start"])
        with patch.object(processes, "ProcessManager") as manager, patch.object(
                ChatProvider, "worker_completion", side_effect=[response("process_start", command="true"), DONE]):
            manager.return_value.call.return_value = {"process_id": "P1"}
            with Conversations(Mock(), configurator=Configurator(defaults(), workdir=self.root)) as chats:
                key = chats.create(profile=p)
                chats.command(key, "chat", {"text": "start"})
                state = chats.snapshot(key)
                while state["busy"]:
                    state = chats.snapshot(key, after=state["version"], revision=state["revision"])
                chats.delete(key)
                manager.return_value.close.assert_called_once()

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_BWRAP"), "requires Bubblewrap")
    def test_process_ownership_logs_stop_and_expiry(self):
        owner = processes.Processes(self.workspace)
        other = processes.Processes(self.workspace)
        self.addCleanup(owner.close)
        self.addCleanup(other.close)
        # Web conversations run each incoming message in a short-lived thread.
        started = {}
        def start():
            started.update(owner.invoke("process_start", {"command": "echo online; exec sleep 30"}).result)
            sleep(.25)
        worker = Thread(target=start)
        worker.start()
        worker.join()
        sleep(.1)
        pid = started["process_id"]
        args = {"process_id": pid}
        self.assertIn("error", other.invoke("process_stop", args).result)
        deadline = monotonic() + 3
        while monotonic() < deadline:
            logs = owner.invoke("process_logs", args).result
            if logs["output"]:
                break
            sleep(.02)
        self.assertEqual(logs["output"], "online\n")
        self.assertEqual(logs["state"], "running")
        self.assertEqual(owner.invoke("process_stop", args).result["state"], "exited")
        timed = owner.invoke("process_start", {"command": "sleep 30", "lifetime_seconds": 1}).result
        deadline = monotonic() + 4
        while monotonic() < deadline:
            status = owner.invoke("process_status", {"process_id": timed["process_id"]}).result
            if status["state"] == "exited":
                break
            sleep(.05)
        self.assertEqual(status["reason"], "lifetime_expired")

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_BWRAP"), "requires Bubblewrap")
    def test_delegate_and_collect(self):
        model = Mock(ninfer_snapshots=True)
        p = profile("orchestration", "filesystem", allow=["delegate_agent", "collect_agent", "write_file"])
        agent = build_agent(p, workdir=self.root, backend=model)
        self.addCleanup(agent.close)
        model.worker_completion.side_effect = [response("delegate_agent", task="child", inputs=[]),
                                             response("write_file", path="result", text="draft"), DONE, DONE]
        self.assertEqual(agent.chat("parent secret"), "done")
        child_call = model.worker_completion.call_args_list[1]
        self.assertNotIn("parent secret", str(child_call.args))
        self.assertNotIn("delegate_agent", str(child_call.kwargs))
        self.assertNotIn("read_file", str(child_call.kwargs))
        model.restore_context.assert_called_once_with(model.save_context.return_value)
        child = agent.export_state()["history"][0]["result"]["value"]
        self.assertEqual(child["kv_status"], "restored")
        self.assertFalse((self.root / "result").exists())
        model.worker_completion.side_effect = [response("collect_agent", child_id=child["child_id"], paths=["result"]), DONE]
        agent.chat("collect")
        self.assertEqual((self.root / "result").read_text(), "draft")

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_BWRAP"), "requires Bubblewrap")
    def test_transfer_conflict_and_links(self):
        source = self.root / "file"
        source.write_text("before")
        with TemporaryDirectory() as child:
            root = Path(child)
            self.assertNotIn("error", orchestration.transfer(self.workspace, root, "seed", ["file"]))
            (root / "work/file").write_text("child")
            source.write_text("changed")
            self.assertIn("conflict", orchestration.transfer(self.workspace, root, "collect", ["file"])["error"])
            self.assertEqual(source.read_text(), "changed")
            (root / "work/link").symlink_to("/etc/passwd")
            self.assertIn("error", orchestration.transfer(self.workspace, root, "collect", ["link"]))

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_GPU"), "requires NVIDIA GPU and Bubblewrap")
    def test_selected_gpu(self):
        self.workspace.gpu_uuid = os.environ["PAVDESK_TEST_GPU"]
        module = gpu_shell.create_extension(settings={}, context={"workspace": self.workspace})
        command = """python3 - <<'END'
import ctypes as c, glob, os, uuid
driver = c.CDLL("libcuda.so.1")
assert driver.cuInit(0) == 0
count = c.c_int()
assert driver.cuDeviceGetCount(c.byref(count)) == 0 and count.value == 1
buf = c.create_string_buffer(16)
assert driver.cuDeviceGetUuid(buf, 0) == 0
assert 'GPU-' + str(uuid.UUID(bytes=buf.raw)) == os.environ["CUDA_VISIBLE_DEVICES"]
assert len(glob.glob('/dev/nvidia[0-9]*')) == 1
END"""
        result = module.contribution.tools[0].invoke({"command": command}, None).result
        self.assertEqual(result.get("exit_code"), 0, result)
        self.assertEqual(self.workspace.shell({"command": "test ! -e /dev/nvidiactl"}, None).result["exit_code"], 0)
