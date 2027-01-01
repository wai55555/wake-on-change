import contextlib
import io
import json
import pathlib
import tempfile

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


def test_ack_does_not_absorb_changes_seen_before_ack():
    cfg = _config("live")
    state = {"t1": {"acked": {"head": "A"}}}
    head = {"value": "A"}
    fn = {"t1": lambda t, now, ts: {"head": head["value"]}}
    r = d.evaluate(cfg, state, 1000, fn)
    assert r["decision"] == "silent"
    # A -> B で起床し、起床時 snapshot B を保持する
    head["value"] = "B"
    r = d.evaluate(cfg, state, 1300, fn)
    assert r["decision"] == "wake"
    assert state["t1"]["pending_wake"]["snapshot"] == {"head": "B"}
    # 処理中に B -> C。抑止窓内なので起床しないが C を observed に記録
    head["value"] = "C"
    r = d.evaluate(cfg, state, 1600, fn)
    assert r["decision"] == "silent"
    assert r["results"][0].get("suppressed")
    assert state["t1"]["pending_wake"]["snapshot"] == {"head": "B"}
    # ack は起床時 B までしか進めず、C を吸収しない
    d.apply_ack(cfg, state, "t1", 1700)
    assert state["t1"]["acked"] == {"head": "B"}
    assert "pending_wake" not in state["t1"]
    # 次の poll で未処理 C により再起床する
    r = d.evaluate(cfg, state, 1900, fn)
    assert r["decision"] == "wake"
    assert any("head:" in x and "B -> C" in x
               for x in r["results"][0]["reasons"])


def test_ack_without_pending_wake_baselines_current():
    cfg = _config("live")
    state = {"t1": {"observed": {"head": "B"}}}
    d.apply_ack(cfg, state, "t1", 2000)
    assert state["t1"]["acked"] == {"head": "B"}
    assert state["t1"]["acked_at"] == 2000


def test_config_validation_rejects_mode_typo_and_zero_safety():
    bad_mode = _config("shadow")
    bad_mode["mode"] = "Live"
    try:
        d.validate_config(bad_mode)
        raise AssertionError("mode typo was accepted")
    except d.ConfigError as e:
        assert any("mode" in x for x in e.errors)
    bad_safety = _config("shadow")
    bad_safety["safety_interval_secs"] = 0
    try:
        d.validate_config(bad_safety)
        raise AssertionError("safety_interval_secs=0 was accepted")
    except d.ConfigError as e:
        assert any("safety_interval_secs" in x for x in e.errors)
    try:
        d.evaluate(bad_mode, {}, 1000, {"t1": lambda *a: {"head": "A"}})
        raise AssertionError("evaluate accepted mode typo")
    except d.ConfigError:
        pass


def test_main_config_error_is_nonzero_and_explicit():
    old = (d.CONFIG_PATH, d.STATE_PATH, d.LOG_PATH, d.LOCK_PATH)
    try:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td)
            d.CONFIG_PATH = p / "config.json"
            d.STATE_PATH = p / "state.json"
            d.LOG_PATH = p / "shadow_log.jsonl"
            d.LOCK_PATH = p / "detector.lock"
            cases = [
                ({**_config("shadow"), "mode": "Live"}, "mode"),
                ({**_config("shadow"), "safety_interval_secs": 0},
                 "safety_interval_secs"),
            ]
            for bad, needle in cases:
                d.CONFIG_PATH.write_text(json.dumps(bad), encoding="utf-8")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = d.main(["cycle"])
                assert rc != 0
                out = json.loads(buf.getvalue())
                assert out.get("error")
                assert any(needle in x for x in out.get("reasons", []))
                assert "decision" not in out
    finally:
        d.CONFIG_PATH, d.STATE_PATH, d.LOG_PATH, d.LOCK_PATH = old


def test_fetch_open_prs_rejects_incomplete_and_truncated():
    old = d.http_get
    try:
        cases = [
            ({"incomplete_results": True, "total_count": 0, "items": []},
             "incomplete"),
            ({"incomplete_results": False, "total_count": 101,
              "items": [{"repository_url":
                         "https://api.github.com/repos/example/foo",
                         "number": i} for i in range(100)]},
             "truncated"),
        ]
        for payload, needle in cases:
            body = json.dumps(payload).encode()

            def fake_get(url, body=body, **kwargs):
                return 200, body, {}

            d.http_get = fake_get
            try:
                d.fetch_open_prs("example")
                raise AssertionError("partial search result was accepted")
            except RuntimeError as e:
                assert needle in str(e)
    finally:
        d.http_get = old


def test_pr_snapshot_rejects_reviews_page_limit():
    old_ls, old_api = d.ls_remote, d.github_api
    try:
        d.ls_remote = lambda repo, refs: {
            "refs/pull/1/head": "a" * 40,
            "refs/heads/dev": "a" * 40,
            "refs/heads/main": "b" * 40,
        }

        def fake_api(path, etag=None):
            if path == "/repos/example/foo/pulls/1":
                return 200, json.dumps({"state": "open"}).encode(), {}
            if "/comments" in path:
                return 200, b"[]", {}
            if "/reviews" in path:
                items = [{"id": i} for i in range(100)]
                return 200, json.dumps(items).encode(), {}
            raise AssertionError(path)

        d.github_api = fake_api
        target = {"repo": "example/foo", "pr": 1,
                  "head_branch": "dev", "base_branch": "main"}
        try:
            d.pr_snapshot(target, 1000, {})
            raise AssertionError("100-review page was accepted")
        except RuntimeError as e:
            assert "reviews" in str(e) and "page limit" in str(e)
    finally:
        d.ls_remote, d.github_api = old_ls, old_api


def test_ack_and_status_locked_exit_nonzero():
    old_paths = (d.CONFIG_PATH, d.STATE_PATH, d.LOG_PATH, d.LOCK_PATH)
    old_flock = d.fcntl.flock
    try:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td)
            d.CONFIG_PATH = p / "config.json"
            d.STATE_PATH = p / "state.json"
            d.LOG_PATH = p / "shadow_log.jsonl"
            d.LOCK_PATH = p / "detector.lock"
            d.CONFIG_PATH.write_text(json.dumps(_config("live")),
                                     encoding="utf-8")

            def blocked(*args, **kwargs):
                raise BlockingIOError

            d.fcntl.flock = blocked
            for cmd in (["ack", "--target", "t1"], ["status"]):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = d.main(cmd)
                assert rc != 0
                out = json.loads(buf.getvalue())
                assert out.get("error") == "locked"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = d.main(["cycle"])
            assert rc == 0
            assert json.loads(buf.getvalue()).get("skipped") == "locked"
    finally:
        d.CONFIG_PATH, d.STATE_PATH, d.LOG_PATH, d.LOCK_PATH = old_paths
        d.fcntl.flock = old_flock


def test_exclude_target_filters_cycle():
    # main() の対象絞り込み: --target と --exclude-target が cycle に効く
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        cfg = {"mode": "shadow", "targets": [
            {"id": "t1", "kind": "pr"}, {"id": "t2", "kind": "pr"}]}
        (td / "config.json").write_text(json.dumps(cfg))
        orig = (d.CONFIG_PATH, d.STATE_PATH, d.LOG_PATH, d.LOCK_PATH,
                d.pr_snapshot)
        d.CONFIG_PATH = td / "config.json"
        d.STATE_PATH = td / "state.json"
        d.LOG_PATH = td / "shadow_log.jsonl"
        d.LOCK_PATH = td / "detector.lock"
        d.pr_snapshot = lambda t, now, etags: {"head": "a"}
        try:
            for argv, want in (
                    (["cycle", "--exclude-target", "t2", "--dry-run"],
                     ["t1"]),
                    (["cycle", "--target", "t2", "--dry-run"], ["t2"])):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    assert d.main(argv) == 0
                r = json.loads(out.getvalue())
                assert [x["target"] for x in r["results"]] == want
            # 未知 id は無言で無効化せずエラー（typo で除外が効かない防止）
            for argv in (["cycle", "--exclude-target", "nope", "--dry-run"],
                         ["cycle", "--target", "nope", "--dry-run"],
                         ["cycle", "--exclude-target", "t1",
                          "--exclude-target", "t2", "--dry-run"]):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    assert d.main(argv) == 1
                assert "error" in json.loads(out.getvalue())
        finally:
            (d.CONFIG_PATH, d.STATE_PATH, d.LOG_PATH, d.LOCK_PATH,
             d.pr_snapshot) = orig
