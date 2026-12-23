"""End-to-end tests for SQLite WAL/FTS5 store and FastAPI endpoints."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tarfile

from fastapi.testclient import TestClient

from agenthub.server.app import create_app


def test_api_auth_demo_graph_search_checkout_and_merge(tmp_path: Path):
    token = "aghub_test_secret_token_1234567890"
    app = create_app(data_dir=tmp_path / "hub_data", auth_token=token)
    client = TestClient(app)

    # Health & Web UI are accessible without token
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["auth_required"] is True

    ui = client.get("/")
    assert ui.status_code == 200
    assert "AgentHub" in ui.text
    assert "--agent-codex: #ffffff;" in ui.text
    assert "--agent-antigravity: #a371f7;" in ui.text
    assert "--agent-claude: #f0883e;" in ui.text
    assert "--agent-deepseek: #58a6ff;" in ui.text
    assert "--agent-grok: #7d8590;" in ui.text
    assert "'grok':" in ui.text

    # Verify Web UI does not expose removed checkout/handoff controls
    assert "btn-checkout" not in ui.text
    assert "btn-copy-handoff" not in ui.text

    # Protected routes reject unauthenticated calls
    assert client.get("/api/projects").status_code == 401

    headers = {"Authorization": f"Bearer {token}"}

    # Seed demo paper_draft tree
    seed = client.post("/api/demo/seed", headers=headers)
    assert seed.status_code == 200
    graph = seed.json()
    assert graph["project"]["name"] == "paper_draft"
    assert len(graph["nodes"]) == 5
    assert any(h["host_id"] == "MacBook" and not h["online"] for h in graph["hosts"])
    assert any(h["host_id"] == "Lab-4090" and h["online"] for h in graph["hosts"])

    # Checkout endpoint has been removed; node detail still exposes ancestry and dirty patch
    assert client.get("/api/nodes/demo_s3/checkout", headers=headers).status_code == 404
    det_s3 = client.get("/api/nodes/demo_s3", headers=headers)
    assert det_s3.status_code == 200
    s3_data = det_s3.json()
    chain = [n["short_label"] for n in s3_data["ancestry"]]
    assert chain == ["S1", "S2", "S3"]
    assert s3_data["has_dirty_patch"] is True
    assert "tables/ablation_main.tex" in (s3_data["dirty_patch"] or "")

    # Verify FTS5 full-text search hits offline MacBook and Lab-4090 nodes
    search = client.get("/api/search?q=CUDA", headers=headers)
    assert search.status_code == 200
    hits = search.json()
    assert len(hits) >= 1
    assert any(h["short_label"] == "S2" for h in hits)

    # Verify idempotent push (create -> skip -> update) + git edge inference with GitHub project_id
    push_payload = {
        "sessions": [
            {
                "project_id": "github:example/custom_proj",
                "project_name": "example/custom_proj",
                "host_id": "MacBook",
                "agent": "antigravity",
                "source_session_id": "sess-1",
                "branch": "main",
                "start_commit": "111aaaa",
                "end_commit": "222bbbb",
                "title": "Bootstrap architecture",
                "handoff_summary": "Created FastAPI backend",
                "started_at": "2026-11-26T10:00:00Z",
                "ended_at": "2026-11-26T10:15:00Z",
                "transcript": [{"role": "user", "text": "Build backend"}],
            },
            {
                "project_id": "github:example/custom_proj",
                "project_name": "example/custom_proj",
                "host_id": "Lab-4090",
                "agent": "codex",
                "source_session_id": "sess-2",
                "branch": "feat/gpu",
                "start_commit": "222bbbb",
                "end_commit": "333cccc",
                "title": "Add GPU benchmark",
                "handoff_summary": "Benchmarked batch inference",
                "started_at": "2026-11-26T11:00:00Z",
                "ended_at": "2026-11-26T11:20:00Z",
                "transcript": [{"role": "user", "text": "Benchmark GPU"}],
            },
        ],
        "infer_git_edges": True,
    }
    r1 = client.post("/api/nodes/push", json=push_payload, headers=headers)
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["created_count"] == 2
    assert len(d1["results"][1]["inferred_parents"]) == 1

    # Verify slash-containing github:owner/repo project_id resolves cleanly via both raw and encoded URLs
    g_custom = client.get("/api/projects/github:example/custom_proj/graph", headers=headers)
    assert g_custom.status_code == 200
    assert g_custom.json()["project"]["name"] == "example/custom_proj"

    g_encoded = client.get("/api/projects/github%3Aexample%2Fcustom_proj/graph", headers=headers)
    assert g_encoded.status_code == 200
    assert g_encoded.json()["project"]["project_id"] == "github:example/custom_proj"

    # Re-pushing exact same payload is skipped idempotently
    r2 = client.post("/api/nodes/push", json=push_payload, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["skipped_count"] == 2

    # Create merge node via API
    merge_res = client.post(
        "/api/nodes/merge",
        json={
            "project_id": "github:example/custom_proj",
            "parent_ids": ["S1", "S2"],
            "host_id": "MacBook",
            "agent": "antigravity",
            "branch": "main",
            "title": "Merge GPU benchmark into main",
        },
        headers=headers,
    )
    assert merge_res.status_code == 200
    merged = merge_res.json()
    assert merged["is_merge"] is True
    assert len(merged["ancestry"]) == 3

    # Verify consistent SQLite backup
    backup_path = app.state.store.export_sqlite_backup(tmp_path / "backup.db")
    assert backup_path.exists()
    assert backup_path.stat().st_size > 0


def test_non_github_project_merge_binding_and_root_upgrade(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "hub_merge", auth_token="")
    client = TestClient(app)

    # 1. Two non-GitHub folders on two different hosts push separately
    r = client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "dir:mac_vlm_draft",
                    "project_name": "vlm_draft",
                    "host_id": "MacBook",
                    "local_path": "/Users/alice/docs/vlm_draft",
                    "agent": "antigravity",
                    "source_session_id": "m-1",
                    "title": "Outline notes on Mac",
                    "started_at": "2026-11-26T08:00:00Z",
                    "ended_at": "2026-11-26T08:10:00Z",
                },
                {
                    "project_id": "dir:gpu_ablation_1127",
                    "project_name": "ablation_1127",
                    "host_id": "Lab-4090",
                    "local_path": "/data/ablation_1127",
                    "agent": "deepseek",
                    "source_session_id": "g-1",
                    "title": "Run GPU experiments",
                    "started_at": "2026-11-26T09:00:00Z",
                    "ended_at": "2026-11-26T09:10:00Z",
                },
            ]
        },
    )
    assert r.status_code == 200
    assert len(client.get("/api/projects").json()) == 2

    # 2. Merge gpu_ablation_1127 into vlm_draft
    m = client.post(
        "/api/projects/merge",
        json={
            "source_project_id": "dir:gpu_ablation_1127",
            "target_project_id": "dir:mac_vlm_draft",
        },
    )
    assert m.status_code == 200
    assert m.json()["moved_nodes"] == 1
    assert m.json()["bindings_created"] == 1
    assert len(client.get("/api/projects").json()) == 1

    # Querying by old project_id follows alias cleanly
    old_graph = client.get("/api/projects/dir:gpu_ablation_1127/graph")
    assert old_graph.status_code == 200
    assert old_graph.json()["project"]["project_id"] == "dir:mac_vlm_draft"
    assert len(old_graph.json()["nodes"]) == 2
    assert len({n["short_label"] for n in old_graph.json()["nodes"]}) == 2  # No S1 label collision

    # 3. Future push from Lab-4090:/data/ablation_1127 automatically lands in dir:mac_vlm_draft
    r_next = client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "dir:gpu_ablation_1127",
                    "project_name": "ablation_1127",
                    "host_id": "Lab-4090",
                    "local_path": "/data/ablation_1127",
                    "agent": "codex",
                    "source_session_id": "g-2",
                    "title": "Follow-up GPU script",
                    "started_at": "2026-11-26T10:00:00Z",
                    "ended_at": "2026-11-26T10:10:00Z",
                }
            ]
        },
    )
    assert r_next.status_code == 200
    assert r_next.json()["results"][0]["project_id"] == "dir:mac_vlm_draft"
    assert len(client.get("/api/projects").json()) == 1

    # 4. Bind a 3rd host path proactively via /api/projects/bind
    b = client.post(
        "/api/projects/bind",
        json={
            "host_id": "Win-PC",
            "local_path": "D:\\notes\\vlm",
            "target_project_id": "vlm_draft",
        },
    )
    assert b.status_code == 200
    assert b.json()["target_project_id"] == "dir:mac_vlm_draft"

    bindings = client.get("/api/projects/dir:mac_vlm_draft/bindings")
    assert bindings.status_code == 200
    assert len(bindings.json()) == 2

    # 5. Local-only git:root_* repo automatically upgrades when later pushed to GitHub
    client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "git:root_deadbeef1234",
                    "project_name": "local_tool",
                    "root_commit": "deadbeef1234567890",
                    "host_id": "MacBook",
                    "local_path": "/Users/alice/code/local_tool",
                    "agent": "antigravity",
                    "source_session_id": "loc-1",
                    "title": "Initial local prototype",
                    "started_at": "2026-11-26T08:00:00Z",
                    "ended_at": "2026-11-26T08:10:00Z",
                }
            ]
        },
    )
    client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "github:example/local_tool",
                    "project_name": "example/local_tool",
                    "remote_url": "github.com/example/local_tool",
                    "root_commit": "deadbeef1234567890",
                    "host_id": "MacBook",
                    "local_path": "/Users/alice/code/local_tool",
                    "agent": "codex",
                    "source_session_id": "loc-2",
                    "title": "Published repo to GitHub",
                    "started_at": "2026-11-26T09:00:00Z",
                    "ended_at": "2026-11-26T09:10:00Z",
                }
            ]
        },
    )
    upgraded = client.get("/api/projects/github:example/local_tool/graph").json()
    assert len(upgraded["nodes"]) == 2
    assert {n["source_session_id"] for n in upgraded["nodes"]} == {"loc-1", "loc-2"}


def test_chinese_search_filters_url_encoding_and_consistency_fixes(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "hub_fixes", auth_token="")
    client = TestClient(app)
    store = app.state.store

    # Security headers present
    health = client.get("/api/health")
    assert health.headers.get("X-Content-Type-Options") == "nosniff"
    assert health.headers.get("X-Frame-Options") == "DENY"

    client.post("/api/demo/seed")

    # 1. Chinese full-text search (2-char & multi-term) + project name resolution + filters
    for kw in ("幻觉", "消融", "方法"):
        hits = client.get(f"/api/search?q={kw}").json()
        assert len(hits) >= 1, f"Expected Chinese search hit for {kw}"

    filtered_hits = client.get("/api/search?q=消融&project_id=paper_draft&host_id=Lab-4090").json()
    assert len(filtered_hits) >= 1
    assert all(h["host_id"] == "Lab-4090" for h in filtered_hits)

    # Filter mismatch must NOT leak other hosts
    no_hits = client.get("/api/search?q=消融&host_id=NonExistentHost").json()
    assert no_hits == []

    # 2. Encoded node label with '#' resolves cleanly
    pr_res = client.get("/api/nodes/PR%20%2312")
    assert pr_res.status_code == 200
    assert pr_res.json()["short_label"] == "PR #12"

    # 3. Cross-project parent_ids cannot create cross-project edges
    r_other = client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "dir:isolated",
                    "project_name": "isolated",
                    "host_id": "MacBook",
                    "agent": "codex",
                    "source_session_id": "iso-1",
                    "title": "Isolated node",
                    "parent_ids": ["demo_s1"],
                    "started_at": "2026-11-27T00:00:00Z",
                    "ended_at": "2026-11-27T00:01:00Z",
                }
            ],
            "infer_git_edges": False,
        },
    )
    assert r_other.status_code == 200
    iso_graph = client.get("/api/projects/dir:isolated/graph").json()
    assert iso_graph["edges"] == []

    # 4. create_merge_node accepts project name and rapid consecutive merges don't overwrite
    m1 = client.post(
        "/api/nodes/merge",
        json={"project_id": "paper_draft", "parent_ids": ["S1"], "host_id": "MacBook", "title": "Merge 1"},
    )
    m2 = client.post(
        "/api/nodes/merge",
        json={"project_id": "paper_draft", "parent_ids": ["S1"], "host_id": "MacBook", "title": "Merge 2"},
    )
    assert m1.status_code == 200 and m2.status_code == 200
    assert m1.json()["node_id"] != m2.json()["node_id"]
    assert m1.json()["short_label"] != m2.json()["short_label"]

    # 5. Merge projects does not duplicate short_labels even when target has non-contiguous labels (e.g. S2)
    client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "p_dst",
                    "project_name": "dst",
                    "host_id": "H1",
                    "agent": "codex",
                    "source_session_id": "dst-1",
                    "short_label": "S2",
                    "title": "Dst S2",
                    "started_at": "2026-11-27T01:00:00Z",
                },
                {
                    "project_id": "p_src",
                    "project_name": "src",
                    "host_id": "H2",
                    "agent": "codex",
                    "source_session_id": "src-1",
                    "short_label": "S2",
                    "title": "Src S2",
                    "started_at": "2026-11-27T02:00:00Z",
                },
            ],
            "infer_git_edges": False,
        },
    )
    client.post("/api/projects/merge", json={"source_project_id": "p_src", "target_project_id": "p_dst"})
    dst_labels = [n["short_label"] for n in client.get("/api/projects/p_dst/graph").json()["nodes"]]
    assert len(dst_labels) == 2 and len(set(dst_labels)) == 2

    # 6. Re-pushing identical content under a new project_id migrates the node instead of skipping
    sess_base = {
        "project_id": "dir:before_remote",
        "project_name": "before_remote",
        "host_id": "H1",
        "agent": "codex",
        "source_session_id": "migrate-1",
        "title": "Keep work",
        "started_at": "2026-11-27T03:00:00+08:00",
        "ended_at": "2026-11-27T03:05:00+08:00",
    }
    r_pre = client.post("/api/nodes/push", json={"sessions": [sess_base]}).json()
    nid_mig = r_pre["results"][0]["node_id"]
    sess_after = dict(sess_base, project_id="github:org/after_remote", project_name="org/after_remote")
    r_post = client.post("/api/nodes/push", json={"sessions": [sess_after]}).json()
    assert r_post["updated_count"] == 1
    assert client.get(f"/api/nodes/{nid_mig}").json()["project_id"] == "github:org/after_remote"

    # 7. Same-timestamp updates never create cycles
    s_a = {
        "project_id": "p_acyclic",
        "project_name": "acyclic",
        "host_id": "H1",
        "agent": "codex",
        "source_session_id": "cyc-a",
        "title": "A",
        "started_at": "2026-11-27T04:00:00Z",
        "ended_at": "2026-11-27T04:01:00Z",
    }
    s_b = dict(s_a, source_session_id="cyc-b", title="B", ended_at="2026-11-27T04:02:00Z")
    client.post("/api/nodes/push", json={"sessions": [s_a, s_b], "infer_git_edges": True})
    client.post(
        "/api/nodes/push",
        json={"sessions": [dict(s_a, title="A updated")], "infer_git_edges": True},
    )
    edges = client.get("/api/projects/p_acyclic/graph").json()["edges"]
    pairs = {(e["parent_id"], e["child_id"]) for e in edges}
    assert not any((b, a) in pairs for (a, b) in pairs)

    # 8. Server-side redaction on push + PATCH update_node (resolving by short_label)
    r_sec = client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "p_sec",
                    "project_name": "sec",
                    "host_id": "H1",
                    "agent": "codex",
                    "source_session_id": "sec-1",
                    "title": "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                }
            ]
        },
    ).json()
    sec_nid = r_sec["results"][0]["node_id"]
    sec_detail = client.get(f"/api/nodes/{sec_nid}").json()
    assert "wJalrXUtnFEMI" not in sec_detail["title"]
    assert sec_detail["redaction_count"] >= 1

    patched = client.patch(
        f"/api/nodes/{sec_nid}",
        json={"handoff_summary": "Used ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", "status": "paused"},
    )
    assert patched.status_code == 200
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in patched.json()["handoff_summary"]
    assert patched.json()["status"] == "paused"

    # 9. Concurrent identical blob writes succeed without tmp collision
    payload = b"concurrent identical payload" * 100
    with ThreadPoolExecutor(max_workers=8) as pool:
        rels = list(pool.map(lambda _: store._write_blob(payload), range(16)))
    assert len(set(rels)) == 1

    # 10. Full backup archive contains both agenthub.db and blobs/
    archive = store.export_full_backup(tmp_path / "full_backup.tar.gz")
    assert archive.exists()
    with tarfile.open(archive, "r:gz") as tf:
        names = tf.getnames()
        assert "agenthub.db" in names
        assert any(n.startswith("blobs/") and n.endswith(".zlib") for n in names)


def test_multi_agent_distinct_lanes_and_ended_at_forking(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "hub_multi_agent", auth_token="")
    client = TestClient(app)

    # 1. Demo paper_draft: S2 (claude-code) and S3 (deepseek) share branch `exp/ablation`
    #    but MUST NOT share the same lane because they are different agents.
    demo = client.post("/api/demo/seed").json()
    demo_by_lbl = {n["short_label"]: n for n in demo["nodes"]}
    assert demo_by_lbl["S1"]["lane"] == 0
    assert demo_by_lbl["PR #12"]["lane"] == demo_by_lbl["S1"]["lane"]
    assert demo_by_lbl["S2"]["lane"] != demo_by_lbl["S3"]["lane"]
    assert len({demo_by_lbl[k]["lane"] for k in ("S1", "S2", "S4", "S3")}) == 4

    # 2. Same branch (`main`), multiple agents, including a long-running session whose
    #    started_at is earliest but ended_at (last run time) is later, plus concurrent runs.
    push_res = client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "github:team/multi_agent_repo",
                    "project_name": "team/multi_agent_repo",
                    "host_id": "MacBook",
                    "agent": "antigravity",
                    "source_session_id": "ag-1",
                    "branch": "main",
                    "start_commit": "aaa111",
                    "end_commit": "aaa111",
                    "title": "Antigravity initial",
                    "started_at": "2026-11-26T09:00:00Z",
                    "ended_at": "2026-11-26T10:00:00Z",
                },
                {
                    # Long-running Antigravity session: started before codex/claude, ended AFTER both!
                    "project_id": "github:team/multi_agent_repo",
                    "project_name": "team/multi_agent_repo",
                    "host_id": "MacBook",
                    "agent": "antigravity",
                    "source_session_id": "ag-2",
                    "branch": "main",
                    "start_commit": "aaa111",
                    "end_commit": "aaa111",
                    "title": "Antigravity continued late",
                    "started_at": "2026-11-26T10:05:00Z",
                    "ended_at": "2026-11-26T14:00:00Z",
                },
                {
                    # Codex and Claude run concurrently after ag-1 finished -> both fork from ag-1
                    "project_id": "github:team/multi_agent_repo",
                    "project_name": "team/multi_agent_repo",
                    "host_id": "MacBook",
                    "agent": "codex",
                    "source_session_id": "cx-1",
                    "branch": "main",
                    "start_commit": "aaa111",
                    "end_commit": "aaa111",
                    "title": "Codex branch 1",
                    "started_at": "2026-11-26T10:20:00Z",
                    "ended_at": "2026-11-26T11:00:00Z",
                },
                {
                    "project_id": "github:team/multi_agent_repo",
                    "project_name": "team/multi_agent_repo",
                    "host_id": "Lab-4090",
                    "agent": "claude-code",
                    "source_session_id": "cc-1",
                    "branch": "main",
                    "start_commit": "aaa111",
                    "end_commit": "aaa111",
                    "title": "Claude concurrent branch",
                    "started_at": "2026-11-26T10:30:00Z",
                    "ended_at": "2026-11-26T12:00:00Z",
                },
                {
                    # Second Codex run stays on Codex's lane and continues cx-1
                    "project_id": "github:team/multi_agent_repo",
                    "project_name": "team/multi_agent_repo",
                    "host_id": "MacBook",
                    "agent": "codex",
                    "source_session_id": "cx-2",
                    "branch": "main",
                    "start_commit": "aaa111",
                    "end_commit": "aaa111",
                    "title": "Codex follow-up",
                    "started_at": "2026-11-26T12:10:00Z",
                    "ended_at": "2026-11-26T12:30:00Z",
                },
                {
                    # DeepSeek starts after cx-2 finished -> forks from cx-2 (latest completed run)
                    "project_id": "github:team/multi_agent_repo",
                    "project_name": "team/multi_agent_repo",
                    "host_id": "Lab-4090",
                    "agent": "deepseek",
                    "source_session_id": "ds-1",
                    "branch": "main",
                    "start_commit": "aaa111",
                    "end_commit": "aaa111",
                    "title": "DeepSeek review",
                    "started_at": "2026-11-26T13:00:00Z",
                    "ended_at": "2026-11-26T13:20:00Z",
                },
            ],
            "infer_git_edges": True,
        },
    )
    assert push_res.status_code == 200

    graph = client.get("/api/projects/github:team/multi_agent_repo/graph").json()
    nodes = graph["nodes"]
    # Nodes MUST be sorted strictly by ended_at (last run time)
    assert [n["source_session_id"] for n in nodes] == ["ag-1", "cx-1", "cc-1", "cx-2", "ds-1", "ag-2"]

    by_sid = {n["source_session_id"]: n for n in nodes}
    # Different agents NEVER share a lane, while same agent on same branch stays on one lane
    assert by_sid["ag-1"]["lane"] == by_sid["ag-2"]["lane"] == 0
    assert by_sid["cx-1"]["lane"] == by_sid["cx-2"]["lane"] == 1
    assert by_sid["cc-1"]["lane"] == 2
    assert by_sid["ds-1"]["lane"] == 3

    # Verify fork topology based on ended_at:
    # - ag-1 is root and forks to cx-1 (concurrent), cc-1 (concurrent), and continues to ag-2
    # - cx-2 continues cx-1 on Codex lane
    # - ds-1 forks from cx-2 (most recent run finished before ds-1 started)
    assert by_sid["ag-1"]["parent_ids"] == []
    assert by_sid["cx-1"]["parent_ids"] == [by_sid["ag-1"]["node_id"]]
    assert by_sid["cc-1"]["parent_ids"] == [by_sid["ag-1"]["node_id"]]
    assert by_sid["cx-2"]["parent_ids"] == [by_sid["cx-1"]["node_id"]]
    assert by_sid["ds-1"]["parent_ids"] == [by_sid["cx-2"]["node_id"]]
    assert by_sid["ag-2"]["parent_ids"] == [by_sid["ag-1"]["node_id"]]

    # 3. Updating an earlier root session's ended_at (session resumed later) re-orders and adjusts forks cleanly
    resume_res = client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "github:team/multi_agent_repo",
                    "project_name": "team/multi_agent_repo",
                    "host_id": "MacBook",
                    "agent": "antigravity",
                    "source_session_id": "ag-1",
                    "branch": "main",
                    "start_commit": "aaa111",
                    "end_commit": "aaa111",
                    "title": "Antigravity initial (resumed at 15:00)",
                    "started_at": "2026-11-26T09:00:00Z",
                    "ended_at": "2026-11-26T15:00:00Z",
                }
            ],
            "infer_git_edges": True,
        },
    )
    assert resume_res.status_code == 200
    g2 = client.get("/api/projects/github:team/multi_agent_repo/graph").json()
    nodes2 = g2["nodes"]
    assert [n["source_session_id"] for n in nodes2] == ["cx-1", "cc-1", "cx-2", "ds-1", "ag-2", "ag-1"]
    idx2 = {n["node_id"]: i for i, n in enumerate(nodes2)}
    # Every inferred edge flows strictly forward in ended_at order (no backward edges or cycles)
    for edge in g2["edges"]:
        assert idx2[edge["parent_id"]] < idx2[edge["child_id"]]
    by_sid2 = {n["source_session_id"]: n for n in nodes2}
    assert by_sid2["ag-1"]["parent_ids"] == [by_sid2["ag-2"]["node_id"]]
    assert by_sid2["ag-1"]["lane"] == by_sid2["ag-2"]["lane"]
    assert len({by_sid2["cx-1"]["lane"], by_sid2["cc-1"]["lane"], by_sid2["ds-1"]["lane"], by_sid2["ag-2"]["lane"]}) == 4


def test_legacy_db_migration_rebuilds_inferred_edges_by_ended_at(tmp_path: Path):
    import sqlite3
    from agenthub.storage.sqlite_store import SQLiteStore

    data_dir = tmp_path / "legacy_hub"
    store = SQLiteStore(data_dir)
    # Seed 3 sessions on main with two agents, then simulate legacy v0 straight-chain inferred edges
    client = TestClient(create_app(data_dir=data_dir, auth_token=""))
    client.post(
        "/api/nodes/push",
        json={
            "sessions": [
                {
                    "project_id": "dir:legacy",
                    "project_name": "legacy",
                    "host_id": "H1",
                    "agent": "antigravity",
                    "source_session_id": "a1",
                    "branch": "main",
                    "title": "A1",
                    "started_at": "2026-11-26T10:00:00Z",
                    "ended_at": "2026-11-26T10:10:00Z",
                },
                {
                    "project_id": "dir:legacy",
                    "project_name": "legacy",
                    "host_id": "H1",
                    "agent": "codex",
                    "source_session_id": "c1",
                    "branch": "main",
                    "title": "C1",
                    "started_at": "2026-11-26T11:00:00Z",
                    "ended_at": "2026-11-26T11:10:00Z",
                },
                {
                    "project_id": "dir:legacy",
                    "project_name": "legacy",
                    "host_id": "H1",
                    "agent": "antigravity",
                    "source_session_id": "a2",
                    "branch": "main",
                    "title": "A2",
                    "started_at": "2026-11-26T12:00:00Z",
                    "ended_at": "2026-11-26T12:10:00Z",
                },
            ],
            "infer_git_edges": True,
        },
    )
    g_before = store.get_project_graph("dir:legacy")
    n_by_sid = {n.source_session_id: n.node_id for n in g_before.nodes}

    # Overwrite session_edges with legacy cyclic chain + fractional-second timestamps and reset user_version to 0
    conn = sqlite3.connect(store.db_path)
    conn.execute("DELETE FROM session_edges")
    conn.execute(
        "UPDATE session_nodes SET started_at = ?, ended_at = ? WHERE node_id = ?",
        ("2026-11-26T11:00:00.859Z", "2026-11-26T11:10:00.859Z", n_by_sid["c1"]),
    )
    conn.execute(
        "INSERT INTO session_edges (child_node_id, parent_node_id, edge_type) VALUES (?, ?, 'git_inferred')",
        (n_by_sid["a1"], n_by_sid["a2"]),
    )
    conn.execute(
        "INSERT INTO session_edges (child_node_id, parent_node_id, edge_type) VALUES (?, ?, 'git_inferred')",
        (n_by_sid["c1"], n_by_sid["a1"]),
    )
    conn.execute(
        "INSERT INTO session_edges (child_node_id, parent_node_id, edge_type) VALUES (?, ?, 'git_inferred')",
        (n_by_sid["a2"], n_by_sid["c1"]),
    )
    conn.execute("PRAGMA user_version = 0;")
    conn.commit()
    conn.close()

    # Re-opening SQLiteStore triggers v3 migration: normalizes timestamps, breaks cycles, forks a1 -> a2 & a1 -> c1
    migrated_store = SQLiteStore(data_dir)
    g_after = migrated_store.get_project_graph("dir:legacy")
    after_by_sid = {n.source_session_id: n for n in g_after.nodes}
    assert after_by_sid["c1"].ended_at == "2026-11-26T11:10:00Z"
    assert after_by_sid["a1"].lane == after_by_sid["a2"].lane == 0
    assert after_by_sid["c1"].lane == 1
    assert after_by_sid["a1"].parent_ids == []
    assert after_by_sid["c1"].parent_ids == [after_by_sid["a1"].node_id]
    assert after_by_sid["a2"].parent_ids == [after_by_sid["a1"].node_id]


def test_edit_node_preserved_across_subsequent_pushes(tmp_path: Path):
    from agenthub.models import SessionPushBatchRequest, SessionPushItem, TranscriptTurn, UpdateNodeRequest
    from agenthub.storage.sqlite_store import SQLiteStore

    store = SQLiteStore(tmp_path / "hub_edit_preserve")
    base_item = SessionPushItem(
        project_id="github:example/preserve",
        project_name="example/preserve",
        host_id="MacBook",
        agent="antigravity",
        source_session_id="sess-preserve-1",
        branch="main",
        end_commit="111aaaa",
        status="running",
        title="Auto derived raw title",
        handoff_summary="Auto derived summary",
        todos=[],
        files=["a.py"],
        started_at="2026-11-30T10:00:00Z",
        ended_at="2026-11-30T10:05:00Z",
        transcript=[TranscriptTurn(role="user", text="Initial prompt")],
    )
    r1 = store.push_sessions(SessionPushBatchRequest(sessions=[base_item]))
    assert r1.created_count == 1
    nid = r1.results[0].node_id

    # Curate title, summary, todos, status, branch via update_node
    edited = store.update_node(
        nid,
        UpdateNodeRequest(
            title="Curated milestone title",
            handoff_summary="Curated handoff context for Lab-4090.",
            todos=["Verify GPU memory footprint"],
            status="paused",
            branch="feat/curated",
        ),
    )
    assert edited.title == "Curated milestone title"

    # 1. Re-pushing unchanged raw session must skip idempotently without reverting edits
    r_same = store.push_sessions(SessionPushBatchRequest(sessions=[base_item]))
    assert r_same.skipped_count == 1
    det_after_same = store.get_node_detail(nid)
    assert det_after_same.title == "Curated milestone title"
    assert det_after_same.status == "paused"
    assert det_after_same.branch == "feat/curated"

    # 2. Continuing the session (new turn, new commit, dirty patch) updates transcript/patch
    #    while preserving all user-edited metadata fields
    grown_item = base_item.model_copy(
        update={
            "end_commit": "222bbbb",
            "ended_at": "2026-11-30T10:20:00Z",
            "dirty_patch": "diff --git a/a.py b/a.py\n+y = 2\n",
            "files": ["a.py", "b.py"],
            "transcript": [
                TranscriptTurn(role="user", text="Initial prompt"),
                TranscriptTurn(role="agent", text="Added b.py optimization."),
            ],
        }
    )
    r_grow = store.push_sessions(SessionPushBatchRequest(sessions=[grown_item]))
    assert r_grow.updated_count == 1

    det_after_grow = store.get_node_detail(nid)
    assert det_after_grow.title == "Curated milestone title"
    assert det_after_grow.handoff_summary == "Curated handoff context for Lab-4090."
    assert det_after_grow.todos == ["Verify GPU memory footprint"]
    assert det_after_grow.status == "paused"
    assert det_after_grow.branch == "feat/curated"
    assert det_after_grow.turn_count == 2
    assert det_after_grow.end_commit == "222bbbb"
    assert det_after_grow.has_dirty_patch is True
    assert det_after_grow.files == ["a.py", "b.py"]
    assert any(h.node_id == nid for h in store.search_sessions("Curated milestone"))
    assert any(h.node_id == nid for h in store.search_sessions("optimization"))


def test_delete_node_and_delete_project_cleanup_blobs(tmp_path: Path):
    token = "aghub_delete_secret_token_123456"
    data_dir = tmp_path / "hub_delete"
    app = create_app(data_dir=data_dir, auth_token=token)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    # Push 2 nodes in one project (with blobs)
    r = client.post(
        "/api/nodes/push",
        headers=headers,
        json={
            "sessions": [
                {
                    "project_id": "github:example/cleanup_repo",
                    "project_name": "example/cleanup_repo",
                    "host_id": "MacBook",
                    "agent": "antigravity",
                    "source_session_id": "del-1",
                    "branch": "main",
                    "title": "Node to keep",
                    "started_at": "2026-11-30T09:00:00Z",
                    "ended_at": "2026-11-30T09:05:00Z",
                    "transcript": [{"role": "user", "text": "Keep this unique_keep_token"}],
                },
                {
                    "project_id": "github:example/cleanup_repo",
                    "project_name": "example/cleanup_repo",
                    "host_id": "MacBook",
                    "agent": "codex",
                    "source_session_id": "del-2",
                    "branch": "feat/bad",
                    "title": "Accidental leak node",
                    "started_at": "2026-11-30T09:10:00Z",
                    "ended_at": "2026-11-30T09:15:00Z",
                    "dirty_patch": "diff --git a/x.py b/x.py\n+unique_delete_patch_xyz\n",
                    "transcript": [{"role": "user", "text": "Delete this unique_delete_token"}],
                },
            ]
        },
    )
    assert r.status_code == 200
    n1_id = r.json()["results"][0]["node_id"]
    n2_id = r.json()["results"][1]["node_id"]

    blobs_before = list((data_dir / "blobs").rglob("*.zlib"))
    assert len(blobs_before) >= 3

    # Unauthenticated delete rejected
    assert client.delete(f"/api/nodes/{n2_id}").status_code == 401

    # Delete node 2 -> removed from graph, FTS, and its unique blobs are cleaned up
    del_n2 = client.delete(f"/api/nodes/{n2_id}", headers=headers)
    assert del_n2.status_code == 200
    assert del_n2.json()["deleted"] is True
    assert del_n2.json()["blobs_removed"] >= 2
    assert client.get(f"/api/nodes/{n2_id}", headers=headers).status_code == 404
    assert client.get("/api/search?q=unique_delete_token", headers=headers).json() == []
    assert len(client.get("/api/search?q=unique_keep_token", headers=headers).json()) == 1

    # Delete entire project -> removes remaining node, project row, and remaining blobs
    del_proj = client.delete("/api/projects/github%3Aexample%2Fcleanup_repo", headers=headers)
    assert del_proj.status_code == 200
    assert del_proj.json()["deleted"] is True
    assert del_proj.json()["deleted_nodes"] == 1
    assert client.get("/api/projects", headers=headers).json() == []
    assert client.get(f"/api/nodes/{n1_id}", headers=headers).status_code == 404
    assert client.get("/api/search?q=unique_keep_token", headers=headers).json() == []
    assert list((data_dir / "blobs").rglob("*.zlib")) == []


def test_same_name_dir_projects_auto_merge_on_push(tmp_path: Path):
    from agenthub.models import SessionPushBatchRequest, SessionPushItem
    from agenthub.storage.sqlite_store import SQLiteStore

    store = SQLiteStore(tmp_path / "hub_same_name_push")
    r1 = store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id="dir:host_a_hash11",
                    project_name="Sample_Portal",
                    host_id="MacBook",
                    local_path="/Users/alice/Sample_Portal",
                    agent="antigravity",
                    source_session_id="s-a1",
                    title="Session on Mac",
                    started_at="2026-11-30T09:00:00Z",
                    ended_at="2026-11-30T09:10:00Z",
                )
            ]
        )
    )
    assert r1.results[0].project_id == "dir:host_a_hash11"

    # Legacy/different-host client pushes a different dir:* hash with same folder name (case-insensitive)
    r2 = store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id="dir:host_b_hash22",
                    project_name="sample_portal",
                    host_id="Lab-4090",
                    local_path="/data/work/sample_portal",
                    agent="codex",
                    source_session_id="s-b1",
                    title="Session on Linux",
                    started_at="2026-11-30T10:00:00Z",
                    ended_at="2026-11-30T10:10:00Z",
                )
            ]
        )
    )
    assert r2.results[0].project_id == "dir:host_a_hash11"

    projects = store.list_projects()
    assert len(projects) == 1
    assert projects[0].project_id == "dir:host_a_hash11"
    assert projects[0].node_count == 2
    assert projects[0].host_count == 2

    # Looking up via the old project_id resolves via project_aliases
    graph = store.get_project_graph("dir:host_b_hash22")
    assert graph.project.project_id == "dir:host_a_hash11"
    assert len(graph.nodes) == 2


def test_schema_v5_migration_merges_existing_same_name_dir_projects(tmp_path: Path):
    import sqlite3

    from agenthub.storage.sqlite_store import SQLiteStore

    data_dir = tmp_path / "hub_v4_dups"
    store = SQLiteStore(data_dir)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            """
            INSERT INTO hosts (host_id, hostname, os, last_seen_at, metadata_json)
            VALUES ('MacBook', 'MacBook', 'macOS', '2026-11-30T10:00:00Z', '{}'),
                   ('Lab-4090', 'Lab-4090', 'Linux', '2026-11-30T10:05:00Z', '{}')
            """
        )
        conn.execute(
            """
            INSERT INTO projects (project_id, name, remote_url, root_commit, created_at, updated_at)
            VALUES ('dir:small_111', 'Project_X', NULL, NULL, '2026-11-30T09:00:00Z', '2026-11-30T09:00:00Z'),
                   ('dir:big_222', 'project_x', NULL, NULL, '2026-11-30T08:00:00Z', '2026-11-30T10:00:00Z'),
                   ('anchor:custom', 'project_x', NULL, NULL, '2026-11-30T08:00:00Z', '2026-11-30T10:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO project_hosts (project_id, host_id, local_path, last_seen_at)
            VALUES ('dir:small_111', 'MacBook', '/Users/a/Project_X', '2026-11-30T09:00:00Z'),
                   ('dir:big_222', 'Lab-4090', '/data/project_x', '2026-11-30T10:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO session_nodes (
                node_id, short_label, project_id, host_id, agent, source_session_id,
                branch, status, is_merge, title, started_at, ended_at, updated_at
            ) VALUES
                ('n_s1', 'S1', 'dir:small_111', 'MacBook', 'codex', 'src-1',
                 'main', 'done', 0, 'Small node', '2026-11-30T09:00:00Z', '2026-11-30T09:05:00Z', '2026-11-30T09:05:00Z'),
                ('n_b1', 'S1', 'dir:big_222', 'Lab-4090', 'codex', 'src-2',
                 'main', 'done', 0, 'Big node 1', '2026-11-30T08:00:00Z', '2026-11-30T08:05:00Z', '2026-11-30T08:05:00Z'),
                ('n_b2', 'S2', 'dir:big_222', 'Lab-4090', 'codex', 'src-3',
                 'main', 'done', 0, 'Big node 2', '2026-11-30T08:10:00Z', '2026-11-30T08:15:00Z', '2026-11-30T08:15:00Z')
            """
        )
        conn.execute("PRAGMA user_version = 4;")
        conn.commit()

    # Re-opening triggers schema v5 migration
    migrated = SQLiteStore(data_dir)
    projects = {p.project_id: p for p in migrated.list_projects()}
    # dir:small_111 merged into dir:big_222 (more nodes); anchor:custom untouched
    assert "dir:small_111" not in projects
    assert "dir:big_222" in projects
    assert "anchor:custom" in projects
    assert projects["dir:big_222"].node_count == 3
    assert projects["dir:big_222"].host_count == 2
    assert migrated.get_project_graph("dir:small_111").project.project_id == "dir:big_222"


def test_github_project_unification_on_push_and_migration(tmp_path: Path):
    import sqlite3

    from agenthub.models import SessionPushBatchRequest, SessionPushItem
    from agenthub.storage.sqlite_store import SQLiteStore

    # Part 1: Push-time unification (dir:* -> github:*, fork/upstream by root_commit, basename match)
    store = SQLiteStore(tmp_path / "hub_gh_push")
    # 1a. Push plain dir:* before git remote existed
    store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id="dir:legacy_samplehub",
                    project_name="samplehub",
                    host_id="MacBook",
                    local_path="/Users/alice/samplehub",
                    agent="antigravity",
                    source_session_id="gh-1",
                    title="Early work before git remote",
                    started_at="2026-11-30T08:00:00Z",
                    ended_at="2026-11-30T08:05:00Z",
                )
            ]
        )
    )
    # 1b. Push github:owner/samplehub -> absorbs dir:legacy_samplehub
    r_gh = store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id="github:example-org/samplehub",
                    project_name="example-org/samplehub",
                    remote_url="https://github.com/example-org/samplehub.git",
                    root_commit="1111222233334444555566667777888899990000",
                    host_id="Lab-4090",
                    local_path="/data/samplehub",
                    agent="codex",
                    source_session_id="gh-2",
                    title="Synced via GitHub",
                    started_at="2026-11-30T09:00:00Z",
                    ended_at="2026-11-30T09:05:00Z",
                )
            ]
        )
    )
    assert r_gh.results[0].project_id == "github:example-org/samplehub"

    # 1c. Push upstream/fork with same root_commit -> merges into github:example-org/samplehub
    r_fork = store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id="github:upstream-org/samplehub",
                    project_name="upstream-org/samplehub",
                    remote_url="git@github.com:upstream-org/samplehub.git",
                    root_commit="1111222233334444555566667777888899990000",
                    host_id="WinPC",
                    local_path="D:\\code\\samplehub",
                    agent="claude_code",
                    source_session_id="gh-3",
                    title="Fork session",
                    started_at="2026-11-30T10:00:00Z",
                    ended_at="2026-11-30T10:05:00Z",
                )
            ]
        )
    )
    assert r_fork.results[0].project_id == "github:example-org/samplehub"

    # 1d. Another plain dir:* with same repo basename -> also lands in github:example-org/samplehub
    r_dir2 = store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id="dir:deleted_copy",
                    project_name="SampleHub",
                    host_id="OldMac",
                    local_path="/Users/old/SampleHub",
                    agent="dsh",
                    source_session_id="gh-4",
                    title="Old local copy",
                    started_at="2026-11-30T11:00:00Z",
                    ended_at="2026-11-30T11:05:00Z",
                )
            ]
        )
    )
    assert r_dir2.results[0].project_id == "github:example-org/samplehub"

    # 1e. Unrelated GitHub repo with same basename but different root_commit stays separate
    r_other = store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id="github:someoneelse/samplehub",
                    project_name="someoneelse/samplehub",
                    remote_url="github.com/someoneelse/samplehub",
                    root_commit="ffffffffffffffffffffffffffffffffffffffff",
                    host_id="MacBook",
                    local_path="/Users/alice/other_samplehub",
                    agent="codex",
                    source_session_id="gh-5",
                    title="Unrelated repo",
                    started_at="2026-11-30T12:00:00Z",
                    ended_at="2026-11-30T12:05:00Z",
                )
            ]
        )
    )
    assert r_other.results[0].project_id == "github:someoneelse/samplehub"

    projs = {p.project_id: p for p in store.list_projects()}
    assert set(projs.keys()) == {"github:example-org/samplehub", "github:someoneelse/samplehub"}
    assert projs["github:example-org/samplehub"].node_count == 4

    # Part 2: Schema v6 migration unifies legacy split GitHub + dir:* + fork projects
    mig_dir = tmp_path / "hub_v6_mig"
    mstore = SQLiteStore(mig_dir)
    with sqlite3.connect(mstore.db_path) as conn:
        conn.execute(
            """
            INSERT INTO hosts (host_id, hostname, os, last_seen_at, metadata_json)
            VALUES ('Mac', 'Mac', 'macOS', '2026-11-30T10:00:00Z', '{}'),
                   ('Linux', 'Linux', 'Linux', '2026-11-30T10:00:00Z', '{}')
            """
        )
        conn.execute(
            """
            INSERT INTO projects (project_id, name, remote_url, root_commit, created_at, updated_at)
            VALUES
                ('dir:old_sh', 'samplehub', 'github.com/example-org/samplehub', 'aaaa1111', '2026-11-30T08:00:00Z', '2026-11-30T09:00:00Z'),
                ('github:example-org/samplehub', 'example-org/samplehub', 'github.com/example-org/samplehub', 'aaaa1111', '2026-11-30T08:00:00Z', '2026-11-30T09:05:00Z'),
                ('github:alice/media-app', 'alice/media-app', 'github.com/alice/media-app', 'bbbb2222', '2026-11-30T08:00:00Z', '2026-11-30T09:00:00Z'),
                ('github:upstream-dev/media-app', 'upstream-dev/media-app', 'github.com/upstream-dev/media-app', 'bbbb2222', '2026-11-30T08:00:00Z', '2026-11-30T09:10:00Z'),
                ('dir:shadow_io', 'example.github.io', NULL, NULL, '2026-11-30T08:00:00Z', '2026-11-30T09:00:00Z'),
                ('github:alice/example.github.io', 'alice/example.github.io', 'github.com/alice/example.github.io', 'cccc3333', '2026-11-30T08:00:00Z', '2026-11-30T09:05:00Z')
            """
        )
        conn.execute("PRAGMA user_version = 5;")
        conn.commit()

    migrated = SQLiteStore(mig_dir)
    mpids = {p.project_id for p in migrated.list_projects()}
    assert "github:example-org/samplehub" in mpids
    assert "dir:old_sh" not in mpids
    assert "github:alice/example.github.io" in mpids
    assert "dir:shadow_io" not in mpids
    assert len([p for p in mpids if "media-app" in p]) == 1


def test_frame_ancestors_allows_embedding_only_when_configured(tmp_path: Path):
    embedded = create_app(
        data_dir=tmp_path / "hub_embed",
        auth_token="",
        frame_ancestors="http://127.0.0.1:43120",
    )
    response = TestClient(embedded).get("/api/health")
    assert response.headers.get("X-Frame-Options") is None
    assert response.headers.get("Content-Security-Policy") == (
        "frame-ancestors http://127.0.0.1:43120"
    )

    plain = create_app(data_dir=tmp_path / "hub_plain", auth_token="")
    assert TestClient(plain).get("/api/health").headers.get("X-Frame-Options") == "DENY"
