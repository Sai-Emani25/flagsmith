import json
import unittest

import httpx

from app import (
    Environment,
    Feature,
    FeatureState,
    FlagsmithAPI,
    FlagsmithError,
    FlagsmithTUI,
    Settings,
)
from textual.widgets import Input, Static


class FlagsmithAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(
            url="https://flags.example.test",
            master_key="local-test-key",
            project_id=1,
        )
        self.requests: list[httpx.Request] = []

    def api_for(self, handler) -> FlagsmithAPI:
        def record_request(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        client = httpx.Client(transport=httpx.MockTransport(record_request))
        return FlagsmithAPI(self.settings, client=client)

    def test_loads_environment_matrix_and_default_states(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/environments/"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 8,
                            "name": "Development",
                            "api_key": "environment-key",
                            "use_v2_feature_versioning": False,
                        }
                    ],
                )
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 21,
                            "name": "new_checkout",
                            "default_enabled": True,
                            "environment_feature_state": None,
                        }
                    ],
                    "next": None,
                },
            )

        api = self.api_for(handler)
        try:
            environments, features = api.load_matrix()
        finally:
            api.close()

        self.assertEqual(environments[0].name, "Development")
        self.assertEqual(features[0].name, "new_checkout")
        self.assertEqual(features[0].states[8].enabled, True)
        self.assertIsNone(features[0].states[8].id)
        self.assertEqual(
            self.requests[0].headers["Authorization"], "Api-Key local-test-key"
        )
        self.assertEqual(
            self.requests[0].url.path, "/api/v1/projects/1/environments/"
        )

    def test_loads_existing_feature_state_value(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/environments/"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 8,
                            "name": "Development",
                            "api_key": "environment-key",
                            "use_v2_feature_versioning": False,
                        }
                    ],
                )
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 21,
                            "name": "new_checkout",
                            "default_enabled": True,
                            "environment_feature_state": {
                                "id": 40,
                                "enabled": True,
                                "feature_state_value": {"theme": "dark"},
                            },
                        }
                    ],
                    "next": None,
                },
            )

        api = self.api_for(handler)
        try:
            _, features = api.load_matrix()
        finally:
            api.close()

        self.assertEqual(
            features[0].states[8].feature_state_value, {"theme": "dark"}
        )

    def test_versioned_environment_cannot_update_feature_value(self) -> None:
        api = self.api_for(
            lambda request: self.fail("No request should be sent for versioned flags.")
        )
        environment = Environment(
            8, "Production", "environment-key", uses_versioning=True
        )
        state = FeatureState(40, True)
        try:
            with self.assertRaisesRegex(FlagsmithError, "versioned flags"):
                api.set_feature_value(environment, state, "new value")
        finally:
            api.close()

    def test_creates_a_state_when_toggling_an_inherited_default(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "POST")
            self.assertEqual(
                request.url.path,
                "/api/v1/environments/environment-key/featurestates/",
            )
            self.assertEqual(request.read(), b'{"feature":21,"enabled":false}')
            return httpx.Response(201, json={"id": 40, "enabled": False})

        api = self.api_for(handler)
        environment = Environment(8, "Development", "environment-key")
        feature = Feature(
            21,
            "new_checkout",
            True,
            states={8: FeatureState(None, True)},
        )
        try:
            result = api.set_flag_state(environment, feature, False)
        finally:
            api.close()

        self.assertEqual(result.id, 40)
        self.assertFalse(result.enabled)

    def test_sets_and_clears_feature_state_value(self) -> None:
        payloads: list[dict[str, object]] = []

        def json_handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "PATCH")
            self.assertEqual(
                request.url.path,
                "/api/v1/environments/environment-key/featurestates/40/",
            )
            payload = json.loads(request.read())
            payloads.append(payload)
            return httpx.Response(
                200,
                json={
                    "id": 40,
                    "enabled": True,
                    "feature_state_value": payload["feature_state_value"],
                },
            )

        api = self.api_for(json_handler)
        environment = Environment(8, "Development", "environment-key")
        state = FeatureState(40, True, {"theme": "dark"})
        try:
            updated = api.set_feature_value(environment, state, "new value")
            cleared = api.set_feature_value(environment, updated, None)
        finally:
            api.close()

        self.assertEqual(
            payloads,
            [
                {"feature_state_value": "new value"},
                {"feature_state_value": None},
            ],
        )
        self.assertEqual(updated.feature_state_value, "new value")
        self.assertIsNone(cleared.feature_state_value)

    def test_versioned_environment_cannot_be_toggled_directly(self) -> None:
        api = self.api_for(
            lambda request: self.fail("No request should be sent for versioned flags.")
        )
        environment = Environment(
            8, "Production", "environment-key", uses_versioning=True
        )
        feature = Feature(21, "new_checkout", True, states={8: FeatureState(40, True)})
        try:
            with self.assertRaisesRegex(FlagsmithError, "versioned flags"):
                api.set_flag_state(environment, feature, False)
        finally:
            api.close()

    def test_unauthorized_response_points_to_configuration(self) -> None:
        api = self.api_for(lambda request: httpx.Response(401))
        try:
            with self.assertRaisesRegex(
                FlagsmithError, "Check FLAGSMITH_MASTER_KEY and FLAGSMITH_URL"
            ) as error:
                api.load_matrix()
        finally:
            api.close()

        self.assertNotIn("local-test-key", str(error.exception))


class FakeFlagsmithAPI(FlagsmithAPI):
    def __init__(self) -> None:
        self.settings = Settings(
            url="https://flags.example.test/api/v1",
            master_key="local-test-key",
            project_id=1,
        )
        self.environment = Environment(8, "Production", "environment-key")
        self.feature = Feature(
            21,
            "new_checkout",
            True,
            states={8: FeatureState(40, True, "current value")},
        )
        self.updates: list[tuple[int, int, bool]] = []
        self.value_updates: list[str | None] = []

    def load_matrix(self) -> tuple[list[Environment], list[Feature]]:
        return [self.environment], [self.feature]

    def set_flag_state(
        self, environment: Environment, feature: Feature, enabled: bool
    ) -> FeatureState:
        self.updates.append((feature.id, environment.id, enabled))
        return FeatureState(40, enabled)

    def set_feature_value(
        self, environment: Environment, state: FeatureState, value: str | None
    ) -> FeatureState:
        self.value_updates.append(value)
        return FeatureState(state.id, state.enabled, value)

    def close(self) -> None:
        pass


class FlagsmithTUITests(unittest.IsolatedAsyncioTestCase):
    async def test_edit_value_modal_saves_input_and_updates_state(self) -> None:
        api = FakeFlagsmithAPI()
        app = FlagsmithTUI(api=api)

        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("right", "e")
            await pilot.pause()
            input_widget = app.screen.query_one(Input)
            self.assertEqual(input_widget.value, "current value")
            self.assertTrue(input_widget.has_focus)

            input_widget.value = "updated"
            await pilot.press("enter")
            await pilot.pause()

            self.assertEqual(api.value_updates, ["updated"])
            self.assertEqual(
                app.features[0].states[8].feature_state_value, "updated"
            )
            status = app.query_one("#status", Static)
            self.assertIn("updated", getattr(status.render(), "plain", ""))

    async def test_edit_value_modal_cancel_does_not_update(self) -> None:
        api = FakeFlagsmithAPI()
        app = FlagsmithTUI(api=api)

        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("right", "e")
            await pilot.pause()
            await pilot.click("#cancel-val")
            await pilot.pause()

            self.assertEqual(api.value_updates, [])
            self.assertEqual(
                app.features[0].states[8].feature_state_value, "current value"
            )

    async def test_edit_value_modal_save_button_submits_input(self) -> None:
        api = FakeFlagsmithAPI()
        app = FlagsmithTUI(api=api)

        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("right", "e")
            await pilot.pause()
            app.screen.query_one(Input).value = "button value"
            await pilot.click("#save-val")
            await pilot.pause()

            self.assertEqual(api.value_updates, ["button value"])

    async def test_non_production_toggle_needs_no_confirmation(self) -> None:
        api = FakeFlagsmithAPI()
        api.environment = Environment(8, "Staging", "environment-key")
        app = FlagsmithTUI(api=api)

        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("right", "space")
            await pilot.pause()

            self.assertEqual(api.updates, [(21, 8, False)])
            self.assertFalse(app.features[0].states[8].enabled)

    async def test_production_toggle_is_cancelled_without_confirmation(self) -> None:
        api = FakeFlagsmithAPI()
        app = FlagsmithTUI(api=api)

        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("right", "space")
            await pilot.pause()
            self.assertEqual(api.updates, [])

            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(api.updates, [])
            self.assertTrue(app.features[0].states[8].enabled)

    async def test_production_toggle_runs_after_confirmation(self) -> None:
        api = FakeFlagsmithAPI()
        app = FlagsmithTUI(api=api)

        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("right", "space")
            await pilot.pause()
            await pilot.click("#confirm")
            await pilot.pause()

            self.assertEqual(api.updates, [(21, 8, False)])
            self.assertFalse(app.features[0].states[8].enabled)


if __name__ == "__main__":
    unittest.main()
