# gj 要件定義レビュー (spec_gj.md v0)

**対象:** `docs/spec_gj.md` (346 行)
**判定:** 概念設計は合格。v0 着手には 4 点の追加規定が必要。

方向性（三同一性の分離、状態を保存せず導出、証拠の一方向劣化、矛盾/トレードオフの型分離）は妥当で、設計議論の産物として密度が高い。ただし v0 の `gj status` / `gj gc --dry-run` を実装可能な形に落とすには、意味論・ライフサイクルの核心に自己矛盾と未定義が残っている。以下、重要度順。

---

## 重大（v0 の `gj status` / GC を止める）

### 1. `cut`（時間切断面）が未定義

PL-2 (66)、VS-2 (276)、GC-1 (284) がすべて「現在の切断面」を前提にするが、cut が何か（時刻か operation id か Judgment 集合か）の定義が無い。extension も GC ルートも計算できない。

→ §5 の前に Cut の定義と同一性基準（どの operation を座標にするか）を置く。

### 2. GC-1 × grounded の空拡張 → 全刈り込み

GC-1 (284) はルートを「extension に属する Judgment + active Conflict の participants」に限定する。grounded extension は偶数長の相互 defeat サイクルなどで空になりうる（VS-2, 276）。空だと active Conflict が無い限りルート = ∅ で、全 Judgment が GC 対象になる。Defeat は Conflict オブジェクトを必ず伴うわけではないので、純粋な dialectic ループでは即座に起きる。

→ 空拡張時の安全側フォールバック（未 superseded の全判定を保留、または preferred/candidate の和集合をルートにする）を必須化すべき。

### 3. Dung への写像が未定義

PL-2 (66) の 5 関係（supports / conflicts / defeats / qualifies / resolves）と Conflict ハイパーエッジを、VS-2 (276) の「Dung 系 extension」にどう変換するかが無い。supports / qualifies / resolves は attack ではない。

→ attack になるのは defeats だけ、conflict は conflict-free 制約、supports は重み、といった変換規則を明示。

### 4. 前提 drift 検出が実装不能

SC-2 (163) は「実装可能でなければならない」、VS-3 (278) は (c) の照合を必要とする。しかし (a) ハッシュする「現在の世界状態」の導出元（theory_state / dependency / environment / policy が何のハッシュか）が無く、(b) ScopePredicate 言語は OQ-2 に棚上げ。さらに §12 (335-341) の v0 スコープに scope predicate も drift detection も含まれていないのに `gj status` が入っている。

→ 有限ソート + 記号集合の最小語彙と「current state の再計算手続き」を §12 に追加。

### 5. `extension: Option<ObjectHash>` (157) が SC-2 を無効化

extension が None の判断は drift 検出不能で、SC-2 の中核述語が成立しない。

→ Level 1 は extension 必須にするか、None 時のステータス（`unknown` 等）を定義。

---

## 重要（データモデルの整合）

### 6. CA-1 (132) ↔ CA-2 (134) の矛盾

CA-1 は realization_digest を「独立参照ではなく従属的」と言い、CA-2(b) は物質化を必須とする。物質化した時点で独立コピーであり、op log との乖離が起きうる。

→ (b) を採用するなら「digest が権威値、op log はヒント」と明記し、CA-1 の不変則は (a) 適用時のみに限定。

### 7. 証拠格下げ × immutability

§5 (78) は全オブジェクト不変、`Judgment.evidence` は EvidenceId 参照。EV-2 (201) / EV-3 (203) / GC-5 (292) は Replayable→Attested 格下げを要求する。格下げは新 EvidenceCapsule になるが、参照元 Judgment は変えられない。

→ 格下げは「旧 capsule + 新 capsule を linked とする別オブジェクト」として記録し、クエリが chain を辿る、と定義。旧 capsule の GC 条件も。

### 8. SE-1 (298) ↔ §5.5 (170-181)

SE-1 は台帳に「evidence の hash + attestation のみ」と言うが、EvidenceCapsule は claim / scope / closure を台帳に持つ。

→ 台帳に置く最小フィールドと private store に置くフィールドを分割定義。

### 9. PL-5 (72) ↔ GC-1 (284)

「過去の解決行為は不変に残る」が、GC ルートは現 extension + active conflict participants のみなので、解決済み Conflict と resolver / 被解決 judgment が刈られうる。

→ 履歴保持の root 追加（全 Conflict、ResolveConflict / AcknowledgeTension の subject と target）か、「解決履歴は刈らない」原則を明記。

### 10. PL-1 (64) の `ratifies` / `weakens` がデータモデルに無い

Judgment は supersedes / derived_from のみ (95-96)。

→ 4 関係の担い手を構造体か JudgmentEffect に追加。

### 11. SE-2 (300) の権限委譲

「Level 2 の判断として記録」とするが、SubjectRef (99-103) に Authority が無く、JD-2 (108-113) の二階制約とも噛み合わない。

→ SubjectRef::Authority を追加するか、JudgmentEffect として定義。

### 12. VS-3 (278) の合成順序が未定義

「合成順序を仕様化する」と書いてあるのみ。superseded / defeated 判断が dialectic attack に参加するか、drift した判断を extension 計算から除外するかで結果が変わる。

→ 順序を固定（supersede 無効化 → drift 除外 → extension）するか OQ に落とす。

---

## 軽微

- 型不足：`Acceptance` (92)、`EvidenceStrength` (176)、`AuthorityRef` / `AttestorId` / `ExtractorRef` / `DetectorRef` 等。OQ-1 と並行して少なくともスケッチが必要。
- GC 後の dangling 相互参照（Judgment / Evidence / Conflict）。CA-1 は ChangeAnchor のみ禁止している。
- 複数オブジェクト write の原子性・冪等性が無い（Evidence + Judgment + Conflict を跨ぐ transaction）。
- G-3a (23) が OQ-7 (328) に依存する一方、§12.4 (340) は手動 CLI。v0 で自動捕捉を実装するか明示すべき。
- JD-3 (115) と JE-1 (266) の重複。集約。
- `tension_acknowledged` は extension 導出ではなく存在判定。VS-1 (274) の導出根拠を統一。
- 用語集無し（cut / extension / 敗北耐性 / 理論状態）。

---

## 結論

概念設計としては合格。ただし v0 に着手するには、**「Cut の定義」「Dung 写像」「drift 検出手続き」「GC の安全側フォールバック」** の 4 点を本文に落とす必要がある。これらは §11 の OQ に投げると、`gj status` と `gj gc --dry-run` が空転する。要件定義として完結させるなら、別紙の「意味論・ライフサイクル規定」を用意するか、OQ-1/2/4 を v0 必須項目に格上げするのが最小修正。
