"""Static metadata tests for the User username column."""

from sqlalchemy import String

from app.models.user import User


def test_hr_user_has_exactly_the_approved_columns() -> None:
    assert set(User.__table__.columns.keys()) == {
        "id",
        "username",
        "password_hash",
        "first_name",
        "last_name",
        "position",
        "display_name",
        "role",
        "profile_image_reference",
        "is_system_account",
        "telegram_access_key_hash",
    }

    assert User.__table__.c.telegram_access_key_hash.nullable is True


def test_username_is_required_and_database_unique() -> None:
    username = User.__table__.c.username

    assert isinstance(username.type, String)
    assert username.type.length == 100
    assert username.nullable is False
    assert username.unique is True
    assert any(
        len(constraint.columns) == 1
        and "username" in constraint.columns
        for constraint in User.__table__.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    )


def test_username_relationships_are_unchanged() -> None:
    relationship_names = {
        relationship.key
        for relationship in User.__mapper__.relationships
    }
    assert relationship_names == {"hr_decided_attempts", "sessions"}
