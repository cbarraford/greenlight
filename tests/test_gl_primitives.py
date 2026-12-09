"""Unit tests for scripts/_gl/ leaf primitives (redaction, ssh_util, git_util, apple_common) and layering guard."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import check_safety  # noqa: E402
from _gl import apple_common, git_util, redaction, ssh_util  # noqa: E402


def test_redaction_primitives():
    # Construct synthetic PII/secret fixtures dynamically so outbound diff scanners never flag test source.
    priv_email = "alice" + "@" + "company.io"
    noreply_email = "noreply" + "@" + "company.io"
    example_email = "alice" + "@" + "example.com"
    phone = "-".join(("415", "555", "0199"))
    home_path = "/" + "Users/" + "alice/code"
    assert redaction.public_email(noreply_email)
    assert redaction.public_email(example_email)
    assert not redaction.public_email(priv_email)
    assert "[email redacted]" in redaction.redact_diff_pii(f"contact {priv_email}")
    assert noreply_email in redaction.redact_diff_pii(f"contact {noreply_email}")
    assert "[phone redacted]" in redaction.redact_diff_pii(f"call {phone}")
    assert "[username redacted]" in redaction.redact_diff_pii(home_path)
    rsa_open, rsa_close = "-----BEGIN " + "RSA PRIVATE KEY-----", "-----END " + "RSA PRIVATE KEY-----"
    pem_open, pem_close = "-----BEGIN " + "PRIVATE KEY-----", "-----END " + "PRIVATE KEY-----"
    assert "[private key redacted]" in redaction.redact_secrets(f"{rsa_open}\nabc\n{rsa_close}")
    assert redaction.unclosed_private_key(f"{pem_open}\nabc")
    assert not redaction.unclosed_private_key(f"{pem_open}\nabc\n{pem_close}")


def test_ssh_util_validation_and_quoting(tmp_path):
    assert ssh_util.validate_host("mini") == "mini"
    assert ssh_util.validate_host("alice@example.com") == "alice@example.com"
    with pytest.raises(ValueError):
        ssh_util.validate_host("-oProxyCommand=bad")
    with pytest.raises(ValueError):
        ssh_util.validate_host("host with space")
    assert ssh_util.remote_shell_path("~") == '"$HOME"'
    assert ssh_util.remote_shell_path("~/sub/a b") == '"$HOME"/\'sub/a b\''
    assert ssh_util.remote_shell_path("/tmp/x y") == "'/tmp/x y'"
    sock = ssh_util.control_path(tmp_path / "ssh", "tryout", "mini")
    argv = ssh_util.ssh_base("mini", control_sock=sock)
    assert argv[0] == "ssh" and argv[-2:] == ["--", "mini"]
    assert ssh_util.names_this_machine("localhost")
    assert ssh_util.names_this_machine("127.0.0.1")
    assert not ssh_util.names_this_machine("remote-box", get_hostname=lambda: "laptop.local", get_addrinfo=lambda *_a: [])


def test_git_util_and_apple_store(tmp_path, monkeypatch):
    import subprocess

    assert git_util.git_stdout(tmp_path, "rev-parse", "HEAD") is None
    assert git_util.git_toplevel(tmp_path) is None
    assert git_util.git_main_checkout(tmp_path) is None

    repo = tmp_path / "repo"
    repo.mkdir()
    assert git_util.git_run(repo, "init", "-q").returncode == 0
    assert git_util.git_toplevel(repo) == str(repo.resolve())
    assert git_util.git_main_checkout(repo) == repo.resolve()

    def _raise_missing(*_a, **_kw):
        raise FileNotFoundError("git")

    def _raise_timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired(["git"], 1)

    monkeypatch.setattr(git_util.subprocess, "run", _raise_missing)
    assert git_util.git_run(repo, "status").returncode == 127
    monkeypatch.setattr(git_util.subprocess, "run", _raise_timeout)
    assert git_util.git_run(repo, "status").returncode == 124

    store = apple_common.WorkspaceStore(lambda: tmp_path / "apple")
    ws = tmp_path / "my-ws"
    ws.mkdir()
    rec = store.save_record(ws, {"scheme": "App"})
    assert rec["scheme"] == "App" and rec["slug"].startswith("my-ws-")
    assert store.load()[rec["path"]]["scheme"] == "App"
    dropped = store.drop_record(ws)
    assert dropped is not None and dropped["scheme"] == "App"
    assert store.load() == {}


def test_check_gl_layering_blocks_upward_imports(tmp_path):
    (tmp_path / "scripts" / "_gl").mkdir(parents=True)
    (tmp_path / "scripts" / "greenlight.py").write_text("X = 1\n")
    (tmp_path / "scripts" / "_gl" / "bad.py").write_text("import greenlight\n")
    errs = check_safety.check_gl_layering(tmp_path)
    assert len(errs) == 1 and "greenlight" in errs[0]
    (tmp_path / "scripts" / "_gl" / "bad.py").write_text("import json\n")
    assert check_safety.check_gl_layering(tmp_path) == []
