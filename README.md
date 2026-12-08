# 常駐AI主導コーディング

複数のAIによる実装・検査・レビューを、ローカルの作業台帳で管理する開発支援ツールです。進行役が受入条件と担当を決め、実装担当が成果物を提出し、別の確認担当が結果とログを見て判定を登録します。

ランタイム v0.8.3 では、常駐する dispatcher がキューを監視して登録済みの検査を専用 runner へ配送するほか、**1〜2枠の限られた AI 環境向けに非 AI（決定論的）進行オーケストレーター（`runtime/orchestrator.py`）** のプロトタイプを備えています。1枠での時分割ローテーション（完全セッション分離）や 2枠でのたすき掛けクロスレビューを自動制御でき、ユーザー判断が必要な問いが出た際は該当チェックだけを保留して**ユーザー質問キュー**（`question_open` / `question_answer` と `questions.md` 自動生成）へ溜め、無関係な作業を止めずに進められます。

**案件の開始**　[7グループのコンテキスト選択表](contexts/README.md) で、最終成果物に合う主担当を選びます。各文書には工程、担当に渡す情報、受入条件、独立確認の方法があります。

[v0.8.3 自動改稿とWSL実機検証](REPORT-v0.8.3.md) ／ [v0.8.2 停止対策とWSL実機検証](REPORT-v0.8.2.md) ／ [v0.8.1の修正・検証レポート](REPORT-v0.8.1.md) ／ [6分野のOllama・GPT実機検証レポート](REPORT-v0.8.0.md) ／ [v0.7.2の修正・検証記録](REPORT-v0.7.2.md)

## WSLでOllamaとGPTの差し戻しを試す

WSLで起動したOllamaに `qwen3:4b` を用意し、WindowsのCodex CLIでログインしてから、リポジトリのルートで実行します。`--gpt-work-dir` にはWindows側からも読み書きできる既存のフォルダーを指定してください。台帳はWSLホームの新規ディレクトリに保存します。

```sh
WINDOWS_USER=$(cmd.exe /c echo %USERNAME% | tr -d '\r')
mkdir -p "/mnt/c/Users/$WINDOWS_USER/relay-gpt-work"
python3 runtime/live_model_demo.py --out "$HOME/relay-live-$(date +%s)" \
  --gpt-model gpt-6.2-sol --gpt-work-dir "/mnt/c/Users/$WINDOWS_USER/relay-gpt-work"
```

試験はWSLからOllamaのモデル一覧を確認し、4回の担当起動を自動で進めます。初回だけ提出直前に在庫合計を12に置き換えます。GPTは各回で台帳の実物を取得し、別セッションで判定します。差し戻し所見は次のOllama担当に渡します。各段階の件数、両提出物のSHA-256、判定理由と照合記録IDは出力先の `report.json` にまとまります。未達の場合は終了コード1です。

アダプターが標準エラーに `RELAY_FAILURE evidence TypeError` のような既定の段階・例外種別を出すと、進行役が対象チェックの履歴に `worker_failure` として記録します。自由記述の標準エラーやプロンプトは診断イベントに保存しません。

## 試してみる

Python 3.10 以上と `json_extract` が使える SQLite が必要です。自動配送のデモは Linux または Windows の WSL で実行します。Python の標準ライブラリだけで動作し、デモにモデル API キーは不要です。

```bash
mkdir -p .local
out=$(mktemp -d .local/dispatch-demo.XXXXXX)
python3 runtime/execution_demo.py --dispatch --out "$out"
printf '%s\n' "$out"
```

架空の JSON を使い、検査失敗、修正後の検査成功、確認担当による判定、契約版変更による失効を再現します。結果は出力先の `demo-results.json`、各段階の `progress.md`、検査ログで確認できます。

常駐処理が自動で配送する対象は、台帳に登録した検査です。Codex CLI、Claude CLI、ローカル LLM などに実装や確認を頼む場合は、進行役や外部の連携処理が担当を呼び出し、成果物や判定を台帳へ渡します。

## 詳細

- [登録検査と常駐 dispatcher の起動手順](runtime/RUNNER_README.md)
- [1〜2枠向け 非AI進行オーケストレーターの設計契約](runtime/ORCHESTRATOR_CONTRACT.md)
- [作業台帳と役割別 CLI の使い方](runtime/README.md)
- [検証記録](runtime/VERIFICATION.md)、[実装状況](IMPLEMENTATION_STATUS.md)、[バージョン別 修正・改善レポート](IMPROVEMENT_REPORT.md)
- [開発の共通ルール](SHARED_CONTEXT.md)と[コーディングルール](CODING_RULES.md)
- [チェックリスト・二次確認の仕様](CHECKLIST_VERIFICATION_SPEC.md)、[ユーザー質問リストテンプレート](templates/USER_QUESTIONS.template.md)、[作業テンプレート](templates/)
