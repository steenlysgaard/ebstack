from __future__ import annotations

import asyncio
import hashlib
import json
import socket
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import ClassVar

from textual import work
from textual.actions import SkipAction
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Checkbox, Static
from textual.worker import get_current_worker

from .easybuild import collect_missing, modules_from_missing_lines
from .errors import EbstackError
from .git_overlays import cache_root
from .models import ResolvedStack


@dataclass(frozen=True)
class Build:
    module: str
    easyconfig: str


class BuildChoices:
    def __init__(self, stack: ResolvedStack) -> None:
        scope = json.dumps([str(stack.config_path.resolve()), stack.cpu_arch])
        key = hashlib.sha256(scope.encode()).hexdigest()
        self.path = cache_root() / "build-choices" / f"{key}.json"

    def load(self) -> frozenset[str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return frozenset()
        if not isinstance(data, list):
            return frozenset()
        return frozenset(item for item in data if isinstance(item, str))

    def save(self, modules: tuple[str, ...], local: frozenset[str]) -> None:
        choices = (self.load() - set(modules)) | local
        temporary_path = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete=False
            ) as output:
                temporary_path = Path(output.name)
                json.dump(sorted(choices), output)
            temporary_path.replace(self.path)
        except OSError as err:
            raise EbstackError(f"Could not save local build choices: {err}") from err
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


def missing_builds(stack: ResolvedStack) -> tuple[Build, ...]:
    paths, lines = collect_missing(stack)
    if any(line.startswith((" * [F]", " * [R]")) for line in lines):
        raise EbstackError(
            "Interactive install does not support forced builds or rebuilds"
        )
    modules = modules_from_missing_lines(lines)
    if len(modules) != len(paths) or len(set(modules)) != len(modules):
        raise EbstackError(
            "EasyBuild did not provide unique module names for the missing builds"
        )
    if any(not path.endswith(".eb") for path in paths):
        raise EbstackError(
            "EasyBuild could not locate an easyconfig for every missing build"
        )
    return tuple(
        Build(module, path) for module, path in zip(modules, paths, strict=True)
    )


def dependency_graph(
    stack: ResolvedStack, builds: tuple[Build, ...], cancelled: Callable[[], bool]
) -> dict[str, set[str]]:
    modules = {build.module for build in builds}

    def resolve(build: Build) -> tuple[str, set[str]]:
        if cancelled():
            return build.module, set()
        try:
            required = {
                item.module
                for item in missing_builds(
                    replace(stack, easyconfigs=(build.easyconfig,))
                )
            }
        except EbstackError as err:
            raise EbstackError(
                f"Could not resolve dependencies for {build.module}: {err}"
            ) from err
        if unexpected := required - modules:
            raise EbstackError(
                f"New dependencies for {build.module}: {', '.join(sorted(unexpected))}. "
                "Reopen the picker to refresh the build list."
            )
        return build.module, required - {build.module}

    # Query the same resolver used for the build so implicit toolchain
    # dependencies and full module names are included.
    with ThreadPoolExecutor(max_workers=4) as executor:
        return dict(executor.map(resolve, builds))


@dataclass(frozen=True)
class InstallSelection:
    builds: tuple[Build, ...]
    local: frozenset[str]


class BuildsLoaded(Message):
    def __init__(self, builds: tuple[Build, ...]) -> None:
        super().__init__()
        self.builds = builds


class PlanningFailed(Message):
    def __init__(self, error: str) -> None:
        super().__init__()
        self.error = error


class GraphLoaded(Message):
    def __init__(self, graph: dict[str, set[str]]) -> None:
        super().__init__()
        self.graph = graph


class BuildPicker(App[InstallSelection | None]):
    INLINE_PADDING = 0
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("up", "move_choice(-1)", "Previous module", show=False, priority=True),
        Binding("down", "move_choice(1)", "Next module", show=False, priority=True),
        Binding("space", "toggle_choice", "Toggle module", show=False, priority=True),
        Binding(
            "enter", "press_button('confirm')", "Confirm", show=False, priority=True
        ),
        Binding("r", "press_button('retry')", "Retry", show=False, priority=True),
        Binding(
            "c,escape", "press_button('cancel')", "Cancel", show=False, priority=True
        ),
    ]
    CSS = """
    Screen { border: round yellow; }
    Screen:inline { height: auto; }
    Screen.plan-ready { border: round green; }
    Screen.plan-blocked { border: round red; }
    #builds { height: auto; max-height: 50vh; }
    #status { height: auto; }
    #actions { height: auto; }
    .build-row { height: 1; }
    .build-row Checkbox, .build-row Checkbox:focus {
        width: 1fr;
        height: 1;
        border: none;
        border-left: solid transparent;
        padding: 0 1;
    }
    .build-row Checkbox.pending { border-left: solid yellow; }
    .build-row Checkbox.blocked { border-left: solid red; }
    .blocker {
        width: auto;
        max-width: 50%;
        height: 1;
        color: red;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    """

    def __init__(
        self,
        stack: ResolvedStack,
        local: frozenset[str],
    ) -> None:
        super().__init__()
        self.builds: tuple[Build, ...] = ()
        self.stack = stack
        self.local = local
        self.graph: dict[str, set[str]] | None = None
        self.planning_executor = ThreadPoolExecutor(max_workers=1)

    def pick(self) -> InstallSelection | None:
        try:
            return self.run(inline=True)
        finally:
            self.planning_executor.shutdown(wait=False, cancel_futures=True)

    def compose(self) -> ComposeResult:
        yield Static(
            f"Build locally on {socket.gethostname()} (unchecked builds go to Slurm)",
            markup=False,
        )
        yield VerticalScroll(id="builds")
        yield Static("Checking for missing builds…", id="status", markup=False)
        with Horizontal(id="actions"):
            yield Button(
                "Confirm (Enter)", id="confirm", variant="primary", disabled=True
            )
            yield Button("Retry (R)", id="retry", disabled=True)
            yield Button("Cancel (C/Esc)", id="cancel")

    def on_mount(self) -> None:
        self.plan()

    @work
    async def plan(self) -> None:
        loop = asyncio.get_running_loop()
        worker = get_current_worker()
        try:
            if self.builds:
                graph = await loop.run_in_executor(
                    self.planning_executor,
                    dependency_graph,
                    self.stack,
                    self.builds,
                    lambda: worker.is_cancelled,
                )
                self.post_message(GraphLoaded(graph))
            else:
                builds = await loop.run_in_executor(
                    self.planning_executor, missing_builds, self.stack
                )
                self.post_message(BuildsLoaded(builds))
        except EbstackError as err:
            self.post_message(PlanningFailed(str(err)))

    async def on_builds_loaded(self, message: BuildsLoaded) -> None:
        if not message.builds:
            self.exit(InstallSelection((), frozenset()))
            return
        self.builds = message.builds
        widgets = []
        for index, build in enumerate(self.builds):
            widgets.append(
                Horizontal(
                    Checkbox(
                        build.module,
                        value=build.module in self.local,
                        id=f"build-{index}",
                    ),
                    Static(id=f"blocker-{index}", classes="blocker", markup=False),
                    classes="build-row",
                )
            )
        await self.query_one("#builds", VerticalScroll).mount(*widgets)
        self.query_one("#build-0", Checkbox).focus()
        self.update_selection()
        self.start_planning()

    def start_planning(self) -> None:
        self.query_one("#retry", Button).disabled = True
        status = (
            "Loading EasyBuild dependency graph…"
            if self.builds
            else "Checking for missing builds…"
        )
        self.query_one("#status", Static).update(status)
        self.plan()

    def on_planning_failed(self, message: PlanningFailed) -> None:
        self.query_one("#status", Static).update(message.error)
        self.query_one("#retry", Button).disabled = False

    def on_graph_loaded(self, message: GraphLoaded) -> None:
        self.graph = message.graph
        self.update_selection()

    def selected_modules(self) -> frozenset[str]:
        return frozenset(
            build.module
            for index, build in enumerate(self.builds)
            if self.query_one(f"#build-{index}", Checkbox).value
        )

    def on_checkbox_changed(self) -> None:
        self.update_selection()

    def action_move_choice(self, step: int) -> None:
        choices = list(self.query("#builds Checkbox").results(Checkbox))
        if not choices:
            return
        focused = self.focused
        if isinstance(focused, Checkbox) and focused in choices:
            index = max(0, min(len(choices) - 1, choices.index(focused) + step))
        else:
            index = 0 if step > 0 else len(choices) - 1
        choices[index].focus()

    def action_toggle_choice(self) -> None:
        focused = self.focused
        if not isinstance(focused, Checkbox):
            raise SkipAction()
        focused.toggle()
        self.action_move_choice(1)

    def action_press_button(self, button_id: str) -> None:
        self.query_one(f"#{button_id}", Button).press()

    def update_selection(self) -> None:
        selected = self.selected_modules()
        blocked = False
        for index, build in enumerate(self.builds):
            checkbox = self.query_one(f"#build-{index}", Checkbox)
            blocker = self.query_one(f"#blocker-{index}", Static)
            missing = set()
            if checkbox.value and self.graph is not None:
                missing = self.graph[build.module] - selected
            checkbox.set_class(checkbox.value and self.graph is None, "pending")
            checkbox.set_class(bool(missing), "blocked")
            blocker.display = bool(missing)
            if missing:
                message = "Blocked by Slurm: " + ", ".join(sorted(missing))
                blocker.update(message)
                blocker.tooltip = message
            blocked |= bool(missing)
        self.query_one("#confirm", Button).disabled = self.graph is None or blocked
        self.screen.set_class(blocked, "plan-blocked")
        self.screen.set_class(self.graph is not None and not blocked, "plan-ready")
        if self.graph is not None:
            self.query_one("#status", Static).update(
                f"{len(selected)} local, {len(self.builds) - len(selected)} to Slurm"
            )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "confirm":
                self.exit(InstallSelection(self.builds, self.selected_modules()))
            case "cancel":
                self.exit()
            case "retry":
                self.start_planning()
