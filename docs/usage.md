# gj の使い方

このガイドでは、Rust CLI の `gj-rs` で判断を記録し、現在のコードから理由を調べます。出力は JSON です。以下の大文字の ID（`CANDIDATE_ID` など）は、直前のコマンドが返した値に置き換えてください。

## 1. 初期化する

[README の手順](../README.md#インストール)で `gj-rs` をインストールし、jj リポジトリのルートで実行します。新しい試用リポジトリを作る場合は、空のディレクトリで先に `jj git init` を実行します。

```sh
gj-rs init --actor reviewer
```

初期化すると、ローカル台帳 `.gj/` と、確定に使う `.jj/gj-confirm.token` が作られます。既存の gj 台帳を使う場合は初期化を省きます。トークンは権限者のローカル環境に置き、エージェント入力やログに含めないでください。以下では確定を行うコマンドにだけ `GJ_CONFIRM_TOKEN` を渡します。

## 2. 比較した案と採否を記録する

次は既存 API の維持を選び、簡素化する案を延期する例です。

```sh
gj-rs decide --actor agent   --event-id api-compat-review-001   --conclusion Integrate   --reason '既存クライアントとの互換性を維持する'   --proposal 'A=既存 API を維持する'   --proposal 'B=API を簡素化する'   --author A=agent-a --author B=agent-b   --outcome A=Accept --outcome B=Defer   --item-reason 'A=既存クライアントの変更が不要'   --item-reason 'B=既存クライアントに移行が必要'   --milestone B=next-major
```

- 出力の `judgment` が **候補の ID**、`change` が照会で使う **jj の ChangeId** です。
- 採否は明示します。提案ラベルは英数字・アンダースコア・ハイフンで構成し、1回の判断内で重複させません。複数の案をファイルで渡すときは、`--compared-json` で `compared` 配列を含む JSON を指定できます。ファイル形式は [比較案の例](../demo/mvp1_decision.json) の `compared` を参照してください。判断全体の理由などは CLI の引数で渡します。
- 同じ操作を再送するときは同じ `--event-id` と入力を使います。公開済みなら元の結果が返ります。意図的に入力を変えた新しい判断には別の ID を使います。

## 3. 確定して、コードから判断を読む

候補の内容をレビューしてから、初期化で登録した権限者名で確定します。

```sh
GJ_CONFIRM_TOKEN="$(cat .jj/gj-confirm.token)" \
  gj-rs confirm CANDIDATE_ID --actor reviewer

gj-rs why CHANGE_ID
```

`confirm` は元の候補を残したまま、候補を参照する確定判断を追加します。出力の `judgment` は確定判断の ID です。`why` の `decision.judgments` には候補と確定判断が表示されます。確定判断の `confirmed`、`reason`、`dispositions`、`evidence` を確認してください。適用できる判断が一意なら `decision.state` は `Resolved` です。候補しかない場合や採否を確定できない場合は `Unknown` になります。

`why` と `status` は現在の jj の状態を自動観測し、必要に応じてアンカーや来歴を台帳に追記します。明示的に観測を記録したい場合は `gj-rs observe --rev @` を実行してください。

## 4. 前提の変化と証拠を記録する

判断の前に、依拠するファイルや Python 関数のシグネチャを登録できます。

```sh
gj-rs premise src/api.rs
gj-rs status
```

上のパスはリポジトリに実在するファイルに置き換えます。以後の判断は登録済みの前提を参照し、すでに記録した判断は当時の前提を保持します。Python 関数の場合は `gj-rs premise api.py --ast get_user` でシグネチャを登録できます。この機能には Python 3 と、`gj.astsig` が import できる環境が必要です。

判断と同時に検証コマンドの出力を保存するには `decide` に `--evidence-cmd '実行するコマンド'` を追加します。コマンドはローカルのシェルで実行され、非ゼロ終了では判断を公開しません。出力の `evidence` に ID があれば `gj-rs evidence EVIDENCE_ID` で状態とイベントを確認できます。通常の出力記録は `RecordedOnly` です。

`gj-rs verify` は台帳に保存したオブジェクトの内容ハッシュを照合します。証拠コマンドを再実行する機能は今後の実装項目です。`gj-rs revinfo REVISION_ID` は指定リビジョンの公開集合を確認するときに使います。

## 5. 判断の衝突を記録・解決する

`gj-rs conflicts` は、同じ対象に対する異なる判断を衝突候補として表示します。実際に両立しないことを確認したら、確定済みの判断 ID を使って記録します。

```sh
GJ_CONFIRM_TOKEN="$(cat .jj/gj-confirm.token)" \
  gj-rs conflict --actor reviewer \
    --participants A_JUDGMENT_ID,B_JUDGMENT_ID \
    --kind LogicalContradiction
```

出力の `conflict` を使って、解決の理由を新しい判断として記録します。

```sh
gj-rs decide --actor reviewer --conflict CONFLICT_ID \
  --level Level2 --conclusion Accept --reason '互換性を維持するため A を選ぶ'

GJ_CONFIRM_TOKEN="$(cat .jj/gj-confirm.token)" \
  gj-rs confirm RESOLUTION_CANDIDATE_ID --actor reviewer

GJ_CONFIRM_TOKEN="$(cat .jj/gj-confirm.token)" \
  gj-rs resolves --actor reviewer --judgment CONFIRMED_RESOLUTION_ID \
    --conflict CONFLICT_ID --selected A_JUDGMENT_ID

gj-rs why CHANGE_ID
```

解決が適用されると、`why` の `conflicts` に `state: "resolved"` と解決理由が表示されます。判断を覆す根拠がある場合は、確定済み判断同士の `defeats --from J --to J` を権限者が別途記録できます。`GoalTradeoff` の緊張関係は、対象にした確定判断を `acknowledges` に渡して記録します。
