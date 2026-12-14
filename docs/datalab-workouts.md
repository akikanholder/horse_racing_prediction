# DB の調教（WOOD・SLOP）

PR-4 が決める契約。書き出しは PR-7。この文書の SQL は高田さん本人が、読み取り専用で実行する。この PR では実行しない。実 DB は開かない。

元データは `C:\ProgramData\JvLinkToImporter\jvdata.db` だけ。box もこのリポジトリのテストも、そのファイルを開かない。

## 表

2026-12-14 の追補（高田さんが実 DB で読んだ結果）:

| 種別 | 表 | 行数 | 調教日 |
| --- | --- | --- | --- |
| 坂路 | `hanro_chokyo` | 11,577,811 | 2003-01-02 〜 2026-12-13 |
| ウッドチップ | `woodchip_chokyo` | 814,710 | 2021-07-27 〜 2026-12-13 |

最初の S0（12/6）の表の行数（坂路 11,567,614、ウッド 811,375）と `jra_data_state.record_count`（11,570,086 と 811,927）との差は、その時点の未解明の事実のまま残す。12/14 の DB はそれより新しい。

`data_kubun` は両方とも `1` だけ。`data_kubun='0'` は 0 件。有効な行は `1`。`tracen_kubun` は 0 と 1（美浦と栗東）。ウッドの `course` は、美浦（0）のとき常に 3、栗東（1）のとき常に 2。`babamawari` は 0 と 1。名称（A〜E、右/左）はまだ仮置き P16。`ketto_toroku_bango` で `kyosoba_master2` と結合できる（400 頭中 399 頭）。日付で絞る索引は `tracen_kubun` と `chokyo_nengappi` の組。

主キーはどちらも `tracen_kubun`・`chokyo_nengappi`・`chokyo_jikoku`・`ketto_toroku_bango`。列はすべて TEXT。

DB は固定ではない。ファイルの更新時刻は 2026-12-14 10:30（日本時間）で、`race_shosai` の最終日は 12/13。スナップショットの `workouts_*_as_of` は、書き出したときの DB の有効行の `MAX(chokyo_nengappi)` を書く。コードに 12/13 を埋めない。今回の最終日は 12/13 なので、その日までなら DB を調教の主な取得元にできる。それより後は netkeiba で補うか、欠損にする。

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

P14（0.1 秒、合計 = ラップの和）は確定。坂路の直近 180 日 242,050 行で、2F・3F・4F とも 99.9% 超が一致した。合計またはラップが 0 の行、差が 0.2 秒以上の行は 0.05% 未満で、欠損にする。P15（美浦/栗東）と P17（`data_kubun=1` が有効）と P19（最終日はスナップショットの as_of）も確定。P16 の名称、P18、P20〜P22 は未確定。値は `backend/datalab/provisional.py` だけに書く。

P15・P16 のトレセン、ウッドのコース、回りは、馬場コード（P6・P7）と共有しない。PR-5 の芝・重の集計には依存しない。

## 読み取り

`DatalabReader.workouts` は、対象日より前、窓の中、各表の as_of 以前だけを新しい順に返す。as_of より後と、対象日以降は読まない。v1 は `snapshot_v1_no_workouts`。

`workout_coverage` の `through` は坂路とウッドの as_of の早い方。as_of は書き出した DB の最終調教日で、コードに固定しない。対象日 D について、`(through, D−1]` の日数が 0 なら `covered`。DB の最終日までなら DB が主な取得元になる。それより後は netkeiba か欠損。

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

PR-4 の調教と `collect` とスナップショット v2 は、馬場状態コードにも芝・重の集計にも依存しない。調教の `course` と `direction` は P16 で、P6・P7 と共有しない。

2026-12-14 の追補で、S0 の不一致は解けた。合わなかった 6 頭は生年 1938〜1965 年で、`umagoto_race_joho`（SE）に走が 1 件もない。マスタの `shiba_omo_*` には SE より前の通算が入っていて、それと SE+RA を比べていた。コードの判定は誤っていない。一致した 4 頭（生年 1969〜1979）は、トラック帯が芝かつ芝列が 3、でも一致した。

PR-5 は SE+RA から数える。トラック帯で芝・ダート・障害を分け、芝は芝列、ダートはダ列、障害は芝列。RA の `data_kubun` が 7 の行だけ。マスタの `shiba_omo_*` は、SE の範囲にいる馬の検算だけに使う。

馬場の事実（確定レース 140,529 件）: 芝のレースは芝列だけが 1〜4 でダ列は 0。ダートはその逆。障害は芝列が必ず入り、ダ列も入るのが 3,203 件、芝列だけが 2,283 件。障害は芝列で判定する（P7、確定）。
