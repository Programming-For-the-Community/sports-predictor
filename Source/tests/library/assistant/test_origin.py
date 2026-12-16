"""library.assistant.origin: the CloudFront origin header check."""
import hashlib

from library.assistant import origin

SECRET = "s3cr3t-from-cloudfront"
SECRET_HASH = hashlib.sha256(SECRET.encode()).hexdigest()
OTHER_HASH = hashlib.sha256(b"previous-secret").hexdigest()


def test_accepted_hashes_reads_a_comma_separated_list():
    env = {"ASSISTANT_ORIGIN_SECRET_SHA256": f" {SECRET_HASH.upper()} ,{OTHER_HASH},, "}
    assert origin.accepted_hashes(env) == (SECRET_HASH, OTHER_HASH)


def test_accepted_hashes_is_empty_when_unset():
    assert origin.accepted_hashes({}) == ()


def test_required_only_for_true():
    assert origin.required({"ASSISTANT_REQUIRE_ORIGIN": "true"})
    assert origin.required({"ASSISTANT_REQUIRE_ORIGIN": " TRUE "})
    assert not origin.required({"ASSISTANT_REQUIRE_ORIGIN": "false"})
    assert not origin.required({"ASSISTANT_REQUIRE_ORIGIN": "1"})
    assert not origin.required({})


def test_the_matching_header_is_verified_whatever_its_case():
    hashes = (SECRET_HASH,)
    assert origin.verified({origin.ORIGIN_HEADER: SECRET}, hashes)
    assert origin.verified({origin.ORIGIN_HEADER.lower(): SECRET}, hashes)


def test_either_hash_verifies_during_a_rotation():
    assert origin.verified({origin.ORIGIN_HEADER: SECRET}, (OTHER_HASH, SECRET_HASH))


def test_a_wrong_missing_or_empty_header_is_not_verified():
    hashes = (SECRET_HASH,)
    assert not origin.verified({origin.ORIGIN_HEADER: "guess"}, hashes)
    assert not origin.verified({origin.ORIGIN_HEADER: ""}, hashes)
    assert not origin.verified({"Authorization": "Bearer x"}, hashes)
    assert not origin.verified(None, hashes)


def test_nothing_is_verified_without_configured_hashes():
    assert not origin.verified({origin.ORIGIN_HEADER: SECRET}, ())


def test_the_hash_itself_is_not_accepted_as_the_secret():
    assert not origin.verified({origin.ORIGIN_HEADER: SECRET_HASH}, (SECRET_HASH,))
