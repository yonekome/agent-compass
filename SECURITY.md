# セキュリティ / Security

対象 / Scope: v0.1.0 Alpha (Python `0.1.0a0`) · [MIT](LICENSE).

## 問題を報告する / Reporting an issue

公開Issueには認証情報、計測DB、実ログ、委託資料を貼らないでください。GitHubで非公開の脆弱性報告が有効なら、リポジトリの **Security → Report a vulnerability** を使ってください。利用できない場合は、公開Issueでは詳細を送らず、メンテナーに非公開の連絡手段を確認してください。報告にはバージョンまたはコミット、影響範囲、秘密情報を除いた再現条件を含めてください。

Do not post credentials, databases, real logs, or delegation materials in public issues. If private vulnerability reporting is enabled, use **Security → Report a vulnerability**. Otherwise, ask the maintainers for a private channel without disclosing the details publicly. Include the version or commit, impact, and sanitized reproduction conditions.

## Alphaでの実行境界 / Alpha execution boundaries

- 解析・直接編集は利用者の承認が必要です。MCPではクライアント側の都度承認を設定してください。承認ハッシュは入力とプレビューの照合用です。
- Provider標準の権限制御はOS隔離を保証しません。Provider CLIや拡張にホストのアクセス権が残る場合があります。機密資料や厳格な隔離を要する資料は委託対象外です。
- 解析の資料と指示は承認したProviderに渡され、そのサービスのデータ保持条件が適用されます。共有前には設定と対象資料を確認してください。SQLite計測DBはローカルに保持し、公開リポジトリへ追加しないでください。
- 追加の従量課金は既定で禁止し、委託先ごとの条件を確認します。MCPの初期設定で解析や直接編集は公開されません。

- Analysis and direct edits require user approval. Configure per-call approval in the MCP client. An approval hash binds the inputs to the preview.
- Provider controls do not guarantee OS isolation. The CLI or extensions may retain host access. Exclude secrets and materials requiring strict isolation.
- Approved instructions and materials are sent to the selected provider and subject to its retention terms. Keep local SQLite measurements out of public repositories.
- Additional usage-based billing is disallowed by default. Setup does not expose analysis or direct editing tools.

Alphaには長期サポートや修正期限の保証はありません。 / The Alpha has no long-term support commitment or guaranteed fix timeline.
