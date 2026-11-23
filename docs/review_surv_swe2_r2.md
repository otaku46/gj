# gj Surv IR 設計レビュー R2 (review_surv_swe2_r2)

**対象:** `surv/*.toml` 改訂版 + `behavior/*.behavior.toml` (3 モデル)
**前回:** `review_surv_swe2.md`
**検証:** `surc check` パス、`surc verify` 3 モデル PASS (8+106+16=130 状態, 全て exhausted)、`surc plan` 正常

---

## 総評

**前回の指摘はほぼ意図通りに反映されており、特に `func.publish` / `func.canonicalize_record` / `func.derive_decision` の design_notes が spec の未定義点を実装可能な規則に落とし込んでいる。** 正準符号化の集合/リスト区別は `canonicalize_record` の列挙で解決、ガード三値評価・前提集約・evaluation_cut の刻印主体・辺の確定必須化・Level 2 結論の表現方法も明確になった。残るのは spec↔IR の正準形の同期（フィールド名を含む）と、いくつかの未着手項目。

---

## 解消を確認した項目

| 前回指摘 | 反映 | 判定 |
|---|---|---|
| A1 集合/リスト区別 | `canonicalize_record` が集合フィールドを網羅列挙し、順序保持は `CodeConflict.sides`/`chosen_sides`/`prepared_records` に限定。Scalar の符号化（kind+単一値フィールド、他省略）と timestamp=UTC ms i64 も明記 | ✓ |
| B3 JudgmentEvaluation に結論なし | `conclusion` + `claim` フィールド追加、explain_rationale notes でも明記 | ✓ |
| H2 ガード照合対象 | derive_decision notes「Scope・辺ガードは同じ照会 target と CutRef の ContextSnapshot 属性で SC-1 の三値評価」、Qualifies 不明ガードは場合分けで比較 | ✓ |
| spec B2 前提集約 | 「いずれかに確定した差→Drifted、次に不足→Unknown、全一致/Declared空→Fresh」の順序を明記 | ✓ |
| H3 evaluation_cut 刻印 | `WriteCommand.mode` で IndependentAppend/EvaluatedWrite を分離。EvaluatedWrite は準備処理が親+観測から cut を組み立て、公開時に親照合、不一致は StaleParent で呼び出し側が同一キー再送（自動ループなし） | ✓ |
| B3-spec 辺の確定 | EdgeConfirmation を公開時に必須検証。「未確定の辺は提案に記述できる」で暫定辺の出口を確保 | ✓ |
| H1 Level 2 結論語彙 | validate_judgment notes「Level 2 の解決は target=Conflict の Accept + Resolves/AcknowledgesTension」「権限変更は AuthorityChange が権限対象の確定判断を参照」 | ✓ |
| M2 複数 Integrate | 「同一照会対象・適用範囲で明示された supersedes に従う。公開順だけで上書きしない」 | ✓ |
| M3 VS-3 結論粒度 | 「結論と Claim の ID-3 正準バイト列が一致」で束ね、Integrate は Disposition 正準集合も一致を要求。Unicode 正規化なし明記 | ✓ |
| VO-1 版分岐 | publish が `Requirement.previous` の可視末尾からの分岐を拒否 | ✓ |
| Conflict/辺の公開検証 | 参加者2件未満拒否、Resolves.selected は空でない参加者部分集合、辺の終点と始点対象の照合、解決判断の参加者混入拒否 | ✓ |
| 委譲・失効 | publish が親リビジョンで操作・範囲・付与祖先を検証、Level 2 判断と同 TX | ✓ |
| M5 jj 操作網羅 | 「abandon・describe 等は既定で版の観測のみ。明示された対応がなければ由来は不明、RewriteRecord を推測で発行しない」 | ✓ |
| M7 義務の失敗状態 | 「検証の失敗は義務を Required のまま。EvidenceStanding は可用性と保証の型であり検証成功と分ける」と設計判断を明記 | ✓ |
| B1 ContextSnapshot 構築 | prepare_query が「規則の取得元に従って ContextSnapshot を作成・保存」、scope_key で監視述語を正準化 | ✓（公開経路は IndependentAppend で許可済み） |
| timestamp 符号化 | canonicalize notes「UTC Unix ミリ秒 i64」 | ✓ |

---

## 残課題

### R1. spec §4 との正準形の同期が取れていない【最重要・新規】

IR は前回レビューを受けて**spec §4 を実質的に改訂したデータモデル**になっているが、spec_gj1.1.md は旧フィールド名のまま。ID-3 の正準バイト列はフィールド名を含むマップなので、**spec のフィールド名と IR のフィールド名が違えば同一論理レコードでも ObjectId が変わる**。例：

| spec §4 | IR |
|---|---|
| `ChangeAnchor.change_id / at_operation` | `change / operation` |
| `RealizationSnapshot.change_id / at_operation / commit_id / tree_hash` | `change / operation / commit / tree` |
| `EvidenceCapsule.subject` | `target` |
| `Attempt.related_requirements` | `requirements` |
| `RewriteRecord.before_operation / after_operation` | `before / after` |
| `DialecticEdge`（単一型 + kind） | 5 edge schema + EdgeConfirmation |
| `ChangeAnchor.snapshot: RealizationSnapshotId` | `snapshot: RealizationSnapshot`（埋め込み） |

**修正:** spec を 1.2 に改訂して §4 を IR に合わせるのが筋（IR の命名の方が簡潔で一貫している）。少なくとも「IR がレコード型・フィールド名の正規形であり、spec §4 は旧版」とヘッダに明記しないと、spec を読んだ実装者と IR を読んだ実装者でハッシュが分かれる。

### R2. A2/A3 が未着手のまま

- **A2:** DialecticEdge の分割は維持。辺の動作は確定した（公開時に必ず EdgeConfirmation）ので、残るのは record_type の正準形だけ — R1 の spec 改訂で一緒に解消できる。
- **A3:** `ChangeAnchor.snapshot` は依然として `RealizationSnapshot` の埋め込み。`RealizationSnapshotId` が存在せず、spec CA-1 の「スナップショットを同じトランザクションで固定」の参照構造が失われている。実害：同一スナップショットの共有不可、CA-2 の照合対象の同一性がアンカー経由でしか取れない。`snapshot = "RealizationSnapshotId"` に変えるか、spec CA-1 を「スナップショットはアンカーに埋め込む」と改訂するか。

### R3. PM-2 の影響候補・参照経路の出力がない（B2 未解消）

`DecisionSummary`/`DerivedResult` に「どの更新がどの参照経路でこの判断を影響候補にしたか」を返すフィールドがない。`gj status` の中核機能（§8.5）なので、`DecisionSummary` に `reevaluation = [{judgment, trigger, path}]` 相当を追加するか、`missing: Diagnostic[]` で代替するならその旨を明記。

### R4. IndependentAppend の対象範囲の確認

publish notes のホワイトリスト：`Attempt, AttemptResult, Proposal, EvidenceCapsule/EvidenceEvent, 既存座標を指す ContextSnapshot`。以下が含まれない：

- `RealizationLink` / `LinkRetraction`（実体化の記録）
- `RewriteRecord` / `CodeConflict` / `CodeResolution` / `ChangeAnchor`（jj 観測の取り込み）
- `Requirement` / `Authority` / `AuthorityChange` / 辺レコード / `Conflict` / `PremiseManifest`

これらは全て EvaluatedWrite（evaluation_cut 必須）になる読み。**jj の観測取り込みごとに評価切断面を組み立てるのは重い** — 観測は事実の記録であり判断ではないので、IndependentAppend に含めるか、第三の mode（ObservationImport 等）を設けるかを確認したい。RealizationLink も「リンクを貼る」だけなら軽い操作のはず。

### R5. genesis の grantor が依然として必須

read_revision notes「初期 TX に初期管理者の Authority と Ruleset を同梱」で方向は示されたが、`Authority.grantor: PrincipalId` は必須のまま。genesis 権限の grantor に何を入れるか（自分自身？ sentinel？）が未定義。`AuthorityChange.judgment` 必須も同様 — genesis では AuthorityChange を発行しない設計なら、その旨を明記するか grantor/judgment を optional に。

### R6. Scope のキー命名が三重で混乱

`Scope.inventory_key: string?`（一覧 ID）、`Scope.inventory_scope_key: ObjectId?`（述語正準化キー？）、`InventoryObservation.scope_key: ObjectId`（必須）。Scope 側は `inventory_scope_key`、Observation 側は `scope_key` で名前が違い、optional 性も違う。SC-2 の照合には「一覧 ID + 述語キー + 期待メンバー集合」の対応が必要なので、命名を揃える（例: 両方 `inventory_key` + `predicate_key`）か、対応関係を design_notes に明記。

---

## 残る小項目（前回 D/E 群の未対応分）

- `EvidenceCapsule.support_strength: string` — enum 化の余地
- `RewriteRecord.provenance: ObjectId` — 出所情報にコンテンツハッシュを要求するのは型が強い可能性
- `CodeResolution.chosen_sides: string[]` — `CodeConflictSide.label` 参照の一意性検証なし
- `Attempt.requirements` 必須 vs spec `related_requirements?` 任意（省略=キー省略の区別）
- `Claim.references: SubjectRef[]` — SubjectRef に evidence がなく、Claim から証拠を直接参照できない（Reason 側で補完はされている）
- `mod.workflow` の require が mod.jj/mod.verification を含むが直接使用していない（過剰）
- `func.canonicalize_record` の input/output が WriteCommand→WriteCommand — 実際はレコード列を正準化するはずで、シグネチャが実態とずれている（design_notes の置き場としては許容だが）

---

## Behavior IR の評価

3 モデルの位置づけを正直に評価する：

- **`ledger_replay`**: stale parent がキーを消費しない・同一入力再送がコミット済み結果を返す・異入力が拒否、を状態機械で探索。invariant は実際に検査可能で、意味のあるモデル。
- **`grounded_cut`**: `iterate` action が grounded extension の式を反復適用して不動点に到達させ、`save_first`/`finish` が式の値と一致することを要求 — **これは実際に計算を回している**。2 判断・辺 4 パターン・置換範囲内外の組合せを 106 状態で網羅しており、VS-1/VS-3 の核を有限モデルで検証した良い例。`live_missing` は a,b に影響しないため `same_cut_same_result` はほぼ自明だが、決定性の確認としては機能している。
- **`authority_revocation`**: **トートロジー気味**。`confirm_after` の update が `confirmed_after_revoke = child_granted and parent_granted and not revoked` を直接書き込み、guard が `revoked` を要求するためこの値は常に false → invariant `not (revoked and confirmed_after_revoke)` は**構造上絶対に違反できない**。仕様の意図を文書化したモデルであって、実装や規則の矛盾を検出する力は弱い。強化するなら「試行」と「成否」を分け、成功条件を別の式で計算させる等の工夫が要るが、Behavior IR の表現力（guard+update のみ）では限界がある。害はないので、このまま「意図の文書化」として使うなら問題ない。

全体として、Behavior IR は「spec の規則を状態機械として書き下し、探索で矛盾や到達不能を探す」用途には有効。実装の正しさを検証するものではない点は共通認識としておくとよい。

---

## 修正優先順位

1. **R1** — spec §4 を IR に同期（spec 1.2 化 or 「IR が正規形」明記）。フィールド名レベルの差はハッシュに直結するため最優先。
2. **R2** — A3（RealizationSnapshotId）と A2（DialecticEdge）の正準形確定。R1 と同時に解消可能。
3. **R3** — PM-2 出力フィールド。`gj status` の実用性に関わる。
4. **R4** — IndependentAppend 対象の確定。jj 観測取り込みのコスト構造に関わる。
5. **R5/R6 + 小項目** — genesis grantor、Scope キー命名、残りの型の詰め。

`surc check`/`verify`/`plan` は全て健全。設計は spec の意味論をほぼ完全に IR 化しており、残課題は「spec 文書との同期」と「出力契約の微修正」に収束している。

---

*レビュー終了*
