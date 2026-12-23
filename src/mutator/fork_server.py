"""Boot a Rails test run once, then fork it for each Ruby mutant.

The server holds the booted tests with the source under test not yet loaded,
so each child loads the mutant for itself. Whatever it cannot answer cleanly is
left to a normal ``bin/rails test``.
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

from mutator.model import Site
from mutator.sites import apply_site

_SCRIPT = r"""
require "json"

# Replies go down the original stdout. Whatever the app prints goes nowhere.
$replies = $stdout.dup
$replies.binmode
$stdout.reopen($stderr)

def say(reply)
  $replies.write("\nmutator-fork #{JSON.generate(reply)}\n")
  $replies.flush
end

def leave(reason)
  say(reason: reason)
  exit!(0) # not exit: minitest would run the tests from at_exit
end

def text(value) = value.to_s.dup.force_encoding(Encoding::UTF_8).scrub
def clock = Process.clock_gettime(Process::CLOCK_MONOTONIC)

source, original, $log = ARGV.shift(3)
files = ARGV.dup
ARGV.clear
$sources = [ source, original ].map { File.realpath(_1) }.uniq
def loaded? = $sources.any? { $LOADED_FEATURES.include?(_1) }
def rails = (Rails.application if defined?(Rails) && Rails.respond_to?(:application))

# Every Rails file but those that name the source, so no child pays for them.
def warm(source)
  rails.reload_routes_unless_loaded
  loader = Rails.autoloaders.main
  return unless (constant = loader.cpath_expected_at(source))

  named = /\b#{Regexp.escape(constant.split("::").last)}\b/
  Dir[File.expand_path("app/**/*.rb")].sort.each do |file|
    next if $sources.include?(File.realpath(file)) || File.binread(file).match?(named)

    path = loader.cpath_expected_at(file)
    Object.const_get(path) if path
  rescue StandardError, ScriptError
    # A file that cannot load here loads, or fails, in the child as it always did.
  end
  if defined?(ActiveRecord::Base)
    ActiveRecord::Base.descendants.each do |model|
      model.define_attribute_methods
    rescue StandardError
    end
  end
  if defined?(ActionDispatch::Integration::Session)
    ActiveRecord::Base.transaction do
      ActionDispatch::Integration::Session.new(rails).get("/up")
      raise ActiveRecord::Rollback
    end
  end
rescue StandardError, ScriptError
end

def child(seconds)
  reader, writer = IO.pipe
  reader.binmode
  writer.binmode
  pid = fork do
    reader.close
    $replies.close
    $stdin.reopen(File::NULL)
    File.open($log, "w") do |log|
      $stdout.reopen(log)
      $stderr.reopen(log)
    end
    GC.disable
    writer.write(JSON.generate(yield))
    writer.close
  rescue Exception => error
    writer.write(JSON.generate(lost: text(error.class))) unless writer.closed?
    writer.close unless writer.closed?
  ensure
    $stdout.flush
    exit!(0)
  end
  writer.close
  answer = +""
  deadline = clock + seconds
  loop do
    ready, = IO.select([ reader, $stdin ], nil, nil, [ deadline - clock, 0 ].max)
    if ready.nil?
      Process.kill(:KILL, pid)
      break
    elsif ready.include?($stdin) # nothing is sent while a child runs, so the tool has gone
      Process.kill(:KILL, pid)
      exit!(0)
    end
    answer << reader.readpartial(65_536)
  rescue EOFError
    break
  end
  reader.close
  Process.wait(pid)
  JSON.parse(answer)
rescue JSON::ParserError
  { "lost" => "the child gave no report" }
end

def tests
  Minitest::Runnable.runnables.flat_map do |suite|
    suite.runnable_methods.map { |name| [ "#{suite}##{name}", [ suite, name ] ] }
  end.to_h
end

def failure_of(suite, name)
  result = suite.new(name).run
  return if result.passed? || result.skipped?

  text(result.failures.map { "#{_1.class}: #{_1.message}" }.join("\n"))
end

# The unchanged source, once: how long each test takes and which lines it runs.
def survey(source)
  require "coverage"
  return { lost: "coverage is already running" } if Coverage.running?

  Coverage.start(lines: true)
  constant = Rails.autoloaders.main.cpath_expected_at(source) if rails
  Object.const_get(constant) if constant
  path = File.realpath(source)
  counts = -> { Coverage.peek_result.dig(path, :lines) || [] }
  found = tests.map do |id, (suite, name)|
    before = counts.()
    started = clock
    failed = failure_of(suite, name)
    seconds = clock - started
    lines = counts.().each_with_index.filter_map { |count, i| i + 1 if count.to_i > before[i].to_i }
    { id: id, seconds: seconds, lines: lines, failed: failed }
  end
  { tests: found }
end

def run(order)
  known = tests
  order.each do |id|
    failed = failure_of(*known.fetch(id))
    return { failed: id, output: failed } if failed
  end
  { failed: nil, output: "" }
end

begin
  $LOAD_PATH.unshift(File.expand_path("test"))
  if File.file?("config/application.rb")
    require File.expand_path("config/application")
    # Eager loading would put the source in this process.
    rails&.class&.initializer("mutator.lazy_load", before: :eager_load!) { |app| app.config.eager_load = false }
  end
  files.each { require File.expand_path(_1) }
  leave("the tests load it before any mutant can") if loaded?
  Minitest.seed ||= 1
  if ENV.delete("MUTATOR_WARM") == "1" && rails
    warm(source)
    leave("warming the app loaded it") if loaded?
  end
  ActiveRecord::Base.connection_handler.clear_all_connections!(:all) if defined?(ActiveRecord::Base)
  Process.warmup if Process.respond_to?(:warmup)

  first = child(Float(ENV.fetch("MUTATOR_SURVEY_SECONDS"))) { survey(source) }
  found = first["tests"]
  leave("the unchanged tests could not run in a fork (#{first["lost"]})") unless found
  leave("there are no tests to run") if found.empty?
  leave("an unchanged test fails in a fork") if found.any? { _1["failed"] }
  say(tests: found)

  while (line = $stdin.gets)
    request = JSON.parse(line)
    say(child(request["seconds"]) { run(request["order"]) })
  end
rescue Exception => error
  leave("the fork server stopped (#{error.class})")
end
exit!(0)
"""

_REPLY = b"mutator-fork "
_BOOT_SECONDS = 300
_SURVEY_SECONDS = 600  # the ordinary baseline has no limit; this one only stops a test that hangs
_STOP_SECONDS = 10
_MISSES = 3  # children in a row without a report, after which the server is not worth asking


def write_source(path: Path, data: bytes) -> None:
    """Write, moving the file's time on by a whole second.

    Bootsnap keys compiled code on the time in seconds, so two mutants written
    in one second could share the first one's code.
    """

    previous = int(path.stat().st_mtime)
    path.write_bytes(data)
    stamp = max(int(time.time()), previous + 1)
    os.utime(path, (stamp, stamp))


class ForkServer:
    """One booted test process for the worker tree. It never decides alone that a mutant died."""

    def __init__(
        self,
        base: Path,
        cwd: Path,
        destination: Path,
        source: Path,
        original: bytes,
        tests: list[str],
        spans: dict[tuple[str, str], tuple[int, int]],
        suspicious,
        fallback,
    ):
        self.base = base
        self.log = base / "fork.log"
        self.cwd = cwd
        self.destination = destination
        self.source = source
        self.original = original
        self.test_files = tests
        self.spans = spans
        self.suspicious = suspicious
        self.fallback = fallback
        self.timeout = float(_SURVEY_SECONDS)  # for one child; the caller sets it once the tests are timed
        self.seconds = 0.0  # what booting and running the unchanged tests took
        self.process: subprocess.Popen | None = None
        self.tests: dict[str, tuple[float, set[int]]] = {}  # seconds, lines of the source
        self.killers: list[str] = []
        self.alone: dict[str, bool] = {}  # does it pass, run first, on unchanged code?
        self.unconfirmed: list[str] = []  # killing tests since the last survivor
        self.misses = 0
        self.dead = False
        self._buffer = b""

    def _environment(self, warm: bool) -> dict[str, str]:
        environment = os.environ.copy()
        environment.setdefault("PARALLEL_WORKERS", "1")
        environment["RAILS_ENV"] = "test"
        # Never the project's own cache, which would keep mutated code for later test runs.
        environment["BOOTSNAP_CACHE_DIR"] = str(self.base / "bootsnap")
        environment["MUTATOR_WARM"] = "1" if warm else "0"
        environment["MUTATOR_SURVEY_SECONDS"] = str(_SURVEY_SECONDS)
        return environment

    def _spawn(self, warm: bool) -> dict:
        script = self.base / "fork_server.rb"
        script.write_text(_SCRIPT, encoding="utf-8")
        self._buffer = b""
        # config/boot is how bin/rails picks the project's own bundle.
        boot = 'require File.expand_path("config/boot"); load ARGV.shift'
        command = ["ruby", "-e", boot, str(script), str(self.destination), str(self.source), str(self.log)]
        try:
            self.process = subprocess.Popen(
                [*command, *self.test_files],
                cwd=self.cwd,
                env=self._environment(warm),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,  # its children share the group, so one signal ends them all
            )
        except OSError:
            return {}
        return self._read(_BOOT_SECONDS + _SURVEY_SECONDS)

    def _read(self, seconds: float) -> dict:
        """The next reply, or nothing when the server stops or takes too long."""

        process = self.process
        if process is None:
            return {}
        deadline = time.monotonic() + seconds
        while True:
            while b"\n" in self._buffer:
                line, self._buffer = self._buffer.split(b"\n", 1)
                _, marker, payload = line.partition(_REPLY)
                if marker:
                    return json.loads(payload)
            try:
                ready, _, _ = select.select([process.stdout], [], [], max(0.0, deadline - time.monotonic()))
                data = os.read(process.stdout.fileno(), 65536) if ready else b""
            except (OSError, ValueError):
                return {}
            if not data:
                return {}
            self._buffer += data

    def start(self) -> bool:
        """Boot, and run the unchanged tests once in a child, timing each."""

        if self.dead or self.process is not None:
            return not self.dead
        began = time.monotonic()
        reply = self._spawn(warm=True)
        if "warming" in reply.get("reason", ""):
            self.close()
            reply = self._spawn(warm=False)
        if "tests" not in reply:
            self.fallback(reply.get("reason", "the fork server did not start"))
            self.dead = True
            self.close()
            return False
        self.seconds = time.monotonic() - began
        self.tests = {test["id"]: (test["seconds"], set(test["lines"])) for test in reply["tests"]}
        return True

    def order(self, line: int, anchor: int, span: tuple[int, int]) -> list[str]:
        """Every test: those that run the mutated line, then the rest of its method's, then the others.

        In each group past killers go first, then the fastest.
        """

        # Ruby reports a statement spread over lines on its first one.
        if not any(line in ran for _, ran in self.tests.values()):
            line = anchor
        method = set(range(span[0], span[1] + 1))
        killers = self.killers

        def rank(test):
            seconds, ran = self.tests[test]
            return (line not in ran, not ran & method, killers.index(test) if test in killers else len(killers), seconds)

        return sorted(self.tests, key=rank)

    def _run(self, order: list[str], source: bytes) -> dict | None:
        """One child's report on `order` with `source` in place, or None without a clean one."""

        if self.process is None:
            return None
        reply: dict = {}
        write_source(self.destination, source)
        try:
            with suppress(OSError, ValueError):
                self.process.stdin.write((json.dumps({"order": order, "seconds": self.timeout}) + "\n").encode())
                self.process.stdin.flush()
                reply = self._read(self.timeout + _STOP_SECONDS)
        finally:
            write_source(self.destination, self.original)
        if "failed" not in reply:
            self.misses += 1
            if not reply or self.misses >= _MISSES:
                self.dead = True
                self.close()
            return None
        self.misses = 0
        printed = self.log.read_bytes()[-4000:].decode("utf-8", "replace") if self.log.is_file() else ""
        if reply["failed"] is not None and self.suspicious(reply["output"] + printed):
            return None
        return reply

    def _passes(self, order: list[str]) -> bool:
        reply = self._run(order, self.original)
        return reply is not None and reply["failed"] is None

    def judge(self, site: Site) -> str | None:
        """"killed", "survived", or None to have a normal test run decide."""

        if self.original[site.start : site.end].decode("utf-8") != site.original or not self.start():
            return None
        mutant = apply_site(self.original.decode("utf-8"), site.start, site.end, site.mutant)
        span = self.spans.get((site.namespace, site.form_id), (site.line, site.line))
        reply = self._run(self.order(site.line, site.anchor_line, span), mutant.encode("utf-8"))
        if reply is None:
            return None
        failed = reply["failed"]
        if failed is None:
            self.survived()
            return "survived"
        # A test that fails first thing on unchanged code proves nothing about a mutant.
        if failed not in self.alone:
            self.alone[failed] = self._passes([failed])
        if not self.alone[failed]:
            return None
        self.killers = [failed, *(test for test in self.killers if test != failed)]
        self.unconfirmed.append(failed)
        return "killed"

    def survived(self) -> None:
        self.unconfirmed.clear()

    def still_passes(self) -> bool:
        """The tests that killed since the last survivor still pass on unchanged code."""

        return not self.unconfirmed or self._passes(list(dict.fromkeys(self.unconfirmed)))

    def close(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        with suppress(OSError):
            process.stdin.close()
        with suppress(subprocess.TimeoutExpired):
            process.wait(_STOP_SECONDS)
        # Anything a test started and left behind goes with the group.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        process.stdout.close()
