> Fork of [unclebob/mutator](https://github.com/unclebob/mutator) at `a5a0cb8`, adding Ruby/Rails support (grcarey-aquidity/agents_and_skills#131).

# mutator

Mutation testing for Clojure, Java, Go, TypeScript, Rust, Python, Ruby, and Dart. One run detects the language of each source file, applies that language's mutation rules, and writes the snapshot [uml-viewer](https://github.com/unclebob/uml-viewer) already reads.

Clojure follows [clj-mutate](https://github.com/unclebob/clj-mutate). Go follows [mutate4go](https://github.com/unclebob/mutate4go). Java follows [mutate4java](https://github.com/unclebob/mutate4java). TypeScript, Rust, Python, Ruby, and Dart use the same decisions as Java, spelled in that language. Function names and namespaces come from [crapper](https://github.com/unclebob/crapper), which is what uml-viewer joins to `.metrics/crap.edn`.

A mutant is killed when the tests fail or time out. It survives when the tests still pass. A site on a line the coverage report does not hit is uncovered and is not run. The score uml-viewer paints is killed / (killed + survived).

## Run

```bash
./mutator
```

The first run creates `.venv` and installs the tool. crapper has to be checked out next to this directory (`../crapper`), because that is where the namespace and function names come from. From a project root the tool walks the tree, skips `test`, `spec`, `vendor`, `node_modules`, and `target`, and writes `.metrics/mutate/<namespace>.edn`.

The first run of a tree executes every covered mutant. Start with the file you are working on.

```bash
./mutator src/demo/core.clj          # one file, or a directory
./mutator --scan src/demo           # list sites, do not run tests
./mutator --changed                 # git additions and edits
./mutator --mutate-all              # rerun killed mutants too
./mutator --no-coverage             # do not skip uncovered lines
./mutator --use-existing-coverage   # read reports already on disk
./mutator --test-command "pytest -q tests/test_demo.py"
./mutator --max-workers 3 src/demo/core.clj
```

Once a snapshot exists, the next run is differential. It reruns survivors and every site in a function whose text changed. Killed mutants in an unchanged function stay killed. `--since-last-run` is that same selection. `--mutate-all` ignores it.

Exit `0` when every executed mutant was killed. Exit `2` when the baseline tests fail. Exit `3` when a mutant survives. A failed baseline does not rewrite the snapshot.

## Workers

Mutants of one file run at the same time. The default is one worker per core. `--max-workers` sets the cap. The run uses the smaller of that cap, the number of cores, and the number of selected sites. Files are still taken one at a time.

Each worker is a directory under `target/mutation-workers`. The file being mutated is a private copy. A module that reaches that file through a relative import is copied too, so Node resolves the import to the private copy. The rest of the tree is linked. The original files stay as they are. The overlay is removed when that file's mutants finish.

The baseline still runs once, in the real tree, before any worker starts. The mutant command then runs inside the worker, in the same directory it would have used in the real tree, so a relative path such as `src` or `./pkg` refers to the overlay. A copy left under `target/mutator-backup/` by an interrupted older run is restored before a non-scan run.

## Snapshot

uml-viewer loads every `*.edn` file under `.metrics/mutate`. Each file is one namespace. A Java file with an inner class, or a Go file with a function and a method, therefore writes more than one file. Two Go files in the same package share one snapshot, and rerunning one of them keeps the other's forms.

```clojure
{:version 1
 :source "src/demo/board.py"
 :namespace "demo.board.Board"
 :outcomes {"[\"src/demo/board.py\",\"demo.board.Board\",\"defn/place\",10,11,\">\",\">=\"]" :survived}
 :forms [{:id "defn/place"
          :kind "defn"
          :file "src/demo/board.py"
          :line 2
          :end-line 4
          :hash "…"
          :killed 1
          :survived 1
          :uncovered 0
          :sites 2}
         {:id "defn-/_hide"
          :kind "defn-"
          :killed 0
          :survived 0
          :uncovered 1
          :sites 1}]}
```

`:namespace` is the class key crapper uses. The form id is what the viewer splits:

| Form id | Operation | Private |
| --- | --- | --- |
| `defn/place` | `place` | no |
| `defn-/hide` | `hide` | yes |

`:sites` is every mutation in the function, including uncovered ones. The viewer prints `---no mutation sites---` when that count is zero.

| Language | `:namespace` | `:name` |
| --- | --- | --- |
| Clojure | the `ns` | the `defn` / `defn-` name |
| Java | `package.Class`, or `package.Outer.Inner` | the method name |
| Go | the package import path, or `import/path.Receiver` | the function or method name |
| TypeScript | the dotted module path, or `module.Class` | the function or method name |
| Rust | `crate::module`, or `crate::module::Type` | the function or method name |
| Python | the dotted module path, or `module.Class` | the function or method name |
| Ruby | `Module::Class` from lexical nesting, or `Object` at top level | the method name, or `self.name` for a singleton method |
| Dart | the library path without `.dart` (`lib/db`), or `lib/db.Db` for a class method | the function or method name |

`defn-` is Clojure's private form. Elsewhere a private method, an unexported Go function, a Python name that starts with `_`, a Rust function that is not `pub`, a Dart name that starts with `_`, or a TypeScript `private` / `#` name uses `defn-/`.

## What each language mutates

Tokens inside strings, comments, and quoted Clojure forms are left alone. A replacement that does not compile fails the test run and counts as killed.

| Language | Mutations |
| --- | --- |
| Clojure | clj-mutate's head symbols: `+`/`-`, `*` to `/`, `inc`/`dec`, comparisons, `=`/`not=`, `if`/`if-not`, `when`/`when-not`, `and`/`or`, and the seq, predicate, and coercion pairs. `true`/`false` and `0`/`1` anywhere. |
| Java | `true`/`false`, `==`/`!=`, `<`/`<=`, `>`/`>=`, `+`/`-`, `*`/`/`, `&&`/`||`, delete `!` and unary `-`, `0`/`1`. Constructors are not entries, matching crapper. |
| Go | mutate4go: `+`/`-`, `*` to `/` only, comparisons, `==`/`!=`, `true`/`false`, `&&`/`||`, `0`/`1`. |
| TypeScript | the Java set, plus `===`/`!==`, `??` to `||`, and `?.` to `.`. A call or index drops `?.` (`a?.()` becomes `a()`). `.js`, `.jsx`, `.mjs`, and `.cjs` use these rules. |
| Rust | the Java set (`&&`/`||`, `!`, unary `-`). |
| Python | the Java set, spelled `and`/`or`, `not`, and `True`/`False`. |
| Ruby | `==`/`!=`, `<`/`<=`, `>`/`>=`, `+`/`-`, `*`/`/`, `&&`/`||`, `and`/`or`, `if`/`unless` (and the modifier forms), `true`/`false`, `nil` to `true`, `0`/`1`. `===` and an `if` with an `elsif` have no valid mutant and are left alone. |
| Dart | the Java set: `==`/`!=`, `<`/`<=`, `>`/`>=`, `+`/`-`, `*`/`/`, `&&`/`||`, delete `!`, `true`/`false`, `0`/`1`. `??` is left alone, because most `??` to `||` mutants do not compile. |

## Tests and coverage

The baseline command has to pass before any mutant runs. A mutant's timeout is ten times that baseline, and at least two seconds. `--timeout-factor` changes the multiple. `--test-command` replaces the default. Defaults:

| Language | Command | Where |
| --- | --- | --- |
| Clojure | `clj -M:spec --tag ~no-mutate` when Speclj is on the classpath, otherwise `clj -M:test` or `bb spec` | nearest `deps.edn` or `bb.edn` |
| Java | `mvn -q test -DexcludeTags=no-mutate` | nearest `pom.xml` |
| Go | `go test -count=1` of the file's package | nearest `go.mod` |
| TypeScript | `npm test` | nearest `package.json` |
| Rust | `cargo test` | nearest `Cargo.toml` |
| Python | the project's `.venv` or `venv` Python running `pytest`, or `unittest discover` | nearest project file |
| Ruby | `bin/rails test --fail-fast <the file's test>` | nearest `Gemfile` |
| Dart | `flutter test <the file's test>` | nearest `pubspec.yaml` |

Coverage is generated with crapper's commands unless `--use-existing-coverage` or `--no-coverage` is set. A file missing from the report is treated as uncovered, and the run says so.

### Dart and Flutter

Flutter only. Each source runs only its own test. `lib/db.dart` runs `test/db_test.dart`, and `lib/src/x.dart` runs `test/src/x_test.dart`, both from the nearest `pubspec.yaml`. A source with no such file fails the baseline and names `--tests`. Pure Dart packages (`dart test`) are not supported.

Coverage is `flutter test --coverage`, read from `coverage/lcov.info`. Dart defaults to one worker. Each worker copies the source's nearest `pubspec.yaml` and `.dart_tool` rather than linking them, because Flutter's package config resolves the real project directory.

### Ruby and Rails

A full Rails suite per mutant is too slow, so each source file runs only its own test file, and stops at its first failure (`--fail-fast`), which is already enough to kill the mutant. `app/models/foo.rb` runs `test/models/foo_test.rb`, `app/controllers/a/b_controller.rb` runs `test/controllers/a/b_controller_test.rb`, and `lib/x.rb` runs `test/lib/x_test.rb`. A source with no such file fails the baseline and names the option below. `--tests` replaces the convention and may be repeated. `--test-command` still replaces everything.

```bash
./mutator --use-existing-coverage app/models/sitting.rb
./mutator --tests app/models/sitting.rb=test/models/sitting_test.rb,test/services/sitting_flow_test.rb app/models/sitting.rb
```

Coverage is SimpleCov's `coverage/coverage.json`. Without `--use-existing-coverage` the run first executes `COVERAGE=1 bin/rails test`, which is the whole suite.

Rails resolves its root from the real path of `config/application.rb`, `bin/rails`, and `test/test_helper.rb`, so a Ruby worker copies `config`, `bin`, `test`, `Gemfile`, `Gemfile.lock`, and `config.ru` and links the rest. The worker directory also takes the project directory's name (`worker-0/<project>`), so a `database.yml` that names the test database after the checkout directory reaches the project's own database and creates none. `PARALLEL_WORKERS=1` stops Rails forking the tests onto extra `_0`, `_1` databases. Ruby defaults to one worker, because the workers share that one database. `--max-workers` raises it at your own risk.

With one worker, `bin/rails test --fail-fast` is not booted for every mutant. One Ruby process boots the test environment and the source's test files through `config/boot.rb`, with eager loading off, then forks a child for each mutant. The first child runs the unchanged tests, which stands for the baseline run and records how long each test takes and which lines it runs. Each mutant's child loads the mutated source itself and runs the tests one at a time, stopping at the first failure: tests that run the mutated method go first, then the rest. A survivor has therefore run the whole test file, and counts only when its child loaded the mutated source. A kill counts only if the same tests, in the same order up to the killing one, also pass in a fresh child on the unchanged source.

A normal `bin/rails test` decides instead whenever a child gives no clean answer: it dies or times out, it survives without loading the mutant, or its failure mentions a lost database, a full disk or a shortage. The whole file uses the normal command when the tests or the app load the source while booting, when an unchanged test fails in a fork or when the server does not start. The run says so in one line. It does the same, silently, without `config/boot.rb`, without `fork`, with `--max-workers` above 1 or with `--test-command`. A normal run that lost the database or the disk never counts as a kill. Before the first normal run of a mutant in a file the server surveyed, the unchanged tests are run that way once, and the file fails its baseline if they do not pass.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```
