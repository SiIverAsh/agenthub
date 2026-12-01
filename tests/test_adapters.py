"""Tests for Antigravity, Codex, Claude Code, and Generic file adapters."""

import json
from pathlib import Path

from agenthub.adapters.antigravity import AntigravityAdapter
from agenthub.adapters.claude_code import ClaudeCodeAdapter
from agenthub.adapters.codex import CodexAdapter
from agenthub.adapters.copilot import CopilotAdapter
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


def test_copilot_adapter_parses_session_state_store_db_and_vscode_deltas(tmp_path: Path):
    import sqlite3

    cop_dir = tmp_path / ".copilot"
    repo_dir = tmp_path / "code" / "candidates_match"
    repo_dir.mkdir(parents=True)

    # 1. Seed ~/.copilot/data.db with parent link + checkpoint commits + repo metadata
    cop_dir.mkdir(parents=True)
    conn_data = sqlite3.connect(str(cop_dir / "data.db"))
    conn_data.executescript(
        """
        CREATE TABLE projects (id TEXT PRIMARY KEY, main_repo_path TEXT, github_owner TEXT, github_repo TEXT);
        CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, forked_from_session_id TEXT, is_running INTEGER);
        CREATE TABLE workspaces (
            id TEXT PRIMARY KEY, session_id TEXT, project_id TEXT,
            branch TEXT, name TEXT, source_path TEXT, creator_session_id TEXT
        );
        CREATE TABLE session_checkpoints (session_id TEXT, commit_sha TEXT, created_at TEXT);
        """
    )
    conn_data.execute(
        "INSERT INTO projects VALUES ('p1', ?, 'SiIverAsh', 'candidates_match')",
        (str(repo_dir),),
    )
    conn_data.execute(
        "INSERT INTO sessions VALUES ('cp-sess-1', '优化候选人匹配排序', 'cp-parent-0', 0)"
    )
    conn_data.execute(
        "INSERT INTO workspaces VALUES ('w1', 'cp-sess-1', 'p1', 'feat/rank-v2', 'New session', NULL, NULL)"
    )
    conn_data.execute(
        "INSERT INTO session_checkpoints VALUES ('cp-sess-1', '1111111111aaaa', '2026-11-28T01:00:00Z')"
    )
    conn_data.execute(
        "INSERT INTO session_checkpoints VALUES ('cp-sess-1', '2222222222bbbb', '2026-11-28T01:10:00Z')"
    )
    conn_data.commit()
    conn_data.close()

    # 2. Seed ~/.copilot/session-state/cp-sess-1/ (with Windows \\?\ prefix in workspace.yaml)
    s1_dir = cop_dir / "session-state" / "cp-sess-1"
    s1_dir.mkdir(parents=True)
    (s1_dir / "workspace.yaml").write_text(
        f"id: cp-sess-1\ncwd: \\\\?\\{repo_dir}\nrepository: SiIverAsh/candidates_match\n"
        "host_type: github\nname: New session\ncreated_at: 2026-11-28T01:00:00Z\n",
        encoding="utf-8",
    )
    events = [
        {
            "type": "session.start",
            "timestamp": "2026-11-28T01:00:00Z",
            "data": {"sessionId": "cp-sess-1", "selectedModel": "gemini-4-carbon"},
        },
        {
            "type": "user.message",
            "timestamp": "2026-11-28T01:01:00Z",
            "data": {"content": "按经历时间重叠优先排序并修复置信度倒挂"},
        },
        {
            "type": "tool.execution_start",
            "timestamp": "2026-11-28T01:02:00Z",
            "data": {
                "toolName": "edit",
                "arguments": {"path": str(repo_dir / "src" / "matcher.ts")},
            },
        },
        {
            "type": "assistant.message",
            "timestamp": "2026-11-28T01:03:00Z",
            "data": {"model": "gemini-4-carbon", "content": "已完成方案二排序与测试。"},
        },
    ]
    (s1_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8",
    )

    # 3. Seed ~/.copilot/session-store.db fallback session (not in session-state)
    conn_store = sqlite3.connect(str(cop_dir / "session-store.db"))
    conn_store.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, cwd TEXT, repository TEXT, host_type TEXT,
            branch TEXT, summary TEXT, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE turns (
            id INTEGER PRIMARY KEY, session_id TEXT, turn_index INTEGER,
            user_message TEXT, assistant_response TEXT, timestamp TEXT
        );
        CREATE TABLE session_files (
            id INTEGER PRIMARY KEY, session_id TEXT, file_path TEXT
        );
        """
    )
    conn_store.execute(
        "INSERT INTO sessions VALUES ('cp-store-only', ?, 'SiIverAsh/candidates_match', 'github', 'main', '历史归档会话', '2026-11-20T08:00:00Z', '2026-11-20T08:05:00Z')",
        (str(repo_dir),),
    )
    conn_store.execute(
        "INSERT INTO turns VALUES (1, 'cp-store-only', 0, '检查导入去重逻辑', '重复记录已归入 duplicates。', '2026-11-20T08:01:00Z')"
    )
    conn_store.execute(
        "INSERT INTO session_files VALUES (1, 'cp-store-only', ?)",
        (str(repo_dir / "src" / "importer.ts"),),
    )
    conn_store.commit()
    conn_store.close()

    # 4. Seed VS Code workspaceStorage/*/chatSessions/*.jsonl delta log
    vs_root = tmp_path / "vscode_ws"
    ws_hash = vs_root / "hash123" / "chatSessions"
    ws_hash.mkdir(parents=True)
    (ws_hash.parent / "workspace.json").write_text(
        json.dumps({"folder": repo_dir.as_uri()}),
        encoding="utf-8",
    )
    delta_lines = [
        {
            "kind": 0,
            "v": {
                "version": 3,
                "sessionId": "vs-chat-1",
                "creationDate": 1795000000000,
                "requests": [],
            },
        },
        {"kind": 1, "k": ["customTitle"], "v": "排查配置未生效"},
        {
            "kind": 2,
            "k": ["requests"],
            "v": [
                {
                    "requestId": "r1",
                    "timestamp": 1795000001000,
                    "responseTimestamp": 1795000005000,
                    "modelId": "copilot/claude-sonnet-4",
                    "message": {"text": "看一下 settings 为什么没有生效"},
                    "response": [],
                }
            ],
        },
        {
            "kind": 2,
            "k": ["requests", 0, "response"],
            "v": [
                {"kind": "thinking", "value": "internal"},
                {"value": "已定位环境变量覆盖顺序问题。"},
            ],
        },
    ]
    (ws_hash / "vs-chat-1.jsonl").write_text(
        "\n".join(json.dumps(d, ensure_ascii=False) for d in delta_lines) + "\n",
        encoding="utf-8",
    )

    adapter = CopilotAdapter(copilot_dir=cop_dir, vscode_storage_dirs=[vs_root])
    scanned = adapter.scan(project_filter=repo_dir)
    by_id = {s.source_session_id: s for s in scanned}
    assert set(by_id.keys()) == {"cp-sess-1", "cp-store-only", "vs-chat-1"}

    s1 = by_id["cp-sess-1"]
    assert s1.agent == "copilot"
    assert s1.title == "优化候选人匹配排序"
    assert s1.cwd == str(repo_dir)
    assert s1.branch == "feat/rank-v2"
    assert s1.remote_hint == "https://github.com/SiIverAsh/candidates_match"
    assert s1.parent_refs == ["cp-parent-0"]
    assert s1.start_commit == "1111111111"
    assert s1.end_commit == "2222222222"
    assert s1.files == ["src/matcher.ts"]
    assert len(s1.turns) == 2

    s2 = by_id["cp-store-only"]
    assert s2.title == "历史归档会话"
    assert s2.files == ["src/importer.ts"]

    s3 = by_id["vs-chat-1"]
    assert s3.title == "排查配置未生效"
    assert s3.turns[0].text == "看一下 settings 为什么没有生效"
    assert s3.turns[1].text == "已定位环境变量覆盖顺序问题。"
    assert s3.turns[1].model == "copilot/claude-sonnet-4"

    single = adapter.scan_single("cp-sess-1")
    assert single is not None and single.title == "优化候选人匹配排序"


def test_infer_effective_cwd_corrects_cross_project_session(tmp_path: Path):
    from agenthub.adapters.base import infer_effective_cwd

    home = tmp_path / "home"
    wrong_cwd = home / "Documents" / "code" / "workspace" / "sample_prd_app"
    paper_dir = home / "Documents" / "research" / "paper_draft"
    (paper_dir / "sections").mkdir(parents=True)
    wrong_cwd.mkdir(parents=True)

    # Case 1: launched in sample_prd_app, touched only global dsh_home / .vscode + paper_draft
    files_external = [
        str(home / "Documents" / "dsh_home" / "PROFILE.md"),
        str(home / "Documents" / "dsh_home" / "MEMORY.md"),
        str(home / ".vscode" / "extensions" / "latex-workshop" / "recipe.js"),
        str(paper_dir / "main.tex"),
        str(paper_dir / "sections" / "00_abstract.tex"),
        str(paper_dir / "latexmkrc"),
        str(paper_dir / ".vscode" / "settings.json"),
    ]
    assert infer_effective_cwd(str(wrong_cwd), files_external, home_dir=home) == str(paper_dir)

    # Case 2: relative files in cwd -> must keep original cwd
    files_in_cwd = [
        str(home / "Documents" / "dsh_home" / "PROFILE.md"),
        "docs/current_complete.md",
        "web/package.json",
    ]
    assert infer_effective_cwd(str(wrong_cwd), files_in_cwd, home_dir=home) == str(wrong_cwd)

    # Case 3: external file inside a Git repo -> resolves to repo root even with 1 file
    repo = home / "Documents" / "code" / "my_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "src" / "pkg").mkdir(parents=True)
    assert (
        infer_effective_cwd(str(wrong_cwd), [str(repo / "src" / "pkg" / "mod.py")], home_dir=home)
        == str(repo)
    )

    # Case 4: launched from $HOME or dsh_home with 1 external file -> resolves to that project
    dsh_home = home / "Documents" / "dsh_home"
    dsh_home.mkdir(parents=True)
    assert infer_effective_cwd(str(dsh_home), [str(paper_dir / "main.tex")], home_dir=home) == str(paper_dir)
