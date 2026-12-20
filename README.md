# Supreme Japan リストック通知モニター（PC不要・GitHub Actions対応）

Python 3.9 以上の標準ライブラリのみで動作する、追加インストール不要のリストック監視ツールです。
PCをつけっぱなしにせず、**GitHub Actions + スマホのDiscordアプリ** で自動通知を受け取れます。

## ファイル構成
- `monitor.py` : 監視・差分検知・通知送信スクリプト
- `config.json` : 監視対象・ルール設定ファイル（ダッシュボードから出力したものと差し替え可能）
- `.github/workflows/monitor.yml` : GitHub Actions 定期実行ワークフロー

## PCなし（GitHub Actions × スマホDiscord）のセットアップ

1. **DiscordでWebhook URLを取得**
   - 自分のDiscordサーバーで「チャンネル設定 → 連携サービス → ウェブフック → 新しいウェブフック」からURLをコピーします。
   - スマホにDiscordアプリを入れ、そのチャンネルの通知をONにしておきます。

2. **GitHubでPrivateリポジトリを作成し、この一式をアップロード**
   - `supreme-restock-monitor` などの名前で **Private** リポジトリを作成します。
   - `monitor.py`、`config.json`、`.github/workflows/monitor.yml` の階層をそのままアップロードします。

3. **SecretsにWebhook URLを登録（安全のためコードに直接書かない）**
   - リポジトリの「Settings → Secrets and variables → Actions → New repository secret」を開きます。
   - Name に `DISCORD_WEBHOOK_URL`、Secret に手順1でコピーしたURLを貼り付けて保存します。
   - Slackを使う場合は `SLACK_WEBHOOK_URL` も同様に登録できます。

4. **テスト通知を実行**
   - GitHubの「Actions」タブ → `Supreme Restock Monitor` → `Run workflow` を開き、`demo` を `true` にして実行します。
   - スマホのDiscordにデモ通知が届けば完了です。あとは5分おきに自動でチェックが走ります。

## ローカル実行する場合（任意）
```bash
python3 monitor.py --demo
python3 monitor.py --config config.json
```

## 注意事項
- GitHub Actions のスケジュール実行は仕様上 **数分〜15分程度の遅延** が出る場合があります（即売り切れ系を秒単位で追う用途には向きません）。
- `config.json` を更新した際は、Webダッシュボードでルールを作って差し替えると簡単です（Webhook URLはGitHub Secrets側を優先します）。
- ストア側のAPI仕様変更やアクセス制御により、`products.json` が取得できない場合があります。