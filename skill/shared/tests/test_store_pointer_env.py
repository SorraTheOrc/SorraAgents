"""Unit tests for the worklog store-pointer scrub helper (SA-0MXPLVKQA000GLNA).

``WL_WORKLOG_DIR`` is a *store pointer*: the ``wl`` CLI (and
``shared.project_name``) honour it over cwd-based store discovery, so a driven
child session's driver-injected value leaks into fresh-repo/temp-project test
fixtures and redirects them at the host project's store. The shared helper
here is the choke point the test runner layers over every test subprocess's
environment.

Covered contracts:

* :func:`scrub_store_pointers` returns a new mapping with every store-pointer
  variable removed, leaving the input mapping (and ``os.environ``) untouched
  and unrelated variables preserved;
* :func:`store_pointer_vars_present` reports the names present (never
  values), accepting an explicit mapping or defaulting to ``os.environ``;
* ``WL_WORKLOG_DIR`` is in the declared :data:`STORE_POINTER_ENV_VARS` tuple.
"""

from __future__ import annotations

import os

import pytest
from shared.store_pointer_env import (
    STORE_POINTER_ENV_VARS,
    scrub_store_pointers,
    store_pointer_vars_present,
)


def test_worklog_dir_is_a_declared_store_pointer():
    assert "WL_WORKLOG_DIR" in STORE_POINTER_ENV_VARS


def test_scrub_removes_pointer_and_preserves_everything_else():
    env = {
        "WL_WORKLOG_DIR": "/projects/SorraAgents/.worklog",
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/tester",
    }
    cleaned = scrub_store_pointers(env)

    assert "WL_WORKLOG_DIR" not in cleaned
    assert cleaned["PATH"] == "/usr/bin:/bin"
    assert cleaned["HOME"] == "/home/tester"
    # The input mapping is never mutated.
    assert env["WL_WORKLOG_DIR"] == "/projects/SorraAgents/.worklog"


def test_scrub_is_a_noop_when_pointer_is_absent():
    env = {"PATH": "/usr/bin"}
    assert scrub_store_pointers(env) == {"PATH": "/usr/bin"}


def test_scrub_defaults_to_os_environ(monkeypatch):
    monkeypatch.setenv("WL_WORKLOG_DIR", "/leaked/.worklog")
    monkeypatch.setenv("STORE_POINTER_TEST_SENTINEL", "keep")
    cleaned = scrub_store_pointers()

    assert "WL_WORKLOG_DIR" not in cleaned
    assert cleaned["STORE_POINTER_TEST_SENTINEL"] == "keep"
    # os.environ is never mutated by the scrub.
    assert os.environ["WL_WORKLOG_DIR"] == "/leaked/.worklog"


def test_present_reports_names_never_values():
    env = {"WL_WORKLOG_DIR": "/secret/path/.worklog", "PATH": "/usr/bin"}
    assert store_pointer_vars_present(env) == ("WL_WORKLOG_DIR",)


def test_present_empty_when_clean():
    assert store_pointer_vars_present({"PATH": "/usr/bin"}) == ()


def test_present_defaults_to_os_environ(monkeypatch):
    monkeypatch.setenv("WL_WORKLOG_DIR", "/leaked/.worklog")
    assert "WL_WORKLOG_DIR" in store_pointer_vars_present()


@pytest.mark.parametrize("name", STORE_POINTER_ENV_VARS)
def test_every_declared_pointer_is_scrubbed(name):
    assert name not in scrub_store_pointers({name: "/x", "PATH": "/usr/bin"})
