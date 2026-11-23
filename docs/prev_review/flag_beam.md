# gj 仕様書レビュー (flag_beam)

対象: `docs/spec_gj.md` (v0 Draft)
レビュー日: 2026-11-19

---

## 総合評価

設計意図 (三同一性の分離、受理の行為を一級オブジェクト化、導出ステータス、一方向劣化) は一貫しており、v0 スコープ (§12) も現実的。最大のリスクは **H-1〜H-4 の「未定義の同一性/座標/言語」** で、これらは実装開始前に仕様化しないと content-addressed store の hash 計算と drift detection の実装がブロックされる。

---

## Critical / High

### H-1. content-addressed と self-referential id の矛盾 (§5 冒頭, §5.1)

「すべての格納オブジェクトは immutable かつ content-addressed」としながら `Judgment.id: JudgmentId` をフィールドに持つ。`supersedes`/`derived_from` が id を参照するため、id を content hash にすると hash 計算に id が入り循環する。`JudgmentId` の生成規則 (hash か別識別子か、canonical form から id を除外するか) を明示しないと実装不能。OQ に追加推奨。

### H-2. 「切断面 (cut)」の定義欠落 (PL-2, PL-5, VS-1, VS-3, GC-1)

弁証面は「cut ごとのグラフの族」、ステータス導出・GC ルート・再未解決化がすべて cut に依存するが、cut = jj の `OperationId` なのか、change の revision なのか、wall-clock なのかが未定義。`ChangeAnchor.at_operation` と整合させるなら cut = operation と明示すべき。jj の op log は concurrent operation を許す (DAG) ため「現在の cut」の選択規則も必要。

### H-3. `JudgmentId` と content-addressed の関係 (H-1 の派生)

id が hash ならフィールドは冗長、別識別子なら content-addressed の意味が弱まる。どちらを採るか仕様化必要。

### H-4. `ScopePredicate` 言語の決定可能性 (OQ-2, SC-2)

drift detection が中核述語であり、決定可能性が gj の健全性に直結する。v0 の「module / platform / trust domain 等の有限ソート上の論理式」は例示に留まり、量化子の有無・閉包性・評価アルゴリズムが不明。OQ-2 を v0 必須仕様に格上げ推奨。

---

## Medium

### M-1. 未定義型の列挙 (§5)

`SymbolRevision`, `Claim`, `JudgmentExpr`, `EvidenceStrength`, `ScopePredicate`, `ExtractorRef`, `DetectorRef`, `AttestorId`, `RunnerSpecId`, `CriterionId`, `EnvironmentSnapshotId`, `ObjectSetId` 等が参照されるが定義なし。最低限 v0 で使うもの (Claim, JudgmentExpr, EvidenceStrength) は §5 に追記。

### M-2. active Conflict の定義 (GC-1)

GC ルートに「現在 active な Conflict の participants」が含まれるが、Conflict に status フィールドはなくステータスは導出。「active」 = 未解決 (ResolveConflict effect を持つ judgment が現在の cut の extension にない) と定義すべき。

### M-3. GC 辺の方向性 (GC-2)

defeat された judgment が defeat している judgment から到達可能、の「到達可能」の辺 (`defeats`? `supports`?) と方向を明示。現状は GC 実装時に解釈が分かれる。

### M-4. ステータス合成順序 (VS-3)

系譜面 (supersedes 閉包) / 弁証グラフ / drift detection の三者は「独立に計算可能で、合成順序を仕様化する」とあるが順序が書かれていない。例: drift した judgment は defeated でも premise_drifted で上書き? 優先順位を定義。

### M-5. `AuthorityRef` と `AttestorId` の関係 (§5.5, §8)

Attested evidence の attestor と judgment の authority が同一概念か別か不明。権限失効 (SE-2) が evidence の attestor にも波及するかを明示。

### M-6. JD-1 文言の曖昧さ

「acceptance strength は永続属性ではなく、変更は supersedes」— strength は `Judgment.acceptance` に永続保存される。意図は「strength の変更 = 新 Judgment (supersedes)」と思われるが、現文は「永続属性ではない」と「struct に acceptance フィールド」が矛盾に読める。文言整理推奨。

### M-7. SE-1 鍵管理の欠落

private evidence store の暗号化・鍵のライフサイクル (ローテーション、失効、復旧) が未定義。OQ にもない。秘匿要件の核心なので追加推奨。

### M-8. ID-4 git notes の理由が不正確

「push で伝播しない」— 実際 `refs/notes/*` は push 可能 (デフォルトの push 対象に含まれないだけ)。正確には「デフォルト push に含まれないため伝播しない」。理由を修正。

### M-9. Status 行が不完全

L1: `Status: Draft /` の末尾が空。

---

## Low

### L-1. `RealizationRole::Compensates` の用途不明 (§5.2)

例示または削除。

### L-2. `PremiseManifest.environment_snapshot` と `EvidenceCapsule.Replayable.environment` の重複 (§5.3, §5.5)

関係 (同一? 派生?) を明示。

### L-3. `derived_from` と `supersedes` の DAG 関係 (PL-1)

別 DAG か統合 DAG か。GC の到達可能性計算に影響。

### L-4. §10 に実装詳細 (jj-lib カスタムバックエンド) が混入 (§0 で「実装スケジュールは含まない」と宣言)

§12 v0 スコープに統合するか、実装ノートとして分離。

### L-5. §0 で列挙した 7 懸念 → 要件 ID のマッピング表がない

レビュー可能性のため追加推奨:

| 懸念 | 要件 ID |
|---|---|
| 二重参照の従属性 | CA-1 |
| 有効性の導出化 | VS-1 |
| 証拠の劣化遷移 | EV-2 |
| 矛盾とトレードオフの型的区別 | CF-2 |
| GC ルートの弁証的定義 | GC-1 |
| 停止性の階層打ち切り | JD-2 |
| 判断集約問題 | AG-1 |

---

## 推奨アクション

1. OQ リストに H-1, H-2, H-4 を追加 (または v0 必須仕様に格上げ)。
2. M-1 の型定義 (Claim, JudgmentExpr, EvidenceStrength 等) を §5 に追記。
3. M-2 (active Conflict 定義), M-3 (GC 辺の方向), M-4 (合成順序) を §6/§7 に追記。
4. M-8, M-9 の小修正。
5. L-5 のマッピング表を §0 に追加。
6. M-7 (鍵管理) を OQ または §8 に追加。
7. M-5 (AuthorityRef と AttestorId) を §5.5 または §8 に明示。
8. M-6 (JD-1 文言) の整理。
9. L-1〜L-4 の小修正。
10. H-3 (JudgmentId 生成規則) を §5.1 に追記。
11. H-4 (ScopePredicate 言語) を v0 必須仕様に格上げ。
12. H-2 (cut 定義) を §4 または §6 に追記。
13. H-1 (content-addressed と self-referential id) の解決方針を §5 冒頭に追記。

---

*レビュー終了*
