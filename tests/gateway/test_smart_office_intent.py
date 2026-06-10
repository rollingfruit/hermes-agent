"""Tests for Mattermost Smart Office intent detection."""

from gateway.platforms.smart_office_intent import detect_smart_office_intent


def test_summary_requires_conversation_context():
    assert detect_smart_office_intent("总结一下 Python 的 GIL") == ""
    assert detect_smart_office_intent("总结一下这个频道今天的讨论") == "channel_summary"


def test_insights_require_conversation_context():
    assert detect_smart_office_intent("分析这个方案的风险") == ""
    assert detect_smart_office_intent("提取上面这些消息里的风险和决策") == "channel_insights"


def test_explicit_todo_request_still_triggers_action_items():
    assert detect_smart_office_intent("帮我把上面的行动项整理成 TODO") == "action_items"


def test_todo_requires_collaboration_context():
    assert detect_smart_office_intent("帮我记录一个待办：登录页 Bug 需要跟进") == ""
    assert detect_smart_office_intent("把这段会议里的待办整理一下") == "action_items"
