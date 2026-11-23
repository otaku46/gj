# gj evidence standing acceptance model

Surv Behavior IR の型付きレコード表・ID 参照・`forall`/`exists`・`reach` ゴールを使い、
gj の `EvidenceStanding` 判定（spec EV-2）を有限射影として検証する受け入れモデル。

- `surv.toml` / `evidence.toml` — Structural IR（有限射影スキーマと func/mod）
- `evidence.behavior.toml` — 振る舞いモデル（capsules / attestations / checks / rules の表）
- `replay_gj.py` — `surc verify --format json` のトレースを gj の `_evidence_standing` に再生するアダプター

spec 1.2 の二分モデルに対応: `checks` 表は `AttestationVerification`
（attestation・ruleset・result）で、attestation 本体は検証記録への逆参照を
持たない。評価は `VerificationRecorded` で結ばれた検証（`selected_check`）が
attestation を直接指すかで決まる。

## 前提

`observe`・`tables`・`reach`・`--format json` を含む Behavior IR が必要。
`~/.cargo/bin/surc` が古い場合は Surv リポジトリでビルドしたものを使う:

```sh
~/Prog/surv/Surc/target/release/surc verify acceptance/evidence/surv.toml
# または PATH を更新する場合: cd ~/Prog/surv/Surc && cargo install --path .
```

## 実行

```sh
cd acceptance/evidence
SURC=~/Prog/surv/Surc/target/release/surc
$SURC check surv.toml
$SURC verify surv.toml --format json > /tmp/evidence.json

python3 replay_gj.py --gj ../.. --goal bound_is_attested < /tmp/evidence.json
python3 replay_gj.py --gj ../.. --goal unrelated_is_recorded_only < /tmp/evidence.json
```

期待: `bound_is_attested` → `Attested`、`unrelated_is_recorded_only` → `RecordedOnly`、
どちらも mismatches なし。

## 変異検査

モデルをコピーし、評価アクション（`update.standing`）から
`and v.attestation == a.id` の行だけを削除する
（不変条件側の照合は残す）。

```sh
$SURC verify /path/to/mutant.behavior.toml --manifest surv.toml --format json > /tmp/mutant.json
python3 replay_gj.py --gj ../.. < /tmp/mutant.json   # exit 1: mismatch
```

変異モデルは反例で `Attested` を返し、gj での再生は `RecordedOnly` を返す —
「保証内容の照合がないと Attested になる」バグをモデルと実装の両側で検出できる。

## 射程の注意

- このモデルは gj のスキーマの**有限射程影**であり、実スキーマ（SubjectRef 等）を
  そのまま写したものではない。アダプターは記号 ID から一時台帳を組み立て、
  capsule の subject に合成識別子を割り当て、spec 1.2 の公開順
  （attestation → AttestationAdded → AttestationVerification →
  VerificationRecorded）でイベントを追記して `_evidence_standing` を呼ぶ。
- 検証範囲はこのフィクスチャ（証拠1件・attestation1件・検証記録2件）での判定。
  Replayable の runner 束縛・ResourceUnavailable の資源分類など、
  このモデルが抽象化していないゲートは `tests/test_behavior_models.py` の
  `EvidenceDecisionTableTest` が担う。
