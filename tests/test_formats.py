import json

from context_monitor.formats import BlockParser, BlockType, ContentBlock


def test_parse_user_input():
    parser = BlockParser()
    step = {"type": "USER_INPUT", "content": "Hello"}
    blocks = parser.parse_step(step, 1)
    assert len(blocks) == 1
    assert blocks[0].kind == BlockType.USER
    assert blocks[0].text == "Hello"
    assert blocks[0].step_index == 1


def test_parse_planner_response_with_think_field():
    parser = BlockParser()
    step = {
        "type": "PLANNER_RESPONSE",
        "thinking": "I need to do this.",
        "content": "Doing it now.",
        "tool_calls": [{"name": "toolA", "args": {"a": 1}}],
    }
    blocks = parser.parse_step(step, 2)
    assert len(blocks) == 3
    assert blocks[0].kind == BlockType.THINKING
    assert blocks[0].text == "I need to do this."

    assert blocks[1].kind == BlockType.ASSISTANT
    assert blocks[1].text == "Doing it now."

    assert blocks[2].kind == BlockType.TOOL_USE
    assert blocks[2].name == "toolA"
    assert blocks[2].arguments == {"a": 1}
    assert blocks[2].call_id == "2_0"


def test_parse_planner_response_with_think_tags():
    parser = BlockParser()
    step = {
        "type": "PLANNER_RESPONSE",
        "content": "<think>\nThinking inside tags\n</think>\nActual response",
    }
    blocks = parser.parse_step(step, 3)
    assert len(blocks) == 2
    assert blocks[0].kind == BlockType.THINKING
    assert blocks[0].text == "Thinking inside tags"
    assert blocks[1].kind == BlockType.ASSISTANT
    assert blocks[1].text == "Actual response"


def test_parse_tool_result_implicit_linking():
    parser = BlockParser()

    # First the tool call
    step1 = {
        "type": "PLANNER_RESPONSE",
        "content": "Calling tool",
        "tool_calls": [{"name": "toolB", "args": {}}],
    }
    blocks1 = parser.parse_step(step1, 4)
    assert len(blocks1) == 2

    # Then the result
    step2 = {"type": "GENERIC", "content": "Tool output"}
    blocks2 = parser.parse_step(step2, 5)
    assert len(blocks2) == 1
    assert blocks2[0].kind == BlockType.TOOL_RESULT
    assert blocks2[0].text == "Tool output"
    assert blocks2[0].call_id == "4_0"  # Should pop from pending


def test_parse_system_message():
    parser = BlockParser()
    step = {"type": "SYSTEM_MESSAGE", "content": "System info"}
    blocks = parser.parse_step(step, 6)
    assert len(blocks) == 1
    assert blocks[0].kind == BlockType.SYSTEM
    assert blocks[0].text == "System info"


def test_parse_step_handles_null_and_missing_tool_call_args():
    parser = BlockParser()
    step = {
        "type": "PLANNER_RESPONSE",
        "content": "Checking board",
        "tool_calls": [
            {"name": "read_board"},
            {"name": "read_file", "args": None},
            {"name": "bad_args", "args": ["not", "a", "dict"]},
            {"name": "run_command", "args": {"CommandLine": "ls", "WaitMsBeforeAsync": 5000}},
            "not-a-dict",
        ],
    }
    blocks = parser.parse_step(step, step_index=4)
    tool_blocks = [b for b in blocks if b.kind == BlockType.TOOL_USE]
    assert len(tool_blocks) == 4
    assert tool_blocks[0].arguments == {}
    assert tool_blocks[1].arguments == {}
    assert tool_blocks[2].arguments == {}
    assert tool_blocks[3].arguments == {"CommandLine": "ls", "WaitMsBeforeAsync": 5000}


def test_format_block_storage_content_caps_tool_result_preserves_tool_use():
    from context_monitor.formats import format_block_storage_content

    big_result = ContentBlock(
        kind=BlockType.TOOL_RESULT, text="A" * 20000, step_index=2, call_id="1_0"
    )
    stored_result = format_block_storage_content(big_result, max_chars=8192)
    assert len(stored_result) <= 8300
    assert "<truncated " in stored_result

    small_result = ContentBlock(
        kind=BlockType.TOOL_RESULT, text="short output", step_index=2, call_id="1_1"
    )
    assert format_block_storage_content(small_result, max_chars=8192) == "short output"

    big_args = {"Prompt": "P" * 15000, "Role": "Worker", "TypeName": "research"}
    big_tool_use = ContentBlock(
        kind=BlockType.TOOL_USE,
        text="",
        step_index=1,
        call_id="1_0",
        name="invoke_subagent",
        arguments=big_args,
    )
    stored_tool_use = format_block_storage_content(big_tool_use, max_chars=8192)
    assert "<truncated " not in stored_tool_use
    assert json.loads(stored_tool_use.strip()) == big_args


def test_parse_step_clears_pending_tool_calls_on_interrupted_turn():
    parser = BlockParser()
    parser.parse_step(
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "read_file", "args": {"Path": "/a.py"}}],
        },
        step_index=1,
    )
    parser.parse_step({"type": "USER_INPUT", "content": "stop and check b"}, step_index=2)
    parser.parse_step(
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "read_file", "args": {"Path": "/b.py"}}],
        },
        step_index=3,
    )
    blocks = parser.parse_step({"type": "GENERIC", "content": "contents of b"}, step_index=4)
    assert len(blocks) == 1
    assert blocks[0].kind == BlockType.TOOL_RESULT
    assert blocks[0].call_id == "3_0"


def test_parse_step_preserves_pending_tool_calls_across_system_message():
    parser = BlockParser()
    parser.parse_step(
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "read_file", "args": {"Path": "/a.py"}}],
        },
        step_index=1,
    )
    parser.parse_step({"type": "SYSTEM_MESSAGE", "content": "notice"}, step_index=2)
    blocks = parser.parse_step({"type": "GENERIC", "content": "contents of a"}, step_index=3)
    assert len(blocks) == 1
    assert blocks[0].kind == BlockType.TOOL_RESULT
    assert blocks[0].call_id == "1_0"
