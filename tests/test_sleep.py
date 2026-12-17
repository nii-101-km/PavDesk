import json
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import Configurator, defaults
from pavdesk_conversations import Conversations
from pavdesk_memory import MemoryStore
from pavdesk_memory.budget import Budget
from pavdesk_adapters import ChatProvider
from pavlusha_core.types import ProviderTurn


def backend():
    return Mock(base_url="http://127.0.0.1:8080/v1", model="test", backend_name="test")


def reply(text="ok"):
    return ProviderTurn(text, "", "stop", 21, 5)


def proposal(core="handoff"):
    return reply(json.dumps(dict(action="maintenance_complete", summary="reviewed", core=core,
                                 note=dict(kind="Fact", title="Project", content="Remember", basis="User report"))))


class SleepTests(unittest.TestCase):
    def setUp(self):
        self.model, self.meta = backend(), backend()
        self.model.worker_completion.return_value = reply()
        self.meta.worker_completion.return_value = proposal()

    def app(self, idle=0, **kwargs):
        return Conversations(self.model, meta_backend=self.meta, sleep_idle=idle, **kwargs)

    def wait(self, app, check):
        with app._condition:
            self.assertTrue(app._condition.wait_for(check, 4), app.snapshot().get("sleep"))

    def send(self, app, key, text="Hello"):
        app.command(key, "chat", {"text": text})
        self.wait(app, lambda: app._entries[key].chat.cancel is None)

    def test_oversized_utf8_core_retries_same_batch_and_commits_once(self):
        self.meta.worker_completion.side_effect = [proposal("я" * 1066), proposal("Краткая версия")]
        with self.app() as app:
            key = app.snapshot()["id"]
            self.send(app, key)
            self.wait(app, lambda: app.snapshot(key)["sleep"]["pending"] == 0)
            first, retry = self.meta.worker_completion.call_args_list
            self.assertEqual(first.args[0][-1], retry.args[0][-1])
            schema = retry.kwargs["response_format"]["json_schema"]["schema"]
            self.assertEqual(schema["properties"]["core"]["maxLength"], 512)
            scope = app.memory.scope("chat:" + key)
            self.assertEqual(scope.core()["content"], "Краткая версия")
            self.assertEqual((scope.core()["version"], scope.cursor(), len(scope.browse())), (1, 1, 1))

    def test_hypothesis_preserves_checks_and_counterevidence(self):
        from pavdesk_meta import MEMORY_GUIDANCE, SYSTEM

        note = dict(kind="Предположение", title="Переключение чатов", content="Возможно смешивание.",
                    basis="Два ревью одного участка app.js", checks="Запуск WebKit, три повтора",
                    counterevidence="Во всех трёх повторах сообщения остались раздельными.")
        core = "Предположение о смешивании не подтвердилось в трёх проверках WebKit."
        self.meta.worker_completion.return_value = reply(json.dumps(dict(
            action="maintenance_complete", summary="Сверены результаты", core=core, note=note)))
        with self.app() as app:
            key = app.snapshot()["id"]
            self.send(app, key, "Оба ревью утверждают, что сообщения смешиваются.")
            self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 1)
            request = self.meta.worker_completion.call_args
            self.assertIn(MEMORY_GUIDANCE, SYSTEM)
            self.assertIn(MEMORY_GUIDANCE, request.args[0][0]["content"])
            scope = app.memory.scope("chat:" + key)
            saved = scope.read(scope.browse()[0]["id"])
            self.assertEqual(saved["title"], "[Предположение] Переключение чатов")
            self.assertEqual(saved["sources"], ["turns:1-1"])
            for field in ("basis", "checks", "counterevidence"):
                self.assertIn(note[field], saved["content"])
            self.assertFalse(app.memory.scope("global").browse())
            self.assertEqual(scope.core()["content"], core)

    def test_sleep_archives_refuted_hypothesis_and_links_the_correction(self):
        note = dict(kind="Факт", title="Проверка базы", content="Файла нет", basis="Отчёт",
                    checks="Три раза по нулю файлов", refutes="H1")
        self.meta.worker_completion.return_value = reply(json.dumps(dict(
            action="maintenance_complete", summary="Снято", core="Утечки нет", note=note)))
        with self.app() as app:
            key = app.snapshot()["id"]
            scope = app.memory.scope("chat:" + key)
            source = scope.create("[Fact] Context")
            old = scope.create("[Предположение] Утечка базы", "Остаётся файл",
                               links=[source["id"]], sources=["review"])
            other = app.memory.scope("global")
            other.create("[Hypothesis] Unrelated")
            self.send(app, key, "Три проверки базы, файлов нет.")
            self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 1)
            call = self.meta.worker_completion.call_args
            data = json.loads(call.args[0][-1]["content"])
            self.assertEqual(data["active_hypotheses"], {"H1": dict(title=old["title"], content=old["content"])})
            field = call.kwargs["response_format"]["json_schema"]["schema"]["properties"]["note"]["properties"]["refutes"]
            self.assertEqual(field["enum"], ["none", "H1"])
            self.assertNotIn("minLength", field)
            new, = scope.browse(query="базы")
            archived, = scope.browse(query="базы", area="archive")
            self.assertEqual(archived["id"], old["id"])
            saved = scope.read(old["id"])
            self.assertEqual(saved["links"], [source["id"], new["id"]])
            self.assertEqual(saved["sources"], ["review"])
            self.assertFalse(scope.read(old["id"], 1)["archived"])
            self.assertEqual(scope.read(new["id"])["sources"], ["turns:1-1"])
            self.assertEqual(len(other.browse()), 1)

    def test_inconclusive_check_leaves_hypothesis_active(self):
        note = dict(kind="Fact", title="Trial", content="No crash", basis="Test",
                    checks="One attempt", refutes="none")
        self.meta.worker_completion.return_value = reply(json.dumps(dict(
            action="maintenance_complete", summary="Inconclusive", core="Open", note=note)))
        with self.app() as app:
            key = app.snapshot()["id"]
            scope = app.memory.scope("chat:" + key)
            old = scope.create("[Hypothesis] Intermittent crash")
            self.send(app, key, "One attempt succeeded.")
            self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 1)
            self.assertEqual(scope.read(old["id"]), old)
            self.assertEqual(len(scope.browse()), 2)

    def test_unchecked_refutation_cannot_archive(self):
        note = dict(kind="Fact", title="Correction", content="No crash", basis="Guess", refutes="H1")
        self.meta.worker_completion.return_value = reply(json.dumps(dict(
            action="maintenance_complete", summary="Reviewed", core="No crash", note=note)))
        with self.app() as app:
            key = app.snapshot()["id"]
            scope = app.memory.scope("chat:" + key)
            old = scope.create("[Hypothesis] Crash")
            self.send(app, key)
            self.wait(app, lambda: app.snapshot(key)["sleep"]["error"])
            self.assertEqual(scope.read(old["id"]), old)
            self.assertEqual((scope.cursor(), len(scope.browse())), (0, 1))

    def test_stale_or_parent_hypothesis_rolls_back_correction(self):
        store = MemoryStore()
        self.addCleanup(store.close)
        for change in ("edit", "child"):
            scope = store.scope("chat:" + change)
            old = scope.create("[Hypothesis] Claim")
            if change == "edit":
                scope.update(old["id"], 1, content="Updated")
            else:
                scope.create("Keep visible", parent_id=old["id"])
                self.assertFalse(scope.recent_hypotheses())
            note = dict(title="[Fact] Correction", content="Checked", refutes=(old["id"], 1))
            with self.assertRaises(ValueError):
                scope.save_batch(scope.checkpoint(), 1, 0, 0, "core", "review", note, 0, {})
            self.assertEqual((scope.cursor(), scope.core()["version"], scope.sleep_log()), (0, 0, []))
            self.assertFalse(scope.browse(query="Correction", area="all"))
            self.assertFalse(scope.read(old["id"])["archived"])

    def test_hypothesis_without_checks_is_explicitly_unverified(self):
        from pavdesk_meta.sleep import _format_note

        note = dict(title="Review", content="Possibly stale", basis="Code reading")
        for kind in ("Fact", "Decision", "Preference", "Hypothesis"):
            saved = _format_note(dict(note, kind=kind))
            self.assertEqual(saved["title"], f"[{kind}] Review")
            self.assertIn("Basis — Code reading", saved["content"])
            self.assertEqual("No checks reported" in saved["content"], kind == "Hypothesis")

    def test_note_without_basis_does_not_advance_sleep(self):
        self.meta.worker_completion.return_value = reply(json.dumps(dict(
            action="maintenance_complete", summary="Review", core="Claim",
            note=dict(kind="Fact", title="Claim", content="Repeated twice"))))
        with self.app() as app:
            key = app.snapshot()["id"]
            self.send(app, key)
            self.wait(app, lambda: app.snapshot(key)["sleep"]["error"])
            scope = app.memory.scope("chat:" + key)
            self.assertEqual((scope.cursor(), scope.core()["version"], scope.browse()), (0, 0, []))

    def test_first_denial_reaches_sleep_without_arguments(self):
        profile = dict(defaults(), loop="task", modules={"finish": {}, "filesystem": {}}, allow=["finish"])
        denied = reply('{"action":"read_file","path":"private.txt"}')
        with TemporaryDirectory() as root, self.app(configurator=Configurator(defaults(), workdir=root)) as app, \
                patch.object(ChatProvider, "worker_completion", return_value=denied):
            key = app.create(profile=profile)
            self.send(app, key)
            self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 1)
            prompt = self.meta.worker_completion.call_args.args[0][-1]["content"]
            self.assertIn("read_file", prompt)
            self.assertIn("Tool not permitted", prompt)
            self.assertNotIn("private.txt", prompt)
            self.assertEqual(app.snapshot(key)["turns"][-1]["status"], "error")

    def test_failed_compact_retry_keeps_checkpoint(self):
        self.meta.worker_completion.side_effect = [proposal("я" * 1066), proposal(" ")]
        with self.app() as app:
            key = app.snapshot()["id"]
            self.send(app, key)
            self.wait(app, lambda: app.snapshot(key)["sleep"]["error"])
            scope = app.memory.scope("chat:" + key)
            self.assertEqual((scope.core()["version"], scope.cursor(), scope.browse()), (0, 0, []))
            self.assertEqual(self.meta.worker_completion.call_count, 2)

    def test_idle_only_private_and_no_recursive_sleep(self):
        with self.app() as app:
            key = app.snapshot()["id"]
            self.send(app, key)
            self.wait(app, lambda: app.snapshot(key)["sleep"]["pending"] == 0)
            scope = app.memory.scope("chat:" + key)
            metrics = app.snapshot(key)["sleep"]["recent"][0]["metrics"]
            self.assertEqual((metrics["effort"], metrics["completion_tokens"]), ("low", 5))
            self.assertEqual(scope.cursor(), 1)
            self.assertEqual(scope.core()["content"], "handoff")
            self.assertEqual(scope.read(scope.browse()[0]["id"])["sources"], ["turns:1-1"])
            self.assertFalse(app.memory.scope("global").browse())
            self.assertFalse(app.snapshot("meta")["turns"])
            self.assertEqual(app.snapshot(key)["epoch"], 0)
            app.command(key, "sleep_pause")
            self.send(app, key)
            self.assertNotIn("handoff", str(app.prompt(key)))
            app.command(key, "reset")
            self.send(app, key)
            self.assertIn("handoff", str(app.prompt(key)))
            self.assertEqual(self.meta.worker_completion.call_count, 1)

    def test_blocked_chat_must_commit_before_reset(self):
        p = dict(defaults(), budget=Budget(turn_limit=1).limits)
        self.meta.worker_completion.return_value = reply('{"action":"memory_delete"}')
        with self.app(300, configurator=Configurator(defaults())) as app, \
                patch.object(ChatProvider, "worker_completion", return_value=reply()):
            key = app.create(profile=p)
            self.send(app, key)
            self.wait(app, lambda: app.snapshot(key)["sleep"]["error"])
            self.assertEqual(app.snapshot(key)["sleep"]["processed"], 0)
            self.assertTrue(app.snapshot(key)["budget"]["blocked"])
            with self.assertRaises(RuntimeError):
                app.command(key, "reset")
            self.meta.worker_completion.return_value = proposal()
            app.command(key, "sleep_now")
            self.wait(app, lambda: app.snapshot(key)["epoch"] == 1)
            self.assertEqual(app.snapshot(key)["sleep"]["processed"], 1)
            self.assertEqual(len(app.snapshot(key)["turns"]), 1)
            self.assertFalse(app.snapshot(key)["budget"]["blocked"])

    def test_thresholds_use_unprocessed_work(self):
        p = dict(defaults(), budget=Budget(turn_threshold=2).limits)
        with self.app(300, configurator=Configurator(defaults())) as app, \
                patch.object(ChatProvider, "worker_completion", return_value=reply()):
            key = app.create(profile=p)
            self.send(app, key)
            self.assertFalse(app.snapshot(key)["sleep"]["due"])
            self.send(app, key)
            self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 2)
            self.send(app, key)
            self.assertFalse(app.snapshot(key)["sleep"]["due"])
            self.assertEqual(app.snapshot(key)["sleep"]["pending"], 1)
            app.command(key, "sleep_now")
            self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 3)
            self.assertEqual(self.meta.worker_completion.call_count, 2)

    def test_interruption_discards_late_proposal_and_resumes(self):
        started = Event()
        cancelled = Event()
        def late(messages, should_cancel, **kwargs):
            if not started.is_set():
                started.set()
                for _ in range(400):
                    if should_cancel():
                        cancelled.set()
                        break
                    cancelled.wait(.005)
                return proposal("discard")
            return proposal("keep")
        self.meta.worker_completion.side_effect = late
        with self.app() as app:
            key = app.snapshot()["id"]
            self.send(app, key)
            self.assertTrue(started.wait(3))
            self.send(app, key, "priority")
            self.assertTrue(cancelled.is_set())
            self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 2)
            scope = app.memory.scope("chat:" + key)
            self.assertEqual(scope.core(), dict(version=1, content="keep"))
            self.assertEqual(len(scope.browse()), 1)

    def test_fragment_roles_preserve_serialized_offsets(self):
        from pavdesk_meta.sleep import prepare

        messages = [{"role": "user", "content": 'Сад "Липа"\n'},
                    {"role": "assistant", "content": "lookup"},
                    {"role": "user", "content": "RESULT:\n42"}]
        agent = Mock()
        agent.read_history.return_value = [dict(turn_id=1, user=messages[0]["content"], messages=messages)]
        text = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        for size in (1, 23, len(text) - 1):
            point = dict(through_turn=0, partial=0)
            parts = {}
            copied = ""
            for offset in range(0, len(text), size):
                batch = prepare(agent, Mock(**{"recent_hypotheses.return_value": []}), point, characters=size)
                for item in batch.history:
                    self.assertEqual(item["offset"], len(copied))
                    copied += item["text"]
                    parts.setdefault(item["role"], "")
                    parts[item["role"]] += item["text"]
                self.assertEqual(copied, text[:offset + size])
                point.update(through_turn=batch.through, partial=batch.partial)
            self.assertEqual(point, dict(through_turn=1, partial=0))
            self.assertEqual(list(parts), ["user", "assistant", "tool_result"])
            self.assertIn("RESULT", parts["tool_result"])

    def test_partial_turn_resumes_from_disk(self):
        self.meta.worker_completion.side_effect = [proposal("part one"), reply("not JSON")]
        with TemporaryDirectory() as root:
            with self.app(storage=root) as app:
                key = app.snapshot()["id"]
                self.send(app, key, "x" * 6500 + "tail")
                self.wait(app, lambda: app.snapshot(key)["sleep"]["error"])
                state = app.snapshot(key)["sleep"]
                self.assertEqual((state["processed"], state["offset"]), (0, 6000))
            self.meta.worker_completion.side_effect = None
            with self.app(storage=root) as app:
                self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 1)
                data = json.loads(self.meta.worker_completion.call_args.args[0][-1]["content"])
                self.assertEqual(data["previous_core"], "part one")
                self.assertEqual(data["history"][0]["offset"], 6000)
                self.assertEqual(data["history"][0]["role"], "user")
                self.assertIn("tail", data["history"][0]["text"])
                self.assertEqual(len(app.snapshot(key)["sleep"]["recent"]), 2)
            with self.app(storage=root) as app:
                self.assertEqual(app.snapshot(key)["sleep"]["pending"], 0)
                self.assertEqual(self.meta.worker_completion.call_count, 3)

    def test_transaction_rolls_back_on_invalid_note(self):
        store = MemoryStore()
        self.addCleanup(store.close)
        scope = store.scope("meta")
        with self.assertRaises(ValueError):
            scope.save_batch(scope.checkpoint(), 2, 0, 0, "core", "review", {"title": "", "content": "x"}, 0, {})
        self.assertEqual(scope.cursor(), 0)
        self.assertEqual(scope.core()["version"], 0)
        self.assertEqual(scope.sleep_log(), [])

    def test_self_review_and_no_recursive_tasks(self):
        self.meta.worker_completion.side_effect = [
            reply('{"action":"finish","summary":"ok"}'), proposal("Remember the queue")]
        with self.app(300, meta_budget={"turn_limit": 1}) as app:
            self.send(app, "meta")
            self.wait(app, lambda: app.snapshot("meta")["epoch"] == 1)
            self.assertEqual(len(app.snapshot("meta")["turns"]), 1)
            self.assertFalse(app.snapshot("meta", current_only=True)["turns"])
            self.assertEqual(app.meta_view(dict(view="archive"))["items"][0]["answer"], "ok")
            rows = app.meta_view(dict(view="log"))["items"]
            self.assertEqual([row["kind"] for row in rows], ["context_reset", "sleep"])
            self.assertEqual(rows[1]["details"]["note"], "[Fact] Project")
            self.assertEqual(app.snapshot()["epoch"], 0)
            self.assertEqual(app.snapshot("meta")["sleep"]["pending"], 0)
            self.assertEqual(app.memory.scope("meta").core()["content"], "Remember the queue")
            self.assertEqual(self.meta.worker_completion.call_count, 2)

    def test_token_threshold_and_scope_isolation(self):
        p = dict(defaults(), budget=Budget(token_threshold=25).limits)
        with self.app(300, configurator=Configurator(defaults())) as app, \
                patch.object(ChatProvider, "worker_completion", return_value=reply()):
            other = app.snapshot()["id"]
            self.send(app, other, "other-secret")
            key = app.create(profile=p)
            self.send(app, key, "inspect")
            self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 1)
            request = self.meta.worker_completion.call_args
            self.assertNotIn("other-secret", str(request))
            schema = request.kwargs["response_format"]["json_schema"]["schema"]
            self.assertEqual(schema["properties"]["action"]["const"], "maintenance_complete")
            self.assertNotIn("scope", schema["properties"])
            self.assertEqual(app.snapshot(other)["sleep"]["pending"], 1)
            self.assertEqual(app.snapshot("meta")["sleep"]["recent"][0]["scope"], "chat:" + key)

    def test_paused_queue_resumes_and_deletion_discards_late_result(self):
        started, release = Event(), Event()
        def slow(messages, **kwargs):
            started.set()
            release.wait(3)
            return proposal()
        self.meta.worker_completion.side_effect = slow
        with self.app() as app:
            key = app.snapshot()["id"]
            app.command(key, "sleep_pause")
            self.send(app, key)
            self.assertFalse(started.is_set())
            app.command(key, "sleep_resume")
            self.assertTrue(started.wait(3))
            app.delete(key)
            release.set()
            self.wait(app, lambda: not app.scheduler.active)
            self.assertEqual(app.memory.scope("chat:" + key).core()["version"], 0)
            self.assertEqual(app.memory.recent_batches(), [])

    def test_immediate_shutdown_does_not_consume_history(self):
        started = Event()
        def slow(messages, should_cancel, **kwargs):
            started.set()
            for _ in range(400):
                if should_cancel():
                    return proposal()
                Event().wait(.005)
            raise AssertionError("Cancellation not requested")
        self.meta.worker_completion.side_effect = slow
        with TemporaryDirectory() as root:
            with self.app(storage=root) as app:
                key = app.snapshot()["id"]
                self.send(app, key)
                self.assertTrue(started.wait(3))
            self.assertFalse(app.scheduler.thread.is_alive())
            self.meta.worker_completion.side_effect = None
            with self.app(storage=root) as app:
                self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 1)
                self.assertEqual(len(app.memory.recent_batches()), 1)

    def test_remote_profile_never_reset_by_local_scheduler(self):
        profile = defaults(url="https://example.invalid/v1")
        profile["budget"] = Budget(turn_limit=1).limits
        with self.app(configurator=Configurator(profile)) as app, \
                patch.object(ChatProvider, "worker_completion", return_value=reply()):
            key = app.create(profile=profile)
            self.send(app, key)
            with self.assertRaises(RuntimeError):
                app.command(key, "sleep_now")
            self.assertNotIn("sleep", app.snapshot(key))
            self.assertEqual(app.snapshot(key)["epoch"], 0)
            self.meta.worker_completion.assert_not_called()

    def test_large_queue_drains_in_batches(self):
        with self.app(300) as app:
            key = app.snapshot()["id"]
            for i in range(10):
                self.send(app, key, str(i))
            app.command(key, "sleep_now")
            self.wait(app, lambda: app.snapshot(key)["sleep"]["processed"] == 10)
            log = app.snapshot("meta")["sleep"]["recent"]
            self.assertEqual([(r["after_turn"], r["through_turn"]) for r in log], [(8, 10), (0, 8)])
            self.assertEqual(app.snapshot(key)["epoch"], 0)


class SleepGenerationTests(unittest.TestCase):
    def test_truncation_and_invalid_action_leave_initial_checkpoint(self):
        ordinary = backend()
        ordinary.worker_completion.return_value = reply()
        meta = ChatProvider(ordinary.base_url, "test", "", 60, 0.3, 500)
        seen = []

        def generate(provider, messages, **options):
            seen.append((provider.reasoning_effort, provider.timeout, provider.max_tokens,
                         json.loads(messages[-1]["content"])))
            if len(seen) == 1:
                return ProviderTurn("partial", "", "length", 21, 15)
            return reply('{"action":"maintenance_complete","summary":"bad","core":" "}')

        with patch.object(ChatProvider, "worker_completion", generate), \
                Conversations(ordinary, meta_backend=meta, sleep_idle=0) as app:
            key = app.snapshot()["id"]
            settings = app.snapshot("meta")["meta_settings"]
            settings["sleep"].update(effort="none", characters=10, timeout=7, max_tokens=15)
            app.configure_meta(settings)
            app.command(key, "chat", {"text": "Remember the new deadline"})
            for attempt in (1, 2):
                if attempt == 2:
                    app.command(key, "sleep_now")
                with app._condition:
                    self.assertTrue(app._condition.wait_for(lambda: app.snapshot(key)["sleep"]["error"], 4))
                self.assertEqual(len(seen), attempt)
                self.assertEqual(seen[-1][:3], ("none", 7, 15))
                self.assertEqual(len(seen[-1][3]["history"][0]["text"]), 10)
                self.assertEqual(app.snapshot(key)["sleep"]["offset"], 0)
                self.assertEqual(app.snapshot(key)["sleep"]["pending"], 1)
