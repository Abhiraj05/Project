from contextlib import contextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from observability import client as client_module
from observability import tracing
from observability.sanitization import sanitize
from observability.config import LangfuseSettings
from observability.prompts import resolve_prompt


class FakeObservation:
    def __init__(self):
        self.updates = []

    def update(self, **kwargs):
        self.updates.append(kwargs)

    def score(self, **kwargs):
        if not hasattr(self, "scores"):
            self.scores = []
        self.scores.append(kwargs)


class FakeLangfuse:
    def __init__(self):
        self.observations = []
        self.closed = 0

    @contextmanager
    def start_as_current_observation(self, **kwargs):
        item = FakeObservation()
        item.initial = kwargs
        self.observations.append(item)
        yield item


class LangfuseConfigTests(unittest.TestCase):
    def test_disabled_client_does_not_require_credentials(self):
        with patch.object(client_module, "settings", SimpleNamespace(enabled=False)):
            self.assertIsNone(client_module.get_langfuse())

    def test_enabled_configuration_requires_both_keys(self):
        settings = LangfuseSettings(
            enabled=True, public_key="pub", secret_key=None,
            base_url="https://cloud.langfuse.com", environment="test",
            capture_input=False, capture_output=False,
        )
        with self.assertRaises(ValueError):
            settings.validate()

    def test_valid_enabled_configuration_initializes_once(self):
        fake = FakeLangfuse()
        settings = SimpleNamespace(
            enabled=True, public_key="public", secret_key="secret",
            base_url="https://cloud.langfuse.com", environment="test",
            validate=Mock(),
        )
        with patch.object(client_module, "_client", None), patch.object(
            client_module, "_initialization_failed", False
        ), patch.object(client_module, "settings", settings), patch(
            "langfuse.Langfuse", return_value=fake
        ) as constructor:
            self.assertIs(client_module.get_langfuse(), fake)
            self.assertIs(client_module.get_langfuse(), fake)
        constructor.assert_called_once_with(
            public_key="public", secret_key="secret",
            base_url="https://cloud.langfuse.com", environment="test",
            tracing_enabled=True,
        )

    def test_shutdown_attempts_client_close_even_if_flush_fails(self):
        fake = SimpleNamespace(flush=Mock(side_effect=RuntimeError("offline")), shutdown=Mock())
        with patch.object(client_module, "get_langfuse", return_value=fake):
            client_module.flush_langfuse()
        fake.shutdown.assert_called_once_with()


class LangfuseTracingTests(unittest.TestCase):
    def test_span_capture_defaults_to_safe_summary_and_keeps_metadata(self):
        client = FakeLangfuse()
        safe_settings = SimpleNamespace(capture_input=False, capture_output=False, environment="test")
        with patch.object(tracing, "get_langfuse", return_value=client), patch.object(
            tracing, "settings", safe_settings
        ):
            with tracing.observation(
                "custom_trip_generation", input={"email": "person@example.com"},
                metadata={"request_id": "req-1"},
            ) as span:
                tracing.update_observation(span, output={"phone": "+1 555 111 2222"})

        self.assertEqual(client.observations[0].initial["name"], "custom_trip_generation")
        self.assertEqual(client.observations[0].initial["metadata"], {"request_id": "req-1"})
        self.assertFalse(client.observations[0].initial["input"]["captured"])
        self.assertFalse(client.observations[0].updates[0]["output"]["captured"])

    def test_instrumentation_failure_does_not_replace_business_exception(self):
        broken = Mock()
        broken.start_as_current_observation.side_effect = RuntimeError("telemetry down")
        with patch.object(tracing, "get_langfuse", return_value=broken):
            with self.assertRaisesRegex(ValueError, "original failure"):
                with tracing.observation("stage"):
                    raise ValueError("original failure")

    def test_sanitizer_redacts_nested_credentials_and_contact_data(self):
        result = sanitize({
            "nested": [{"authorization": "Bearer secret", "message": "Contact a@b.com at +1 555 111 2222; trip starts 2027-02-20"}],
            "password": "hidden",
            "GEMINI_API_KEY": "AIzaSyAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        })
        self.assertEqual(result["password"], "[REDACTED]")
        self.assertEqual(result["nested"][0]["authorization"], "[REDACTED]")
        self.assertEqual(result["GEMINI_API_KEY"], "[REDACTED]")
        self.assertIn("[REDACTED_EMAIL]", result["nested"][0]["message"])
        self.assertIn("[REDACTED_PHONE]", result["nested"][0]["message"])
        self.assertIn("2027-02-20", result["nested"][0]["message"])

    def test_sanitizer_redacts_token_aliases_credentials_and_personal_fields(self):
        secret_values = [
            "synthetic-x-auth-token", "synthetic-auth-token", "synthetic-access-token",
            "synthetic-api-key", "synthetic-password", "synthetic-secret",
            "synthetic-cookie", "synthetic-credential", "synthetic-free-text-token",
            "synthetic-authorization", "synthetic-free-text-cookie",
            "synthetic-free-text-credential",
        ]
        result = sanitize({
            "nested": [{
                "X-Auth-Token": secret_values[0],
                "auth_token": secret_values[1],
                "accessToken": secret_values[2],
                "Api-Key": secret_values[3],
                "Password": secret_values[4],
                "clientSecret": secret_values[5],
                "set-cookie": secret_values[6],
                "providerCredential": secret_values[7],
                "name": "synthetic-person-name",
                "postalAddress": "synthetic-postal-address",
                "dateOfBirth": "synthetic-date-of-birth",
                "tool_name": "search_flights",
                "details": (
                    f"api_key={secret_values[3]} token='{secret_values[8]}' "
                    f"password: {secret_values[4]} secret=\"{secret_values[5]}\" "
                    f"Authorization: Bearer {secret_values[9]} "
                    f"cookie={secret_values[10]} credential={secret_values[11]}"
                ),
            }],
        })
        nested = result["nested"][0]
        for field in (
            "X-Auth-Token", "auth_token", "accessToken", "Api-Key", "Password",
            "clientSecret", "set-cookie", "providerCredential", "name",
            "postalAddress", "dateOfBirth",
        ):
            self.assertTrue(nested[field] == "[REDACTED]")
        self.assertTrue(nested["tool_name"] == "search_flights")
        self.assertTrue("[REDACTED_SECRET]" in nested["details"])
        self.assertFalse(any(value in repr(result) for value in secret_values))

    def test_generation_records_only_real_usage_metadata(self):
        fake = FakeObservation()
        response = SimpleNamespace(
            content="done",
            tool_calls=[{"name": "search", "args": {}}],
            usage_metadata={"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
            response_metadata={"finish_reason": "STOP"},
        )
        with patch.object(tracing, "settings", SimpleNamespace(capture_output=True, capture_input=True, environment="test")):
            tracing.record_generation_result(fake, response)

        update = fake.updates[0]
        self.assertEqual(update["usage_details"], {"input": 20, "output": 5, "total": 25})
        self.assertEqual(update["metadata"]["finish_reason"], "STOP")
        self.assertEqual(update["output"]["tool_calls"][0]["name"], "search")

    def test_missing_usage_is_marked_unavailable_without_fake_counts(self):
        fake = FakeObservation()
        with patch.object(tracing, "settings", SimpleNamespace(capture_output=False, capture_input=False, environment="test")):
            tracing.record_generation_result(fake, SimpleNamespace(content="ok"))
        self.assertTrue(fake.updates[0]["metadata"]["usage_available"] is False)
        self.assertNotIn("usage_details", fake.updates[0])

    def test_nested_observations_keep_the_active_parent_context(self):
        client = FakeLangfuse()
        with patch.object(tracing, "get_langfuse", return_value=client):
            with tracing.observation("root"):
                with tracing.observation("child"):
                    pass
        self.assertEqual([item.initial["name"] for item in client.observations], ["root", "child"])

    def test_scores_are_deterministic_and_fail_open(self):
        fake = FakeObservation()
        tracing.record_score(fake, name="generation_success", value=1.0)
        self.assertEqual(fake.scores[0]["value"], 1.0)
        tracing.record_score(object(), name="generation_success", value=0.0)


class LangfusePromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_prompt_management_disabled_uses_unchanged_local_fallback(self):
        with patch("observability.prompts.settings", SimpleNamespace(
            enabled=True, prompt_management=False, prompt_label="production"
        )), patch("observability.prompts.get_langfuse") as get_client:
            prompt = await resolve_prompt("trip_budget_allocation", "local text")
        get_client.assert_not_called()
        self.assertEqual(prompt.text, "local text")
        self.assertEqual(prompt.source, "local")

    async def test_enabled_prompt_management_returns_remote_version(self):
        fake_prompt = SimpleNamespace(compile=lambda: "remote text", version=7)
        fake_client = SimpleNamespace(get_prompt=Mock(return_value=fake_prompt))
        with patch("observability.prompts.settings", SimpleNamespace(
            enabled=True, prompt_management=True, prompt_label="production"
        )), patch("observability.prompts.get_langfuse", return_value=fake_client):
            prompt = await resolve_prompt("trip_search_planning", "local text")
        self.assertEqual(prompt.text, "remote text")
        self.assertEqual(prompt.version, 7)
        self.assertEqual(prompt.source, "langfuse")
        self.assertEqual(fake_client.get_prompt.call_args.kwargs["fallback"], "local text")

    async def test_prompt_retrieval_failure_uses_local_fallback(self):
        fake_client = SimpleNamespace(get_prompt=Mock(side_effect=RuntimeError("offline")))
        with patch("observability.prompts.settings", SimpleNamespace(
            enabled=True, prompt_management=True, prompt_label="production"
        )), patch("observability.prompts.get_langfuse", return_value=fake_client):
            prompt = await resolve_prompt("trip_final_itinerary", "local text")
        self.assertEqual(prompt.text, "local text")
        self.assertEqual(prompt.source, "local_fallback")


if __name__ == "__main__":
    unittest.main()
