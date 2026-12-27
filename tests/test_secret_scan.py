"""Secret scanner on added diff lines: exact lines, masking, few false positives."""

import pytest

from shipyard.agents.pr_review.diff_mapper import map_file
from shipyard.security.secrets import scan_file

KEY = "pvh_live_7Qf3Kz9mX2pL8vN4cR6tY1wE5hJ0aD3s"


def added(path: str, *lines: str):
    return map_file(path, "added", f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join(f"+{x}" for x in lines))


def test_provider_style_key_on_the_right_line_and_masked_in_the_diff():
    result = scan_file(added("app/partner.py", "import httpx", "", f'API_KEY = "{KEY}"', "def call(): ..."))
    (hit,) = result.hits
    assert (hit.path, hit.line, hit.kind, hit.masked) == ("app/partner.py", 3, "api_key", "pvh_live_7Q…3s")
    assert KEY not in result.masked.render() and "pvh_live_7Q…3s" in result.masked.render()
    assert KEY not in repr(hit)  # the raw value never shows up in logs or reprs
    assert result.values == {KEY}


def test_quoted_credential_assignment_is_found_but_code_is_not():
    result = scan_file(added("settings.py",
                             'DB_PASSWORD = "s3cretPassw0rd99"',
                             "token = create_token_v2(user)",
                             "api_key = os.environ['PARTNER_API_KEY']",
                             'SECRET_KEY = "changeme-in-production-1"',
                             'password = "<your-password-here>"',
                             'client_secret: "Zx81kLmN02pQ"'))
    assert [(h.line, h.kind) for h in result.hits] == [(1, "hardcoded_credential"), (6, "hardcoded_credential")]


def test_private_key_block_is_one_finding_and_fully_masked():
    result = scan_file(added("deploy/key.pem", "-----BEGIN RSA PRIVATE KEY-----", "MIIEowIBAAKCAQEA1234abcd",
                             "q9WkZ0lLmN8", "-----END RSA PRIVATE KEY-----", "done = True"))
    assert [(h.line, h.kind) for h in result.hits] == [(1, "private_key")]
    rendered = result.masked.render()
    assert "MIIEowIBAAKCAQEA1234abcd" not in rendered and "q9WkZ0lLmN8" not in rendered
    assert rendered.splitlines()[-1].endswith("done = True")  # numbering and later lines unchanged


def test_deleted_and_context_lines_are_masked_but_not_reported():
    patch = f'@@ -1,2 +1,2 @@\n-API_KEY = "{KEY}"\n+API_KEY = os.environ["KEY"]\n OTHER = "{KEY}"'
    result = scan_file(map_file("app.py", "modified", patch))
    assert result.hits == [] and KEY not in result.masked.render()


def test_bearer_token_literal():
    result = scan_file(added("client.py", 'HEADERS = {"Authorization": "Bearer abc123XYZ987def456GHI"}'))
    assert [h.kind for h in result.hits] == ["bearer_token"]


@pytest.mark.parametrize("code", [
    "cfg = get_prod_configuration()",
    "if is_live_subscription(user):",
    "from helpers import load_test_configuration",
    "def run_secret_rotation_job():",
])
def test_identifiers_that_look_like_provider_prefixes_are_not_keys(code):
    result = scan_file(added("app/config.py", code))
    assert result.hits == [] and code in result.masked.render()


def test_code_mentioning_the_pem_marker_hides_nothing():
    patch = ("@@ -1,3 +1,6 @@\n"
             ' def is_key(text):\n'
             '     return "-----BEGIN PRIVATE KEY-----" in text\n'
             ' \n'
             f'+API_KEY = "{KEY}"\n'
             '+def find(conn, name):\n'
             "+    return conn.execute(f\"SELECT * FROM users WHERE name = '{name}'\")")
    result = scan_file(map_file("app/keys.py", "modified", patch))
    assert [(h.line, h.kind) for h in result.hits] == [(4, "api_key")]
    rendered = result.masked.render()
    assert "SELECT * FROM users WHERE name" in rendered and "def find(conn, name):" in rendered
    assert '"-----BEGIN PRIVATE KEY-----" in text' in rendered


def test_key_block_does_not_continue_into_the_next_hunk():
    patch = ("@@ -1,0 +1,2 @@\n+-----BEGIN PRIVATE KEY-----\n+MIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n"
             "@@ -20,1 +22,2 @@\n PASSWORDLESS = True\n+return_value = compute(1)")
    result = scan_file(map_file("deploy/k.pem", "modified", patch))
    assert [(h.line, h.kind) for h in result.hits] == [(1, "private_key")]
    rendered = result.masked.render()
    assert "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" not in rendered
    assert "return_value = compute(1)" in rendered and "PASSWORDLESS = True" in rendered


def test_key_in_a_python_string_with_a_blank_line_is_fully_masked():
    result = scan_file(added("tests/keys.py", 'KEY = """-----BEGIN RSA PRIVATE KEY-----',
                             "Proc-Type: 4,ENCRYPTED", "", "MIIEowIBAAKCAQEA1234abcdEFGH", "q9Wk0l==",
                             '-----END RSA PRIVATE KEY-----"""', "return KEY"))
    assert [h.line for h in result.hits] == [1]
    rendered = result.masked.render()
    assert "MIIEowIBAAKCAQEA1234abcdEFGH" not in rendered and "q9Wk0l==" not in rendered
    assert rendered.splitlines()[-1].endswith("return KEY")
