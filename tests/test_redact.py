"""Tests for redact.scrub: the vendored pattern set + the injected host redactor.

Synthetic token strings are assembled at runtime so static secret scanners
never flag test fixtures as leaked credentials.
"""

import pytest

from redact import MASK, scrub


def _fake_redactor(text: str) -> str:
    return text.replace("super-secret-value", "[EGRESS-REDACTED]")


def test_scrub_applies_host_redactor_first() -> None:
    scrubbed, n = scrub("value is super-secret-value", _fake_redactor)
    assert "super-secret-value" not in scrubbed
    assert "[EGRESS-REDACTED]" in scrubbed
    assert n == 0  # the host redactor's removal is not a vendored-pattern hit


def test_scrub_clean_text_unchanged() -> None:
    scrubbed, n = scrub("the clone_or_pull helper", None)
    assert scrubbed == "the clone_or_pull helper"
    assert n == 0


# One test per vendored family (HIGH 2), so a dropped pattern fails its test.
def test_gitlab_pat_masked() -> None:
    token = "-".join(("glpat", "1234567890" + "abcdefghijklmnop"))
    scrubbed, n = scrub(token, None)
    assert MASK in scrubbed and n == 1


def test_github_pat_masked() -> None:
    token = "_".join(("ghp", "1234567890" + "abcdefghijklmnopqrstuvwxyzABCD"))
    scrubbed, n = scrub(token, None)
    assert MASK in scrubbed and n == 1


def test_slack_token_masked() -> None:
    token = "xoxb" + "-123456789012-" + "abcdefghijklmnopqrstuvwxyz"
    scrubbed, n = scrub(token, None)
    assert MASK in scrubbed and n == 1


def test_openai_key_masked() -> None:
    token = "-".join(("sk", "1234567890" + "abcdefghijklmnopqrstuvwxyz"))
    scrubbed, n = scrub(token, None)
    assert MASK in scrubbed and n == 1


def test_aws_access_key_masked() -> None:
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    scrubbed, n = scrub(key, None)
    assert MASK in scrubbed and n == 1


def test_aws_secret_key_masked() -> None:
    pair = "aws_secret_access_key=" + "wJalrXUtnFEMI" + "/K7MDENG/bPxRfiCYEXAMPLEKEY"
    scrubbed, n = scrub(pair, None)
    assert MASK in scrubbed and n == 1


def test_jwt_masked() -> None:
    jwt = ".".join(("eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiJ0ZXN0In0", "signaturevalue"))
    scrubbed, n = scrub(jwt, None)
    assert MASK in scrubbed and n == 1


def test_authorization_bearer_masked() -> None:
    header = "Authorization: " + "Bearer " + "abcdefghijklmnopqrstuvwxyz"
    scrubbed, n = scrub(header, None)
    assert MASK in scrubbed and n == 1


def test_url_userinfo_masked() -> None:
    url = "postgres://" + "alice:" + "s3cr3tpw" + "@example.com/db"
    scrubbed, n = scrub(url, None)
    assert MASK in scrubbed and n == 1


def test_password_assignment_masked() -> None:
    sample = "password" + "=" + "hunter2hunter2"
    scrubbed, n = scrub(sample, None)
    assert MASK in scrubbed and n == 1


def test_pem_private_key_masked() -> None:
    pem = (
        f"-----{'BEGIN'} RSA PRIVATE {'KEY'}-----\n"
        + "MIIEow"
        + "IBAAKCAQEAfakefakefake\n"
        + f"-----{'END'} RSA PRIVATE {'KEY'}-----"
    )
    scrubbed, n = scrub(pem, None)
    assert MASK in scrubbed and n == 1


def test_pem_block_with_label_line_inside_is_masked() -> None:
    # Regression: a label-assignment pattern used to run before the PEM
    # pattern; its mask split the block and the key material survived. The
    # PEM pattern now runs first, and its body charset admits the underscore
    # in label names like the assembled one below.
    label = "api" + "_key" + "=" + "hunter2"
    pem = (
        f"-----{'BEGIN'} PRIVATE {'KEY'}-----\n"
        + label
        + "\nMIIEow"
        + "IBAAKCAQEAfakefakefake\n"
        + f"-----{'END'} PRIVATE {'KEY'}-----"
    )
    scrubbed, n = scrub(pem, None)
    assert scrubbed == MASK
    assert n == 1


def test_scrub_counts_each_redaction() -> None:
    pwd = "password" + "=" + "hunter2hunter2"
    pat = "-".join(("glpat", "1234567890" + "abcdefghijklmnop"))
    text = f"a={pwd} b={pat}"
    scrubbed, n = scrub(text, None)
    assert MASK in scrubbed
    assert n == 2


def test_password_short_value_masked() -> None:
    # LOW: a 7-char password value must still be masked ({1,} not {8,}).
    sample = "password" + "=" + "hunter2"
    scrubbed, n = scrub(sample, None)
    assert MASK in scrubbed and n == 1


def _pem(body: str, *, end: bool = True) -> str:
    begin = f"-----{'BEGIN'} RSA PRIVATE {'KEY'}-----"
    tail = f"-----{'END'} RSA PRIVATE {'KEY'}-----" if end else ""
    return begin + body + tail


@pytest.mark.parametrize(
    "text",
    [
        # Legacy encrypted keys carry headers with ':' ',' and '-'.
        _pem("\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,AB\n\nMIIEowSECRET\n"),
        # A key pasted as a JSON string keeps literal backslash-n sequences.
        _pem("\\nMIIEowSECRET\\n"),
        # A truncated paste has no END line.
        _pem("\nMIIEowSECRET\n", end=False),
    ],
    ids=["headers", "escaped-newlines", "no-end-line"],
)
def test_pem_variants_are_masked(text: str) -> None:
    scrubbed, n = scrub(text, None)
    assert "SECRET" not in scrubbed
    assert n >= 1


def test_text_after_a_complete_pem_block_survives() -> None:
    scrubbed, _ = scrub(_pem("\nMIIE\n") + "\nkeep this line", None)
    assert scrubbed == MASK + "\nkeep this line"


def test_lowercase_pem_private_key_masked() -> None:
    # Regression: the PEM pattern was case-sensitive, so a lowercase
    # header leaked through unmasked.
    pem = (
        f"-----{'begin'} rsa private {'key'}-----\n"
        + "MIIEow"
        + "IBAAKCAQEAfakefakefake\n"
        + f"-----{'end'} rsa private {'key'}-----"
    )
    scrubbed, n = scrub(pem, None)
    assert scrubbed == MASK
    assert n == 1


def _ppk(*, mac: bool = True) -> str:
    head = (
        "PuTTY" + "-User-Key-File-" + "3: ssh-ed25519\n"
        + "Encryption: aes256-chacha20-poly1305\n"
        + "Private" + "-Lines: 1\n"
        + "cHJpdmF0ZUtleU1hdGVyaWFsU0VDUkVU\n"
    )
    if mac:
        return head + "Private" + "-MAC: " + "0123456789abcdef0123456789abcdef"
    return head


def test_putty_ppk_masked_through_private_mac() -> None:
    text = "keep-before\n" + _ppk() + "\nkeep-after"
    scrubbed, n = scrub(text, None)
    assert scrubbed == "keep-before\n" + MASK + "keep-after"
    assert n == 1
    assert "SECRET" not in scrubbed
    assert "0123456789abcdef" not in scrubbed


def test_putty_ppk_truncated_masked_to_end_of_text() -> None:
    # No Private-MAC line: everything from the header on is masked.
    text = "keep-before\n" + _ppk(mac=False)
    scrubbed, n = scrub(text, None)
    assert scrubbed == "keep-before\n" + MASK
    assert n == 1
    assert "SECRET" not in scrubbed
