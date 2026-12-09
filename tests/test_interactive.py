import json
import os
import sys

import pytest
from typer.testing import CliRunner

from ebstack.cli import app


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    config = tmp_path / "stack.yaml"
    config.write_text(
        """
architectures:
  demo:
    cpu_vendor: amd
    stack: cpu
layers:
  common:
    easyconfigs: [App-1.eb]
""",
        encoding="utf-8",
    )
    eb = tmp_path / "eb"
    eb.write_text(
        f"#!{sys.executable}\n"
        """
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if "--dry-run" in args:
    if "App-1.eb" in args and (initial_gate := os.getenv("TEST_INITIAL_GATE")):
        until = time.monotonic() + 5
        while not Path(initial_gate).exists() and time.monotonic() < until:
            time.sleep(0.01)
        if not Path(initial_gate).exists():
            sys.exit(1)
    if "--ignore-osdeps" in args and "/repo/App-1.eb" in args:
        gate = os.getenv("TEST_GRAPH_GATE")
        if gate:
            until = time.monotonic() + 5
            while not Path(gate).exists() and time.monotonic() < until:
                time.sleep(0.01)
            if Path(gate).read_text() == "fail":
                print("Dependency query failed")
                sys.exit(1)
    if os.getenv("TEST_ALREADY_INSTALLED"):
        print(" * [x] /repo/App-1.eb (module: App/1)")
    else:
        if os.getenv("TEST_TOOLCHAIN"):
            print(" * [ ] /repo/Compiler-1.eb (module: Compiler/1)")
        if "/repo/Compiler-1.eb" not in args:
            print(" * [ ] /repo/Lib-1.eb (module: Lib/1)")
            if "/repo/Lib-1.eb" not in args:
                print(" * [ ] /repo/App-1.eb (module: App/1)")
else:
    with open(os.environ["TEST_BUILD_LOG"], "a") as log:
        print(json.dumps(args), file=log)
    if "--job" not in args:
        if os.getenv("TEST_LOCAL_FAILURE"):
            sys.exit(7)
        if lock := os.getenv("TEST_LOCK_ON_LOCAL"):
            Path(lock).touch()
""",
        encoding="utf-8",
    )
    eb.chmod(0o755)
    builds = tmp_path / "builds.jsonl"
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CPU_ARCH", "demo")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("EASYBUILD_PREFIX", str(tmp_path / "easybuild"))
    monkeypatch.setenv("TEST_BUILD_LOG", str(builds))

    def invoke(*args):
        return CliRunner().invoke(
            app,
            ["--config", str(config), "install", "--interactive", *args],
            catch_exceptions=False,
        )

    def commands():
        return (
            [json.loads(line) for line in builds.read_text().splitlines()]
            if builds.exists()
            else []
        )

    return invoke, commands


def test_interactive_reports_an_installed_stack_without_submitting(
    cluster, drive_picker, monkeypatch
):
    invoke, commands = cluster
    monkeypatch.setenv("TEST_ALREADY_INSTALLED", "1")

    async def installed(picker, pilot):
        await wait_for(pilot, lambda: picker.return_value is not None)

    drive_picker(installed)
    result = invoke()

    assert result.exit_code == 0, result.output
    assert "already installed" in result.output
    assert commands() == []


@pytest.fixture
def drive_picker(monkeypatch):
    import asyncio

    from textual.app import App

    def drive(interact):
        def run(picker, *, inline=False):
            assert inline

            async def session():
                async with picker.run_test() as pilot:
                    await interact(picker, pilot)
                return picker.return_value

            return asyncio.run(session())

        monkeypatch.setattr(App, "run", run)

    return drive


async def wait_for(pilot, predicate):
    import asyncio

    async with asyncio.timeout(5):
        while not predicate():
            await pilot.pause(0.02)


def test_confirming_an_all_slurm_plan_submits_one_batch(cluster, drive_picker):
    invoke, commands = cluster

    async def confirm(picker, pilot):
        await wait_for(pilot, lambda: bool(picker.query("#confirm")))
        await wait_for(pilot, lambda: not picker.query_one("#confirm").disabled)
        assert commands() == []
        await pilot.click("#confirm")

    drive_picker(confirm)
    result = invoke()

    assert result.exit_code == 0, (result.output, result.exception)
    [submission] = commands()
    assert "--job" in submission
    assert "/repo/App-1.eb" in submission


@pytest.mark.parametrize("local_failure", [False, True])
def test_mixed_selection_builds_locally_before_submitting(
    cluster, drive_picker, monkeypatch, local_failure
):
    invoke, commands = cluster
    if local_failure:
        monkeypatch.setenv("TEST_LOCAL_FAILURE", "1")

    async def choose(picker, pilot):
        from textual.widgets import Checkbox

        await wait_for(pilot, lambda: len(picker.query(Checkbox)) == 2)
        await wait_for(pilot, lambda: not picker.query_one("#confirm").disabled)
        library, application = picker.query(Checkbox)
        await pilot.click(application)
        await wait_for(pilot, lambda: application.has_class("blocked"))
        assert picker.query_one("#confirm").disabled
        await pilot.click(library)
        await wait_for(pilot, lambda: not picker.query_one("#confirm").disabled)
        await pilot.click(application)
        await wait_for(pilot, lambda: not application.value)
        await pilot.click("#confirm")

    drive_picker(choose)
    result = invoke()

    assert result.exit_code == (7 if local_failure else 0), (
        result.output,
        result.exception,
    )
    local, *jobs = commands()
    assert "--job" not in local
    assert "/repo/Lib-1.eb" in local
    assert "/repo/App-1.eb" not in local
    if local_failure:
        assert jobs == []
    else:
        [job] = jobs
        assert "--job" in job
        assert "/repo/App-1.eb" in job
        assert "/repo/Lib-1.eb" not in job


def test_retry_restores_confirmed_choices_after_local_failure(
    cluster, drive_picker, monkeypatch
):
    from textual.widgets import Checkbox

    invoke, commands = cluster
    monkeypatch.setenv("TEST_LOCAL_FAILURE", "1")

    async def confirm(picker, pilot):
        await wait_for(pilot, lambda: not picker.query_one("#confirm").disabled)
        await pilot.click("#build-0")
        await pilot.click("#confirm")

    drive_picker(confirm)
    assert invoke().exit_code == 7

    async def cancel_after_editing(picker, pilot):
        await wait_for(pilot, lambda: not picker.query_one("#confirm").disabled)
        assert [checkbox.value for checkbox in picker.query(Checkbox)] == [True, False]
        await pilot.click("#build-0")
        await pilot.click("#cancel")

    drive_picker(cancel_after_editing)
    retried = invoke()
    assert retried.exit_code == 0, (retried.output, retried.exception)
    assert len(commands()) == 1

    drive_picker(cancel_after_editing)
    assert invoke().exit_code == 0
    assert len(commands()) == 1


def test_pending_graph_allows_edits_and_retry_preserves_them(
    cluster, drive_picker, monkeypatch, tmp_path
):
    from textual.color import Color
    from textual.widgets import Checkbox

    invoke, commands = cluster
    gate = tmp_path / "graph-gate"
    monkeypatch.setenv("TEST_GRAPH_GATE", str(gate))

    async def choose(picker, pilot):
        await wait_for(pilot, lambda: len(picker.query(Checkbox)) == 2)
        library = picker.query_one("#build-0", Checkbox)
        await wait_for(pilot, lambda: library.region.height > 0)
        library.focus()
        await pilot.press("space")
        await wait_for(pilot, lambda: library.has_class("pending"))
        assert picker.screen.styles.border_top == ("round", Color.parse("yellow"))
        assert picker.query_one("#confirm").disabled
        gate.write_text("fail")
        await wait_for(pilot, lambda: not picker.query_one("#retry").disabled)
        assert library.value
        assert picker.query_one("#confirm").disabled

        gate.write_text("ok")
        await pilot.press("r")
        await wait_for(pilot, lambda: not picker.query_one("#confirm").disabled)
        assert library.value
        assert not library.has_class("pending")
        assert picker.screen.styles.border_top == ("round", Color.parse("green"))
        await pilot.press("escape")

    drive_picker(choose)
    result = invoke()

    assert result.exit_code == 0, (result.output, result.exception)
    assert commands() == []


def test_picker_opens_while_the_initial_dry_run_is_running(
    cluster, drive_picker, monkeypatch, tmp_path
):
    from textual.widgets import Checkbox

    invoke, commands = cluster
    gate = tmp_path / "initial-gate"
    monkeypatch.setenv("TEST_INITIAL_GATE", str(gate))

    async def preview(picker, pilot):
        assert picker.query_one("#confirm").disabled
        assert not picker.query(Checkbox)
        gate.touch()
        await wait_for(pilot, lambda: len(picker.query(Checkbox)) == 2)
        await pilot.press("c")

    drive_picker(preview)
    result = invoke()

    assert result.exit_code == 0, (result.output, result.exception)
    assert commands() == []


@pytest.mark.parametrize("lock_after_local", [False, True])
def test_interactive_checks_locks_before_local_and_before_submission(
    cluster, drive_picker, monkeypatch, tmp_path, lock_after_local
):
    invoke, commands = cluster
    software = tmp_path / "easybuild" / "software"
    locks = software / ".locks"
    locks.mkdir(parents=True)
    module = software / "App" / "1"
    lock = locks / (str(module).replace("/", "_") + ".lock")
    if lock_after_local:
        monkeypatch.setenv("TEST_LOCK_ON_LOCAL", str(lock))
    else:
        lock.touch()

    async def confirm(picker, pilot):
        await wait_for(pilot, lambda: not picker.query_one("#confirm").disabled)
        await pilot.click("#build-0")
        await pilot.click("#confirm")

    drive_picker(confirm)
    result = invoke()

    assert result.exit_code == 1, (result.output, result.exception)
    assert str(lock) in result.output.replace("\n", "")
    assert len(commands()) == int(lock_after_local)
    assert all("--job" not in command for command in commands())


def test_interactive_rejects_rebuild_options(cluster):
    invoke, commands = cluster

    result = invoke("--eb-option=--rebuild")

    assert result.exit_code == 1
    assert "does not support forced builds or rebuilds" in result.output
    assert commands() == []


def test_local_selection_shows_indirect_slurm_dependency(
    cluster, drive_picker, monkeypatch
):
    from textual.color import Color
    from textual.widgets import Static

    invoke, commands = cluster
    monkeypatch.setenv("TEST_TOOLCHAIN", "1")

    async def choose(picker, pilot):
        await wait_for(pilot, lambda: not picker.query_one("#confirm").disabled)
        library = picker.query_one("#build-1")
        application = picker.query_one("#build-2")
        assert library.region.height == application.region.height == 1
        assert application.region.y == library.region.y + 1
        await pilot.press("down", "space")
        assert picker.focused is application
        await pilot.press("space")
        assert picker.focused is application
        blocker = picker.query_one("#blocker-2", Static)
        await wait_for(pilot, lambda: blocker.display)
        assert blocker.region.y == application.region.y
        assert application.region.height == blocker.region.height == 1
        assert "Compiler/1" in str(blocker.content)
        assert "Lib/1" not in str(blocker.content)
        assert picker.query_one("#confirm").disabled
        assert picker.screen.styles.border_top == ("round", Color.parse("red"))
        await pilot.press("enter")
        assert picker.return_value is None
        await pilot.press("up", "up", "space")
        assert picker.focused is library
        await wait_for(pilot, lambda: not picker.query_one("#confirm").disabled)
        assert picker.screen.styles.border_top == ("round", Color.parse("green"))
        await pilot.press("enter")

    drive_picker(choose)
    result = invoke()

    assert result.exit_code == 0, (result.output, result.exception)
    [local] = commands()
    assert "--job" not in local
    assert [arg for arg in local if arg.endswith(".eb")] == [
        "/repo/Compiler-1.eb",
        "/repo/Lib-1.eb",
        "/repo/App-1.eb",
    ]
