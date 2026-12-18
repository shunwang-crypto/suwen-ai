import uuid

from eduagents_api.routers.chat_sessions import course_ids_from_metadata


def test_course_ids_require_structured_scope_and_valid_uuid():
    java, python = uuid.uuid4(), uuid.uuid4()
    assert course_ids_from_metadata({"title": "Java 讲解"}) == set()
    assert course_ids_from_metadata({"kb_ids": [str(java), str(java), "bad", None, {}],
                                     "kb_id": str(python)}) == {java, python}
    assert course_ids_from_metadata({"kb_ids": "not-a-list", "kb_id": {}}) == set()
