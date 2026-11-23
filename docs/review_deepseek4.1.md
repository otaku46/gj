# gj Spec1.1 レビュー

**対象:** `docs/spec_gj1.1.md` (129 行)
**判定:** 骨格は前版より明確。前回の致命指摘（cut、Dung 写像、GC の空拡張、正準ハッシュ、弁証辺の一級化）は概ね本文に入っている。ただし **v0 の受け入れ条件（MVP-1〜3、構造化 JSON）を実装可能な契約にするには未定義が残る**。行番号は `spec_gj1.1.md`。

---

## v0 ブロッカー

### 1. 導出結果の型と優先順位がない

**根拠:** L77 は「履歴上の結論・現在の適用性・弁証上の状態・判断集合と根拠」を別々に返すとし、L85 は単一の `Unknown|Conflict|Resolved|NotApplicable`、L87 は Conflict 状態、L95 は証拠状態を定義する。L119 は「同一 CutRef で等しい照会結果」、L121 は「構造化 JSON」を要求するが、合成結果の型がない。

**問題:** 4 軸と VS-2 の enum、VS-3 の Conflict 状態、EV-2 の証拠状態の対応が未定義。`gj status` / `gj why` の JSON 契約も決まらない。さらに同じ CutRef でも「現在取得できるか」は時間で変わるため、MVP-3 の等値判定に含めると再現性が破れる。

**修正:** 少なくとも次を型として固定し、要約状態と競合状態の優先順位を別々に定義する。

```text
DerivationResult {
  cut, subject,
  history:       { conclusion, superseded_by, recorded_by, confirmed_by },
  applicability: Match | Mismatch | Unknown,
  premises:      Fresh | Drifted | Unknown,
  dialectic:     In | Out | Undecided,
  conflicts:     [{ id, state: Active|Resolved|Acknowledged|Stale|Unknown, missing }],
  evidence:      [{ id, state_at_cut, availability_now }],
  obligations:   [{ key, state }],
  missing:       [...]
}
```

`state_at_cut` と `availability_now` を分離し、MVP-3 の等値判定は前者だけを対象にする。要約は例として `Unknown`（不足が結果を変えうる） > `Conflict`（active） > `Resolved` > `NotApplicable`。競合状態は `stale` を最初に除外し、`unknown` → `resolved/acknowledged` → `active` の順を明記する。

### 2. 記録時の CutRef が自己参照になる

**根拠:** L50 は Judgment が「記録時の CutRef」を持ち、L36 は台帳リビジョンを「その時点までに公開された記録集合」とする。L26 は書き込み時の「親リビジョン」検証を要求する。L115 の「統合前の CutRef では統合判断が表示されない」は、記録時 CutRef が **親リビジョン**であることを暗黙に要求している。

**問題:** 記録自身を含むリビジョンを CutRef にするとハッシュ循環になる。親リビジョンなら循環しないが、L38 の「過去の判断を記録時の切断面とともに読み出す」とき、その CutRef には判断自身が含まれない。「読み出せる」と「その cut の導出に含まれる」の区別がない。MVP-3 の同一 CutRef 再現も、この区別なしでは定義できない。

**修正:** `Revision` / `Transaction` を明示的なレコードにし、`CutRef.ledger_revision` は「親リビジョン」と定義する。必要なら `resulting_revision` を別に持つ。`read(cut)` は cut の公開集合、`derive(subject, cut)` は「cut の集合＋対象レコードを subject として明示的に追加」と定義する。MVP-1 の統合前 CutRef はこの規則で説明できる。

### 3. Acceptance の 3 軸と「確定」が意味を持たない

**根拠:** L57 は強度（暫定・確定）、成熟度（初期・検証済み）、敗北耐性（通常・再確認が必要）を定義するが、成熟度と敗北耐性は本文の他のどこにも現れない。L79 は「確定時の権限」、L61 は「確定判断」、L82 は「確定済みの辺」と言うが、「確定」の述語が定義されていない。L83 は強度と権限を攻撃の重みに使わないと明言する。

**問題:** 暫定判断が extension の候補に入るのか、入らないのかが不明。`Accept`（結論）と強度 `確定` と「確定した判断」が同じ語で混用されている。成熟度・敗北耐性は必須フィールドなのに導出に一切効かない。さらに G-2 は「記録した主体」と「採否を確定した主体」を分けるが、JD-2 は値を変えるとき新しい判断を追記するとするため、確認行為が新しい Judgment になり、元の証拠・辺・実体化リンクを引き継ぐ規則がない。

**修正:** `confirmed(J, cut) := strength=確定 ∧ authority_valid(J.confirmer, J.recorded_cut)` を定義し、暫定判断の扱い（履歴のみ／候補に含めるが `provisional` 表示）を固定する。成熟度・敗北耐性には効果を定義するか、表示専用と明記して必須から外す。確認を「同一判断への追記イベント」にするか「新しい判断＋継承規則」にするかを決め、証拠・辺・リンクの帰属を定義する。

### 4. Authority がスキーマに存在しない

**根拠:** L55 は型付き対象に `Authority` を含め、L59 は権限変更を判断として記録し「§7 の順序」で評価するとする。L91 は権限付与・失効・委譲記録を要求する。しかし §4 の表に `Authority` / `Delegation` レコードがなく、§7 に「順序」もない。L32 の「同等の権限」も未定義。

**問題:** 権限変更の判断は subject を持てるが、その subject が指す実体がない。委譲の連鎖、失効の波及、ルート権限のブートストラップ、確定者（recorder とは別）の同定ができない。L91 の「自己申告だけで確定権限を付与しない」も、署名やクライアント認証の規定がなければ実装できない。

**修正:** `Authority`（主体、役割、scope、付与者、付与 cut、失効者）と `Delegation` をレコード化し、cut ごとの権限状態を導出する順序を定義する（付与→委譲→失効、失効は以後の確定操作のみ、連鎖の深さ上限など）。v0 の信頼境界を「単一ローカル書き手で authority は監査注記」とするなら、その限界を明記して「自己申告で付与しない」という主張を弱める。署名付きクライアントを採るなら鍵と失効を要件化する。`confirmed_by` を AuthorityRef とは別に持たせる。

### 5. 複数案の採否を 1 判断で表せない

**根拠:** L55 は「結論は Accept、Defer、Reject、Hold と対象命題の組」で、対象は単数。L50 の「案ごとの採否」は任意だが型がない。L109 は「比較した案ごとの採用・部分採用・却下・延期・保留を一つの統合判断に記録する」とし、L115 の MVP-1 は A 案採用・B 案延期を一つの統合判断から取得することを要求する。

**問題:** 単一の結論では A=Accept と B=Defer を同時に表せない。「部分採用」は結論 enum にない。B の「次のメジャー版まで」という解除条件を置く型もない（Spec1 の `revisit_when` は削除済み）。

**修正:** `Judgment.subjects: Vec<SubjectRef>` と `dispositions: Vec<Disposition>` を導入する。

```text
Disposition {
  proposal,
  conclusion: Accept | Partial | Reject | Defer | Hold,
  adopted_scope, adopted_parts,
  defer_condition / revisit_condition,
  reason
}
```

統合判断のトップレベル結論（例: 一つでも Accept/Partial なら Accept）を定義するか、案ごとに Judgment を分けて bundle で束ねる。MVP-1 の取得項目と一致させる。

### 6. Requirement / Obligation のデータモデルがない

**根拠:** L52 は「変更時は新しい版を追加する」とするが `RequirementId` も版番号もない。VO-1 L71 は「要件版、テンプレート、対象、適用範囲」を義務のキーとするが、テンプレートの構造と版の選択規則がない。§4 の表に `Obligation` レコードがない。MVP-2 L117 は「検証義務が一度だけ導出される」ことを要求する。

**問題:** 複数版が同時に適用可能なとき、どの版のテンプレートを使うのか。義務の同一性・状態（Required/Satisfied/Unknown）・再評価履歴をどこに持つのか。キーの正準化がないため「一度だけ」を判定できない。

**修正:** `RequirementId`（系譜）＋単調な版（または supersedes 鎖）＋`RequirementVersion` を定義し、cut 時点の選択規則（最新版／全適用版／衝突）を固定する。`Obligation { key, requirement_version, subject, canonical_scope, state, evidence }` をレコード化し、状態変化を追記イベントにする。テンプレートは `kind, condition, required_evidence, runner, criterion, severity` 程度の固定構造にする。

---

## 高リスク

### 7. §4 のスキーマ表が閉じていない

**根拠:** PL-2 は弁証辺を「不変な辺レコード」とし、CA-1 は `ChangeAnchor` / `RealizationSnapshot`、PL-3 は `RealizationLink`、JD-1 は `Authority`、VO-1 は義務、EV-2 は証拠イベント、ID-4 はトランザクションを要求する。§4 の表は Attempt / Proposal / Judgment / Conflict / Requirement / EvidenceCapsule の 6 種のみ。

**問題:** 実装者が残りのレコードを発明する。フィールドの必須・任意、集合か順序付きリストか、参照の型が不明で、ID-3 の正準化とも接続しない。

**修正:** §4 を「全レコード型の表」にし、各型のフィールド、ID、cardinality、参照先、必須/任意を列挙する。辺レコード（Supports/Qualifies/Defeats/Resolves/AcknowledgesTension）、ChangeAnchor、RealizationSnapshot、RealizationLink、Authority/Delegation、Obligation、Claim、Transaction/Revision、Evidence イベントを追加する。

### 8. Conflict の意味論が二重定義

**根拠:** L85 は「両立しない複数の適用判断が残る場合」を `Conflict` とするが、CF-1 L61 は Conflict を記録されたハイパーエッジとする。CF-1 の種類に `DefeasibleDefeat` があり、PL-2 の `Defeats` 辺と重複する。CF-1 は `AcknowledgesTension` 辺を導入するが、PL-2 の辺型一覧にない。L87 の「検出時に参照した前提」は Conflict のフィールドにない。

**問題:** 「両立しない」を計算で検出するのか、記録された Conflict だけを読むのか。v0 の Claim はタグ＋短い本文＋参照なので、命題レベルの矛盾判定は実装できない。`DefeasibleDefeat` と `Defeats` のどちらが攻撃の真実源かも不明。

**修正:** 導出は **記録済み Conflict のみ**を入力にすると明記する（自動矛盾検出はしない）。`Defeats` 辺を攻撃の唯一の機構とし、`DefeasibleDefeat` は「辺に対応する検出記録」に限定するか削除する。`AcknowledgesTension` を PL-2 の辺型とスキーマに追加する。競合の解決判断が participant になるとハッシュ循環になるため、「Conflict を subject に取る判断は participant になれない」を不変則にする。`stale` 判定用に検出時点の context/premise スナップショットを Conflict に持たせる。

### 9. supersedes の範囲が PL-1 と VS-1 で違う

**根拠:** PL-1 L30 は「同じ対象に対する明示的な置き換え」、VS-1 L81 は「同じ照会範囲を明示的に置き換えた旧判断」とする。PL-1 は「異なる範囲の効力を残す変更は、対象範囲を明示して別の判断として追加する」とする。

**問題:** 同じ subject でも scope が異なる場合、旧判断をどこで superseded にするのか。狭い scope の後継が、広い scope の旧判断を全部消すのか、狭い範囲だけ消すのか。MVP-1 の「統合前 CutRef」や `gj status` の適用判定に直接効く。

**修正:** supersedes を `(subject, replacement_scope)` 単位にする。辺に scope がなければ subject 全体の置換、あればその scope 内だけ旧判断を除外し、外側では旧判断を残す。狭い後継が広い旧判断を消さないことをテストにする。

### 10. 語彙版と ruleset の関係が未定義

**根拠:** JD-2 L57 は語彙版を個々の判断に固定する。PL-4 L36 は ruleset が語彙・解決・義務の導出規則を固定する。L121 は「語彙の動的拡張」を後続課題とする。しかし 1.1 には `Vocabulary` オブジェクトも `RefineVocabulary` 操作もない。

**問題:** 判断の語彙版と照会時の ruleset が異なるとき、どちらで解釈するのか。v0 で語彙を固定するなら、なぜ判断ごとに語彙版が必須なのか。`ruleset_version` が単なる文字列なら、同じ CutRef でも実装間で規則が一致しない。

**修正:** v0 は語彙を固定し、全判断に同じ `vocabulary_version` を要求する（または必須から外す）。拡張を残すなら `Vocabulary` オブジェクトと語彙拡張の判断型を定義し、旧版の意味を保持する解釈規則を書く。`ruleset_version` は ruleset オブジェクトの ObjectId にする。

### 11. 正準エンコードの「型タグ」が曖昧

**根拠:** L22 は ObjectId を「型タグ・スキーマ版・正準ペイロード」のハッシュとする。L24 はタグを null/false/true/整数/文字列/リスト/マップの 0〜6 とし、「型タグとスキーマ版はペイロードとともに 3 要素のリストで包む」とする。

**問題:** この「型タグ」が値型タグなら、全レコードのペイロードはマップなので常に 6 になり、レコード種別のドメイン分離にならない。Judgment と Conflict が同じ schema_version と同じマップ形状を持つと衝突しうる。また「集合として扱うフィールド」がどれか、重複を除去するのかエラーにするのか、Unicode 正規化（NFC/NFD）をどうするか、BLAKE3 の出力長も未規定。

**修正:** `[record_type_tag, schema_version, payload]` のようにレコード種別タグを値型タグと分離する。スキーマレジストリで各フィールドの集合/順序/任意を宣言し、重複キーはエラー、集合フィールドは重複除去、文字列は NFC 固定（または正規化しないと明記）、ダイジェストは BLAKE3-256 と固定する。旧スキーマ版の読み取り規則も書く。

### 12. 冪等性キーと stale parent 再試行が衝突する

**根拠:** L26 は「取り込み元とイベント ID」を冪等性キーとし、同じキーで入力が異なれば衝突とする。同時に、古い親を指定した書き込みは再読込と再評価を求める。

**問題:** 再評価すると Judgment の CutRef（親リビジョン）や context_snapshot が変わり、ペイロードが変わる。同じイベント ID なのに「入力が異なる」と判定され、衝突になる。最初の試行が未コミットなら「前回の結果」も存在しない。トランザクションの committed/aborted 状態を保持するレコードもない。

**修正:** 冪等性の入力を「意味的入力」と「導出座標（親リビジョン、結果 CutRef）」に分ける。同一キー・同一意味的入力の再試行は、未コミットなら再実行、コミット済みなら前回結果を返す。意味的入力が異なり、かつコミット済みのときだけ衝突とする。`IngestRecord { key, input_digest, transaction, state, result }` を追加する。

### 13. Qualifies の始点状態が効かない

**根拠:** L80 は「v0 では辺の確定を条件の追加根拠とし、始点の extension 上の状態には依存させない」とする。L32 は辺の確定に始点判断の確定主体の権限を要求する。

**問題:** 始点が `out`（defeat 済み）や範囲外でも、その Qualifies が対象の適用条件を狭める。これは「現在の結論」を決める extension と矛盾して見える。始点の適用性自体も要求されていない。ガード不明時の「適用が変わりうる」の判定も、対象が既に範囲外なら不明ではない。

**修正:** 意図が保守的な narrowing なら、その理由と「defeat された qualifier を無効化できるか」を明記する。そうでなければ、始点が `in` かつ適用可能であることを要求する。ガード不明は「ガード真/偽で対象の適用判定が変わる場合のみ Unknown」と定義する。複数ガードの論理積も明記済みだが、選言が必要なら別表現を用意する。

### 14. Context snapshot と drift の入力生成が未定義

**根拠:** PL-4 L36 は context_snapshot に観測値・到達不能な観測元・不明属性・証拠可用性・信頼評価入力を含める。SC-1 L65 は版付きスキーマの属性、SC-2 L67 は「現在の一覧」、PM-1 L69 は明示的な前提更新とスナップショット照合を要求する。L111 は `gj status` で「影響候補」を出すとする。

**問題:** 誰が、どの順序で context_snapshot を作るのか。scope 属性と premise key の対応、属性スキーマの版、外延一覧の取得元（provider）が未定義。これがないと、同じ CutRef でも context snapshot が変わり、MVP-3 が破れる。「影響候補」の定義もない。

**修正:** `ContextSnapshot` の型と `build_context(cut)` の手順を定義する。scope 属性スキーマの版を CutRef または ruleset に含める。SC-2 の一覧は `ListId` と provider を固定し、取得不能は Unknown とする。PM-1 の「同一の型と観測条件」は正準キーと値型で定義する。影響候補は「前提キー更新、scope 属性変更、要件版追加、Conflict 参加」のいずれかに一致する判断とする。

### 15. Evidence の型が EV-1/EV-2 を支えない

**根拠:** EV-1 L93 は Replayable に runner・環境・検証基準・最小閉包、Attestation に attestor・対象ハッシュ・保証内容・取得時刻・検証参照を要求する。EV-2 L95 は 4 状態と追記イベントを要求する。§4 L53 の EvidenceCapsule は Claim、対象コード版・前提・条件、取得元・取得方法、支持強度、原成果物ハッシュ、抜粋・反例のみ。

**問題:** runner/環境/基準/閉包、attestor/attestation、取得記録、閉包廃棄イベントがフィールドにない。EV-2 の「信頼できる attestation」の信頼規則もない。Replayable の閉包が部分的に残る場合、runner だけ欠ける場合の状態も未定義。証拠の対象がコード版に固定されているが、Proposal/Requirement への証拠も必要。

**修正:** EvidenceCapsule に `verification: Replayable{closure,runner,environment,criterion} | Attested{...}`、`acquired_by/method`、`source_attempt`、`excerpt`、`counterexample` を持たせる。`EvidenceClosureDiscarded` / `EvidenceAttested` / `EvidenceUnavailable` を追記イベントとして定義する。v0 の信頼済み attestor 集合を ruleset に固定し、状態導出表（閉包の有無、runner/環境の有無、attestation の信頼、取得記録の有無）を書く。対象はコード版に限らず型付き subject にする。

---

## 中・低

- **Git バックエンドがない。** G-3 L14 と CA-1 L40 は jj 前提。Spec3 は「Git ではコミットを当時のコード版として記録できる」とする。v0 を jj 専用と明記するか、`CommitAnchor`（CommitId/TreeHash、ChangeId なし）のプロファイルを追加する。
- **GC の dry-run が空転する。** L101 は「記録した判断」を保持起点にするため、全 Judgment が root になり、判断は消失候補にならない。v0 の意図が「判断は全保持、raw 成果物と閉包だけ候補」なら、そう書く。将来削除では Supports/Qualifies の根拠証拠も到達対象にする。
- **CA-2 の不一致時の優先順位がない。** L42 は「照合する」だけ。スナップショットを権威とし、op log の不一致は検証エラーとして返し、黙って更新しないと明記する。「候補が複数」の条件も定義する。
- **単独 Claim のレコードがない。** EV-1/EV-3 は Claim を保存対象にするが、§4 には Claim レコードがない。`Claim` または `FailedAttemptInsight` を追加し、抽出者・方法・元 Attempt を持たせる。
- **SE-2 が秘密の Claim 本文を扱えない。** L99 は原成果物と抜粋だけを外部ストアに置く。Claim 本文自体が機密になりうるため、フィールド単位の分類とマスキングを定義する。マスキング後のハッシュは元ハッシュと一致しないので、commitment か「検証不能」の明示が必要。
- **jj の読み取りが operation を増やさないことを要件化する。** L38 の「一意に選べるワークスペースの operation」は、working copy の snapshot を契機に新しい operation を作りうる。照会は read-only で、dirty な working copy は明示的に Unknown/要指定とする。
- **系譜 DAG の循環検証がない。** PL-1 L30 は DAG を不変則とするが、トランザクション時に derived_from/supersedes の閉路を拒否する規則がない。
- **結果の正準順序がない。** MVP-3 の等値判定のため、集合フィールドと結果配列のソートキーを定義する。
- **非目標が落ちている。** Spec1 の NG-1〜5（VCS ではない、探索木保存ではない、自動推論しない、テレメトリ基盤ではない、集約を自動化しない）が 1.1 にない。G-3/G-4 だけではスコープ防衛が弱い。
- **文書の規範関係が不明。** ヘッダは Spec1 を「基礎仕様」とするが、1.1 は Spec1 の型・OQ・非目標を置換している。`docs/` には Spec2（v0.3、Decision/TestObligation/Boundary という別モデル）も併存する。1.1 が Spec1 を置換するのか差分なのか、Spec2 との関係を明記する。

---

## 前回レビューの反映状況

| レビュー | 解消した点 | 未閉塞 |
|---|---|---|
| Longcat | cut の導入、GC 空拡張の禁止、Defeats のみの Dung 写像、VS-1 の合成順序、CA-2 のスナップショット | ledger revision の同一性、Authority の実体、drift の oracle、CA-2 の不一致規則 |
| DeepSeek | 弁証辺の一級化、attestation 自動昇格の禁止、Proposal/Requirement の対象化、undecided/stale の追加 | 語彙拡張の実体、Acceptance の効果、Conflict participant の循環制約、DefeasibleDefeat の重複 |
| Beam | ID をハッシュ入力から除外、Scope を有限等値条件に固定、active Conflict の定義、realization snapshot | cut の選択規則、未定義型の閉塞、Authority と Attestor の分離は概念のみ、§4 のスキーマ閉包 |

---

## 修正順

1. §4 を全レコード型の表に閉じ、ID・cardinality・参照を固定する（7）。
2. `Revision`/`Transaction` と CutRef の親リビジョン意味論、導出結果の型を固定する（1, 2, 12）。
3. Acceptance の `confirmed` 述語、成熟度・敗北耐性の効果、確認と記録の分離を定義する（3）。
4. Authority/Delegation と評価順序、信頼境界を定義する（4）。
5. 複数案の Disposition と Requirement/Obligation の版・テンプレートを定義する（5, 6）。
6. Conflict の単一機構、Qualifies の始点状態、Context builder、Evidence の型と状態表を詰める（8, 9, 13, 14, 15）。
7. Git プロファイル、GC の候補範囲、文書の規範関係を整理する。

設計思想（判断を導出値にし、証拠を一方向に劣化させ、系譜と弁証を分ける）は維持できる。上記は思想の否定ではなく、v0 の JSON 契約と受け入れテストを成立させるための欠落補完。
