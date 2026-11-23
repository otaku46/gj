# gj 要件定義書 v0.3
## Judgment Graph for Failure Containment & AI Recovery Context

**ステータス:** Draft  
**対象:** gj Core / P1–P3  
**基本原則:** 人間は障害の影響範囲を制御する設計と、障害のコンテキストをAIへ渡す設計に集中する。

---

# 1. システム概要

## 1.1 目的

gjは、AIエージェントを利用したソフトウェア開発において、変更・判断・要件・前提・検証・障害の関係を記録し、障害発生時の影響分析とAIによる原因調査・修復を支援するシステムである。

従来のソフトウェア開発では、コードの変更履歴はGit等で管理できる一方、次の情報は分散・消失しやすい。

- なぜその実装が採用されたのか
- どの前提条件の下で正しいと判断されたのか
- 何を保証し、何を意図的に保証しなかったのか
- どの変更によって、どの保証が影響を受けるのか
- 障害が発生した際に、AIへ何を渡せばよいのか

gjはこれらを型付き・バージョン付きグラフとして管理する。

## 1.2 中核的な設計思想

本システムは二つの設計領域を扱う。

### A. Failure Containment Design

障害の伝播可能範囲を定義し、保証すべき性質と許容できる失敗を明示する。

具体的には、次を扱う。

1. システム境界の定義
2. 依存関係の定義
3. 不変条件の定義
4. 障害伝播経路の分析
5. 回復操作とその権限の定義

### B. AI Recovery Context Design

障害が発生した際、AIが原因の調査、修正案の生成、修正の検証を実行できるよう、必要な情報を再構成する。

具体的には、次を扱う。

1. 実行時の観測事実
2. 関連するコード変更
3. 過去の判断とその根拠
4. 変更された前提条件
5. 期待される振る舞いと現在の振る舞いとの差異
6. 修正可能な範囲と禁止事項
7. 必要な再検証条件

**基本制約:** gjは障害分析の結果を確定的な真実として扱わない。観測事実・推論・仮説・未確定事項を区別する。

---

# 2. スコープ

## 2.1 対象範囲

- 変更記録とコード履歴の関連付け
- Claim / Requirement / Decision / Premise / Policy の管理
- 判断の系譜と衝突の管理
- 検証義務の導出
- 検証結果と証拠の管理
- 障害境界と依存関係の記述
- 変更・障害による影響範囲分析
- 障害コンテキストの再構成
- AIエージェント向けコンテキスト出力
- Git / jj / テスト・ビルドツールとの統合
- 再評価イベントの処理
- 修復後の再検証

## 2.2 対象外

初期バージョンでは以下を実装しない。

- 独自のバージョン管理システム
- 独自のコンテナランタイム
- 完全自動の本番環境修復
- あらゆる障害の自動検出
- 任意のプログラムに対する完全な影響分析
- ソフトウェアの絶対的な正しさの証明
- AIエージェント独自の推論エンジン
- 本番環境の秘密情報を含む無制限のコンテキスト収集

## 2.3 外部システムとの責務分離

| 領域 | 責務 |
|---|---|
| Git / jj | コードと変更の履歴管理 |
| gj Core | 判断・要件・保証・証拠の関係管理 |
| gj Analyzer | 変更・障害の影響分析 |
| gj Context Builder | AIへ渡すコンテキストの選定と構築 |
| gj Daemon | イベントの受信・処理・再評価の起動 |
| AI Agent | 原因仮説の生成・修正案の作成 |
| Test / Formal Tools | 実際の検証 |
| OS / Container / Runtime | プロセスや資源の隔離、実行制御 |
| CI/CD | 統合・配備処理とそのゲート管理 |

---

# 3. アーキテクチャ

## 3.1 論理構成

```text
             Human / AI Agent
                    |
                    v
               gj CLI / API
                    |
       +------------+------------+
       |            |            |
       v            v            v
   Judgment     Change &      Boundary
     Graph      Evidence       Model
       |            |            |
       +------------+------------+
                    |
                    v
            Impact Analyzer
                    |
       +------------+------------+
       |                         |
       v                         v
  Obligation Engine        Context Builder
       |                         |
       v                         v
 Verification Tools         AI Agent
       |                         |
       v                         v
 Evidence Records          Repair Proposal
       |                         |
       +------------+------------+
                    |
                    v
              Reassessment
                    ^
                    |
                gj Daemon
                    ^
                    |
        Git / jj / CI / Runtime
```

構成要素は論理モジュールとし、初期実装では単一プロセス内に配置してよい。

## 3.2 基本方針

- CLIとCoreを分離する。
- Coreの主要操作はDaemonなしでも実行可能とする。
- 判断・証拠・変更の履歴は不変イベントまたは不変リビジョンとして保持する。
- 現在の有効性・適用状態は保存済み履歴から導出する。
- AIによる推論結果は機械的に検証された事実と区別する。
- Coreの決定論的処理とAIの非決定論的処理を分離する。
- 履歴、判断、証拠、実際の配備状態を混同しない。

---

# 4. ドメインモデル

## 4.1 基本エンティティ

| エンティティ | 内容 |
|---|---|
| Claim | 成立すると主張される命題 |
| Requirement | システムに要求する性質 |
| Decision | 要件や主張について採用された判断 |
| Policy | 判断・検証・承認に関する規則 |
| Premise | 判断が依拠する前提 |
| Scope | 対象の適用範囲 |
| ChangeRecord | 変更意図とコード変更への参照 |
| VerificationRecord | 実際に実施された検証 |
| EvidenceCapsule | 証拠と取得条件 |
| TestObligation | 満たすべき検証義務 |
| Boundary | 障害・権限・資源に関する境界 |
| Invariant | 維持すべき性質 |
| FailureEvent | 観測された障害事象 |
| ImpactAssessment | 影響範囲分析の結果 |
| ContextBundle | AIに渡すコンテキスト |
| RepairProposal | 修正提案とその根拠 |

## 4.2 同一性の扱い

少なくとも以下の同一性を分離する。

- `JudgmentId`：同一の判断対象・判断系列
- `ChangeId`：論理的な変更
- `CommitId`：Git/jj等が識別するコード状態
- `RequirementId`：要求される性質
- `FailureId`：障害事象
- `EvidenceId`：検証証拠
- `BoundaryId`：障害境界

コードを変更しても判断が変わらない場合があり、判断が変わってもコードが変わらない場合がある。

したがって、これらを単一の履歴IDへ統合してはならない。

---

# 5. 障害境界モデル

## 5.1 Boundary

Boundaryは、システムにおいて障害の伝播や回復を制御する単位である。

```text
Boundary {
  id
  kind
  scope
  members
  dependencies
  containment_mechanism
  recovery_mechanism
  authority_policy
  invariant_refs
  provenance
  revision
}
```

### Boundary Kind

- `PROCESS`
- `MODULE`
- `SERVICE`
- `TRANSACTION`
- `RESOURCE`
- `SECURITY`
- `DEPLOYMENT`
- `CUSTOM`

Boundaryは論理的な境界と、実際に隔離機構を備えた境界を区別する。

例えば、モジュールを分けただけではメモリ・資源・障害の隔離は保証されない。

## 5.2 障害伝播モデル

Boundary間には依存関係を設定する。

```text
Dependency {
  source_boundary
  target_boundary
  dependency_kind
  propagation_condition
  mitigation_refs
  evidence_refs
}
```

依存関係の種類は次のとおり。

- `CALLS`
- `READS`
- `WRITES`
- `SHARES_STATE`
- `CONSUMES`
- `DEPENDS_ON`
- `TRUSTS`

依存関係から直ちに障害伝播を断定してはならない。実際の伝播には障害モード、隔離機構、条件、実行状態が関係する。

## 5.3 Failure Mode

障害の種類を明示する。

```text
FailureMode {
  id
  source_boundary
  failure_kind
  triggering_conditions
  potential_effects
  affected_invariants
  mitigation_refs
  detection_refs
}
```

想定する例：

- タイムアウト
- データ破損
- 部分的な書き込み成功
- 不正な状態遷移
- 権限逸脱
- 資源枯渇
- 外部サービス停止
- 互換性破壊

## 5.4 不変条件

Invariantは、特定のScope・条件下で維持すべき性質を記述する。

```text
Invariant {
  id
  scope
  property
  assumptions
  required_evidence
  violation_severity
  enforcement_refs
}
```

例：

```text
Invariant:
  id: order-no-double-charge
  scope: payment-service
  property:
    同一決済要求に対して
    確定する請求は最大1件
  assumptions:
    - payment_request_id is stable
```

不変条件は、自然言語・構造化述語・検証ツールへの参照などの形式を許容する。

ただし、機械検証可能かどうかを明示する。

---

# 6. 機能要件

## FR-01 変更記録管理

システムは変更意図、対象Scope、コード参照、関連判断、関連要件を記録できなければならない。

変更状態は以下を基本とする。

```text
Open -> Ready -> Accepted
  |        |
  v        v
Abandoned  Abandoned
```

`Ready`は承認可能な情報が揃った状態を意味し、すべての検証に合格したことを意味しない。

AcceptanceとGitへのマージ・デプロイは独立した操作とする。

## FR-02 判断解決

システムは対象と実行コンテキストに対して、適用可能なDecisionを解決できなければならない。

```text
resolve_decision(
  target,
  context,
  graph_revision
) -> Resolved | Conflict | Unknown
```

解決時には以下を評価する。

1. Target Identity
2. Scope Compatibility
3. Context Applicability
4. Genealogy
5. Supersedes Compatibility

適用関係が不明な判断を、推測によって排除してはならない。

## FR-03 影響範囲分析

システムは変更または障害を入力として、影響の可能性があるRequirement、Invariant、Decision、Boundary、Verificationを抽出できなければならない。

結果は少なくとも以下を区別する。

- `POTENTIALLY_AFFECTED`
- `NOT_AFFECTED_WITHIN_MODEL`
- `UNKNOWN`

`NOT_AFFECTED_WITHIN_MODEL`は、モデルの範囲内で影響が発見されなかったことを意味し、実システムに影響が存在しないことを保証しない。

分析結果には、探索経路、適用条件、根拠、分析対象リビジョンを付与する。

## FR-04 検証義務の導出

システムはRequirement、Policy、Decision、Premiseの変更に応じてTestObligationを再計算できなければならない。

代表的なトリガー：

- DeferredからRequiredへの移行
- Premiseの変更
- Scopeの拡大
- 新しいFailure Modeの追加
- 検証証拠の失効・適用不能
- Invariantの変更

導出結果は以下とする。

```text
DerivationResult {
  added
  retained
  modified
  retired
  unresolved
  provenance
  input_revision
}
```

既存の十分な証拠がある場合は再利用を認め、必ずしも新規テストの作成を要求しない。

AIが生成したテスト候補は、承認された検証義務と区別する。

## FR-05 障害イベント記録

システムは障害事象を記録できなければならない。

```text
FailureEvent {
  failure_id
  occurred_at
  observed_at
  source
  affected_scope
  symptoms
  observations
  artifact_refs
  runtime_context
  detection_method
  environment_ref
}
```

障害の観測と原因仮説は別の情報として保持する。

発生時刻が不明な場合、観測時刻から推定して確定値として保存してはならない。

## FR-06 障害影響分析

システムはFailureEventから関連Boundaryを起点に依存関係とInvariantを探索し、影響候補を抽出できなければならない。

分析は以下を返す。

```text
ImpactAssessment {
  failure_ref
  graph_revision
  observed_impact
  potential_impact
  unresolved_impact
  propagation_paths
  affected_invariants
  evidence_refs
  analysis_method
}
```

観測された影響、モデル上の潜在的影響、不明な影響は分離する。

また、必要な情報が欠落している場合は不明であることを明示する。

## FR-07 AIコンテキスト構築

システムは障害または変更を入力し、関連性の高い情報からContextBundleを構築できなければならない。

```text
build_context(
  failure_id,
  scope,
  objective,
  budget,
  access_policy
) -> ContextBundle
```

ContextBundleには以下を含める。

### A. Observation

実際のエラー、ログ、検証失敗、再現条件。

### B. Expected Behavior

関連Requirement、Invariant、受け入れ条件。

### C. Change History

関連するChangeRecordとGit/jj参照。

### D. Decision History

適用中のDecision、保留理由、例外、変更された判断。

### E. Premise History

当初の前提と、現在確認されている前提の差分。

### F. Impact

影響を受ける可能性があるコンポーネントと保証。

### G. Constraints

AIによる操作の許可範囲、禁止操作、必要な承認。

### H. Verification

修正後に必要な検証義務と利用可能な証拠。

### I. Unknowns

不足情報、競合する判断、未確定の原因仮説。

## FR-08 コンテキスト選定

Context Builderは必要な情報をすべて無条件に投入するのではなく、関連性と重要度に基づいて選択できなければならない。

選定条件：

- 障害との依存距離
- 適用Scope
- 関連するInvariantの重要度
- 情報の鮮度
- 証拠の信頼性
- コンテキスト予算
- アクセス権限

省略された重要情報については、その存在または省略理由を把握可能にする。

コンテキスト予算が足りない場合、重要な制約を黙って省略してはならない。

## FR-09 AI修正提案

AIによる修正提案は、次の情報を含まなければならない。

```text
RepairProposal {
  proposal_id
  failure_ref
  context_bundle_ref
  hypotheses
  proposed_changes
  expected_effects
  affected_boundaries
  required_verifications
  residual_risks
  unresolved_questions
}
```

原因仮説には、その根拠と反証可能な観測・検証方法を付与する。

AIが提案した修正を、自動的に正しい修正として扱ってはならない。

## FR-10 修復後の再評価

コード修正後、システムは影響分析を再実行し、必要な検証義務の充足状態を確認できなければならない。

再評価の対象は、直接変更された箇所だけでなく、モデル上影響を受ける関連Invariantを含む。

結果には以下を含める。

- 修正前後で変化した影響範囲
- 満たされた検証義務
- 満たされていない検証義務
- 適用不能になった証拠
- 新たなリスク
- 未確定事項

## FR-11 イベント駆動処理

gj Daemonは外部イベントを受け取り、再評価を起動できなければならない。

対象イベント：

```text
ChangeCreated
ChangeUpdated
DecisionChanged
RequirementChanged
PremiseChanged
PolicyChanged
VerificationRecorded
VerificationInvalidated
FailureObserved
RepairProposed
RepairApplied
```

イベント処理は再実行可能とし、同一イベントの重複受信によって同じ履歴記録が不当に重複しない仕組みを設ける。

## FR-12 履歴再構成

システムは過去のグラフリビジョンを指定し、その時点で利用可能だった判断、前提、要件、証拠を再構成できなければならない。

これにより、次の問いに答えられるようにする。

「障害の発生前、システムはどの前提に基づいて、この変更を安全と判断していたのか」

---

# 7. 状態と証拠の意味論

## 7.1 状態の分離

変更の進行状態、検証の充足状態、証拠の鮮度、承認状態は独立して管理する。

例：

```text
Change: Accepted
Obligation: Required
Assessment: Satisfied
EvidenceFreshness: NeedsReassessment
Deployment: NotDeployed
```

この組み合わせは矛盾しない。

## 7.2 不確実性の保持

システムは少なくとも以下を区別する。

- `OBSERVED`: 実際に観測された
- `DERIVED`: 規則に従って導出された
- `HYPOTHESIZED`: 仮説である
- `UNKNOWN`: 判断する情報が不足している

これらは情報の由来を表す分類であり、真偽や確信度と同一ではない。

各情報には別途、検証状態と適用範囲を持たせることができる。

## 7.3 証拠の有効性

過去に検証が成功した事実は不変である。

ただし、その検証が現在のコード・環境・Requirementへ適用できるかは再評価される。

証拠の失効とは、過去の検証結果を消去することではなく、現在の保証に再利用できない可能性を示すことである。

---

# 8. AIエージェント連携

## 8.1 基本原則

AIエージェントは、gjが構築したContextBundleを入力として原因分析・修正提案を行う。

ただし、gjは特定のAIモデルやエージェント実装へ依存しない。

初期実装ではJSONファイルとCLIを標準インターフェースとする。

## 8.2 権限制御

AIに許可する操作を段階的に定義する。

| 操作 | 標準権限 |
|---|---|
| 履歴・コンテキストの参照 | Read |
| 原因仮説の生成 | Read |
| 修正提案の作成 | Propose |
| 隔離された作業空間でのコード変更 | WriteScoped |
| テストの実行 | ExecuteScoped |
| 判断・要件の変更 | ExplicitApproval |
| 保護ブランチへの統合 | ExplicitApproval |
| 本番環境の操作 | Denied by default |

`ExplicitApproval`は無条件の実行許可ではなく、対象操作・Scope・有効期限などに限定された承認を意味する。

## 8.3 コンテキストの信頼境界

外部ログ、リポジトリ文書、テスト出力などには、AIに対する指示と解釈されうる内容が含まれる。

これらを信頼済みの操作命令に昇格させてはならない。

ContextBundleはデータと制御指示を明確に区別し、機密情報の除外、アクセス制御、来歴表示を行う。

---

# 9. データ保存

## 9.1 初期構成

初期実装ではSQLiteを採用する。

管理対象：

- エンティティ
- リビジョン
- グラフエッジ
- イベント
- 証拠参照
- 分析結果
- ContextBundleのメタデータ
- 処理済みイベントの識別情報

大容量ログや生成物は必要に応じて外部ファイルとして保持し、内容ハッシュと参照を記録する。

## 9.2 不変性

判断、変更、検証、分析の歴史的な記録は原則追記型とする。

現在状態は、履歴に基づく派生ビューとして構築する。

訂正が必要な場合は、訂正イベントや新リビジョンを追加し、元の記録との関係を保持する。

---

# 10. 非機能要件

| ID | 要件 |
|---|---|
| NFR-01 | Coreはネットワーク接続なしでも主要機能を利用できる |
| NFR-02 | 同一リビジョン・同一規則版からの決定論的分析は再現可能である |
| NFR-03 | 中断・再起動後も未完了イベントを再処理できる |
| NFR-04 | 証拠と分析結果は入力リビジョンを追跡できる |
| NFR-05 | 不明な依存関係を安全と断定しない |
| NFR-06 | AIによる生成結果と機械的導出結果を区別する |
| NFR-07 | ContextBundleから機密情報を除外・マスキングできる |
| NFR-08 | Daemonが停止しても履歴データを破損させない |
| NFR-09 | Git/jjの既存履歴を不必要に変更しない |
| NFR-10 | 障害調査の過程を事後監査できる |
| NFR-11 | 分析に使用したグラフ・証拠・規則のバージョンを保存する |
| NFR-12 | 外部ツールの障害によってgj Coreの利用が全面的に停止しない |

性能目標については、初期実装で実測した後に定める。根拠のない応答時間目標は現時点では固定しない。

---

# 11. CLI要件

初期CLIは次のコマンド群を提供する。

```bash
# 判断・要件
gj decision resolve <target>
gj requirement show <id>

# 変更
gj change show <id>
gj change impact <id>

# 検証義務
gj obligation derive <change-id>
gj obligation show <id>

# 障害
gj failure record --from <file>
gj failure show <id>
gj failure impact <id>

# AIコンテキスト
gj context build <failure-id> --out context.json
gj context inspect context.json

# 修復
gj repair propose <failure-id> --from <file>
gj repair assess <proposal-id>

# Daemon
gj daemon start
gj daemon status
```

各コマンドは人間向け表示と機械可読JSON出力を提供する。

ContextBundleはCLIからファイルとして取得できることを必須とし、AIモデルへの直接接続は必須としない。

---

# 12. 開発フェーズ

## P1 — Change & Evidence Core

目的：変更と検証の事実を管理する。

実装対象：

- ChangeRecord
- VerificationRecord
- EvidenceCapsule
- 変更状態遷移
- Acceptanceの記録
- Git/jjとの参照連携

完了条件：

- コード変更と判断・検証記録を関連付けできる
- 履歴から過去の検証事実を復元できる
- 変更の承認と実際のマージを混同しない

## P2 — Judgment & Obligation Graph

目的：判断と保証の依存関係を追跡する。

実装対象：

- Claim / Requirement / Decision / Premise / Scope
- Genealogy
- Decision Resolution
- Impact Analysis
- Test Obligation Derivation
- Evidence Reassessment

完了条件：

- 前提変更の影響候補を抽出できる
- DeferredからRequiredへの移行を検出できる
- 必要な検証義務を導出できる
- 競合・未知を明示できる

## P3 — Failure Context & Integration

目的：実際の障害・開発イベントと判断グラフを接続する。

### P3.1 Boundary Model

- Boundary
- Dependency
- FailureMode
- Invariant

### P3.2 Failure Analysis

- FailureEvent
- ImpactAssessment
- 影響経路の説明

### P3.3 Context Builder

- ContextBundle生成
- 関連証拠の抽出
- コンテキスト予算管理
- アクセス制御

### P3.4 Daemon

- イベント受信
- 冪等な処理
- 再評価ジョブ
- 再起動時の復旧

### P3.5 Agent / CI Integration

- AIエージェントへのコンテキスト提供
- テスト結果の自動取り込み
- 修復提案の記録
- 修復後の検証義務再計算

完了条件：

- 実際のテスト失敗からFailureEventを生成できる
- 関連するRequirement・Decision・変更履歴を抽出できる
- AIへ渡すContextBundleを作成できる
- 修正結果の検証状況を確認できる
- 未確定情報を確定済みとして表示しない

---

# 13. MVP

最初の実証対象は、単一リポジトリ内の小規模なサービスとする。

## シナリオ

あるAPIサービスで認証に関する判断が存在する。

```text
D1:
  認証はDeferred
  理由: ローカル環境でのみ利用するため

P1:
  外部ネットワークからアクセスされない

R1:
  外部公開時には認証がRequired
```

その後、外部公開する変更が行われる。

```text
PremiseChanged:
  externally_accessible = true
```

期待動作：

1. 前提P1が変更されたことを記録する。
2. D1の再評価を要求する。
3. R1を適用し、必要な検証義務を導出する。
4. 認証に関する変更と検証結果を関連付ける。
5. 認証を回避できる経路がテストで発見された場合、FailureEventを作成する。
6. 関連するRequirement、Decision、Premise、テスト失敗、変更履歴を抽出する。
7. AI向けContextBundleを生成する。
8. AIによる修正提案を記録する。
9. 修正後に必要な検証義務を再評価する。

## MVPの受け入れ基準

- [ ] 適用判断を現在のScopeとContextから解決できる
- [ ] DeferredからRequiredへの変化が履歴上説明できる
- [ ] 必要な検証義務を重複なく導出できる
- [ ] テスト失敗を証拠として記録できる
- [ ] 障害の影響候補と根拠を出力できる
- [ ] AI用ContextBundleをJSONとして出力できる
- [ ] Bundleに必要な制約と不明事項が含まれる
- [ ] 修復後の再検証結果を元の障害と関連付けできる
- [ ] 同一イベントの再処理で不適切な重複が生じない
- [ ] 過去の判断・証拠を現在の状態と区別して再構成できる

---

# 14. 検証方針

## 14.1 Property-based Tests

Coreの不変条件を機械的に検証する。

- `supersedes`は循環しない
- 互換性が不明なDecisionを自動排除しない
- 過去のEvidenceを上書きしない
- 同一入力・同一規則版による決定論的導出は一致する
- 承認されていないAI提案を確定判断へ昇格させない

## 14.2 Integration Tests

Git/jj、テストツール、Daemon、SQLiteとの統合を検証する。

- イベント重複
- Daemon再起動
- 処理途中の異常終了
- 入力リビジョンの変更
- 証拠参照先の欠落
- AIコンテキスト生成時の機密情報混入

## 14.3 Failure Injection

テスト用サービスへ障害を注入し、影響分析とContextBundleの品質を評価する。

例：

- APIタイムアウト
- 非互換なスキーマ変更
- 認証処理の欠落
- 冪等性違反
- 依存サービス停止

期待される影響範囲を事前に定義した評価ケースと比較する。

---

# 15. 成功指標

gjの成功は、記録された判断やグラフノードの数によって評価しない。

以下を指標とする。

### 影響分析

- 既知の影響対象の検出率
- 影響経路の説明可能性
- 不明な依存関係の検出状況

### コンテキスト品質

- 原因調査に必要な情報の充足率
- 不要情報の混入量
- 重要情報の省略率
- コンテキストから元の証拠への追跡可能性

### 修復支援

- AIが原因調査を進められた割合
- 必要な再検証の実施率
- 修復後に発見された関連回帰の件数
- 人間による追加情報提供の回数

### 運用信頼性

- イベント再処理の整合性
- 過去状態の再構成成功率
- 権限外操作の防止
- 機密情報漏出の防止

効果を測定する際は、同一の障害ケースをgjあり・なしで比較し、可能な範囲でモデル、使用ツール、評価条件を統制する。

---

# 16. 設計上の主要リスク

## RISK-01 依存関係モデルの不完全性

静的なグラフだけでは、動的ディスパッチ、外部状態、暗黙の共有資源などを完全に表現できない。

対策：

- 不明な依存関係を許容する
- 実行時観測から関係を補強する
- 機械的推定と承認済みの関係を区別する

## RISK-02 コンテキストの過剰収集

大量のログや履歴を投入してもAIの調査能力が向上するとは限らない。

対策：

- 関連性に基づく選定
- コンテキスト予算
- 重要度順の段階的取得
- 省略情報への参照

## RISK-03 誤った原因推定

依存関係の存在は因果関係の証明ではない。

対策：

- ObservationとHypothesisを分離
- 仮説の反証可能性を記録
- 独立した検証を要求できる設計にする

## RISK-04 モデル管理コスト

判断・前提・依存関係をすべて手動入力すると、管理コストが便益を上回る可能性がある。

対策：

- Git/jjやCIから自動取得
- AIによる構造化候補生成
- 人間は重要な保証・境界・判断のみ承認
- 実運用で必要性が確認されたモデルから段階的に拡張

## RISK-05 システムの肥大化

gjにエージェント実行、コンテナ制御、CI/CD全体を統合すると、責務が過大になる。

対策：

- gjは判断・影響分析・コンテキスト構築を中核とする
- 障害隔離は外部ランタイムへ委譲する
- Agent Integrationはインターフェースとして提供する

---

# 17. 到達目標

gjが最終的に提供するのは、完全な無障害開発ではない。

目指す状態は次のとおりである。

**人間がシステムの保証と障害境界を定義し、AIがその制約の下で変更・調査・修復を行い、gjが判断履歴・影響関係・証拠を通じて、その過程の追跡と再評価を可能にする。**

そのための基本サイクルを次のように定義する。

```text
Human:
  Define Intent
  Define Boundaries
  Define Invariants
  Define Authority

AI:
  Implement
  Observe
  Diagnose
  Propose Repair

gj:
  Track Decisions
  Assess Impact
  Build Context
  Derive Obligations
  Record Evidence
  Reassess

Verification Tools:
  Test / Check / Prove

Human or Authorized Policy:
  Accept / Reject / Escalate
```

gjはこのサイクルを成立させるための、判断と証拠の管理基盤である。