# MVP-1 期待出力: `gj why <change-id>`

統合後の ChangeId（`vuwwsorn...` 系）を入力に、以下が返れば合格。
ID 類は内容アドレスなので実値は実行時に確定する。構造と必須項目が一致すること。

```json
{
  "cut": {
    "ledger_revision": "<LedgerRevisionId>",
    "operation": "<JjOperationId>",
    "context": "<ContextSnapshotId>",
    "ruleset": "<RulesetId>"
  },
  "target": { "kind": "change", "change_id": "<ChangeId>" },
  "decision": {
    "state": "Resolved",
    "judgments": [
      {
        "judgment": "<JudgmentId>",
        "level": "Level2",
        "conclusion": "Integrate",
        "confirmed": true,
        "decided_by": "<PrincipalId>",
        "reason": "A案を採用。既存クライアントを壊さず、互換性テストも通った。B案は次のメジャー版まで延期。",
        "dispositions": [
          {
            "label": "A",
            "proposal": "<ProposalId>",
            "outcome": "Accept",
            "summary": "既存APIの互換性を維持し、list_users を追加する",
            "reason": "既存クライアントを壊さず、互換性テストも通った"
          },
          {
            "label": "B",
            "proposal": "<ProposalId>",
            "outcome": "Defer",
            "summary": "APIを簡素化するが既存の get_user 互換性を壊す",
            "reason": "破壊的変更は次のメジャー版まで延期する",
            "milestone": "next-major"
          }
        ],
        "evidence": [
          {
            "evidence": "<EvidenceId>",
            "claim": "互換性テスト3件がすべて成功",
            "artifact": "<ArtifactHash>",
            "method": "unittest"
          }
        ],
        "realization": {
          "change": "<ChangeId>",
          "commit": "<CommitId>",
          "role": "Implement"
        }
      }
    ]
  }
}
```

## 合格条件チェックリスト

- [ ] 入力した ChangeId から RealizationLink 経由で Judgment に到達する
- [ ] A案・B案それぞれの作業者(proposer)と採否(outcome)が返る
- [ ] 採否を確定した主体(decided_by / recorder)が返る
- [ ] 理由(reason)が返る
- [ ] 互換性テストへの参照(evidence → artifact)が返る
- [ ] amend 後も同じ ChangeId で同じ Judgment に到達する（ChangeAnchor は change 基準で逆引き）
