# Live Journal

ライブを見た記録を残し、後から演者・会場・日付などを手掛かりに振り返れる、
個人利用向けの軽量な Web アプリです。Python と SQLite で動作し、単一ユーザーでの
セルフホストを想定しています。

## 主な機能

### ライブ記録の管理

- ライブ記録の作成、編集、削除
- 開催日、イベント名、会場、演者、メモの保存
- 1 件の記録に複数の演者を登録
- 購入物を名前、URL、メモ付きで複数登録
- ブログ、写真アルバムなどの関連リンクを、任意のラベル付きで複数登録
- 事前登録したブログ RSS/Atom と Flickr アルバムから、イベント名・会場名・開催日に合う関連リンク候補を表示
- 同名の演者や会場を既存データとして再利用

新規登録と編集では演者名・会場名の入力候補を表示します。空欄または全選択した演者名欄に改行区切りで
貼り付けると、複数の演者を一度に追加できます。演者・購入物・関連リンクの各行は
Alt + ↑ / ↓ で移動でき、右端の「×」で取り除けます。変更は保存時に反映されます。

Flickr の同期後、関連リンク候補の「Flickr の概要から演者を取り込む」を開き、
演者名を 1 行に 1 組ずつ残して追加できます。演者名と回数がすべて空の場合に使えます。

詳細画面の「複製して新規作成」はイベント名・会場・演者だけを引き継ぎます。
連続入力には新規登録画面の「保存後に続けて新規登録」を使えます。

### 演者ごとの観覧回数

演者を見た回数を、ライブの開催日順に自動計算して「1 回目」「2 回目」のように
表示します。過去の記録を途中から入力する場合などは、各記録で回数を手動指定でき、
その値を基準に以後の回数が続きます。

演者名をクリックすると、その演者を見たライブを古い順に一覧でき、それぞれが
何回目だったかも確認できます。

演者ページには、自分の Last.fm の scrobble 履歴と Flickr のアーティスト名タグへの
リンクも表示できます。`リンク元` の `アーティストページの外部リンク` で Last.fm の
ユーザー名と Flickr のアカウント名（または NSID）を保存してください。
Flickr が空欄の場合は、有効な Flickr リンク元のアカウントを利用します。
Last.fm が未設定の場合は、そのリンクを表示しません。API key は不要です。
Flickr のタグには演者名をそのまま使用します（前後の空白は除きます）。

「同じライブで見た演者」では、個人とその参加バンドなど、`app.py` の `ARTIST_LINEUPS` に同じ組として記載した名義を互いの候補から除きます。登録名の完全一致で判定します。別の編成を追加する場合は、互いに除外したい名義を1組にまとめてください。観覧回数や会場別の集計は名義ごとに残ります。

### 一覧、検索、振り返り

- 月ごとに開催日の新しい順で表示。月別件数は検索条件に合う全ページの合計
- コンパクト表示ではメモと演者を省略
- 「詳細検索」で演者・会場・期間を指定。キーワードの % と _ は文字として検索
- 一覧からランダムに 1 件、詳細から開催日順に前後のライブへ移動
- 過去の同じ月日に記録がある場合、一覧の先頭ページに「過去の今日」を表示（サーバーの現地日付基準）
- 演者・会場の履歴には、同じライブや会場で見た演者を記録件数の多い順に最大 5 組表示
- キーワードによる検索
  - イベント名
  - メモ
  - 会場名
  - 演者名
  - 購入物名
  - 関連リンクのラベル、タイトル、URL
- 演者、会場、開催日の範囲による絞り込み
- 1 ページ 50 件のページ分割
- 会場ごとの開催記録一覧
- ライブ詳細で、演者、購入物、関連リンク、メモをまとめて表示

### Stats（統計・振り返り）

ナビゲーションの `Stats`（`/stats`）から、全期間・年別・任意の日付範囲で集計できます。

- ライブ数、見たアーティスト数、訪れた会場数、ライブに行った日数
- 年別・月別のライブ数の推移（棒グラフから期間を絞り込み）
- よく見たアーティスト・よく行った会場の上位10件
- 上位8組の月別・年別観覧回数を比べるヒートマップ
- 月・曜日ごとのライブ数
- 初めて見た演者と以前にも見た演者の割合
- 2回以上見た演者数、ライブがいちばん多かった月
- 各年のライブ数・演者数・よく見た演者上位3組

ランキングやヒートマップから、該当する演者・会場・期間のライブ記録を開けます。
長い期間の推移・ヒートマップは年単位、24か月以内の期間は月単位で表示します。
棒グラフは数値表でも確認でき、外部のグラフライブラリや JavaScript は不要です。
公開・非公開の設定は記録一覧と共通です。

集計対象は保存された記録です。同日の複数記録もそれぞれ数え、手動指定した演者の
通算回数は集計に加算しません。「初めて見た演者」は、全記録での最初の観覧日が
選択期間内にある演者です。

### 公開範囲と認証

更新操作は管理者としてログインした場合だけ行えます。表示範囲は起動時の
`LIVE_JOURNAL_MODE` で切り替えます。

- `private`: 閲覧にもログインが必要
- `public`: 誰でも閲覧でき、作成・編集・削除にはログインが必要

複数ユーザーの管理や、記録ごとの公開・非公開の切り替えには対応していません。

### リンク共有（OGP）

`public` モードでは、記録一覧・検索結果・ライブ詳細・演者・会場・Stats に、
ページごとのタイトル・説明・正規 URL を設定します。X 用の `summary` メタデータも
出力します。共有画像は使用せず、`og:image`・`twitter:image` は出力しません。

本番では `LIVE_JOURNAL_PUBLIC_URL=https://live.example.com` のように、公開先の
オリジン（スキームとホスト、必要ならポート。パスは含めない）を指定してください。
未設定の場合はリクエストのホストと HTTP/HTTPS から URL を組み立てます。
HTTPS 終端をリバースプロキシで行う場合は、公開 URL を明示するか、プロキシから
`X-Forwarded-Proto: https` を渡してください。

検索条件・ページ番号・Stats の期間は正規 URL に保持し、それ以外のクエリは除外します。
ログイン・管理画面・エラーページ、および `private` モードでは OGP を出力せず、
検索エンジン向けに `noindex, nofollow` を設定します。

## 基本的な使い方

1. 管理者としてログインする
2. `リンク元` で Flickr API key を保存し、ブログの RSS/Atom URL や Flickr アカウントを登録する
3. `記録を追加` で開催日、イベント名、会場、演者などを入力し、関連リンクの「同期して候補を読み込む」で有効なリンク元をまとめて更新し、候補を選ぶ。編集時も同じ操作ができます。「候補を読み込む」は取得済みの候補だけを検索します
4. 保存後、一覧から記録を検索するか、演者名・会場名をクリックして履歴を振り返る

## 起動

```bash
python3 -m venv .venv
source .venv/bin/activate
export LIVE_JOURNAL_PASSWORD='<password>'
python app.py
```

起動後、`http://127.0.0.1:8000` を開きます。

更新操作には管理者パスワードが必要です。起動前に `LIVE_JOURNAL_PASSWORD` を設定してください。

本番では以下のように設定してください。

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export LIVE_JOURNAL_PASSWORD='<strong random password>'
gunicorn wsgi:application --bind 127.0.0.1:8000 --workers 2
```

`LIVE_JOURNAL_SESSION_SECRET` を省略した場合は、初回起動時にランダム値を自動生成して `data/session_secret` に保存します。明示的に管理したい場合だけ環境変数で上書きしてください。

開発時は標準ライブラリだけで `python app.py` を使えます。本番では `gunicorn` を使う想定です。

統計の集計・期間指定・閲覧権限・OGP のテストは `python3 -m unittest discover -s tests -v` で実行できます。

主な環境変数:

- `LIVE_JOURNAL_DB`: SQLite ファイルのパス
- `LIVE_JOURNAL_HOST`: バインド先ホスト
- `LIVE_JOURNAL_PORT`: ポート
- `LIVE_JOURNAL_TITLE`: 画面に表示するサイト名
- `LIVE_JOURNAL_PUBLIC_URL`: OGP・正規 URL に使う公開先のオリジン（例: `https://live.example.com`）
- `LIVE_JOURNAL_MODE`: `private` または `public`
- `LIVE_JOURNAL_USER`: 管理者ユーザー名
- `LIVE_JOURNAL_PASSWORD`: 管理者パスワード
- `LIVE_JOURNAL_SESSION_SECRET`: セッション署名キー
- `LIVE_JOURNAL_SESSION_SECRET_FILE`: 自動生成したセッション署名キーの保存先
Flickr API key は [Flickr App Garden](https://www.flickr.com/services/apps/) でアプリを作成して取得します。
取得後は `リンク元` の `Flickr API key` 欄に保存してください。API key は SQLite データベースに保存されるため、
データベースのバックアップやファイル権限を適切に管理してください。

## デプロイ

最小構成は以下です。

```bash
git clone <repo> /opt/live_journal
cd /opt/live_journal
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export LIVE_JOURNAL_PASSWORD='<strong random password>'
.venv/bin/gunicorn wsgi:application --bind 127.0.0.1:8000 --workers 2
```

リバースプロキシは nginx か Caddy を前段に置く前提です。

systemd を使う場合は [deploy/live-journal.service](deploy/live-journal.service) を `/etc/systemd/system/live-journal.service` に置いて、環境変数や `WorkingDirectory` を実際のパスに合わせて修正してください。
`LIVE_JOURNAL_PASSWORD` などの秘密情報は `/etc/live-journal.env` に置く想定です。

```bash
sudo install -m 600 /dev/null /etc/live-journal.env
sudoedit /etc/live-journal.env
```

`/etc/live-journal.env` の例:

```sh
LIVE_JOURNAL_PASSWORD=<strong random password>
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now live-journal
```
