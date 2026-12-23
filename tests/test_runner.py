import os
import signal
import sys
import time

import pytest

from mutator.cli import run
from mutator.runner import CommandRunner, _clojure_command, _python_command, missing_tests, nearest
from mutator.runner import test_plan as plan_command


def test_an_interrupted_run_leaves_no_process_behind(tmp_path):
    before = signal.signal(signal.SIGALRM, signal.default_int_handler)
    signal.setitimer(signal.ITIMER_REAL, 1)
    try:
        with pytest.raises(KeyboardInterrupt):
            CommandRunner().run(["sh", "-c", "sleep 30 & echo $! > pid; wait"], tmp_path, 20)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)
    pid = int((tmp_path / "pid").read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    os.kill(pid, signal.SIGKILL)
    pytest.fail("the test process outlived the interrupted run")


def test_nearest_walks_up_to_the_marker(tmp_path):
    root = tmp_path / "proj"
    nested = root / "src" / "demo"
    nested.mkdir(parents=True)
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    source = nested / "app.py"
    source.write_text("x = 1\n", encoding="utf-8")
    assert nearest(source, "pyproject.toml", root) == root
    assert nearest(nested, "pyproject.toml", root) == root
    assert nearest(source, "missing.toml", root) is None


def test_clojure_commands(tmp_path):
    bb = tmp_path / "bb-spec"
    bb.mkdir()
    (bb / "bb.edn").write_text('{:tasks {spec "spec"}}', encoding="utf-8")
    assert _clojure_command(bb) == ["bb", "spec", "--tag", "~no-mutate"]

    bb_test = tmp_path / "bb-test"
    bb_test.mkdir()
    (bb_test / "bb.edn").write_text("{:tasks {test (clojure \"-M:test\")}}", encoding="utf-8")
    assert _clojure_command(bb_test) == ["bb", "test"]

    spec = tmp_path / "spec"
    spec.mkdir()
    (spec / "deps.edn").write_text(
        "{:aliases {:spec {:extra-deps {speclj/speclj {}}}}}", encoding="utf-8"
    )
    assert _clojure_command(spec) == ["clj", "-M:spec", "--tag", "~no-mutate"]

    spec_only = tmp_path / "spec-only"
    spec_only.mkdir()
    (spec_only / "deps.edn").write_text("{:aliases {:spec {}}}", encoding="utf-8")
    assert _clojure_command(spec_only) == ["clj", "-M:spec"]

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "deps.edn").write_text("{:deps {}}", encoding="utf-8")
    assert _clojure_command(plain) == ["clj", "-M:test"]


def _executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)


def test_python_command_uses_an_absolute_project_interpreter(tmp_path):
    project = tmp_path / "proj"
    dot = project / ".venv" / "bin" / "python"
    _executable(dot)
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert _python_command(project) == [str(dot.absolute()), "-m", "pytest"]

    other = tmp_path / "other"
    plain = other / "venv" / "bin" / "python"
    _executable(plain)
    assert _python_command(other) == [str(plain.absolute()), "-m", "unittest", "discover"]

    _executable(other / ".venv" / "bin" / "python")
    assert _python_command(other) == [
        str((other / ".venv" / "bin" / "python").absolute()),
        "-m",
        "unittest",
        "discover",
    ]


def test_python_command_keeps_the_virtualenv_symlink(tmp_path):
    project = tmp_path / "proj"
    target = project / "real-python"
    _executable(target)
    link = project / ".venv" / "bin" / "python"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert _python_command(project) == [str(link.absolute()), "-m", "pytest"]


def test_python_command_falls_back_when_the_virtualenv_cannot_run(tmp_path):
    project = tmp_path / "proj"
    binary = project / ".venv" / "bin" / "python"
    binary.parent.mkdir(parents=True)
    binary.write_text("", encoding="utf-8")
    assert _python_command(project) == [sys.executable, "-m", "unittest", "discover"]

    missing = tmp_path / "missing"
    missing.mkdir()
    assert _python_command(missing) == [sys.executable, "-m", "unittest", "discover"]


def test_python_commands(tmp_path):
    pytest_dir = tmp_path / "py"
    pytest_dir.mkdir()
    (pytest_dir / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert _python_command(pytest_dir)[-2:] == ["-m", "pytest"]

    unit = tmp_path / "unit"
    unit.mkdir()
    assert _python_command(unit)[-3:] == ["-m", "unittest", "discover"]

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "setup.cfg").write_text("[tool:pytest]\n", encoding="utf-8")
    assert _python_command(cfg)[-2:] == ["-m", "pytest"]

    project = tmp_path / "proj"
    project.mkdir()
    (project / "pyproject.toml").write_text("[project]\ndependencies=['pytest']\n", encoding="utf-8")
    assert _python_command(project)[-2:] == ["-m", "pytest"]

    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "conftest.py").write_text("", encoding="utf-8")
    assert _python_command(conf)[-2:] == ["-m", "pytest"]


def test_a_go_package_path_is_one_argument(tmp_path):
    root = tmp_path / "proj"
    package = root / "a;echo no"
    package.mkdir(parents=True)
    (root / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    source = package / "widget.go"
    source.write_text("package main\nfunc Run() int { return 1 }\n", encoding="utf-8")
    command, directory = plan_command(root, source, "go", None)
    assert command == ["go", "test", "-count=1", "./a;echo no"]
    assert directory == root
    echoed = CommandRunner().run(["/bin/echo", command[-1]], directory, None)
    assert echoed.code == 0
    assert echoed.output.strip() == "./a;echo no"

    spaced = root / "my dir" / "widget.go"
    spaced.parent.mkdir()
    spaced.write_text("package main\nfunc Run() int { return 1 }\n", encoding="utf-8")
    command, _directory = plan_command(root, spaced, "go", None)
    assert command == ["go", "test", "-count=1", "./my dir"]
    override, override_dir = plan_command(root, source, "go", "go test ./...")
    assert override == "go test ./..."
    assert override_dir == root.resolve()


def test_a_worker_overlay_is_imported_ahead_of_the_environment(tmp_path):
    worker = tmp_path / "target" / "mutation-workers" / "run-1" / "worker-0"
    (worker / "src").mkdir(parents=True)
    (worker / "src" / "demo.py").write_text("VALUE = 'worker'\n", encoding="utf-8")
    command = f"{sys.executable} -c 'import demo; print(demo.VALUE)'"
    result = CommandRunner().run(command, worker, 5)
    assert result.code == 0
    assert result.output.strip() == "worker"


def _rails(tmp_path):
    root = tmp_path / "shop"
    for name in (
        "app/models/cart.rb",
        "app/controllers/admin/carts_controller.rb",
        "lib/tasks/util.rb",
        "app/models/orphan.rb",
        "test/models/cart_test.rb",
        "test/controllers/admin/carts_controller_test.rb",
        "test/lib/tasks/util_test.rb",
        "test/models/extra_test.rb",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    (root / "Gemfile").write_text("", encoding="utf-8")
    return root


def test_a_rails_file_runs_only_its_conventional_test(tmp_path):
    root = _rails(tmp_path)
    command, cwd = plan_command(root, root / "app/models/cart.rb", "ruby", None)
    assert command == ["bin/rails", "test", "--fail-fast", "test/models/cart_test.rb"]
    assert cwd == root.resolve()
    command, _ = plan_command(root, root / "app/controllers/admin/carts_controller.rb", "ruby", None)
    assert command[3:] == ["test/controllers/admin/carts_controller_test.rb"]
    command, _ = plan_command(root, root / "lib/tasks/util.rb", "ruby", None)
    assert command[3:] == ["test/lib/tasks/util_test.rb"]


def test_a_test_map_overrides_the_convention(tmp_path):
    root = _rails(tmp_path)
    test_map = {"app/models/cart.rb": ["test/models/extra_test.rb", "test/models/cart_test.rb"]}
    command, _ = plan_command(root, root / "app/models/cart.rb", "ruby", None, test_map)
    assert command == ["bin/rails", "test", "--fail-fast", "test/models/extra_test.rb", "test/models/cart_test.rb"]


def test_a_rails_file_without_a_test_fails_the_baseline_with_advice(tmp_path):
    root = _rails(tmp_path)
    command, _ = plan_command(root, root / "app/models/orphan.rb", "ruby", None)
    result = CommandRunner().run(command, root, 5)
    assert result.code != 0
    assert "--tests app/models/orphan.rb=" in result.output


def _flutter(tmp_path):
    root = tmp_path / "app"
    for name in (
        "lib/db.dart",
        "lib/src/cart.dart",
        "lib/orphan.dart",
        "test/db_test.dart",
        "test/src/cart_test.dart",
        "test/extra_test.dart",
        "pkg/lib/tool.dart",
        "pkg/test/tool_test.dart",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    (root / "pubspec.yaml").write_text("name: app\n", encoding="utf-8")
    (root / "pkg" / "pubspec.yaml").write_text("name: pkg\n", encoding="utf-8")
    return root


def test_a_dart_file_runs_its_mirror_test_in_the_pubspec_directory(tmp_path):
    root = _flutter(tmp_path)
    command, cwd = plan_command(root, root / "lib/db.dart", "dart", None)
    assert command == ["flutter", "test", "test/db_test.dart"]
    assert cwd == root.resolve()
    command, _ = plan_command(root, root / "lib/src/cart.dart", "dart", None)
    assert command[2:] == ["test/src/cart_test.dart"]


def test_a_dart_package_in_a_subdirectory_runs_from_its_own_pubspec(tmp_path):
    root = _flutter(tmp_path)
    command, cwd = plan_command(root, root / "pkg/lib/tool.dart", "dart", None)
    assert command == ["flutter", "test", "test/tool_test.dart"]
    assert cwd == (root / "pkg").resolve()


def test_a_dart_test_map_overrides_the_mirror(tmp_path):
    root = _flutter(tmp_path)
    test_map = {"lib/db.dart": ["test/extra_test.dart", "test/db_test.dart"]}
    command, _ = plan_command(root, root / "lib/db.dart", "dart", None, test_map)
    assert command == ["flutter", "test", "test/extra_test.dart", "test/db_test.dart"]


def test_a_dart_file_without_a_test_fails_the_baseline_with_advice(tmp_path):
    root = _flutter(tmp_path)
    command, _ = plan_command(root, root / "lib/orphan.dart", "dart", None)
    result = CommandRunner().run(command, root, 5)
    assert result.code != 0
    assert "--tests lib/orphan.dart=test/path_test.dart" in result.output


def test_check_tests_lists_each_rails_file_without_a_test(tmp_path):
    root = _rails(tmp_path)
    files = ["app/models/cart.rb", "app/models/orphan.rb", "lib/tasks/util.rb"]
    assert missing_tests(root, files, {}) == [("app/models/orphan.rb", "test/models/orphan_test.rb")]
    assert missing_tests(root, files, {"app/models/orphan.rb": ["test/models/extra_test.rb"]}) == []


def test_check_tests_option_exits_1_and_names_the_expected_path(tmp_path, capsys):
    root = _rails(tmp_path)
    assert run(["--check-tests", "--root", str(root), "app/models/cart.rb"]) == 0
    assert capsys.readouterr().out == ""
    code = run(["--check-tests", "--root", str(root), "app/models/cart.rb", "app/models/orphan.rb"])
    assert code == 1
    assert capsys.readouterr().out == "No test file for app/models/orphan.rb, expected test/models/orphan_test.rb\n"


def test_check_tests_option_honours_tests_mapping(tmp_path, capsys):
    root = _rails(tmp_path)
    args = ["--check-tests", "--root", str(root), "--tests", "app/models/orphan.rb=test/models/extra_test.rb", "app/models/orphan.rb"]
    assert run(args) == 0
    assert capsys.readouterr().out == ""


def test_check_tests_lists_each_dart_file_without_a_test(tmp_path):
    root = _flutter(tmp_path)
    files = ["lib/db.dart", "lib/orphan.dart", "pkg/lib/tool.dart"]
    assert missing_tests(root, files, {}) == [("lib/orphan.dart", "test/orphan_test.dart")]
