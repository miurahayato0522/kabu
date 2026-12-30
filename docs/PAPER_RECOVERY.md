# 仮想口座の年末点検

開始点 56bc890、codex/e2e-paper-pipeline。前回の認証・収集修正も保持。設定3ファイルと scripts は利用者管理。

調査済み。日足の actions=True 応答は分割の復元にだけ使われ、観測台帳への保存は手動CLIのみ。12/30最終RSSは11/15、8306・7201・2914・9432が429。12/29 STEPと12/30 ERRORが併存。preflightは履歴を参照していなかった。

実装済み。日足取得時の観測保存、RSS単一ワーカーと永続スケジュール、判断履歴を追加。隔離試験で既存MAとニュースから100株売買、再起動、損益+889.45を確認。429から再起動後の復旧も隔離検証。実運転DBは読取限定。

## PowerShell

全件検証は `python -X utf8 -B -m unittest discover -s tests -q` で210件成功（135.707秒）。残作業は停止中のバックアップと観測更新、公式根拠の確認、実市場での収集間隔・鮮度と連続運転の確認、全社停止範囲の見直し判断です。

プロジェクト直下で仮想環境を有効にして実行。最初のコマンドは一時DBで外部応答と時計のみを模擬し、実際の注文判断・保存処理を通します。

~~~powershell
python -B -m unittest discover -s tests -p test_paper_roundtrip.py -v
python kabu_system.py e2e-preflight --config config/paper.json
python kabu_system.py run-status --config config/paper.json
python corporate_review.py status --config config/paper.json
~~~

運転を停止済みのときに反映する場合のみ、以下を順に実行。Yahooに通信し、日足と参考観測を更新します。最後のコマンドはDRY_RUNがtrueであることを確認してから実行します。

~~~powershell
python operations_backup.py --config config/paper.json
python kabu_system.py daily-refresh --config config/paper.json
python corporate_review.py status --config config/paper.json
python kabu_system.py run --config config/paper.json
~~~

## 企業行動

従来手動で作った data/action_review/observations.sqlite3 は履歴用。今後は既存の自動照合先 data/operations/actions.observations.sqlite3 を使用。旧DBを引数で指定すると旧記録が表示されます。Yahooは参考情報で、表示範囲は観測の両端です。中間の欠落や将来の無イベントは保証しません。公式根拠は手動確認台帳のみで、URLの内容を機械検証していません。

12/29口座から1/4へ進めるには12/30と1/4の各営業日分が必要です。確認は銘柄・適用営業日ごとに失効。公式IR・適時開示・権利落資料で訂正、適用日、対象範囲を確認し、既存 corporate_actions.py の配列で複数日分を一括登録可能です。根拠のないnoneは禁止。分割・併合は確認済み価格倍率で株数を換算し、端株、配当、未対応の権利、矛盾は停止対象です。保有中は口座全体、未保有は対象の新規買いを止めます。詳細は [企業行動手順](RUNTIME_STABILITY.md)。

## 収集と停止範囲

通常runは同時1検索、完了後10秒以上空けます。失敗は120/240/480秒後に最大3回再試行し、消化後は最低1時間休止。429とRetry-Afterは全検索で待ち、指定秒・日時が長ければそちらを優先。成功した検索は通常間隔経過まで再取得しません。runtime_meta.rss_scheduleに保存。run --once は最大1検索で終了し、単独収集CLIとはスケジュールを共有しないので併用しません。別ワーカーはRSSのみ。YahooやAIの処理時間は残ります。

12/30最終ログ基準でpending 4、7日内の低関連除外142、同一イベント除外2。重要語キューの除外も期限超過以外は7日間新規買いを全社停止します。全検索のうち1件の失敗でも同様です。監視外企業単独は通常キューに入りませんが、テーマ検索は全社に展開されます。予算枯渇やDRY_RUNで未完了が残り、毎日新たな除外が出ると停止が継続します。改善案は個社検索の失敗を当該銘柄に限定し、市場全体と関連不明の障害は全体停止、確認済み重複は代表記事の状態を継承する方式です。取りこぼしの検証が必要なため未適用です。

実注文は別途、発注・訂正・取消、残高・建玉照合、受付不明時の照会、注文IDによる重複防止、部分約定・失効の追跡、取引所制限、実口座向け停止・監査・照合復旧が必要です。
