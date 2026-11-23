# gj Spec1.1 レビュー (review_swe2)

**対象:** `docs/spec_gj1.1.md` (203 行, Draft / レビュー反映版)
**レビュー日:** 2026-11-20
**照合資料:** `review_qwen4.md`, `review_deepseek4.1.md`, `prev_review/flag_*.md`, `prev_spec/spec_gj.md`, `prev_spec/spec_gj2.md`, `prev_spec/spec_gj3.md`, `aufubehen.md`

---

## 総合判定

**前回 2 レビューのブロッカーはほぼ全て本文に反映済み。v0 の骨格は実装可能な水準に達した。** 残るのは (a) §4 の埋め込み型が ID-3 の正準符号化を支えきれていない点、(b) 導出意味論の細部（前提漂流・ガード照合・Level 2 結論語彙）、(c) 文書のリンク切れと genesis ブートストラップ、の 3 系統。思想（判断を導出値にし、証拠を一方向に劣化させ、系譜と弁証を分ける）は維持されており、修正は欠落補完の範囲に収まる。

### 前回指摘の解消確認（主要項目）

| 前回指摘 | 反映先 | 判定 |
|---|---|---|
| deepseek#1 導出結果の型なし | VS-4 `{cut,target,derived,live_availability}`、VS-5 decision/verification 分離、live_availability を等値判定から除外 | ✓ |
| deepseek#2 CutRef 自己参照 | PL-5 evaluation_cut = 公開 TX の**親**リビジョン、公開リビジョンは records から逆引き | ✓ |
| deepseek#3 Acceptance の効果なし | JD-3「v0 の導出には使わない」監査用メタデータと明記 | ✓ |
| deepseek#4 Authority 不在 | Authority / AuthorityChange レコード、SE-2 の付与・失効・委譲・連鎖失効 | ✓（G1 参照） |
| deepseek#5 / qwen H2 複数案の採否 | JD-2 `Integrate` + `Disposition`（Partial/Defer の必須条件付き） | ✓（M3 参照） |
| deepseek#6 / qwen H4 要件・義務モデル | Requirement の previous 鎖、VO-1 義務キー、VO-2 導出ビューと充足規則 | ✓ |
| deepseek#7 / qwen M7 §4 未閉塞 | §4 が ~20 レコード型に拡張 | △（G2 参照：埋め込み型の型付けが残る） |
| deepseek#8 Conflict 二重定義 | 記録済み Conflict のみ、Defeats が唯一の攻撃、CF-1 で辺の終点を型分け、解決判断は参加者になれない | ✓ |
| deepseek#9 supersedes 範囲 | PL-1 `Supersession{predecessor, replacement_scope}`、照会点で範囲一致時のみ除外 | ✓ |
| deepseek#10 語彙・規則版 | JD-3 vocabulary_version、Ruleset レコード、ID-3 で「語彙版=命題解釈、規則版=導出」と分離 | ✓ |
| deepseek#11 正準符号 | ID-3 が値型タグ・i64/u64 BE・文字列長前置・集合整列・任意省略まで規定 | ✓（L2 参照） |
| deepseek#12 冪等性と stale parent | ID-5 が意味入力と導出座標を分離、未コミット古親は再評価再試行 | ✓ |
| deepseek#13 Qualifies 始点状態 | VS-1.2「始点が後から敗北しても効力は残る」と設計判断として明記 | ✓（H2 で残課題あり） |
| deepseek#14 Context/drift 入力 | PM-1 の固定→観測→ContextSnapshot 保存手順、PM-2 の影響候補定義 | ✓ |
| deepseek#15 Evidence 型 | EvidenceCapsule 拡張、EvidenceEvent/Attestation/ReplaySpec、EV-2 状態表 | ✓ |
| qwen H1 解決が参加者を除外しない | VS-2.3 で非採用参加者を選択集合から除外、競合解決は active に戻す | ✓ |
| qwen H3 CutRef 成分 | PL-4 で LedgerRevisionId/ContextSnapshotId/RulesetId に固定、PM-1 で snapshot を内容アドレス化・保存 | ✓ |
| qwen M1 supersedes 三値 | PL-1 で replacement_scope ⊆ 両 Scope、範囲外は旧判断を残す | ✓ |
| qwen M2 drift 攻撃元 | VS-1.4「漂流した始点は攻撃を生じない→標的は in に復帰しうる」を派生変化として表示 | ✓（設計判断として明記） |
| qwen M4 外延漂流の入力源 | SC-2 が ContextSnapshot 経由・同一取得元に固定 | ✓ |
| qwen M8 証拠状態→充足 | VO-2 が Replayable または保証付き Attested のみを充足に認める | ✓ |
| qwen M9 Git 不在 | G-5「v0 は jj 専用」、CA-2「Git 単独の CommitAnchor は後続」 | ✓ |
| qwen M10 文書位置づけ | ヘッダで「本文が v0 の要件」、Spec1=前版、Spec2=設計案と明記 | ✓（L1：リンク切れのみ残る） |
| aufubehen 入力契約・粒度・Resolved/Verified | WF-1〜3（decide 一発・既定値・N案=1 Integrate）、VS-5 で decision/verification 分離 | ✓ |
| aufubehen 書き換え・コード衝突 | CA-3 の操作別逆引き表、CA-4 CodeConflict/CodeResolution | ✓ |

---

## ブロッカー（v0 実装前に必須）

### B1. §4 のフィールド型が ID-3 の正準符号化を支えきれていない

ID-3 は `[record_type, schema_version, payload]` の payload を「マップ」とし、キー一意・UTF-8 バイト順を要求する。つまり**全レコードの全フィールドについて、キー名・値型・必須/任意・集合/リストの区別が確定していなければ実装者が符号化を発明する**ことになる。現状、以下は日本語の散文で、型が確定していない：

- `PremiseManifest.entries`「前提キー、値型、期待値または ObjectId、観測元、基準版」— タプルかマップか、キー名は何か。「基準版」の型も不明。
- `ContextSnapshot.observations / inventory / evidence_inputs` — 同上。3 つの部分構造それぞれのフィールド名と型がない。
- `Ruleset` — 「属性・前提・一覧の型と取得元、導出規則の版…」が一つの散文フィールドに見える。構造化が必要。
- `EvidenceCapsule` — `取得元・取得方法・取得時刻`、`支持強度`、`premises` など 10 項目超が無型。`premises` が PremiseManifestId か埋め込みかも不明。
- `CodeConflict.sides`「オブジェクト参照または欠落理由」、`CodeResolution`「採用した側または組み合わせ」、`RewriteRecord`「箇所の対応?」、`AuthorityChange`「授権または失効の種類」— いずれも型なし。
- 埋め込み型（`Template`、`Claim`、`Acceptance`、`AuthorityRef`、`Disposition`、`Supersession`、`Scope`）も、JD/SC/PL 各節に意味はあるが**フィールド名と型の表がない**。特に `Template`（VO-1 が詳細を要求）と `Claim`（JD-1）はハッシュ対象になる以上、構造を固定する必要がある。

**修正:** §4 を「レコード型 → フィールド名 → 型」の表に拡張するか、付録として全埋め込み型のスキーマを定義する。`{...}`/`[]`/`?` の既存記法をそのまま全フィールドに適用すればよい。これがないと MVP-3 の「同一 CutRef で等しい derived」だけでなく、ObjectId 自体の実装間一致が保証できない。

### B2. 前提漂流した判断の適用性が未定義

PM-1 は前提ごとの照合結果（異なる値→漂流、照合不能→不明）を定義し、VS-3 は「適用できる結論がないと確定する場合は NotApplicable とし、**漂流**や失効などの理由を返す」とする。しかし：

- 前提が漂流した判断は、選択集合・extension の計算でどう扱われるか。`in` のまま適用候補か、適用外か、Unknown に落ちるかが書かれていない。Defeats 辺が効かなくなること（VS-1.4）と、判断自身の結論が適用されることは別問題。
- Judgment に複数の前提があり、一部漂流・一部不明・一部一致の場合のロールアップ規則がない（SC-1 の三値論理と同じ形で定義すべき）。
- 漂流は「適用性 Unknown」なのか「適用性 Mismatch（範囲外相当）」なのかで、VS-3 の Resolved/Unknown/NotApplicable の帰結が変わる。MVP-2（前提漂流→義務導出→充足）はこの帰結に依存する。

**修正:** 「判断の前提状態 = entries の照合結果の集約（全て一致→Fresh、いずれか漂流→Drifted、いずれか不明→Unknown、Declared 空→Fresh）」と、「Drifted/Unknown の判断は適用候補から外れ、要約では理由付きで表示する」等の規則を VS-1.2 または新節に明記する。Attack graph 上の扱い（漂流判断も攻撃されうるか、攻撃しうるか — 現状「漂流した始点は攻撃を生じない」のみ）も併せて。

### B3. DialecticEdge.confirmation が必須で「未確定の辺」を記録できない

§4 の DialecticEdge は `confirmation: AuthorityRef` が必須（`?` なし）。一方 VS-1.4・VS-2 は「**確定済みで**ガードが一致する辺を攻撃/解決とする」と、未確定辺の存在を前提にした書き方をしている。Judgment.confirmation は任意（暫定候補を許容）なのに対し、辺は記録時点で必ず権限確認済みでなければならない。

この非対称には二つの解釈があり、どちらも副作用がある：

- (a) 辺は常に確定済みで記録される → エージェントは権限なしに Supports/Defeats を**提案すらできない**。弁証面への入力経路が「権限者のみ」になり、G-2「エージェントが構造化イベントを送信する」の恩恵が辺に及ばない。
- (b) 未確定辺を許すべき → confirmation を任意にし、VS-1.4 の「確定済み」判定（authority が evaluation_cut で有効か）を定義する必要がある。

**修正:** どちらかに決める。(a) なら「辺レコードは権限者のみが公開でき、提案は Judgment/AttemptResult 経由」と明記。(b) なら confirmation を `AuthorityRef?` にし、Judgment と同じ確定述語を適用する。現状はスキーマと導出規則が矛盾して読める。

---

## 高（意味論・整合）

### H1. Level 2 の結論語彙が Integrate 以外にない

JD-4 は Level 2 を「改訂・解決・統合・権限変更の判断」とするが、JD-1/JD-2 が定義する結論は Accept/Defer/Reject/Hold（Level 1 用）と Integrate（統合用）のみ。すると：

- Conflict を解決する判断（Resolves 辺の始点）は何を結論に持つか。target=Conflict（SubjectRef で可）で conclusion=Accept か。命題は何か。
- 権限変更の Level 2 判断（AuthorityChange の根拠）は何を結論に持つか。
- supersedes で前判断を改訂する判断は Level 1 か Level 2 か。「改訂」が Level 2 なら、通常の判断更新にも Level 2 が要り、Level の意味が膨らむ。

**修正:** Level 2 の結論を列挙する（例: `Resolve { selected }`、`Authorize { authority_change }`、`Revise` 等）か、「Level 2 も Accept/Defer/Reject/Hold/Integrate を使い、種類は関連レコード（Resolves/AuthorityChange/Supersession）で判別する」と明記する。VS-2 が要求する「確定した判断」の結論条件もここで固定できる。

### H2. Qualifies/Defeats 辺のガード照合対象が未定義

VS-1.2「ガードが一致する辺」、VS-1.4「ガードが一致する辺を攻撃」、VS-2.2「ガードが一致し…Resolved 候補」— ガードは `Scope` 型（SC-1）だが、**何と照合するか**が書かれていない。自然な読みは「照会対象の適用範囲」だが、考えられる解釈が複数ある：

- 照会の target scope との積が非空か（範囲重なり）
- 始点・終点両判断の Scope との関係
- 評価コンテキスト（ContextSnapshot の属性値）に対するガード Scope の三値評価

SC-1 は単一 Scope の三値評価（適用/範囲外/不明）を定義するが、ガード×両端×照会範囲の合成規則がない。「ガード不明のときは適用・非適用で判定が異なる場合に不明」（VS-1.2）はこの合成があって初めて計算できる。

**修正:** 「辺が照会 (target, cut) に適用される ⟺ guard の評価値が Mismatch でなく、始点・終点がともに適用候補である」等、ガード評価の手順を一文〜一段落で固定する。ガード不明時の伝播（VS-1.2 の記述）との整合も確認。

### H3. evaluation_cut を誰が・いつ刻むか

PL-5「evaluation_cut は公開するトランザクションの**親リビジョン**と…を指す」。しかし ID-6 で親は書き込み口が公開時に選ぶため、**クライアントは要求時点で ledger_revision を確定できない**。WF-2「CLI は現在の jj operation と台帳リビジョンから評価切断面を構成」は、キュー待ちの間に親が進むと古い cut を刻むことになる。

- 暫定（未確定）判断の evaluation_cut が古いまま公開されることを許すか。
- 許すなら「暫定記録の cut は参考情報、確定時に再評価した cut で上書き」等の規則が必要。確定は JD-3 により新 Judgment（derived_from）なので、実質「確定判断が正しい cut を持つ」なら暫定側はどうでもよいが、その場合暫定記録の evaluation_cut の意味を明記すべき。
- 確定済み判断の照合（PL-5「親の変更で照合が通らない場合は再評価」）は、要求の意味入力が同じでも導出座標が変わるため再試行ループになりうる。打ち切り条件（再評価 N 回で Conflict 返却など）がない。

**修正:** 「evaluation_cut.ledger_revision は書き込み口が公開時に刻む」「暫定記録は要求時 cut を保持し確定判断で更新される」等、主体とタイミングを固定する。ID-5 の input_digest が導出座標を含まない設計と整合させる。

### H4. genesis と初期 Ruleset/語彙のブートストラップ

SE-1「台帳作成時にローカル管理者一人を genesis の権限として登録」。しかし §4 の Authority は `grantor`・`grant_cut`・`parent_grant?` を持ち、AuthorityChange は「根拠となる Level 2 判断」を必須とする — genesis 権限はいずれも持てない。また CutRef.ruleset は RulesetId を要求するが、**最初の Ruleset を誰が・どの権限で公開するか**が未定義（鶏と卵）。

**修正:** genesis Authority を特例として定義する（grantor=null 等、フィールドを任意化するか genesis フラグを付ける）か、§4 に genesis 用の構成レコードを追加。初期 Ruleset は「台帳作成 TX に同梱」等と明記。

---

## 中

### M1. 文書リンク切れ

L5-6 の `[Spec1](spec_gj.md)`、`[Spec2](spec_gj2.md)`、`[Spec3](spec_gj3.md)` は `prev_spec/` に移動済みでリンクが切れている。パス修正か、prev_spec を残す意図なら相対パスを直す。§10 の prev_review/・同階層レビューへのリンクは正常。

### M2. 「同じ案は一つの統合判断に一度だけ」の範囲

JD-2 のこの文は、(a) 一つの Integrate 判断内での重複禁止か、(b) 系列全体で一度きりかが読める。(b) だと Defer→再評価→再 Accept の流れ（MVP-2 の思想）と矛盾する。(a) なら、別の Integrate 判断が同じ ProposalId を Disposition に含められる — その場合「どの統合判断が最新の採否か」の導出規則（supersedes? 最新 publish?）が必要。**修正:** 範囲を明記し、複数 Integrate が同一案を含む場合の優先順位を VS-2/VS-3 に一行追加。

### M3. VS-3「一意の結論」の粒度

「選択集合に一意の結論がある場合は Resolved」— 「結論」が (Accept/Defer/Reject/Hold) の値なのか、(結論, 正準化命題) の対なのかで結果が変わる。target に対し Accept(P1) と Accept(P2) が両方 `in` のとき：

- 結論=値のみなら Resolved(Accept)。
- 結論=(値,命題) なら「複数の異なる結論」→ 両立性未確定 → **Unknown**。

後者だと、複数命題を持つ通常の対象が常に Unknown になり `gj why`/`gj status` が実用にならない。**修正:** 「結論」の単位を定義し、互換な複数命題の集約規則（例: 全て Accept なら Resolved、Reject 混在は Conflict 記録がなければ Unknown）を書く。あわせて「正準化した命題」の正準形を定義（ID-3 は Unicode 正規化なし → Claim の正準バイト列一致と明記するのが自然）。

### M4. 書き換え取り込みが必要とする「過去 operation のアンカー」

CA-3 の RewriteRecord は `sources/destinations: {ChangeAnchorId}` を要求し、ID-2 により参照先は同一 TX か公開済みでなければならない。つまり**過去 operation 時点のコミットに対する ChangeAnchor + RealizationSnapshot を、取り込み時に遡って作成する**必要がある。しかし CA-1 は「記録時は対象コミットを一意に選び…RealizationSnapshot を同じトランザクションで固定」とあり、**過去 operation に対するアンカー生成の可否・手順**（op log から復元するのか、当時に記録されたスナップショットが必要か）が未定義。op log 喪失時（CA-2）に RewriteRecord 自体が作れないのかも不明。

**修正:** 「アンカーは任意の既知 operation に対して op log から生成可能」「op log 喪失時は RewriteRecord を Unknown provenance で記録」等を CA-1/CA-2 に追記。

### M5. jj 操作種別の網羅性

CA-3 の表は amend/rebase/split/squash/undo のみ。jj には少なくとも `abandon`（変更破棄）、`describe`（メタデータのみ）、`move`/`parallelize`/`diffedit` 等がある。特に **abandon** は ChangeAnchor が指す変更自体が消えるため、リンクの行き先が宙に浮く。`describe` は TreeHash 不変で無害だが、表にないことで実装者が個別判断する。

**修正:** 対象操作を列挙するか、「表にない操作は provenance=Unknown の RewriteRecord として記録し、対応付けを試みない」と既定を明記。

### M6. ID-6「独立した追記」の列挙

「作業・提案・検証の独立した追記ではクライアントによる親指定を省略できる」— どのレコード型が該当するか未列挙。Attempt/Proposal/AttemptResult/EvidenceCapsule は推測できるが、DialecticEdge・RealizationLink・ContextSnapshot・RewriteRecord は？ 特に **ContextSnapshot は CutRef の構成要素**であり、評価元リビジョンとの関係（PM-1「評価元の台帳リビジョンを変更しない」）を考えると、親省略の可否は意味を持つ。

**修正:** 親省略可のレコード型を列挙する。

### M7. 義務状態に「失敗」がない

VO-2 の義務状態は Unknown / 対象外 / Required / Satisfied のみ。検証を実行して**失敗**した場合、証拠は記録されるが義務は Required のまま。「未検証」と「検証して失敗」を照会で区別するには evidence_states（VS-5）を見る必要がある — それが意図なら「義務状態は成功のみを反映し、失敗は証拠状態で見る」と明記。さもないと「Pending」の意味が「未着手」と「失敗確定」を混ぜる。

### M8. EvidenceCapsule と EvidenceEvent の関係

EV-2 は「切断面に可視な追記イベントと ContextSnapshot の評価入力から」状態を導くが、EvidenceCapsule 自体が公開されても EvidenceEvent がなくてよいのか不明。RecordedOnly の「取得記録」は capsule 内の `取得記録参照` で足りるのか、event が必須か。**修正:** 「capsule 公開時に種別 X の event を必須とする」または「event は attestation/ unavailable の追記のみで、capsule 自体が取得記録を兼ねる」と明記。

---

## 低

- **L1.** M1 のリンク切れ以外に、§10 の「反映先」が現行本文と一致するかは未照合。表自体は妥当。
- **L2.** ID-3 の細部：(a) 長さ・要素数の前置 u64 は型タグなしの生 8 バイトか（恐らく意図通りだが明記推奨）。(b) map のキーも文字列としてタグ+長で符号化されるか — 「各キーと値を順に符号化」で暗にそうだが、キーに値型タグを付けるかでバイト列が変わる。(c) `[record_type, schema_version, payload]` の外側リスト自体も正準リスト符号化で包むことを一文明記。(d) Set の「正準バイト順」は要素の符号化バイト列の辞書順 — 埋め込みレコード（Disposition 等）でも再帰的に定義されるので OK だが、実装者向けに一行あると親切。
- **L3.** ID-4：既に公開済みのレコード ID を後の TX の `records` に含めてもよいか未定義（冪等・無害だが、公開集合の「差分」として扱うなら重複は拒否すべきか）。
- **L4.** IngestReceipt が公開リビジョンを持たず逆引き依存 — v0 の履歴走査前提なら妥当だが、「保存済み結果を返す」再送応答に公開リビジョンを含めるかを WF-1 と整合させて明記。
- **L5.** VS-2.2「攻撃の計算で候補が一つ以下まで確定した場合は inactive」— 「候補」が Resolved 候補か参加者か文脈依存。前の節の「競合する参加者」と用語を揃える。
- **L6.** PremiseManifest「基準版」の意味（Ruleset 版か、観測基準時刻か）。
- **L7.** RealizationLink に evaluation_cut/confirmation がない（recorder のみ）。リンク作成に権限を要しない設計なら意図的だが、SE-2 が「実体化リンクの撤回」に権限を要求する非対称の理由を一行。
- **L8.** AttemptResult.result の union 記法「ProposalId / ChangeAnchorId / EvidenceId」— Attempt が Judgment を直接生まない設計の確認（Judgment は decide 経由なので恐らく意図通り）。
- **L9.** MVP 網羅性：Qualifies のガード不明→Unknown、AcknowledgesTension→acknowledged、LinkRetraction、Authority 委譲の連鎖失効、辺確定の権限要件が受け入れ条件にない。少なくとも「委譲失効後の操作拒否」「誤リンク撤回と再リンク」は MVP-3/5 に追加候補。
- **L10.** `jj_operation` の型が未定義（jj の operation ID の表現 — おそらく ContentHash 系の 16 進文字列だが、ID-3 の「バイナリの参照は小文字 16 進」との関係を明記）。
- **L11.** CutRef の成分間整合：ContextSnapshot.as_of_revision/jj_operation が CutRef.ledger_revision/jj_operation と一致すべきか、Ruleset/ContextSnapshot が ledger_revision より後に公開されたものを参照してよいか、の制約がない。固定入力として許すなら「任意の組み合わせを許し、意味解釈は導出側の責務」と明記。
- **L12.** aufubehen.md の残件：「軽さ vs 重さ」のトレードオフと OQ-7（記録の副産物化）は WF-1〜3 で大部分が吸収されたが、「エージェントが低品質判断を量産する」リスク（儀式化）は依然 OQ。spec 内で「v0 は固定タグ＋短文の保守的開始」と明記済みなので、残るのは実測の問題 — 本文への追記は不要だが、§9 後続課題に「記録品質の計測」を加えると誠実。

---

## 修正順の提案

1. **B1**（§4 の型付け）— ID-3 の実装可能性の根幹。他の全作業の前提。
2. **B2 + H2**（前提漂流のロールアップとガード照合）— VS-1/VS-3/VS-5 の帰結に直結。MVP-2/3 の合否を左右する。
3. **B3 + H1**（辺の確定述語と Level 2 結論語彙）— スキーマと導出の整合。H1 は B3 の結論に依存。
4. **H3 + H4**（evaluation_cut の刻印主体、genesis/Ruleset ブートストラップ）— 並行取り込み（MVP-4）と初期化の実装を止める。
5. **M1〜M8** — M2/M3 は照会結果の定義に関わるので早めに。M4/M5 は CA-3 の完全性。M6〜M8 は仕様の明確化。
6. **L 群** — 実装と並行で潰せる。

設計思想と前回指摘の反映は良好。上記は全て「v0 の受け入れ条件を実装可能な契約にする」ための欠落補完であり、思想の修正を要する指摘はない。

---

*レビュー終了*
