# 常駐AI主導コーディング

複数のAIによる実装・検査・レビューを、ローカルの作業台帳で管理する開発支援ツールです。進行役が受入条件と担当を決め、実装担当が成果物を提出し、別の確認担当が結果とログを見て判定を登録します。

ランタイム v0.6.0 では、常駐する dispatcher がキューを監視し、登録済みの検査を専用 runner へ配送します。検査が終了コード 0 を返した段階では二次確認待ちとなり、確認担当の合格後に確認済みとして集計されます。対象の版が変わると以前の判定は失効し、再確認へ戻ります。また、ユーザー判断が必要な問いが出た際に開発全体を止めず影響箇所だけ保留して溜めて聞く**ユーザー質問キュー**（`question_open` / `question_answer` と `questions.md` 自動生成）、差分スコープ改訂による無関係な確認済み項目の維持、プリンシパルの追記専用失効（`principal_revoke`）、キャッシュ容量最適化、グレースフル終了を備えています。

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
- [作業台帳と役割別 CLI の使い方](runtime/README.md)
- [検証記録](runtime/VERIFICATION.md)、[実装状況](IMPLEMENTATION_STATUS.md)、[バージョン別 修正・改善レポート](IMPROVEMENT_REPORT.md)
- [開発の共通ルール](SHARED_CONTEXT.md)と[コーディングルール](CODING_RULES.md)
- [チェックリスト・二次確認の仕様](CHECKLIST_VERIFICATION_SPEC.md)、[ユーザー質問リストテンプレート](templates/USER_QUESTIONS.template.md)、[作業テンプレート](templates/)
