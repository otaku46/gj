# gj — Versioned Judgment Graph 要件定義 v0

**Status:** Draft / 
**Depends on:** jj (change identity / operation log), content-addressed object store (将来的に Comp)
**名称由来:** git → jj → gj。三つの同一性(内容・変更・判断)の系譜を名前が畳み込む。表向きは "good job"(型消去された acceptance witness の型回復、という機能記述でもある)。

---

## 0. 文書の位置づけ

本文書は、探索的ソフトウェア開発(agent orchestration / loop engineering)における**受理の行為 (judgment)** を一級オブジェクトとして記録・検証・失効管理する系 gj の v0 要件を定義する。設計議論で指摘された懸念(二重参照の従属性、有効性の導出化、証拠の劣化遷移、矛盾とトレードオフの型的区別、GCルートの弁証的定義、停止性の階層打ち切り、判断集約問題)をすべて要件として反映する。実装スケジュールは含まない。

---

## 1. 目的と動機

**G-1.** ソフトウェアは探索後に確定した経路であり、Git/jj が保存するのは人間(または agent)が選んだ**因果的説明**である。gj は、その選択=受理の行為そのものを、型付き・反証可能・バージョン付きで保存する台帳を提供する。

**G-2.** commit message は歴史的に「受理行為への正当化の添付」を構造的に強制してきた唯一の場所だが、型が空である(前提がハッシュ化されず、強度が記録されず、スコープを機械が問えない)。gj は commit が本来持っていた受理行為としての意味を、機械可読な型として回復・拡張する。

**G-3.** design rationale 研究 (IBIS / QOC) の死因は二つ: (a) 記録者が人間であり言語化コストを払えなかった、(b) 記録が作業の外側にあった。gj は次の二条件を満たさない設計を却下する:

- **G-3a.** 判断の主たる生成者は agent であり、判断は orchestration の**副産物**として記録される。記録のための追加作業を人間に要求しない。
- **G-3b.** gj は独立プロダクトではなく、既存の受理点(jj の change / operation)の**型を濃くする層**として実装される。

**G-4.** 探索履歴の保存問題への最終回答として: 保存対象を先に決めるのではなく、**生きた判断から引用される証拠の再検証に必要な最小閉包**が保持を決定する。保持は判断の関数である。

---

## 2. 非目標

**NG-1.** 新しい VCS ではない。コード状態・変更の同一性は jj/git に完全に委譲する。

**NG-2.** 探索木全体の保存システムではない。raw attempt は保持期限後に GC される前提で設計する。

**NG-3.** 自動推論器ではない。衝突解決は演繹ではなく**アブダクション**(複数の整合的拡張からの選択=設計判断)を含むため、gj は解決を自動化せず、判断とその根拠強度・権限を記録する系に徹する。

**NG-4.** テレメトリ/評価器学習基盤ではない。探索ログのバッチ消費(どの prompt が成功しやすいか等の学習)は別系であり、gj のスコープ外。ただし gj の EvidenceCapsule はその系への入力になりうる。

**NG-5.** 判断集約の自動化はしない(§9 参照)。

---

## 3. 基礎概念: 三つの同一性

**ID-1.** 系は三つの同一性を厳密に区別する:

| # | 同一性 | 担い手 | 所有層 |
|---|--------|--------|--------|
| 1 | 内容の同一性 | CommitId / TreeHash | content-addressed store |
| 2 | 変更の同一性 | ChangeId | jj |
| 3 | 判断の同一性 | JudgmentId | gj |

**ID-2.** 判断を commit hash に結び付けてはならない(1 と 3 の混同: metadata 更新で hash が変わる、多対多が表現できない)。

**ID-3.** 判断を ChangeId に埋め込んではならない(2 と 3 の混同: 一つの change に複数判断、一つの判断が複数 change に実体化する)。

**ID-4.** gj は ChangeId を安定アンカーとして**参照する独立した Judgment ストア**として実装する。git notes 方式(commit の横の可変 metadata)は不採用。死因: push で伝播しない、UI が無視する、多対多が表現できない。

---

## 4. 三つの面 (planes)

**PL-1. 系譜面 (Genealogy).** `derived_from` / `supersedes` / `ratifies` / `weakens`。時間方向の DAG。**非循環を不変則とする。**

**PL-2. 弁証面 (Dialectic).** `supports` / `conflicts` / `defeats` / `qualifies` / `resolves`。**循環を許す**議論グラフ(ハイパーグラフ)。ただし弁証面は単一のグラフではなく、**時間切断面(cut)ごとに計算されるグラフの族**である。系譜面は切断面間の遷移を与える。

**PL-3. 実体化面 (Realization).** Judgment → ChangeAnchor → jj ChangeId → CommitId / TreeHash。コードへの接続。

**PL-4.** 全体構造は「バージョン管理された argumentation framework の族」であり、名称は Judgment DAG ではなく **Versioned Judgment Graph** とする。

**PL-5.** Conflict の「再未解決化」(K → J1 が resolve → J2 が J1 を defeat → K が再び未解決)は**状態変化として保存しない**。それは新しい切断面における extension からの離脱として**導出**される。過去の解決行為(J1 が t1 で K を resolve した事実)は不変に残る。

---

## 5. データモデル要件

すべての格納オブジェクトは immutable かつ content-addressed とする。「変更」は常に新オブジェクト + 系譜参照で表現する。

### 5.1 Judgment

```rust
struct Judgment {
    id: JudgmentId,

    subjects: Vec<SubjectRef>,        // 何についての判断か
    proposition: JudgmentExpr,        // 何を主張・受理するか
    effects: Vec<JudgmentEffect>,     // 世界(語彙・スコープ・優先順位)への作用

    premises: PremiseManifestId,      // 前提の外延スナップショット
    evidence: Vec<EvidenceId>,
    acceptance: Acceptance,           // 強度・成熟度・敗北耐性
    authority: AuthorityRef,          // 権限主体(必須)

    supersedes: Vec<JudgmentId>,      // 系譜面
    derived_from: Vec<JudgmentId>,    // 系譜面
}

enum SubjectRef {
    Change(ChangeAnchor),
    Judgment(JudgmentId),
    Conflict(ConflictId),
}
```

**JD-1.** Judgment は immutable。acceptance strength は永続属性ではなく、変更は supersedes による新 Judgment としてのみ行う(判断の変更もまた commit 可能な変更)。

**JD-2. 階層の打ち切り(停止性の設計的購入).** 階層は二階で固定する:

- **Level 1:** 成果物・変更についての判断
- **Level 2:** Level 1 判断の改訂・弁証的判断(defeat / resolve / prioritize 等)

Level 2 についてのメタ判断は導入しない。CDCL が停止するのは語彙が固定だからであり、RefineVocabulary により語彙拡張を許す本系では、停止性は再帰の階層打ち切りによって購入する。

**JD-3.** `authority` は必須。特に RefineVocabulary(語彙拡張)はアブダクションであり、健全性が構成的に保証されないため、権限と強度の記録なしに受理できない。

### 5.2 ChangeAnchor

```rust
struct ChangeAnchor {
    change_id: ChangeId,          // 論理的・系譜的同一性 (jj)
    at_operation: OperationId,    // 判断時点の座標 (jj op log)
    realization_digest: ObjectHash, // 導出値。自己検証用の冗長
    role: RealizationRole,
}

enum RealizationRole {
    Implements, Tests, Migrates, Documents, Compensates,
}
```

**CA-1.** 主座標は `(change_id, at_operation)` とする。realization(その時点で change が指す commit)は jj の operation log から**導出可能**であり、`realization_digest` は独立参照ではなく従属的な検証ダイジェストである。**二つの参照が独立に dangle する不整合状態は構成上作れない**ことを不変則とする。

**CA-2.** ただし jj の op log には GC/圧縮がありうるため、次のいずれかを満たす: (a) gj が参照する operation を pin する、(b) anchor 作成時に realization を必ず物質化し、op が消えても anchor が自己完結で検証可能であること。v0 では (b) を必須、(a) を推奨とする。

### 5.3 PremiseManifest

```rust
struct PremiseManifest {
    theory_state: ObjectHash,          // 制約ストア/設計理論の状態
    dependency_snapshot: ObjectHash,
    environment_snapshot: ObjectHash,
    relevant_symbols: Vec<SymbolRevision>,
    policy_snapshot: ObjectHash,
}
```

**PM-1.** 再検討条件 (`revisit_when`) は自由文述語では表現しない。**前提のハッシュ参照**を基本とし、失効検出は content-addressing による(ハッシュ不一致 = 前提漂流)。人間が書く監視不能な条件述語(例: `ipc_backend_changes`)は、反証可能性を儀式に退化させるため不採用。

**PM-2.** 失効は「provisional への降格」として台帳に書き込まない。§7 の導出ステータスとして計算する(write amplification の回避、状態遷移履歴問題の消去)。

### 5.4 Scope(内包+外延の二重表現)

```rust
struct Scope {
    intension: ScopePredicate,       // 述語による適用規則(内包)
    extension: Option<ObjectHash>,   // 判断時点で検証済みのスナップショット(外延)
}
```

**SC-1.** スコープはハッシュのみでは表現できない(内包的規則だから)。述語による適用スコープと、ハッシュによる検証済みスナップショットの両方を持つ。

**SC-2.** 判断の有効性の中核述語は「**内包の外延が判断時点から漂流していないこと**」であり、これは drift detection として実装可能でなければならない。(Surv-IR の中核述語との構造的一致。将来の統合点。)

**SC-3.** ScopePredicate の言語設計(表現力と決定可能性のトレードオフ)は v0 では固定しない(§11 OQ-2)。v0 は限定された語彙(module / platform / trust domain 等の有限ソート上の論理式)から始める。

### 5.5 EvidenceCapsule

```rust
struct EvidenceCapsule {
    id: EvidenceId,
    claim: Claim,
    claim_scope: Scope,

    verification_mode: VerificationMode,
    strength: EvidenceStrength,       // mode とは独立の軸

    source_attempt: Option<ObjectHash>,  // 抽出元 attempt のハッシュ
    extracted_by: ExtractorRef,          // 誰が/何がどう抽出したか
    derived_from: Vec<EvidenceId>,
}

enum VerificationMode {
    Replayable {
        closure: ObjectSetId,        // 再実行に必要な最小閉包
        runner: RunnerSpecId,
        environment: EnvironmentSnapshotId,
        acceptance_criterion: CriterionId,
    },
    Attested {
        artifact: ObjectHash,
        attestor: AttestorId,
        attestation: AttestationId,
        captured_at: Timestamp,
    },
}
```

**EV-1.** `verification_mode`(検証可能性の等級)と `strength`(支持強度)は独立の軸として分離する。mode が劣化しても claim の重要度は変わらない。

**EV-2. 一方向劣化.** `Replayable → Attested` の劣化遷移のみを許容する。逆遷移は禁止。Replayable は時間の関数(閉包・環境が生きている限り証拠力一定)、Attested は信頼の関数(attestor への信頼に依存)である。

**EV-3.** Replayable の閉包を破棄する操作は、証拠の**削除ではなく格下げ**として監査可能に記録する。

**EV-4.** LLM の trace 断片は非決定性ゆえ原理的に再実行不能であり、常に Attested として格納する(再監査=この記録がこの判断を支持した事実の検証、まで)。verifier incompleteness は証拠の等級として型に現れる。

**EV-5. 蒸留者の不完全性.** 失敗 attempt の要約を生成した主体(agent)の同定を `extracted_by` に必須で記録する。要約者の盲点(失敗理由の誤診)が知識ベースに焼き込まれるリスクに対し、少なくとも出所の追跡可能性を保証する。

**EV-6. 否定的知識のスコープ.** 「この API では実現できなかった」等の否定的知識は無条件の命題ではなく、`claim_scope` + 前提ハッシュに束縛された命題として格納する。前提ハッシュが変われば導出ステータスが stale-but-suggestive に落ちる(§7)。厳密一致(健全・低ヒット)と意味的一致(汎化・不健全)のトレードオフにおいて、**台帳本体は健全側に立つ**。汎化的再利用は台帳の外(検索・学習系)の責務とする。

### 5.6 Conflict(一級ハイパーエッジ)

```rust
struct Conflict {
    id: ConflictId,
    participants: Vec<JudgmentId>,   // 2 以上。二項対立に限らない
    overlap_scope: Scope,
    theory_state: ObjectHash,        // 検出時点の理論状態
    kind: ConflictKind,
    witness: Option<EvidenceId>,
    detected_by: DetectorRef,
}

enum ConflictKind {
    LogicalContradiction,        // 修理対象
    DefeasibleDefeat,
    ResourceInterference,
    ScopeCollision,
    ArchitecturalIncompatibility,
    GoalTradeoff,                // 解消不能・管理対象
}
```

**CF-1.** 衝突は一級オブジェクト(ハイパーエッジ)とする。解決判断は Conflict を subject に取る。

**CF-2. 矛盾とトレードオフの型的区別.** `LogicalContradiction`(理論内の不整合、修理すべき)と `GoalTradeoff`(パレートフロンティア上の緊張、解消不能で管理すべき)は異なる解決系を持つ。GoalTradeoff には ResolveConflict ではなく **AcknowledgeTension**(解消せず境界条件として登録)を適用できる。trust domain 分割の例は、厳密には矛盾の解消ではなくトレードオフへの座標系導入であった。

**CF-3.** `detected_by` の検出自体にも証拠等級の問題がある(検出器の誤検出)。v0 では検出器の同定記録のみを必須とし、検出の信頼度形式化は open question(§11 OQ-4)。

### 5.7 JudgmentEffect

```rust
enum JudgmentEffect {
    AcceptIntent(IntentId),

    RefineVocabulary {                    // 語彙拡張 = アブダクション
        introduced_predicates: Vec<PredicateDef>,
        introduced_sorts: Vec<SortDef>,
    },
    SplitScope {
        judgments: Vec<JudgmentId>,
        partition: ScopePartition,
    },
    IntroduceBoundary { boundary: ArchitectureBoundaryId },
    Prioritize {                          // ガード付き敗北可能優先
        higher: JudgmentId,
        lower: JudgmentId,
        guard: Scope,
    },
    Defeat { target: JudgmentId },
    ResolveConflict { conflict: ConflictId },
    AcknowledgeTension { conflict: ConflictId },   // CF-2
}
```

**JE-1.** `RefineVocabulary` を含む Judgment は authority と acceptance の完全な記録を必須とする(JD-3)。「強く正当化された分割」と「暫定的な優先順位付け」の区別が保存されないと、弱い判断が硬い制約として化石化する。

**JE-2.** `Prioritize` は無条件の全順序ではなく、guard(scope)付きの敗北可能な優先である(defeasible logic / weighted MaxSAT 的基盤)。

---

## 6. 有効性の意味論(導出ビュー)

**VS-1.** 判断のステータスは**保存しない**。`valid` / `premise_drifted` / `superseded` / `defeated` / `tension_acknowledged` は、現在の切断面に対する**クエリの結果として遅延導出**する。

**VS-2.** 弁証面の受理計算は argumentation semantics(Dung 系)の extension 計算として定義する。v0 の暫定既定は **grounded semantics**(決定的・多項式時間・懐疑的)。強度・権限を重みとして入れる weighted / preferred 系への拡張は open question(§11 OQ-1)。

**VS-3.** ステータス導出の入力は: (a) 系譜面(supersedes 閉包)、(b) 現在の切断面の弁証グラフ、(c) 前提ハッシュと現在の世界状態の照合(drift detection)。三者は独立に計算可能で、合成順序を仕様化する。

---

## 7. 保持・GC 要件

**GC-1. GC ルートの定義.** 「生きた Judgment から到達可能」ではなく: **現在の切断面の extension に属する Judgment、および現在 active な Conflict の participants** をルートとする。

**GC-2. 敗者保持則.** defeat された判断は、それを defeat している判断が生きている限り到達可能である(敗者は勝者の弁証的前提)。系は自動的に「現在の結論を支える最小の弁証的閉包」へ刈り込まれる。

**GC-3.** 証拠の保持単位は「判断が引用した証拠の**再検証に必要な最小閉包**」。raw attempt 全体ではない。

**GC-4.** raw 探索履歴は保持期限後に GC 可能。その際 EvidenceCapsule は source_attempt のハッシュ・抽出者・抽出方法・最小反例を保持し続ける(元 attempt が消えても監査可能)。

**GC-5.** Replayable 閉包の GC は EV-3 に従い、削除ではなく Attested への格下げとして記録する。

---

## 8. 秘匿・権限分離

**SE-1.** 台帳本体(Judgment store)には evidence の hash + attestation のみを置く。秘匿情報を含む raw artifact は暗号化された **private evidence store** に分離し、保持期間ポリシーを独立に設定可能とする。

**SE-2.** authority は判断の必須属性。権限の失効・委譲はそれ自体が Level 2 の判断として記録される。

---

## 9. 判断集約(多 agent)

**AG-1.** 複数 agent の制約集合の併合は判断集約問題であり、各集合が個々に無矛盾でも集約が矛盾しうる(discursive dilemma)。v0 では集約を自動化せず、**集約の結果自体を一つの Judgment(authority = 集約を行った主体)として記録する**。集約規則の形式化(社会選択論的制約の適用)は open question(§11 OQ-5)。

---

## 10. 統合要件

**IN-1. jj.** jj-lib のカスタムバックエンド/隣接ストアとして実装(jj-lib のライブラリファースト設計を利用)。ChangeAnchor の解決は op log に委譲(CA-1, CA-2)。

**IN-2. Comp(将来).** PremiseManifest / EvidenceCapsule の content-addressing は Comp のオブジェクトモデルと同型であり、将来的に compute ID / lineage を前提の座標系として使用する。**v0 では Comp に依存しない**: ハッシュ関数とオブジェクトストアを trait で抽象し、blake3 + ローカルストアで自己完結させる。台帳は「来歴を持つ計算基盤の上に自然に生える層」であり、開発順序として Comp が先という配置を変更しない。

**IN-3. Surv-IR(将来).** intent の最小実装単位を judgment object とする仮説(intent = 未実体化の判断、あるいは実体化を制約する判断の集合)の検証は、SC-2 の drift detection の共有から始める。

---

## 11. 未解決事項 (Open Questions)

- **OQ-1.** 弁証面の意味論選択: grounded を既定としつつ、acceptance strength / authority を重みとして組み込む weighted extension の定式化。
- **OQ-2.** ScopePredicate 言語: 内包表現の表現力と決定可能性・drift 検出可能性のトレードオフ。
- **OQ-3.** JudgmentExpr / Claim の言語: v0 は構造化タグ + 自由文の併記から始めるか。
- **OQ-4.** Conflict 検出器の信頼度形式化(検出の証拠等級)。
- **OQ-5.** 判断集約規則の形式化(社会選択論的不可能性との折り合い)。
- **OQ-6.** 停止性: 二階打ち切り(JD-2)の実務的十分性。RefineVocabulary が語彙を拡張し続けるループの経済的抑制(語彙拡張のコスト関数)。
- **OQ-7.** agent への記録契約: 判断生成時のスキーマ強制方法(orchestration 側のプロンプト/ツール契約)。G-3a の実効性はここに懸かる。
- **OQ-8.** op log の pin 戦略(CA-2 (a))と jj 本体のGC ポリシーとの共存。

---

## 12. v0 スコープ(参考)

作るとするなら、の最小構成:

1. append-only / content-addressed な Judgment・Evidence・Conflict store(blake3、ローカル)
2. jj op log 経由の ChangeAnchor 解決 + realization 物質化(CA-2b)
3. grounded semantics によるステータス導出(`gj status`)
4. CLI: `gj accept` / `gj conflict` / `gj resolve` / `gj why <change>` (実体化面を遡って判断・証拠・前提を表示)
5. GC は未実装(全保持)。ただし GC-1〜5 の到達可能性計算は `gj gc --dry-run` として先行実装し、保持ポリシーの妥当性を観測する

---

*要約: gj が保存するのは状態でも履歴でもなく、受理の行為とその前提である。VCS の本体は差分の保存ではなく、何を同じとみなす判断をしたかの保存——判断・衝突・解決の三つ組を不動点とする。*

