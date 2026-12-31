# 仮想比較の進捗

開始 85ce14b。利用者設定・scripts・運転DBは維持する。全体停止の原因は jobs.news とキュー件数の一括判定。2462「ライク」は「クラウドストライク」に部分一致。駅伝や生活アンケートは名称優先で候補入りした。運用DBは読み取りのみ。

実装済み。個社・業界・全体の停止、公式資料の一括照合補助、独立口座、簡易表示、隔離テスト。A/C往復と既存LightGBMのB/D各10銘柄の推論を確認。残作業は公式情報の人手照合、実際の市場時間中の4口座比較、未解決マクロ記事の確認。

## 操作

全テスト222件成功（94.816秒）。既存口座から作成した未承認の一覧はdata/review_20270104_lab.jsonに保存。2026-12-30と2027-01-04各10件。登録・公式RSS通信は行っていません。

プロジェクト直下、venv有効化済みのPowerShellを想定。statusは入力を参照するだけです。既存Botの同時起動は不要です。

~~~powershell
python paper_lab.py status
python paper_lab.py status --mode C
python paper_lab.py status --mode C --policy strict --detail
python -B -m unittest discover -s tests -p 'test_paper*.py' -v
python action_batch.py --output review.json
~~~

通常口座は既存の一律停止を維持。statusの通常表示は厳格な事前点検で、現在の未投入記事・検索別鮮度も点検するため旧Botより保守的な場合があります。API認証は直近の取得成功から推定し、認証リクエストを送りません。価格数は現在60秒以内で有効な数、RSSは鮮度内の検索数です。事前条件通過数は発注数ではありません。100株分の概算リスクを確認しますが、実際には各判定時の戦略、同日重複、他の約定、価格、口座整合性によって変わります。--detail は停止理由、対象、時刻、解除条件、検索履歴を含みます。情報未取得なら日時はnull、AI影響再判定の時刻は点検時刻です。

比較口座は既存収集Botが保存したデータを読みます。市場時間内に別のPowerShellで以下のどちらかを実行。watchは15秒ごとに順番に各口座を処理します。Ctrl+Cで終了。既存Botの重複起動は避けてください。比較処理単体では価格収集、API接続、課金、実注文を一切行いません。

~~~powershell
python paper_lab.py step
python paper_lab.py watch
~~~

--mode A はMA、BはLightGBM、CはMAと保存済みニュースAI、DはLightGBMと保存済みニュースAIです。無指定で4口座。A/Bはニュース非依存、C/Dはconfig/paper_lab.jsonのscopedを使用。--policy strict で一律停止と比較。data/paper_lab配下のA_chart、B_chart、C_scoped、D_scoped、C_strict、D_strictの各sqlite3に状態・判断・約定・損益を保存します。A/Bは両ポリシー共通です。B/Dは既存のdata/system_chart_model_v1を使用し、未配置なら停止します。設定変更時は台帳の整合性に注意。4口座の入力は処理時点で別々に読み込むため、同一ティックが保証されるのは隔離試験です。

## 購入停止範囲

* 個社検索は当該社と確認済みの関連先。links は検索元の4桁コードごとに、symbol、source、verified_at（タイムゾーンあり）を持つ配列。実際に根拠がある関係だけを設定。初期登録なし。
* 業界検索はクエリのトピックと企業DBの確認済み事業を照合。確認先ゼロ、未知の検索、市場検索は全体停止。台帳が部分的な場合は対象漏れのリスクがあり、確認済み関係の整備が必要です。
* 解析待ち、解析失敗、予算不足、代表記事の解析未確認は該当範囲に適用。重要な市場記事は全体停止。単なるLOW_COMPANY_RELEVANCEは無関係の証明に使いません。市場記事の未解決が続くとC/Dの買いは継続停止します。予算上限到達と直近の予約失敗を識別。使用額は予約込み。日次0.12 USD、月次500円の設定は維持。
* 限定的な駅伝記事と生活調査を除外。業績や事業への影響を示す語があれば除外しません。解析済みの悪材料は維持。代表記事が同じイベントで当該範囲をカバーし、利用可能な場合のみ重複を解除。
* 企業行動未確認の未保有銘柄は対象の購入停止。保有銘柄で未確認なら口座停止。60秒の鮮度、停止ファイル、既存リスク制御を全モードに適用。

## 一括照合

~~~powershell
python action_batch.py --through 2027-01-04 --toyota-rss --output review-0104.json
~~~

--through 省略で翌営業日まで。--toyota-rss は任意。指定時のみ[トヨタ公式フィード](https://global.toyota/jp/rss_feeds/)を1回購読し、分割、配当、訂正等の候補を記録します。[利用条件](https://global.toyota/jp/terms-of-use/)に従い個人の確認に利用してください。その他の企業は公式IR等で確認します。空欄は自動承認されません。

[JPXの権利落等一覧](https://www.jpx.co.jp/listing/others/ex-rights/index.html)は対象期間が限定されています。[利用条件](https://www.jpx.co.jp/term-of-use/index.html)を考慮し自動転載は行いません。[TDnet API](https://www.jpx.co.jp/markets/paid-info-listing/tdnet/02.html)は有料契約のため未接続。[kabuステーション仕様](https://kabucom.github.io/kabusapi/reference/)の銘柄情報からは全対象日の不存在まで確認できません。

1. JSONのreviewer、common_url、common_retrieved_at（例 2026-12-31T12:00:00+09:00、実際の取得日時に置換）を記入。行ごとのsource_urlとretrieved_atが優先。行の追加・削除・対象変更はせず、未確認はapproved=falseのままにします。
2. 資料と訂正を確認し、各行にkindを明記。noneは根拠資料が当該銘柄・対象期間・権利を網羅すると確認した場合のみ。split、reverseは権利落日ex_dayをdayに一致させ、基準日record_day、効力日effective_day、価格倍率factorを入力。1株→2株は0.5。dividend、otherは未対応で停止。複合イベントは要手動対応。訂正確認後にcorrection_checkedとapprovedをtrueにします。
3. 次のコマンドで承認した行だけをJSONに書き出します。出力は上書き不可。過去に登録した証跡と異なる訂正は既存台帳で拒否されます。判明した場合は運転を止め、既存記録を消さず別台帳で再照合してください。

~~~powershell
python action_batch.py --reviewed review-0104.json --output approved-0104.json
~~~

登録はBot停止・バックアップ・承認内容再確認後に限ります。次はDBを書き換える操作です。

~~~powershell
python operations_backup.py --config config/paper.json
python corporate_actions.py --file approved-0104.json --db data/operations/actions.sqlite3
python corporate_review.py status --config config/paper.json
~~~
