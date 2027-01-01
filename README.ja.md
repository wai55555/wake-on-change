# wake-on-change

変化があるかどうかを見るためだけに、タイマーで Muse エージェントを
起こすのをやめるための道具です。`wake-on-change` は Muse の **hook**
から状態（GitHub PR の head・base、dispatch 状態）を poll する小さな
検知スクリプトで、実際に変化があったときだけエージェントを起こします。

想定利用者は、定期監視サイクル（PRレビューループ、dispatch 回収など）を
回していて、「変化なし」のサイクルにもエージェントトークンを払っている
Muse ユーザーです。この置き換えが成立するのは、知る限り Muse です。
常駐 VM・シェル・cron・hook が開かれていて、スクリプトが静かに poll し、
変化時だけ常駐エージェントを起こせます。他の常時稼働エージェントも
裏側作業でトークンを消費しますが、起床は製品側の制御で、ユーザー側の
hook で置き換える口がありません。

## 仕組み

- hook が数分ごとに `detector.py cycle` を poll します。スクリプトは
  stdlib のみの Python で秘密情報を持たず、`silent` か `wake` を返します。
- silent な poll はエージェントトークンを一切消費しません。推論自体が
  起きません。
- `wake` のとき、エージェントは既存の監視サイクルをそのまま実行し、
  `python3 detector.py ack --target <id>` で処理済みを進めます。
  ack するまで起床条件は残り（at-least-once）、重複起床は抑止窓で防ぎます。
- ack は起床原因になった snapshot までしか acked 基準を進めません。
  エージェント処理中に観測した変化は未処理のまま残り、次の poll で
  改めて起床します。起床記録が無い ack（live 切替直後の初期 ack など）は
  現在の観測を基準にします。
- 定期安全起床（既定6時間、全対象で位相一致）と取得連続失敗の閾値
  （既定3回、同じ抑止窓を通す）が、検知スクリプトの無言死や信号の
  取りこぼしを拾います。

## 信号

- `discover` 対象：未知の public open PR の出現と、既知の
  active/converged PR の open 一覧からの消失（遷移のみ。private や
  古い行で毎 poll 起床しないため）。
- `pr` 対象：複合信号。head SHA、base SHA（base へのマージでは head が
  動かないことがある）、PR state と PR コメント・レビュー新規到着
  （public repo、未認証API、作者・bot を含む全投稿）、任意で
  pi-web-dispatch の dispatch 状態遷移と滞留。
- CI 結論は snapshot に記録しますが起床理由にはしません。往復フリップで
  誤起床したためです（shadow 実測）。

## まず shadow

最初は `"mode": "shadow"` で回します。起床させず would-wake 判定を
`shadow_log.jsonl` に記録する間に、既存の定期ジョブはそのまま稼働させ、
代表的な期間で実績と突き合わせます。取りこぼしが無ければ
`"mode": "live"` にし、対象ごとに ack を初期化して、置き換えたジョブを
無効化します（削除せず、戻し経路と起床時手順書として残す）。

detector は shadow・live のどちらでも毎 poll、snapshot 全体を1行の
JSON として `shadow_log.jsonl` に追記します。ファイルは増え続けますが
detector は読み戻さないため、いつ削除・ローテーションしても安全です。
検知状態は `state.json` にあります。

作者の24時間 shadow（poll 206回）では、head 移動18回・新規PR 3件・
merge・dispatch 終端のすべてを検知し、新規PRは作成から約76秒で
拾いました。live にしなかった対象もあります。未認証 GitHub API 経由の
public PR は poll の34%が HTTP 403 でした。その失敗率の経路は
live 可とは言えません。認証するか、より安い信号経路に替えるか、
poll 頻度を分離してから再 shadow してください。

## セットアップ（Muse）

1. `detector.py` と `config.example.json`（`config.json` に改名）を
   Muse ワークスペースの任意のディレクトリ（例
   `~/workspace/token-watch/`）へ置き、対象と閾値を編集します。
   `config.json`・`state.json`・`shadow_log.jsonl` は実行時状態なので
   git に入れません（同梱 `.gitignore` はホワイトリスト形式）。
   不正な設定値（未知の `mode` や `safety_interval_secs` <= 0 など）は
   無言で動かず非ゼロ終了とエラー理由で失敗します。未知キーは警告のみです。
2. detector を実行して `wake` で起こす hook を作り
   （`examples/gh-watch-detector.sh` 参照）、監視サイクルの担当
   チャットへ配信します。複数の hook で1つの config を共有する
   場合は、`--target <id>` か `--exclude-target <id>`（繰り返し可）
   で各 hook の対象を絞り、他 hook の対象の変化で誤ったチャットが
   起床しないようにしてください。
3. hook の prompt には、起床した対象の既存サイクル実行と ack を
   明記します。PR が merge/close したら同じサイクルで
   `config.json` から対象を外してください。残すと base 移動等で
   起床し続けます。
4. shadow、突き合わせ、live 切替は上記のとおりです。

private repo は、HTTP で公開したローカル clone の refs を読みます
（`hfs_base`＋`repo_dir`、任意で `hfs_proxy`）。GitHub 認証情報は
要りません。[pi-web-dispatch](https://github.com/wai55555/pi-web-dispatch)
の dispatch 状態は任意依存で、`pi_dispatch_dir` と対象ごとの
`project` を設定するか、両方省略してください。

## 汎用核について

差分・ack・抑止の核は Muse 専用ではなく、cron で LLM を起こす
使い方も他所にあります。ただし、変化監視のためだけにタイマーで LLM を
起こす形は、記憶・ファイル・共有トークン枠を持つ常駐エージェントの
外ではレアケースです。そのため本ツールは Muse 用として出します。
他製品に hook 相当が来れば、核はそのまま移植できます。

## テスト

`test_detector.py` 19件：既知リスト解析、消失遷移、base 移動検知、
滞留、shadow/live/ack/抑止、ack の起床 snapshot 固定と初期 ack、
失敗閾値と失敗起床の抑止、ci フリップ無起床、安全起床の位相一致、
設定検証、API 部分結果ガード、lock 競合時の挙動。pytest でも、
関数直接実行でも回ります。

MIT ライセンス。
