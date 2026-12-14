import time
from harness.core.sign import sign, verify


def test_valid_signature():
    body = b'{"a":1}'
    ok, _ = verify("s3", "Bearer s3", sign("s3", body), body)
    assert ok


def test_rejects_tampered_body_wrong_secret_and_stale():
    body = b'{"a":1}'
    assert not verify("s3", "Bearer s3", sign("s3", body), b'{"a":2}')[0]
    assert not verify("s3", "Bearer xx", sign("s3", body), body)[0]
    assert not verify("s3", "Bearer s3", sign("other", body), body)[0]
    assert not verify("s3", "Bearer s3", sign("s3", body, int(time.time()) - 1000), body)[0]
    assert not verify("", "Bearer ", sign("", body), body)[0]
