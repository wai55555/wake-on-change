import detector as d


def test_parse_known_prs():
    text = ("| repo | PR | 状態 | 備考 |\n"
            "| example/foo | #1 | merged | x |\n"
            "| example/bar-baz | #23 | active | y |\n"
            "散文 example/foo #9 active\n")
    known = d.parse_known_prs(text)
    assert known == {("example/foo", 1): "merged",
                     ("example/bar-baz", 23): "active"}


def test_discover_snapshot_and_reasons(tmp_path, monkeypatch):
    known_file = tmp_path / "known.md"
    known_file.write_text(
        "| example/foo | #1 | active | |\n"
        "| example/foo | #2 | excluded | |\n", encoding="utf-8")
    target = {"known_prs_path": str(known_file), "owner": "example"}
    # #1 が消え、未知 #3 が現れた
    snap = d.discover_snapshot(
        target, fetch_fn=lambda owner: [("example/foo", 2),
                                        ("example/foo", 3)])
    assert snap["unknown"] == ["example/foo#3"]
    assert snap["disappeared"] == ["example/foo#1"]
    # 初回観測では消失は理由にしない（private・古い active 行の誤検知防止）
    reasons = d.discover_reasons(None, snap)
    assert len(reasons) == 1 and "unknown" in reasons[0]
    prev = {"open": ["example/foo#1", "example/foo#2"]}
    reasons = d.discover_reasons(prev, snap)
    assert len(reasons) == 2
    # 変化なし（既知のみ open、active は open のまま）
    snap2 = d.discover_snapshot(
        target, fetch_fn=lambda owner: [("example/foo", 1),
                                        ("example/foo", 2)])
    assert d.discover_reasons(snap, snap2) == []


def test_diff_reasons_head_and_base():
    prev = {"head": "a" * 40, "base": "b" * 40,
            "dispatch": {"active": ["x:sent"], "stalled": []}}
    cur = {"head": "a" * 40, "base": "c" * 40,
           "dispatch": {"active": [], "stalled": []}}
    reasons = d.diff_reasons(prev, cur)
    # head 不変でも base 移動（マージ）と dispatch 遷移を拾う
    assert any(r.startswith("base:") for r in reasons)
    assert any(r.startswith("dispatch.active:") for r in reasons)
    assert not any(r.startswith("head:") for r in reasons)


def test_diff_reasons_stalled_age_only():
    prev = {"dispatch": {"stalled": ["x:queued:1900s"]}}
    cur = {"dispatch": {"stalled": ["x:queued:2200s"]}}
    assert d.diff_reasons(prev, cur) == []


def test_dispatch_summary_stall():
    now = 1_000_000
    states = {
        "a": {"dispatch_id": "a", "project": "p", "state": "queued",
              "state_ts": now - 3600},
        "b": {"dispatch_id": "b", "project": "p", "state": "sent",
              "state_ts": now - 60},
        "c": {"dispatch_id": "c", "project": "other", "state": "queued",
              "state_ts": now - 99999},
        "e": {"dispatch_id": "e", "project": "p", "state": "replied",
              "state_ts": now - 10},
    }
    snap = d.dispatch_summary("p", now, 1800, 5400, states=states)
    assert snap["active"] == ["a:queued", "b:sent"]
    assert snap["terminal_recent"] == ["e:replied"]
    assert snap["stalled"] == ["a:queued:3600s"]


def _config(mode):
    return {"mode": mode, "safety_interval_secs": 21600,
            "suppress_window_secs": 1800, "failure_wake_threshold": 3,
            "targets": [{"id": "t1", "kind": "pr"}]}


def test_shadow_would_wake_on_change_only():
    state = {}
    snaps = iter([{"head": "a"}, {"head": "a"}, {"head": "b"}])
    fn = {"t1": lambda t, now, ts: next(snaps)}
    r1 = d.evaluate(_config("shadow"), state, 1000, fn)
    r2 = d.evaluate(_config("shadow"), state, 1300, fn)
    r3 = d.evaluate(_config("shadow"), state, 1600, fn)
    assert r1["decision"] == "silent"
    assert r1["results"][0]["would_wake"] is False  # 初回は基準
    assert r2["results"][0]["would_wake"] is False
    assert r3["results"][0]["would_wake"] is True
    assert r3["decision"] == "silent"  # shadow は起こさない


def test_live_ack_and_suppression():
    state = {}
    cur = {"head": "a"}
    fn = {"t1": lambda t, now, ts: dict(cur)}
    d.evaluate(_config("live"), state, 1000, fn)
    state["t1"]["acked"] = {"head": "a"}
    r = d.evaluate(_config("live"), state, 1300, fn)
    assert r["decision"] == "silent"
    cur["head"] = "b"
    r = d.evaluate(_config("live"), state, 1600, fn)
    assert r["decision"] == "wake"
    # ack 前の再 poll は抑止窓内なので起こさない
    r = d.evaluate(_config("live"), state, 1900, fn)
    assert r["decision"] == "silent"
    assert r["results"][0].get("suppressed")
    # 抑止窓を過ぎても ack されていなければ再起床
    r = d.evaluate(_config("live"), state, 1600 + 1801, fn)
    assert r["decision"] == "wake"


def test_failure_threshold():
    state = {}

    def boom(t, now, ts):
        raise RuntimeError("fetch down")

    fn = {"t1": boom}
    for i in range(2):
        r = d.evaluate(_config("shadow"), state, 1000 + i * 300, fn)
        assert r["results"][0]["would_wake"] is False
    r = d.evaluate(_config("shadow"), state, 1900, fn)
    assert r["results"][0]["would_wake"] is True
    assert "fetch failure" in r["results"][0]["reasons"][0]


def test_failure_wake_suppression():
    state = {}

    def boom(t, now, ts):
        raise RuntimeError("fetch down")

    fn = {"t1": boom}
    for i in range(3):
        r = d.evaluate(_config("live"), state, 1000 + i * 300, fn)
    assert r["decision"] == "wake"
    # 失敗が続いても抑止窓内は再起床しない
    r = d.evaluate(_config("live"), state, 1900, fn)
    assert r["decision"] == "silent"
    assert r["results"][0].get("suppressed")
    # 抑止窓を過ぎれば再起床する
    r = d.evaluate(_config("live"), state, 1600 + 1801, fn)
    assert r["decision"] == "wake"


def test_ci_flip_does_not_wake():
    prev = {"head": "a", "ci": ["build:completed:success"]}
    cur = {"head": "a", "ci": ["build:in_progress:None"]}
    assert d.diff_reasons(prev, cur) == []


def test_safety_wake_phase_aligned():
    config = _config("shadow")
    config["targets"] = [{"id": "t1", "kind": "pr"},
                         {"id": "t2", "kind": "pr"}]
    state = {}
    fn = {"t1": lambda t, now, ts: {"head": "a"},
          "t2": lambda t, now, ts: {"head": "a"}}
    # 初回観測の時刻がずれても、スロット境界で同時起床する
    d.evaluate(config, state, 1000, fn)
    state.pop("t2")
    d.evaluate(config, state, 5000, fn)
    r = d.evaluate(config, state, 21600 + 60, fn)
    assert all("safety periodic wake" in x["reasons"]
               for x in r["results"])
    r = d.evaluate(config, state, 21600 + 360, fn)
    assert all(x["would_wake"] is False for x in r["results"])
