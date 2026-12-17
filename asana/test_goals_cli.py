#!/usr/bin/env python3
"""Unit tests for goal support in asana_client.py (mocked HTTP)."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import asana_client  # noqa: E402
from asana_client import AsanaClient  # noqa: E402


@pytest.fixture
def cli(capsys):
    """Run the CLI against canned responses; returns (stdout, recorded _request calls)."""

    def run(*argv, responses):
        env = {"ASANA_ACCESS_TOKEN": "test_token", "ASANA_WORKSPACE": "test_ws"}
        calls = []

        def fake(self, method, endpoint, params=None, json_data=None, **_):
            calls.append((method, endpoint, dict(params or {}), json_data))
            return responses[len(calls) - 1]

        with patch.dict(os.environ, env), patch.object(AsanaClient, "_request", fake), \
                patch.object(sys, "argv", ["asana", *argv]):
            asana_client.main()
        return capsys.readouterr().out, calls

    return run


def test_goals_fetches_every_page_with_chosen_fields(cli):
    pages = [
        {"data": [{"gid": "g1"}], "next_page": {"offset": "abc"}},
        {"data": [{"gid": "g2"}], "next_page": None},
    ]
    out, calls = cli("--json", "goals", "--fields", "name,privacy_setting", responses=pages)
    assert [g["gid"] for g in json.loads(out)] == ["g1", "g2"]
    assert calls[0][:2] == ("GET", "goals")
    assert calls[0][2]["workspace"] == "test_ws"
    assert calls[0][2]["opt_fields"] == "name,privacy_setting"
    assert calls[1][2]["offset"] == "abc"


def test_goals_limit_says_how_many_were_left_out(cli):
    goals = {"data": [{"gid": "g1", "name": "One"}, {"gid": "g2", "name": "Two"}]}
    out, calls = cli("goals", "-l", "1", responses=[goals])
    assert "One" in out and "Two" not in out
    assert "(1 of 2 goals)" in out
    assert "privacy_setting" in calls[0][2]["opt_fields"]


def test_goal_shows_privacy_and_subgoals(cli):
    responses = [
        {"data": {"gid": "g1", "name": "Grow", "privacy_setting": "members_only"}},
        {"data": [{"gid": "r1", "supporting_resource": {"gid": "g2", "name": "Sub", "owner": None}}]},
    ]
    out, calls = cli("goal", "g1", "--subgoals", responses=responses)
    assert "Privacy: members_only" in out
    assert "Sub" in out
    assert calls[1][1] == "goal_relationships"
    assert calls[1][2]["resource_subtype"] == "subgoal"


def test_create_goal_sends_only_given_fields(cli):
    out, calls = cli("--json", "create-goal", "Grow", "-d", "2027-03-31", responses=[{"data": {"gid": "g1"}}])
    assert json.loads(out)["gid"] == "g1"
    assert calls[0][:2] == ("POST", "goals")
    assert calls[0][3] == {"data": {"name": "Grow", "workspace": "test_ws", "due_on": "2027-03-31"}}


def test_update_goal(cli):
    _, calls = cli("update-goal", "g1", "-o", "u1", "--status", "green", responses=[{"data": {}}])
    assert calls[0][:2] == ("PUT", "goals/g1")
    assert calls[0][3] == {"data": {"owner": "u1", "status": "green"}}


def test_goal_metric(cli):
    _, calls = cli("goal-metric", "g1", "75", responses=[{"data": {}}])
    assert calls[0][:2] == ("POST", "goals/g1/setMetricCurrentValue")
    assert calls[0][3] == {"data": {"current_number_value": 75.0}}


def test_goal_links_lists_supporting_work(cli):
    link = {"gid": "r1", "supporting_resource": {"gid": "t1", "name": "Ship it", "resource_type": "task"}}
    out, calls = cli("goal-links", "g1", responses=[{"data": [link]}])
    assert "t1" in out and "Ship it" in out
    assert calls[0][2]["supported_goal"] == "g1"
    assert calls[0][2]["resource_subtype"] == "supporting_work"


@pytest.mark.parametrize("command, action", [
    ("link-goal", "addSupportingRelationship"),
    ("unlink-goal", "removeSupportingRelationship"),
])
def test_link_and_unlink(cli, command, action):
    _, calls = cli(command, "g1", "t1", responses=[{"data": {}}])
    assert calls[0][:2] == ("POST", f"goals/g1/{action}")
    assert calls[0][3] == {"data": {"supporting_resource": "t1"}}


@pytest.mark.parametrize("status", ["achieved", "partial", "missed", "dropped"])
def test_status_update_accepts_closing_statuses(cli, status):
    _, calls = cli("status-update", "create", "g1", "Done", "--text", "Why", "--status", status,
                   responses=[{"data": {"gid": "s1"}}])
    assert calls[0][3]["data"]["status_type"] == status
