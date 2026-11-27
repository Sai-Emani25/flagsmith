from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Grid
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, Static


class FlagsmithError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    url: str
    master_key: str = field(repr=False)
    project_id: int

    @classmethod
    def from_environment(cls) -> Settings:
        load_dotenv(Path(__file__).with_name(".env"))

        url = os.environ.get("FLAGSMITH_URL", "").strip()
        master_key = os.environ.get("FLAGSMITH_MASTER_KEY", "").strip()
        project_id = os.environ.get("FLAGSMITH_PROJECT_ID", "").strip()

        if not url or not master_key or not project_id:
            raise FlagsmithError(
                "Set FLAGSMITH_URL, FLAGSMITH_MASTER_KEY, and "
                "FLAGSMITH_PROJECT_ID in .env."
            )
        if master_key.startswith(("'", '"')) or master_key.endswith(("'", '"')):
            raise FlagsmithError(
                "FLAGSMITH_MASTER_KEY must not include surrounding quote characters."
            )
        parsed_url = urlparse(url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise FlagsmithError("FLAGSMITH_URL must be an absolute HTTP(S) URL.")
        if parsed_url.username or parsed_url.password:
            raise FlagsmithError("FLAGSMITH_URL must not contain credentials.")
        if not project_id.isdecimal():
            raise FlagsmithError("FLAGSMITH_PROJECT_ID must be a numeric project ID.")

        return cls(url=url.rstrip("/"), master_key=master_key, project_id=int(project_id))


@dataclass(frozen=True)
class Environment:
    id: int
    name: str
    api_key: str = field(repr=False)
    uses_versioning: bool = False


@dataclass
class FeatureState:
    id: int | None
    enabled: bool
    feature_state_value: Any = None


@dataclass
class Feature:
    id: int
    name: str
    default_enabled: bool
    states: dict[int, FeatureState] = field(default_factory=dict)


class FlagsmithAPI:
    def __init__(
        self, settings: Settings, client: httpx.Client | None = None
    ) -> None:
        self.settings = settings
        parsed_url = urlparse(settings.url)
        api_path = parsed_url.path.rstrip("/")
        if not api_path.endswith("/api/v1"):
            api_path = f"{api_path}/api/v1"
        self.api_root = f"{parsed_url.scheme}://{parsed_url.netloc}{api_path}"
        self._client = client or httpx.Client(timeout=10.0)
        self._client.headers.update(
            {
                "Authorization": f"Api-Key {settings.master_key}",
                "Accept": "application/json",
            }
        )

    def close(self) -> None:
        self._client.close()

    def load_matrix(self) -> tuple[list[Environment], list[Feature]]:
        raw_environments = self._get(f"/projects/{self.settings.project_id}/environments/")
        if not isinstance(raw_environments, list):
            raise FlagsmithError("Flagsmith returned an unexpected environments response.")

        environments = [self._parse_environment(item) for item in raw_environments]
        features_by_id: dict[int, Feature] = {}

        if environments:
            for environment in environments:
                for item in self._list_features(environment.id):
                    feature = self._parse_feature(item, features_by_id)
                    state = item.get("environment_feature_state")
                    if state is not None:
                        if not isinstance(state, dict):
                            raise FlagsmithError(
                                "Flagsmith returned an invalid feature state."
                            )
                        feature.states[environment.id] = FeatureState(
                            id=self._required_int(state, "id"),
                            enabled=self._required_bool(state, "enabled"),
                            feature_state_value=state.get("feature_state_value"),
                        )
                    else:
                        feature.states[environment.id] = FeatureState(
                            id=None, enabled=feature.default_enabled
                        )
        else:
            for item in self._list_features(None):
                self._parse_feature(item, features_by_id)

        return environments, sorted(features_by_id.values(), key=lambda item: item.name.casefold())

    def set_flag_state(
        self, environment: Environment, feature: Feature, enabled: bool
    ) -> FeatureState:
        if environment.uses_versioning:
            raise FlagsmithError(
                f"{environment.name} uses versioned flags. Edit and publish changes "
                "through the Flagsmith dashboard."
            )

        state = feature.states[environment.id]
        if state.id is None:
            response = self._post(
                f"/environments/{environment.api_key}/featurestates/",
                {"feature": feature.id, "enabled": enabled},
            )
        else:
            response = self._patch(
                f"/environments/{environment.api_key}/featurestates/{state.id}/",
                {"enabled": enabled},
            )

        if not isinstance(response, dict):
            raise FlagsmithError("Flagsmith returned an unexpected update response.")
        return FeatureState(
            id=self._required_int(response, "id"),
            enabled=self._required_bool(response, "enabled"),
            feature_state_value=response.get("feature_state_value"),
        )

    def set_feature_value(
        self,
        environment: Environment,
        state: FeatureState,
        value: str | None,
    ) -> FeatureState:
        if environment.uses_versioning:
            raise FlagsmithError(
                f"{environment.name} uses versioned flags. Edit and publish changes "
                "through the Flagsmith dashboard."
            )
        if state.id is None:
            raise FlagsmithError(
                "This flag has no environment-specific state yet. Toggle it first "
                "before editing its value."
            )

        response = self._patch(
            f"/environments/{environment.api_key}/featurestates/{state.id}/",
            {"feature_state_value": value},
        )
        if not isinstance(response, dict):
            raise FlagsmithError("Flagsmith returned an unexpected update response.")
        return FeatureState(
            id=self._required_int(response, "id"),
            enabled=self._required_bool(response, "enabled"),
            feature_state_value=response.get("feature_state_value"),
        )

    def _list_features(self, environment_id: int | None) -> list[dict[str, Any]]:
        page = 1
        features: list[dict[str, Any]] = []
        while True:
            params: dict[str, int] = {"page": page}
            if environment_id is not None:
                params["environment"] = environment_id
            response = self._get(
                f"/projects/{self.settings.project_id}/features/", params=params
            )

            if isinstance(response, list):
                features.extend(self._require_feature_list(response))
                return features
            if not isinstance(response, dict) or not isinstance(
                response.get("results"), list
            ):
                raise FlagsmithError("Flagsmith returned an unexpected features response.")

            features.extend(self._require_feature_list(response["results"]))
            if not response.get("next"):
                return features
            page += 1

    def _get(
        self, path: str, params: dict[str, int] | None = None
    ) -> Any:
        return self._request("GET", path, params=params)

    def _post(self, path: str, body: dict[str, Any]) -> Any:
        return self._request("POST", path, json=body)

    def _patch(self, path: str, body: dict[str, Any]) -> Any:
        return self._request("PATCH", path, json=body)

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._client.request(
                method, f"{self.api_root}{path}", **kwargs
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            hint = (
                " Check FLAGSMITH_MASTER_KEY and FLAGSMITH_URL."
                if exc.response.status_code == 401
                else ""
            )
            raise FlagsmithError(
                f"Flagsmith API returned HTTP {exc.response.status_code} "
                f"for {method} {path}.{hint}"
            ) from exc
        except httpx.RequestError as exc:
            raise FlagsmithError(
                f"Flagsmith API request failed ({type(exc).__name__})."
            ) from exc

        try:
            return response.json()
        except ValueError as exc:
            raise FlagsmithError(
                f"Flagsmith returned invalid JSON for {method} {path}."
            ) from exc

    @staticmethod
    def _require_feature_list(items: list[Any]) -> list[dict[str, Any]]:
        if any(not isinstance(item, dict) for item in items):
            raise FlagsmithError("Flagsmith returned an invalid feature list.")
        return items

    @staticmethod
    def _parse_environment(item: Any) -> Environment:
        if not isinstance(item, dict):
            raise FlagsmithError("Flagsmith returned an invalid environment.")
        api_key = item.get("api_key")
        name = item.get("name")
        if not isinstance(api_key, str) or not api_key or not isinstance(name, str):
            raise FlagsmithError("An environment is missing its name or API key.")
        return Environment(
            id=FlagsmithAPI._required_int(item, "id"),
            name=name,
            api_key=api_key,
            uses_versioning=item.get("use_v2_feature_versioning") is True,
        )

    @staticmethod
    def _parse_feature(
        item: dict[str, Any], features: dict[int, Feature]
    ) -> Feature:
        feature_id = FlagsmithAPI._required_int(item, "id")
        if feature_id not in features:
            name = item.get("name")
            if not isinstance(name, str):
                raise FlagsmithError("A feature is missing its name.")
            features[feature_id] = Feature(
                id=feature_id,
                name=name,
                default_enabled=FlagsmithAPI._required_bool(item, "default_enabled"),
            )
        return features[feature_id]

    @staticmethod
    def _required_int(data: dict[str, Any], field_name: str) -> int:
        value = data.get(field_name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise FlagsmithError(f"Flagsmith returned an invalid {field_name} value.")
        return value

    @staticmethod
    def _required_bool(data: dict[str, Any], field_name: str) -> bool:
        value = data.get(field_name)
        if not isinstance(value, bool):
            raise FlagsmithError(f"Flagsmith returned an invalid {field_name} value.")
        return value


class ConfirmProdToggle(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    CSS = """
    ConfirmProdToggle {
        align: center middle;
    }
    #dialog {
        grid-size: 2 3;
        grid-gutter: 1 2;
        padding: 1 2;
        width: 56;
        height: 11;
        border: thick #f85149;
        background: #161b22;
    }
    #question {
        column-span: 2;
        content-align: center middle;
    }
    """

    def __init__(
        self, feature_name: str, env_name: str, next_enabled: bool
    ) -> None:
        super().__init__()
        action_word = "ENABLE" if next_enabled else "DISABLE"
        self.prompt_text = f"{action_word} '{feature_name}' in {env_name}?"

    def compose(self) -> ComposeResult:
        with Grid(id="dialog"):
            yield Label(self.prompt_text, id="question")
            yield Button("Confirm", variant="error", id="confirm")
            yield Button("Cancel", variant="primary", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm")

    def action_cancel(self) -> None:
        self.dismiss(False)


class EditValueModal(ModalScreen[str | None]):
    CSS = """
    EditValueModal {
        align: center middle;
    }
    #value-dialog {
        width: 64;
        height: auto;
        padding: 1 2;
        border: thick #58a6ff;
        background: #161b22;
    }
    #value-title {
        margin-bottom: 1;
    }
    #value-actions {
        margin-top: 1;
        height: 3;
    }
    #value-actions Button {
        margin-right: 1;
    }
    """

    def __init__(
        self, feature_name: str, env_name: str, current_value: object
    ) -> None:
        super().__init__()
        self.feature_name = feature_name
        self.env_name = env_name
        self.current_text = "" if current_value is None else str(current_value)

    def compose(self) -> ComposeResult:
        with Container(id="value-dialog"):
            yield Label(
                f"Value for [bold]{self.feature_name}[/bold] in "
                f"[cyan]{self.env_name}[/cyan]:",
                id="value-title",
            )
            yield Input(
                value=self.current_text,
                placeholder="Enter value or leave blank to clear",
            )
            with Container(id="value-actions"):
                yield Button("Save", variant="success", id="save-val")
                yield Button("Cancel", variant="default", id="cancel-val")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save-val":
            self.dismiss(self.query_one(Input).value)
        else:
            self.dismiss(None)


class FlagsmithTUI(App[None]):
    TITLE = "Flagsmith Feature Flags"
    BINDINGS = [
        Binding("space", "toggle_cell", "Toggle", priority=True),
        Binding("e", "edit_value", "Edit Value", show=True),
        Binding("r", "refresh", "Refresh", priority=True),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(
        self, api: FlagsmithAPI | None = None, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self.api = api or FlagsmithAPI(Settings.from_environment())
        self.environments: list[Environment] = []
        self.features: list[Feature] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="flag-matrix", cursor_type="cell", zebra_stripes=True)
        yield Static("Connecting to Flagsmith...", id="status")
        yield Footer()

    async def on_mount(self) -> None:
        await self.refresh_matrix()

    def on_unmount(self) -> None:
        self.api.close()

    async def action_refresh(self) -> None:
        await self.refresh_matrix()

    async def action_toggle_cell(self) -> None:
        table = self.query_one("#flag-matrix", DataTable)
        row_idx = table.cursor_row
        col_idx = table.cursor_column - 1
        if not (0 <= row_idx < len(self.features)):
            self._set_status("Select a feature flag cell first.")
            return
        if not (0 <= col_idx < len(self.environments)):
            self._set_status("Select an environment cell to toggle.")
            return

        feat = self.features[row_idx]
        env = self.environments[col_idx]
        st = feat.states[env.id]
        target_state = not st.enabled
        if "prod" in env.name.lower():
            def _after_confirm(confirmed: bool | None) -> None:
                if confirmed:
                    self.run_worker(
                        self._apply_toggle(
                            row_idx, col_idx, feat, env, st, target_state
                        )
                    )
                else:
                    self._set_status(
                        f"Cancelled toggle for [bold]{feat.name}[/bold] in {env.name}."
                    )

            self.push_screen(
                ConfirmProdToggle(feat.name, env.name, target_state),
                _after_confirm,
            )
            return

        await self._apply_toggle(row_idx, col_idx, feat, env, st, target_state)

    async def action_edit_value(self) -> None:
        table = self.query_one("#flag-matrix", DataTable)
        row_idx = table.cursor_row
        col_idx = table.cursor_column

        if not (0 <= row_idx < len(self.features)) or col_idx == 0:
            self._set_status("Select a flag/environment cell to edit its value.")
            return
        if not (1 <= col_idx <= len(self.environments)):
            self._set_status("Select a valid environment cell to edit its value.")
            return

        feat = self.features[row_idx]
        env = self.environments[col_idx - 1]
        st = feat.states.get(env.id)
        if st is None:
            self._set_status("No state is available for the selected flag.")
            return
        if st.id is None:
            self._set_status(
                "This flag has no environment-specific state yet. Toggle it first "
                "before editing its value."
            )
            return

        def _on_modal_closed(new_value: str | None) -> None:
            if new_value is None:
                self._set_status("Value edit cancelled.")
                return
            cleaned_value = new_value if new_value != "" else None
            self.run_worker(
                self._apply_value(
                    row_idx, col_idx, feat, env, st, cleaned_value
                )
            )

        self.push_screen(
            EditValueModal(
                feat.name, env.name, st.feature_state_value
            ),
            _on_modal_closed,
        )

    async def refresh_matrix(self) -> None:
        self._set_status("Loading flags...")
        try:
            self.environments, self.features = await asyncio.to_thread(
                self.api.load_matrix
            )
        except FlagsmithError as exc:
            self._set_status(f"Error: {exc}")
            return

        table = self.query_one("#flag-matrix", DataTable)
        table.clear(columns=True)
        table.add_column("Feature Flag", key="feature")
        for environment in self.environments:
            table.add_column(environment.name, key=str(environment.id))
        for feature in self.features:
            cells = [
                self._state_label(feature.states[environment.id].enabled)
                for environment in self.environments
            ]
            table.add_row(feature.name, *cells, key=str(feature.id))
        table.focus()
        self._set_status(
            f"Connected to {self.api.settings.url} · "
            f"Project {self.api.settings.project_id} · "
            "Space: toggle  r: refresh  q: quit"
        )

    async def _apply_toggle(
        self,
        row_idx: int,
        col_idx: int,
        feat: Feature,
        env: Environment,
        st: FeatureState,
        target_state: bool,
    ) -> None:
        if (
            row_idx >= len(self.features)
            or col_idx >= len(self.environments)
            or self.features[row_idx] is not feat
            or self.environments[col_idx] is not env
            or feat.states.get(env.id) is not st
        ):
            self._set_status("Flag matrix changed before the toggle was applied.")
            return

        try:
            updated_state = await asyncio.to_thread(
                self.api.set_flag_state, env, feat, target_state
            )
        except FlagsmithError as exc:
            self._set_status(f"Update failed: {exc}")
            return

        feat.states[env.id] = updated_state
        self.query_one("#flag-matrix", DataTable).update_cell(
            str(feat.id),
            str(env.id),
            self._state_label(updated_state.enabled),
        )
        self._set_status(
            f"Updated '{feat.name}' in {env.name}: "
            f"{self._state_label(updated_state.enabled)}"
        )

    async def _apply_value(
        self,
        row_idx: int,
        col_idx: int,
        feat: Feature,
        env: Environment,
        st: FeatureState,
        new_value: str | None,
    ) -> None:
        if (
            row_idx >= len(self.features)
            or col_idx <= 0
            or col_idx > len(self.environments)
            or self.features[row_idx] is not feat
            or self.environments[col_idx - 1] is not env
            or feat.states.get(env.id) is not st
        ):
            self._set_status("Flag matrix changed before the value was updated.")
            return

        try:
            updated_state = await asyncio.to_thread(
                self.api.set_feature_value, env, st, new_value
            )
        except FlagsmithError as exc:
            self._set_status(f"Value update failed: {exc}")
            return

        feat.states[env.id] = updated_state
        shown_value = repr(new_value)
        self._set_status(
            Text(
                f"Updated value for '{feat.name}' in {env.name} -> {shown_value}"
            )
        )

    def _set_status(self, message: str | Text) -> None:
        self.query_one("#status", Static).update(message)

    @staticmethod
    def _state_label(enabled: bool) -> str:
        return "● ON" if enabled else "○ OFF"


if __name__ == "__main__":
    try:
        FlagsmithTUI().run()
    except FlagsmithError as exc:
        raise SystemExit(f"Configuration error: {exc}") from exc
