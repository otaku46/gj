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

### 構造化入力（`decide --from`）

エージェントやレビュー処理の出力をそのまま記録するときは、判断要求を JSON ファイルにして一回の呼び出しで渡せます。

```sh
gj-rs decide --from request.json
```

`request.json` の意味上の必須項目は `source`・`target`・`conclusion`・`reason` です。`target` には `"current"` または SubjectRef オブジェクトを指定でき、`compared` には識別子・採否・理由を持つ案の配列を任意で入れられます。`source` と `event_id` を持つ連携入力は同じ内容の再送で同じ判断 ID と公開リビジョンを返し、同じキーで異なる入力は拒否されます。`--from` と他の decide オプション（`--actor` を除く）を併用すると、どちらを採るか推測せず書き込み前に拒否されます。`scope` や `premises` を省略した場合は Unknown として記録され、明示的な空集合とは区別されます。`compared` を使う場合は `attempt` に記録済みの Attempt ID を指定でき、各案の `dispositions` から `why` で Attempt をたどれます。`attempt` は新しく作られる Proposal の `attempt` 欄に刻まれる明示的な由来結合です。Attempt ID（または一意な prefix）として公開時のビューで解決され、完全な ID が保存されます — 存在しない ID・別種別のレコード ID・空文字列は拒否されます（`--from` では非文字列の `attempt` 値も拒否）。`--event-id` を使う再送では `attempt` も入力ダイジェストに含まれるため、同じイベント ID で Attempt だけを変えた再送は拒否されます。

`compared` の各項目には `proposal` を加えられます。値は既存の Proposal ID（または一意な prefix）で、その場合は統合時に新しい Proposal を作らず、記録済みの案をそのまま Disposition に使います。提案者・開始 cut・Attempt・証拠への参照は元の Proposal が保持するため、別々の変更で作業した案を統合しても由来が失われません。このとき `summary`/`proposer` の入力値は使われず、`label` は応答の対応付けにだけ使われます。`proposal` を省略した項目は従来どおり統合時の cut で新規 Proposal が作られます。同じ Proposal を指す項目を複数置くこと（完全 ID と一意な prefix の併用など）は、公開前に `duplicate proposal in compared` で拒否されます。再送時のレシート応答でも `proposals` のキーは入力時の label を保持します。

### 並列作業の試行を記録する（`attempt`）

複数エージェントや別セッションが並行して行った作業を、開始時点の CutRef と成果（Proposal・ChangeAnchor・EvidenceCapsule）とともに記録します。

```sh
gj-rs attempt --purpose 'パーサ案の統合' \
  --start-cut start_cut.json \
  --result proposal=PROPOSAL_ID \
  --result change=current \
  --result evidence=EVIDENCE_ID \
  --requirement REQUIREMENT_ID_PREFIX \
  --event-id attempt-001 --source integrator
```

- `--start-cut` は CutRef 4座標（`ledger_revision`/`operation`/`context`/`ruleset`）を持つ JSON ファイルです。省略時は呼び出し時点の cut を自動捕捉します。
- `--result KIND=REF` は `proposal`（Proposal ID）・`change`（ChangeAnchor ID または `current`）・`evidence`（EvidenceCapsule ID）を繰り返し指定でき、それぞれ独立した `AttemptResult` として公開されます。
- `--event-id`/`--source` による再送は、観測や書き込みの前に判定され、同じ入力なら同じ Attempt ID とリビジョンが `replayed: true` で返ります。同じキーで異なる入力は拒否されます。
- attempt は独立追記なので、公開時の親は台帳が選びます。複数の attempt を並行して呼び出しても、呼び出し側が親を取り直したり再送したりせずに両方が公開されます。
- `why` の各 `dispositions` 項目は `proposal`・`proposer`・`actor`・`attempt`・`start_cut`・`evidence`・`outcome`・`reason`・`milestone` を返します。`attempt` は Proposal 自身の `attempt` 欄を優先します — `decide --proposal` に `--attempt ATTEMPT_ID`（`--from` では `attempt` キー）を渡すと、Proposal 作成時に起点 Attempt が明示的に結び付きます。`attempt` 欄が無い Proposal は、それを参照する `AttemptResult` が**ただ一つの Attempt** を指す場合に限り解決します。公開順は由来を決められないため、統合 Attempt など複数の Attempt が同じ Proposal を参照する場合は attempt を推測せず出しません（`start_cut` は Proposal 自身の開始 cut にフォールバック）。`start_cut` は解決した Attempt の作業起点、`evidence` は同じ Attempt に記録された証拠カプセル ID です。判断自体には `confirmed_by`（確定した主体）も出ます。

並列作業の典型的な流れは次のとおりです。同じ開始 CutRef から別々の変更で作業し、各作業の Attempt を並行して記録し、最後に `decide --from` 一回で採否を確定します。

```sh
# 1. 共通の開始 cut を確定（例: ベースの decide の evaluation_cut）
# 2. worker A/B: 別変更で作業し、まず Attempt を開いて AttemptId を得る
gj-rs attempt --purpose 'worker A outcome' --start-cut cut0.json \
  --result change=current --event-id attw-A-open --source worker-a
# ATT_A=$(上の出力の attempt)
# 3. worker A: decide --proposal ... --attempt ATT_A → Proposal PA
#    （attempt が Proposal.attempt に刻まれ、由来が公開時に確定する）
#    証拠 EA も同じ変更で記録
# 4. 結果の AttemptResult を並行して取り込み（親の再取得は不要）
gj-rs attempt --purpose 'worker A outcome' --start-cut cut0.json \
  --result proposal=PA --result change=A_ANCHOR --result evidence=EA \
  --event-id att-A --source worker-a &
gj-rs attempt --purpose 'worker B outcome' --start-cut cut0.json \
  --result proposal=PB --result change=B_ANCHOR --result evidence=EB \
  --event-id att-B --source worker-b &
wait
# 5. 統合: compared の proposal に既存 ID を渡して一括採否
cat > req.json <<'EOF'
{"source": "integrator", "event_id": "evt-int-1",
 "target": "current", "conclusion": "Integrate",
 "reason": "merge agent-A and agent-B proposals",
 "compared": [
   {"label": "A", "proposal": "PA_PREFIX", "outcome": "Adopted",
    "reason": "compat test evidence supports it"},
   {"label": "B", "proposal": "PB_PREFIX", "outcome": "Deferred",
    "reason": "defer to next major", "milestone": "next-major"}]}
EOF
gj-rs decide --from req.json
# 6. why で各案の Proposal ID・Attempt・開始 cut・証拠・採否を確認
```

## 3. 確定して、コードから判断を読む

候補の内容をレビューしてから、初期化で登録した権限者名で確定します。

```sh
GJ_CONFIRM_TOKEN="$(cat .jj/gj-confirm.token)" \
  gj-rs confirm CANDIDATE_ID --actor reviewer

gj-rs why CHANGE_ID
```

`confirm` は元の候補を残したまま、候補を参照する確定判断を追加します。出力の `judgment` は確定判断の ID です。`why` の `decision.judgments` には候補と確定判断が表示されます。確定判断の `confirmed`、`reason`、`dispositions`、`evidence` を確認してください。適用できる判断が一意なら `decision.state` は `Resolved` です。候補しかない場合や採否を確定できない場合は `Unknown` になります。

`why` と `status` は現在の jj の状態を自動観測し、必要に応じてアンカーや来歴を台帳に追記します。明示的に観測を記録したい場合は `gj-rs observe --rev @` を実行してください。

`why` の観測は一つの (change, commit, operation) 座標にピン留めされます。rev が複数の commit に曖昧一致した場合や revset の解釈・観測が失敗した場合はエラーになります。rev が存在しない場合だけ履歴のみの回答になります：記録済みの判断は表示されますが、別の rev（`@` など）を観測して代用することはなく、`anchor_version: "unknown"` のもとで確定的な結論（`Resolved`/`Verified`）は出ません。ピン留めした観測で解決したアンカーとそのスナップショットがクエリ時点の公開集合で検証され、前提・スコープ・証拠の観測はその commit のツリーに対して行われます。つまり前提ファイルのドリフトや消失は「コミットされたバージョン」の単位で判定され、未コミットの作業コピー変更は `why` に現れません（変更を反映するには `jj st` などでコミットしてください）。ContextSnapshot に封印される観測も同じコミット済みツリーから採られるため、封印時点のダーティな作業コピーが混入することはありません。`--cut` ではカットの operation に実現されたバージョンを選び、一致するアンカーがない場合は `decision.state` を `Unknown` に落として `anchor_version: "unknown"` を返します。rewrite の祖先関係を検証できない場合はアンカーだけを記録し、来歴マッピングを発行せず `rewrite_provenance: "unknown"` を報告します。`why`/`observe` などの照会系コマンドは `jj --ignore-working-copy` で読むため、実行しても jj operation は進みません。

### 固定 CutRef での読み直し（`why --cut`）

判断を確定した時点の切断面を CutRef JSON として保存しておくと、後の編集や判断に左右されず当時の採否と根拠を再現できます。

```sh
# decide / confirm が返す evaluation_cut などの CutRef を保存
gj-rs why CHANGE_ID --cut cut_a.json
```

`--cut` の出力は通常の `why` と同じ導出セクション（`decision`・`conflicts`・`verification` など）に `cut` と `live_availability` を加えたものです。導出は固定観測と固定集合だけから行われ、前提ファイルの変更・証拠ファイルの消失・後続の判断確定では変わりません。現在のファイル取得可否は `live_availability` にだけ現れます。照会の前後で台帳 HEAD と jj operation は進みません。カット封印時に採取された前提・スコープ観測は `ContextSnapshot.observations_commit`（封印時の `@` のコミット）に束縛され、`--cut` の対象バージョンのコミットと一致する場合にだけ再利用されます。`@` と対象が同一 operation の別 change の場合など、ソースが一致しない・バージョンが確定できない場合は、それらの入力は Unknown として報告され、別 change のファイル値で評価されることはありません。固定クエリの導出は台帳の記録だけから行われるため、git/jj オブジェクトが失われても同じ CutRef は同じ結果を返します。選択されたスナップショットのツリーの現在の裏付けは `snapshot_corroboration`（`Corroborated`/`Diverged`/`Unavailable`）に分離して報告され、導出結果には影響しません。

出力形式について: 現在の `why`（`--cut` なし）は従来の JSON 形式を維持し、`--cut` は `cut`/`live_availability`/`impact` を追加した VS-4 寄りの形式を返します。利用側が `--cut` 形式へ移行し終えた時点で、live `why` も同じ形式に揃える予定です。それまでは live 形式を凍結し、`--cut` を新しい照会契約として使ってください。

2つの切断面の差が判断に与える影響を調べるときは `--compare-from` を追加します。

```sh
gj-rs why CHANGE_ID --cut new_cut.json --compare-from old_cut.json
```

`impact` に、変化した前提キー・Scope 属性を起点に、直接参照・置き換え・弁証辺・衝突参加をたどった最短経路が原因ごと・判断ごとに返ります。

## 4. 前提の変化と証拠を記録する

判断の前に、依拠するファイルや Python 関数のシグネチャを登録できます。

```sh
gj-rs premise src/api.rs
gj-rs status
```

上のパスはリポジトリに実在するファイルに置き換えます。以後の判断は登録済みの前提を参照し、すでに記録した判断は当時の前提を保持します。Python 関数の場合は `gj-rs premise api.py --ast get_user` でシグネチャを登録できます。この機能には Python 3 と、`gj.astsig` が import できる環境が必要です。

判断と同時に検証コマンドの出力を保存するには `decide` に `--evidence-cmd '実行するコマンド'` を追加します。`--replayable` を付けると criterion は `exec-argv-v1` 契約（`実行ファイル [引数...]` の空白区切りトークンのみ。シェルメタ文字・`$` 展開・相対パス起動は不可）に適合する場合に限り、ピン留めされた実行ファイルを引数つきで直接実行します（シェルは介在しません）。v0 の認可境界は denylist ではなく**信頼ツールの allowlist**です — コンパイル済みランチャーは子プロセスを exec できるため「ネイティブかどうか」では閉じた依存集合を証明できません。許可されるのはサブプロセスを起動しない単機能ツール（`cat`/`grep`/`echo`/`printenv`/`sort`/`diff` 等のフィルタ・検査系）のみで、shebang 付きスクリプトやそれ以外の実行ファイル（シェル・スクリプト言語・`env`/`xargs`/`make`・任意のコンパイル済みバイナリを含む）は推移的依存を束縛できないため契約外です。契約に適合しない criterion はローカルシェルで実行して記録しますが replay spec を持たず `RecordedOnly` に留まり、`evidence-replay` では再実行できません。非ゼロ終了では判断を公開しません。出力の `evidence` に ID があれば `gj-rs evidence EVIDENCE_ID` で状態とイベントを確認できます。通常の出力記録は `RecordedOnly` です。

`gj-rs verify` は台帳に保存したオブジェクトの内容ハッシュを照合します。証拠コマンドの再実行と検証義務は §7 を参照してください。`gj-rs revinfo REVISION_ID` は指定リビジョンの公開集合を確認するときに使います。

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

## 6. jj の書き換えとコード衝突の来歴

`gj-rs` は同期のたびに jj の op log を辿り、変更を実際に書き換えた各 operation に対して `RewriteRecord` を記録します。amend・rebase・squash・undo は operation の説明と親集合から種別が付き、`why` の `rewrites` セクションで判断が直接リンクか書き換え経由か（`via_rewrite`）を区別できます。split の子は別の ChangeId を持つため自動では対応付けられません。分割元と子の対応が確認できた場合だけ、前後のアンカーを明示して記録します。

```sh
gj-rs rewrite --kind Split --from OLD_ANCHOR_ID --to NEW_ANCHOR_ID --note '確認した分割対応'
```

同じ入力の再送は `replayed: true` と同じレコード ID を返します。

`why` の `realization_trace` は、選択されたアンカーから確認済みの `RewriteRecord` 対応を逆向きに辿った来歴を報告します。レコード自体も読み取り側で検証され、未知の kind や `before == after` のレコードは辺を生まず `missing` に `rewrite-record-invalid` として診断されます（この change の来歴に触れるレコードに限る）。辺は明示的な `RewriteMapping` だけから作られ、各対応はレコードの `sources`/`destinations` への所属、両端の `ChangeAnchor`→`RealizationSnapshot` の座標一致、その対応自身の両端 operation がレコードの `before`/`after` と一致すること（集合への所属だけでは逆方向・交差ペアを排除できないため、N2-R4 で対応ごとの座標一致を要求します）、そして Squash/Split 以外の kind では同一 change 内であることを全て満たす場合に限り辺になります（`gj rewrite` も同じ契約で、全対応が単一の (before, after) ペアを共有することと、`before` が `after` の jj op グラフ上の真の祖先であることを発行時に検証します）。`sources`/`destinations` は独立した集合なので、対応が空のレコードや `source_part`/`destination_part` を持つ part 対応からは辺を作りません。`direct` は選択バージョン自身のアンカーに実現された `RealizationLink`、`inherited` は書き換え対応で到達できるアンカー（squash で取り込まれた別 change のアンカーを含む）のリンク、`rewrites` は実際に辿ったレコード、`missing` は対象外になったアンカーの診断、`excluded` は来歴またはリンク撤回により結論と弁証法フィックスポイントの両方から外された判断の一覧です。Undo レコードは取り消された版へ来歴を遡及伝播しませんが、検証を通った `restore_source` は walk が実際に辿ります。復元版の来歴は復元元の来歴と同一なので、undo の上への後続編集も元の版の判断に `inherited` として到達します。jj の undo は直前のコミットをそのまま復元するため、復元版は同一コミットを持つ別アンカーとして `same_version` に現れますが、undo の来歴が認められるのは Undo レコードが `restore_source` として名指ししたアンカーがある場合だけです。`restore_source` は発行時に、同一 change で同一コミットを実現し、かつその operation が undo operation の jj op グラフ上の祖先であるアンカーとして記録されます（台帳の publish 順は op の前後関係を保証しないため使いません）。undo 後の再観測で同じコミットのアンカーが増えても直接リンクには使えても undo の来歴は証明できず、読み取り側ではさらに、名指しされた復元元アンカーが共通の anchor/snapshot 検証を通り、かつ Undo レコード自身の publish リビジョンより前に publish されていたこと（発行時に存在したパートナーであること）を要求します。`restore_source` を持たない・または検証に落ちるレコードでは `missing` に `undo-restore-unknown` を出し `Resolved` を主張しません。Undo で取り消された版や、選択バージョンへの確認済み経路を持たない版の判断は結論に混ざらず、`missing` に `anchor-undone` / `provenance-unproven` として報告され `excluded` にも列挙されます。jj の split が生んだ子 change は、観測時に jj の op 前後状態から分割由来が確認された場合に限り記録されます。確認は、その op で change が一意に解決し、その op の**全ての親 op で明示的に不在**であること（不在は revset の解決失敗として区別され、分岐や読み取り失敗は不在とみなしません）、op 説明が split であること、分割元 commit の change が解決できることを全て要求します。、`origin_change` に分割元 change を持つ検証済み Split レコード（`destinations` に**分割 op 時点の子アンカー**——レコードの `after` 座標と宛先アンカーの operation が一致し、後からの初観測でも出生座標はずれません。`sources`/`mappings` は空）として記録されます。出生アンカーは既存または同一トランザクションで準備済みの同座標アンカーを再利用するため、split op ちょうどでの初観測でも座標ごとにアンカーは1件だけです。読み取り側でも `origin_change` を持つレコードは rewrite グラフ構築の時点で出生レコードとして共通検証（kind=Split・`origin_change` あり・`sources`/`mappings` 空・`before`/`after` が異なる operation・全 destination が `after` 座標で anchor/snapshot 検証を通る ChangeAnchor）を要求し、検証に落ちるものは `missing` の `rewrite-record-invalid` に診断されるだけで辺を一切作りません（座標の合う sources/mappings を忍ばせても継承は起きません）。検証を通った出生レコードは `origin_splits` の対象になり、正しいレコードの発行抑止にも同じ検証が使われます。同じ operation を観測した無関係な change にはこのレコードは付きません。`why` はこの change のアンカーを `destinations` に持つ未解決の origin レコードを `origin_splits` として報告し、対応箇所が未記録であることを `missing` の `split-correspondence-unknown` で明示します（分割元は確認できるが子への箇所対応は不明、という状態です）。同じ `origin_change` のアンカーを source とし、**その origin レコード自身の `destinations` に含まれるこの change のアンカー**を destination とする有効な `RewriteMapping` 辺（例: 明示的な `gj rewrite`）が存在する場合は対応が解決済みなので、`origin_splits` にも診断にも現れません。`via_rewrite` は各判断の `realization.links` から導出され、`inherited` かつ `via` を持つリンクが1つでもあれば true です（選択版そのものが rewrite の生成物かどうかは別の性質であり、このフラグは判断のコードが確認済み経路を通って届いたかだけを表します）。可視の `LinkRetraction`（Surv IR の正準形: `confirmation` は `AuthorityRef` そのもので、`evaluation_cut` はトップレベルの `CutRef`）が指すリンクは、その confirmation が `RetractLink` operation の権限を**発行時点**で実際に確立する場合に限り収集・弁証法・来歴のすべてから除外されます。撤回対象の `RealizationLink` が撤回レコードの親リビジョン時点のビューに存在すること（リンクより先に publish された撤回は後から現れたリンクを消せません）、および権限チェーン上の全 `Authority` が対象をカバーする scope（Declared かつ条件なし）を持つこと、チェーンが委譲として整合すること（各親が `Delegate` を保持し、子の operations が親の部分集合であり、チェーンの根が genesis リビジョンで publish された genesis 権限に到達すること）も要求されます。さらに各非根の `Authority` は**自身の初回 publish リビジョン時点で**有効な委譲である必要があります。`grant_cut.ledger_revision` がそのリビジョンの親を指し、そのリビジョンに `AuthorityChange{kind:"Grant"}` が同居し、そのリビジョンの全ての `Grant` イベントが確定済み Level-2 の **Accept** 判断を参照し、その判断が当該授権・委譲元を対象とし、判断の `evaluation_cut` が授権の `grant_cut` と全フィールドで一致すること（`gj grant` の発行形式）、親授権がその時点で既に publish 済みかつ未失効であることを確認します。親より先に取り込まれた子授権は、撤回時点で連鎖の形が揃っていても無効です。権限の評価は撤回レコードを最初に publish したリビジョンの親リビジョン時点の権限集合に対して行われ、トップレベルの `evaluation_cut.ledger_revision` がそのリビジョンを指すことも要求されます。そのため後からの失効はリンクを復活させず、後からの権限付与も過去の撤回を有効化しません。権限を持たない confirmation の撤回は無効でリンクは残ります。また失効も検証対象で、`AuthorityChange{kind:"Revoke"}` は Grant と同じく同一トランザクション内の確定済み Level-2 Accept 判断（対象一致・委譲元権限が公開時点で有効な委譲連鎖を成し・対象がその部分木内・根授権は失効不可）と、公開リビジョンの親を `as_of_revision` に持つ唯一の ContextSnapshot が封じる切断面に結び付いた正準形のみが失効として数えられます。この検証済みの失効ビューは `why` の照会と `grant`/`revoke` の書き込みで共有され、検証を通らない Revoke は権限を失効させず CLI 操作も妨げません。同様に、`confirm`/`grant`/`revoke` が権限を探す際も `why` と同じ委譲連鎖の契約（正準 Grant tx・祖先の有効性・genesis 終端・検証済み失効の不在）を候補の `Authority` に適用するため、Grant tx を伴わずに持ち込まれた Authority では confirm を発行できません。さらに `why` は「確定済み」を `confirmation` 非 null ではなく、**その判断を初めて publish したリビジョンの親時点で** `ConfirmJudgment` 権限が実際に確立されていたかで判定し、`evaluation_cut` がそのトランザクションの唯一の ContextSnapshot の封じる正準形（親リビジョン・operation・ruleset・context の全一致）で、参照する Ruleset がその親リビジョン時点で可視であることも要求します（VS-1/PL-4/5）。不正な授権を参照する confirmation を持つ判断は履歴に残りますが候補のままで、弁証法・衝突・解消・supersedes のいずれにも入りません。公開時点での評価なので、後日の授権失効で既に確定した判断が無効になることはありません。同じ契約は弁証法の辺（`Defeats`/`Qualifies`/`Resolves`/`AcknowledgesTension`/`Supports`）にも適用され、`EdgeConfirmation.authority` がその辺を初めて publish したリビジョンの親時点で `ConfirmEdge` 権限を確立し、かつ `evaluation_cut` がそのトランザクションの唯一の ContextSnapshot が封じる正準形（親リビジョン・operation・ruleset・context の全一致）で、参照する Ruleset がその親リビジョン時点で可視である辺だけが有効です。辺の端点も同じ時点で検証され、`from` および判断型の終点（Supports/Qualifies/Defeats の `to`）はその親リビジョン時点で可視かつ有効に確定済み、Resolves/AcknowledgesTension の終点 Conflict は同じ親に可視であることが要求されます。端点より先に publish された辺は後から効き始めることはありません。さらに種類ごとの成立条件も発行側と同じ契約で読み取り側が検証します。Resolves は対象 Conflict が GoalTradeoff でなく、始点の判断がその Conflict を対象とし、かつその参加者でなく、`selected` が参加者の空でない部分集合であること、AcknowledgesTension は対象が GoalTradeoff で始点がその Conflict を対象とする非参加者の判断であること、Defeats/Qualifies は自己参照でないことを要求します。`participants` が文字列の配列でない、または `kind` が CF-1 の5種類（LogicalContradiction/ResourceInterference/ScopeCollision/ArchitecturalIncompatibility/GoalTradeoff）以外の Conflict レコードは malformed として衝突評価・弁証法フィックスポイント・`conflict`/`resolves`/`acknowledges` の既存判定のすべてから除外され、照会も書き込みも停止しません。さらに SE-2 により、辺を確定できるのは始点の判断を確定した主体か、同じ範囲で `ConfirmJudgment` と `ConfirmEdge` の両方を確定できる主体に限られ、`ConfirmEdge` だけを持つ主体は他人が確定した判断を始点とする辺を発行できません（発行時と読み取り時で同じ規則です）。検証を通らない辺は履歴に残りますが弁証法・衝突解消・適用範囲の絞り込み・不確実性の伝播のいずれにも使われず、冪等再送の「既存」判定にも数えません。`confirm` の冪等 replay・`confirm`/`grant`/`revoke`/`conflict`/`resolves`/`acknowledges`/`defeats`/`qualifies`/`code-resolution` の確定済み判断 resolver も同じ検証済み集合を使うため、`why` が拒否する confirmation を持つレコードは書き込み経路でも受理されません。辺についても公開時点評価なので、後日の `ConfirmEdge` 権限の失効で既に有効だった辺が無効になることはありません。同一リビジョン内の Revoke 同士は互いを失効済みとして見なしません。ある判断の可視リンクが全て有効に撤回された場合、その判断は `excluded` に `link-retracted` として列挙され、結論にも弁証法フィックスポイントにも入りません。`provenance-unproven` だけを理由に除外された**確定済み**判断が存在する場合、その判断が結論を変え得たかもしれないため `decision.state` は `Resolved` ではなく `Unknown` に降格されます（`anchor-undone` や `link-retracted` による除外は確定的なので降格しません）。撤回前に封印された `--cut` では元のリンクがそのまま残ります。

コード上の衝突は、呼び出し側が観測を断言して記録するか、jj の競合状態をそのまま取り込めます。`--from-jj` は jj の `debug tree` 出力（競合項のオブジェクト ID と `Conflicted` 構造）に依存するため、検証済みの jj バージョンは **0.42.0** です。他バージョンでは出力形式が変わる可能性があるため、動作確認してから利用してください。`--from-jj` は `--rev`（既定 `@`）のコミットで jj が報告する全競合パスを走査し、各パスを1件の CodeConflict として記録します。側は jj が保持する競合項のオブジェクト（git blob ID）を `side-0`, `side-1`, … の位置ラベルでそのまま取り込み、存在しない側は `missing_reason: "absent"` になります。パスの列挙は NUL 区切りで行うため、改行を含むファイル名もそのまま扱えます。`--path`/`--side`/`--missing`/`--anchor` とは併用できません。

```sh
gj-rs code-conflict --from-jj            # @ の競合を取り込む
gj-rs code-conflict --from-jj --rev MERGE_CHANGE
```

呼び出し側が観測を断言する場合:

```sh
gj-rs code-conflict --path src/api.rs \
  --side ours --side theirs=OBJECT_ID --missing base='base 側なし'
```

解消は確定済みの Judgment を必要とします。解消判断は `decide --code-conflict CODE_CONFLICT_ID` でその CodeConflict 自体を対象にして発行し（確定は `gj confirm`）、そのあと結果の版と採った側を記録します。`code-resolution` は、参照する判断の target が当該 CodeConflict を指すこと、`--sides` の各ラベルがその CodeConflict の `sides` に記録されたものであること、および結果アンカーが検証可能な ChangeAnchor→snapshot→commit の連鎖を持ち、そのコミットで当該パスの競合が実際に解消されていることを公開前に検証します（競合が残るコミットへの解消登録、および snapshot を解決できない結果アンカーへの登録は拒否されます）。

```sh
gj-rs code-resolution --conflict CONFLICT_ID --judgment JUDGMENT_ID \
  --anchor current --sides ours,theirs --combined
```

`why` の `code_conflicts` に衝突の両側・欠落理由・解消判断とその理由が表示され、現在版から解消理由を遡れます。

## 7. 検証義務と証拠の再実行

`gj-rs requirement` で期待動作・Scope・検証テンプレートを持つ要件を記録し、`--previous` で前版を置き換えます（分岐は拒否されます）。

```sh
gj-rs requirement --expected-behavior 'smoke test が通る' \
  --scope-json '{"state":"Declared","conditions":[]}' \
  --templates-json templates.json
```

証拠の再実行は `evidence-replay` で明示的に行います。criterion と closure の artifact は実行前に一度ずつ読み、ID 形式と内容ハッシュを照合したバイト列だけが使われます（改ざん・欠落・不正 UTF-8 は実行も公開もなしに拒否）。criterion は `exec-argv-v1` 契約（実行ファイル＋引数の直接実行、シェルなし）に適合する場合のみ replay spec を持ち、記録時と同じ契約で再検証されます。契約外の criterion を持つ記録は replay できません。実行は**記録された commit を `git ls-tree` + `git cat-file --batch`（`GIT_NO_REPLACE_OBJECTS=1` で replace ref を無効化）で blob そのままに一時ディレクトリへ実体化した中で**行われ、呼び出し側のワークツリーでは実行しません。`git archive` が `export-ignore` で追跡ファイルを落とすのを避けるためこの方式を取り、属性つきファイルも契約どおり実体化されます。実行環境はピン留めされたローカルプロファイル（`gj-env-v4`: 解決済み実行ファイルの実パス＋内容ハッシュ・`git` の識別情報・許可された環境変数の実値をハッシュした `local:<hash>` の environment ID）で、呼び出し側の環境変数や `PATH` は criterion に引き継がれません。記録時と異なるプロファイルでは replay は拒否され、`local` などプロファイル以前の environment 値や `ReplaySpec.contract` を持たない旧契約（`local-shell` 世代）の記録は `RecordedOnly` に留まります（旧 cut でも新しい導出規則は遡って適用されません）。結果は `replay_binding=commit-materialized` つきの `VerificationRecord` として公開し、この束縛を持たない旧来の記録は再現性の証明になりません。

```sh
gj-rs evidence-replay EVIDENCE_ID --requirement REQUIREMENT_ID --template smoke
```

`why` の `verification` に要件末尾版の義務ごとの状態（`Required`/`Satisfied`）と証拠状態が表示されます。同じ採否が `Resolved` のまま、全義務が Satisfied になると `Verified` になります。実行の成否と `Replayable` 保証は別に扱われ、失敗・別 commit・来歴だけの証拠では充足しません。義務の適用範囲はクエリ時点の観測で評価され、要件の Scope が `Outside` と確定した義務は結果に現れず、観測が取れない場合は `state: "Unknown"` と `missing: ["applicability-unknown"]` で報告されます（`--cut` ではカットに封印された観測で同じ判定が再現されます）。

### attestation（証拠の真正性保証）

外部の検証者が証拠の真正性を保証する場合は、3段階で記録します。信頼する attestor の登録・失効は Ruleset の改訂で行い、確定権限とは独立です。

```sh
# 1. attestor/verifier を公開鍵つきで信頼登録（confirm token +
#    ReviseRuleset 権限が必要）。KEY は単一行の鍵行・@path・鍵ファイル
#    パス（.pub は公開鍵として直接読み、秘密鍵は ssh-keygen -y で公開）。
#    秘密鍵は台帳に入れず、署名は発行時に ssh-keygen で行う。
GJ_CONFIRM_TOKEN="$(cat .jj/gj-confirm.token)" \
  gj-rs ruleset --attestor verifier=Both \
    --attestor-key verifier=@/path/attestor_key \
    --verifier verifier --verifier-key verifier=@/path/verifier_key
# 失効は --remove-attestor / --remove-verifier

# 2. 証拠カプセルに対して署名つき attestation を発行
#    （AttestationAdded イベントを同時公開）。VerificationResult 保証は
#    実際の VerificationRecord への束縛（--verification）が必須。
gj-rs attest EVIDENCE_ID --attestor verifier \
  --guarantee Provenance --content '検証者が実施した内容' \
  --key-file /path/attestor_key
# 検証結果そのものを保証する場合は実際の VerificationRecord に束縛する
#   --guarantee VerificationResult --verification VERIFICATION_RECORD_ID

# 3. attestation 自体の検証記録を署名して発行し、証拠へリンク
gj-rs attest-verify --attestation ATTESTATION_ID --result success \
  --verifier verifier --key-file /path/verifier_key \
  --evidence EVIDENCE_ID
```

証拠状態が `Attested` になるには、artifact ハッシュ一致・クエリ時点の Ruleset で許可された attestor/保証・**attestor の登録公開鍵で検証できる署名**・その AttestationId を success で検証した署名つき `AttestationVerification`（verifier も Ruleset の `trusted_verifiers` で認証、`VerificationRecorded` イベント経由）の全てが必要です。署名のない attestation は読み取り専用の主張に留まり、`Attested` には到達しません。Ruleset を後から改訂して信頼を失効させると live の状態は `RecordedOnly` に戻りますが、以前の CutRef での `why --cut` は当時の Ruleset で `Attested` を再現します。

`--guarantee` は `Provenance`（由来の保証）または `VerificationResult`（検証結果の保証）で、attestor ごとに Ruleset の `allowed_guarantees`（`Provenance`/`VerificationResult`/`Both`）で許可範囲を制限できます。

要件の充足（Satisfied）はテンプレートが許可する証拠種別ごとに候補の VerificationRecord へ束縛されます。`Replayable` はカプセルの replay_spec（criterion/environment/runner/commit）をその候補レコード自身が満たすこと、`Attested` は `VerificationResult` 保証かつその VerificationRecord に `--verification` で束縛された署名つき attestation 連鎖が必要です。`Provenance` のみの保証・未束縛・未署名の attestation は充足しません。

テンプレートの期待結果は機械可読の `expected_outcome`（`Success` のみ — VO-2 の充足は検証コマンド自体の成功を要求するため `Failure` は登録時に拒否されます）で指定するのが基本です。旧来の自由記述 `expected_result` は、記録された result との完全一致か認識済みの結果別名（`pass`/`success`/`fail` 等、文字列全体が一致する場合のみ）だけが評価でき、`must not pass` のような部分一致は受理されません。評価不能な記述は `expected-result-unevaluable`、不一致は `expected-result-mismatch` として診断され、いずれも充足しません。また候補となる証拠カプセル自身の scope・前提マニフェストもクエリ時点で評価され（`scope-unknown`/`premises-drifted`/`premises-unknown` は充足しない）、検証記録は対象 commit の解決とカプセルの期待 environment の一致を必須とします（`commit-unresolved`/`commit-mismatch`/`environment-mismatch`）。テンプレートはさらに `environment` フィールドで期待する環境プロファイル ID を固定でき、その場合は記録の environment がテンプレート値と一致しない限り充足しません（要件版に凍結されるため後から変更できません）。

台帳オブジェクトは削除されませんが、raw artifact の保持候補は preview できます。

```sh
gj-rs gc --dry-run
```

## 8. 範囲付き置換と条件付き関係

判断の `scope` は `{state, conditions}` で記録され、照会時に `Match`/`Outside`/`Unknown` の三値で評価されます。明示空は全域、属性の欠落は Unknown、確定した不一致は Outside です。`decide --from` の `supersedes` に `{predecessor, replacement_scope}` を指定すると、範囲が一致した部分だけ旧判断を置き換えます。範囲外では旧判断が残り、後継の前提が漂流しても旧判断は自動復活しません（`superseded_by` で理由を確認できます）。

ある判断が別の判断に条件付きで従う関係は `qualifies` で記録します。

```sh
GJ_CONFIRM_TOKEN="$(cat .jj/gj-confirm.token)" \
  gj-rs qualifies --from JUDGMENT_A --to JUDGMENT_B \
    --condition '{"state":"Declared","conditions":[]}'
```

辺の guard・衝突の `overlap` も同じ Scope 評価を共有します。
