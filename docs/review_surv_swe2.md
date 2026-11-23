# gj Surv IR 設計レビュー (review_surv_swe2)

**対象:** `surv/*.toml` (model / ledger / judgment / jj / verification / query / workflow, 計 611 行) + `surv.toml`
**照合:** `docs/spec_gj1.1.md` (203 行), `Spec-Surv-IR-v1.1.md`
**レビュー日:** 2026-11-20
**ツール検証:** `surc check surv.toml` → パス。`surc plan surv.toml` → 11 wave + 7 並列トラックを正常出力。`surc verify` → Behavior IR 未作成のため対象なし（設計段階として妥当）。

---

## 総合判定

**spec の全レコード型・主要導出関数を漏れなく IR 化しており、design_notes の spec 節参照（ID-2–6, JD-1–4, PL-1, CA-1–4, VS-1–5, VO-1–2, EV-1–3, WF-1–3, GC-1–2）はトレーサビリティとして優秀。** `surc check` もパスする。ただし spec の正準符号化（ID-3）に直結する**構造上のずれが 3 件**、導出仕様の**欠落が 3 件**あり、実装着手前に解消すべき。

---

## A. spec↔IR の構造的ずれ（正準形に影響）

### A1. 集合 `{}` とリスト `[]` の区別が IR で失われている【最重要】

spec ID-3 は「集合フィールドは要素の正準バイト順に整列し重複を除き、その他のリストは順序を保持」とし、§4 は `{...}`（集合）と `[...]`（リスト）を区別する。Surv IR の `X[]` 表記は順序付き配列しか表現できず、**同一の論理内容でも集合として符号化するかリストとして符号化するかで ObjectId が変わる**。影響フィールド：

- `Revision.records`（spec: `{ObjectId}` 集合）→ IR `ObjectId[]`
- `Judgment.evidence / derived_from / supersedes / dispositions`（全て spec では集合）→ IR 全て `[]`
- `Conflict.participants / evidence`、`Requirement.templates`、`ContextSnapshot.observations / inventory / evidence_inputs`、`RewriteRecord.sources / destinations`、`Ruleset.providers / trusted_attestors / reuse_rules`、`Attempt.requirements` など、**ほぼ全ての多値フィールド**

**修正:** Surv IR に集合記法がない以上、(a) `X[]` を「spec の集合」とみなす規約をプロジェクトに明記するか、(b) 該当フィールドの design_notes に「spec 上は集合・正準符号化は整列+重複除去」と個別注記するか、(c) spec 側を IR に合わせて全てリストに改める（非推奨：順序を持つべきでない参照集合に順序を許すと冪等性が壊れる）。実装言語で HashSet/BTreeSet に落とす前提をどこかに固定する必要がある。

### A2. DialecticEdge を 5 つの edge schema + EdgeConfirmation に分解している

spec §4 は `DialecticEdge` 一つのレコード型で `kind` フィールド + 条件付きフィールド（`to` の型は kind 依存）。IR は `Supports / Qualifies / Defeats / Resolves / AcknowledgesTension` の 5 edge schema に分け、`guard/recorder/authority/evaluation_cut/evidence` を `EdgeConfirmation` にネストした。これにより：

- **record_type が "DialecticEdge" から 5 種に変わる** → 同一論理内容でも spec 正準形と ObjectId が一致しない
- **`from`/`to` がペイロードのフィールドから edge の端点メタデータに移る** → spec のレコードが端点を payload に含めるなら符号化が変わる。含めないなら spec 側の `from`/`to` 記述と齟齬
- spec の `confirmation: AuthorityRef`（端点フィールドの一つ）に対し、IR は `authority: AuthorityRef` を含む 5 フィールドの組をネスト — 情報は等価だが構造が違う

**修正:** どちらが正か決める。(a) IR を正とするなら spec §4 の DialecticEdge 行を 5 レコード型に書き換え、端点を payload に含めるか否かを ID-3 の適用規則として明記。(b) spec を正とするなら IR を単一 `schema.DialecticEdge`（kind フィールド + 条件付きフィールドは Surv IR で表現困難なら design_notes で補足）に戻す。**現状は「どちらの正準形でハッシュするか」が実装者依存**で、MVP-3 の等値性が脅かされる。

### A3. ChangeAnchor が RealizationSnapshot を参照ではなく埋め込んでいる

spec CA-1/§4: `ChangeAnchor { change_id, at_operation, snapshot: RealizationSnapshotId }` — RealizationSnapshot は**独立した不変オブジェクト**で、CA-2 の op log 照合・RewriteRecord の provenance がその ID を参照する設計。IR は `snapshot = "RealizationSnapshot"`（構造体埋め込み）で、`RealizationSnapshotId` という値型も model.toml に存在しない。

結果として：(a) スナップショットの ObjectId が存在せず、spec の「RealizationSnapshotId で参照」が再現できない、(b) 同一スナップショットを複数アンカーが共有する場合に重複、(c) 「同じトランザクションで固定」という spec の手順が「アンカーと一緒に埋め込む」と読み替えられる。

**修正:** `snapshot = "RealizationSnapshotId"` に変え、RealizationSnapshot を独立 schema + ID 型として残す。もしくは「スナップショットは常にアンカーに埋め込まれ独立 ID を持たない」と spec CA-1 を改訂する（前者が自然）。

---

## B. 導出仕様の欠落

### B1. ContextSnapshot / PremiseManifest を構築する func がない

PM-1 は「評価者が台帳リビジョン・jj operation・Ruleset を固定し、観測元から入力を取り込み、ContextSnapshot を内容アドレス化して保存する」手順を要求する。IR には `ContextSnapshot`・`Observation`・`InventoryObservation`・`EvidenceObservation` のスキーマはあるが、**それらを組み立てて公開する func が存在しない**。`prepare_query` は「固定した照会入力を読み込む」とあるが、snapshot を作る側がいない。PremiseManifest の生成・評価も同様（`derive_decision` の内部に暗黙化されている可能性はあるが、ContextSnapshot は公開レコードなので公開経路が必要）。

**修正:** `func.capture_context`（CutRef + 観測元 → ContextSnapshot + 公開用 WriteCommand）と `func.build_premises`（判断入力 → PremiseManifest）を追加するか、既存 func の design_notes に「ContextSnapshot は ledger.publish 経由で公開」と明記。

### B2. PM-2 の影響候補と参照経路を返す出力がない

§8.5 `gj status` は「影響候補、競合、不足情報を確認」、PM-2 は「照会はどの更新と参照経路で候補になったかを返す」を要求。`DecisionSummary`/`DerivedResult` には影響候補・参照経路・再評価トリガーを表すフィールドがない（`missing: Diagnostic[]` は不足情報用で、経路説明ではない）。

**修正:** `DecisionSummary` に `reevaluation_candidates = [{judgment, trigger, path}]` 相当を追加するか、`DerivedResult` に独立フィールドを設ける。`prepare_query`/`derive_decision` の design_notes にも PM-2 の言及を。

### B3. JudgmentEvaluation に「履歴上の結論」がない

VS-4 は derived が「判断ごとの**履歴上の結論**・適用性・前提状態・置き換え・弁証状態」を含むと要求。IR の `JudgmentEvaluation` は `{judgment, scope, premises, superseded_by, dialectic}` で、**記録された結論（Accept/Defer/…+命題）と level がない**。照会結果から「この判断は何を決めたか」が読めない。

**修正:** `JudgmentEvaluation` に `conclusion`（enum + claim または参照）と `level` を追加。「採用された判断と根拠」（VS-4）についても、`DecisionSummary.selected` + `reasons` だけで Supports 辺の根拠をたどれるか確認 — 辺の列挙が derived に含まれるか不明確。

---

## C. 高（設計上の詰め残し）

### C1. genesis ブートストラップが未解決のまま

spec H4 で指摘した問題が IR でも未解決：`Authority.grantor: PrincipalId`（必須）、`AuthorityChange.judgment: JudgmentId`（必須、しかも Level 2 判断が根拠）。genesis 権限はいずれも持てない。`grant_cut` は `?` 化されたが grantor は必須のまま。初期 Ruleset を誰が公開するかも同様。

**修正:** `Authority.grantor`/`AuthorityChange.judgment` を optional にするか、genesis 専用の構成を design_notes か別 schema で定義。`func.read_revision` の「genesis は管理者の信頼根」は認識済みだが、スキーマがそれを表現できていない。

### C2. InventoryObservation.members の型が不自然

`members = "Observation[]?"` — spec の「メンバー集合」は一覧の**要素の集合**であり、各メンバーが Observation（key/provider/condition/value を持つ観測）である必然性がない。メンバーの同一性はおそらく ObjectId/string の集合で、Observation は「一覧そのものの観測」に使うべき。SC-2 の外延監視が「同じ述語で評価して比較」するには、メンバー集合とその評価値を分けた構造が要る。

**修正:** `members = "string[]?"` または `ObjectId[]?`（メンバー識別子の集合）+ 必要なら `member_observations` を別フィールドに。`Scope.baseline_members: string[]?` との型整合も確認（現状どちらも string で曖昧）。

### C3. jj 観測結果を台帳へ記録する経路がない

`func.observe_jj` は `JjObservation`（anchors/rewrites/conflicts の**レポート**）を返すが、これを `ChangeAnchor`/`RewriteRecord`/`CodeConflict` の**公開レコード**として ledger に書き込む func/要求型がない。`trace_realization` は `LedgerView` を入力に取るので、観測物が公開済みである前提。記録経路がないと CA-3/CA-4 の来歴が実際には蓄積されない。

**修正:** `func.record_jj_observation`（JjObservation → prepared_records 入り WriteCommand）を追加するか、observe_jj の出力を「公開可能なレコード列」として再定義。

### C4. Scalar が List/Map/Null を持たない

spec ID-3 の値型は null/bool/int/string/list/map の 6 種。`Scalar` は `Bool|Int|Text|Object` の 4 種で、**List・Map・Null を表現できない**。`Condition.equals: Scalar` なので、Scope の等値条件がスカラー属性に限定される。spec SC-1 の「型付き属性」がスカラーのみを意図しているなら問題ないが、一覧・複合値の属性を認めるなら不足。`ProviderRule.value_kind` に `Inventory` という擬似種がある点とも整合を確認。

**修正:** spec の属性型をスカラーに限定するならその旨を Ruleset/ProviderRule の design_notes に明記。認めるなら Scalar に List/Map を追加。

---

## D. 中

- **D1.** `EvidenceCapsule.support_strength: string` — spec「支持強度」は EV-2 の状態導出とは別の属性だが、自由文字列では検証も集計もできない。`Weak|Strong` 等の enum 化を推奨（spec 側も値域未定義なので、IR で先に固定して spec に還流する形でよい）。
- **D2.** `RewriteRecord.provenance: ObjectId` — spec の「provenance」はおそらく jj op log 参照などの出所情報で、コンテンツハッシュとは限らない。ObjectId（=BLAKE3 hex）を要求するのは型が強すぎる可能性。`{source, reference}` の構造体か string が妥当か確認。
- **D3.** `CodeResolution.chosen_sides: string[]` + `CodeConflictSide.label` — label で sides を参照する設計は、同一 conflict 内で label が重複すると曖昧になる。label 一意性の検証を `validate` 系 func に入れるか、index/ID 参照に変える。
- **D4.** `AttemptResult.kind` が小文字（`proposal|change|evidence`）で他の enum（`Accept|Partial|...`）と流儀が違う。統一推奨（軽微）。
- **D5.** `Attempt.requirements` が必須配列 — spec `related_requirements?` は任意。空配列と「キー省略」の違いは ID-3 で別バイト列になる。`?` にするか「空集合=未指定」の規約を明記。
- **D6.** `timestamp` 型の符号化 — spec ID-3 は「時刻は Unix ミリ秒の整数」。IR の `timestamp` が実装で int(ms) に落ちることを design_notes か命名で固定（`captured_at`/`observed_at` が CutRef と timestamp で混在している点も、`observed_at` の型がレコードごとに違うのは意図的か確認：CodeConflict.observed_at=CutRef、EvidenceEvent.observed_at=timestamp）。
- **D7.** `Claim.references: SubjectRef[]` — spec JD-1 の「型付き参照集合」は証拠（EvidenceId）を含みうるが、SubjectRef に evidence はない。`Reason` が evidence/premises/alternatives/tradeoffs を個別フィールドで持つので実害は小さいが、Claim.references で証拠を指せない点は確認。
- **D8.** `mod.workflow` の `require` が `mod.jj`/`mod.verification` を含むが、workflow のスキーマはそれらの型を直接使っていない（過剰 require）。`surc check` は通るが依存が不正確。
- **D9.** `RealizationLink`/`LinkRetraction`/`AuthorityChange` の作成経路 — 公開自体は ledger.publish で可能だが、要求型（WriteCommand 直叩きか専用 API か）が設計に現れない。`DecideRequest` のような入口スキーマがあると WF 全体が揃う。
- **D10.** `DerivationResult`/`DecisionSummary` の「不明な入力」（VS-4）— `missing: Diagnostic[]` が各所に散在するが、「どの入力が不明で結果に影響したか」の構造化表現（対象・理由・影響した導出）は Diagnostic{code,detail,related} で十分かは実装時に要検討。

---

## E. 低・確認事項

- **E1.** `surc verify` は Behavior IR がないため未実行。動的性質（例:「解決判断の defeat で衝突が再 active」「冪等再送で重複しない」）を Behavior IR で書くと spec の受け入れ条件と IR の対応がより強くなる。MVP-3 の性質は Behavior IR の格好の対象。
- **E2.** `surc plan` の出力は全て `todo` — 実装順の提案としては `mod.model` → `mod.ledger` → `mod.judgment`/`mod.jj`/`mod.verification`（並列）→ `mod.query`/`mod.workflow` の順が自然。plan の wave 構造と一致。
- **E3.** `QueryRequest.cut`/`operation` が両方 optional — 両方省略時の既定（現在 operation + 最新リビジョン？）が design_notes にない。`prepare_query` の「現在照会は operation、台帳、観測、規則を固定する」と併せて既定値を明記推奨。
- **E4.** `WriteCommand.evaluation_cut: CutRef?` — H3（spec レビュー）で指摘した「evaluation_cut を誰がいつ刻むか」は IR でも未決のまま。optional なのでクライアントが刻む設計とも読めるが、公開時に親が進んだ場合の再評価責務は `func.publish` の design_notes「確定・置換は親の権限と承認対象を再検証する」で部分的にカバー。確定判断の evaluation_cut 照合の詳細は実装時に詰める必要あり。
- **E5.** `schema.AnchorId` は `type = "string"` — spec の ChangeAnchorId 相当だが、`SubjectRef.change_anchor` フィールド名や `AttemptResult.anchor` など参照名が `AnchorId`/`anchor` で統一されている点は一貫している。spec 側の `ChangeAnchorId` との名称対応をどこかに書いておくと混乱がない。
- **E6.** `func.validate_judgment` の output が `Diagnostic`（単数）— 複数診断を返すなら `Diagnostic[]` が自然。Surv IR の output は配列なので `schema.Diagnostic` 1 要素=1 診断か、複数返すかは実装依存。軽微。

---

## 修正の優先順位

1. **A1 + A2 + A3** — 正準符号化の前提。実装が始まる前に「spec の正準形」と「IR の構造」の対応を確定しないと、後で全レコードのハッシュが変わる。
2. **B1 + B2 + B3** — gj status/why の出力契約。MVP-1/2/3 の受け入れに直結。
3. **C1〜C4** — genesis・観測経路・スカラー型。実装の入口で詰まる。
4. **D 群** — 実装と並行で潰せる精度の問題。
5. **E 群** — 設計ノートの補強と Behavior IR の追加検討。

`surc check` がパスし参照解決・依存関係は健全。問題は IR の構文ではなく、**spec の意味論（特に ID-3 正準符号化と VS/VO 導出）への写像精度**に集中している。

---

*レビュー終了*
