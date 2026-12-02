"""Per-language scope walking — what binds a name, and every reason *not* to say it does.

The risk is asymmetric in the same way as the Python detector's, and worse here: this module
exists to accuse the front-ends of fabricating edges, so a walker that over-binds manufactures
findings that are themselves fiction. Two such bugs were found by hand-checking the first
measurement run — a TypeScript destructuring default read as a binding (3 false findings on
vue/core) and Go's short-variable-declaration scope taken to cover its own right-hand side
(5 on grpc-go). Both have a test below, and each was verified against the language spec, not
against what the walker happened to do.
"""

from __future__ import annotations

import pytest

from orchestrator.pkg.scope import NOT_APPLICABLE, WALKERS, scopes_for_source

_SUFFIX = {
    "typescript": ".ts",
    "go": ".go",
    "rust": ".rs",
    "csharp": ".cs",
    "cpp": ".cpp",
    "c": ".c",
    "kotlin": ".kt",
    "ruby": ".rb",
}
_EXTRA = {
    "typescript": "tree_sitter_typescript",
    "go": "tree_sitter_go",
    "rust": "tree_sitter_rust_orchard",
    "csharp": "tree_sitter_c_sharp",
    "cpp": "tree_sitter_cpp",
    "c": "tree_sitter_c",
    "kotlin": "tree_sitter_kotlin",
    "ruby": "tree_sitter_ruby",
}


def _shadowed(language: str, source: str, line: int) -> frozenset[str]:
    pytest.importorskip(_EXTRA[language], reason=f"install the '{language}' extra")
    fs = scopes_for_source(source.encode(), language, _SUFFIX[language])
    return fs.shadowed(line)


def _bare(language: str, source: str, line: int) -> frozenset[str]:
    pytest.importorskip(_EXTRA[language], reason=f"install the '{language}' extra")
    fs = scopes_for_source(source.encode(), language, _SUFFIX[language])
    return fs.bare_call_names(line)


# ---- the shape the whole programme is about --------------------------------


def test_typescript_parameter_shadows_a_module_function() -> None:
    src = "export function send(x: string): void {}\nexport function outer(send: F): void { send('hi'); }\n"
    assert "send" in _shadowed("typescript", src, 2)


def test_go_parameter_shadows_a_package_function() -> None:
    src = 'package main\n\nfunc Send(x string) {}\nfunc Outer(Send func(string)) { Send("hi") }\n'
    assert "Send" in _shadowed("go", src, 4)


def test_csharp_parameter_shadows_a_sibling_method() -> None:
    src = 'class A {\n  void Send(string x) {}\n  void Outer(Action<string> Send) { Send("hi"); }\n}\n'
    assert "Send" in _shadowed("csharp", src, 3)


def test_cpp_function_pointer_parameter_shadows_a_free_function() -> None:
    src = 'void send(const char *x) {}\nvoid outer(void (*send)(const char *)) { send("hi"); }\n'
    assert "send" in _shadowed("cpp", src, 2)


# ---- the file scope is not a shadow (AC: honest calls stay honest) ---------


@pytest.mark.parametrize(
    ("language", "src", "line", "name"),
    [
        ("typescript", "export function send(): void {}\nfunction honest() { send(); }\n", 2, "send"),
        ("go", "package main\nfunc Send() {}\nfunc Honest() { Send() }\n", 3, "Send"),
        ("csharp", "class A {\n  void Send() {}\n  void Honest() { Send(); }\n}\n", 3, "Send"),
        ("cpp", "void send() {}\nvoid honest() { send(); }\n", 2, "send"),
        ("c", "void send(void) {}\nvoid honest(void) { send(); }\n", 2, "send"),
    ],
)
def test_a_file_level_definition_never_shadows_itself(language: str, src: str, line: int, name: str) -> None:
    """The declaration the front-end resolved to. Counting it would flag every correct call."""
    assert name not in _shadowed(language, src, line)


# ---- binding forms, per language ------------------------------------------


def test_typescript_binding_forms() -> None:
    src = (
        "function f(xs: any, {a, b}: O, ...rest: string[]) {\n"
        "  const local = () => {};\n"
        "  let v = 1;\n"
        "  for (const item of rest) {}\n"
        "  try {} catch (err) {}\n"
        "  target();\n"
        "}\n"
    )
    assert {"xs", "a", "b", "rest", "local", "v", "item", "err"} <= _shadowed("typescript", src, 6)


def test_go_binding_forms() -> None:
    src = (
        "package main\n"
        "func f(p func(), a, b int) {\n"
        "\tlocal := func() {}\n"
        "\tvar v, w = 1, 2\n"
        "\tconst k = 3\n"
        "\tfor _, item := range xs {\n"
        "\t}\n"
        "\ttarget()\n"
        "}\n"
    )
    assert {"p", "a", "b", "local", "v", "w", "k", "item"} <= _shadowed("go", src, 8)


def test_csharp_binding_forms() -> None:
    src = (
        "class A {\n"
        "  void f(Action p, int n) {\n"
        "    Action local = () => {};\n"
        "    var v = 1;\n"
        "    foreach (var item in xs) {}\n"
        "    try {} catch (Exception err) {}\n"
        "    target();\n"
        "  }\n"
        "}\n"
    )
    assert {"p", "n", "local", "v", "item", "err"} <= _shadowed("csharp", src, 7)


def test_cpp_binding_forms() -> None:
    src = (
        "void f(void (*p)(), int n) {\n"
        "  auto lam = [](int q){ return q; };\n"
        "  int a = 1, b = 2;\n"
        "  for (auto &item : xs) {}\n"
        "  target();\n"
        "}\n"
    )
    assert {"p", "n", "lam", "a", "b", "item"} <= _shadowed("cpp", src, 5)


def test_c_binding_forms() -> None:
    src = "void f(void (*p)(void), int n) {\n  void (*local)(void) = 0;\n  target();\n}\n"
    assert {"p", "n", "local"} <= _shadowed("c", src, 3)


# ---- reasons NOT to flag ---------------------------------------------------


def test_typescript_destructuring_default_is_not_a_binding() -> None:
    """`{ arg: slotName = makeDefault() }` binds `slotName`. It does not bind `makeDefault`.

    Reading the default expression as a pattern made every later call to that import look
    shadowed — 3 of the 4 findings on vue/core, all fiction.
    """
    src = (
        "function f(xs: any) {\n  const { arg: slotName = makeDefault('x') } = xs;\n  makeDefault('y');\n}\n"
    )
    shadowed = _shadowed("typescript", src, 3)
    assert "slotName" in shadowed
    assert "makeDefault" not in shadowed


def test_typescript_array_destructuring_default_is_not_a_binding() -> None:
    src = "function f(xs: any) {\n  const [a, b = fallback()] = xs;\n  fallback();\n}\n"
    shadowed = _shadowed("typescript", src, 3)
    assert {"a", "b"} <= shadowed
    assert "fallback" not in shadowed


def test_typescript_a_function_types_own_parameters_bind_nothing() -> None:
    """`cb: (nested: string) => void` declares `nested` inside a *type*. Nothing binds it."""
    src = "function f(cb: (nested: string) => void) {\n  nested('boom');\n}\n"
    assert "nested" not in _shadowed("typescript", src, 2)


def test_go_short_declaration_is_not_in_scope_on_its_own_line() -> None:
    """Go §Declarations: the scope of a `:=` identifier begins at the end of the statement.

    `cmd := cmd(path, logger, args)` therefore calls the package-level `cmd` — idiomatic, and
    reported as invention until the rule was applied (5 false findings on grpc-go).
    """
    src = "package main\nfunc f() {\n\tcmd := cmd(path)\n\t_ = cmd\n}\n"
    assert "cmd" not in _shadowed("go", src, 3)


def test_go_short_declaration_shadows_every_line_below_it() -> None:
    src = "package main\nfunc f() {\n\tcmd := cmd(path)\n\tcmd()\n}\n"
    assert "cmd" in _shadowed("go", src, 4)


def test_cpp_declaration_is_not_in_scope_on_its_own_line() -> None:
    src = "void f() {\n  auto helper = helper();\n  helper();\n}\n"
    assert "helper" not in _shadowed("cpp", src, 2)
    assert "helper" in _shadowed("cpp", src, 3)


def test_cpp_function_pointer_parameters_own_names_bind_nothing() -> None:
    """In `void (*send)(const char *x)`, `x` names a parameter of the pointed-to function."""
    src = "void f(void (*send)(const char *x)) {\n  x();\n}\n"
    shadowed = _shadowed("cpp", src, 2)
    assert "send" in shadowed
    assert "x" not in shadowed


# ---- bare calls: the only shape a shadow can reach -------------------------


def test_a_member_call_is_not_a_bare_call() -> None:
    src = "class A {\n  m() { this.send(); other.send(); send(); }\n}\n"
    assert _bare("typescript", src, 2) == frozenset({"send"})


def test_bare_calls_are_recorded_with_their_line() -> None:
    src = "package main\nfunc f() {\n\talpha()\n\tbeta()\n}\n"
    assert _bare("go", src, 3) == frozenset({"alpha"})
    assert _bare("go", src, 4) == frozenset({"beta"})


# ---- the roster itself -----------------------------------------------------


def test_java_and_sql_are_excluded_with_a_reason_not_a_walker() -> None:
    """Silence is the failure mode this project keeps having — so absence carries a why."""
    for language in ("java", "sql", "php", "perl"):
        assert language not in WALKERS
        assert NOT_APPLICABLE[language]


def test_every_walker_declares_both_halves_of_the_contract() -> None:
    for language, walker in WALKERS.items():
        assert walker.scope_nodes, language
        assert walker.call_nodes, language


# ---- §11 finding 11: the oracle must not share the extractor's blind spot ----


def test_kotlin_for_loop_variable_shadows_a_bare_call() -> None:
    """`for (helper in fns) { helper() }` binds `helper`.

    This walker is the *oracle* for D9, so a binding it misses is a fabrication it cannot
    report — and the extractor had the identical gap, which meant the invention check
    certified the invented edge as clean. `_CFamily` has always walked `for_range_loop`;
    this module's docstring names exactly this failure ("a detector that agrees with the
    extractor by construction").
    """
    src = (
        "package p\n\nfun go(fns: List<() -> Unit>) {\n"
        "    for (helper in fns) { helper() }\n}\nfun helper() {}\n"
    )
    assert "helper" in _shadowed("kotlin", src, 4)


def test_kotlin_destructuring_for_loop_binds_both_names() -> None:
    """#392. `for ((key, value) in m) { key() }` binds `key` and `value`.

    A destructuring `for` hangs a `multi_variable_declaration` off the `for_statement`
    rather than a plain `variable_declaration`, and this walker previously only handled
    the latter — the identical gap the extractor had, so the oracle certified the
    extractor's fabrication as clean instead of catching it.
    """
    src = (
        "package p\n\nfun show(m: Map<String, String>) {\n"
        '    for ((key, value) in m) { key() }\n}\nfun key(): String = "k"\n'
    )
    assert {"key", "value"} <= _shadowed("kotlin", src, 4)


def test_kotlin_catch_parameter_shadows_a_bare_call() -> None:
    """The same rule for `catch (report: Throwable) { report() }`."""
    src = (
        "package p\n\nfun go() {\n"
        "    try { x() } catch (report: Throwable) { report() }\n}\nfun report() {}\n"
    )
    assert "report" in _shadowed("kotlin", src, 4)


def test_ruby_is_walked_rather_than_excused() -> None:
    """A bare `foo` is a local or a call depending on an earlier assignment — Ruby's own
    parser rule — so a local *can* shadow a call and Ruby cannot be NOT_APPLICABLE."""
    assert "ruby" in WALKERS
    assert "ruby" not in NOT_APPLICABLE


def test_ruby_an_earlier_assignment_shadows_a_bare_identifier() -> None:
    src = "class A\n  def run\n    helper = 1\n    helper\n  end\n  def helper; end\nend\n"
    assert "helper" in _shadowed("ruby", src, 4)
    assert "helper" in _bare("ruby", src, 4)


def test_ruby_a_bare_identifier_before_any_assignment_is_a_call() -> None:
    src = "class A\n  def run\n    helper\n    helper = 1\n  end\nend\n"
    assert "helper" not in _shadowed("ruby", src, 3)
    assert "helper" in _bare("ruby", src, 3)


def test_ruby_parameters_block_parameters_and_rescue_variables_bind() -> None:
    src = (
        "def run(a, b = 1, *c, d:, **e, &f)\n"
        "  a\n"
        "  [1].each { |item, (x, y)| item }\n"
        "  begin\n  rescue => err\n    err\n  end\n"
        "end\n"
    )
    assert {"a", "b", "c", "d", "e", "f"} <= _shadowed("ruby", src, 2)
    assert {"item", "x", "y"} <= _shadowed("ruby", src, 3)
    assert "err" in _shadowed("ruby", src, 6)


def test_ruby_a_block_parameter_does_not_leak_out_of_its_block() -> None:
    src = "def run\n  [1].each do |item|\n    item\n  end\n  item\nend\n"
    assert "item" in _shadowed("ruby", src, 3)
    assert "item" not in _shadowed("ruby", src, 5)


def test_ruby_a_call_with_arguments_or_a_receiver_is_not_a_bare_call() -> None:
    """`helper(1)` is always a method call, even with a local `helper` in scope — so it is not
    a shape a local can shadow, and the walker must not offer it as one."""
    src = "def run\n  helper = 1\n  helper(2)\n  self.helper\nend\n"
    assert _bare("ruby", src, 3) == frozenset()
    assert _bare("ruby", src, 4) == frozenset()


def test_ruby_assignment_targets_and_method_names_are_not_calls() -> None:
    src = "def run\n  a, b = pair\n  @x = a\nend\n"
    assert "a" not in _bare("ruby", src, 2) and "b" not in _bare("ruby", src, 2)
    assert "run" not in _bare("ruby", src, 1)


def test_ruby_a_def_is_a_scope_gate_for_class_body_locals() -> None:
    """Locals assigned in a class body are not visible inside its methods."""
    src = "class A\n  helper = 1\n  def run\n    helper\n  end\nend\n"
    assert "helper" not in _shadowed("ruby", src, 4)


def test_kotlin_is_walked_rather_than_excused() -> None:
    """Kotlin has one namespace and an `invoke` convention, so it cannot be NOT_APPLICABLE."""
    assert "kotlin" in WALKERS
    assert "kotlin" not in NOT_APPLICABLE


def test_rust_parameter_and_let_shadow_bare_calls() -> None:
    src = "fn helper() {}\nfn run(helper: fn()) {\n    helper();\n    let local = || {};\n    local();\n}\n"
    assert "helper" in _shadowed("rust", src, 3)
    assert "local" in _shadowed("rust", src, 5)
    assert "helper" in _bare("rust", src, 3)


def test_rust_for_and_match_bindings_are_local() -> None:
    src = "fn run(xs: Vec<fn()>) {\n for f in xs { f(); }\n match None { Some(g) => g(), _ => {} }\n}\n"
    assert "f" in _shadowed("rust", src, 2)
    assert "g" in _shadowed("rust", src, 3)
