import json
import os
import tempfile
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

import server


class MockResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class OpportunityValidationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        root = Path(self.tempdir.name)
        self.db_patch = patch.object(server, "WORKFLOW_DB", root / "runs.sqlite3")
        self.usage_patch = patch.object(server, "USAGE_FILE", root / "usage.json")
        self.db_patch.start()
        self.usage_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.usage_patch.stop)
        server.init_workflow_store()
        self.inputs = {
            "title": "Alertes de canvis normatius",
            "problem": "Els professionals volen detectar canvis rellevants.",
            "target_customer": "Advocats d'Andorra",
            "source_notes": "Cap font consultada; hipòtesi inicial.",
            "success_criterion": "Tres advocats demanen una prova.",
        }
        self.config_patch = patch.object(
            server,
            "settings",
            return_value={
                "enabled": True,
                "reason": "",
                "per_request_limit_usd": 0.0,
                "monthly_limit_usd": 20.0,
                "reserved_estimate_usd": 0.0,
            },
        )
        self.settings_mock = self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.env_patch = patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    @staticmethod
    def response(text):
        return MockResponse(
            {
                "output_text": json.dumps(text, ensure_ascii=False),
                "usage": {"input_tokens": 100, "output_tokens": 40},
            }
        )

    def test_runs_coo_then_manager_and_persists_result(self):
        coo_result = {
            "delegation": "Identificar el risc principal i proposar una prova.",
            "provided_context": ["El client objectiu són advocats d'Andorra."],
            "missing_evidence": ["No hi ha entrevistes registrades."],
            "constraints": ["No contactar ningú."],
        }
        manager_result = {
            "assessment": "La necessitat encara és una hipòtesi.",
            "hypotheses": ["Els canvis són prou freqüents per justificar alertes."],
            "evidence_gaps": ["Freqüència de consulta i interès real."],
            "next_experiment": "Preparar un exemple i validar-lo internament abans de contactar.",
            "recommendation": "gather_evidence",
        }
        with patch.object(
            server.urllib.request,
            "urlopen",
            side_effect=[self.response(coo_result), self.response(manager_result)],
        ) as provider:
            status, result = server.execute_opportunity_validation(self.inputs)

        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(provider.call_count, 2)
        requests = [call.args[0] for call in provider.call_args_list]
        payloads = [json.loads(request.data) for request in requests]
        self.assertEqual(payloads[0]["text"]["format"]["name"], "coo_delegation")
        self.assertEqual(payloads[1]["text"]["format"]["name"], "business_validation")
        self.assertEqual(json.loads(payloads[0]["input"]), self.inputs)
        self.assertEqual(json.loads(payloads[1]["input"])["inputs"], self.inputs)
        self.assertEqual(result["result"]["analysis"], manager_result)

        saved = server.list_workflow_runs(10)[0]
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["agents"], {
            "ai_coo": "completed",
            "venture_manager": "completed",
        })
        self.assertEqual(saved["result"]["analysis"], manager_result)
        self.assertGreater(saved["reserved_estimate_usd"], 0)
        self.assertEqual(
            server.read_reserved_usage(),
            saved["reserved_estimate_usd"],
        )

    def test_disabled_budget_blocks_before_provider_call(self):
        self.settings_mock.return_value.update(
            enabled=False,
            reason="Pressupost desactivat.",
            monthly_limit_usd=0.0,
        )
        with patch.object(server.urllib.request, "urlopen") as provider:
            status, result = server.execute_opportunity_validation(self.inputs)

        self.assertEqual(status, HTTPStatus.LOCKED)
        provider.assert_not_called()
        saved = server.list_workflow_runs(10)[0]
        self.assertEqual(saved["status"], "blocked")
        self.assertEqual(saved["reserved_estimate_usd"], 0)

    def test_invalid_structured_agent_output_fails_run(self):
        coo_result = {
            "delegation": "Analitzar la necessitat.",
            "provided_context": [],
            "missing_evidence": [],
            "constraints": [],
        }
        with patch.object(
            server.urllib.request,
            "urlopen",
            side_effect=[
                self.response(coo_result),
                self.response({"unexpected": "shape"}),
            ],
        ):
            status, result = server.execute_opportunity_validation(self.inputs)

        self.assertEqual(status, HTTPStatus.BAD_GATEWAY)
        self.assertIn("run_id", result)
        saved = server.list_workflow_runs(10)[0]
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["agents"]["ai_coo"], "completed")
        self.assertEqual(saved["agents"]["venture_manager"], "failed")
        self.assertIsNone(saved["result"])

    def test_rejects_missing_fields_and_unexpected_data(self):
        with self.assertRaises(ValueError):
            server.normalize_workflow_inputs({"title": "Només títol"})
        with self.assertRaises(ValueError):
            server.normalize_workflow_inputs({**self.inputs, "chat_history": []})


if __name__ == "__main__":
    unittest.main()
