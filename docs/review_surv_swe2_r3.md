# gj Surv IR 設計レビュー R3 (review_surv_swe2_r3)

**対象:** `surv/*.toml` + `behavior/*.behavior.toml` + `docs/spec_gj1.1.md` (186 行に改訂)
**前回:** `review_surv_swe2_r2.md`
**検証:** `surc check` パス、`surc verify` 3 モデル PASS (7+106+16=129 状態, 全て exhausted)、`surc plan` 正常

---

## 総評

**R1〜R6 の全項目が解消され、spec §4 が Surv IR を正規形として全面改訂されたことで、spec↔IR↔正準符号化の三者が一本の鎖で繋がった。** もはや「どちらの正準形か」という曖昧さはなく、ID-3 の `record_type` は IR スキーマ名、payload は `fields`、集合一覧は `canonicalize_record`、端点は `from`/`to` ID — 全て一意に定まる。v0 のデータモデルとしては完成度が高い。

---

## R2 指摘の解消確認

| 項目 | 反映 | 判定 |
|---|---|---|
| R1 spec↔IR 同期 | spec §4 が「永続レコードの正規形は Surv-IR」と宣言し、フィールド名は IR に統一。リンクで surv ファイルへ誘導 | ✓ |
| R2/A2 辺の正準形 | spec §4「弁証辺は5種それぞれを独立したレコード種別」「payload に端点 ID の from/to」、`DialecticEdge`/`kind` 廃止を明記。canonicalize notes も「種類ごとのスキーマ名を種別に使い payload に端点 ID の from/to を加える」で一致 | ✓ |
| R2/A3 RealizationSnapshotId | `RealizationSnapshotId` 値型追加、`ChangeAnchor.snapshot` が参照に変更、`JjObservation.snapshots` で先行公開する流れを明記 | ✓ |
| R3 PM-2 影響候補 | `ImpactCause/ImpactStep/ImpactCandidate/ImpactReport` + `func.trace_impact` + `compare_from`（QueryRequest/RationaleQuery/DerivedResult.impact）。spec PM-2 も「更新前と更新後の CutRef」で一致 | ✓ |
| R4 IndependentAppend 範囲 | RealizationSnapshot/ChangeAnchor/RewriteRecord/CodeConflict/RealizationLink（記録済み判断+固定アンカー結合）を追加。CodeResolution/LinkRetraction は EvaluatedWrite と根拠付きで区別 — 観測系は軽く、判断を伴うものは重く、という切り分けが筋として正しい | ✓ |
| R5 genesis | `Authority.grantor` を optional 化し、publish notes「genesis の Authority に限り3つ省略、以後は3つ全て要求、grantor と parent_grant の主体を照合」。`Ruleset.revision_authority` も genesis のみ省略可。spec SE-1 も同期 | ✓ |
| R6 Scope キー | `InventoryKey{inventory_key, provider, scope_key}` + `InventoryBinding{key, baseline_members}` + `Scope.inventory?` に再構成。`scope_key` は「Scope の条件集合を ID-3 で正準化しレコード種別 InventoryScope としてハッシュ化」と導出規則まで明記 — SC-2 の「同じ述語で評価」が具体的な鍵で実現された | ✓ |

その他の追従：ID-3 の record_type 規定、ID-6 の独立追記対象拡張（jj 観測・来歴を含む）、PL-2 の辺を5種の独立レコードに、SC-2 の InventoryBinding 記述、PM-2 の compare_from、VS-4 の判断ごとの結論 — 全て spec 側も更新済みで齟齬なし。

---

## Behavior IR の再評価

`authority_revocation` が全面改訂され、**revision 番号と cached permit のモデルになった**：prepare で revision=1 の permit を cache → revoke で revision=2 → 遅延公開は `revision == 1` を要求して失敗（`late_committed = cached_permit and revision == 1`）→ 過去の確定は `early_revision < revoked_at` で履歴照会に残る。update 式が「親リビジョンで権限を評価する」という規則そのものを計算しており、前回のトートロジー指摘は解消。7 状態と小さいが、失効の時間構造（早い確定は残り、遅い確定は拒否、過去照会は見える）を探索できている。規模は小さいが性質として正しいモデル。

`grounded_cut`（106 状態、不動点反復）と `ledger_replay`（16 状態、冪等再送）は前回評価のまま良好。

---

## 残る小項目（全て軽微・実装時でよい）

- `EvidenceCapsule.support_strength: string` — 値域が未定義のまま。enum 化するなら spec/IR どちらでもよいが、記録者が自由記述すると集計不能になる。
- `RewriteRecord.provenance: ObjectId` — jj op log の参照等「出所」情報にコンテンツハッシュを要求するのは型が強い可能性。実際に何を入れるか実装時に確認。
- `CodeResolution.chosen_sides: string[]` が `CodeConflictSide.label` を参照 — 同一 conflict 内の label 一意性を publish 検証に入れるか、index 参照に変えるか。
- `Claim.references: SubjectRef[]` — SubjectRef に evidence がなく、Claim から証拠を直接参照できない。`Reason` が個別フィールドで補完しているので実害は小さい。
- `Attempt.requirements` は必須配列（空=未指定の解釈）。spec は IR が正規形なので矛盾はないが、「空配列」と「未指定」を区別したい場合のみ `?` 化を検討。
- `mod.workflow` の require が mod.jj/mod.verification を含むが直接使用していない（過剰 require）。
- `func.canonicalize_record` のシグネチャが WriteCommand→WriteCommand — 実際はレコード列を正準化する処理なので、型としては `ObjectId[]→ObjectId[]` 等の方が実態に近い。design_notes の置き場としては許容。
- `Scope.inventory` が単一の `InventoryBinding?` — 1 Scope に複数の監視一覧を載せられない。SC-2「複数の監視条件」は現状 conditions + 単一 inventory の組合せで足りる想定なら問題ないが、複数一覧の同時監視が必要になったら `InventoryBinding[]` への拡張点として認識しておく。

---

## 結論

**spec・Surv IR・Behavior IR の三層が整合し、v0 のデータモデル・導出規則・公開検証・有限モデル検証が揃った。** レビューで挙げた構造的問題は全て解消されており、残りは実装時に詰めればよい精度の問題のみ。実装着手可能な状態と判断する。

---

*レビュー終了*
