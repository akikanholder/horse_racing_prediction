# DB の調教（WOOD・SLOP）

PR-4 が決める契約。書き出しは PR-7。この文書の SQL は高田さん本人が、読み取り専用で実行する。この PR では実行しない。実 DB は開かない。

元データは `C:\ProgramData\JvLinkToImporter\jvdata.db` だけ。box もこのリポジトリのテストも、そのファイルを開かない。

## 表

| 種別 | データ種別 | レコード種別 | 表 | 行数（S0 の表） | `jra_data_state.record_count` |
| --- | --- | --- | --- | --- | --- |
| 坂路 | SLOP | HC | `hanro_chokyo` | 11,567,614 | 11,570,086（差 +2,472） |
| ウッドチップ | WOOD | WC | `woodchip_chokyo` | 811,375 | 811,927（差 +552） |

差の原因は未解明。削除レコードを数えた、などとは書かない。S0 追補の問い 4 で手がかりを見る。

主キーはどちらも `tracen_kubun`・`chokyo_nengappi`・`chokyo_jikoku`・`ketto_toroku_bango`。列はすべて TEXT。

S0 の `jra_data_state`: SLOP は `fromtime=20261206172141`、`last_updated=2026-12-06 17:31:48`、`record_count=11570086`。WOOD は `fromtime=20261206172141`、`last_updated=2026-12-06 17:33:44`、`record_count=811927`。`MAX(chokyo_nengappi)` は S0 に無い。`fromtime` からは 12/6 午後までの取り込みと読めるが、確定ではない。最終日は仮に決めず、スナップショットの `workouts_*_as_of` を使う。

タイムゾーン表記の無い `insert_timestamp` と `last_updated` は UTC として読む（P10。確定済み）。`chokyo_nengappi` は日本時間の調教日、`chokyo_jikoku` は `HHMM`。

## 列対応

スナップショットの列は `docs/datalab-snapshot.md` の v2。ここは元の列からそこへの変換。

| 元 | スナップショット | 変換 |
| --- | --- | --- |
| `ketto_toroku_bango` | `ketto_toroku_bango` | 10 桁のまま |
| `tracen_kubun` | `tracen` | P15。`0` 美浦、`1` 栗東。表に無ければ null |
| `chokyo_nengappi` | `workout_date` | `YYYYMMDD` → `YYYY-MM-DD` |
| `chokyo_jikoku` | `workout_time` | `HHMM` → `HH:MM`。時が 24 以上、分が 60 以上は null |
| `data_kubun` | `data_kubun` | 生の値。P17 で有効な行だけ書く |
| 坂路 `time_gokei_Nfurlong` | `total_Nf` | P14。4 桁 ÷ 10 秒。0 と空は null |
| 坂路 `lap_time_Nfurlong` | `lap_Nf` | P14。3 桁 ÷ 10 秒。0 と空は null |
| ウッド `course` | `course` | P16。`0`〜`4` を A〜E コース。表に無ければ null |
| ウッド `babamawari` | `direction` | P16。`0` 右、`1` 左。表に無ければ null |
| ウッド `time_gokei_Nfurlong` | `total_Nf` | 坂路と同じ。1F の合計列は元にもスナップショットにも無い |
| ウッド `laptime_Nfurlong` | `lap_Nf` | 坂路と違い、元の列名にアンダースコアは無い |

`yobi`、`insert_timestamp`、`update_timestamp`、`record_shubetsu_id`、`data_sakusei_nengappi` はスナップショットに写さない。

## 単位の根拠（サンプルの範囲）

スキーマ文書の実データ。個人は特定されない。仮置きであり、確定には S0 追補が要る。

坂路の `0494|158|0336|170|166`（3F 合計、3F ラップ、2F 合計、2F ラップ、1F ラップ）は 158+170+166=494、170+166=336。

ウッドの `0663|183|0480|162|0318|158|160`（4F 合計から）は 183+162+158+160=663。

サンプルの範囲では、合計は 0.1 秒単位（`0494` = 49.4 秒）、ラップは 3 桁で 0.1 秒単位（`158` = 15.8 秒）、合計は後ろからのラップの和、が成り立つ。計測されていない区間は `0000` / `000`。時計がすべて 0 の行もある。

## 仮置き

P14〜P22。すべて `confirmed=False`。値は `backend/datalab/provisional.py` だけに書く。一覧は `python -m backend.datalab.provisional`。

P15・P16 のトレセン、ウッドのコース、回りは、馬場コード（P6・P7）と共有しない。PR-5 の芝・重の集計には依存しない。

## 読み取り

`DatalabReader.workouts` は、対象日より前、窓の中、各表の as_of 以前だけを新しい順に返す。as_of より後と、対象日以降は読まない。v1 は `snapshot_v1_no_workouts`。

`workout_coverage` の `through` は坂路とウッドの as_of の早い方。どちらかが欠けると、欠けた側は空。対象日 D について、`(through, D−1]` の日数が 0 なら `covered`、1 以上なら `gap`、スナップショットが v1 か読めなければ `unavailable`。DB は固定なので、通常は D が `through` より先になり `gap` になる。直前の追い切りは DB に入らない。

## S0 追補で確かめる問い

実行は高田さん本人、読み取り専用。スクリプトは作らない。登録番号は出さない。

1. 坂路とウッドのそれぞれで、`data_kubun` ごとの `MIN(chokyo_nengappi)` と `MAX(chokyo_nengappi)`。直近 60 日の日別件数を新しい順に。`SELECT data_kubun, MIN(chokyo_nengappi), MAX(chokyo_nengappi) FROM hanro_chokyo GROUP BY data_kubun`。ウッドも同じ。日別は `SELECT chokyo_nengappi, COUNT(*) FROM hanro_chokyo WHERE chokyo_nengappi >= <最終日の60日前> GROUP BY chokyo_nengappi ORDER BY chokyo_nengappi DESC`。
2. `data_kubun`、`tracen_kubun`、ウッドだけ `course` と `babamawari` の値と件数。`SELECT tracen_kubun, COUNT(*) FROM hanro_chokyo GROUP BY tracen_kubun`。ウッドの `course` と `babamawari` も同じ形。
3. 時計の整合。合計が 0 でない行のうち、合計が後ろからのラップの和と一致しない行の件数と、全体の件数。坂路は 3F と 2F、ウッドは 4F〜2F。すべての時計が 0 の行の件数。坂路の 3F の例: `time_gokei_3furlong` が `0000` でなく、`lap_time_3furlong`・`lap_time_2furlong`・`lap_time_1furlong` を数に直した和と一致しない行を数える。
4. 行数と `jra_data_state.record_count` の差（坂路 +2,472、ウッド +552）の手がかり。`SELECT COUNT(*) FROM hanro_chokyo WHERE data_kubun = '0'`。ウッドも同じ。差の原因はこの件数だけでは断定しない。
5. レース週の追い切りが入っているか。確定済みの直近レース（11/28〜11/30 のいずれか 1 レース）の出走馬について、レース日の前 14 日の調教件数の分布。登録番号は出さず、件数の分布だけ（0 本が何頭、1 本が何頭、のように）。12/6 のレース（出馬表段階）の出走馬についても、12/1〜12/6 の調教件数の分布。
6. 同じ馬・同じ日・同じ時刻が両方の表にある件数（P20）。`tracen_kubun`・`chokyo_nengappi`・`chokyo_jikoku`・`ketto_toroku_bango` が両方にある行を数える。馬の識別子は集計に使い、結果には出さない。
7. スナップショットの容量。現役馬（`massho_kubun = '0'`）の、各表の最終日から 120 日以内の行数。`SELECT COUNT(*) FROM hanro_chokyo WHERE ketto_toroku_bango IN (SELECT ketto_toroku_bango FROM kyosoba_master2 WHERE massho_kubun = '0') AND chokyo_nengappi >= <最終日の120日前>`。ウッドも同じ。
8. DB ではなく高田さんの回線。OCN 回線のブラウザで Cloudflare の trace ページを開いて保存したファイル 1 つ。ASN と、RDAP で ASN が引けるかの確認用。IP は PR に載せない。
9. 任意。netkeiba の「中間の調教全て」を、高田さんが自分のブラウザで全頭表示にして保存した HTML 1〜2 枚。パーサの実ページ検証用。

## PR-5 の前提

PR-4 の調教と `collect` とスナップショット v2 は、馬場状態コードにも芝・重の集計にも依存しない。調教の `course` と `direction` は P15・P16 で、P6・P7 と共有しない。

S0 では、`kyosoba_master2` の `shiba_omo_*` と、SE+RA で数えた芝・重が、10 頭中 4 頭しか一致していない。一致しない 6 頭は、すべて SE+RA 側の `starts_counted = 0`。原因は未解明。次は読み取り専用の確認で、この PR では実行しない。

- 確定レースの `shiba_babajotai_code` と `dirt_babajotai_code` の値の分布。`SELECT shiba_babajotai_code, COUNT(*) FROM race_shosai WHERE data_kubun IN ('7') GROUP BY shiba_babajotai_code`。ダートも同じ。
- トラックコード別の馬場コード。`SELECT track_code, shiba_babajotai_code, dirt_babajotai_code, COUNT(*) FROM race_shosai WHERE data_kubun IN ('7') GROUP BY track_code, shiba_babajotai_code, dirt_babajotai_code`。
- 公式で確認済みの重馬場開催日について、その日の `shiba_babajotai_code` と `dirt_babajotai_code` の値。日は開催日で指定し、馬は出さない。
