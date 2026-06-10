import pytest

import gateway.collaboration_dispatcher as dispatcher
from gateway.collaboration_dispatcher import _build_final_summary


def test_build_final_summary_extracts_grouped_risks():
    task = {
        "subtasks": [
            {
                "bot_id": "bot-product",
                "bot_username": "z00578775_assistant",
                "assigned_instruction": "只输出 2 个产品体验风险",
            },
            {
                "bot_id": "bot-tech",
                "bot_username": "z00578775_assistant_2",
                "assigned_instruction": "只输出 2 个技术实现风险",
            },
            {
                "bot_id": "bot-test",
                "bot_username": "z00578775_assistant_3",
                "assigned_instruction": "只输出 2 个测试风险",
            },
        ],
        "artifacts": [
            {
                "bot_id": "bot-product",
                "content": "1. **用户体验碎片化风险** - 多个Agent界面不统一\n2. **信息过载与认知负担风险** - 展示杂乱",
            },
            {
                "bot_id": "bot-tech",
                "content": "1. **系统集成复杂度风险** - 接口困难\n2. **性能瓶颈与扩展性风险** - 并发不足",
            },
            {
                "bot_id": "bot-test",
                "content": "1. **测试场景覆盖不全风险** - 用例不足\n2. **自动化测试维护成本风险** - 维护困难",
            },
        ],
    }

    summary = _build_final_summary(task)

    assert "**多 Agent 协作汇总**" in summary
    assert "**产品体验风险**" in summary
    assert "1. 用户体验碎片化风险" in summary
    assert "2. 信息过载与认知负担风险" in summary
    assert "**技术实现风险**" in summary
    assert "3. 系统集成复杂度风险" in summary
    assert "4. 性能瓶颈与扩展性风险" in summary
    assert "**测试风险**" in summary
    assert "5. 测试场景覆盖不全风险" in summary
    assert "6. 自动化测试维护成本风险" in summary


def test_build_final_summary_ignores_upstream_context_without_risk_suffix():
    task = {
        "subtasks": [
            {
                "bot_id": "bot-product",
                "bot_username": "z00578775_assistant",
                "assigned_instruction": "z00578775_assistant 只输出 2 个产品体验风险；z00578775_assistant_2 只输出 2 个技术实现风险；z00578775_assistant_3只输出2个测试风险",
            },
            {
                "bot_id": "bot-tech",
                "bot_username": "z00578775_assistant_2",
                "assigned_instruction": "z00578775_assistant 只输出 2 个产品体验风险；z00578775_assistant_2 只输出 2 个技术实现风险；z00578775_assistant_3只输出2个测试风险",
            },
            {
                "bot_id": "bot-test",
                "bot_username": "z00578775_assistant_3",
                "assigned_instruction": "z00578775_assistant 只输出 2 个产品体验风险；z00578775_assistant_2 只输出 2 个技术实现风险；z00578775_assistant_3只输出2个测试风险",
            },
        ],
        "artifacts": [
            {
                "bot_id": "bot-product",
                "content": "## 产品体验风险\n1. Agent间协作不透明 - 用户难理解\n2. 任务进度可视化不足 - 难跟踪",
            },
            {
                "bot_id": "bot-tech",
                "content": "从共享任务内存中看到：\n1. Agent间协作不透明 - 已输出\n\n现在输出我的2个技术实现风险：\n1. Agent间通信协议不一致 - 集成复杂\n2. 资源竞争与死锁风险 - 并发异常",
            },
            {
                "bot_id": "bot-test",
                "content": "从共享任务内存中看到：\n1. Agent间协作不透明 - 已输出\n2. Agent间通信协议不一致 - 已输出\n\n现在输出我的2个测试风险：\n1. 分布式状态一致性测试困难 - 难验证\n2. 并发异常场景覆盖率不足 - 难覆盖",
            },
        ],
    }

    summary = _build_final_summary(task)

    assert "**产品体验风险**" in summary
    assert "1. Agent间协作不透明" in summary
    assert "2. 任务进度可视化不足" in summary
    assert "**技术实现风险**" in summary
    assert "3. Agent间通信协议不一致" in summary
    assert "4. 资源竞争与死锁风险" in summary
    assert "**测试风险**" in summary
    assert "5. 分布式状态一致性测试困难" in summary
    assert "6. 并发异常场景覆盖率不足" in summary


def test_build_final_summary_extracts_bold_labeled_items():
    task = {
        "subtasks": [
            {
                "bot_id": "bot-product",
                "bot_username": "z00578775_assistant",
                "assigned_instruction": "z00578775_assistant 只输出 2 个产品体验风险；z00578775_assistant_2 只输出 2 个技术实现风险；z00578775_assistant_3只输出2个测试风险",
            },
            {
                "bot_id": "bot-tech",
                "bot_username": "z00578775_assistant_2",
                "assigned_instruction": "z00578775_assistant 只输出 2 个产品体验风险；z00578775_assistant_2 只输出 2 个技术实现风险；z00578775_assistant_3只输出2个测试风险",
            },
            {
                "bot_id": "bot-test",
                "bot_username": "z00578775_assistant_3",
                "assigned_instruction": "z00578775_assistant 只输出 2 个产品体验风险；z00578775_assistant_2 只输出 2 个技术实现风险；z00578775_assistant_3只输出2个测试风险",
            },
        ],
        "artifacts": [
            {"bot_id": "bot-product", "content": "**产品体验风险1：交互反馈不明确**\n说明\n\n**产品体验风险2：任务编排复杂度高**"},
            {"bot_id": "bot-tech", "content": "**技术实现风险1：Agent 间通信协议不统一**\n说明\n\n**技术实现风险2：资源竞争与死锁风险**"},
            {"bot_id": "bot-test", "content": "前文：\n1. 交互反馈不明确\n\n**测试风险1：Agent状态一致性验证困难**\n说明\n\n**测试风险2：异常恢复场景覆盖不足**"},
        ],
    }

    summary = _build_final_summary(task)

    assert "1. 交互反馈不明确" in summary
    assert "2. 任务编排复杂度高" in summary
    assert "3. Agent间通信协议不统一" in summary
    assert "4. 资源竞争与死锁风险" in summary
    assert "5. Agent状态一致性验证困难" in summary
    assert "6. 异常恢复场景覆盖不足" in summary


def test_build_final_summary_prefers_current_category_section():
    task = {
        "subtasks": [
            {
                "bot_id": "bot-product",
                "bot_username": "z00578775_assistant",
                "assigned_instruction": "z00578775_assistant 只输出 2 个产品体验风险；z00578775_assistant_2 只输出 2 个技术实现风险；z00578775_assistant_3只输出2个测试风险",
            },
            {
                "bot_id": "bot-tech",
                "bot_username": "z00578775_assistant_2",
                "assigned_instruction": "z00578775_assistant 只输出 2 个产品体验风险；z00578775_assistant_2 只输出 2 个技术实现风险；z00578775_assistant_3只输出2个测试风险",
            },
            {
                "bot_id": "bot-test",
                "bot_username": "z00578775_assistant_3",
                "assigned_instruction": "z00578775_assistant 只输出 2 个产品体验风险；z00578775_assistant_2 只输出 2 个技术实现风险；z00578775_assistant_3只输出2个测试风险",
            },
        ],
        "artifacts": [
            {
                "bot_id": "bot-product",
                "content": "**产品体验风险：**\n\n1. **用户认知负担过重** - 多Agent交互复杂\n2. **对话一致性差** - 输出风格不统一",
            },
            {
                "bot_id": "bot-tech",
                "content": "从共享任务记忆中看到：\n1. 用户认知负担过重\n2. 对话一致性差\n\n现在我来输出2个技术实现风险：\n\n**技术实现风险：**\n\n1. **Agent间通信故障** - 消息延迟\n2. **资源竞争死锁** - 并发访问共享资源",
            },
            {
                "bot_id": "bot-test",
                "content": "从共享任务记忆中看到已经输出的风险：\n1. 产品体验风险1：用户认知负担过重\n2. 产品体验风险2：对话一致性差\n3. 技术实现风险1：Agent间通信故障\n4. 技术实现风险2：资源竞争死锁\n\n现在我来输出2个测试风险：\n\n**测试风险：**\n\n1. **端到端测试覆盖不全** - 交互路径复杂\n2. **回归测试成本高昂** - 行为变更连锁反应",
            },
        ],
    }

    summary = _build_final_summary(task)

    assert "1. 用户认知负担过重" in summary
    assert "2. 对话一致性差" in summary
    assert "3. Agent间通信故障" in summary
    assert "4. 资源竞争死锁" in summary
    assert "5. 端到端测试覆盖不全" in summary
    assert "6. 回归测试成本高昂" in summary
    assert "产品体验风险1" not in summary


@pytest.mark.asyncio
async def test_dispatch_subtasks_skips_forced_summary_by_default(monkeypatch):
    published = []
    finalized = []

    async def fake_publish_final_summary(**kwargs):
        published.append(kwargs)

    def fake_finalize_collaboration_task(**kwargs):
        finalized.append(kwargs)

    monkeypatch.setattr(dispatcher, "_publish_final_summary", fake_publish_final_summary)
    monkeypatch.setattr(dispatcher, "finalize_collaboration_task", fake_finalize_collaboration_task)

    await dispatcher.dispatch_subtasks(
        collab_task_id="collab-1",
        post={"id": "post-1", "message": "协作任务"},
        channel_id="channel-1",
        chat_type="channel",
        sender_id="user-1",
        sender_name="User",
        thread_id=None,
        subtasks=[],
        adapters_by_bot_id={},
    )

    assert published == []
    assert finalized == [{"task_id": "collab-1", "final_summary": "", "status": "completed"}]


@pytest.mark.asyncio
async def test_dispatch_subtasks_can_publish_final_summary_when_opted_in(monkeypatch):
    published = []
    finalized = []

    async def fake_publish_final_summary(**kwargs):
        published.append(kwargs)

    def fake_finalize_collaboration_task(**kwargs):
        finalized.append(kwargs)

    monkeypatch.setattr(dispatcher, "_publish_final_summary", fake_publish_final_summary)
    monkeypatch.setattr(dispatcher, "finalize_collaboration_task", fake_finalize_collaboration_task)

    await dispatcher.dispatch_subtasks(
        collab_task_id="collab-1",
        post={"id": "post-1", "message": "协作任务"},
        channel_id="channel-1",
        chat_type="channel",
        sender_id="user-1",
        sender_name="User",
        thread_id="root-1",
        subtasks=[],
        adapters_by_bot_id={},
        publish_final_summary=True,
    )

    assert finalized == []
    assert published == [
        {
            "collab_task_id": "collab-1",
            "channel_id": "channel-1",
            "root_thread_id": "root-1",
            "subtasks": [],
            "adapters_by_bot_id": {},
        }
    ]


@pytest.mark.asyncio
async def test_dispatch_subtasks_runs_explicit_finalizer_after_subtasks(monkeypatch):
    calls = []
    metadata_by_task = {}
    finalized = []

    class FakeAdapter:
        def __init__(self, bot_id):
            self.bot_id = bot_id
            self.sent = []

        def build_source(self, **kwargs):
            from types import SimpleNamespace

            return SimpleNamespace(**kwargs)

        async def handle_message(self, event):
            calls.append((self.bot_id, event.metadata["agent_task_id"], event.text))
            metadata_by_task[event.metadata["agent_task_id"]] = event.metadata

        async def send(self, chat_id, text, metadata=None):
            from types import SimpleNamespace

            self.sent.append((chat_id, text, metadata))
            return SimpleNamespace(success=True, message_id=f"msg-{self.bot_id}", error="")

    async def fake_wait_for_agent_task(task_id, post_id, **kwargs):
        return None

    def fake_finalize_collaboration_task(**kwargs):
        finalized.append(kwargs)

    monkeypatch.setattr(dispatcher, "_wait_for_agent_task", fake_wait_for_agent_task)
    monkeypatch.setattr(dispatcher, "finalize_collaboration_task", fake_finalize_collaboration_task)

    await dispatcher.dispatch_subtasks(
        collab_task_id="collab-1",
        post={"id": "post-1", "message": "协作任务"},
        channel_id="channel-1",
        chat_type="channel",
        sender_id="user-1",
        sender_name="User",
        thread_id=None,
        subtasks=[
            {
                "bot_id": "bot-leader",
                "bot_username": "leader",
                "agent_task_id": "task-leader",
                "assigned_instruction": "先拆分任务",
            },
            {
                "bot_id": "bot-worker",
                "bot_username": "worker",
                "agent_task_id": "task-worker",
                "assigned_instruction": "输出建议",
            },
        ],
        adapters_by_bot_id=(adapters := {
            "bot-leader": FakeAdapter("bot-leader"),
            "bot-worker": FakeAdapter("bot-worker"),
        }),
        finalizer_subtask={
            "bot_id": "bot-leader",
            "bot_username": "leader",
            "agent_task_id": "task-leader:finalizer",
            "assigned_instruction": "基于上游 artifacts 做 3 句话汇总",
        },
    )

    assert calls == [
        ("bot-leader", "task-leader", "先拆分任务"),
        ("bot-worker", "task-worker", "输出建议"),
        ("bot-leader", "task-leader:finalizer", "基于上游 artifacts 做 3 句话汇总"),
    ]
    assert adapters["bot-leader"].sent
    assert "多 Agent 任务拆解" in adapters["bot-leader"].sent[0][1]
    assert "@leader" in adapters["bot-leader"].sent[0][1]
    assert "@worker" in adapters["bot-leader"].sent[0][1]
    assert metadata_by_task["task-leader"]["visibility"] == "public"
    assert metadata_by_task["task-leader"]["suppress_public_response"] is False
    assert metadata_by_task["task-worker"]["visibility"] == "public"
    assert metadata_by_task["task-worker"]["suppress_public_response"] is False
    assert metadata_by_task["task-worker"]["disable_smart_office"] is True
    assert metadata_by_task["task-leader:finalizer"]["visibility"] == "public"
    assert metadata_by_task["task-leader:finalizer"]["suppress_public_response"] is False
    assert metadata_by_task["task-leader:finalizer"]["trigger_kind"] == "collaboration_finalizer"
    assert finalized == [{"task_id": "collab-1", "final_summary": "", "status": "completed"}]


@pytest.mark.asyncio
async def test_wait_for_agent_task_waits_for_collaboration_reply_delivery(monkeypatch):
    states = [
        {"status": "replied", "current_step": "response_ready", "visibility": "public"},
        {"status": "replied", "current_step": "reply delivered", "visibility": "public"},
    ]
    sleeps = []

    def fake_get_collaboration_task(task_id):
        state = states[0] if states else {"status": "replied", "current_step": "reply delivered"}
        return {"subtasks": [{"bot_id": "bot-1", **state}]}

    async def fake_sleep(_seconds):
        sleeps.append(_seconds)
        if states:
            states.pop(0)

    monkeypatch.setattr(dispatcher, "get_collaboration_task", fake_get_collaboration_task)
    monkeypatch.setattr(dispatcher, "list_agent_tasks", lambda post_ids, limit=20: [
        {"task_id": "task-1", "status": "replied"}
    ])
    monkeypatch.setattr(dispatcher.asyncio, "sleep", fake_sleep)

    await dispatcher._wait_for_agent_task(
        "task-1",
        "post-1",
        timeout_seconds=5,
        collab_task_id="collab-1",
        bot_id="bot-1",
    )

    assert sleeps == [1.5]
