from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.v1.member import delete_selected_member_notifications
from app.api.v1.notifications import delete_selected_notifications
from app.schemas.notifications import NotificationBulkDeleteRequest


class _FakeScalarsResult:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items


class _FakeSession:
    def __init__(self, items):
        self._items = items
        self.committed = False

    def scalars(self, _statement):
        return _FakeScalarsResult(self._items)

    def commit(self):
        self.committed = True


def _make_notification(user_id, gym_id):
    return SimpleNamespace(
        id=uuid4(),
        user_id=user_id,
        gym_id=gym_id,
        is_active=True,
        read_at=None,
        payload={"push_pending": True},
        updated_by=None,
    )


def test_bulk_delete_request_rejects_empty_list():
    with pytest.raises(ValidationError):
        NotificationBulkDeleteRequest(notification_ids=[])


def test_member_delete_selected_soft_deletes_only_matched_notifications():
    user_id = uuid4()
    gym_id = uuid4()
    n1 = _make_notification(user_id, gym_id)
    n2 = _make_notification(user_id, gym_id)
    n3 = _make_notification(user_id, gym_id)

    db = _FakeSession([n1, n2])
    current_user = SimpleNamespace(id=user_id, gym_id=gym_id, role="member")

    res = delete_selected_member_notifications(
        payload={"notification_ids": [str(n1.id), str(n2.id), str(n1.id)]},
        db=db,
        current_user=current_user,
    )

    assert db.committed is True
    assert res["status"] == "deleted"
    assert res["deleted_count"] == 2
    assert set(res["deleted_ids"]) == {str(n1.id), str(n2.id)}
    assert n1.is_active is False
    assert n2.is_active is False
    assert n1.payload["push_pending"] is False
    assert n3.is_active is True


def test_staff_delete_selected_soft_deletes_only_selected_notifications():
    user_id = uuid4()
    gym_id = uuid4()
    n1 = _make_notification(user_id, gym_id)
    n2 = _make_notification(user_id, gym_id)

    db = _FakeSession([n1])
    current_user = SimpleNamespace(id=user_id, gym_id=gym_id, role="gym_owner")

    res = delete_selected_notifications(
        payload=NotificationBulkDeleteRequest(notification_ids=[n1.id]),
        db=db,
        current_user=current_user,
    )

    assert db.committed is True
    assert res.status == "deleted"
    assert res.deleted_count == 1
    assert res.deleted_ids == [n1.id]
    assert n1.is_active is False
    assert n2.is_active is True
