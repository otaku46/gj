# gj Spec1.1 レビュー (review_beam)

対象: `docs/spec_gj1.1.md`（Versioned Judgment Graph, Draft）
レビュー日: 2026-11-20
基礎仕様: `docs/spec_gj.md`

---

## 総合評価

前回レビュー（beam/deepseek/longcat）の主要指摘は概ね反映されている。CutRef、content hash からの id 除外、弁証辺の独立化、Evidence の RecordedOnly/Unavailable、Authority/Agent の SubjectRef 追加、superseded の明示化、Conflict の stale/unknown、GC の空拡張時の安全側などは改善済み。残る問題は主に「型の所在」と「導出規則の明文化」で、実装ブロッカーは H-2/H-3/H-4 あたり。

---

## High

### H-1. PL-2 の辺語彙に `AcknowledgesTension` が欠落
CF-1 は GoalTradeoff の管理を `AcknowledgesTension` 辺に委ねるが、PL-2 の列挙（Supports/Qualifies/Defeats/Resolves）に含まれない。§4 の型表にも辺レコード種別がない。
- 修正: PL-2 の辺列挙に `AcknowledgesTension { from, conflict, guard? }` を追加し、CF-1 と整合させる。

### H-2. `EvidenceId` と content-addressing の関係が未定義
EV-2/GC-2 は「同じ EvidenceId を指す別の追記イベント」で閉包廃棄や attestation 追加を表すが、ID-2 では ObjectId が内容ハッシュ。同じ EvidenceId のまま内容が変わると content-addressing と矛盾する。
- 修正: 論理 `EvidenceId` と内容 `ObjectId` を分離し、版チェーンで結ぶか、状態遷移を新 EvidenceCapsule + リンクとして記録する規則を明記する。

### H-3. `supersedes` の導出規則が未確定（DeepSeek J 残存）
VS-1 §3 で置き換え済みを `superseded` とするが、§4 extension 計算から除外されるか、暗黙 defeat に翻訳されるかが不明。また「同じ照会範囲」の判定基準がない。
- 修正: `superseded ⇒ 同一 subject 上の適用候補から除外` を明記し、scope の一致規則を SC-1 に寄せる。

### H-4. `RealizationSnapshot` 型が未定義
CA-1/CA-2 で参照されるがフィールド（ChangeId、at_operation、CommitId/TreeHash、取得 provenance、欠落情報）がどこにも定義されていない。
- 修正: §4 の型表または CA-1 直下に `RealizationSnapshot` の必須フィールドを追加する。

---

## Medium

### M-1. 台帳リビジョンの型が未定義
PL-4/ID-4 で「親リビジョン」「固定リビジョン」を前提とするが、リビジョンが順序付き ID なのかハッシュなのかが未規定。`CutRef.ledger_revision` の具体型も不明。
- 修正: リビジョンを `(revision_id, parent_revision_id, content_digest)` の形で定義し、ID-4 の並行更新検証をこの上で述べる。

### M-2. 統合判断の「案ごとの採否」スキーマがない
§8.3 と MVP-1 は「比較した案ごとの採用・部分採用・却下・延期・保留と理由」「部分採用時の箇所/条件」を要求するが、Judgment のフィールド仕様にない。
- 修正: Judgment に `adoption: Vec<AdoptionDecision { proposal, outcome, rationale, scope? }>` 相当を追加するか、専用レコードを定義する。

### M-3. 「両立しない適用判断」の判定規則がない
VS-2 は複数の両立しない適用判断が残れば `Conflict` を返すが、両立性の判定（同一 subject で結論が異なるか、Conflict オブジェクトの存在か）が未定義。
- 修正: 同一 subject かつ結論が異なる適用候補の存在、または participants に含まれる Conflict の active 性を条件として明記する。

### M-4. 保護切断面（protected cut）の選定規則がない
GC-1/GC-2 は「保護した切断面」を保持根拠にするが、どの CutRef が保護対象か（参照されているもの、明示指定、全 CutRef など）が不明。
- 修正: 少なくとも「任意の公開済みレコードの CutRef」と「明示的に保護指定された CutRef」を保護対象とする規則を追加する。

### M-5. Scope の監視フラグが未定義
SC-2 は「外延の変化を監視する Scope」を前提とするが、Scope が監視対象かどうかを表す属性が SC-1 の属性列挙にない。
- 修正: Scope に `monitored: bool` または監視対象の有限一覧を含める。

### M-6. 型表の網羅性
§4 のレコード表に `DialecticEdge`, `CutRef`, `ChangeAnchor`, `RealizationLink`, `RealizationSnapshot`, `Scope`, `PremiseManifest` が含まれない。参照は多いが正規レコードかどうかが曖昧。
- 修正: content-addressed オブジェクトかどうかを表に明示する。

### M-7. 辺の「確定（confirmed）」判定の所在
PL-2 は「始点の判断を確定した主体または同等権限を持つ主体が確定する」辺を要求するが、辺レコードに確定状態/確定主体をどこに持つかが曖昧（記録主体と確定主体の区別）。
- 修正: 辺レコードに `confirmed_by: AuthorityRef` または `confirmed_at_cut` を追加する。

---

## Low

- L-1. `AcknowledgesTension` に guard（Scope）を持たせるか未定義。他の辺と揃えるなら guard を追加。
- L-2. 前回 OQ（weighted semantics、ScopePredicate 言語、語彙拡張コスト）が §11 として残っていない。v0 外に置くなら「v0 対象外」と明記した節を残す。
- L-3. `ContextSnapshot` の内容（観測値・到達不能観測元・不明属性・証拠可用性評価の入力）の具体スキーマがない。
- L-4. `ruleset_version` のバージョン付け対象（語彙・解決・検証義務導出規則）の粒度が未定義。
- L-5. `Conflict` の証拠参照が「任意」だが、検出根拠の trust 評価（CF-3/OQ-4）との関係が未整理。

---

## 推奨修正順序

1. H-2（EvidenceId 版管理）と H-1（辺語彙）を先に確定（他に波及）。
2. H-3（supersedes 導出）と H-4（RealizationSnapshot）を CA/VS と合わせて確定。
3. M-1〜M-4（リビジョン型、採否スキーマ、両立性、保護 cut）。
4. M-5〜M-7 と Low 項目。

概念設計としての骨格は前回レビュー反映によりかなり健全化している。残りは主に「型の所在」と「導出規則の明文化」で、実装ブロッカーは H-2/H-3/H-4 あたり。
