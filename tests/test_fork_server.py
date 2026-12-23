"""The Ruby fork server: boot once, fork for each mutant, never invent a kill."""

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mutator.engine import mutate_file
from mutator.fork_server import ForkServer, write_source
from mutator.functions import sites_in_file
from mutator.runner import CommandResult, CommandRunner
from mutator.workers import run_mutants

pytestmark = pytest.mark.skipif(shutil.which("ruby") is None, reason="ruby is not installed")

SOURCE = """class Cart
  def self.total(a, b)
    if a > 0 && b > 0
      a + b
    else
      a - b
    end
  end
end
"""

# Today's path: one process for each run, counted in the file "boots".
RAILS = """#!/usr/bin/env ruby
File.open("boots", "a") { |file| file.puts("x") }
ARGV.shift
ARGV.delete("--fail-fast")
files = ARGV.dup
ARGV.clear
files.each { |file| require File.expand_path(file) }
"""

HELPER = """require "minitest/autorun"
autoload :Cart, File.expand_path("../lib/cart", __dir__)

def forked? = !$PROGRAM_NAME.end_with?("rails")
"""

TOTALS = """  def test_adds
    assert_equal 5, Cart.total(2, 3)
  end
"""


def _project(tmp_path, tests=TOTALS, helper=HELPER):
    root = tmp_path / "shop"
    files = {
        "Gemfile": "",
        "bin/rails": RAILS,
        "config/boot.rb": "",
        "test/test_helper.rb": helper,
        "test/lib/cart_test.rb": f'require_relative "../test_helper"\n\nclass CartTest < Minitest::Test\n{tests}end\n',
        "lib/cart.rb": SOURCE,
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / "bin" / "rails").chmod(0o755)
    return root


COMMAND = ["bin/rails", "test", "--fail-fast", "test/lib/cart_test.rb"]


def _mutate(root, command=COMMAND, timeout=20.0):
    source = root / "lib" / "cart.rb"
    sites = sites_in_file(SOURCE, source, root, "lib/cart.rb")
    assert len(sites) > 4
    outcomes = {}
    run_mutants(root, source, SOURCE.encode(), sites, 1, CommandRunner(), command, root, timeout, "lib/cart.rb", outcomes)
    assert source.read_text(encoding="utf-8") == SOURCE
    return outcomes


def _count(root):
    """Make today's path log each boot under the real project."""

    script = root / "bin" / "rails"
    script.write_text(RAILS.replace('"boots"', repr(str(root / "boots"))), encoding="utf-8")
    return lambda: len((root / "boots").read_text().splitlines()) if (root / "boots").is_file() else 0


def _booting(root):
    """The verdicts of today's path alone."""

    return _mutate(root, command=" ".join(COMMAND))


def test_forked_mutants_get_the_same_verdicts_without_booting_for_each(tmp_path, capsys):
    root = _project(tmp_path)
    boots = _count(root)
    expected = _booting(root)
    assert set(expected.values()) == {"killed", "survived"}
    before = boots()
    assert _mutate(root) == expected
    assert boots() == before
    assert "Booting" not in capsys.readouterr().err


def test_a_source_the_tests_load_themselves_boots_for_each_mutant(tmp_path, capsys):
    root = _project(tmp_path, helper=HELPER.replace('autoload :Cart, File.expand_path("../lib/cart", __dir__)', 'require File.expand_path("../lib/cart", __dir__)'))
    boots = _count(root)
    verdicts = _mutate(root)
    assert boots() == len(verdicts)
    assert set(verdicts.values()) == {"killed", "survived"}
    said = capsys.readouterr().err
    assert said.count("Booting Rails for each mutant of lib/cart.rb") == 1


def test_a_test_that_fails_on_its_own_never_kills_in_a_fork(tmp_path):
    # test_b only passes after test_a. It covers the method, so a fork runs it first.
    tests = """  i_suck_and_my_tests_are_order_dependent!

  def test_a_prepares
    $ready = true
  end

  def test_b_totals
    assert $ready
    assert_equal 5, Cart.total(2, 3)
  end
"""
    root = _project(tmp_path, tests=tests)
    expected = _booting(root)
    assert "survived" in expected.values()
    assert _mutate(root) == expected


def test_a_test_broken_by_an_earlier_one_never_kills_in_a_fork(tmp_path):
    # Alphabetically test_a runs first. The fork runs the faster test_b first, which breaks test_a.
    tests = """  i_suck_and_my_tests_are_order_dependent!

  def test_a_is_clean
    sleep 0.05
    Cart.total(2, 3)
    assert_nil $dirty
  end

  def test_b_dirties
    $dirty = true
    assert_equal 5, Cart.total(2, 3)
  end
"""
    root = _project(tmp_path, tests=tests)
    expected = _booting(root)
    assert "survived" in expected.values()
    assert _mutate(root) == expected


def test_a_child_that_never_loads_the_mutant_does_not_report_a_survivor(tmp_path):
    root = _project(tmp_path, tests=TOTALS.replace("Cart.total(2, 3)\n", "Cart.total(2, 3) unless forked?\n"))
    expected = _booting(root)
    assert "killed" in expected.values()
    assert _mutate(root) == expected


def test_a_normal_run_that_fails_unchanged_stops_the_fallback_from_killing(tmp_path):
    # The survey passes, but one mutant needs a normal run, and that run fails whatever the source.
    helper = HELPER + 'abort "broken without the mutant" unless forked?\n'
    tests = """  def test_wobbles_in_a_fork
    raise "Too many open files" if Cart.total(2, 3) != 5
  end
"""
    result = _mutate_file(_project(tmp_path, tests=tests, helper=helper))
    assert result.baseline_failed
    assert "broken without the mutant" in result.baseline_message


def test_a_stopped_run_with_several_workers_starts_no_more_mutants(tmp_path):
    started = []

    class Slow(CommandRunner):
        def run(self, command, cwd, timeout):
            started.append(cwd)
            time.sleep(0.5)
            return CommandResult(code=0, timed_out=False, seconds=0.5, output="")

    def stop(number, _frame):
        sys.exit(128 + number)

    root = _project(tmp_path)
    source = root / "lib" / "cart.rb"
    sites = sites_in_file(SOURCE, source, root, "lib/cart.rb")
    before = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, 0.2)
    try:
        with pytest.raises(SystemExit):
            run_mutants(root, source, SOURCE.encode(), sites, 2, Slow(), ["true"], root, 5, "lib/cart.rb", {})
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)
    assert len(started) == 2


@pytest.mark.parametrize(
    "mishap",
    [
        "Process.exit!(1)",
        'Process.kill("KILL", Process.pid)',
        'raise "PG::ConnectionBad: gone"',
        'raise "No space left on device"',
        'raise "Too many open files"',
        "sleep",
    ],
)
def test_a_fork_that_dies_or_loses_something_is_never_a_kill_by_itself(tmp_path, mishap):
    tests = f"""  def test_wobbles_in_a_fork
    {mishap} if Cart.total(2, 3) != 5 && forked?
  end
"""
    root = _project(tmp_path, tests=tests)
    assert set(_mutate(root, timeout=2.0).values()) == {"survived"}


def test_a_test_that_fails_unchanged_in_a_fork_boots_for_each_mutant(tmp_path, capsys):
    root = _project(tmp_path, tests=TOTALS + "  def test_fork_hates_me\n    refute forked?\n  end\n")
    boots = _count(root)
    verdicts = _mutate(root)
    assert boots() == len(verdicts)
    assert "Booting Rails" in capsys.readouterr().err


def test_a_server_that_cannot_start_boots_for_each_mutant(tmp_path, capsys):
    root = _project(tmp_path)
    (root / "config" / "boot.rb").write_text('abort "no" unless $PROGRAM_NAME.end_with?("rails")\n', encoding="utf-8")
    boots = _count(root)
    verdicts = _mutate(root)
    assert boots() == len(verdicts)
    assert capsys.readouterr().err.count("Booting Rails") == 1


# Enough of Rails to warm: one model that loads the source without naming it.
FAKE_RAILS_MODULE = """
module Rails
  Loader = Struct.new(:main)
  Names = Class.new do
    def cpath_expected_at(path) = File.basename(path, ".rb").split("_").map(&:capitalize).join
  end
  App = Class.new do
    def reload_routes_unless_loaded = nil
  end
  def self.application = @application ||= App.new
  def self.autoloaders = Loader.new(Names.new)
end
autoload :Basket, File.expand_path("../app/models/basket", __dir__)
"""


def test_warming_that_loads_the_source_starts_again_cold(tmp_path, capsys):
    root = _project(tmp_path, helper=HELPER + FAKE_RAILS_MODULE)
    model = root / "app" / "models" / "basket.rb"
    model.parent.mkdir(parents=True)
    model.write_text('class Basket\n  Object.const_get("Ca" + "rt")\nend\n', encoding="utf-8")
    boots = _count(root)
    expected = _booting(root)
    before = boots()
    assert _mutate(root) == expected
    assert boots() == before
    assert "Booting" not in capsys.readouterr().err


def test_the_server_has_ended_by_the_time_its_file_is_done(tmp_path):
    pid = tmp_path / "server"
    tests = f'  def test_adds\n    File.write({str(pid)!r}, Process.ppid) if forked?\n    assert_equal 5, Cart.total(2, 3)\n  end\n'
    _mutate(_project(tmp_path, tests=tests))
    assert not _alive(int(pid.read_text()))


def test_each_write_of_a_source_moves_its_time_on_by_a_whole_second(tmp_path):
    # Bootsnap keys compiled code on whole seconds: two mutants in one second would share it.
    path = tmp_path / "cart.rb"
    path.write_bytes(b"a")
    seen = [int(path.stat().st_mtime)]
    for data in (b"b", b"c", b"a"):
        write_source(path, data)
        assert path.read_bytes() == data
        seen.append(int(path.stat().st_mtime))
    assert seen == sorted(set(seen))


def test_tests_that_run_the_method_go_first_past_killers_then_the_fastest():
    server = ForkServer.__new__(ForkServer)
    server.tests = {
        "slow": (3.0, {4}),
        "fast": (1.0, {4}),
        "other": (0.1, {9}),
        "elsewhere": (5.0, {9}),
        "killer": (5.0, {5}),
        "unsurveyed": (9.0, set()),
    }
    server.killers = ["elsewhere", "killer"]
    assert server.order((3, 5)) == ["killer", "fast", "slow", "elsewhere", "other", "unsurveyed"]


def test_a_killing_test_that_fails_run_first_on_unchanged_code_is_not_a_kill():
    server = ForkServer.__new__(ForkServer)
    server.original = SOURCE.encode()
    server.spans, server.tests, server.killers, server.unconfirmed, server.proven = {}, {"b": (1.0, set())}, [], [], {}
    server.start = lambda: True
    # "b" fails with the mutant and without it.
    server._run = lambda order, source: {"failed": "b", "output": ""}
    site = sites_in_file(SOURCE, Path("lib/cart.rb").resolve(), Path.cwd(), "lib/cart.rb")[0]
    assert server.judge(site) is None
    assert server.unconfirmed == []


def test_the_fork_survey_stands_for_the_baseline_run(tmp_path):
    root = _project(tmp_path)
    boots = _count(root)
    result = _mutate_file(root)
    assert not result.baseline_failed
    assert boots() == 0


def _mutate_file(root):
    return mutate_file(
        root / "lib" / "cart.rb",
        root,
        runner=CommandRunner(),
        covered_lines=None,
        ignore_coverage=True,
        mutate_all=True,
        lines=None,
        test_command=None,
        timeout_factor=10,
        mutation_warning=50,
        baselines={},
    )


def test_tests_that_fail_unchanged_still_report_the_baseline_as_before(tmp_path):
    root = _project(tmp_path, tests="  def test_broken\n    flunk 'broken on purpose'\n  end\n")
    result = _mutate_file(root)
    assert result.baseline_failed
    assert result.baseline_message.startswith("Baseline failed for lib/cart.rb: bin/rails test --fail-fast")
    assert "broken on purpose" in result.baseline_message
    assert not list((root / "target" / "mutation-workers").iterdir())


# Enough of Rails to eager load: the app loads the source unless a "mutator" initializer says not to.
EAGER_APP = """module Rails
  class Application
    Config = Struct.new(:eager_load)
    HOOKS = []
    def self.initializer(name, before:, &block) = HOOKS << block
    def config = @config ||= Config.new(!ENV["CI"].to_s.empty?)
    def initialize!
      HOOKS.each { _1.call(self) }
      require File.expand_path("lib/cart") if config.eager_load
    end
    def reload_routes_unless_loaded = nil
  end
  Loader = Struct.new(:main)
  Names = Class.new do
    def cpath_expected_at(path) = File.basename(path, ".rb").split("_").map(&:capitalize).join
  end
  def self.application = @application ||= Application.new
  def self.autoloaders = Loader.new(Names.new)
end
Dir["app/models/*.rb"].each { autoload File.basename(_1, ".rb").capitalize.to_sym, File.expand_path(_1) }
"""


def _rails_app(tmp_path, monkeypatch, models=()):
    monkeypatch.setenv("CI", "true")
    helper = HELPER + 'require File.expand_path("config/application")\nRails.application.initialize!\n'
    root = _project(tmp_path, helper=helper)
    (root / "config" / "application.rb").write_text(EAGER_APP, encoding="utf-8")
    for name, text in models:
        path = root / "app" / "models" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_eager_loading_is_off_in_the_fork_server_even_under_ci(tmp_path, monkeypatch, capsys):
    root = _rails_app(tmp_path, monkeypatch)
    _mutate(root)
    assert "Booting" not in capsys.readouterr().err


def test_warming_loads_the_other_app_files_and_skips_those_that_name_the_source(tmp_path, monkeypatch, capsys):
    loaded = tmp_path / "loaded"
    record = f'File.write({str(loaded)!r}, File.basename(__FILE__) + "\\n", mode: "a")\n'
    models = [("basket.rb", record + "class Basket\nend\n"), ("namer.rb", record + "class Namer\n  Cart\nend\n")]
    root = _rails_app(tmp_path, monkeypatch, models)
    _mutate(root)
    assert set(loaded.read_text().split()) == {"basket.rb"}
    assert "Booting" not in capsys.readouterr().err


@pytest.mark.parametrize("error", ["PG::ConnectionBad", "PG::DiskFull", "No space left on device", "ActiveRecord::ConnectionFailed"])
def test_a_normal_run_that_lost_the_database_or_disk_never_counts_as_a_kill(tmp_path, capsys, error):
    class Lost(CommandRunner):
        def run(self, command, cwd, timeout):
            mutant = (cwd / "lib" / "cart.rb").read_text(encoding="utf-8") != SOURCE
            return CommandResult(code=int(mutant), timed_out=False, seconds=0.0, output=error if mutant else "")

    root = _project(tmp_path)
    source = root / "lib" / "cart.rb"
    sites = sites_in_file(SOURCE, source, root, "lib/cart.rb")
    outcomes = {}
    run_mutants(root, source, SOURCE.encode(), sites, None, Lost(), ["true"], root, 5, "lib/cart.rb", outcomes)
    assert set(outcomes.values()) == {"survived"}
    assert "lost the database" in capsys.readouterr().err


def test_a_worker_run_has_its_own_bootsnap_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOTSNAP_CACHE_DIR", "/shared")
    overlay = tmp_path / "target" / "mutation-workers" / "run-1" / "worker-0"
    (overlay / "shop").mkdir(parents=True)
    echo = ["sh", "-c", "echo $BOOTSNAP_CACHE_DIR"]
    assert CommandRunner().run(echo, overlay / "shop", 5).output.split() == [str(overlay / "bootsnap")]
    assert CommandRunner().run(echo, tmp_path, 5).output.split() == ["/shared"]


SERVER = """
import sys
from pathlib import Path
import signal
from mutator.functions import sites_in_file
from mutator.runner import CommandRunner
from mutator.workers import run_mutants

signal.signal(signal.SIGTERM, lambda number, _frame: sys.exit(128 + number))
signal.signal(signal.SIGINT, signal.default_int_handler)  # a background shell ignores it
root = Path(sys.argv[1])
source = root / "lib" / "cart.rb"
text = source.read_text()
sites = sites_in_file(text, source, root, "lib/cart.rb")
command = ["bin/rails", "test", "--fail-fast", "test/lib/cart_test.rb"]
if sys.argv[2] == "booting":
    command = " ".join(command)
run_mutants(root, source, text.encode(), sites, None, CommandRunner(), command, root, 120, "lib/cart.rb", {})
"""


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for(condition, seconds=30):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out waiting"
        time.sleep(0.05)


@pytest.mark.parametrize(
    "number,path",
    [(signal.SIGINT, "fork"), (signal.SIGTERM, "fork"), (signal.SIGKILL, "fork"), (signal.SIGINT, "booting"), (signal.SIGTERM, "booting")],
)
def test_stopping_the_tool_leaves_no_ruby_process_behind(tmp_path, number, path):
    pids = tmp_path / "pids"
    tests = f"""  def test_hangs
    return if Cart.total(2, 3) == 5

    File.write({str(pids)!r}, "#{{Process.ppid}} #{{Process.pid}}")
    sleep
  end
"""
    root = _project(tmp_path, tests=tests)
    tool = subprocess.Popen([sys.executable, "-c", SERVER, str(root), path], stderr=subprocess.DEVNULL)
    try:
        _wait_for(lambda: pids.is_file() and len(pids.read_text().split()) == 2)
        server, child = (int(pid) for pid in pids.read_text().split())
        tool.send_signal(number)
        tool.wait(30)
        _wait_for(lambda: not _alive(server) and not _alive(child), 15)
        if number != signal.SIGKILL:
            assert not list((root / "target" / "mutation-workers").iterdir())
        assert (root / "lib" / "cart.rb").read_text(encoding="utf-8") == SOURCE
    finally:
        tool.kill()
        tool.wait()


class _Server:
    """Kills everything, then finds the unchanged tests failing."""

    tests = {"CartTest#test_nothing": None}

    def start(self):
        return True

    def judge(self, site):
        return "killed"

    def still_passes(self):
        return False

    def close(self):
        pass


def test_forked_kills_are_judged_again_when_the_unchanged_tests_stop_passing(tmp_path, monkeypatch):
    monkeypatch.setattr("mutator.workers._fork_server", lambda *args: _Server())
    root = _project(tmp_path, tests="  def test_nothing\n  end\n")
    assert set(_mutate(root).values()) == {"survived"}


def test_a_normal_run_that_survives_does_not_vouch_for_the_fork_server(tmp_path, monkeypatch):
    class OneKill(_Server):
        answers = iter(["killed"])

        def judge(self, site):
            return next(self.answers, None)

    monkeypatch.setattr("mutator.workers._fork_server", lambda *args: OneKill())
    root = _project(tmp_path, tests="  def test_nothing\n  end\n")
    assert set(_mutate(root).values()) == {"survived"}
