"""Lane credential resolution, the dotenv loader and the auth probe.

A credential VALUE never appears in output; only env var NAMES are printed.
"""

from __future__ import annotations


import pytest

from harness.credentials import (
    load_env_file,
    main,
    probe_lane,
    resolve_credentials,
)

PRODUCT_ENV = {"LILY_TOKEN": "tok-product", "LILY_BASE_URL": "https://p.example/v1"}
RESEARCH_ENV = {"JUDGE_GENERATOR_TOKEN": "tok-research"}


# --- load_env_file -------------------------------------------------------


def test_load_env_file_skips_comments_and_junk(tmp_path):
    """Comments, blanks and lines without '=' are ignored, not errors."""
    f = tmp_path / ".env"
    f.write_text("# a comment\n\nNOT_A_PAIR\n  D = 4 \n", encoding="utf-8")
    env: dict[str, str] = {}
    load_env_file(f, env)
    assert env == {"D": "4"}


def test_load_env_file_missing_is_a_no_op(tmp_path):
    """A repo without a .env still runs; the loader simply does nothing."""
    env: dict[str, str] = {}
    load_env_file(tmp_path / "absent.env", env)
    assert env == {}


# --- resolve_credentials -------------------------------------------------


def test_unknown_lane_is_rejected():
    with pytest.raises(ValueError, match="unknown lane"):
        resolve_credentials("marketing", PRODUCT_ENV)


# --- probe_lane ----------------------------------------------------------


class _Resp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def test_probe_lane_raises_on_transport_failure(monkeypatch):
    import httpx

    def boom(url, **kwargs):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(httpx, "get", boom)
    with pytest.raises(RuntimeError, match="transport"):
        probe_lane("product", env=PRODUCT_ENV)


# --- the CLI -------------------------------------------------------------


def test_main_returns_one_when_the_token_is_missing(monkeypatch, capsys):
    monkeypatch.delenv("LILY_TOKEN", raising=False)
    assert main(["product"]) == 1
    assert "FAILED" in capsys.readouterr().out


def test_main_check_runs_the_probe(monkeypatch, capsys):
    import httpx

    monkeypatch.setenv("LILY_TOKEN", "tok-product")
    monkeypatch.setenv("LILY_BASE_URL", "https://p.example/v1")
    monkeypatch.setattr(httpx, "get", lambda url, **kw: _Resp(200))
    assert main(["product", "--check"]) == 0
    assert "auth OK" in capsys.readouterr().out


def test_main_check_reports_a_failed_probe(monkeypatch, capsys):
    import httpx

    monkeypatch.setenv("LILY_TOKEN", "tok-product")
    monkeypatch.setenv("LILY_BASE_URL", "https://p.example/v1")
    monkeypatch.setattr(httpx, "get", lambda url, **kw: _Resp(500))
    assert main(["product", "--check"]) == 1
    assert "FAILED" in capsys.readouterr().out
