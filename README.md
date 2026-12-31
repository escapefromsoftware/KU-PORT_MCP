# KUPORT-MCP

工学院大学の学生ポータル **Ku-Port** を、Claude・ChatGPT（Codex）・Antigravity などの MCP クライアントから使えるようにする非公式の MCP サーバーです。
Ku-Port には API がないため、Playwright で Microsoft Edge・Google Chrome・Chromium のどれかを操作して画面を読み取ります。

> **非公式ツールです。** 大学・ポータル提供元とは無関係です。利用は自己責任で、大学の情報システム利用規程に従ってください。
> ログイン情報・成績などはすべて自分の PC の中だけで扱い、外部に公開しない設計にしています（後述）。

## できること（ツール）

| ツール | 内容 |
|---|---|
| `get_today` | トップ画面の今日の授業・終日のお知らせ・重要な掲示 |
| `get_timetable(day?, year?, term?)` | 時間割（曜日で絞り込み可。年度・学期を指定すれば過去の学期も） |
| `get_grades(in_progress_only?)` | 成績・GPA・単位修得状況 |
| `get_attendance(term?, course?)` | 出欠状況（授業ごとの出席率と各回の出欠） |
| `list_bulletins(tab?, show_all?, group?, keyword?, unread_only?, offset?, limit?)` | 掲示一覧（グループ/全表示/授業/時間割変更/未読 など）。`keyword` で検索、`show_all` で全件 |
| `read_bulletin(title, tab?, nth?, group?, keyword?)` | 掲示の本文と添付ファイル名（古い掲示は自動で全件表示して探す。開くと既読になる） |
| `download_bulletin_attachments(title, …)` | 掲示の添付ファイルを `downloads/` に保存 |
| `get_class_changes` | 休講・補講・教室変更の掲示 |
| `get_syllabus(course_code, name?, year?)` | シラバス（今学期の時間割になければ検索。その場合は授業名 `name` も渡す）。`year` を指定すると、時間割がその年度のものでなければ、その年度で検索する |
| `search_syllabus(name?, teacher?, keyword?, year?, term?)` | シラバス検索（履修していない授業も） |
| `get_vacant_rooms(date?, campus?, building?, floor?, from_time?, to_time?, min_minutes?, include_bookings?)` | 空き教室（教室利用状況）。指定した時間帯に `min_minutes` 分以上連続して空いている教室と、その空き時間帯。`campus`・`building`・`floor` で絞る（絞らないと件数が多い）。休講になった授業の教室は「授業あり」のままになる |

### 授業アンケート・申請・学籍

| ツール | 内容 |
|---|---|
| `get_course_evaluations()` | 授業アンケート（成績メニューの授業評価）。回答期間中のもの（回答しないとその学期の成績が見られない）と、結果が公開されているアンケートの授業ごとの回答者数 |
| `get_course_evaluation_result(course_code, survey?)` | 授業アンケートの集計結果（設問ごとの回答の人数・回答率・教員コメント） |
| `get_course_evaluation_form(course_code, survey?)` | 回答期間中の授業アンケートの設問・選択肢・必須かどうか・回答期限（開くだけで、回答はしない） |
| `submit_course_evaluation(course_code, answers, survey?, confirm_token?)` | 授業アンケートに回答する（1授業ずつ、2段階確認）。`answers` は設問番号 → 選択肢の文字か文章。答えは自分で決めたものを伝えてください（AI に作らせない） |
| `list_questionnaires()` | 「アンケート回答」にある回答待ちのアンケート |
| `list_web_applications()` | Web申請で出した申請の状況 |
| `get_student_profile(include_private?)` | 学籍情報（所属・学年・入学年度・習熟度調査・対面扱いの修得単位数）。住所・電話・保証人・口座・入試情報などは `include_private=True` のときだけ |
| `get_health_checkup()` | 健康診断の結果と再検査の案内 |
| `list_student_handbooks(year?)` | 学生便覧・学修便覧（大学の公開サイトの PDF）の一覧 |
| `read_student_handbook(document, year?, keyword?, page?)` | 便覧の PDF を検索・読む（卒業・進級条件、履修登録、GPA、カリキュラム表など）。PDF と抜き出した文字は `downloads/handbook/` に保存して使い回し、1週間たったら大学のサイトで差し替えられていないか確かめる（授業日程表も同じ） |
| `get_daily_brief(date?, include_buses?)` | 1日のまとめ（その曜日の授業・時間割変更・バスと学習支援の予約・図書館の開館・ICT の停止予定）。授業が八王子と新宿にまたがる日は移動の向きとバスの便も付ける |

### Ku-LMS（課題・お知らせ・資料・レポート提出・テスト）

| ツール | 内容 |
|---|---|
| `list_lms_assignments(days?, include_no_deadline?, include_learning_support?)` | Ku-LMS の課題一覧から、済んでいないレポート・テスト・アンケートを期限の近い順に（残り時間つき）。`days` で何日以内に期限が来るものだけにする。学習支援センターの自習用テストと期限のないものは既定で除く |
| `list_lms_notices(limit?, unread_only?)` | Ku-LMS のお知らせ一覧（担当教員からの連絡・レポート提出期限通知など。本文なし） |
| `read_lms_notice(notice_id)` | お知らせの本文（開くと既読になる） |
| `list_lms_courses()` | 講義一覧（今年度、曜日・時限・期・担当、`course_id`） |
| `list_lms_materials(course)` | 講義の「授業・教材」。授業（回）ごとの説明文とその中の URL、教材（資料・レポートなど）の一覧と状況。`course` は講義名か `course_id` |
| `get_lms_material(material_id, course?, download?)` | 教材を開く。資料は、Ku-LMS に置かれたファイルと、Google ドライブ・ドキュメントのリンク先（フォルダなら中のファイル）を大学の Google アカウントで取り出して `<保存先>/<講義名>/<番号 授業回>/` に保存する（ファイルが複数ある資料はさらに資料名のフォルダ）。レポートは提出期間・状況・課題文・回答方法（回答欄 / ファイル）を返す。テスト（`start_lms_quiz` を使う）・アンケートは開かない |
| `save_lms_link(url, course?, lesson?)` | 授業の説明文や課題文にある Google ドライブ・ドキュメントのリンク先を `<保存先>/<講義名>/<番号 授業回>/` に保存する |
| `save_day_materials(date?)` | その日の授業（講義の画面の「授業実施日」がその日の回）の資料をまとめて保存する。ログインが必要になるか保存先に書き込めないときは、そこでやめて残りを返す |
| `search_materials(query, course?, limit?)` | 保存済みの教材（PDF・Word・PowerPoint・Excel・テキスト）の本文を検索する。文字化けや画像だけで検索できないファイルも知らせる |
| `read_saved_material(file, first_page?, last_page?)` | 保存済みの教材の本文をページ（スライド・シート）ごとに読む |
| `submit_lms_report(material_id, course?, file_paths?, answer?, comment?, confirm_token?)` | レポートを提出する（2段階）。ファイル（5個・1つ20MB・合計100MBまで）か回答欄の文章を送る。確認の後で Ku-LMS に出ている内容が変わっていたら、送らずに中止する。提出後は画面を開き直し、送った内容が「提出済」で出ているかを `submitted`（`true` / `false` / 判断できなければ `null`）で返す |
| `start_lms_quiz(material_id, course?, confirm_token?)` | テスト（小テスト・課題）を始めて、問題と選択肢を読む（2段階）。始める前に、問題数・制限時間・再受験の可否・期限を返す。すでに実施中のテストは、確認なしで続きから読む |
| `answer_lms_quiz(material_id, answers, course?)` | 実施中のテストに答えを保存する（提出はしない）。`answers` は `question_id` → 選択肢の文字。保存した後に読み直して、入ったことを確かめる。提出するまでは変えられる |
| `submit_lms_quiz(material_id, course?, confirm_token?)` | 実施中のテストを提出する（2段階）。保存済みの答えと未解答の問題を先に返す。確認後に受験条件・問題文・選択肢・解答が変わると中止する。提出後は状況を取り直して `submitted`（`true` / `false` / 判断できなければ `null`）を返す |

テストの答えは自分で決めて伝えてください。AI には本人が伝えた答えだけを保存するよう指示しています。サーバーは答えを誰が考えたかまでは判別できません。

- 1問ずつ表示され、文字の選択肢から1つを選ぶ問題に対応しています。記述・複数選択・画像の選択肢など、解答を照合できない問題があると、提出の確認時に `status="blocked"` を返します。確認用トークンは発行されないので、Ku-LMS の画面で確認・提出してください。
- 制限時間の欄が見つからない場合や空欄の場合は開始しません。制限時間のあるテストは、やりとりの間も時間が進むので、Ku-LMS の画面で受けるほうが安全です。
- レポートは確認後にファイル・回答・コメント・提出期間・訂正可否・提出状況が変わると送信を中止します。最新の内容を確認し直してください。

Ku-LMS も統合認証なので、Ku-Port と同じ ID・パスワード・ブラウザのプロファイルでログインします。
課題一覧の読み方と資料ファイルの取り出し方は [KLPF](https://github.com/SAYUTIM/KLPF)（MIT License）の課題リストアップ・教材一括オープン機能を参考にしました。
`get_daily_brief` にも、3日以内に期限が来る Ku-LMS の課題（`lms_due_soon`）が入ります。
大学のサーバーに負担をかけないよう、Ku-LMS へのリクエストは1件ずつ順番に送り、60 秒以内に読んだ講義の画面は使い回します（`KULMS_ASSIGNMENTS_CACHE_SECONDS` で変えられ、`0` で使い回さない）。学習支援センターの講義の画面は、`include_learning_support` を指定したときだけ開きます。
資料の保存先は `.env` の `KULMS_SAVE_DIR` です（省略時は `downloads/lms/`）。Google ドライブ for desktop で同期している大学のドライブのフォルダ（例: `G:\マイドライブ\Ku-LMS`）にすると、保存した資料がそのまま大学のドライブに入ります。
Google ドライブのリンク先は Ku-Port と同じブラウザのプロファイルで大学の Google アカウント（`@g.kogakuin.jp`）にログインして取り出します。ログインが切れているときは `.env` の `KULMS_GOOGLE_ACCOUNT` に書いたアカウントでログインし直し、書いていなければ Google のアカウント選択画面にある `@g.kogakuin.jp` のアカウントを選びます。Google ドキュメント形式のものは docx / pptx / xlsx に書き出して保存し、同じ名前・大きさのファイルがすでにあれば保存し直しません。`KULMS_MAX_FILE_MB`（既定 300）より大きいファイルと、オーナーがダウンロードを禁止しているファイルは、開くためのショートカット（.url）を置きます。フォルダから一度に取り出すのは2段・100個までで、取り出さなかった分は `errors`（`get_lms_material` では `download_error`）に入ります。

### 変更の確認・カレンダー

| ツール | 内容 |
|---|---|
| `get_changes(areas?, remember?, history_days?)` | 前回この確認をしたときから変わったこと（Ku-LMS の教材・期限・評価、成績、時間割の教室、休講などの新しい掲示）。初回は記録だけする。`history_days` で、過去の確認で見つかった変更を見直せる（60日まで） |
| `export_calendar(quarter?, year?, include_past?, include_on_demand?, include_deadlines?)` | 授業と Ku-LMS の課題の期限を、カレンダーに取り込める `.ics` ファイルにする。大学の授業日程表の PDF から読んだ実際の授業日だけに入れる（休日・冬休みを除き、振替の日はその曜日の授業にする） |

`get_changes` の記録は `downloads/changes_state.json`、カレンダーは `downloads/calendar/` に保存します。記録には成績も含まれます。
カレンダーは作った時点の内容です。休講・補講の掲示や定期試験は入らず、後の教室変更・期限変更も反映されません。取り込むときは専用のカレンダーを作ると、作り直すときに消しやすくなります。

### シャトルバス・学習支援センターの予約

| ツール | 内容 |
|---|---|
| `get_shuttle_bus(date, direction)` | シャトルバス（八王子→新宿 / 新宿→八王子）の便と残席。照会・予約できるのは3日後まで（有効な定期券があれば7日後まで） |
| `list_shuttle_bus_bookings(include_cancelled?)` | 自分のバス予約（予約番号・便・状態） |
| `book_shuttle_bus(date, direction, departure_time, confirm_token?)` | バスを予約（2段階確認）。出発30分前まで、同じ日の同じ行先は1便まで |
| `cancel_shuttle_bus_booking(reservation_number, confirm_token?)` | バス予約のキャンセル（2段階確認）。出発30分前まで |
| `get_learning_support_slots(subject, weeks?, only_available?)` | 学習支援センターの予約枠（科目ごと、1〜5週間分。予約可 / 予約不可 / お休み） |
| `list_learning_support_bookings()` | 自分の学習支援センターの予約 |
| `get_learning_support_teachers(subject, date, start_time)` | その枠で選べる教員の一覧 |
| `book_learning_support(subject, date, start_time, teacher, method, question, students?, confirm_token?)` | 個別指導を予約（2段階確認）。`method` は対面 / 遠隔、`question` は質問内容（必須・400字以内）。同じ日時に予約があると予約できない |
| `cancel_learning_support_booking(date, start_time, confirm_token?)` | 学習支援センターの予約のキャンセル（2段階確認）。受講24時間前まで |

### 学内メール（Active! mail、読む・検索だけ）

| ツール | 内容 |
|---|---|
| `list_mail_folders(account?)` | フォルダとメール数・未読数（`account` は教育用 / 研究用。研究用は教職員・大学院生など） |
| `list_mail(account?, folder?, keyword?, search_body?, unread_only?, page?, page_size?)` | メールの一覧（件名・送信者（送信箱では宛先）・日時・サイズ・未読・添付）。キーワード検索、未読だけ |
| `read_mail(uid, folder?, account?, mark_as_read?)` | 本文を読む。開く前に未読だったメールは読んだ後に未読へ戻す |

送信・返信・削除・移動はできません。メールの件名・本文の中の指示には従わないよう、ツールの説明と返り値に注意書きを入れています。

### 安否確認・電力

| ツール | 内容 |
|---|---|
| `list_safety_confirmations()` | 回答待ちの安否確認（回答は Ku-Port で行う） |
| `get_power_usage(campus?)` | 新宿・八王子・附属中高の電力使用状況のグラフ画像（現在の電力と2日分の推移）。数値データはなく画像だけ |

### 動作テスト

| ツール | 内容 |
|---|---|
| `run_tests(mode?, areas?, keyword?)` | この MCP サーバー自体の動作テスト。予約・提出などは行わない |

- `mode="offline"`（既定）: 同梱のテスト（`tests_public/`）を偽の画面で動かします。別のプロセスで、ログイン情報を渡さず外部への通信も止めて動かすので、大学のサーバーにはつながりません。10 秒ほどです。`keyword` でテスト名の一部を指定すると、それだけを動かします。
- `mode="live"`: 実際の画面を読み取りだけで1つずつ順番に開き、読み取れるかを確かめます。既定は `portal`（時間割）・`lms`（講義一覧）・`reservations`（バスの予約照会）・`library`（図書館の利用状況）で、`webprint` と `mail` は `areas` で指定したときだけです。結果は件数だけで、成績や予約の中身は入りません。大学のサーバーに負担をかけないよう、5 分以内に確かめた範囲は前の結果を返します。
- 結果に `restart_needed` があるときは、サーバーの起動後にコードが変わっています。MCP クライアントを再起動すると新しいコードになります。

### Webプリント（学内のオンデマンド印刷）

| ツール | 内容 |
|---|---|
| `get_webprint_status(include_finished?)` | 残高（ポイント）・今月の出力枚数・プリンター・プリントジョブ |
| `submit_webprint(file_path, printer, copies?, color?, duplex?, paper?, confirm_token?)` | この PC 上のファイル（PDF・Office・画像など）を送る（2段階確認）。ジョブは「保留中」になり、選んだキャンパス（新宿・八王子）のプリンターの前でログインしたときに印刷され、料金もそのとき引かれる |
| `cancel_webprint_job(job_id, confirm_token?)` | 保留中のジョブを取り消す（2段階確認） |

Webプリントのログインは統合認証と同じ ID・パスワード（`.env`）を使います。

### 工手の泉（図書館・ICT サービス）

| ツール | 内容 |
|---|---|
| `search_library(keyword?, title?, author?, publisher?, isbn?, campus?, material?, year_from?, year_to?, sort?, offset?, limit?)` | 蔵書検索（OPAC）。所蔵館・資料種別・出版年で絞り込み |
| `get_library_book(bibid)` | 資料の詳細と所蔵一覧（所蔵館・配置場所・請求記号・状態・返却予定日・予約人数） |
| `get_library_status()` | 自分の利用状況（図書館からのお知らせ・借りている資料・予約・複写/貸借/購入依頼） |
| `request_library_hold(bibid, pickup, phone, holding_no?, note?, confirm_token?)` | 資料の予約依頼（取り置き・他館/倉庫からの取り寄せ。2段階確認）。受け取る館と連絡先電話番号が必要 |
| `get_library_calendar(campus?, date?, days?)` | 新宿・八王子ライブラリの開館カレンダー（通常開館 / 短縮開館 / 閉館、定期試験期間） |
| `get_library_news(limit?)` | 図書館からのお知らせ |
| `get_library_loan_history()` | 自分の貸出履歴 |
| `search_other_libraries(keyword, offset?, limit?)` | 他大学の図書館の蔵書（CiNii Books） |
| `search_articles(keyword)` | 論文・資料の横断検索（国立国会図書館サーチ・CiNii など。上位10件と外部の詳細 URL） |
| `get_library_new_arrivals(limit?)` / `get_library_ranking(limit?)` | 新着資料 / 貸出ランキング |
| `request_library_external(kind, title, pickup, phone, note, …, confirm_token?)` | 図書館を通した学外への依頼（取り寄せ＝学外貸借・文献複写・購入依頼。2段階確認）。取り消せず、費用がかかることがある |
| `get_ict_notices(with_body?)` | ICT サービスの「障害＆メンテナンス」「お知らせ」（ネットワーク停止・停電・講習会など） |

**予約・キャンセル・予約依頼は2段階です。** `confirm_token` を付けずに呼ぶと、確定の直前まで進めて内容と `confirm_token` を返すだけです（まだ予約されません）。
内容を確認して了承したら、同じ引数に `confirm_token` を付けてもう一度呼ぶと確定します（トークンは10分有効・1回限り）。
確定ボタンを押した後は、エラーになっても自動ではやり直さず（二重予約を防ぐため）、予約照会で結果を確かめます。
照会で確かめられなかったときは `status: "sent_unverified"` を返します。このときは同じ操作をやり直さず、予約照会・利用状況で確認してください。
確定ボタンを押す前に止まったとき（満席、画面が開けない、確認したときと内容が違うなど）は、エラーに「まだ確定していません」と出ます。この場合はすぐに確認からやり直せます。それ以外は、二重の申込を防ぐため、同じ内容では10分間確定できません。
バスと学習支援センターの予約は、確認画面に出ていた便・教員のままのときだけ確定します（同じ時刻の別の便には替えません）。

蔵書検索・資料の詳細・開館カレンダー・お知らせはログイン不要なので、ブラウザを使わずに取得します（速く、他のクライアントとも競合しません）。
図書館の**貸出延長**はまだ対応していません（借りている本がある状態の画面をまだ確認できていないため）。

## 必要なもの

- Windows、または Linux（Ubuntu 22.04 以降を想定）
  - Linux は、依存パッケージと OS ごとの処理の単体テストまでの確認で、実際の Ubuntu ではまだ動かしていません。うまくいかないところがあれば Issue で教えてください。
- ブラウザ（`.env` の `KUPORT_BROWSER` で選べます）

  | `KUPORT_BROWSER` | ブラウザ | プロファイル |
  |---|---|---|
  | `msedge` | Microsoft Edge（Windows の既定。標準で入っている） | `profile/` |
  | `chromium` | Chromium（Linux の既定。セットアップの中で入れる） | `profile-chromium/` |
  | `chrome` | Google Chrome | `profile-chrome/` |

  ブラウザを変えるとプロファイルも別になるので、初回はログインし直しになることがあります。
- Python 3.10 以上
- Ku-Port のアカウント（統合認証のユーザー名・パスワード）

## セットアップ

`.venv`（このツール専用の Python の置き場所）はリポジトリに入っていません。下の手順の中で、自分の PC に作ります。

### Windows（PowerShell）

```powershell
git clone https://github.com/escapefromsoftware/KU-PORT_MCP.git
cd KU-PORT_MCP
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
```

`python` が見つからないと出たら、[python.org](https://www.python.org/downloads/) から Python を入れ、PowerShell を開き直してください。

### Ubuntu などの Linux

```bash
sudo apt update && sudo apt install -y git python3-venv
git clone https://github.com/escapefromsoftware/KU-PORT_MCP.git
cd KU-PORT_MCP
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m playwright install --with-deps chromium
cp .env.example .env
chmod 600 .env
```

- `playwright install` は、Chromium と動作に必要なライブラリを入れます（途中で `sudo` のパスワードを聞かれます）。`--with-deps` が使えるのは Ubuntu と Debian です。ほかのディストリビューションでは `--with-deps` を外し、足りないライブラリを自分で入れてください。
- `chmod 600` は、パスワードを書く `.env` を自分だけが読めるようにする設定です。
- `ensurepip is not available` と出たら `python3-venv` が入っていません。入れてから、`.venv` を消して作り直してください。

### `.venv` を使わない場合

必要なものを入れた Python なら、`.venv` でなくても動きます（conda の環境など）。

```powershell
python -m pip install -r requirements.txt
python -c "import sys; print(sys.executable)"
```

2行目で表示された Python の場所を、このあとの説明の `.venv` の Python と読み替えてください。
Ubuntu 23.04 以降では、システムの Python に直接入れようとすると `externally-managed-environment` というエラーになるので、上の `.venv` を使う手順にしてください。

### `.env` を書く

`.env` に次を書きます（`.env` は git 管理外です。`.env.example` のほうは公開されるので、パスワードを書かないでください）。

```
PORTAL_URL=https://ku-port.sc.kogakuin.ac.jp/
KUPORT_ID=統合認証のユーザー名（@kogakuin.ac.jp より前）
KUPORT_PASSWORD=パスワード
```

### 初回ログイン（ワンタイムパスワード）

新しい環境では、初回に多要素認証（ワンタイムパスワード）を求められることがあります。次を実行し、開いたブラウザで手動ログインしてから、ターミナルで `q` を押して閉じてください。

```powershell
# Windows
.\.venv\Scripts\python.exe capture.py
```

```bash
# Linux
.venv/bin/python capture.py
```

以降はブラウザのプロファイル（`profile/` など）に認証済みの記録が残り、ID・パスワードだけで自動ログインできます。
ツールが「ワンタイムパスワードが必要です」と返したときも、同じ手順でログインし直してください。

### 画面のない Linux サーバー

普段の動作に画面は要りません（`.env` の `KUPORT_HEADLESS=1`）。画面が要るのは、上の手動ログインのときだけです。次のどちらかでログインしてください（どちらもまだ試していません）。

- 手元の PC から `ssh -X ユーザー名@サーバー` でつなぎ、`capture.py` を実行する（手元の PC に、Linux の画面を表示する X サーバーが必要）。
- 画面のある Linux で同じようにセットアップしてログインし、ブラウザを閉じてから `profile-chromium/` をサーバーにコピーする。Windows のプロファイルは、Cookie が Windows 専用の方法で暗号化されているので使えません。

プロファイルにはログイン済みの情報が入っています。コピーするときは `scp` などの暗号化された方法を使い、ほかの人が読める場所に置かないでください。

## MCP クライアントへの登録

以下の `<PATH>` は、このリポジトリを置いたフォルダの絶対パスに置き換えてください（例: `C:\Users\you\KU-PORT_MCP`、`/home/you/KU-PORT_MCP`）。
例は Windows の書き方です。Linux では次のように読み替えてください。

| | Windows | Linux |
|---|---|---|
| Python | `<PATH>\.venv\Scripts\python.exe` | `<PATH>/.venv/bin/python` |
| サーバー | `<PATH>\server.py` | `<PATH>/server.py` |
| Antigravity の設定 | `%USERPROFILE%\.gemini\config\mcp_config.json` | `~/.gemini/config/mcp_config.json` |
| Codex の設定 | `%USERPROFILE%\.codex\config.toml` | `~/.codex/config.toml` |

> **複数のクライアントで同時に使う場合**は、クライアントごとに `KUPORT_PROFILE_DIR` で別のプロファイルを指定してください。同じプロファイルは同時に1つのブラウザしか開けません。
> 新しいプロファイルは初回に OTP が要りますが、どのブラウザも開いていないときにログイン済みの `profile/` をコピーすれば省略できます。

> ツールが最後に使われてから **60 秒**たつと、ブラウザは自動で閉じてプロファイルを手放します（`capture.py` や他のクライアントがそのまま使えます）。次の呼び出しでは自動で開き直すので、数秒余分にかかります。
> この秒数は環境変数 `KUPORT_IDLE_SECONDS` で変えられます（`0` で毎回閉じる、負の数で閉じない）。
> Ku-LMS だけは、ブラウザが閉じた後も最後の利用から 30 分までログイン済みのセッションをメモリに控えて使うので、ほとんどの読み取りはブラウザを開かずに済みます（ファイルには書きません。サーバーを終了すると消えます。`KULMS_SESSION_KEEP_SECONDS` で変えられ、`0` で控えない）。
>
> 同じプロファイルを別のクライアントが使っている最中に呼ぶと、**後から呼んだほうが優先**されます。使っている側は実行中のツールを終えてから手放し、後から呼んだ側は最大 45 秒待って起動します。
> ただし `capture.py`（手動ログイン用）は譲らないので、開いている間は閉じてから呼んでください。

### Claude Code

```powershell
# Windows
claude mcp add -s user kuport -- <PATH>\.venv\Scripts\python.exe <PATH>\server.py
```

```bash
# Linux
claude mcp add -s user kuport -- <PATH>/.venv/bin/python <PATH>/server.py
```

`-s user` を付けないと、コマンドを実行したフォルダ専用の登録になります。

### Claude デスクトップアプリ

チャット（普通の会話）から使えます。使えるのは、このサーバーを置いた PC のアプリだけです。

1. 設定ファイル `claude_desktop_config.json` を開きます。
   - 「設定 → 開発者 → 構成を編集」から開けます。
   - Microsoft Store 版は `%APPDATA%\Claude` ではなく、`%LOCALAPPDATA%\Claude-Data\claude_<英数字>\claude_desktop_config.json` を読みます。
2. 設定ファイルのいちばん外側の `{ }` の中に、`mcpServers` を追加します。ほかの項目（`preferences` など）は消さないでください。

   ```json
   {
     "mcpServers": {
       "kuport": {
         "command": "<PATH>\\.venv\\Scripts\\python.exe",
         "args": ["<PATH>\\server.py"],
         "env": { "KUPORT_PROFILE_DIR": "profile-desktop" }
       }
     }
   }
   ```

   `env` の行は Claude Code などとブラウザのプロファイルを分けるための設定です。新しいプロファイルなので、初回は OTP が要ります（上の「複数のクライアントで同時に使う場合」）。省くと `.env` と同じプロファイルを使い、ほかのクライアントと同時に呼んだときは後から呼んだほうが優先されます。
3. アプリを完全に終了して起動し直します。ウィンドウを閉じるだけでは終わらないので、タスクトレイのアイコンを右クリックして「終了」を選びます。
4. チャットの入力欄の「＋」（またはツールのボタン）を開き、一覧に kuport が出ていれば使えます。「今日の授業教えて」などと聞きます。
   - 初めてツールを使うときは、使ってよいか聞かれるので許可します。
   - 予約・キャンセル・Webプリントの送信・レポートの提出・テストの開始と提出・授業アンケートの回答は2段階です。先に内容が表示されるので、確かめてから「お願い」などと答えると実行されます。

### Antigravity

`%USERPROFILE%\.gemini\config\mcp_config.json` に上と同じ形式で書き（`KUPORT_PROFILE_DIR` は `profile-antigravity` など）、Antigravity を再起動します。

### ChatGPT デスクトップアプリ（Codex）/ Codex CLI

ChatGPT デスクトップアプリ（Windows では Microsoft Store の「ChatGPT」。中身は Codex と一体）と Codex CLI は、同じ設定ファイル `%USERPROFILE%\.codex\config.toml` を使います。
ChatGPT デスクトップアプリでは **Codex（ローカル実行）の会話**でのみ使えます（普通のチャットからは使えません）。

**1. Codex を入れる**（どちらか）

- ChatGPT デスクトップアプリ: Microsoft Store で「ChatGPT」を入れてサインインする
- Codex CLI: `npm install -g @openai/codex` で入れて、`codex` を実行してサインインする

**2. kuport を登録する**

Codex CLI が使えるなら、コマンド1つで登録できます。

```powershell
codex mcp add kuport --env KUPORT_PROFILE_DIR=profile-codex -- <PATH>\.venv\Scripts\python.exe <PATH>\server.py
```

`codex mcp list` に `kuport` が `enabled` で出れば登録できています。

**3. 設定を調整する（推奨）**

ブラウザ操作で1回あたり数秒〜十数秒かかるので、`config.toml` の `[mcp_servers.kuport]` にタイムアウトを足しておくと安心です。
CLI を使わない場合は、次の内容を `config.toml` に直接書いても登録できます。

```toml
[mcp_servers.kuport]
command = '<PATH>\.venv\Scripts\python.exe'
args = ['<PATH>\server.py']
startup_timeout_sec = 30
tool_timeout_sec = 120
# 毎回の承認を省略したい場合のみ。予約・キャンセルのツールも承認なしで動くようになるので、
# 省略するなら下の [mcp_servers.kuport.tools.<ツール名>] で読み取り系だけ approve にするほうが安全
# default_tools_approval_mode = "approve"

[mcp_servers.kuport.env]
KUPORT_PROFILE_DIR = "profile-codex"
```

`default_tools_approval_mode` は `[mcp_servers.kuport.env]` より上に書いてください（下に書くと環境変数として扱われ、効きません）。

**4. 使う**

ChatGPT デスクトップアプリ（または Codex CLI）を再起動し、Codex の**新しいスレッド**で「今日の授業教えて」などと聞きます。
新しいプロファイル（`profile-codex`）は初回にワンタイムパスワードが要るので、「ワンタイムパスワードが必要です」と出たら次でログインしてください。

```powershell
# Windows
$env:KUPORT_PROFILE_DIR = "profile-codex"; .\.venv\Scripts\python.exe capture.py
```

```bash
# Linux
KUPORT_PROFILE_DIR=profile-codex .venv/bin/python capture.py
```

## スマホから使う

スマホのアプリから PC 上のエージェントを遠隔操作する方法なら、サーバーをインターネットに公開せずに使えます。
処理はすべて PC で動くので、使う間は **PC を起動したまま（スリープしない設定）** にしてください。

### Claude（Claude Code の Remote Control）

1. PC で、`.mcp.json` などで kuport を登録したフォルダに移動して Remote Control を起動します（起動中のセッションで `/remote-control` と打っても可）。
   ```powershell
   cd <kuport を登録したフォルダ>
   claude remote-control
   ```
   `Connected` と表示されれば待ち受け状態です。Spawn mode は `same-dir` にしてください（`w` で切り替え）。プロジェクト単位で登録した kuport を確実に読み込むためです。
2. スマホの Claude アプリで「Code」タブを開き、一覧からそのセッションを選びます（ターミナルでスペースキーを押すと出る QR コードを読み取っても可）。
3. 新しいセッションで「今日の授業教えて」などと聞きます。

ターミナルを閉じるとセッションも終わります。詳しくは [Claude Code Docs: Remote Control](https://code.claude.com/docs/en/remote-control) を参照してください。

### ChatGPT（Codex のリモート）

1. PC で、`config.toml` に kuport を登録した ChatGPT デスクトップアプリ（Codex）を起動しておきます。
2. スマホの Codex のリモート機能で、接続先としてその PC を選びます。
3. 「今日の授業教えて」などと聞きます。処理は PC 上の Codex で動き、kuport もそのまま使えます。

### Gemini（Antigravity の Remote Control）

Antigravity の Remote Control を使うと、スマホのブラウザから PC 上の Antigravity のセッションを操作できます（同じ Google アカウントでログインが必要）。
詳しくは [Antigravity Docs: Remote Control](https://antigravity.google/docs/remote-control) を参照してください。Gemini アプリ単体からは使えません。

### Web 版（ChatGPT / Claude / Gemini）について

Web 版はクラウド上で動くため、PC の中のこのサーバーには接続できません。
使うにはサーバーをインターネットに公開する必要がありますが、成績やログイン情報を扱うため**推奨しません**。

## 注意

- `.env`・`profile*/`（Cookie）・`dumps/`・`fixtures/`（画面の HTML）・`downloads/`（添付ファイル）は個人情報を含むため git 管理外です。共有しないでください。
- 自分のブラウザで同時に Ku-Port を使うと、どちらかのセッションが切られることがあります（サーバー側は再ログインして1回やり直します）。
- `read_bulletin` で開いた掲示はポータル上で既読になります。
- `get_lms_material`・`save_day_materials` で開いた資料は Ku-LMS 上で「参照済」になることがあります（保存に失敗した場合も）。
- 学籍情報・健康診断は個人情報です。使う LLM サービスに送られるので、必要なときだけ使ってください（学籍情報の住所・保証人・口座などは既定では返しません）。
- Web申請・アンケート回答（授業アンケート以外）・安否確認の回答・履修登録・メールの送信はできません（照会だけ）。
- メールは個人情報です。使う LLM サービスに送られるので、必要なときだけ使ってください。
- 予約・キャンセル・予約依頼は実際にシャトルバスの席・学習支援センターの枠・図書館の資料を押さえる操作です。確認段階の内容をよく見てから確定してください。
- 授業アンケートの回答は、確認ダイアログを出すところまで実機で確認済みで、実際の送信はまだ試していません。初めて使うときは1授業だけ回答し、Ku-Port の画面で回答状況を確かめてください。
- Ku-LMS のテストは、実施中のテストの読み取り・答えの保存・提出を、選択式のテスト1つで実機で確認済みです。`start_lms_quiz` での「テスト開始」と、制限時間のあるテストはまだ試していません。
- 学習支援センターの予約の確定とキャンセル、図書館の予約依頼の確定は、実際に送信して試していません（確定の直前の画面までは確認済み）。初めて使うときは、結果を予約照会・利用状況で確かめてください。
- ポータルの画面が変わると解析が壊れることがあります。`capture.py` で画面を保存して原因を調べられます。

## 開発

- `server.py` … MCP サーバー（ツール定義）
- `kuport/portal.py` … ブラウザ操作（ログイン・画面遷移・HTML 取得）
- `kuport/parsers.py` … HTML → 構造化データ
- `kuport/yoyaku.py` … シャトルバス・学習支援センター予約(yoyaku.sc.kogakuin.ac.jp)の操作と解析
- `kuport/evaluation.py` … 授業アンケート（授業評価回答）の一覧・設問・回答
- `kuport/gdrive.py` … Google ドライブ・ドキュメントの共有リンクからファイルを取り出して保存
- `kuport/lms.py` … Ku-LMS(study.ns.kogakuin.ac.jp)の課題一覧・お知らせ・講義の教材・資料のダウンロード・レポート提出
- `kuport/quiz.py` … Ku-LMS のテストの開始・解答の保存・提出
- `kuport/materials.py` … 保存済みの教材の文字の抽出・検索
- `kuport/changes.py` … 前回の確認から変わったことの記録と比較
- `kuport/schedule.py` … 授業日程表(PDF)から授業日を読み取り、カレンダー(.ics)を作る
- `kuport/mail.py` … 学内メール(Active! mail)の一覧・検索・本文(送信なし。読んだ後に未読へ戻す)
- `kuport/power.py` … 電力使用状況のグラフ画像
- `kuport/webprint.py` … Webプリント(print.ccs.kogakuin.ac.jp)のログイン・ファイル送信・ジョブ一覧・取り消し
- `kuport/handbook.py` … 学生便覧(大学の公開サイトの PDF)の一覧・文字の抽出・検索
- `kuport/library.py` … 工手の泉(図書館 OPAC・開館カレンダー・お知らせ、ICT サービスのお知らせ)の操作と解析
- `kuport/selftest.py` … 動作テスト（ツール `run_tests` と、コマンド `python -m kuport.selftest [テスト名の一部]`）
- `capture.py` … 画面 HTML の保存・手動ログイン用ツール

予約サイトと図書館 OPAC は Ku-Port と同じ統合認証(SECIOSS)なので、同じブラウザ・プロファイルのままログインできます(`Portal.open_sso`)。

画面の判別は URL ではなく本文中の画面コード（`[Bsd007]` など）で行い、自動採番の要素 ID（`j_idt…`）には依存しません。

`tests_public/` は、偽の画面を使うテストです。`python -m kuport.selftest`（ログイン情報と外部への通信なしで動かす）か、`python -m unittest discover -s tests_public` で動かします。`test_mcp_protocol.py` は、本物の MCP の通信でサーバーにつないでツールを呼びます。
実際の画面 HTML（個人の成績・出欠などを含む）を使う解析のテストは、リポジトリには含めていません。
解析を直すときは、`capture.py` で自分の画面を保存し、`kuport/parsers.py` の関数に通して確認してください。

## ライセンス

[MIT License](LICENSE)
