from app.services.telegram_linking import (
    consume_pairing_code,
    issue_pairing_code,
    link_telegram_user,
    resolve_telegram_user,
    linked_telegram_user,
    unlink_user,
)


class FakeRedis:
    def __init__(self):
        self.values = {}

    def set(self, name, value, *, ex, nx=False):
        if nx and name in self.values:
            return False
        self.values[name] = value
        return True

    def getdel(self, name):
        return self.values.pop(name, None)

    def get(self, name):
        return self.values.get(name)

    def delete(self, *names):
        for name in names:
            self.values.pop(name, None)


def test_pairing_code_is_consumed_once():
    redis = FakeRedis()
    code = issue_pairing_code(redis, 12345)
    assert consume_pairing_code(redis, code) == 12345
    assert consume_pairing_code(redis, code) is None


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
