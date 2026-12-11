"""Orchestration unit tests: mentions, responder planning, prompt building."""

from app.hub import (DISCUSSION_ROUNDS, build_prompt, extract_mentions, is_discussion_turn,
                    plan_responders)


def bots(*names):
    return [{"id": f"b{i}", "name": n, "enabled": True} for i, n in enumerate(names)]


def test_mention_extraction_order_and_all():
    members = bots("Muse 01", "Muse 02", "阿明")
    ids, all_used = extract_mentions("@Muse 02 你先說，再換 @Muse 01", members)
    assert ids == ["b1", "b0"] and not all_used

    ids, all_used = extract_mentions("@all 大家好", members)
    assert all_used and ids == []

    ids, all_used = extract_mentions("@所有人 集合", members)
    assert all_used


def test_mention_must_be_a_whole_token():
    members = bots("Ann")
    assert extract_mentions("@Anna 你好", members)[0] == []
    assert extract_mentions("@Ann，你好", members)[0] == ["b0"]
    assert extract_mentions("嗨 @Ann", members)[0] == ["b0"]


def test_mentions_case_insensitive_and_fullwidth():
    members = bots("Echo")
    assert extract_mentions("@echo hi", members)[0] == ["b0"]
    assert extract_mentions("＠Echo hi", members)[0] == ["b0"]


def test_plan_direct_always_single():
    room = {"kind": "direct", "auto_mode": "none", "default_bot_id": ""}
    assert [b["id"] for b in plan_responders(room, bots("A", "B"), "hi")] == ["b0"]


def test_plan_group_modes():
    members = bots("A", "B", "C")
    none = {"kind": "group", "auto_mode": "none", "default_bot_id": ""}
    assert plan_responders(none, members, "hi") == []

    default = {"kind": "group", "auto_mode": "default", "default_bot_id": "b2"}
    assert [b["name"] for b in plan_responders(default, members, "hi")] == ["C"]

    everyone = {"kind": "group", "auto_mode": "all", "default_bot_id": ""}
    assert [b["name"] for b in plan_responders(everyone, members, "hi")] == ["A", "B", "C"]

    # A mention wins over the auto mode.
    assert [b["name"] for b in plan_responders(everyone, members, "@B 你回")] == ["B"]


def test_plan_all_runs_two_rounds_in_member_order():
    members = bots("A", "B", "C")
    room = {"kind": "group", "auto_mode": "none", "default_bot_id": ""}
    plan = plan_responders(room, members, "@all 大家討論一下")
    assert [b["name"] for b in plan] == ["A", "B", "C", "A", "B", "C"]
    assert DISCUSSION_ROUNDS == 2

    two = bots("A", "B")
    assert [b["name"] for b in plan_responders(room, two, "@所有人 開會")] == ["A", "B", "A", "B"]


def test_plan_all_single_member_speaks_once():
    members = bots("Solo")
    room = {"kind": "group", "auto_mode": "none", "default_bot_id": ""}
    assert [b["name"] for b in plan_responders(room, members, "@all 你好")] == ["Solo"]


def test_plan_discuss_mode_runs_two_rounds():
    members = bots("A", "B")
    room = {"kind": "group", "auto_mode": "discuss", "default_bot_id": ""}
    assert [b["name"] for b in plan_responders(room, members, "今天吃什麼")] == ["A", "B", "A", "B"]
    # A direct mention still wins over the room's discussion mode.
    assert [b["name"] for b in plan_responders(room, members, "@B 你先說")] == ["B"]


def test_plan_all_mode_stays_one_round_and_direct_room_never_discusses():
    members = bots("A", "B")
    all_room = {"kind": "group", "auto_mode": "all", "default_bot_id": ""}
    assert [b["name"] for b in plan_responders(all_room, members, "hi")] == ["A", "B"]
    direct = {"kind": "direct", "auto_mode": "discuss", "default_bot_id": ""}
    assert [b["name"] for b in plan_responders(direct, members, "hi")] == ["A"]


def test_is_discussion_turn():
    members = bots("A", "B")
    group = {"kind": "group", "auto_mode": "none"}
    discuss = {"kind": "group", "auto_mode": "discuss"}
    assert is_discussion_turn(group, members, "@all 開始") is True
    assert is_discussion_turn(group, members, "@all @A 開始") is False  # single mention wins
    assert is_discussion_turn(discuss, members, "開始") is True
    assert is_discussion_turn(discuss, members, "@B 你說") is False
    assert is_discussion_turn({"kind": "direct", "auto_mode": "discuss"}, members, "@all") is False
    assert is_discussion_turn(discuss, bots("Solo"), "hi") is False


def test_plan_skips_disabled_members():
    members = bots("A", "B")
    members[0]["enabled"] = False
    room = {"kind": "group", "auto_mode": "all", "default_bot_id": ""}
    assert [b["name"] for b in plan_responders(room, members, "hi")] == ["B"]


def test_build_prompt_labels_every_speaker():
    members = bots("Muse 01", "Muse 02")
    room = {"kind": "group", "name": "討論區"}
    history = [
        {"sender_type": "user", "sender_name": "使用者", "text": "今天吃什麼？"},
        {"sender_type": "bot", "sender_name": "Muse 01", "text": "吃拉麵"},
        {"sender_type": "notice", "sender_name": "", "text": "系統訊息"},
    ]
    system, transcript, structured = build_prompt(
        room=room, members=members, bot=members[1], user_name="使用者", history=history)
    assert "[使用者]: 今天吃什麼？" in transcript
    assert "[Muse 01]: 吃拉麵" in transcript
    assert "系統訊息" not in transcript
    assert "「Muse 02」" in transcript
    assert structured[0] == {"role": "user", "content": "[使用者]: 今天吃什麼？"}
    # Another bot's words are the room speaking to Muse 02, not its own history.
    assert structured[1] == {"role": "user", "content": "[Muse 01]: 吃拉麵"}
    assert "不要假裝是使用者" in system
    assert "不要重複自己上一輪說過的話" in system


def test_build_prompt_only_own_messages_are_assistant():
    members = bots("A", "B")
    room = {"kind": "group", "name": "討論區"}
    history = [
        {"sender_type": "user", "sender_name": "使用者", "bot_id": "", "text": "開始"},
        {"sender_type": "bot", "sender_name": "A", "bot_id": "b0", "text": "A 第一輪"},
        {"sender_type": "bot", "sender_name": "B", "bot_id": "b1", "text": "B 第一輪"},
        {"sender_type": "bot", "sender_name": "A", "bot_id": "b0", "text": "A 第二輪"},
    ]
    _, _, structured = build_prompt(
        room=room, members=members, bot=members[0], user_name="使用者", history=history)
    assert [m["role"] for m in structured] == ["user", "assistant", "user", "assistant"]
    assert structured[2]["content"] == "[B]: B 第一輪"

    # B sees the mirror image.
    _, transcript, structured_b = build_prompt(
        room=room, members=members, bot=members[1], user_name="使用者", history=history)
    assert [m["role"] for m in structured_b] == ["user", "user", "assistant", "user"]
    assert "你剛才已經發言過" in transcript


def test_build_prompt_includes_bot_persona():
    members = [{**b, "system_prompt": "你是財經顧問"} for b in bots("A")]
    room = {"kind": "direct", "name": "A"}
    system, transcript, _ = build_prompt(
        room=room, members=members, bot=members[0], user_name="使用者",
        history=[{"sender_type": "user", "sender_name": "使用者", "text": "hi"}])
    assert "你是財經顧問" in system and "你是財經顧問" in transcript
