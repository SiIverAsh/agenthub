"""Tests for Antigravity, Codex, Claude Code, and Generic file adapters."""

import json
from pathlib import Path

from agenthub.adapters.antigravity import AntigravityAdapter
from agenthub.adapters.claude_code import ClaudeCodeAdapter
from agenthub.adapters.codex import CodexAdapter
from agenthub.adapters.dsh import DshAdapter
from agenthub.adapters.generic import load_generic_file


def _compress_zstd(data: bytes) -> bytes:
    try:
        from compression import zstd  # type: ignore[import-not-found]

        return zstd.compress(data)
    except ImportError:
        import zstandard  # type: ignore[import-not-found]

        return zstandard.ZstdCompressor().compress(data)


def test_antigravity_adapter_parses_transcript(tmp_path: Path):
    project_dir = tmp_path / "workspace" / "demo_repo"
    (project_dir / ".git").mkdir(parents=True)

    brain_dir = tmp_path / "brain"
    log_dir = brain_dir / "conv-1234-abcd" / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    lines = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-11-26T08:00:00Z",
            "content": "<USER_REQUEST>\nRefactor auth middleware\n</USER_REQUEST>\n<ADDITIONAL_METADATA>...</ADDITIONAL_METADATA>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4",
            "created_at": "2026-11-26T08:01:00Z",
            "content": "Updated the middleware cleanly.",
            "tool_calls": [
                {"name": "edit_file", "args": {"Path": str(project_dir / "src/auth.py")}}
            ],
        },
    ]
    (log_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines), encoding="utf-8"
    )

    adapter = AntigravityAdapter(
        brain_dir=brain_dir,
        projects_config_dir=tmp_path / "no_proj",
        use_live_service=False,
    )
    sessions = adapter.scan()
    assert len(sessions) == 1
    s = sessions[0]
    assert s.agent == "antigravity"
    assert s.source_session_id == "conv-1234-abcd"
    assert s.title == "Refactor auth middleware"
    assert s.cwd == str(project_dir)
    assert "src/auth.py" in s.files
    assert len(s.turns) == 2


def test_antigravity_adapter_decodes_project_uri_and_links_subagent(tmp_path: Path):
    proj_path = tmp_path / "研究生文件" / "paper_draft"
    proj_path.mkdir(parents=True)
    cfg_dir = tmp_path / "projects_cfg"
    cfg_dir.mkdir()
    (cfg_dir / "p1.json").write_text(
        json.dumps(
            {
                "id": "p1",
                "name": "paper_draft",
                "projectResources": {
                    "resources": [
                        {
                            "folderUri": f"file://{tmp_path}/%E7%A0%94%E7%A9%B6%E7%94%9F%E6%96%87%E4%BB%B6/paper_draft"
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    brain_dir = tmp_path / "brain"
    parent_id = "11111111-1111-1111-1111-111111111111"
    child_id = "22222222-2222-2222-2222-222222222222"
    for cid, records in [
        (
            parent_id,
            [
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-26T08:00:00Z",
                    "content": "<USER_REQUEST>\nReview paper draft\n</USER_REQUEST>",
                },
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-26T08:01:00Z",
                    "content": "Spawning subagent.",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": str(proj_path / "main.tex")}},
                        {"name": "invoke_subagent", "args": {"Role": "Reviewer"}},
                    ],
                },
                {
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-11-26T08:01:05Z",
                    "content": f'Created subagent: {{"conversationId": "{child_id}"}}',
                },
            ],
        ),
        (
            child_id,
            [
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-26T08:01:06Z",
                    "content": "<USER_REQUEST>\nCheck Section 3 formulas\n</USER_REQUEST>",
                },
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-26T08:02:00Z",
                    "content": "Formulas verified.",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": str(proj_path / "sec3.tex")}}
                    ],
                },
            ],
        ),
    ]:
        log_dir = brain_dir / cid / ".system_generated" / "logs"
        log_dir.mkdir(parents=True)
        (log_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records), encoding="utf-8"
        )

    adapter = AntigravityAdapter(
        brain_dir=brain_dir, projects_config_dir=cfg_dir, use_live_service=False
    )
    by_id = {s.source_session_id: s for s in adapter.scan()}
    assert by_id[parent_id].cwd == str(proj_path)
    assert by_id[child_id].cwd == str(proj_path)
    assert parent_id in by_id[child_id].parent_refs


def test_codex_adapter_parses_rollout(tmp_path: Path):
    sess_dir = tmp_path / "codex_sessions" / "2026" / "11" / "26"
    sess_dir.mkdir(parents=True)
    rollout = sess_dir / "rollout-001.jsonl"
    records = [
        {
            "timestamp": "2026-11-26T09:00:00Z",
            "type": "session_meta",
            "payload": {
                "id": "codex-sess-99",
                "forked_from_id": "codex-sess-01",
                "cwd": "/tmp/myproj",
                "git": {"branch": "feat/figs", "commit_hash": "789abc123456"},
            },
        },
        {
            "timestamp": "2026-11-26T09:00:05Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n\n<INSTRUCTIONS>ignore me"}],
            },
        },
        {
            "timestamp": "2026-11-26T09:00:10Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Plot the attention map"}],
            },
        },
        {
            "timestamp": "2026-11-26T09:01:00Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Generated figs/attn.pdf"}],
            },
        },
    ]
    rollout.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")

    sessions = CodexAdapter(sessions_dir=tmp_path / "codex_sessions").scan()
    assert len(sessions) == 1
    assert sessions[0].source_session_id == "codex-sess-99"
    assert sessions[0].title == "Plot the attention map"
    assert sessions[0].parent_refs == ["codex-sess-01"]
    assert sessions[0].branch == "feat/figs"
    assert sessions[0].end_commit == "789abc1234"
    assert len(sessions[0].turns) == 2


def test_claude_code_adapter_parses_jsonl(tmp_path: Path):
    proj = tmp_path / "claude_projects" / "proj-a"
    proj.mkdir(parents=True)
    records = [
        {
            "sessionId": "cc-42",
            "cwd": "/data/exp/paper",
            "gitBranch": "exp/ablation",
            "timestamp": "2026-11-25T12:00:00Z",
            "type": "user",
            "message": {"role": "user", "content": "Fix CUDA OOM in DDP"},
        },
        {
            "sessionId": "cc-42",
            "cwd": "/data/exp/paper",
            "gitBranch": "exp/ablation",
            "timestamp": "2026-11-25T12:05:00Z",
            "type": "assistant",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet",
                "content": [
                    {"type": "text", "text": "Detached attention cache."},
                    {"type": "tool_use", "input": {"file_path": "/data/exp/paper/src/decoder.py"}},
                ],
            },
        },
    ]
    (proj / "cc-42.jsonl").write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")

    sessions = ClaudeCodeAdapter(projects_dir=tmp_path / "claude_projects").scan()
    assert len(sessions) == 1
    assert sessions[0].branch == "exp/ablation"
    assert "src/decoder.py" in sessions[0].files
    assert len(sessions[0].turns) == 2


def test_generic_markdown_and_json_importers(tmp_path: Path):
    md = tmp_path / "deepseek.md"
    md.write_text(
        "## User\nSummarize ablation logs\n\n## DeepSeek\nCHAIR_S improved by 6.4%.\n",
        encoding="utf-8",
    )
    md_sessions = load_generic_file(md, agent="deepseek")
    assert len(md_sessions) == 1
    assert len(md_sessions[0].turns) == 2
    assert md_sessions[0].agent == "deepseek"

    js = tmp_path / "export.json"
    js.write_text(
        json.dumps(
            [
                {
                    "id": "ds-conv-1",
                    "title": "LaTeX table",
                    "messages": [
                        {"role": "user", "content": "Format table"},
                        {"role": "assistant", "content": "Done"},
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    js_sessions = load_generic_file(js, agent="deepseek")
    assert len(js_sessions) == 1
    assert js_sessions[0].title == "LaTeX table"


def test_dsh_adapter_parses_v4_zstd_session(tmp_path: Path):
    sdir = tmp_path / "dsh_sessions" / "--Users-alice-blog--" / "session-dsh-001"
    sdir.mkdir(parents=True)
    records = [
        {
            "type": "session",
            "version": 4,
            "id": "dsh-uuid-001",
            "createdAt": "1794966422469",
            "cwd": "/Users/alice/blog",
        },
        {
            "type": "request/context",
            "time": 1794966436000,
            "data": {"model": "deepseek-reasoner", "provider": "deepseek"},
        },
        {
            "type": "user/message",
            "time": 1794966436539,
            "data": {
                "source": {"kind": "agent-instructions"},
                "content": [{"type": "text", "text": "SYSTEM INJECTED AGENTS.MD"}],
            },
        },
        {
            "type": "user/message",
            "time": 1794966436550,
            "data": {
                "source": {"kind": "user"},
                "content": [{"type": "text", "text": "优化博客首页加载速度"}],
            },
        },
        {
            "type": "session/title",
            "time": 1794966438000,
            "data": {"title": "博客首页性能优化"},
        },
        {
            "type": "tool/call",
            "time": 1794966439000,
            "data": {"name": "edit_file", "arguments": {"path": "/Users/alice/blog/src/index.ts"}},
        },
        {
            "type": "assistant/message",
            "time": 1794966440367,
            "data": {
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "text": "internal thought"},
                        {"type": "text", "text": "已开启图片懒加载并压缩首屏脚本。"},
                    ],
                }
            },
        },
    ]
    raw = ("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n").encode("utf-8")
    (sdir / "session.v4.jsonl.zstd").write_bytes(_compress_zstd(raw))

    sessions = DshAdapter(sessions_dir=tmp_path / "dsh_sessions").scan()
    assert len(sessions) == 1
    s = sessions[0]
    assert s.agent == "deepseek"
    assert s.source_session_id == "dsh-uuid-001"
    assert s.title == "博客首页性能优化"
    assert s.cwd == "/Users/alice/blog"
    assert s.files == ["src/index.ts"]
    assert len(s.turns) == 2
    assert s.turns[0].text == "优化博客首页加载速度"
    assert s.turns[1].text == "已开启图片懒加载并压缩首屏脚本。"
    assert s.turns[1].model == "deepseek-reasoner"
    assert s.started_at is not None and s.started_at.endswith("Z")


def test_antigravity_adapter_handles_parallel_tools_and_multiple_subagents(tmp_path: Path):
    brain_dir = tmp_path / "brain"
    parent_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    child1 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    child2 = "cccccccc-cccc-cccc-cccc-cccccccccccc"

    parent_records = [
        {
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-11-26T08:00:00Z",
            "content": "<USER_REQUEST>\nRun parallel subagents\n</USER_REQUEST>",
        },
        {
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-11-26T08:01:00Z",
            "content": "Dispatching two subagents alongside a file read.",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": "/tmp/a.py"}},
                {"name": "invoke_subagent", "args": {"Role": "Worker 1"}},
                {"name": "invoke_subagent", "args": {"Role": "Worker 2"}},
            ],
        },
        # Interleaved non-subagent GENERIC output should NOT clear pending subagent tracking
        {
            "source": "MODEL",
            "type": "GENERIC",
            "created_at": "2026-11-26T08:01:01Z",
            "content": "read_file completed successfully",
        },
        {
            "source": "MODEL",
            "type": "GENERIC",
            "created_at": "2026-11-26T08:01:02Z",
            "content": f'{{"conversationId": "{child1}"}}',
        },
        {
            "source": "MODEL",
            "type": "GENERIC",
            "created_at": "2026-11-26T08:01:03Z",
            "content": f'{{"conversationId": "{child2}"}}',
        },
    ]
    for cid, recs in [
        (parent_id, parent_records),
        (
            child1,
            [
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-26T08:01:04Z",
                    "content": "<USER_REQUEST>\nChild 1 task\n</USER_REQUEST>",
                }
            ],
        ),
        (
            child2,
            [
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-26T08:01:05Z",
                    "content": "<USER_REQUEST>\nChild 2 task\n</USER_REQUEST>",
                }
            ],
        ),
    ]:
        log_dir = brain_dir / cid / ".system_generated" / "logs"
        log_dir.mkdir(parents=True)
        (log_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(r) for r in recs), encoding="utf-8"
        )

    adapter = AntigravityAdapter(
        brain_dir=brain_dir, projects_config_dir=tmp_path / "none", use_live_service=False
    )
    by_id = {s.source_session_id: s for s in adapter.scan()}
    assert parent_id in by_id[child1].parent_refs
    assert parent_id in by_id[child2].parent_refs


def test_dsh_adapter_numeric_version_sorting(tmp_path: Path):
    sdir = tmp_path / "dsh_sessions" / "--proj--" / "session-ver"
    sdir.mkdir(parents=True)
    for ver, title in [(9, "Old v9"), (10, "Latest v10")]:
        recs = [
            {"type": "session", "id": "dsh-ver-1", "createdAt": 1794966422000, "cwd": "/tmp/proj"},
            {"type": "session/title", "time": 1794966423000, "data": {"title": title}},
            {
                "type": "user/message",
                "time": 1794966424000,
                "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": f"msg {ver}"}]},
            },
        ]
        raw = ("\n".join(json.dumps(r) for r in recs) + "\n").encode("utf-8")
        (sdir / f"session.v{ver}.jsonl.zstd").write_bytes(_compress_zstd(raw))

    sessions = DshAdapter(sessions_dir=tmp_path / "dsh_sessions").scan()
    assert len(sessions) == 1
    assert sessions[0].title == "Latest v10"


def test_claude_code_subagent_does_not_collide_with_parent_session(tmp_path: Path):
    proj = tmp_path / "claude_projects" / "proj-a"
    sub = proj / "subagents"
    sub.mkdir(parents=True)

    parent_recs = [
        {
            "sessionId": "cc-parent-1",
            "cwd": "/tmp/p",
            "timestamp": "2026-11-25T12:00:00Z",
            "type": "user",
            "message": {"role": "user", "content": "Parent task"},
        }
    ]
    sub_recs = [
        {
            "sessionId": "cc-parent-1",
            "cwd": "/tmp/p",
            "timestamp": "2026-11-25T12:01:00Z",
            "type": "user",
            "message": {"role": "user", "content": "Subagent task"},
        }
    ]
    (proj / "cc-parent-1.jsonl").write_text("\n".join(json.dumps(r) for r in parent_recs), encoding="utf-8")
    (sub / "agent-abc.jsonl").write_text("\n".join(json.dumps(r) for r in sub_recs), encoding="utf-8")

    sessions = ClaudeCodeAdapter(projects_dir=tmp_path / "claude_projects").scan()
    by_sid = {s.source_session_id: s for s in sessions}
    assert "cc-parent-1" in by_sid
    assert "cc-parent-1:agent-abc" in by_sid
    assert by_sid["cc-parent-1:agent-abc"].parent_refs == ["cc-parent-1"]


def test_generic_inline_markdown_and_mapping_tree_order(tmp_path: Path):
    md = tmp_path / "inline.md"
    md.write_text("**User**: First question\n**Assistant**: First answer\nUser: Follow up\n", encoding="utf-8")
    md_sessions = load_generic_file(md, agent="deepseek")
    assert len(md_sessions) == 1
    assert [(t.role, t.text) for t in md_sessions[0].turns] == [
        ("user", "First question"),
        ("agent", "First answer"),
        ("user", "Follow up"),
    ]

    # Mapping tree with abandoned branch + out-of-order keys; current_node points to final active node
    js = tmp_path / "chatgpt_export.json"
    js.write_text(
        json.dumps(
            {
                "id": "conv-tree",
                "title": "Active branch only",
                "current_node": "n3",
                "mapping": {
                    "n3": {
                        "id": "n3",
                        "parent": "n2",
                        "message": {
                            "author": {"role": "assistant"},
                            "content": {"parts": ["Final answer"]},
                        },
                    },
                    "n_abandoned": {
                        "id": "n_abandoned",
                        "parent": "n1",
                        "message": {
                            "author": {"role": "assistant"},
                            "content": {"parts": ["Abandoned draft"]},
                        },
                    },
                    "n2": {
                        "id": "n2",
                        "parent": "n1",
                        "message": {
                            "author": {"role": "user"},
                            "content": {"parts": ["Second prompt"]},
                        },
                    },
                    "n1": {
                        "id": "n1",
                        "parent": None,
                        "message": {
                            "author": {"role": "user"},
                            "content": {"parts": ["First prompt"]},
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    js_sessions = load_generic_file(js, agent="deepseek")
    assert len(js_sessions) == 1
    assert [t.text for t in js_sessions[0].turns] == ["First prompt", "Second prompt", "Final answer"]
