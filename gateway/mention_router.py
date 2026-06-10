"""Mention routing helpers for Mattermost multi-Agent collaboration."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable

_MATTERMOST_USERNAME_CHARS = r"A-Za-z0-9_.-"


class MentionRoute(str, Enum):
    IGNORE = "ignore"
    SINGLE = "single"
    COLLABORATIVE = "collaborative"


@dataclass(frozen=True)
class BotMention:
    bot_id: str
    username: str
    display_name: str
    start: int
    end: int
    token: str
    order: int


@dataclass(frozen=True)
class CollaborationRoles:
    leader_bot_id: str = ""
    finalizer_bot_id: str = ""
    finalizer_username: str = ""
    finalizer_instruction: str = ""
    finalizer_needs_callback: bool = False
    reason: str = ""


@dataclass(frozen=True)
class RouteTarget:
    bot_id: str
    username: str
    display_name: str
    role: str = "primary"
    reason: str = ""
    assignment_role: str = ""
    assigned_instruction: str = ""
    visibility: str = "internal"


@dataclass(frozen=True)
class RouteDecision:
    triggered: bool = False
    route: MentionRoute = MentionRoute.IGNORE
    trigger_kind: str = ""
    intent: str = ""
    confidence: float = 0.0
    primary_bot_id: str = ""
    primary_username: str = ""
    targets: tuple[RouteTarget, ...] = ()
    finalizer_bot_id: str = ""
    finalizer_username: str = ""
    finalizer_instruction: str = ""
    finalizer_needs_callback: bool = False
    visible_mode: str = "primary_only"
    reason: str = ""


def _mention_regex(pattern: str) -> re.Pattern[str] | None:
    if not pattern or pattern == "@":
        return None
    return re.compile(
        rf"(?<![{_MATTERMOST_USERNAME_CHARS}]){re.escape(pattern)}(?![{_MATTERMOST_USERNAME_CHARS}])",
        re.IGNORECASE,
    )


def parse_all_mentions(message_text: str, available_bots: Iterable[dict[str, Any]]) -> list[BotMention]:
    """Return all mentioned bots in text order, deduped by bot_id."""
    text = message_text or ""
    matches: list[BotMention] = []
    for bot in available_bots:
        bot_id = str(bot.get("bot_id") or "").strip()
        username = str(bot.get("username") or "").strip().lstrip("@")
        display_name = str(bot.get("display_name") or username or bot_id).strip()
        if not bot_id and not username:
            continue
        patterns = []
        if username:
            patterns.append(f"@{username}")
        if bot_id:
            patterns.append(f"@{bot_id}")
        for pattern in patterns:
            regex = _mention_regex(pattern)
            if not regex:
                continue
            match = regex.search(text)
            if not match:
                continue
            matches.append(
                BotMention(
                    bot_id=bot_id,
                    username=username or bot_id,
                    display_name=display_name,
                    start=match.start(),
                    end=match.end(),
                    token=match.group(0),
                    order=0,
                )
            )
            break

    matches.sort(key=lambda item: (item.start, item.end, item.username))
    seen: set[str] = set()
    deduped: list[BotMention] = []
    for item in matches:
        key = item.bot_id or item.username.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(
            BotMention(
                bot_id=item.bot_id,
                username=item.username,
                display_name=item.display_name,
                start=item.start,
                end=item.end,
                token=item.token,
                order=len(deduped),
            )
        )
    return deduped


def determine_route(mentions: list[BotMention]) -> MentionRoute:
    if not mentions:
        return MentionRoute.IGNORE
    if len(mentions) == 1:
        return MentionRoute.SINGLE
    return MentionRoute.COLLABORATIVE


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _policy_intents(policy: dict[str, Any] | None) -> set[str]:
    default = {"requirement", "bug", "followup", "excel_update"}
    if not isinstance(policy, dict):
        return default
    raw = policy.get("auto_trigger_intents")
    if raw is None:
        return default
    if isinstance(raw, str):
        values = [item.strip() for item in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(item).strip() for item in raw]
    else:
        return default
    selected = {item for item in values if item}
    return selected or default


_NO_MENTION_INTENT_PATTERNS: tuple[tuple[str, float, re.Pattern[str]], ...] = (
    (
        "requirement",
        0.92,
        re.compile(
            r"(帮我|请)?\s*(记录|整理|新增|提(?:交)?|沉淀|保存).{0,12}(需求|feature|request)"
            r"|需求.{0,20}(记录|整理|跟进|评估|拆解|排期)",
            re.IGNORECASE,
        ),
    ),
    (
        "bug",
        0.9,
        re.compile(
            r"(bug|缺陷|故障|异常|报错|500|失败|无法|偶现).{0,40}(跟进|分析|排查|处理|安排|定位|复现)"
            r"|这个\s*bug\s*需要跟进",
            re.IGNORECASE,
        ),
    ),
    (
        "excel_update",
        0.88,
        re.compile(
            r"(excel|xlsx|表格|电子表格|csv).{0,30}(更新|同步|补充|整理|记录|写入)"
            r"|(更新|同步|补充|整理|记录|写入).{0,30}(excel|xlsx|表格|电子表格|csv)",
            re.IGNORECASE,
        ),
    ),
    (
        "followup",
        0.82,
        re.compile(
            r"(提醒负责人|安排后续|状态跟进|继续跟进|帮我跟进|跟进状态|追踪状态)",
            re.IGNORECASE,
        ),
    ),
)


def detect_no_mention_intent(message_text: str, channel_policy: dict[str, Any] | None = None) -> tuple[str, float, str]:
    """Detect high-confidence task intents that may wake an Agent without @mention."""
    text = (message_text or "").strip()
    if not text:
        return "", 0.0, ""
    if isinstance(channel_policy, dict) and not _as_bool(channel_policy.get("agentic_auto_trigger_enabled"), True):
        return "", 0.0, "disabled_by_channel_policy"

    allowed_intents = _policy_intents(channel_policy)
    min_confidence = _as_float(
        (channel_policy or {}).get("auto_trigger_min_confidence") if isinstance(channel_policy, dict) else None,
        0.8,
    )
    for intent, confidence, pattern in _NO_MENTION_INTENT_PATTERNS:
        if intent not in allowed_intents:
            continue
        if not pattern.search(text):
            continue
        if confidence < min_confidence:
            return "", 0.0, "below_min_confidence"
        return intent, confidence, "strong_task_intent"
    return "", 0.0, ""


def _bot_text(bot: dict[str, Any]) -> str:
    values = [
        bot.get("username"),
        bot.get("display_name"),
        bot.get("description"),
        bot.get("capabilities"),
        bot.get("role"),
        bot.get("role_tags"),
        bot.get("domains"),
    ]
    parts: list[str] = []
    for value in values:
        if isinstance(value, (list, tuple, set)):
            parts.extend(str(item) for item in value)
        elif value is not None:
            parts.append(str(value))
    return " ".join(parts).lower()


def _score_bot_for_intent(bot: dict[str, Any], intent: str, order: int, message_text: str = "") -> float:
    text = _bot_text(bot)
    request = (message_text or "").lower()
    score = max(0.0, 1.0 - order * 0.01)
    if re.search(r"(主\s*agent|主处理|leader|owner|负责人|闭环|协调|收口|汇总)", text):
        score += 0.4
    if intent == "requirement":
        if re.search(r"(product|产品|需求|pm|planner)", text):
            score += 3
        if re.search(r"(测试|qa|研发|开发|engineer)", text):
            score -= 0.5
    elif intent == "bug":
        if re.search(r"(qa|test|测试|质量)", text):
            score += 3
        if re.search(r"(engineer|engineering|研发|开发|技术|代码|backend|frontend)", text):
            score += 2.5
        if re.search(r"(复现|测试|用例|验证)", request) and re.search(r"(qa|test|测试|质量)", text):
            score += 1
        if re.search(r"(技术|原因|代码|架构|接口|服务|研发)", request) and re.search(
            r"(engineer|engineering|研发|开发|技术|代码|backend|frontend)",
            text,
        ):
            score += 1
    elif intent == "excel_update":
        if re.search(r"(office|excel|spreadsheet|表格|数据|data)", text):
            score += 3
    elif intent == "followup":
        if re.search(r"(product|产品|项目|pm|owner|协调|管理)", text):
            score += 2
    return score


def _target_from_bot(
    bot: dict[str, Any],
    *,
    role: str,
    reason: str,
    assignment_role: str = "",
    assigned_instruction: str = "",
    visibility: str = "internal",
) -> RouteTarget:
    bot_id = str(bot.get("bot_id") or "").strip()
    username = str(bot.get("username") or "").strip().lstrip("@")
    display_name = str(bot.get("display_name") or username or bot_id).strip()
    return RouteTarget(
        bot_id=bot_id,
        username=username or bot_id,
        display_name=display_name,
        role=role,
        reason=reason,
        assignment_role=assignment_role,
        assigned_instruction=assigned_instruction,
        visibility=visibility,
    )


def choose_primary_bot(
    available_bots: Iterable[dict[str, Any]],
    intent: str,
    message_text: str = "",
) -> RouteTarget | None:
    candidates = [bot for bot in available_bots if isinstance(bot, dict) and (bot.get("bot_id") or bot.get("username"))]
    if not candidates:
        return None
    best_order, best_bot = max(
        enumerate(candidates),
        key=lambda item: (_score_bot_for_intent(item[1], intent, item[0], message_text), -item[0]),
    )
    return _target_from_bot(best_bot, role="primary", reason=f"best_match:{intent}:order_{best_order}")


def _explicit_primary_only_requested(message_text: str) -> bool:
    text = message_text or ""
    return bool(
        re.search(
            r"(只\s*(选择|选|派|触发|保留)?\s*一\s*个.{0,12}(主处理|主\s*Agent|Agent|负责人|bot)"
            r"|一个.{0,12}(主处理|主\s*Agent|Agent|负责人).{0,20}(闭环|回复|处理)"
            r"|避免.{0,16}(重复回复|抢答|消息风暴)"
            r"|不要.{0,12}(抢答|同时回复|重复回复)"
            r"|另一个.{0,12}(不要|无需|别).{0,12}(回复|抢答))",
            text,
            re.IGNORECASE,
        )
    )


_ROLE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "role": "product_analysis",
        "label": "产品/需求价值分析",
        "request_pattern": r"(产品|需求价值|用户价值|影响面|优先级|需求分析|业务价值|pm)",
        "profile_pattern": r"(product|产品|需求|pm|planner|主\s*agent|主处理|leader|协调|汇总|闭环)",
        "instruction": "负责判断用户价值、影响范围、优先级和需求闭环建议。",
    },
    {
        "role": "qa_reproduction",
        "label": "测试复现与验收点",
        "request_pattern": r"(测试|复现|测试点|验收|验证|质量|qa)",
        "profile_pattern": r"(qa|test|测试|质量|复现|用例|验收|验证)",
        "instruction": "负责补充复现路径、测试点、验收标准和质量风险。",
    },
    {
        "role": "engineering_feasibility",
        "label": "研发/技术可行性判断",
        "request_pattern": r"(研发|开发|技术|可行性|技术原因|代码|接口|架构|服务|engineer)",
        "profile_pattern": r"(engineer|engineering|研发|开发|技术|代码|backend|frontend|架构|接口)",
        "instruction": "负责判断技术原因、实现可行性、依赖风险和研发处理建议。",
    },
    {
        "role": "data_update",
        "label": "表格/数据更新",
        "request_pattern": r"(excel|xlsx|表格|电子表格|csv|数据|同步|写入)",
        "profile_pattern": r"(office|excel|spreadsheet|表格|数据|data|csv)",
        "instruction": "负责整理表格字段、更新口径、数据同步步骤和结果记录。",
    },
)


def _auto_collaboration_enabled(channel_policy: dict[str, Any] | None) -> bool:
    if not isinstance(channel_policy, dict):
        return True
    collaboration = channel_policy.get("collaboration")
    if isinstance(collaboration, dict) and "enabled" in collaboration:
        return _as_bool(collaboration.get("enabled"), True)
    return _as_bool(channel_policy.get("auto_collaboration_enabled"), True)


def _auto_collaboration_intents(channel_policy: dict[str, Any] | None) -> set[str]:
    default = {"requirement", "bug", "followup", "excel_update"}
    if not isinstance(channel_policy, dict):
        return default
    raw = channel_policy.get("auto_collaboration_intents")
    if raw is None:
        return default
    if isinstance(raw, str):
        values = [item.strip() for item in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(item).strip() for item in raw]
    else:
        return default
    selected = {item for item in values if item}
    return selected or default


def _requests_multi_agent_plan(message_text: str) -> bool:
    text = message_text or ""
    explicit = re.search(
        r"(分派|派发|分配|拆成|拆解|多\s*Agent|多个\s*Agent|合适\s*Agent|让.{0,12}Agent.{0,12}参与|不要只给文字建议|实际派发)",
        text,
        re.IGNORECASE,
    )
    final = re.search(r"(最后|最终|收尾).{0,30}(汇总|总结|结论|闭环|输出)", text, re.IGNORECASE)
    role_hits = sum(1 for spec in _ROLE_SPECS if re.search(str(spec["request_pattern"]), text, re.IGNORECASE))
    return bool(explicit and role_hits >= 2) or bool(final and role_hits >= 2) or role_hits >= 3


def _requested_role_specs(message_text: str, intent: str) -> list[dict[str, Any]]:
    text = message_text or ""
    specs: list[dict[str, Any]] = []
    for spec in _ROLE_SPECS:
        if re.search(str(spec["request_pattern"]), text, re.IGNORECASE):
            specs.append(spec)
    if specs:
        return specs
    if intent == "bug" and _requests_multi_agent_plan(text):
        return [spec for spec in _ROLE_SPECS if spec["role"] in {"product_analysis", "qa_reproduction", "engineering_feasibility"}]
    if intent == "requirement" and _requests_multi_agent_plan(text):
        return [spec for spec in _ROLE_SPECS if spec["role"] in {"product_analysis", "qa_reproduction", "engineering_feasibility"}]
    if intent == "excel_update" and _requests_multi_agent_plan(text):
        return [spec for spec in _ROLE_SPECS if spec["role"] in {"product_analysis", "data_update"}]
    return specs


def _score_bot_for_role(bot: dict[str, Any], spec: dict[str, Any], order: int) -> float:
    text = _bot_text(bot)
    score = max(0.0, 1.0 - order * 0.01)
    if re.search(str(spec["profile_pattern"]), text, re.IGNORECASE):
        score += 4
    if re.search(r"(主\s*agent|主处理|leader|owner|负责人|闭环|协调|收口|汇总)", text):
        score += 0.3
    return score


def _select_bot_for_role(
    candidates: list[dict[str, Any]],
    spec: dict[str, Any],
    used_bot_ids: set[str],
) -> tuple[int, dict[str, Any]] | None:
    ranked = [
        (idx, bot, _score_bot_for_role(bot, spec, idx))
        for idx, bot in enumerate(candidates)
        if str(bot.get("bot_id") or "").strip() not in used_bot_ids
    ]
    if not ranked:
        return None
    best_idx, best_bot, best_score = max(ranked, key=lambda item: (item[2], -item[0]))
    if best_score < 2.0:
        return None
    return best_idx, best_bot


def _assigned_instruction_for_planned_role(
    *,
    message_text: str,
    target_username: str,
    peer_usernames: list[str],
    spec: dict[str, Any],
    primary_username: str,
    visibility: str = "internal",
) -> str:
    peers = ", ".join(f"@{name}" for name in peer_usernames) or f"@{target_username}"
    output_instruction = (
        "请直接面向 Thread 公开回复，使用简洁 Markdown。"
        if visibility == "public"
        else "请把结果作为内部协作 artifact 输出，供最终收尾 Agent 汇总；不要要求直接面向用户公开。"
    )
    return (
        f"你是本次自然语言多 Agent 编排中的 @{target_username}。\n"
        f"协作成员：{peers}\n"
        f"主处理/最终收尾 Agent：@{primary_username}\n"
        f"全局目标：{message_text.strip() or '请完成本次多 Agent 协作任务。'}\n\n"
        f"你的分工：{spec['label']}。\n"
        f"具体要求：{spec['instruction']}\n"
        f"{output_instruction}"
        "建议包含 1 个小标题和 2-4 条要点；不要输出 JSON、代码块或内部调度字段。"
        "只输出与你分工相关的结论，避免代替其它 Agent 产出。"
        "你的回复会被最终收尾 Agent 引用，请保持清晰、可读、可汇总。"
    )


def _finalizer_instruction_for_plan(
    *,
    message_text: str,
    finalizer_username: str,
    peer_usernames: list[str],
) -> str:
    peers = ", ".join(f"@{name}" for name in peer_usernames if name != finalizer_username)
    return (
        f"你是本次自然语言多 Agent 编排的最终收尾 Agent：@{finalizer_username}。\n"
        f"原始用户目标：{message_text.strip() or '请完成本次多 Agent 协作任务。'}\n"
        f"上游协作成员：{peers or '无'}\n\n"
        "请基于共享任务记忆中的上游 Agent artifacts 做最终回复。"
        "只输出用户需要的闭环结论、关键分工结果和后续建议；"
        "不要重新分派任务，不要暴露内部调度细节。"
    )


def plan_no_mention_collaboration(
    *,
    message_text: str,
    intent: str,
    confidence: float,
    reason: str,
    available_bots: Iterable[dict[str, Any]],
    channel_policy: dict[str, Any] | None = None,
) -> RouteDecision | None:
    """Plan a no-mention collaborative route when the request asks for multi-role work."""
    if not _auto_collaboration_enabled(channel_policy):
        return None
    if intent not in _auto_collaboration_intents(channel_policy):
        return None
    if not _requests_multi_agent_plan(message_text):
        return None

    candidates = [bot for bot in available_bots if isinstance(bot, dict) and (bot.get("bot_id") or bot.get("username"))]
    if len(candidates) < 2:
        return None

    specs = _requested_role_specs(message_text, intent)
    if len(specs) < 2:
        return None

    try:
        collaboration = (channel_policy or {}).get("collaboration")
        configured_max = collaboration.get("max_agents") if isinstance(collaboration, dict) else None
        max_agents = max(2, int(configured_max or (channel_policy or {}).get("auto_collaboration_max_agents") or 4))
    except (TypeError, ValueError):
        max_agents = 4

    role_targets: list[tuple[dict[str, Any], dict[str, Any], int]] = []
    used_bot_ids: set[str] = set()
    for spec in specs:
        selected = _select_bot_for_role(candidates, spec, used_bot_ids)
        if selected is None:
            continue
        idx, bot = selected
        bot_id = str(bot.get("bot_id") or "").strip()
        used_bot_ids.add(bot_id)
        role_targets.append((spec, bot, idx))
        if len(role_targets) >= max_agents:
            break

    if len(role_targets) < 2:
        return None

    primary_tuple = next((item for item in role_targets if item[0]["role"] == "product_analysis"), None)
    if primary_tuple is None:
        primary = choose_primary_bot((item[1] for item in role_targets), intent, message_text)
        primary_tuple = next((item for item in role_targets if primary and str(item[1].get("bot_id") or "") == primary.bot_id), role_targets[0])

    primary_bot = primary_tuple[1]
    primary_bot_id = str(primary_bot.get("bot_id") or "").strip()
    primary_username = str(primary_bot.get("username") or primary_bot_id).strip().lstrip("@")

    ordered = [primary_tuple] + [item for item in role_targets if str(item[1].get("bot_id") or "") != primary_bot_id]
    peer_usernames = [str(item[1].get("username") or item[1].get("bot_id") or "").strip().lstrip("@") for item in ordered]
    collaboration = (channel_policy or {}).get("collaboration")
    collaborator_visibility = (
        str(collaboration.get("default_collaborator_visibility") or "internal")
        if isinstance(collaboration, dict)
        else "internal"
    )
    manager = (channel_policy or {}).get("channel_manager")
    visible_mode = (
        str(manager.get("default_visible_mode") or "final_only")
        if isinstance(manager, dict)
        else "final_only"
    )
    targets: list[RouteTarget] = []
    for spec, bot, idx in ordered:
        bot_id = str(bot.get("bot_id") or "").strip()
        username = str(bot.get("username") or bot_id).strip().lstrip("@")
        route_role = "primary" if bot_id == primary_bot_id else "collaborator"
        visibility = "public" if route_role == "primary" else collaborator_visibility
        targets.append(
            _target_from_bot(
                bot,
                role=route_role,
                reason=f"planned_role:{spec['role']}:order_{idx}",
                assignment_role=str(spec["role"]),
                assigned_instruction=_assigned_instruction_for_planned_role(
                    message_text=message_text,
                    target_username=username,
                    peer_usernames=peer_usernames,
                    spec=spec,
                    primary_username=primary_username,
                    visibility=visibility,
                ),
                visibility=visibility,
            )
        )

    return RouteDecision(
        triggered=True,
        route=MentionRoute.COLLABORATIVE,
        trigger_kind="no_mention_intent",
        intent=intent,
        confidence=confidence,
        primary_bot_id=primary_bot_id,
        primary_username=primary_username,
        targets=tuple(targets),
        finalizer_bot_id=primary_bot_id,
        finalizer_username=primary_username,
        finalizer_instruction=_finalizer_instruction_for_plan(
            message_text=message_text,
            finalizer_username=primary_username,
            peer_usernames=peer_usernames,
        ),
        finalizer_needs_callback=True,
        visible_mode=visible_mode,
        reason=f"{reason}:planned_collaboration",
    )


def infer_route_decision(
    *,
    message_text: str,
    mentions: list[BotMention],
    available_bots: Iterable[dict[str, Any]],
    channel_policy: dict[str, Any] | None = None,
) -> RouteDecision:
    """Build an explicit orchestration decision for mention and no-mention inputs."""
    route = determine_route(mentions)
    if route == MentionRoute.COLLABORATIVE:
        roles = infer_collaboration_roles(message_text, mentions)
        primary_id = roles.leader_bot_id or mentions[0].bot_id
        primary = next((item for item in mentions if item.bot_id == primary_id), mentions[0])
        primary_only = _explicit_primary_only_requested(message_text)
        targets = (
            (RouteTarget(primary.bot_id, primary.username, primary.display_name, "primary", "primary_only_requested"),)
            if primary_only
            else tuple(
                RouteTarget(
                    bot_id=item.bot_id,
                    username=item.username,
                    display_name=item.display_name,
                    role="primary" if item.bot_id == primary.bot_id else "collaborator",
                    reason="explicit_mention",
                )
                for item in mentions
            )
        )
        return RouteDecision(
            triggered=True,
            route=MentionRoute.SINGLE if primary_only else route,
            trigger_kind="explicit_mentions",
            confidence=1.0,
            primary_bot_id=primary.bot_id,
            primary_username=primary.username,
            targets=targets,
            finalizer_bot_id=roles.finalizer_bot_id,
            visible_mode="primary_only" if primary_only else "all_visible",
            reason="explicit_primary_only" if primary_only else roles.reason or "explicit_collaboration",
        )
    if route == MentionRoute.SINGLE:
        mention = mentions[0]
        return RouteDecision(
            triggered=True,
            route=route,
            trigger_kind="explicit_mentions",
            confidence=1.0,
            primary_bot_id=mention.bot_id,
            primary_username=mention.username,
            targets=(RouteTarget(mention.bot_id, mention.username, mention.display_name, "primary", "explicit_mention"),),
            visible_mode="primary_only",
            reason="explicit_single_mention",
        )

    intent, confidence, reason = detect_no_mention_intent(message_text, channel_policy)
    if not intent:
        return RouteDecision(reason=reason)
    planned = plan_no_mention_collaboration(
        message_text=message_text,
        intent=intent,
        confidence=confidence,
        reason=reason,
        available_bots=available_bots,
        channel_policy=channel_policy,
    )
    if planned is not None:
        return planned
    primary = choose_primary_bot(available_bots, intent, message_text)
    if primary is None:
        return RouteDecision(intent=intent, confidence=confidence, reason="no_available_bot")
    return RouteDecision(
        triggered=True,
        route=MentionRoute.SINGLE,
        trigger_kind="no_mention_intent",
        intent=intent,
        confidence=confidence,
        primary_bot_id=primary.bot_id,
        primary_username=primary.username,
        targets=(primary,),
        visible_mode="primary_only",
        reason=reason,
    )


def strip_bot_mentions(message_text: str, mentions: Iterable[BotMention]) -> str:
    """Remove explicit bot mentions while preserving the rest of the request."""
    cleaned = message_text or ""
    for mention in mentions:
        regex = _mention_regex(mention.token)
        if regex:
            cleaned = regex.sub("", cleaned)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def assigned_instruction_for(
    *,
    message_text: str,
    mention: BotMention,
    mentions: list[BotMention],
) -> str:
    """Build a deterministic per-Agent assignment for collaborative routing."""
    cleaned_goal = strip_bot_mentions(message_text, mentions)
    if not cleaned_goal:
        cleaned_goal = "请根据你的职责完成本次多 Agent 协作任务。"
    peer_names = ", ".join(f"@{item.username}" for item in mentions)
    return (
        f"你是本次多 Agent 协作中的 @{mention.username}。\n"
        f"协作成员：{peer_names}\n"
        f"全局目标：{cleaned_goal}\n\n"
        "只完成与你相关的部分；不要代替其它 Agent 输出它们的交付物。"
        "如果你的结果会被后续 Agent 使用，请给出清晰、可引用的结构化内容。"
    )


_LEADER_RE = re.compile(r"(主\s*Agent|主控|leader|协调者|主持)", re.IGNORECASE)
_FINALIZER_RE = re.compile(r"(最后|最终|收尾|汇总|总结|评审|评估|选择|裁决|final|summary|summarize|judge)", re.IGNORECASE)


def _window(text: str, start: int, end: int, *, before: int = 24, after: int = 80) -> str:
    return text[max(0, start - before):min(len(text), end + after)]


def infer_collaboration_roles(message_text: str, mentions: list[BotMention]) -> CollaborationRoles:
    """Infer leader/finalizer roles from the user's collaborative instruction.

    This stays heuristic by design: it only enables an extra finalizer callback
    when the request explicitly asks an earlier Agent to finish after peers
    contribute. If the finalizer is already the last mentioned Agent, normal
    serial dispatch is sufficient and no callback is scheduled.
    """
    if not mentions:
        return CollaborationRoles()
    text = message_text or ""
    leader = mentions[0]
    finalizer: BotMention | None = None
    reason = ""
    next_starts = {
        mention.bot_id: mentions[idx + 1].start if idx + 1 < len(mentions) else len(text)
        for idx, mention in enumerate(mentions)
    }

    for mention in mentions:
        nearby = _window(text, mention.start, mention.end)
        if _LEADER_RE.search(nearby):
            leader = mention
            break

    for mention in mentions:
        nearby = text[mention.start:next_starts.get(mention.bot_id, len(text))]
        if re.search(r"(最后|最终|收尾).{0,40}@?" + re.escape(mention.username) + r".{0,40}(汇总|总结|输出|回复)", nearby):
            finalizer = mention
            reason = "explicit_final_summary"
            break
        if re.search(r"(作为|担任).{0,12}(评审|评委|裁判|judge)", nearby, re.IGNORECASE):
            finalizer = mention
            reason = "explicit_reviewer"
            break

    if finalizer is None and re.search(r"(最后|最终|收尾).{0,40}(你|主\s*Agent|主控|leader).{0,40}(汇总|总结|输出|回复)", text, re.IGNORECASE):
        finalizer = leader
        reason = "leader_final_summary"
    if finalizer is None and re.search(r"(最后|最终|收尾).{0,40}(汇总|总结|输出|回复)", text):
        finalizer = mentions[-1]
        reason = "last_mention_final_summary"

    if finalizer is None:
        return CollaborationRoles(leader_bot_id=leader.bot_id)

    cleaned_goal = strip_bot_mentions(text, mentions) or "请完成本次多 Agent 协作任务。"
    peer_names = ", ".join(f"@{item.username}" for item in mentions if item.bot_id != finalizer.bot_id)
    instruction = (
        f"你是本次多 Agent 协作的最终收尾 Agent：@{finalizer.username}。\n"
        f"原始用户目标：{cleaned_goal}\n"
        f"上游协作成员：{peer_names or '无'}\n\n"
        "请基于共享任务记忆中的上游 Agent artifacts 做最终回复。"
        "只输出用户要求的最终汇总、评审或结论；不要重复展示完整推理过程，"
        "不要重新分配任务，也不要要求其他 Agent 继续补充，除非上游结果确实缺失。"
    )
    needs_callback = finalizer.order < max(item.order for item in mentions)
    return CollaborationRoles(
        leader_bot_id=leader.bot_id,
        finalizer_bot_id=finalizer.bot_id,
        finalizer_username=finalizer.username,
        finalizer_instruction=instruction,
        finalizer_needs_callback=needs_callback,
        reason=reason,
    )
