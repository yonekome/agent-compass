# 変更履歴 / Changelog

対象 / Scope: v0.1.0 Alpha (Python `0.1.0a0`) · [MIT](LICENSE).

## 0.1.0 Alpha（公開準備中 / Unreleased）

### 追加 / Added

- プロジェクト単位の初期設定と管理。メインAI、最適化モード、委託先の有効状態を保存できます。 / Project-scoped setup and settings for the main AI, routing mode, and delegate availability.
- 承認付き解析、直接編集、SQLite計測と品質評価。 / Approved analysis and direct editing with SQLite measurements and quality ratings.
- Antigravity、GitHub Copilot、固定無料モデルのOpenCode向け委託アダプター。 / Delegation adapters for Antigravity, GitHub Copilot, and a pinned free OpenCode model.
- 保存済みの状況を確認するCLIとTUI、固定コピーの更新・切り戻し。 / Cached CLI and TUI views, plus pinned runtime updates and rollback.
- pipxでのパッケージ導入、MCP登録の初期設定、配布物を検査するCI。 / pipx installation, optional MCP setup, and CI distribution checks.

### 制約 / Limitations

- 利用枠削減効果は未実証です。OpenCodeは利用上限に達することがあり、Routerの推薦対象外です。 / Quota savings are unproven. OpenCode may hit a usage limit and is excluded from Router recommendations.
- 一部のCodex RemoteでMCPが未認識となる事例があります。Codex以外のメインAIによる実運用は未検証です。 / Some Codex Remote sessions did not expose MCP tools. Live end-to-end use with non-Codex main AIs is unverified.

## 0.0.1（開発時の基準版 / Development baseline）

- Codexの利用枠照会、Antigravity試験、MCP、SQLite計測とRouterの基礎。 / Initial Codex quota reading, Antigravity experiments, MCP, SQLite measurements, and advisory routing.
