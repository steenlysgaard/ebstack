import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from ebstack.cli import (
    CommonArgs,
    EasyBuildLockSettings,
    app,
    easybuild_lock_name,
    easybuild_locks_present,
    existing_lock_paths,
    lock_settings_from_options,
    parse_since_epoch,
    software_install_dir,
    to_cli_options,
)
from ebstack.models import Architecture, Layer, StackConfig
from ebstack.resolve import (
    CliOptions,
    build_include_easyblocks_options,
    build_robot_options,
    merge_jobs,
    merged_easybuild_options,
    resolve_stack,
)


def write_config(tmp_path):
    config_path = tmp_path / "ebstack.yaml"
    config_path.write_text(
        """
defaults:
  paths:
    log_root: logs
""".lstrip(),
        encoding="utf-8",
    )
    return config_path


def test_config_is_required_without_env_var() -> None:
    result = CliRunner().invoke(app, ["show-config"], env={"EBSTACK_CONFIG": ""})

    assert result.exit_code == 2
    assert "Missing option '--config'" in result.output
    assert "EBSTACK_CONFIG" in result.output


@pytest.mark.parametrize(
    ("options", "easyconfigs"),
    [
        ([], ["Common.eb", "AMD.eb", "GPU.eb"]),
        (["--only", "gpu"], ["GPU.eb"]),
        (["--only", "gpu,common"], ["GPU.eb", "Common.eb"]),
        (["--only", "common"], ["Common.eb"]),
    ],
)
def test_dry_run_selects_requested_layers(tmp_path, options, easyconfigs) -> None:
    config_path = tmp_path / "ebstack.yaml"
    config_path.write_text(
        """
architectures:
  demo:
    cpu_vendor: amd
    stack: gpu
    cuda_compute_capabilities: ["9.0"]
layers:
  common:
    easyconfigs: [Common.eb]
  amd:
    easyconfigs: [AMD.eb]
  gpu:
    easyconfigs: [GPU.eb]
""",
        encoding="utf-8",
    )
    with patch("ebstack.cli.run_command", return_value=0) as run_command:
        result = CliRunner().invoke(
            app,
            ["--config", str(config_path), "dry-run", *options],
            env={"CPU_ARCH": "demo"},
        )

    assert result.exit_code == 0, result.output
    command = run_command.call_args.args[0]
    assert [argument for argument in command if argument.endswith(".eb")] == easyconfigs


def test_parse_since_epoch_accepts_documented_absolute_formats() -> None:
    assert parse_since_epoch("2026-09-01") == parse_since_epoch("2026-09-01 00:00")


def test_parse_since_epoch_accepts_relative_days() -> None:
    before = parse_since_epoch("1d")
    after = parse_since_epoch("1d")

    assert after >= before


def test_to_cli_options_uses_registered_sbatch_and_easybuild_options() -> None:
    options = to_cli_options(
        CommonArgs(
            only="gpu",
            partition="gpu-build",
            mem="128G",
            sbatch=["constraint=zen4"],
            no=["gres", "mem-per-cpu"],
            eb_option=["--logtostdout", "--tmp-logdir=/shared/eb-tmplogs"],
            job_cores=16,
            job_max_walltime=12,
        )
    )

    assert options.only == "gpu"
    assert options.disabled_jobs == {"gres", "mem_per_cpu"}
    assert options.sbatch == [
        ("PARTITION", "gpu-build"),
        ("MEM_PER_NODE", "128G"),
        ("CONSTRAINT", "zen4"),
    ]
    assert options.easybuild == [
        ("--job-cores", "16"),
        ("--job-max-walltime", "12"),
        ("--logtostdout", ""),
        ("--tmp-logdir=/shared/eb-tmplogs", ""),
    ]


def test_merge_jobs_uses_registered_job_targets(tmp_path) -> None:
    config = StackConfig(
        path=tmp_path / "ebstack.yaml",
        log_root=tmp_path / "logs",
        defaults_jobs={
            "partition": "default-build",
            "mem": "64G",
            "job_cores": "8",
        },
        architectures={},
        layers={},
    )
    architecture = Architecture(
        name="zen4",
        cpu_vendor="amd",
        stack="cpu",
        cuda_compute_capabilities=(),
        jobs={"partition": "zen4-build", "job_max_walltime": "12"},
    )

    jobs = merge_jobs(config, architecture, disabled_jobs={"mem"})

    assert jobs.sbatch == (("PARTITION", "zen4-build"),)
    assert jobs.easybuild == (
        ("--job-cores", "8"),
        ("--job-max-walltime", "12"),
    )


def test_merged_easybuild_options_supports_flag_style_options() -> None:
    assert merged_easybuild_options(
        (("--job-cores", "8"),), [("--logtostdout", ""), ("--tmp-logdir=/shared", "")]
    ) == ["--job-cores=8", "--logtostdout", "--tmp-logdir=/shared"]


def test_existing_lock_paths_uses_easybuild_lock_name(tmp_path) -> None:
    settings = EasyBuildLockSettings(
        locks_dir=tmp_path / "software" / ".locks",
        installpath_software=tmp_path / "software",
    )
    module = "LLVM/20.1.8-GCCcore-14.3.0"
    lock_name = easybuild_lock_name(settings.installpath_software / module)
    assert lock_name.endswith("_LLVM_20.1.8-GCCcore-14.3.0.lock")

    lock_path = settings.locks_dir / lock_name
    lock_path.mkdir(parents=True)

    assert existing_lock_paths((module,), settings) == (lock_path,)


def test_existing_lock_paths_converts_dash_form_to_software_install_dir(
    tmp_path,
) -> None:
    settings = EasyBuildLockSettings(
        locks_dir=tmp_path / "software" / ".locks",
        installpath_software=Path("/home/modules/software"),
    )
    module = "LLVM-20.1.8-GCCcore-14.3.0"
    install_dir = software_install_dir(module, settings)
    assert install_dir == Path("/home/modules/software/LLVM/20.1.8-GCCcore-14.3.0")

    lock_path = (
        settings.locks_dir / "_home_modules_software_LLVM_20.1.8-GCCcore-14.3.0.lock"
    )
    lock_path.mkdir(parents=True)

    assert existing_lock_paths((module,), settings) == (lock_path,)


def test_easybuild_locks_present_checks_for_lock_entries(tmp_path) -> None:
    settings = EasyBuildLockSettings(
        locks_dir=tmp_path / "software" / ".locks",
        installpath_software=tmp_path / "software",
    )

    assert not easybuild_locks_present(settings)

    settings.locks_dir.mkdir(parents=True)
    assert not easybuild_locks_present(settings)

    (settings.locks_dir / "README").write_text("not a lock\n", encoding="utf-8")
    assert not easybuild_locks_present(settings)

    (
        settings.locks_dir / "_home_modules_software_LLVM_20.1.8-GCCcore-14.3.0.lock"
    ).mkdir()
    assert easybuild_locks_present(settings)


def test_lock_settings_honor_easybuild_prefix(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("EASYBUILD_PREFIX", str(tmp_path / "eb-prefix"))

    settings = lock_settings_from_options(())

    assert settings.installpath_software == tmp_path / "eb-prefix" / "software"
    assert settings.locks_dir == tmp_path / "eb-prefix" / "software" / ".locks"


def test_lock_settings_direct_installpath_overrides_prefix(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("EASYBUILD_PREFIX", str(tmp_path / "eb-prefix"))

    settings = lock_settings_from_options(
        ("--installpath", str(tmp_path / "install"), "--subdir-software=apps")
    )

    assert settings.installpath_software == tmp_path / "install" / "apps"
    assert settings.locks_dir == tmp_path / "install" / "apps" / ".locks"


def test_lock_settings_direct_software_and_locks_dirs_take_precedence(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("EASYBUILD_PREFIX", str(tmp_path / "eb-prefix"))

    settings = lock_settings_from_options(
        (
            "--installpath-software",
            str(tmp_path / "software"),
            "--locks-dir",
            str(tmp_path / "locks"),
        )
    )

    assert settings.installpath_software == tmp_path / "software"
    assert settings.locks_dir == tmp_path / "locks"


def test_robot_options_keep_easybuild_robot_paths_without_overlays(monkeypatch) -> None:
    monkeypatch.setenv("EASYBUILD_ROBOT_PATHS", "/existing/a:/existing/b")

    assert build_robot_options(()) == ["--robot"]


def test_robot_options_prepend_pr_overlays_with_trailing_colon(
    monkeypatch, tmp_path
) -> None:
    overlay = tmp_path / "overlay" / "easybuild" / "easyconfigs"
    monkeypatch.setenv("EASYBUILD_ROBOT_PATHS", "/existing/a:/existing/b")

    assert build_robot_options((overlay,)) == ["--robot=" + str(overlay) + ":"]


def test_fetch_sources_uses_pr_overlay_for_planning_and_fetching(
    monkeypatch, tmp_path
) -> None:
    config = write_config(tmp_path)
    with config.open("a", encoding="utf-8") as handle:
        handle.write(
            "architectures: {demo: {cpu_vendor: amd, stack: cpu}}\n"
            "layers: {common: {easyconfigs: [App-1.eb], options: [--from-pr=42]}}\n"
        )
    monkeypatch.setenv("CPU_ARCH", "demo")
    overlay = tmp_path / "overlay"
    with (
        patch("ebstack.cli.materialize_easyconfigs_prs", return_value=(overlay,)),
        patch("ebstack.easybuild.subprocess.run") as eb,
    ):
        eb.return_value.returncode = 0
        eb.return_value.stdout = " * [ ] /repo/App-1.eb (module: App/1)\n"
        result = CliRunner().invoke(app, ["--config", str(config), "fetch-sources"])

    assert result.exit_code == 0, result.output
    dry_run, fetch = [call.args[0] for call in eb.call_args_list]
    robot = f"--robot={overlay}:"
    assert "--dry-run" in dry_run and robot in dry_run
    assert "--fetch-all" in fetch and robot in fetch


@pytest.mark.parametrize("output", ["", "Unexpected EasyBuild output\n", " * [x] "])
def test_missing_reports_an_unrecognized_dry_run_plan(
    monkeypatch, tmp_path, output
) -> None:
    config = write_config(tmp_path)
    with config.open("a", encoding="utf-8") as handle:
        handle.write(
            "architectures: {demo: {cpu_vendor: amd, stack: cpu}}\n"
            "layers: {common: {easyconfigs: [App-1.eb]}}\n"
        )
    monkeypatch.setenv("CPU_ARCH", "demo")
    with patch("ebstack.easybuild.subprocess.run") as eb:
        eb.return_value.returncode = 0
        eb.return_value.stdout = output
        result = CliRunner().invoke(app, ["--config", str(config), "missing"])

    assert result.exit_code == 1
    assert "Could not recognize an EasyBuild dry-run plan" in result.output


def test_include_easyblocks_from_pr_options_are_materialized(tmp_path) -> None:
    config = StackConfig(
        path=tmp_path / "ebstack.yaml",
        log_root=tmp_path / "logs",
        defaults_jobs={},
        architectures={
            "zen4": Architecture(
                name="zen4",
                cpu_vendor="amd",
                stack="cpu",
                cuda_compute_capabilities=(),
            )
        },
        layers={
            "common": Layer(
                name="common",
                easyconfigs=("LAMMPS-7Aug2019-foss-2019b.eb",),
                options=(
                    "--from-pr=1965",
                    "--include-easyblocks-from-pr=1965,1964",
                ),
            ),
            "amd": Layer(
                name="amd",
                easyconfigs=(),
                options=(
                    "--from-pr=1964",
                    "--from-pr=1965",
                    "--include-easyblocks-from-pr=1965,1963,1963",
                ),
            ),
            "intel": Layer(name="intel", easyconfigs=(), options=()),
            "gpu": Layer(name="gpu", easyconfigs=(), options=()),
        },
    )
    overlay = tmp_path / "overlay" / "easybuild" / "easyblocks"
    (overlay / "l").mkdir(parents=True)
    (overlay / "l" / "lammps.py").write_text("# easyblock\n", encoding="utf-8")

    unresolved = resolve_stack(config=config, cpu_arch="zen4", cli_options=CliOptions())
    resolved = resolve_stack(
        config=config,
        cpu_arch="zen4",
        cli_options=CliOptions(),
        easyblock_overlays=(overlay,),
    )

    assert unresolved.easyconfig_prs == ("1965", "1964")
    assert unresolved.easyblock_prs == ("1965", "1964", "1963")
    assert unresolved.options == ()
    assert resolved.options == (
        "--include-easyblocks=" + str(overlay / "[a-z]" / "*.py"),
    )


def test_include_easyblocks_options_cover_specific_and_generic_easyblocks(
    tmp_path,
) -> None:
    overlay = tmp_path / "overlay" / "easybuild" / "easyblocks"
    overlay.mkdir(parents=True)
    (overlay / "custom.py").write_text("# easyblock\n", encoding="utf-8")
    (overlay / "p").mkdir()
    (overlay / "p" / "python.py").write_text("# easyblock\n", encoding="utf-8")
    (overlay / "generic").mkdir()
    (overlay / "generic" / "cmakemake.py").write_text("# easyblock\n", encoding="utf-8")

    assert build_include_easyblocks_options((overlay,)) == [
        "--include-easyblocks="
        + str(overlay / "*.py")
        + ","
        + str(overlay / "[a-z]" / "*.py")
        + ","
        + str(overlay / "generic" / "*.py")
    ]


def test_include_easyblocks_options_skip_empty_paths(tmp_path) -> None:
    overlay = tmp_path / "overlay" / "easybuild" / "easyblocks"
    overlay.mkdir(parents=True)

    assert build_include_easyblocks_options((overlay,)) == []


def test_check_logs_reports_failed_and_unknown_logs(tmp_path) -> None:
    config_path = write_config(tmp_path)
    log_dir = tmp_path / "logs" / "skylake_el9"
    log_dir.mkdir(parents=True)
    (log_dir / "zlib-1.3-123.out").write_text(
        "* [SUCCESS] zlib-1.3\n", encoding="utf-8"
    )
    (log_dir / "hdf5-1.14-456.out").write_text("Build failed\n", encoding="utf-8")
    (log_dir / "openmpi-789.log").write_text("still running\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["--config", str(config_path), "check-logs"])

    assert result.exit_code == 1
    assert "Logs checked: 3" in result.output
    assert " * [FAILED] skylake_el9 hdf5-1.14 " in result.output
    assert " * [UNKNOWN] skylake_el9 openmpi " in result.output
    assert " * [SUCCESS]" not in result.output
    assert "Totals: 1 failed, 1 succeeded, 1 unknown" in result.output


def test_check_logs_can_show_successful_logs(tmp_path) -> None:
    config_path = write_config(tmp_path)
    log_dir = tmp_path / "logs" / "skylake_el9"
    log_dir.mkdir(parents=True)
    log_path = log_dir / "zlib-1.3-123.out"
    log_path.write_text("* [SUCCESS] zlib-1.3\n", encoding="utf-8")
    modified = datetime(2026, 12, 14, 10, 30, 45, tzinfo=UTC)
    mtime = modified.timestamp()
    os.utime(log_path, (mtime - 60, mtime))

    result = CliRunner().invoke(
        app,
        [
            "--config",
            str(config_path),
            "check-logs",
            "--arch",
            "skylake_el9",
            "--show-success",
        ],
    )

    assert result.exit_code == 0
    assert "CPU_ARCH:     skylake_el9" in result.output
    timestamp = modified.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    assert (
        f" * [SUCCESS] skylake_el9 zlib-1.3 {timestamp} ({log_path})" in result.output
    )
    assert "Totals: 0 failed, 1 succeeded, 0 unknown" in result.output
