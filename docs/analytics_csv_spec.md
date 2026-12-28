# 年次解析 CSV（競馬データ解析向け共有仕様）

JRA-VAN データラボの読み取り専用 SQLite（`jvdata.db` 相当）から、年単位で解析用 CSV 4 種と `manifest.json` を書き出す。読み手は `競馬データ解析` エージェント。収集用スナップショット（`docs/datalab-snapshot.md`）とは別物で、年次の表計算・結合用。

書き出しは外部通信をしない。元 DB は `mode=ro` と `PRAGMA query_only=ON` だけで開く。`immutable=1` は使わない。元 DB と同じフォルダおよびその配下へは出さない。

```bash
python -m backend.cli datalab export-annual --year 2026 --out-dir /path/to/解析CSV
python -m backend.cli datalab export-annual --from-year 2024 --to-year 2026 --out-dir /path/to/解析CSV --gzip --bom
```

`--gzip` は既定でオン（`.csv.gz`）。外すときは `--no-gzip`。`--bom` は UTF-8 BOM を付ける。`--db` を省略すると固定パス `C:\ProgramData\JvLinkToImporter\jvdata.db`。

## Google Drive の配置

配置先は `Horse/Data/解析CSV/{YYYY}/`。1 年 1 フォルダ。

| ファイル | 内容 |
| --- | --- |
| `races_{YYYY}.csv` または `.csv.gz` | 確定レース（RA） |
| `runs_{YYYY}.csv` または `.csv.gz` | 確定出走（SE + RA 条件 + 血統） |
| `payouts_{YYYY}.csv` または `.csv.gz` | 確定払戻（HR）の縦持ち |
| `odds_win_place_{YYYY}.csv` または `.csv.gz` | 確定単勝・複勝オッズ（O1） |
| `manifest.json` | その年の目録 |

Google Drive のブラウザダウンロードは 1 ファイル 100 MB が上限になることがある。年次ファイルは `.csv.gz` を推奨する。展開後の CSV と gzip の中身は同じ UTF-8 テキスト。

`manifest.json` の読み方:

- `schema_version`: この CSV 契約の版。今は `1`
- `year`: 対象年
- `results_as_of` / `db_as_of`: 確定結果がある最終開催日。同じ値
- `created_at_jst`: 作成時刻。ISO 8601、オフセット `+09:00`
- `gzip` / `bom`: その回の出力形式
- `files[]`: `name` `rows`（ヘッダを除く行数）`bytes` `sha256` `compressed`
- `warnings`: 任意表が無い・空などの記録。処理は落とさない
- `missing_tables`: 無かった任意表の名前

ハッシュは書き出したファイルそのもの（gzip なら圧縮後）の SHA-256。行数と突き合わせてから読む。

## 確定区分と出さないもの

| 元 | 採用する `data_kubun` | 読まない例 |
| --- | --- | --- |
| RA `race_shosai` / SE `umagoto_race_joho` | `'7'` だけ | `'1'` `'2'` `'A'` NULL 空 |
| HR `haraimodoshi` | `'2'` だけ | `'1'`（速報）`'9'` `'0'` |
| O1 `odds1` / `odds1_tansho` / `odds1_fukusho` | `'5'` だけ | `'1'`〜`'4'` |

対象は JRA 中央（競馬場コード `01`〜`10`）だけ。地方・海外は入れない。開催日が `results_as_of` より後の行は、4 種すべてから除く。

出さないもの: 三連単オッズ、枠連オッズ、データマイニング（`mining_*`）、マスタ全件、坂路・ウッドの全件。払戻の縦持ちにも枠連と三連単は入れない。単勝・複勝・馬連・ワイド・馬単・3連複だけ。

任意表（`haraimodoshi`、`odds1*`）が無い、または空のときは、ヘッダだけの CSV を書き、`manifest.json` の `warnings` に `missing_table:...` または `empty_table:...` を残す。処理は落とさない。

## 共通の値

- 文字コードは UTF-8。`--bom` のときだけ先頭に BOM
- 欠損は空欄。`0` や `null` という文字にはしない
- 馬名・レース名・血統名は全角スペースを除く
- 日付は `YYYY-MM-DD`（開催日）
- 主キー／結合キーは `race_code`（16 桁）。出走とオッズはこれに `umaban`。馬の結合は `ketto_toroku_bango`（10 桁）
- 各行の `results_as_of` はその書き出し時点の確定最終日

換算は `backend.datalab.convert` に合わせる。

- 単勝オッズは ÷10。全 0 は欠損
- 走破タイムは `m:ss.t`
- 後 3F は ÷10 秒。レースの後 4F は RA の `kohan_4f`（SE の後 4F は使わない）
- 着差は符号付き ÷10 秒。小数 1 桁の文字列
- 斤量は ÷10 kg
- 馬体重は kg。999 以上は欠損
- 馬場は 1 良 / 2 稍重 / 3 重 / 4 不良。芝と障害は芝列、ダートはダート列
- 本賞金・獲得賞金は元が百円単位なので、CSV では円（×100）

## `races_{YYYY}.csv`

1 レース 1 行。主キー `race_code`。

| 列 | 型 | 単位・内容 |
| --- | --- | --- |
| `race_code` | TEXT | 16 桁 |
| `race_date` | TEXT | `YYYY-MM-DD` |
| `venue_code` `venue` | TEXT | `01`〜`10` と場名 |
| `kai` `nichi` `race_no` | INTEGER | 回、日、R |
| `race_name` | TEXT | 競走名本題 |
| `grade_code` `grade` | TEXT | 生コードと名称。表に無ければ名称は空 |
| `race_type_code` `symbol_code` `weight_type_code` | TEXT | 競走種別・記号・重量種別の生コード |
| `condition_name` | TEXT | 競走条件名称 |
| `track_code` `track_type` `direction` | TEXT | トラックコード、`芝`/`ダート`/`障害`、回り |
| `distance` | INTEGER | メートル |
| `going` `weather` | TEXT | 馬場、天候 |
| `post_time` | TEXT | `HH:MM` |
| `entries_count` `starters_count` `finishers_count` | INTEGER | 登録・出走・入線頭数 |
| `prize_1st` | INTEGER | 1 着本賞金（円） |
| `lap_times` | TEXT | `lap_time1`〜`25` を秒にして `|` 連結。末尾の空ラップは落とす |
| `zenhan_3f` `zenhan_4f` `kohan_3f` `kohan_4f` | REAL | 秒 |
| `corner_passage` | TEXT | `cornerN:kaku_tsuka_juniN` を `|` 連結 |
| `data_kubun` | TEXT | 生の値。残るのは `'7'` |
| `results_as_of` | TEXT | 確定最終日 |

## `runs_{YYYY}.csv`

1 出走 1 行。主キー `(race_code, umaban)`。馬の結合は `ketto_toroku_bango`。

RA の主要条件（場、距離、芝ダ、馬場、天候、レース名、グレード、条件）と、`kyosoba_master2` の血統 `sire_no` `sire_name` `dam_no` `dam_name` `damsire_no` `damsire_name` を結合する。血統スロットは父=`ketto1`、母=`ketto2`、母父=`ketto5`。`mining_*` は列にしない。

成績の主な列: `horse_name` `sex` `age` `jockey` `trainer` `weight_carried` `body_weight` `body_weight_diff` `finish_order` `abnormal` `finish_time` `margin` `last_3f` `last_4f` `win_odds` `popularity` `prize_yen` `corner1`〜`corner4` `passing_order` `data_kubun` `results_as_of`。

取消・除外は `finish_order` が空で、`abnormal` に理由が残る。

## `payouts_{YYYY}.csv`

縦持ち。1 的中組 1 行。結合は `race_code`。

| 列 | 型 | 内容 |
| --- | --- | --- |
| `race_code` `race_date` | TEXT | レース |
| `bet_type` | TEXT | `単勝` `複勝` `馬連` `ワイド` `馬単` `3連複` |
| `slot` | INTEGER | 同着を含む枠番号（1 始まり） |
| `combination` | TEXT | `1`、`1-2`、`1-2-3`。先頭の 0 は付けない |
| `payout_yen_per_100` | INTEGER | 100 円あたりの払戻金（円） |
| `popularity` | INTEGER | 人気順。無ければ空 |
| `special` | INTEGER | その券種の特払フラグ。`1` が特払 |
| `results_as_of` | TEXT | 確定最終日 |

組番が空、または払戻が 0 の枠は行にしない。

## `odds_win_place_{YYYY}.csv`

1 レース 1 馬番 1 行。結合は `(race_code, umaban)`。

| 列 | 型 | 内容 |
| --- | --- | --- |
| `race_code` `race_date` `umaban` | TEXT / INTEGER | キー |
| `win_odds` | REAL | 単勝倍率 |
| `win_popularity` | INTEGER | 単勝人気 |
| `place_odds_min` `place_odds_max` | REAL | 複勝の最低・最高。÷10 |
| `place_popularity` | INTEGER | 複勝人気 |
| `announced_at` | TEXT | `odds1.happyo_tsukihi_jifun`。確定オッズでは空のことがある |
| `win_votes_total` | INTEGER | 単勝票数合計を円にしたもの（元は百円単位） |
| `data_kubun` | TEXT | `'5'` |
| `results_as_of` | TEXT | 確定最終日 |

## `results_as_of` と更新運用

`results_as_of`（`db_as_of` と同じ）は、表にある最大の開催日ではない。`race_shosai` で `data_kubun='7'` のレースの最終開催日。

- **過去年**（対象年が `results_as_of` の年より前）: 確定後は再作成不要。同じ `manifest.json` のハッシュが変わっていなければ差し替えない
- **当年**: DB が更新され `results_as_of` が進んだら、その年のフォルダを書き出して差し替える。途中の開催だけを足したファイルは作らない
- **境界日より後のレース**: `races` / `runs` / `payouts` / `odds_win_place` のどれにも入れない。HR の `data_kubun='2'` や O1 の `'5'` でも、開催日が `results_as_of` より後なら除外する。境界日より後の確定結果は蓄積 `post_d` を使う。予想当日の未確定レースも CSV の対象外

読み手は `manifest.json` の `results_as_of` より後の日付を、この CSV から探さない。
