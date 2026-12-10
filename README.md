# Agent Compass v0.1.0 Alpha

Pythonパッケージ版は `0.1.0a0`（v0.1.0 Alpha）、ライセンスは [MIT](LICENSE) です。

[English README](README.en.md) · [日本語仕様](SPEC.md) · [変更履歴](CHANGELOG.md) · [セキュリティ](SECURITY.md)

Agent Compassは、メインAIの作業を続けながら、必要なときに別のAIへ委託できるローカルツールです。利用枠を確認し、処理先の候補を示し、承認した委託の実行時間や品質評価をSQLiteに残せます。委託による利用枠の削減効果は未実証です。Routerは実行先を自動で決めたり、委託を起動したりしません。

| Provider | 利用枠観測 | 解析・直接編集の委託 |
| --- | --- | --- |
| Codex | 対応。既定のメインAI | 委託先アダプターなし |
| Antigravity | 公式CLIが返す観測を利用 | 対応 |
| GitHub Copilot | 取得できる月間AICとアカウント情報を利用 | 対応 |
| OpenCode | 無料枠の残量・リセット時刻は未取得 | 固定の期間限定無料モデルのみ。Routerの推薦対象外 |

## 特徴

- 複数のAIの利用枠を記録し、直近の観測をまとめて確認できます。
- 作業の独立性、確認しやすさ、利用枠をもとにRouterが処理先を推薦します。
- 承認した作業を委託し、Providerから取得できる消費量・費用・実行時間を記録できます。成果物の品質評価も残せます。
- 追加課金防止を支援し、プロジェクトごとにメインAI、最適化モード、委託先を選べます。
- CLI・TUI・MCPに対応し、CLIとTUIは日本語を基本とします。[合成データのTUI例](DEMO_TUI.md)

## インストールと初期設定

Python 3.11以上と `pipx` を用意し、Agent Compassの配布ソースのディレクトリで実行します。wheelを使う場合は `.` の代わりにwheelのパスを指定してください。各Provider CLIは別途インストールし、必要な場合はそのCLIでログインします。

```sh
pipx install .
agent-compass --version
```

コマンドが見つからない場合は `pipx ensurepath` を実行し、端末を開き直してください。次に、設定したいプロジェクトのディレクトリでプレビューを作ります。

```sh
agent-compass setup --main-provider codex --mode savings --delegates antigravity,copilot --mcp
```

差分を確認したら、同じ引数に `--apply --approve SHA256` を追加し、`SHA256` を表示されたハッシュに置き換えます。CLIのみ使う場合は `--mcp` を省略できます。委託先をすべて無効にするには `--delegates none` を指定します。既存のDBを引き継ぐには `--db PATH` を使います。既存の同名MCP登録がある場合、`--mcp` はその登録とDBを維持します。

通常のプレビューはPATH上のCLIを検出するだけです。認証の確認が必要な場合は `agent-compass setup --check-auth` を実行してください。利用枠照会で確認できた範囲を表示します。OpenCodeの認証はこの手順では確認しません。

## 基本操作

以下の `PATH` は `setup` が表示した計測DBのパスに置き換えてください。`route` の `TASK.json` の形式は[仕様](SPEC.md#処理先router)を参照してください。

| 操作 | コマンド |
| --- | --- |
| 保存済みの利用枠・設定・直近の委託を確認 | `agent-compass status --cached --db PATH` |
| 利用枠を明示的に更新 | `agent-compass quota --provider codex --db PATH` |
| 処理先の候補を確認 | `agent-compass route TASK.json --db PATH` |
| 委託履歴と品質を確認 | `agent-compass history --db PATH` |
| 設定値と設定元を確認 | `agent-compass config show` |
| 対話端末で解析を承認 | `agent-compass analyze review --db PATH < request.json` |

引数なしの `quota` は従来どおりCodexとAntigravityを照会します。CopilotとOpenCodeは `--provider` で個別に指定します。機械可読の概要には `status --json` と `config show --json` を使います。`route` と `deploy` はJSONを返します。解析用JSONの `provider`、`instruction`、`materials` は[解析委託の仕様](SPEC.md#承認済み資料の解析委託)を参照してください。対話端末がない場合は `analyze preview` で全文を確認し、利用者の承認後に同じ入力で `analyze run --db PATH --approve SHA256` を使います。

### MCP

`setup --mcp` はプロジェクト専用の `.codex/config.toml` に `quota`・`metrics`・`route` の登録を追加できます。Codexの新規セッションで `/mcp` を確認します。解析や直接編集は明示的に公開し、クライアントで呼び出しごとの承認を設定してください。[解析](SPEC.md#承認済み資料の解析委託) · [直接編集](SPEC.md#codexからの直接編集)

### TUI

`agent-compass tui --db PATH` でホーム・利用枠・履歴・設定を開きます。`1`〜`4` で画面を切り替え、`q` で終了します。起動はキャッシュのみです。利用枠画面で対象を選び、`r` を押した場合だけ照会します。設定画面では上下キーで項目を選び、Enterで次の値を保存します。SSHでは対話端末とUTF-8が必要です。バーが崩れる場合は `--ascii-bars` を指定できます。

## 更新・切り戻し・アンインストール

パッケージ版は更新先の配布ソースで `pipx install --force .` を実行します。Gitの固定コピー方式では `deploy status` で現在版を確認し、`deploy install` または `deploy rollback` に対象コミットを指定します。既定ではプレビューし、確認後に `--apply` を追加します。必要ならAgent Compassのソースを `--repo PATH` で指定します。既存版の内容をGitと照合できない場合は適用を拒否します。

`pipx uninstall agent-compass` はパッケージを削除します。計測DB、利用者設定、ProviderのCLIや認証は保持されます。MCP登録は残るため、今後使わない場合は該当プロジェクトの `.codex/config.toml` から追加した `mcp_servers.agent_compass` の登録とその配下の設定だけを削除し、次回のセッションで `/mcp` を確認してください。他のサーバーや共有設定はそのまま使えます。

## Alphaの既知の制約

- OpenCodeの固定モデルは `opencode/deepseek-v4.1-flash-free` です。無料提供は期間限定で、初回の解析試行は利用上限に達しました。残量・リセット時刻は未取得です。Agent Compassは別モデルへ切り替えたり再実行したりしません。Provider CLI内部の再試行はProviderの動作に従います。
- 通常のCodex CLIでMCP接続を確認しましたが、一部のCodex Remoteセッションでツールが認識されない事例があります。原因は未確定で、CLIを代替として使えます。
- Provider標準の権限制御はOSによる隔離境界ではありません。厳格な隔離を要する資料や認証情報は委託対象に含めないでください。
- Codex以外のメインAIは設定とRouterで選択できます。実環境のエンドツーエンド運用は未検証で、非Codexのメイン側トークン取得や、メインAI自体の課金制御には未対応です。
- Providerにより取得できる計測値が異なります。未取得値は推定せず、観測した利用枠の差を個別作業の消費や節約の証拠とみなしません。

開発テストは `python3 -B -m unittest discover -s tests -v` で実行できます。過去の実験は[設計記録](DESIGN.md)と[仕様書](SPEC.md)を参照してください。
