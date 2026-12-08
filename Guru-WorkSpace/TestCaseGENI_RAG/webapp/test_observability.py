import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from langsmith import Client, tracing_context

sys.path.insert(0, str(Path(__file__).resolve().parent))
with patch.dict(os.environ, {"LANGSMITH_TRACING": "false"}):
    import rag_core as rc
    import testcase_agent as agent


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(spec=Client)

    def runs(self):
        return {call.kwargs["name"]: call.kwargs
                for call in self.client.create_run.call_args_list}

    def test_chat_records_retrieval_and_model_under_parent(self):
        embedder = Mock()
        embedder.encode.return_value.tolist.return_value = [0.1, 0.2]
        qdrant = Mock()
        qdrant.query_points.return_value = SimpleNamespace(points=[])
        answer = '{"in_scope": true, "answer": "Offline test answer"}'
        with patch.object(rc, "embedder", return_value=embedder), \
                patch.object(rc, "qdrant", return_value=qdrant), \
                patch.object(rc, "LLM_PROVIDER", "ollama"), \
                patch.object(rc, "_ollama_chat", return_value=answer), \
                tracing_context(enabled=True, client=self.client):
            result = agent.chat_answer("How do I add an Interactive Channel in Unica Interact?")
        self.assertEqual(result["answer"], "Offline test answer")
        runs = self.runs()
        parent = runs["TestCaseGENI Web Chat"]
        for name in ("Qdrant Test-Case Retrieval", "TestCaseGENI Model Call"):
            self.assertEqual(runs[name]["parent_run_id"], parent["id"])
        self.assertEqual(runs["Qdrant Test-Case Retrieval"]["run_type"], "retriever")
        self.assertEqual(runs["TestCaseGENI Model Call"]["run_type"], "llm")

    def test_disabled_tracing_preserves_result_without_uploads(self):
        with patch.object(rc, "LLM_PROVIDER", "ollama"), \
                patch.object(rc, "_ollama_chat", return_value="offline"), \
                tracing_context(enabled=False, client=self.client):
            self.assertEqual(rc.llm_chat([{"role": "user", "content": "test"}]), "offline")
        self.client.create_run.assert_not_called()
        self.client.update_run.assert_not_called()

    def test_parallel_workers_keep_parent_trace(self):
        def generate_chunk(*args):
            return rc.llm_chat([{"role": "user", "content": "offline test"}])

        @rc.traceable(name="Offline Generation Parent")
        def generate():
            return agent._run_chunks([["one"], ["two"]], {}, None, 5)

        with patch.object(rc, "LLM_PROVIDER", "ollama"), \
                patch.object(rc, "_ollama_chat", return_value="offline"), \
                patch.object(agent, "_gen_for_chunk", side_effect=generate_chunk), \
                tracing_context(enabled=True, client=self.client):
            result = generate()
        self.assertEqual(len(result), 2)
        parent = self.runs()["Offline Generation Parent"]
        workers = [call.kwargs for call in self.client.create_run.call_args_list
                   if call.kwargs["name"] == "TestCaseGENI Model Call"]
        self.assertEqual(len(workers), 2)
        for worker in workers:
            self.assertEqual(worker["parent_run_id"], parent["id"])

    def test_generation_failure_is_recorded(self):
        with patch.object(agent, "build_requirement_context",
                          return_value={"parts": [], "warnings": []}), \
                tracing_context(enabled=True, client=self.client):
            with self.assertRaisesRegex(ValueError, "No usable input"):
                agent.generate_testcases()
        self.assertIn("TestCaseGENI Web Generation", self.runs())
        self.assertTrue(any(call.kwargs.get("error")
                            for call in self.client.update_run.call_args_list))


if __name__ == "__main__":
    unittest.main()
