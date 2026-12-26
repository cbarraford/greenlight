"""Unit tests for scripts/_gl/ leaf primitives (redaction, ssh_util, apple_common) and layering guard."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import check_safety  # noqa: E402
from _gl import apple_common, redaction, ssh_util  # noqa: E402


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
    mine = {"get_hostname": lambda: "laptop.local", "get_addrinfo": lambda *_a: [(2, 1, 6, "", ("10.0.0.5", 0)), (30, 1, 6, "", ("fe80::1%en0", 0, 0, 1))]}
    assert ssh_util.names_this_machine("me@10.0.0.5", **mine) and ssh_util.names_this_machine("fe80::1%en0", **mine)
    assert not ssh_util.names_this_machine("10.0.0.6", **mine)
    # A name can't match an address, so it never waits for the lookup.
    assert not ssh_util.names_this_machine("mini", get_hostname=lambda: "laptop.local", get_addrinfo=lambda *_a: pytest.fail("looked up its own name"))


def test_apple_store(tmp_path):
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
