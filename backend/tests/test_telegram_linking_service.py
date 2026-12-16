from app.services.telegram_linking import (
    consume_pairing_code,
    issue_pairing_code,
    link_telegram_user,
    resolve_telegram_user,
    linked_telegram_user,
    unlink_user,
    inspect_pairing_code,
    redis_endpoint_fingerprint,
)


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.expiry = {}
        self.unavailable = False

    def set(self, name, value, *, ex, nx=False):
        if nx and name in self.values:
            return False
        self.values[name] = value
        self.expiry[name] = ex
        return True

    def getdel(self, name):
        self.expiry.pop(name, None)
        return self.values.pop(name, None)

    def get(self, name):
        return self.values.get(name)

    def exists(self, name):
        return int(name in self.values)

    def ttl(self, name):
        return self.expiry.get(name, -2)

    def delete(self, *names):
        for name in names:
            self.values.pop(name, None)


def test_pairing_code_is_consumed_once():
    redis = FakeRedis()
    code = issue_pairing_code(redis, 12345)
    assert consume_pairing_code(redis, code) == 12345
    assert consume_pairing_code(redis, code) is None


def test_existing_valid_challenge_can_be_diagnosed_without_consuming():
    redis = FakeRedis()
    code = issue_pairing_code(redis, 12345)
    assert inspect_pairing_code(redis, code) == (True, 300)
    assert consume_pairing_code(redis, code) == 12345


def test_expired_challenge_is_missing():
    redis = FakeRedis()
    code = issue_pairing_code(redis, 12345)
    key = next(iter(redis.values))
    redis.values.pop(key)
    redis.expiry.pop(key)
    assert inspect_pairing_code(redis, code) == (False, -2)
    assert consume_pairing_code(redis, code) is None


def test_previously_consumed_challenge_is_missing():
    redis = FakeRedis()
    code = issue_pairing_code(redis, 12345)
    assert consume_pairing_code(redis, code) == 12345
    assert inspect_pairing_code(redis, code) == (False, -2)


def test_different_redis_store_does_not_contain_challenge():
    backend_redis, bot_redis = FakeRedis(), FakeRedis()
    code = issue_pairing_code(backend_redis, 12345)
    assert inspect_pairing_code(bot_redis, code) == (False, -2)
    assert consume_pairing_code(backend_redis, code) == 12345


def test_redis_unavailable_raises_instead_of_reporting_invalid_code():
    class UnavailableRedis(FakeRedis):
        def getdel(self, name):
            from redis import ConnectionError
            raise ConnectionError("offline")

        def exists(self, name):
            from redis import ConnectionError
            raise ConnectionError("offline")

    redis = UnavailableRedis()
    import pytest
    from redis import ConnectionError
    with pytest.raises(ConnectionError):
        consume_pairing_code(redis, "123456")


def test_redis_fingerprint_hides_credentials_and_includes_database():
    assert redis_endpoint_fingerprint("redis://alice:secret@redis.internal:6380/2") == redis_endpoint_fingerprint("redis://other:password@redis.internal:6380/2")
    assert redis_endpoint_fingerprint("redis://redis.internal:6380/2") != redis_endpoint_fingerprint("redis://redis.internal:6380/3")


def test_diagnostic_probe_uses_exists_and_ttl_without_get_or_getdel():
    class NonConsumingOnly(FakeRedis):
        def get(self, name):
            raise AssertionError("diagnostic must not GET")

        def getdel(self, name):
            raise AssertionError("diagnostic must not GETDEL")

    redis = NonConsumingOnly()
    code = issue_pairing_code(redis, 12345)
    assert inspect_pairing_code(redis, code) == (True, 300)
    assert len(redis.values) == 1




def test_invalid_code_does_not_consume_anything():
    redis = FakeRedis()
    code = issue_pairing_code(redis, 12345)
    assert consume_pairing_code(redis, "bad") is None
    assert consume_pairing_code(redis, code) == 12345


def test_link_can_be_resolved_and_unlinked():
    redis = FakeRedis()
    link_telegram_user(redis, 12345, 77)
    assert resolve_telegram_user(redis, 12345) == 77
    unlink_user(redis, 77)
    assert resolve_telegram_user(redis, 12345) is None


def test_link_replacement_removes_previous_mapping():
    redis = FakeRedis()
    link_telegram_user(redis, 100, 1)
    link_telegram_user(redis, 200, 1)
    assert resolve_telegram_user(redis, 100) is None
    assert resolve_telegram_user(redis, 200) == 1
    assert linked_telegram_user(redis, 1) == 200
