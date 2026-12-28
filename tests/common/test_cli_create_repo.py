from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from dagshub.common import config
from dagshub.common.cli import cli


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("clone", [False, True])
def test_create_repo_visibility(monkeypatch, private, clone):
    monkeypatch.setattr(config, "quiet", config.quiet)
    create_repo = Mock(return_value=SimpleNamespace(owner="owner", name="sample"))
    monkeypatch.setattr("dagshub.common.cli.create_repo", create_repo)
    git = Mock()
    monkeypatch.setattr("dagshub.common.cli.git.Git", git)
    args = ["--host", "https://example.test", "repo", "create", "sample"]
    if private:
        args.append("--private")
    if clone:
        args.append("--clone")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    create_repo.assert_called_once()
    assert create_repo.call_args.args == ("sample",)
    assert create_repo.call_args.kwargs["host"] == "https://example.test"
    assert create_repo.call_args.kwargs.get("private", False) is private
    if clone:
        git.assert_called_once_with("sample")
        git.return_value.clone.assert_called_once_with("https://example.test/owner/sample.git")
    else:
        git.assert_not_called()
