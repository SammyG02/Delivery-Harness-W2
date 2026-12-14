import time

from harness.core.sign import authenticate, sign, sign_standard, standard_signature, verify, verify_standard

SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"


def test_standard_webhooks_known_vector():
    # test vector from the Standard Webhooks repository (also cross-checked against the official library)
    assert standard_signature(SECRET, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}') == \
        "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_standard_accepts_valid_and_rotation_without_bearer():
    body = b'{"jsonrpc":"2.0"}'
    h = sign_standard(SECRET, "msg_1", body)
    assert verify_standard(SECRET, h, body) == (True, "ok")
    h2 = dict(h, **{"webhook-signature": "v1,AAAA " + h["webhook-signature"]})   # several signatures
    assert verify_standard(SECRET, h2, body)[0]
    assert authenticate(SECRET, h, body) == (True, "ok", "msg_1")                  # no Authorization header


def test_standard_rejects_tamper_stale_wrong_secret_and_missing():
    body = b'{"a":1}'
    now = int(time.time())
    h = sign_standard(SECRET, "msg_1", body, now)
    assert not verify_standard(SECRET, h, b'{"a":2}')[0]
    assert not verify_standard("whsec_" + "QUJD" * 8, h, body)[0]
    assert not verify_standard(SECRET, sign_standard(SECRET, "m", body, now - 301), body)[0]
    assert verify_standard(SECRET, sign_standard(SECRET, "m", body, now - 299), body)[0]
    assert not verify_standard(SECRET, {"webhook-id": "m"}, body)[0]
    assert not authenticate(SECRET, {}, body)[0]
    assert not authenticate("", h, body)[0]


def test_brief_form_still_verified_strictly():
    body = b'{"a":1}'
    ok, _ = verify("s3", "Bearer s3", sign("s3", body), body)
    assert ok
    assert not verify("s3", "Bearer s3", sign("s3", body), b'{"a":2}')[0]
    assert not verify("s3", "Bearer xx", sign("s3", body), body)[0]
    assert not verify("s3", "Bearer s3", sign("s3", body, int(time.time()) - 1000), body)[0]
