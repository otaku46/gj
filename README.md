# gj

gj は、jj で管理するソフトウェア開発の**判断と根拠を記録する台帳**です。現在のコードから、どの案を比較し、誰が何を選び、どんな前提や証拠に基づいたかをたどれます。

たとえば、並列に作業するエージェントが「既存 API を維持する案」と「API を簡素化する案」を出したとします。gj に案ごとの採否と理由を記録すれば、後から `why` で採用案、延期した案、確定した主体、参照した証拠を確認できます。前提が変わったときは、当時の理由を残したまま見直しの対象を特定できます。

## インストール

Rust と Cargo、Git、jj が必要です。リポジトリのルートで実行します。

動作確認済みの環境は macOS（jj 0.42.0）です。attestation の署名に OpenSSH の `ssh-keygen` を使うため、それを含む環境が必要です。Windows ネイティブビルドは現時点の対象外です。

```sh
cargo install --path rust --locked
```

CLI の名前は `gj-rs` です。インストールせずに使う場合は、`cargo build --manifest-path rust/Cargo.toml --release --locked` でビルドし、`rust/target/release/gj-rs` を実行してください。

## 使い始める

jj リポジトリのルートで次のように進めます。

1. `gj-rs init --actor reviewer` で台帳と初期の確定権限を作る。
2. `gj-rs decide --reason '既存 API の互換性を維持する' --conclusion Accept` で判断候補を記録する。
3. 候補をレビューし、確定トークンと権限者名を付けて確定する。確定系コマンドには `GJ_CONFIRM_TOKEN`（`.jj/gj-confirm.token` の内容）と、init で登録した `--actor`（または `GJ_ACTOR`）が必要です。

   ```sh
   GJ_CONFIRM_TOKEN="$(cat .jj/gj-confirm.token)" \
     gj-rs confirm CANDIDATE_ID --actor reviewer
   ```

4. `gj-rs why CHANGE_ID` で、判断・案ごとの採否・理由を読む。

ID の取り方と確定操作、2案を比較する実行例は [使い方ガイド](docs/usage.md) にあります。

## 現在の対応範囲

- 判断候補の記録と確定、案ごとの採否、同じイベント ID での再送
- 別々の変更で並行した作業の Attempt 記録（独立追記で並行取り込み可能）と、記録済み Proposal を参照する一括統合採否
- コードから判断への逆引き、前提の変化と衝突解決の表示。統合判断から各案の Proposal・Attempt・開始 cut・証拠・採否理由まで `why` で遡れます
- jj の amend / rebase / squash / split / undo 相当の来歴と、コード衝突の解消来歴
- 証拠の取得・再実行記録と attestation による真正性保証

確定操作はローカルトークンで保護するため、同じ OS ユーザーを共有するエージェント間の本人確認には使えません。

## 開発と設計

日常利用の例は Rust CLI を使います。Python 版は同じローカル台帳を扱う実装として、互換性の比較に使っています。

```sh
cargo test --manifest-path rust/Cargo.toml --locked
cargo build --manifest-path rust/Cargo.toml --locked
python3 -m unittest discover -s tests
python3 rust/parity_check.py
surc check surv.toml
surc verify surv.toml
```

Python のテストには `blake3` が必要です。パリティテストは `rust/target/debug/gj-rs` と jj を使います。最後の2コマンドには Surv の `surc` が必要です。

- [使い方ガイド](docs/usage.md)
- [Spec1.1](docs/spec_gj1.1.md) と [Spec1.2 の差分](docs/spec_gj1.2_delta.md)
- [Surv-IR のマニフェスト](surv.toml)
