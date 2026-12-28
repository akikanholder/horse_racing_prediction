# 収集用スナップショット

PR-7 の書き出しと、読み取りが共有する契約。実体は SQLite 1 ファイル。読み取りは `mode=ro` と `PRAGMA query_only=ON` だけで、書き出し側もこの DDL（`backend.datalab.snapshot_schema.SNAPSHOT_DDL`）で表を作る。今の版は v2。読み取りは v1 と v2 の両方を受ける。v1 の節は残す。v1 には調教が無く、読み取りは理由 `snapshot_v1_no_workouts` で調教を DB 無しとして扱う。v1 の走の読み取り結果は変えない。

値は書き出しの時点で正規化済み。コードの生値、固定長の数字、全角スペースの埋めは残さない。単位は次のとおり。

- 距離はメートル
- 斤量は kg（小数）
- 馬体重は kg（整数）。増減も kg（整数。減は負）
- 走破タイムは `m:ss.t`（例: `1:54.3`）
- 上り 3F は秒の小数。上り 4F も秒の小数で、元は RA の `kohan_4f`。SE の後4F は確定行がすべて `000` なので使わない
- 着差 `margin` は 1 着との時計差（秒）。小数 1 桁の文字列（例: `0.5`、`0.0`）
- 賞金は円
- 日付は `YYYY-MM-DD`（日本時間の開催日）
- 名前は全角スペースを除いた文字列
- `track_type` は `芝` / `ダート` / `障害`
- `going` は `良` / `稍重` / `重` / `不良`
- `direction` は `右` / `左` / `直線`。障害で回りが決まらなければ null

未知の列が増えていても読める。必須の表か列が無い、`schema_version` が `1` でも `2` でもない、その版の必須メタが欠ける、`db_as_of` と `results_as_of` が違うときは `schema_mismatch`。ファイルが壊れていれば `unreadable`。ファイルが無ければ `unavailable`（理由 `not_found`）。v1 は下の v1 の表とメタだけを要求する。v2 の表が v1 のファイルに無くても読める。

## 書き出しが守ること

- 近走 `runs` に書くのは、確定の `data_kubun`（現在の仮置きでは `7` だけ）かつ開催日が `results_as_of` 以前の走だけ。`data_kubun=2`（出馬表の段階。着順・タイム・オッズが 0）は近走にしない。
- 馬ごとに、`race_date` が新しい順で 20 走まで。`race_date` は `db_as_of` 以前。
- `results_as_of` は、表にある最大の `race_code` ではない。書き出しのときに、確定の `data_kubun`（現在は `7`）のレースの最終開催日として算出する。11/30 は前のスナップショットの値で、コードに固定しない。12/1〜12/13 の `data_kubun` は未点検なので、境目の日付そのものは仮のまま。`entries_as_of` は出馬表段階を含む最大の開催日。`db_as_of` は `results_as_of` と同じ値を書く。調教の `workouts_*_as_of` も、書き出した DB の有効行の最大調教日を書く。DB ファイルは更新される。
- `finish_order` は入線の着順。取消・除外・中止は null。理由は `abnormal`（`取消` / `除外` / `中止` / `失格`）。
- 全 0 のタイム・オッズ・斤量は null。0 という結果にはしない。
- 表に無いコードは null。近いコードで埋めない。
- `data_kubun` 列は書く。確定の値の行だけ読む。NULL・空も読まない。開催日が `db_as_of` より後の行も捨てる。PR-7 の書き出しも、確定の `data_kubun` の行だけをスナップショットに入れる。NULL・空・空白だけの行は入れない。
- ETL の途中で書き出したときのために、`jra_etl_status` の生の値をメタに残す。取り込み中かどうかの判定には使わない（読み取り側はスナップショットを静的なファイルとして開く）。
- `provisional_digest` は `backend.datalab.provisional.provisional_digest()` の値。`provisional_unconfirmed` は未確定 ID をカンマ区切り。
- `sire_going` の集計は PR-5。収集は表を読み、空でも公式ページへは取りに行かない。

## meta

`meta(key TEXT PRIMARY KEY, value TEXT)`

| key | 必須 | 内容 |
| --- | --- | --- |
| `schema_version` | 空でない | `1` |
| `db_as_of` | 空でない | `YYYY-MM-DD`。`results_as_of` と同じ |
| `results_as_of` | 空でない | 確定結果がある最終開催日 |
| `entries_as_of` | 空でない | 出馬表段階を含む最終開催日 |
| `created_at_jst` | 空でない | 作成時刻。ISO 8601、オフセット `+09:00` |
| `source_db_size_bytes` | 空でない | 元 DB のバイト数 |
| `source_db_mtime_jst` | 空でない | 元 DB の更新時刻（JST の文字列） |
| `source_last_heartbeat` | 空でない | `jra_etl_status.last_heartbeat` の生文字列。変換しない |
| `active_rule` | 空でない | 現役馬の抽出基準の文章 |
| `provisional_digest` | 空でない | 仮置きの値の SHA-256 |
| `provisional_unconfirmed` | 空を許す | 未確定 ID。カンマ区切り。無ければ空 |
| `etl_mode` | 空でない | 例: `Konshu (今週)` |
| `etl_current_dataspec` | 空でない | 例: `RCVN` |
| `etl_started_at` | 空でない | `started_at` の生文字列 |
| `etl_message` | 空を許す | `message` の生文字列 |

## horses

主キー `ketto_toroku_bango`（10 桁の競走馬登録番号）。

| 列 | 型 | 内容 |
| --- | --- | --- |
| `name` `sex` `coat_color` `tozai` `trainer_name` `owner_name` | TEXT | 名称。`sex` は `牡` / `牝` / `セ` |
| `birth_date` | TEXT | `YYYY-MM-DD` |
| `sire_no` `dam_no` `damsire_no` | TEXT | 繁殖登録番号。競走馬の登録番号ではない |
| `sire_name` `dam_name` `damsire_name` | TEXT | 父・母・母父 |
| `retired` | INTEGER | 1 が抹消、0 が未抹消 |
| `career_starts` `career_1` `career_2` `career_3` | INTEGER | 通算の出走と 1〜3 着 |
| `career_prize_yen` | INTEGER | 通算賞金（円） |

## horse_ancestors

主キー `(ketto_toroku_bango, slot)`。`slot` は 1〜14（`ketto1`〜`ketto14`）。`breeding_no` は繁殖登録番号、`name` は馬名。

## runs

主キー `(ketto_toroku_bango, race_code)`。索引 `(ketto_toroku_bango, race_date DESC)`。

| 列 | 型 | 内容 |
| --- | --- | --- |
| `race_code` | TEXT | 16 桁。`年4+月日4+場2+回2+日2+R2` |
| `race_date` | TEXT | `YYYY-MM-DD` |
| `venue_code` `venue` | TEXT | `01`〜`10` と、札幌〜小倉の名称 |
| `race_no` `kai` `nichime` | INTEGER | R、回、日 |
| `race_name` `grade` `class_name` | TEXT | レース名、グレード、条件 |
| `track_type` `direction` | TEXT | 上の正規の語 |
| `distance` | INTEGER | メートル |
| `going` `weather` | TEXT | 馬場状態、天候 |
| `field_size` `wakuban` `umaban` | INTEGER | 頭数、枠、馬番 |
| `finish_order` | INTEGER | 入線着順。未入線は null |
| `abnormal` | TEXT | 取消・除外・中止・失格。正常は null |
| `jockey` | TEXT | 騎手 |
| `weight_carried` | REAL | 斤量 kg |
| `body_weight` `body_weight_diff` | INTEGER | 馬体重と増減 |
| `finish_time` | TEXT | `m:ss.t` |
| `margin` | TEXT | 秒の小数 1 桁 |
| `corner1`〜`corner4` | INTEGER | 通過順。無いコーナーは null |
| `last_3f` `last_4f` | REAL | 秒 |
| `win_odds` | REAL | 単勝倍率 |
| `popularity` | INTEGER | 単勝人気 |
| `prize_yen` | INTEGER | その走の賞金（円） |
| `winner_name` | TEXT | 1 着馬。自分が 1 着、または同着で決まらなければ null |
| `running_style` | TEXT | `逃げ` / `先行` / `差し` / `追込`。不明は null |
| `data_kubun` | TEXT | 書き出した行の生の区分。確定の値だけが残る想定 |

## horse_stats

主キー `(ketto_toroku_bango, scope, key)`。`as_of` は `db_as_of`。`source` は `datalab_se_ra`（全走の集計）または `datalab_master`（`kyosoba_master2` の通算）。

| scope | key の形 |
| --- | --- |
| `career` | `all` |
| `venue_surface` | `中山\|芝` |
| `surface_distance` | `芝\|1601-1800` |
| `going` | `芝\|重` |
| `direction` | `芝\|右` |

距離帯は `-1200`、`1201-1400`、`1401-1600`、`1601-1800`、`1801-2000`、`2001-2200`、`2201-2400`、`2401-2800`、`2801-`。境界の下の値は下の帯（1200 は `-1200`、1201 は `1201-1400`、2800 は `2401-2800`、2801 は `2801-`）。

`n1` `n2` `n3` `n_out` `starts` は整数。取消・除外は `starts` に入れない。中止・失格は着外。

## sire_going

主キー `(sire_no, role, surface, going)`。`role` は `sire` または `damsire`。`horses` はその区分で 1 走以上した産駒の頭数。`as_of` は `db_as_of`。`source` は書き出しが付けた文字列。

集計は SE+RA+UM。父は `ketto1_hanshoku_toroku_bango`、母父は `ketto5_hanshoku_toroku_bango`。同名でも繁殖登録番号で分ける。対象は JRA 中央（場コード 01〜10）の平地。芝（`track_code` 10〜22）は `shiba_babajotai_code`、ダート（23〜29）は `dirt_babajotai_code`。3=重・4=不良だけ。良・稍重・障害 51〜59・地方・海外は入れない。RA と SE の `data_kubun` は `'7'` だけ。`'1'` `'2'` `'A'` NULL 空は入れない。取消・除外は `starts` に入れない。中止・失格は着外。

収集はスナップショットの `sire_going` を底にする。対象日が `results_as_of` より後のときだけその底を使い、`results_as_of` より後かつ対象日より前の蓄積確定結果を父・母父ごとに足す。底だけの `source` は `datalab_jra_all_progeny`、増分を足したら `datalab_jra_all_progeny+official_after`。`as_of` と `scope_note` を残す。対象日が `results_as_of` 以前なら底は先読みになるので使わず、理由 `sire_going_lookahead`。表が空なら `sire_going_empty`。スナップショットが無ければ `datalab_unavailable`。どれも JRA 公式の競走馬ページは開かない。

## 確定結果・払戻・過去最終オッズ（PR-6）

`results_as_of` 以前の確定結果はスナップショットの `runs` だけを読む。この期間の JRA 公式 HTTP は 0 件。確定レース・馬毎成績は `data_kubun='7'` だけ。`'1'` `'2'` `'A'` NULL 空は読まない。

払戻は任意の表（`payouts`、または HR 由来の `haraimodoshi` / `harai`）があるときだけ読む。採用は `data_kubun='2'` だけ。過去最終オッズは任意の表（`final_win_odds`、または O1 由来の `odds1_tansho` / `odds_tansho`）があるときだけ読み、`data_kubun='5'` だけ。表が無い、または空のときは欠損として続け、落とさない。v2 の必須表にはしない。

単位は既存の変換に揃える。単勝は ÷10、走破タイムは MSST、上がり 3F は ÷10、レース後半 4F は RA の `kohan_4f`、着差は符号付き ÷10、斤量は ÷10、馬体重は 342〜998kg（999 以上は欠損）、馬場は 1良/2稍重/3重/4不良、芝と障害は芝列、ダートはダ列。

`results_as_of` より後は、まず蓄積 `post_d` を見る。無いレースだけ公式 `accessS` で取り、蓄積へ冪等に書く。遡及は `python -m backend.cli datalab backfill --until YYYY-MM-DD --max-days N`。蓄積済みの日は飛ばす。ゲート例外は握りつぶさない。`--as-of` があるときは、その日以降の確定結果を読まない。

## 読み取り側の結合（参考）

スナップショットの走（`race_date` < 対象日、かつ `db_as_of` 以前、確定の `data_kubun`）に、蓄積 `post_d`（`race_date` > `db_as_of` かつ < 対象日）と、出馬表の馬柱（結合済みの最新日より後、かつ対象日より前）を足す。重複のキーは `(race_date, 場)`。場名は競馬場コード 01〜10 の名称に揃える。新しい順に 20 走。馬柱の着差（印字）と DB の着差（秒）は比べない。出所は各走の `source` で分かる。

## 後続（PR-7）

書き出しは、確定の `data_kubun` の行だけを `runs` に入れる。NULL、空文字、空白だけの行は入れない。読み取りも確定の値の行だけを読む。調教も同じで、有効な `data_kubun`（仮置き P17 では `1`）の行だけを `workouts_slop` と `workouts_wood` に入れる。削除の行、NULL、空、空白だけは入れない。時計がすべて 0 の行も入れない。

## v2 で足す表

v1 の表はそのまま残す。v2 は次を必須にする。

### workouts_slop

坂路（データ種別 SLOP、レコード種別 HC、元表 `hanro_chokyo`）。主キー `(ketto_toroku_bango, workout_date, workout_time, tracen)`。索引 `(ketto_toroku_bango, workout_date DESC)`。

| 列 | 型 | 内容 |
| --- | --- | --- |
| `ketto_toroku_bango` | TEXT | 10 桁。`horses` にいる馬だけ |
| `tracen` | TEXT | `美浦` / `栗東`。コード表に無い値は null |
| `workout_date` | TEXT | `YYYY-MM-DD`。日本時間の調教日 |
| `workout_time` | TEXT | `HH:MM` |
| `total_4f` `lap_4f` `total_3f` `lap_3f` `total_2f` `lap_2f` `lap_1f` | REAL | 秒。0 と空は null。1F の合計列は無い |
| `data_kubun` | TEXT | 生の値。有効な値だけが残る |

### workouts_wood

ウッドチップ（データ種別 WOOD、レコード種別 WC、元表 `woodchip_chokyo`）。主キーと索引は坂路と同じ。共通列に加え、`course`（TEXT。コード表にある名称、無ければ null）、`direction`（`右` / `左` / null）、`total_10f`〜`total_2f`、`lap_10f`〜`lap_1f`（REAL の秒）。`total_1f` は作らない。元表のラップ列は `laptime_Nfurlong`（アンダースコアなし）。坂路は `lap_time_Nfurlong`。

### meeting_days

1 列 `kaisaibi`（TEXT、主キー）。DB の `kaisaibi`（`YYYYMMDD`）を `YYYY-MM-DD` で写す。2026-12-27 までの先の日程を含む。開催日を曜日から推測しない。

### v2 の meta

| key | 必須 | 内容 |
| --- | --- | --- |
| `schema_version` | `2` | |
| `workouts_slop_as_of` | 空を許す | 有効な `data_kubun` の行の `MAX(chokyo_nengappi)`。`YYYY-MM-DD`。表が空なら空文字 |
| `workouts_wood_as_of` | 空を許す | 同じ。坂路とは別に書く |
| `workouts_window_days` | 空でない | 書き出した日数。仮置き P18 では 120 |
| `workouts_slop_rows` | 空でない | 書き出した行数（整数の文字列） |
| `workouts_wood_rows` | 空でない | 同じ |
| `source_slop_state` | 空でない | `jra_data_state` の `fromtime`・`last_updated`・`record_count` を生の文字列のまま入れた JSON |
| `source_wood_state` | 空でない | 同じ |
| `meeting_days_as_of` | 空でない | 開催日表を写した時点。`YYYY-MM-DD` |

`source_*_state` の形は `{"fromtime":"...","last_updated":"...","record_count":"..."}`。三つとも文字列。時刻は変換しない。

## 書き出しが守ること（調教・v2）

- `horses` にいる馬だけ。
- 各表の `MAX(chokyo_nengappi)`（有効な `data_kubun`）から `workouts_window_days` 以内の行だけ。`fromtime` は最終日に使わない（P19）。
- 時計がすべて 0 の行は書かない。削除の `data_kubun` は書かない。
- 馬ごとの行数の上限は無い（P18）。
- 値の解釈が S0 追補で変わっても、表・列・型は変えず、`provisional.py` の差し替えで済むようにする。

## 調教の容量（推定）

実測はしていない。式だけ置く。実数は `docs/datalab-workouts.md` の S0 追補の問い 7。

- 行数 ≈ `horses` の頭数 × その馬の、最終日から `workouts_window_days` 以内の調教回数
- 容量 ≈ 行数 × 1 行のバイト数。坂路は時計 7 列、ウッドは時計 19 列。索引を含む。SQLite のページ効率は実測しない

仮定の例（S0 の件数ではない）: 現役馬 8,000 頭、坂路が 120 日で 1 頭 15 行、ウッドが 1 頭 2 行とすると、坂路 120,000 行、ウッド 16,000 行。1 行を坂路 200 バイト、ウッド 400 バイトと置くと約 24MB + 6MB。索引を含めても数十 MB の桁。

## 読み取り（調教）

`workouts(kettos, before, window_days)` は次を満たす行だけを、新しい順に返す。

- `workout_date` < `before`（対象日以降は混ぜない）
- `workout_date` >= `before` − `window_days`
- `workout_date` <= その表の as_of（as_of より後は読まない）
- 有効な `data_kubun` だけ。時計がすべて null の行は読まない

as_of が空の表は、その側が空。v1 は `snapshot_v1_no_workouts`。`meeting_days()` は v1 では `None`。
