# spec_gj 1.2 差分 — Conflict/Defeats 分離と証拠検証記録の二分

spec_gj1.1.md からの差分のみを記す。変更のない節は 1.1 をそのまま継承する。

## D-1. Conflict と Defeats の分離

### 背景

1.1 の実装で `gj conflict` が LogicalContradiction 記録時に参加者間の相互
Defeats を自動生成していた。これは spec のどこにも規定のない実装側の追加で
あり、VS-2 を自己矛盾させる：

- 相互 Defeats → grounded extension で両参加者が `undecided`
- VS-2 の解決条件「選択した参加者がすべて `in`」が永遠に不成立
- → LogicalContradiction は記録した瞬間に解決不能になる

### 規定

- **CF-1 改訂**: Conflict の記録は衝突の存在のみを記録し、攻撃辺を
  生成しない。攻撃は `Defeats` 辺として、根拠（`basis`）・ガード
  （`guard`）・`EdgeConfirmation` を伴って明示的に追記する。
  VS-3「自由文の矛盾を推論しない」と同じ精神を攻撃辺にも適用する。
- `gj conflict` は Conflict レコードのみを発行する。
- `gj defeats --from J --to J` が攻撃辺を発行する。要件:
  ConfirmEdge 権限、両端点の確認済み Judgment、自己攻撃の禁止、
  `(from,to)` の重複禁止、evaluation_cut の封止。
- `gj resolves --judgment J --conflict C --selected J,...` が
  `Resolves` 辺を発行する。GoalTradeoff には適用しない
  （GoalTradeoff は `AcknowledgesTension` を使う）。
- `gj acknowledges --judgment J --conflict C` が GoalTradeoff に対する
  `AcknowledgesTension` 辺を発行する。選択集合を変更しない。
- `gj decide --conflict C` が `SubjectRef(kind="conflict", conflict=C)`
  を対象とする判断候補を作る。`gj confirm` で確定し、その確定判断を
  `gj resolves` / `gj acknowledges` が参照する — 解決の理由と確定主体が
  履歴に残る。RealizationLink は張らない。
- `gj resolves` の `--judgment` は「対象がその ConflictId である確定済み
  判断」のみ受理する。`--conflict` は Conflict 型に限定した一意解決。
  `--selected` は各 ID を解決後に重複除去し、空でない参加者部分集合を
  要求する。

### VS-2 の解決整合（実装確定）

- `_conflict_selection` は二段階: まず各衝突の解決候補を収集し、
  次に解決同士を照合する。ある解決の selected が別の解決の除外集合と
  交差する場合、関係する両方を `active` とし、どちらの除外も適用しない
  （処理順で勝者を決めない）。
- `AcknowledgesTension` は `to == 対象 ConflictId` を確認する。
- `gj why` は表示集合（照会 change に結び付く判断）と弁決入力集合
  （参加者・衝突対象判断・Defeats 端点を不動点まで拡張）を分け、
  verdict は表示集合の選択部分にのみ評価する。未解決の衝突がある
  対象は採用可能 verdict が空でも `Conflict` を返す。

### VS-2 の状態語彙（why 出力）

衝突ごとの状態を次の4値で報告する:

| state | 意味 |
|---|---|
| `resolved` | 適用可能な Resolves が一意の選択集合を確定した |
| `active` | 複数の参加者が `in`/`undecided` で残り、解決も攻撃絞り込みもない |
| `inactive` | 攻撃により候補が1件以下に絞られた（解決判断なし） |
| `acknowledged` | GoalTradeoff に適用可能な AcknowledgesTension がある |

- `resolved` と `inactive` は履歴上区別される: 前者は権限者が
  明示的に選択した記録、後者は攻撃の結果として候補が絞れただけ。
- 解決判断が後に Defeats で `out` になれば、その Resolves は適用
  されなくなり衝突は `active` に戻る。
- 非選択の参加者はクエリの選択集合から除外される
  （`excluded_by_resolution` フラグで表示）。

### 旧実装の互換性

- 旧 `cmd_conflict` が自動生成した相互 Defeats は履歴として残る。
  新規生成は停止したが、既存レコードの OID・内容は変更しない。
- 撤回が必要な場合は、由来を確実に特定できるものだけを対象とし、
  履歴は保持する（機械的な一括削除は行わない）。

## D-2. 証拠検証記録の二分

### 背景

1.1 は単一の `VerificationRecord` で「コード実行の検証」と
「attestation の真正性検証」を兼ねており、かつ `VerificationRecord`
に runner フィールドがなく Replayable が原理的に到達不能だった。
また attestation 側は `obligation.target` による代理照合で、
「この attestation を検証した」ことを直接表現できなかった。

### レコード型

| 型 | 変更 | 束縛するもの |
|---|---|---|
| `VerificationRecord` | `runner` を必須フィールドに追加 | コード版・runner・環境・判定基準・実行結果・obligation |
| `AttestationVerification` | 新規 | `attestation`(AttestationId)・`ruleset`(RulesetId)・`result`・`observed_at` |
| `Attestation` | `validation_ref` を任意化 | attestation 本体は自身の検証記録を逆参照しない |
| `EvidenceEvent` | `kind` に `VerificationRecorded` 追加、`verification` フィールド追加 | EvidenceId → 検証記録の追記リンク |

### 追記の向き（循環回避）

1. まず `Attestation` を内容アドレスで保存する（検証記録への
   逆参照を持たない）。
2. 後から `AttestationVerification` がその `AttestationId` を指す
   形で発行する。
3. `EvidenceEvent(kind=VerificationRecorded)` が EvidenceId と
   検証記録 ID を結ぶ。

これで内容ハッシュの循環を避けつつ、「どの証拠にどの検証が
紐付いたか」を追記で更新できる。

### 状態導出（EV-2 改訂）

- **Replayable**: `replay_spec` + closure/criterion 資源の可用 +
  `VerificationRecorded` イベント経由で見える `VerificationRecord`
  が commit・runner・environment・criterion の全てで spec と一致。
  実行結果（pass/fail）は再現可能性と独立に保持する。
- **Attested**: `AttestationAdded` イベントで結ばれた attestation が
  artifact ハッシュ一致 + attestor/保証がクエリ切断面の Ruleset で
  信頼 + `VerificationRecorded` 経由の `AttestationVerification`
  がその AttestationId を success で検証 + 検証に用いた Ruleset が
  可視。後の信頼失効はクエリ切断面で反映される。
- `EvidenceCapsule.verification_result` は旧版の来歴として読み出せる
  が、新しい状態導出はイベント経由に統一する。

### 互換性

- 既存レコードと OID は全て保持する。
- runner を持たない旧 `VerificationRecord` は読み出せるが、
  Replayable の導出には使えない（RecordedOnly に留まる）。

## 追記: 弁証前提評価と辺の冪等再送（実装確定）

### 前提評価が攻撃グラフをゲートする

`gj why` は表示集合と弁証入力集合を分けたうえで、弁証入力の**全判断**
（表示対象・他アンカーの攻撃者・衝突対象の解決/承認判断）の
PremiseManifest を照会ごとに1回だけ評価する（manifest ID でキャッシュ、
表示の `premise_status` と同一結果を共有）。

- `Fresh` の判断のみが `_grounded_extension` の入力になる。
  `Drifted`/`Unknown` はグラフに入らず、表示上の
  `extension` は `"unevaluated"`。
- Fresh でない端点を持つ `Defeats` は端点フィルタで自然に落ちる。
- 衝突の前提健全性は**参加者の premises と
  `Conflict.detection_premises`（記録時に参照した manifest）を
  同じ規則・同じキャッシュで評価**する。参加者または検出前提に
  Drifted があれば衝突状態 `"stale"`、確定した差がなく Unknown が
  あれば `"unknown"`。stale/unknown ではその衝突の解決による除外を
  適用しない。参加者がグラフから外れただけでは `inactive` に
  しない。`inactive` は適格参加者が攻撃で絞られた場合に限る。
- 解決判断だけが漂流した場合、その `Resolves` は効力を失い、
  残る候補から衝突状態を再計算する。
- v0 の保守的伝播: `Unknown` 前提の判断が `Defeats` または
  衝突への `Resolves`/`AcknowledgesTension` で弁証グラフに
  接続している場合、最終状態を `Resolved` と断定せず `Unknown`
  に落とす。表示対象の衝突が `unknown` の場合も同様に
  `Resolved` を返さない。`stale` は `Conflict` の根拠にしない
  （`Conflict` は `active` のみ）。
- 衝突オブジェクトには `detection_premise_status` を載せ、
  参加者が有効なのに衝突だけが stale/unknown になった理由を
  照会側で確認できる。

### 前提観測の結果は Fresh / Drifted / Unknown の3値

観測できた**確定した差**だけが Drifted。取得不能・権限エラー・
構文エラー・観測元を解決できない場合は Unknown（理由を detail
に残す。旧 `Missing` は観測詳細として扱う）。

| 観測 | 弁証評価 |
|---|---|
| ファイル取得成功・ハッシュ一致/不一致 | Fresh / Drifted |
| 解析成功した Python ファイルで基準時の関数が消失 | Drifted |
| ファイル取得不能・アクセス拒否・構文エラー・キー/プロバイダ解決不能 | Unknown（理由: missing / unreadable / parse-failed / ...） |
| 固定 jj 版で対象ファイルの不在を確認（未実装） | Drifted |

`_manifest_status` の集約: 参照欠落・型違い・status が Declared
以外 → Unknown。Declared なら全項目を評価し、Drifted が1件でも
あれば順序にかかわらず Drifted、次に Unknown、空の Declared は
Fresh。弁証グラフ投入と `premise_status` は同じ結果を使う。

### Resolves / AcknowledgesTension の冪等再送

入力・権限の検証後、`_seal_cut()` 前に既存辺を照合する。
`evaluation_cut` は公開時の記録であり照合キーに含めない。

| 辺 | 照合キー |
|---|---|
| `Resolves` | 辺種別・from JudgmentId・to ConflictId・正準化した selected 集合・guard |
| `AcknowledgesTension` | 辺種別・from JudgmentId・to ConflictId・guard |

一致すれば元の辺 ID と初公開リビジョン（`_revision_containing`）を
`replayed: true` 付きで返し、新しい ContextSnapshot は発行しない。
`--selected` の順序違いは同一辺として再送扱い。選択集合が異なれば
別の解決候補として競合判定へ渡る。`StaleParent` 時は最新の可視
オブジェクトを読み直し、同じ辺があれば元の結果を返し、なければ
再評価を求める。

### why の衝突詳細に解決理由

`resolved` な衝突には従来の `resolved_by` に加えて `resolution`
オブジェクト（`judgment`・`reason`=reason.summary・
`confirmed_by`=confirmation.principal・`selected`）を返す。
同一 selected を支持する複数の解決判断がある場合は judgment ID
順の先頭を代表とする。衝突が再び `active` になった応答では
`resolution` を省略する（台帳上の過去の辺・判断は保持）。

## 追記: Rust 移植の第1マイルストーン（読み取り専用）

`rust/` に読み取り専用ポート `gj-rs` を追加した。目的は既存
`.gj` 台帳をそのまま読み、Python 版と同じ `why` を返すこと。
書き込み経路は未移植で、日常 CLI の切替は parity 確認後。

- `canon.rs`: ID-3 正準エンコード（タグ・i64/u64 BE・UTF-8 キー
  ソート・SET_NAMES の要素 canonical bytes ソート+重複除去）と
  blake3 ObjectId。Python 生成のゴールデンベクタで検証。
- `ledger.rs`: `.gj/objects`・`HEAD`・`config.json`・`artifacts` の
  読み取り、Revision parent チェーンによる指定リビジョンの公開集合
  復元。`verify` で全オブジェクトの ObjectId を再計算照合、
  `revinfo <rev>` で型ヒストグラムを出力。
- `premise.rs`: 観測3値（Fresh/Drifted/Unknown）。
  `python-ast-signature` は当面 `gj.astsig` を python3 経由で呼ぶ
  （署名レンダリングの一致を優先。ネイティブ化は後続）。
- `why.rs`: cmd_why の純粋導出 — dialectic 不動点、前提ゲート
  （manifest キャッシュ共有）、grounded extension、衝突選択
  （stale/unknown・検出前提・二段階解決整合）、verdict、
  保守的 Unknown 伝播、evidence standing、resolution 詳細。
  `_sync_jj`（jj 作業コピー観測）は未移植 — 比較は Python 側の
  sync 済み HEAD で行う。
- `rust/parity_check.py`: Python CLI で構築した5シナリオ
  （衝突→解決→解決判断敗北、GoalTradeoff、交差解決、攻撃者前提
  Fresh/Drifted/Missing、検出前提 Fresh/Drifted/Missing）で
  `why` 出力を意味比較 + verify/revinfo を照合。
  `tests/test_rust_parity.py` が回帰として実行（バイナリ未ビルド時 skip）。
