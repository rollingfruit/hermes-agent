from gateway.channel_manager import decide_no_mention_route
from gateway.mention_router import (
    MentionRoute,
    detect_no_mention_intent,
    infer_collaboration_roles,
    infer_route_decision,
    parse_all_mentions,
)


AVAILABLE_BOTS = [
    {
        "bot_id": "bot-w",
        "username": "w00938605_assistant",
        "display_name": "W",
        "role_tags": ["product", "pm", "leader"],
        "capabilities": ["需求价值分析", "任务拆解", "最终汇总"],
    },
    {
        "bot_id": "bot-d",
        "username": "d00930468_assistant",
        "display_name": "D",
        "role_tags": ["qa", "test", "测试"],
        "capabilities": ["Bug 复现", "测试点补充"],
    },
    {
        "bot_id": "bot-z",
        "username": "z00578775_assistant",
        "display_name": "Z",
        "role_tags": ["engineer", "研发", "excel"],
        "capabilities": ["技术可行性", "Excel 更新"],
    },
]


def test_infer_leader_finalizer_callback_when_first_agent_must_summarize_last():
    text = (
        "@w00938605_assistant 你作为主 Agent，请把任务拆成 2 个小任务，"
        "分别分配给 @d00930468_assistant 和 @z00578775_assistant，"
        "每人只输出 2 条建议，最后你用 3 句话汇总。"
    )

    mentions = parse_all_mentions(text, AVAILABLE_BOTS)
    roles = infer_collaboration_roles(text, mentions)

    assert roles.leader_bot_id == "bot-w"
    assert roles.finalizer_bot_id == "bot-w"
    assert roles.finalizer_username == "w00938605_assistant"
    assert roles.finalizer_needs_callback is True
    assert roles.reason == "leader_final_summary"
    assert "最终收尾 Agent" in roles.finalizer_instruction


def test_infer_reviewer_does_not_callback_when_reviewer_is_already_last():
    text = (
        "@d00930468_assistant 和 @w00938605_assistant 分别提出方案。"
        "@z00578775_assistant 作为评审，选择更好的方案并说明理由。"
    )

    mentions = parse_all_mentions(text, AVAILABLE_BOTS)
    roles = infer_collaboration_roles(text, mentions)

    assert roles.finalizer_bot_id == "bot-z"
    assert roles.finalizer_needs_callback is False
    assert roles.reason == "explicit_reviewer"


def test_detect_no_mention_requirement_intent():
    intent, confidence, reason = detect_no_mention_intent("帮我记录一个需求：登录失败需要跟进")

    assert intent == "requirement"
    assert confidence >= 0.8
    assert reason == "strong_task_intent"


def test_no_mention_route_decision_selects_primary_bot():
    decision = infer_route_decision(
        message_text="这个 Bug 需要跟进，登录页偶现 500，请安排后续。",
        mentions=[],
        available_bots=AVAILABLE_BOTS,
        channel_policy={},
    )

    assert decision.triggered is True
    assert decision.route == MentionRoute.SINGLE
    assert decision.trigger_kind == "no_mention_intent"
    assert decision.intent == "bug"
    assert decision.primary_bot_id == "bot-d"
    assert decision.targets[0].role == "primary"


def test_no_mention_route_decision_ignores_lightweight_chat():
    decision = infer_route_decision(
        message_text="今天午饭吃什么？",
        mentions=[],
        available_bots=AVAILABLE_BOTS,
        channel_policy={},
    )

    assert decision.triggered is False


def test_no_mention_route_decision_uses_capabilities_for_excel_primary():
    decision = infer_route_decision(
        message_text="帮我更新 Excel 表格，把登录 Bug 的状态同步进去。",
        mentions=[],
        available_bots=AVAILABLE_BOTS,
        channel_policy={},
    )

    assert decision.triggered is True
    assert decision.intent == "excel_update"
    assert decision.primary_bot_id == "bot-z"


def test_no_mention_multi_role_request_plans_collaboration():
    decision = infer_route_decision(
        message_text=(
            "帮我记录一个需求：群聊里需要自动识别 Bug 线索并提醒负责人跟进。"
            "请自然语言理解任务，拆成产品价值、测试复现、研发可行性三个处理步骤，"
            "并分派给合适 Agent，最后给出闭环结论。"
        ),
        mentions=[],
        available_bots=AVAILABLE_BOTS,
        channel_policy={},
    )

    assert decision.triggered is True
    assert decision.route == MentionRoute.COLLABORATIVE
    assert decision.trigger_kind == "no_mention_intent"
    assert decision.primary_bot_id == "bot-w"
    assert decision.finalizer_bot_id == "bot-w"
    assert decision.finalizer_needs_callback is True
    assert decision.visible_mode == "final_only"
    assert [target.assignment_role for target in decision.targets] == [
        "product_analysis",
        "qa_reproduction",
        "engineering_feasibility",
    ]
    assert all(target.assigned_instruction for target in decision.targets)
    assert all("Markdown" in target.assigned_instruction for target in decision.targets)
    assert all("不要输出 JSON" in target.assigned_instruction for target in decision.targets)
    assert decision.targets[0].visibility == "public"
    assert [target.visibility for target in decision.targets[1:]] == ["internal", "internal"]
    assert all("内部协作 artifact" in target.assigned_instruction for target in decision.targets[1:])


def test_channel_manager_filters_candidates_by_roster():
    decision = decide_no_mention_route(
        channel_id="channel-a",
        message_text=(
            "帮我记录一个需求：群聊里需要自动识别 Bug 线索并提醒负责人跟进。"
            "请拆成产品价值、测试复现、研发可行性三个处理步骤，最后给出闭环结论。"
        ),
        available_bots=AVAILABLE_BOTS,
        channel_policy={
            "open_bot_access": True,
            "agentic_auto_trigger_enabled": True,
            "channel_manager": {
                "enabled": True,
                "candidate_scope": "channel_bot_roster",
                "default_visible_mode": "final_only",
            },
            "agent_roster": {
                "mode": "channel_bots",
                "bot_ids": ["bot-w", "bot-d"],
            },
            "collaboration": {
                "enabled": True,
                "default_collaborator_visibility": "internal",
            },
        },
    )

    assert decision.triggered is True
    assert {target.bot_id for target in decision.targets} <= {"bot-w", "bot-d"}
    assert all(target.bot_id != "bot-z" for target in decision.targets)


def test_explicit_multi_mention_can_select_single_primary():
    text = (
        "@d00930468_assistant @w00938605_assistant 你们都能回答这个问题："
        "如何减少重复回复？请只选择一个主处理 Agent 闭环，另一个不要抢答。"
    )

    mentions = parse_all_mentions(text, AVAILABLE_BOTS)
    decision = infer_route_decision(
        message_text=text,
        mentions=mentions,
        available_bots=AVAILABLE_BOTS,
        channel_policy={},
    )

    assert decision.triggered is True
    assert decision.route == MentionRoute.SINGLE
    assert decision.visible_mode == "primary_only"
    assert decision.primary_bot_id == "bot-d"
    assert [target.bot_id for target in decision.targets] == ["bot-d"]
    assert decision.reason == "explicit_primary_only"
