"""Parsing `Depends on #N` declarations, finding cycles, and the order queued issues start in."""

from __future__ import annotations

import pytest

from software_factory.deps import cycles, parse_requires, start_order


@pytest.mark.parametrize("body, expected", [
    ("Depends on #12", [12]),
    ("Blocked by #12", [12]),
    ("- blocked by: #12, #14", [12, 14]),
    ("* Depends on #5", [5]),
    ("+ depends on #5", [5]),
    ("DEPENDS ON #3 and #4", [3, 4]),
    ("   Depends on: #1,#2 #3, and #4", [1, 2, 3, 4]),
    ("Depends on #12.", [12]),
    ("Intro.\n\nDepends on #7\nBlocked by #8\n", [7, 8]),
    ("Depends on #12 and also #13", [12]),
    ("Depends on #12 because of #13", [12]),
])
def test_matching_forms(body, expected):
    assert parse_requires(100, body) == expected


@pytest.mark.parametrize("body", [
    "Write a line such as `Depends on #12` in the body.",
    "This depends on #12.",
    "Depends on acme/demo#12",
    "Depends on issue #12",
    "Dependson #12",
    "Depends onto #12",
    "1. Depends on #12",
    "```\nDepends on #12\n```",
    "~~~md\nBlocked by #12\n~~~",
    "```\n~~~\nDepends on #12\n```",
    "",
])
def test_non_matching_lines(body):
    assert parse_requires(1, body) == []


def test_text_after_a_fence_closes_matches_again():
    assert parse_requires(1, "```\nDepends on #2\n```\nDepends on #3") == [3]


def test_self_and_duplicate_edges_are_dropped():
    assert parse_requires(5, "Depends on #5, #6\nBlocked by #6 and #7") == [6, 7]


def test_two_cycle_ignored_outside_edge_kept():
    edges = {(1, 2), (2, 1), (1, 9), (3, 1)}
    assert cycles(edges, {1, 2, 3}) == [[1, 2]]


def test_three_cycle_found():
    edges = {(3, 5), (5, 7), (7, 3), (7, 8), (8, 9)}
    assert cycles(edges, {3, 5, 7, 8, 9}) == [[3, 5, 7]]


def test_cycle_through_unqueued_issue_is_not_a_cycle():
    assert cycles({(1, 2), (2, 1)}, {1}) == []


def test_two_separate_cycles():
    assert cycles({(1, 2), (2, 1), (4, 3), (3, 4), (5, 1)}, {1, 2, 3, 4, 5}) == [[1, 2], [3, 4]]


def test_no_edges_keeps_number_order():
    assert start_order([1, 2, 3], set()) == [1, 2, 3]


def test_prerequisite_comes_first_with_lowest_number_tie_break():
    # 1 requires 4; 2 requires 4 and 3; 5 is free.
    edges = {(1, 4), (2, 4), (2, 3)}
    assert start_order([1, 2, 3, 4, 5], edges) == [3, 4, 1, 2, 5]


def test_edges_outside_the_list_do_not_affect_order():
    assert start_order([1, 2], {(1, 99), (2, 1)}) == [1, 2]
    assert start_order([1, 2], {(1, 2)}) == [2, 1]
