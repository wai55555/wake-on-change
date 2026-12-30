#!/usr/bin/env python3
"""wake-on-change: GitHub PR 監視の検知スクリプト（hook から呼ばれる）。

cron で定期起床してエージェントが「変化あるか」を見に行く形を置き換える。
このスクリプトは状態だけを見て、変化があったときだけ wake 判定を返す。
レビュー・登録・台帳更新などの判断は起床したエージェントが従来手順で行う。

対象は2種:
- discover: public open PR 全件（検索API、認証不要）と既知PRリストの突き合わせ。
  未知PRの出現、active/converged PR の open 一覧からの消失で起床。
- pr: PR単位。複合信号のいずれかが変わったら起床。
  head SHA / base SHA（dev→main マージでは head が動かないため必須）/
  PR state（publicのみAPI）/ 対象プロジェクトの dispatch 状態遷移と滞留 /
  外部レビュー新規到着（publicのみ）/ CI 結論（publicのみ）。

mode:
- shadow: 起床させない。判定を shadow_log.jsonl に記録するだけ。
  「起こしたはず」の判定は前回観測との差分で出す（cron 実績との突き合わせ用）。
- live: ack（処理済み状態）との差分で起床する。エージェントがサイクル完了時に
  `detector.py ack --target <id>` を実行して ack を現在状態へ進めるまで
  起床条件は残る（at-least-once）。重複起床は抑止窓で防ぐ。

取得失敗は「変化なし」と区別し、連続失敗が閾値を超えたら起床条件にする
（スクリプトの無言死対策）。定期安全起床（safety_interval_secs）も持つ。

秘密情報は持たない。public は未認証API／git ls-remote、private は
ローカル clone の refs を HTTP で公開する経路（任意）、dispatch 状態は
pi-web-dispatch のローカル台帳（任意依存）を読む。
"""
import argparse
import fcntl
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state.json"
LOG_PATH = HERE / "shadow_log.jsonl"
LOCK_PATH = HERE / "detector.lock"
# pi-web-dispatch 連携は任意依存。config の pi_dispatch_dir で指す
PI_DISPATCH_DIR = None

TERMINAL_LIKE = ("closed", "cancelled", "abandoned", "steered",
                 "replied", "blocked")


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json_atomic(path, obj):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(path)


def http_get(url, timeout=15, proxy=None, headers=None):
    """(status, body_bytes, headers) を返す。HTTPエラーも status で返す。"""
    req = urllib.request.Request(url, headers=headers or {})
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        opener = urllib.request.build_opener()  # 環境のプロキシ設定を使う
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers or {})


# ---------- discover ----------

KNOWN_ROW = re.compile(
    r"^\|\s*([\w.\-]+/[\w.\-]+)\s*\|\s*#(\d+)\s*\|\s*([\w\-]+)\s*\|")


def parse_known_prs(text):
    """既知PRリストの表から {(repo, number): state} を返す。後勝ち。"""
    known = {}
    for line in text.splitlines():
        m = KNOWN_ROW.match(line)
        if m:
            known[(m.group(1), int(m.group(2)))] = m.group(3)
    return known


def fetch_open_prs(owner):
    q = urllib.parse.quote(f"type:pr state:open user:{owner}")
    url = f"https://api.github.com/search/issues?q={q}&per_page=100"
    status, body, _ = http_get(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "wake-on-change"})
    if status != 200:
        raise RuntimeError(f"search API status {status}")
    data = json.loads(body)
    out = []
    for item in data.get("items", []):
        repo = item["repository_url"].split("/repos/", 1)[1]
        out.append((repo, item["number"]))
    return sorted(out)


def discover_snapshot(target, fetch_fn=fetch_open_prs):
    known = parse_known_prs(
        Path(target["known_prs_path"]).expanduser().read_text(
            encoding="utf-8"))
    open_prs = fetch_fn(target["owner"])
    open_set = set(open_prs)
    unknown = sorted(f"{r}#{n}" for (r, n) in open_prs
                     if (r, n) not in known)
    disappeared = sorted(
        f"{r}#{n}" for (r, n), st in known.items()
        if st in ("active", "converged") and (r, n) not in open_set)
    return {"open": [f"{r}#{n}" for r, n in open_prs],
            "unknown": unknown, "disappeared": disappeared}


def discover_reasons(prev, cur):
    reasons = []
    if cur["unknown"]:
        reasons.append(f"unknown PR: {', '.join(cur['unknown'])}")
    # 消失は「前回 open 一覧に居たものが消えた」遷移だけを起床理由にする。
    # 既知リストの active には private repo（未認証検索に現れない）と
    # 状態未更新の古い行が混ざっており、単に一覧に無いことを理由にすると
    # 恒常的に起床し続ける。検知開始前に消えた分は安全起床時の
    # エージェント手順（従来の discover 手順）で拾う。
    prev_open = set((prev or {}).get("open") or [])
    gone = [x for x in cur["disappeared"] if x in prev_open]
    if gone:
        reasons.append(f"disappeared active PR: {', '.join(gone)}")
    return reasons


# ---------- PR 単位 ----------

def hfs_ref(hfs_base, repo_dir, ref, proxy=None):
    """HTTP 公開された clone の loose ref を読む。無ければ packed-refs。"""
    url = f"{hfs_base.rstrip('/')}/{repo_dir}/.git/refs/{ref}"
    status, body, _ = http_get(url, timeout=10, proxy=proxy)
    if status == 200:
        text = body.decode("utf-8", "replace").strip()
        if re.fullmatch(r"[0-9a-f]{40}", text):
            return text
        raise RuntimeError(f"unexpected ref content at {url}")
    if status != 404:
        raise RuntimeError(f"HFS ref {url} status {status}")
    status, body, _ = http_get(
        f"{hfs_base.rstrip('/')}/{repo_dir}/.git/packed-refs",
        timeout=15, proxy=proxy)
    if status != 200:
        raise RuntimeError(f"HFS packed-refs status {status}")
    want = f"refs/{ref}"
    for line in body.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == want:
            return parts[0]
    return None


def ls_remote(repo, refs):
    out = subprocess.run(
        ["git", "ls-remote", f"https://github.com/{repo}.git", *refs],
        capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError(f"ls-remote failed: {out.stderr.strip()[:200]}")
    result = {}
    for line in out.stdout.splitlines():
        sha, ref = line.split("\t", 1)
        result[ref] = sha
    return result


def github_api(path, etag=None):
    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": "wake-on-change"}
    if etag:
        headers["If-None-Match"] = etag
    status, body, resp_headers = http_get(
        f"https://api.github.com{path}", headers=headers)
    return status, body, resp_headers


def dispatch_summary(project, now, queued_stall_secs, sent_stall_secs,
                     states=None):
    """対象プロジェクトの dispatch 状態要約（変化検知用スナップショット）。"""
    if states is None:
        sys.path.insert(0, str(PI_DISPATCH_DIR))
        import pi_dispatch as pd
        states = pd.derive_states(pd.read_ledger())
    mine = [s for s in states.values() if s.get("project") == project]
    active = sorted(f"{s['dispatch_id']}:{s['state']}" for s in mine
                    if s["state"] not in TERMINAL_LIKE)
    terminal = sorted(
        (s for s in mine if s["state"] in TERMINAL_LIKE),
        key=lambda s: s.get("state_ts") or 0)[-20:]
    stalled = []
    for s in mine:
        age = now - (s.get("state_ts") or now)
        if s["state"] == "queued" and age > queued_stall_secs:
            stalled.append(f"{s['dispatch_id']}:queued:{int(age)}s")
        elif s["state"] in ("sent", "unknown") and age > sent_stall_secs:
            stalled.append(f"{s['dispatch_id']}:{s['state']}:{int(age)}s")
    return {"active": active,
            "terminal_recent": [f"{s['dispatch_id']}:{s['state']}"
                                for s in terminal],
            "stalled": sorted(stalled)}


def pr_snapshot(target, now, etags):
    head_branch = target["head_branch"]
    base_branch = target["base_branch"]
    if target.get("private"):
        hfs_base = target["hfs_base"]
        repo_dir = target["repo_dir"]
        proxy = target.get("hfs_proxy")
        snap = {
            "head": hfs_ref(hfs_base, repo_dir, f"heads/{head_branch}", proxy),
            "origin_head": hfs_ref(hfs_base, repo_dir,
                                   f"remotes/origin/{head_branch}", proxy),
            "base": hfs_ref(hfs_base, repo_dir, f"heads/{base_branch}", proxy),
            "origin_base": hfs_ref(hfs_base, repo_dir,
                                   f"remotes/origin/{base_branch}", proxy),
            "pr_state": None,  # private は base 移動を信号に agent が判定
            "external_latest": None,
            "ci": None,
        }
    else:
        repo = target["repo"]
        number = target["pr"]
        refs = ls_remote(repo, [f"refs/heads/{head_branch}",
                                f"refs/heads/{base_branch}",
                                f"refs/pull/{number}/head"])
        snap = {
            "head": refs.get(f"refs/pull/{number}/head"),
            "origin_head": refs.get(f"refs/heads/{head_branch}"),
            "base": refs.get(f"refs/heads/{base_branch}"),
            "origin_base": refs.get(f"refs/heads/{base_branch}"),
        }
        status, body, hdrs = github_api(f"/repos/{repo}/pulls/{number}")
        if status != 200:
            raise RuntimeError(f"pulls API status {status}")
        pr = json.loads(body)
        snap["pr_state"] = ("merged" if pr.get("merged_at")
                            else pr.get("state"))
        # 外部レビュー新規到着：issue comments + reviews の最新ID
        latest = []
        for path in (f"/repos/{repo}/issues/{number}/comments?per_page=1"
                     "&sort=created&direction=desc",
                     f"/repos/{repo}/pulls/{number}/reviews?per_page=100"):
            key = path.split("?")[0]
            status, body, hdrs = github_api(path, etag=etags.get(key))
            if status == 304:
                latest.append(etags.get(key + ":value"))
                continue
            if status != 200:
                raise RuntimeError(f"API {key} status {status}")
            etags[key] = hdrs.get("ETag")
            items = json.loads(body)
            value = items[-1]["id"] if items else None
            etags[key + ":value"] = value
            latest.append(value)
        snap["external_latest"] = latest
        # CI 結論（head に対する check-runs の要約）
        if snap["head"]:
            status, body, _ = github_api(
                f"/repos/{repo}/commits/{snap['head']}/check-runs"
                "?per_page=100")
            if status == 200:
                runs = json.loads(body).get("check_runs", [])
                snap["ci"] = sorted(
                    f"{r['name']}:{r['status']}:{r.get('conclusion')}"
                    for r in runs)
            else:
                snap["ci"] = None
        else:
            snap["ci"] = None
    if target.get("project") and PI_DISPATCH_DIR:
        snap["dispatch"] = dispatch_summary(
            target["project"], now,
            target.get("queued_stall_secs", 1800),
            target.get("sent_stall_secs", 5400))
    else:
        snap["dispatch"] = {"active": [], "terminal_recent": [],
                            "stalled": []}
    return snap


def diff_reasons(prev, cur, path=""):
    reasons = []
    if prev is None:
        return reasons
    for key in sorted(set(prev) | set(cur)):
        p, c = prev.get(key), cur.get(key)
        label = f"{path}{key}"
        if isinstance(p, dict) and isinstance(c, dict):
            reasons.extend(diff_reasons(p, c, label + "."))
        elif p != c:
            if key == "ci":
                # CI 結論は往復フリップで誤起床したため起床理由にしない
                # （shadow 実測。snapshot には残る）
                continue
            # stalled は経過秒が毎回変わるため、対象 dispatch の増減だけ見る
            if key == "stalled":
                p_ids = {x.split(":")[0] for x in (p or [])}
                c_ids = {x.split(":")[0] for x in (c or [])}
                if p_ids != c_ids:
                    reasons.append(f"{label}: {sorted(c_ids)}")
                continue
            reasons.append(f"{label}: {p} -> {c}")
    return reasons


# ---------- 本体 ----------

def evaluate(config, state, now, snapshot_fns=None):
    """1サイクル評価。state を更新し、結果 dict を返す（保存は呼び出し側）。"""
    mode = config.get("mode", "shadow")
    results = []
    for target in config["targets"]:
        tid = target["id"]
        tstate = state.setdefault(tid, {})
        entry = {"target": tid, "kind": target["kind"]}
        try:
            if snapshot_fns and tid in snapshot_fns:
                cur = snapshot_fns[tid](target, now, tstate)
            elif target["kind"] == "discover":
                cur = discover_snapshot(target)
            else:
                etags = tstate.setdefault("etags", {})
                cur = pr_snapshot(target, now, etags)
        except Exception as e:
            tstate["consecutive_failures"] = \
                tstate.get("consecutive_failures", 0) + 1
            entry["error"] = f"{type(e).__name__}: {e}"
            entry["consecutive_failures"] = tstate["consecutive_failures"]
            threshold = config.get("failure_wake_threshold", 3)
            failure_reasons = (
                [f"fetch failure x{tstate['consecutive_failures']}"]
                if tstate["consecutive_failures"] >= threshold else [])
            # 失敗起床も変化起床と同じ抑止窓を通す。迂回すると取得失敗が
            # 続く間 poll ごとに起床し続ける（shadow 実測）
            suppress = config.get("suppress_window_secs", 1800)
            last_wake = tstate.get("last_wake_at")
            if failure_reasons and last_wake is not None \
                    and now - last_wake < suppress:
                entry["would_wake"] = False
                entry["reasons"] = []
                entry["suppressed"] = failure_reasons
            else:
                entry["would_wake"] = bool(failure_reasons)
                entry["reasons"] = failure_reasons
                if failure_reasons:
                    tstate["last_wake_at"] = now
            results.append(entry)
            continue
        tstate["consecutive_failures"] = 0
        prev_observed = tstate.get("observed")
        if target["kind"] == "discover":
            reasons = discover_reasons(prev_observed, cur)
            # 未知・消失が解消されるまで毎回 would_wake になるのは正しい
            # （live では ack まで起床条件が残る）。shadow ログでは
            # 前回と同じ理由の繰り返しを区別できるよう changed も出す。
            entry["changed"] = prev_observed != cur
        else:
            reasons = diff_reasons(prev_observed, cur)
            if prev_observed is None:
                reasons = []
            # 滞留は初回観測時点でも起床理由になる
            stalled = cur.get("dispatch", {}).get("stalled") or []
            prev_stalled = (prev_observed or {}).get(
                "dispatch", {}).get("stalled") or []
            prev_ids = {x.split(":")[0] for x in prev_stalled}
            new_stalled = [x for x in stalled
                           if x.split(":")[0] not in prev_ids]
            for x in new_stalled:
                r = f"dispatch.stalled: {x}"
                if not any(r.split(":")[0] in old for old in reasons):
                    reasons.append(r)
            entry["changed"] = bool(reasons)
        # 安全起床。位相は対象ごとの初回観測ではなく epoch スロットに揃え、
        # 全対象が同じ poll で起床するようにする（位相ずれで6時間ごとに
        # 最大2回へ分離していた。shadow 実測）
        safety = config.get("safety_interval_secs", 21600)
        slot = int(now // safety)
        if "safety_slot" not in tstate:
            tstate["safety_slot"] = slot
        elif prev_observed is not None and slot != tstate["safety_slot"]:
            reasons.append("safety periodic wake")
            tstate["safety_slot"] = slot
            tstate["last_safety_at"] = now
        tstate.setdefault("first_seen_at", now)
        tstate["observed"] = cur
        tstate["observed_at"] = now
        entry["snapshot"] = cur
        entry["reasons"] = reasons
        if mode == "live":
            acked = tstate.get("acked")
            if target["kind"] == "discover":
                live_reasons = discover_reasons(acked, cur)
            else:
                live_reasons = diff_reasons(acked, cur)
            if any("safety" in r for r in reasons):
                live_reasons.append("safety periodic wake")
            suppress = config.get("suppress_window_secs", 1800)
            last_wake = tstate.get("last_wake_at")
            if live_reasons and last_wake is not None \
                    and now - last_wake < suppress:
                entry["would_wake"] = False
                entry["suppressed"] = live_reasons
            else:
                entry["would_wake"] = bool(live_reasons)
                entry["reasons"] = live_reasons
                if live_reasons:
                    tstate["last_wake_at"] = now
        else:
            entry["would_wake"] = bool(reasons)
        results.append(entry)
    wake = mode == "live" and any(r["would_wake"] for r in results)
    return {"mode": mode, "decision": "wake" if wake else "silent",
            "ts": now, "results": results}


def append_log(entry):
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("command", nargs="?", default="cycle",
                    choices=["cycle", "ack", "status"])
    ap.add_argument("--target")
    ap.add_argument("--dry-run", action="store_true",
                    help="状態・ログを書かない")
    args = ap.parse_args(argv)

    config = load_json(CONFIG_PATH, None)
    global PI_DISPATCH_DIR
    if config and config.get("pi_dispatch_dir"):
        PI_DISPATCH_DIR = Path(config["pi_dispatch_dir"]).expanduser()
    if config is None:
        print(json.dumps({"decision": "silent",
                          "error": "config.json missing"}))
        return 1
    with open(LOCK_PATH, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"decision": "silent", "skipped": "locked"}))
            return 0
        state = load_json(STATE_PATH, {})
        if args.command == "ack":
            if not args.target or args.target not in state:
                print(json.dumps({"error": "unknown target"}))
                return 1
            tstate = state[args.target]
            tstate["acked"] = tstate.get("observed")
            tstate["acked_at"] = time.time()
            tstate["last_safety_at"] = time.time()
            safety = config.get("safety_interval_secs", 21600)
            tstate["safety_slot"] = int(time.time() // safety)
            save_json_atomic(STATE_PATH, state)
            print(json.dumps({"acked": args.target}))
            return 0
        if args.command == "status":
            print(json.dumps({"mode": config.get("mode"),
                              "targets": {
                                  t["id"]: {
                                      k: state.get(t["id"], {}).get(k)
                                      for k in ("observed_at",
                                                "consecutive_failures",
                                                "last_wake_at",
                                                "acked_at")}
                                  for t in config["targets"]}},
                             ensure_ascii=False))
            return 0
        result = evaluate(config, state, time.time())
        if not args.dry_run:
            save_json_atomic(STATE_PATH, state)
            append_log(result)
        # hook へは要約だけ返す（snapshot 全体はログ側）
        summary = {"mode": result["mode"], "decision": result["decision"],
                   "results": [{k: r.get(k) for k in
                                ("target", "kind", "would_wake", "reasons",
                                 "error", "changed", "suppressed")
                                if r.get(k) not in (None, [], False)}
                               for r in result["results"]]}
        print(json.dumps(summary, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    sys.exit(main())
