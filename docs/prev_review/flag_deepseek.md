# docs/spec_gj.md レビュー指摘 (2026-11-19)

対象: `docs/spec_gj.md` (Versioned Judgment Graph 要件定義 v0, Draft)
結論: 骨格は妥当。**v0 実装を止める欠陥 3 件 (A/B/C)、スキーマの穴 4 件 (D–G)、意味論の未確定 4 件、保持/GC の不整合 4 件**。

---

## 0. 指摘一覧

| # | 重大度 | 指摘 | 該当箇所 |
|---|---|---|---|
| A | 致命 | 弁証面のエッジが格納基盤として存在しない (`supports` / `qualifies` が無い、`defeats` は二重表現) | PL-2 vs §5 |
| B | 致命 | 「Attested への格下げ」が未検証を検証済みに読み替える | EV-2 / EV-3 |
| C | 致命 | 切断面 (cut) の同一性が未定義 | PL-2, PL-5, VS-3 |
| D | 高 | `SubjectRef` に Authority/Agent が無く SE-2 が表現不能 | §5.1, §8 |
| E | 高 | 未実体化の判断 (コード以前の受理) を表現できない | §5.2, IN-3 |
| F | 高 | `Acceptance` / `AuthorityRef` / `JudgmentExpr` が型未定義で CLI が成立しない | §5.1, §12 |
| G | 高 | 語彙バージョンが Judgment に無く、語彙拡張が過去の判断の意味を書き換える | JD-2, JE-1 |
| H | 高 | VS-3 が「合成順序を仕様化する」と約束して仕様化していない | VS-1/VS-3 |
| I | 高 | `undecided` / `stale_but_suggestive` が状態集合に無い | VS-1, EV-6 |
| J | 高 | `supersedes` が弁証面の攻撃に翻訳されるか未定義 | PL-1, VS-3 |
| K | 高 | `Conflict` の鮮度 (drift) が未定義なのに GC ルートがそれに依存 | §5.6, GC-1 |
| L | 高 | GC の健全性性質が未要求 (刈り込み後のステータス不変) | §7 |
| M | 中 | GC-4 の保持内容と `EvidenceCapsule` のフィールドが一致しない。hash のみの保持は監査不能 | GC-4, §5.5 |
| N | 中 | SE-1(秘匿)と content-addressing が衝突 (redact で参照が dangle) | SE-1, EV-3 |
| O | 中 | `realization_digest` を anchor に持つのは ID-2 と緊張 (benign amend で検証失敗) | CA-1, CA-2, ID-2 |
| P | 中 | 正準エンコーディング / `id` のハッシュ除外 / `Timestamp` が未規定 | §5 |
| Q | 中 | 索引が存在せず `gj why <change>` の逆引きが実装不能 | §12 |
| R | 中 | authority が未検証。かつ grounded では `acceptance`/`authority` が効果ゼロ | JD-3, VS-2 |
| S | 中 | ScopePredicate を v0 で固定しない (SC-3) のは SC-2 の drift 検出と衝突 | SC-2, SC-3 |
| T | 低 | Conflict participants のハッシュ閉路制約が未明記 | §5.1, §5.6 |
| U | 低 | 表記の不整合 (`Status: Draft /`、`ratifies`/`weakens` 未使用、JD-1 の文言) | 全体 |

---

## 1. 致命 (A / B / C)

### A. 弁証面のエッジが一級オブジェクトでない

PL-2 は `supports / conflicts / defeats / qualifies / resolves` を宣言するが、スキーマ上に存在するのは:

- `conflicts` → `Conflict` オブジェクト
- `defeats` → `JudgmentEffect::Defeat`
- `resolves` → `JudgmentEffect::ResolveConflict`

`supports` と `qualifies` は**どこにも格納されない**。加えて `Defeat` は「判断の内容 (effect)」と「PL-1/PL-2 のエッジ」の二重表現で、片方だけ書かれた状態を作れる。PL-2 を「グラフの族」と呼ぶ以上、エッジはクエリ対象の実体でなければならない。

修正案:

```rust
enum DialecticEdge {
    Supports   { from: JudgmentId, to: JudgmentId, witness: Option<EvidenceId> },
    Qualifies  { from: JudgmentId, to: JudgmentId, guard: Option<Scope> },
    Defeats    { from: JudgmentId, to: JudgmentId, guard: Option<Scope> },
    Resolves   { from: JudgmentId, conflict: ConflictId },
    // conflicts は Conflict オブジェクト(ハイパーエッジ)が担う
}
```

代替: `JudgmentEffect` を**エッジの唯一の生成源**と宣言し、`Conflict` 以外のエッジは effect から導出すると明記する。現状の併存は不整合の温床。

### B. EV-2/EV-3 の「Attested への格下げ」は意味が反転している

`Attested` は「信頼された attestor が検証した」状態。閉包を失った `Replayable` は「**誰も検証できない**」状態であって、attestor が生まれるわけではない。EV-2 の一方向遷移を文字通り実装すると、GC が未検証の主張を「attested by X」に昇格させる。EV-3 の「削除ではなく格下げ」は監査上正しいが、行き先が間違っている。

修正案:

```rust
enum EvidenceStanding { Replayable, Attested, Lapsed }  // Lapsed = 閉包喪失・再検証不能
```

- `Lapsed` は claim を支持しない(「かつて支持した事実」のみ保持)。
- 遷移: `Replayable → Lapsed`(閉包喪失)、`Replayable → Attested`(attestor が再検証した場合のみ)、`Lapsed → Attested` も attestor の再検証がある場合のみ。
- `Lapsed` は EV-6 の `stale-but-suggestive` とは別概念(前者は証拠の等級、後者は判断の導出状態)。

### C. cut の同一性がない

PL-2「時間切断面ごとに計算されるグラフの族」、PL-5「新しい切断面における extension からの離脱」、VS-3「現在の切断面」——すべて中心概念だが、**cut を何で名指すかが一度も定義されていない**。`OperationId` なのか、台帳自身の追記位置なのか、両者の対なのか。これが無いと `gj status` の再現性が定義できず、PL-5 の「導出」も検証不能。

修正案:

```rust
struct CutRef {
    jj_op: OperationId,      // 系譜面・実体化面の座標
    ledger_head: ObjectHash, // Judgment store の追記位置
}
```

VS-3 の導出は `CutRef -> StatusMap` の純関数と規定する。決定性・再現性はこの型に依存する。

---

## 2. スキーマの穴 (D–G)

### D. `SubjectRef` に Authority/Agent がない

SE-2 は「権限の失効・委譲はそれ自体が Level 2 の判断として記録される」と要求するが、`SubjectRef` は `Change | Judgment | Conflict` のみ。権限についての判断は subject を持てない。

修正案: `SubjectRef` に `Authority(AuthorityId)` / `Agent(AgentId)` を追加。

### E. 未実体化の判断を表現できない

`ChangeAnchor` は `change_id` 必須 (CA-1)。したがって「この設計方針で進めよ」「この計画を受理する」という**コード以前の受理**は subject を持てない。G-3a は判断が orchestration の副産物であることを要求するが、判断は実装より前に出る。IN-3 の intent 仮説もこれで詰まる。

修正案: `SubjectRef::Proposal(ObjectHash)`(plan / spec / intent のハッシュ)を追加し、`at_operation` なしの `AnchorRef` を許す。

### F. 必須フィールドの型が未定義で v0 CLI が成立しない

`Acceptance`(強度・成熟度・敗北耐性)、`AuthorityRef`、`JudgmentExpr`、`Claim`、`ScopePredicate` が未定義のまま必須フィールド。OQ-3(`JudgmentExpr`)を v0 まで先送りすると `gj accept` は入力スキーマを持たない。

修正案: v0 は「タグ + 自由文 + 参照オブジェクト集合」の固定スキーマに pin する。少なくとも:

```rust
struct Acceptance { strength: Level, maturity: Level, defeat_tolerance: Level } // 有限ソート
```

### G. 語彙バージョンが Judgment に無い

RefineVocabulary (JD-2 / JE-1) は語彙を拡張するが、各 Judgment がどの語彙で書かれたか記録されない。拡張後に過去の判断が再解釈され、意味が遡って変わる。これは supersedes(判断の変更)では表現できない種類の改変。

修正案: `Judgment` に `vocabulary: VocabularyId` を追加。または「RefineVocabulary 以降の全 Judgment は新語彙を継承し、旧語彙の解釈は不変」という規則を明文化。

---

## 3. 意味論の未確定 (H–K)

### H. 合成順序が未仕様

VS-3 は「三者は独立に計算可能で、合成順序を仕様化する」と書くが、仕様化していない。`premise_drifted` と `defeated` が同時成立したら何か、`superseded` された判断は extension に入るか、が未定義。

修正案: §6 に優先順位付き規則表を置く。例:

```
drifted > defeated > superseded > undecided > valid        (根拠を各段に付す)
```

### I. 状態集合が不完全

- VS-1 の 5 状態に grounded semantics の「未決」(`undecided`)が無い。grounded は奇数長の攻撃閉路を未決のまま残す。
- EV-6 の `stale-but-suggestive` も VS-1 の表に無い。証拠の導出状態と判断の導出状態が別語彙で書かれている。

修正案: v0 の状態を単一の enum で完全列挙する(上記 H の表と同一箇所)。

### J. `supersedes` から攻撃への翻訳が未定義

系譜面は弁証面と独立に計算されると書かれる (VS-3) が、J2 が J1 を supersede したとき J1 が extension に残れば「現在の結論」が二重になる。

修正案: `supersedes ⇒ 同一 subject 上の暗黙 defeat` を要件化する。`weakens` は guard 付きの弱い defeat として定義するか、v0 から削除する。

### K. Conflict の鮮度が未定義

判断には drift があるのに、`Conflict` には無い。`theory_state` が漂流した衝突は active か? GC-1 のルート定義(「現在 active な Conflict の participants」)がこれに依存する。

修正案: Conflict のステータスも導出値とし、`active / resolved / stale / undecided` を定義。`stale` の衝突は participants をルートにしない。

---

## 4. 保持・GC (L–N) と実装面 (O–R)

### L. GC の健全性性質が未要求

- GC-1 のルートは導出値 (extension) に依存するが、導出はデータを必要とする。自己言及を避けるには「スナップショット上の純関数として計算し、刈り込みは単調」と規定する必要がある。
- 「刈り込み後も保持された判断のステータスは不変」を性質として書くべき。`Conflict` の active 判定と `undecided` ノードの扱いで破れうる。`gj gc --dry-run` (§12-5) の受け入れ条件はこれ。

### M. GC-4 とスキーマの矛盾

GC-4 は capsule が「ハッシュ・抽出者・抽出方法・**最小反例**」を保持し続けると主張するが、`EvidenceCapsule` に最小反例のフィールドがない。また hash だけ残しても監査不能(元オブジェクトが消えれば hash は vacuous)。

修正案: `extract: ObjectHash`(自己完結した抜粋・最小反例)を必須にする。または「監査可能」の主張を「来歴の追跡のみ可能」に弱める。

### N. SE-1 と content-addressing の衝突

秘匿 artifact を redact するとハッシュが変わり、台帳の参照が dangle する。commitment(hash + 鍵)または verifiable encryption を要求に追加しないと、SE-1 と EV-3 のどちらかが破れる。

### O. `realization_digest` は ID-2 と緊張する

CA-1/CA-2(b) は realization を anchor 内に物質化する。しかし意図的な commit メタデータ編集だけで realization が変わり、anchor の自己検証が benign に失敗する。

修正案: realization の物質化は anchor ではなく別オブジェクト(`RealizationSnapshot`)に置き、evidence (Attested) として参照する。`JudgmentId` を commit hash に依存させない。

### P. 正準エンコーディングが未規定

`JudgmentId` を内容ハッシュにするなら、正準エンコーディング(例: DAG-CBOR)と `id` フィールドのハッシュ除外が必要。未規定だと実装間で ID が一致しない。`Attested.captured_at: Timestamp` もハッシュ入力を非決定にする(timestamp は符号対象から外すか、丸める)。

### Q. 索引が存在しない

append-only な content-addressed store には列挙手段がない。`gj why <change>` は change→judgment の逆引きを要求する。単一の可変コンポーネント(`ref-log` あるいは `IndexRoot: ObjectHash`)を明示しないと §12 の v0 が動かない。

### R. authority が未検証、かつ v0 では効果ゼロ

- 必須 (JD-3) だが署名もトラストモデルもない。ローカル単一書き手なら「v0 の信頼モデルは単一書き手・authority は自己申告」と明記しない限り装飾になる。
- VS-2 の grounded は `acceptance` / `authority` を一切使わない。必須なのに効果ゼロのフィールドを agent に書かせるのは G-3a に反する。v0 で最低 1 つの用途(undecided の tie-break、guard 付き Prioritize の順序など)を pin するか、v0 では任意項目に落とす。

---

## 5. 低 (T / U)

- **T.** `Conflict.participants` に、その Conflict を subject に取る Judgment を含めるとハッシュ閉路で構成不能。制約として明記する(意図通りなら「解決判断は participant になれない」が仕様になる)。
- **U.** 表記の整理: `Status: Draft /` の空欄。PL-1 の `ratifies` / `weakens` がスキーマに無い。JD-1「acceptance strength は永続属性ではない」は `acceptance` が immutable なフィールドであることと字面上矛盾(言いたいのは「変更は supersedes のみ」)。`PremiseManifestId` と `ObjectHash` の使い分け。

---

## 6. 修正順序

1. `CutRef` の定義 (C)
2. §6 の状態集合の完全列挙 + 合成規則表 (H, I)
3. `DialecticEdge` の一級化と effect との関係の一本化 (A)
4. `EvidenceStanding::Lapsed` の導入と EV-2/EV-3 の書き換え (B)
5. `SubjectRef` 拡張 + 索引/正準符号化の要件化 (D, E, P, Q)

1–4 は相互依存が強く、まとめて 1 回で書き換えるのが安全。5 は独立。OQ-1 (weighted) と OQ-6 (語彙拡張コスト) は v0 の外に置いてよいが、その場合 `acceptance` / `authority` を必須にしないこと。
