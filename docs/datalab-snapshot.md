# 収集用スナップショット v1

PR-7 の書き出しと、PR-3 の読み取りが共有する契約。実体は SQLite 1 ファイル。読み取りは `mode=ro` と `PRAGMA query_only=ON` だけで、書き出し側もこの DDL（`backend.datalab.snapshot_schema.SNAPSHOT_DDL`）で表を作る。

値は書き出しの時点で正規化済み。コードの生値、固定長の数字、全角スペースの埋めは残さない。単位は次のとおり。

- 距離はメートル
- 斤量は kg（小数）
- 馬体重は kg（整数）。増減も kg（整数。減は負）
- 走破タイムは `m:ss.t`（例: `1:54.3`）
- 上り 3F・4F は秒の小数
- 着差 `margin` は 1 着との時計差（秒）。小数 1 桁の文字列（例: `0.5`、`0.0`）
- 賞金は円
- 日付は `YYYY-MM-DD`（日本時間の開催日）
- 名前は全角スペースを除いた文字列
- `track_type` は `芝` / `ダート` / `障害`
- `going` は `良` / `稍重` / `重` / `不良`
- `direction` は `右` / `左` / `直線`。障害で回りが決まらなければ null

未知の列が増えていても読める。必須の表か列が無い、`schema_version` が `1` でない、必須メタが欠ける、`db_as_of` と `results_as_of` が違うときは `schema_mismatch`。ファイルが壊れていれば `unreadable`。ファイルが無ければ `unavailable`（理由 `not_found`）。

## 書き出しが守ること

- 近走 `runs` に書くのは、確定の `data_kubun`（現在の仮置きでは `7` だけ）かつ開催日が `results_as_of` 以前の走だけ。`data_kubun=2`（出馬表の段階。着順・タイム・オッズが 0）は近走にしない。
- 馬ごとに、`race_date` が新しい順で 20 走まで。`race_date` は `db_as_of` 以前。
- `results_as_of` は、表にある最大の `race_code` ではない。確定の `data_kubun` のレースの最終開催日。`entries_as_of` は出馬表段階を含む最大の開催日。`db_as_of` は `results_as_of` と同じ値を書く。
- `finish_order` は入線の着順。取消・除外・中止は null。理由は `abnormal`（`取消` / `除外` / `中止` / `失格`）。
- 全 0 のタイム・オッズ・斤量は null。0 という結果にはしない。
- 表に無いコードは null。近いコードで埋めない。
- `data_kubun` 列は書く。確定の値の行だけ読む。NULL・空も読まない。開催日が `db_as_of` より後の行も捨てる。PR-7 の書き出しも、確定の `data_kubun` の行だけをスナップショットに入れる。NULL・空・空白だけの行は入れない。
- ETL の途中で書き出したときのために、`jra_etl_status` の生の値をメタに残す。取り込み中かどうかの判定には使わない（読み取り側はスナップショットを静的なファイルとして開く）。
- `provisional_digest` は `backend.datalab.provisional.provisional_digest()` の値。`provisional_unconfirmed` は未確定 ID をカンマ区切り。
- `sire_going` は表だけ作る。中身の集計は PR-5。この PR は表があることだけを確認する。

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

主キー `(sire_no, role, surface, going)`。`role` は `sire` または `damsire`。`horses` はその区分で 1 走以上した産駒の頭数。`as_of` は `db_as_of`。`source` は書き出しが付けた文字列。PR-3 は行を集計しない。

## 読み取り側の結合（参考）

スナップショットの走（`race_date` < 対象日、かつ `db_as_of` 以前、確定の `data_kubun`）に、蓄積 `post_d`（`race_date` > `db_as_of` かつ < 対象日）と、出馬表の馬柱（結合済みの最新日より後、かつ対象日より前）を足す。重複のキーは `(race_date, 場)`。場名は競馬場コード 01〜10 の名称に揃える。新しい順に 20 走。馬柱の着差（印字）と DB の着差（秒）は比べない。出所は各走の `source` で分かる。

## 後続（PR-7）

書き出しは、確定の `data_kubun` の行だけを `runs` に入れる。NULL、空文字、空白だけの行は入れない。読み取りも確定の値の行だけを読む。
