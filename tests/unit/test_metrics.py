"""Match and except* branch accounting in the static metrics."""

from __future__ import annotations

import ast

from repo_viz.metrics import cognitive_complexity, cyclomatic


def _function(source: str) -> ast.FunctionDef:
    node = ast.parse(source).body[0]
    assert isinstance(node, ast.FunctionDef)
    return node


FLAT_MATCH = """\
def f(x):
    match x:
        case 1: return "a"
        case 2: return "b"
        case 3: return "c"
        case 4: return "d"
        case _: return "e"
"""

NESTED_IFS = """\
def f(x):
    if x == 1:
        if x == 2:
            if x == 3:
                if x == 4:
                    if x == 5:
                        return "a"
    return "e"
"""


def test_five_case_match_is_a_five_way_dispatch() -> None:
    assert cyclomatic(_function(FLAT_MATCH).body) == 6  # one linear path plus five cases


def test_flat_match_is_cheaper_than_nested_ifs_cognitively() -> None:
    flat = cognitive_complexity(_function(FLAT_MATCH).body)
    nested = cognitive_complexity(_function(NESTED_IFS).body)
    assert flat == 10  # five sibling cases, each at depth one
    assert nested == 15  # each if nests inside the previous one
    assert flat < nested


def test_match_guards_add_one_condition_each() -> None:
    guarded = _function(
        """\
def f(x):
    match x:
        case 1 if x > 10: return "a"
        case 2 if x > 20: return "b"
        case _: return "e"
"""
    )
    unguarded = _function(
        """\
def f(x):
    match x:
        case 1: return "a"
        case 2: return "b"
        case _: return "e"
"""
    )
    assert cognitive_complexity(unguarded.body) == 6
    assert cognitive_complexity(guarded.body) == 8  # two guards on top of three cases


def test_except_star_handlers_score_like_except_handlers() -> None:
    plain = _function(
        """\
def f():
    try:
        run()
    except ValueError:
        recover()
    except TypeError:
        fallback()
"""
    )
    starred = _function(
        """\
def f():
    try:
        run()
    except* ValueError:
        recover()
    except* TypeError:
        fallback()
"""
    )
    assert cyclomatic(starred.body) == 3  # one linear path plus two handlers
    assert cyclomatic(starred.body) == cyclomatic(plain.body)
    assert cognitive_complexity(starred.body) == cognitive_complexity(plain.body) == 1


def test_each_except_star_handler_body_is_visited() -> None:
    one = _function(
        """\
def f(flag):
    try:
        run()
    except* ValueError:
        if flag:
            recover()
"""
    )
    two = _function(
        """\
def f(flag):
    try:
        run()
    except* ValueError:
        if flag:
            recover()
    except* TypeError:
        if not flag:
            fallback()
"""
    )
    assert cognitive_complexity(one.body) > 1
    assert cognitive_complexity(two.body) > cognitive_complexity(one.body)
