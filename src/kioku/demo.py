"""公開用のデモデータ（`kioku demo`）。

実在の会話・人・組織を一切含まない架空のデータで、空の KIOKU_HOME に Web UI が全画面で見られる状態を作る。
LLM は呼ばない。夜の処理が作る派生の表（要約・対象・記述・置き換え・整理のまとめ・日ごとのまとめ）を、決まった内容で直接入れる。
そのため `kioku rebuild` や `kioku digest` で作り直す想定ではない（本番のデータ置き場には使わない。既存の索引があれば断る）。

架空の設定：趣味でアプリと機材を作っている 1 人の利用者。
- kotatsu：レシピ共有の Web アプリ（本番は nas-mini）。画像の上限が 5MB → 10MB に変わる（置き換え）
- starlog：天体の観測記録の CLI。しばらく止まっていて、未解決が残る（停滞）
- nas-mini、laptop-air：自宅のサーバーと PC。ディスク交換の未解決が、あとの会話で片付く（整理）
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import claims as claims_mod
from . import daily, episodes, links, notes, review, topics
from .archive import Archive
from .config import Settings
from .models import Role, Session, Source, Turn
from .store import connect, ingest_session

DEMO_HOST = "demo-laptop"
GENERATOR = "demo-v1"
DAILY_GENERATOR = "demo-daily-v1"
REVIEW_GENERATOR = "review-v2"


@dataclass
class DemoClaim:
    type: str
    text: str
    quote: str  # その会話のどれかの発話に、そのまま含まれる文
    names: tuple[str, ...]
    origin: str = "extracted"


@dataclass
class DemoSession:
    sid: str
    days_ago: int
    project: str
    title: str | None
    turns: tuple[tuple[str, str], ...]  # (user | assistant, 本文)
    topics: tuple[str, ...]
    one_line: str
    done: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    learned: tuple[str, ...] = ()
    open: tuple[str, ...] = ()
    claims: tuple[DemoClaim, ...] = ()
    start: str = "10:00"
    keys: list[str] = field(default_factory=list)


# 対象の名前 → 種類
TOPICS: dict[str, str] = {
    "kotatsu": "project", "starlog": "project", "nas-mini": "machine", "laptop-air": "machine",
    "PostgreSQL": "software", "Caddy": "software", "Ollama": "software", "バックアップ運用": "concept",
}
# 表記のゆれ（別名）
ALIASES: dict[str, str] = {"postgres": "PostgreSQL", "nas_mini": "nas-mini", "こたつ": "kotatsu"}

SESSIONS: tuple[DemoSession, ...] = (
    DemoSession(
        "demo-s06", 75, "starlog", "観測ログの形式", (
            ("user", "望遠鏡の観測記録を残す CLI、starlog を作る。保存形式を決めたい。"),
            ("assistant", "1 夜 1 ファイルの TOML が、手で直しやすく差分も読めます。"),
            ("user", "1 夜 1 ファイルの TOML にする。"),
            ("assistant", "日付をファイル名にして始めます。"),
        ), ("starlog",), "観測ログの保存形式を 1 夜 1 ファイルの TOML に決めた。",
        done=("starlog の骨組みを作った",), decisions=("観測ログは 1 夜 1 ファイルの TOML で保存する",),
        claims=(DemoClaim("decision", "観測ログは 1 夜 1 ファイルの TOML で保存する", "1 夜 1 ファイルの TOML にする", ("starlog",)),)),
    DemoSession(
        "demo-s07", 70, "starlog", "天体名の表記ゆれ", (
            ("user", "M31 と アンドロメダ銀河 が別物として集計される。"),
            ("assistant", "天体名を SIMBAD の主名に正規化する表を持てば解決します。"),
            ("user", "正規化する。古いカタログ名の対応表はあとで作る。"),
            ("assistant", "主名への正規化を入れました。対応表は未了です。"),
        ), ("starlog",), "天体名を主名に正規化した。古いカタログ名の対応表は未了。",
        done=("天体名の正規化を入れた",), decisions=("天体名は SIMBAD の主名に正規化する",), open=("古いカタログ名の対応表を作る",),
        claims=(DemoClaim("decision", "天体名は SIMBAD の主名に正規化する", "正規化する。古いカタログ名の対応表はあとで作る", ("starlog",)),
                DemoClaim("open", "古いカタログ名の対応表を作る", "古いカタログ名の対応表はあとで作る", ("starlog",)))),
    DemoSession(
        "demo-s08", 52, "starlog", "天気の記録", (
            ("user", "観測の条件として天気も残したい。細かい数値は面倒。"),
            ("assistant", "晴・薄雲・曇の 3 段階の手入力が続けやすいです。"),
            ("user", "3 段階の手入力にする。"),
            ("assistant", "weather フィールドを足しました。"),
        ), ("starlog",), "観測ログに天気（3 段階）を足した。",
        done=("weather フィールドを足した",), decisions=("天気は晴・薄雲・曇の 3 段階の手入力にする",),
        claims=(DemoClaim("decision", "天気は晴・薄雲・曇の 3 段階の手入力にする", "3 段階の手入力にする", ("starlog",)),
                DemoClaim("preference", "記録の入力は、細かい数値より手軽さを優先する", "細かい数値は面倒", ("starlog",)))),
    DemoSession(
        "demo-s09", 47, "starlog", "集計コマンド", (
            ("user", "観測の回数を数える starlog stats を作って。"),
            ("assistant", "月ごとの回数と天体ごとの回数を出す starlog stats を作りました。"),
            ("user", "助かる。月別のグラフもいつか欲しい。"),
            ("assistant", "グラフは未解決として残します。"),
        ), ("starlog",), "観測回数の集計コマンドを作った。月別のグラフは未解決。",
        done=("starlog stats を作った",), open=("月別のグラフを作る",),
        claims=(DemoClaim("state", "starlog stats で月ごと・天体ごとの観測回数が出せる", "月ごとの回数と天体ごとの回数を出す starlog stats を作りました", ("starlog",)),
                DemoClaim("open", "月別のグラフを作る", "月別のグラフもいつか欲しい", ("starlog",)))),
    DemoSession(
        "demo-s01", 40, "kotatsu", "レシピ検索の方式を決める", (
            ("user", "レシピ共有アプリ kotatsu の検索をどう作るか決めたい。材料名と料理名で引ければ十分。"),
            ("assistant", "規模が小さいので、PostgreSQL の pg_trgm で部分一致を引く案を勧めます。Elasticsearch は運用が増えます。"),
            ("user", "それでいこう。全文検索は pg_trgm を使い、Elasticsearch は入れない。"),
            ("assistant", "了解です。材料名と料理名に trigram の索引を作ります。読み仮名の扱いは次回の課題にします。"),
        ), ("kotatsu", "PostgreSQL"), "検索を pg_trgm で作る方針に決めた。読み仮名の扱いは未解決。",
        done=("検索の方式を比べた", "材料名と料理名に trigram の索引を作った"),
        decisions=("全文検索は pg_trgm を使い、Elasticsearch は入れない",), open=("検索での読み仮名の扱いを決める",),
        claims=(DemoClaim("decision", "全文検索は pg_trgm を使い、Elasticsearch は入れない", "全文検索は pg_trgm を使い、Elasticsearch は入れない", ("kotatsu", "PostgreSQL")),
                DemoClaim("open", "検索での読み仮名（ひらがな・カタカナ）の扱いを決める", "読み仮名の扱いは次回の課題にします", ("kotatsu",)))),
    DemoSession(
        "demo-s02", 33, "kotatsu", "画像アップロードの上限", (
            ("user", "レシピ画像のアップロードを作る。まず上限を決めたい。"),
            ("assistant", "保存先の nas-mini の容量を考えると、1 枚 5MB までが無難です。"),
            ("user", "5MB まででいい。あと、画像の EXIF の位置情報は必ず削除すること。"),
            ("assistant", "保存前に EXIF を削除する処理を入れます。"),
        ), ("kotatsu", "nas-mini"), "画像は 1 枚 5MB まで、EXIF は必ず削除すると決めた。",
        done=("画像アップロードを作った",), decisions=("画像は 1 枚 5MB まで",), learned=("EXIF には位置情報が入っている",),
        claims=(DemoClaim("decision", "画像は 1 枚 5MB まで", "5MB まででいい", ("kotatsu", "nas-mini")),
                DemoClaim("constraint", "画像の EXIF の位置情報は、保存前に必ず削除する", "EXIF の位置情報は必ず削除すること", ("kotatsu",)))),
    DemoSession(
        "demo-s10", 28, "nas-mini", "ディスクの警告", (
            ("user", "nas-mini の 2 台目のディスクに SMART の警告が出た。"),
            ("assistant", "再配置済みセクタが増えています。早めに交換してください。"),
            ("user", "新しいディスクに交換する。交換後は RAID の再構築が終わったか確認すること。"),
            ("assistant", "交換と再構築の確認を、未解決として記録します。"),
        ), ("nas-mini", "バックアップ運用"), "2 台目のディスクの SMART 警告。交換して RAID の再構築を確認する。",
        done=("ディスクの状態を調べた",), decisions=("2 台目のディスクを新しいものに交換する",), open=("ディスク交換後に RAID の再構築が終わったか確認する",),
        claims=(DemoClaim("state", "nas-mini の 2 台目のディスクに SMART の警告が出ている", "2 台目のディスクに SMART の警告が出た", ("nas-mini",)),
                DemoClaim("decision", "2 台目のディスクを新しいものに交換する", "新しいディスクに交換する", ("nas-mini",)),
                DemoClaim("open", "ディスク交換後に RAID の再構築が終わったか確認する", "RAID の再構築が終わったか確認すること", ("nas-mini",)))),
    DemoSession(
        "demo-s03", 20, "kotatsu", "認証をパスワードなしにする", (
            ("user", "ログインを見直したい。パスワードは持ちたくない。"),
            ("assistant", "メールに送るリンクでログインする方式（マジックリンク）にできます。リンクの URL は Caddy の設定と合わせる必要があります。"),
            ("user", "マジックリンクにする。メール送信の本番設定はまだ。"),
            ("assistant", "本番の送信設定は未了として残します。リンクの有効期限は 15 分にしておきます。"),
        ), ("kotatsu", "Caddy"), "ログインをメールのマジックリンクに決めた。本番のメール設定は未了。",
        done=("マジックリンクのログインを作った",), decisions=("ログインはメールのマジックリンク方式にし、パスワードは持たない",), open=("メール送信の本番設定をする",),
        claims=(DemoClaim("decision", "ログインはメールのマジックリンク方式にし、パスワードは持たない", "マジックリンクにする", ("kotatsu",)),
                DemoClaim("open", "メール送信の本番設定をする", "メール送信の本番設定はまだ", ("kotatsu",)),
                DemoClaim("state", "マジックリンクの有効期限は 15 分", "リンクの有効期限は 15 分にしておきます", ("kotatsu", "Caddy")))),
    DemoSession(
        "demo-s11", 12, "nas-mini", "ディスクを交換した", (
            ("user", "ディスクを交換した。RAID の再構築は 6 時間で終わって、状態は正常。"),
            ("assistant", "正常を確認しました。SMART の警告も消えています。"),
        ), ("nas-mini",), "ディスクを交換し、RAID の再構築が正常に終わった。",
        done=("ディスクを交換した", "RAID の再構築を確認した"),
        claims=(DemoClaim("event", "2 台目のディスクを交換し、RAID の再構築が正常に終わった", "RAID の再構築は 6 時間で終わって、状態は正常", ("nas-mini",)),)),
    DemoSession(
        "demo-s13", 9, "laptop-air", "ローカル LLM を入れる", (
            ("user", "laptop-air に Ollama を入れて、小さなモデルを試したい。"),
            ("assistant", "8GB 以内のモデルなら、メモリ 16GB のこの機械で快適に動きます。"),
            ("user", "ローカル LLM は 8GB 以内のモデルだけ使う。"),
            ("assistant", "Ollama を入れ、7B のモデルを 1 つ取得しました。"),
        ), ("laptop-air", "Ollama"), "laptop-air に Ollama を入れた。モデルは 8GB 以内にする。",
        done=("Ollama を入れた", "7B のモデルを取得した"), decisions=("ローカル LLM は 8GB 以内のモデルだけ使う",),
        claims=(DemoClaim("preference", "ローカル LLM は 8GB 以内のモデルだけ使う", "ローカル LLM は 8GB 以内のモデルだけ使う", ("laptop-air", "Ollama")),
                DemoClaim("state", "laptop-air に Ollama を入れ、7B のモデルを 1 つ取得した", "Ollama を入れ、7B のモデルを 1 つ取得しました", ("laptop-air", "Ollama")))),
    DemoSession(
        "demo-s04", 6, "kotatsu", "画像の上限を見直す", (
            ("user", "スマホの写真が 5MB を超えて、アップロードに失敗するという声があった。"),
            ("assistant", "上限を 10MB に上げるか、サーバー側で縮小する方法があります。"),
            ("user", "上限は 10MB にする。縮小はしない。PostgreSQL には画像の本体は入れず、パスだけ持つ。"),
            ("assistant", "10MB に変更し、画像は nas-mini のファイルに置いてパスだけを PostgreSQL に保存します。"),
        ), ("kotatsu", "PostgreSQL"), "画像の上限を 10MB に上げ、本体は DB に入れずパスだけ保存すると決めた。",
        done=("画像の上限を変えた",), decisions=("画像は 1 枚 10MB まで", "画像の本体は DB に入れない"),
        claims=(DemoClaim("decision", "画像は 1 枚 10MB まで（スマホの写真が 5MB を超えるため）", "上限は 10MB にする", ("kotatsu",)),
                DemoClaim("decision", "画像の本体は PostgreSQL に入れず、ファイルに置いてパスだけ保存する", "PostgreSQL には画像の本体は入れず、パスだけ持つ", ("kotatsu", "PostgreSQL")))),
    DemoSession(
        "demo-s15", 4, "laptop-air", "スリープの設定", (
            ("user", "laptop-air のふたを閉じても Ollama の処理を続けたい。"),
            ("assistant", "電源につないでいるときだけ、スリープを遅らせる設定ができます。"),
            ("user", "それでいい。電源につないでいるときだけにして。"),
            ("assistant", "設定しました。"),
        ), ("laptop-air", "Ollama"), "電源接続中だけスリープを遅らせる設定にした。",
        done=("スリープの設定を変えた",),
        claims=(DemoClaim("state", "laptop-air は電源接続中だけスリープを遅らせる設定", "電源につないでいるときだけにして", ("laptop-air",)),)),
    DemoSession(
        "demo-s12", 3, "nas-mini", None, (
            ("user", "バックアップを毎晩 2:00 に回したい。kotatsu の PostgreSQL のダンプも入れる。"),
            ("assistant", "14 世代を残す設定にします。ダンプは pg_dump で取ります。"),
            ("user", "それでいい。ただし、秘密鍵とトークンはバックアップに入れないこと。"),
            ("assistant", "除外の一覧に入れました。"),
        ), ("nas-mini", "kotatsu", "PostgreSQL", "バックアップ運用"), "バックアップを毎晩 2:00、14 世代にした。秘密は除外。",
        done=("バックアップを毎晩にした", "DB のダンプを入れた"), decisions=("バックアップは毎晩 2:00 に回し、14 世代残す",),
        claims=(DemoClaim("decision", "バックアップは毎晩 2:00 に回し、14 世代残す", "バックアップを毎晩 2:00 に回したい", ("nas-mini", "バックアップ運用")),
                DemoClaim("constraint", "秘密鍵とトークンはバックアップに入れない", "秘密鍵とトークンはバックアップに入れないこと", ("nas-mini", "バックアップ運用")))),
    DemoSession(
        "demo-s14", 2, "kotatsu", None, (
            ("user", "Caddy の証明書の自動更新が先週失敗していた。原因を調べて。"),
            ("assistant", "nas-mini の 80 番ポートが家庭用ルーターで閉じていたのが原因です。開けると更新できます。"),
            ("user", "ルーターのポート 80 を開けた。更新は通った。"),
            ("assistant", "確認しました。証明書は 60 日後まで有効です。"),
        ), ("kotatsu", "nas-mini", "Caddy"), "証明書の更新の失敗はポート 80 が原因で、開けて直った。",
        done=("証明書の更新の失敗を調べた", "ポート 80 を開けて更新が通った"), learned=("証明書の自動更新には、80 番ポートが外から届く必要がある",),
        claims=(DemoClaim("event", "Caddy の証明書の更新が通った（ルーターのポート 80 を開けたため）", "更新は通った", ("kotatsu", "nas-mini", "Caddy")),
                DemoClaim("learned", "証明書の自動更新には、nas-mini の 80 番ポートが外から届く必要がある", "80 番ポートが家庭用ルーターで閉じていたのが原因です", ("nas-mini", "Caddy")))),
    DemoSession(
        "demo-s05", 1, "kotatsu", "本番のデプロイ手順", (
            ("user", "kotatsu を nas-mini に本番デプロイした。Caddy の後ろで systemd で動かしている。"),
            ("assistant", "構成を整理します。HTTPS は Caddy が証明書を自動更新します。メール送信は example-mail の SMTP を設定しました。"),
            ("user", "バックアップからの復元はまだ試していない。"),
            ("assistant", "復元手順の確認を未解決として残します。"),
        ), ("kotatsu", "nas-mini", "Caddy"), "kotatsu を nas-mini に本番デプロイした。復元手順の確認が未解決。",
        done=("本番にデプロイした", "メール送信を設定した"), open=("バックアップからの復元手順を試す",),
        claims=(DemoClaim("state", "kotatsu の本番は nas-mini で、Caddy の後ろの systemd で動いている", "Caddy の後ろで systemd で動かしている", ("kotatsu", "nas-mini", "Caddy")),
                DemoClaim("state", "メール送信は example-mail の SMTP で設定した", "メール送信は example-mail の SMTP を設定しました", ("kotatsu",)),
                DemoClaim("open", "バックアップからの復元手順を試す", "バックアップからの復元はまだ試していない", ("kotatsu", "nas-mini", "バックアップ運用")))),
)

# (古い会話の id, 古い記述の文, 新しい会話の id, 新しい記述の文, 閉じ方, 理由)
CLOSURES: tuple[tuple[str, str, str, str, str, str], ...] = (
    ("demo-s02", "画像は 1 枚 5MB まで", "demo-s04", "画像は 1 枚 10MB まで（スマホの写真が 5MB を超えるため）", "update",
     "同じ項目（画像の上限）の値が 5MB から 10MB に変わった"),
    ("demo-s03", "メール送信の本番設定をする", "demo-s05", "メール送信は example-mail の SMTP で設定した", "resolve",
     "未解決のメール送信の設定が済んだ"),
    ("demo-s10", "ディスク交換後に RAID の再構築が終わったか確認する", "demo-s11", "2 台目のディスクを交換し、RAID の再構築が正常に終わった", "review_resolved",
     "交換と再構築の完了があとの会話で確かめられた"),
    ("demo-s10", "nas-mini の 2 台目のディスクに SMART の警告が出ている", "demo-s11", "2 台目のディスクを交換し、RAID の再構築が正常に終わった", "review_obsolete",
     "ディスクを交換したので、警告が出ているという前提が無くなった"),
)

# 対象ごとの整理のまとめ（review）。各文は現役の記述に基づく
REVIEW_SUMMARIES: dict[str, tuple[str, tuple[str, ...]]] = {
    "kotatsu": ("レシピ共有の Web アプリ。本番は nas-mini で動いている。", (
        "検索は pg_trgm、ログインはメールのマジックリンク、画像は 1 枚 10MB まで。",
        "画像の本体は DB に入れず、ファイルに置いてパスだけ保存する。",
        "バックアップからの復元手順は、まだ試していない。")),
    "nas-mini": ("自宅のサーバー。kotatsu の本番と、毎晩のバックアップを担う。", (
        "2 台目のディスクは交換済みで、RAID は正常。",
        "バックアップは毎晩 2:00、14 世代。秘密鍵とトークンは入れない。")),
}


def _ts(now: datetime, days_ago: int, start: str, offset_minutes: int = 0) -> str:
    hh, mm = (int(x) for x in start.split(":"))
    t = (now - timedelta(days=days_ago)).replace(hour=hh, minute=mm, second=0, microsecond=0) + timedelta(minutes=offset_minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%S")


def _check_target(settings: Settings, force: bool) -> None:
    if settings.db_path.exists() and not force:
        raise SystemExit(f"{settings.db_path} が既にある。デモは空の場所に作る（--home で別の場所を指定、上書きは --force）")
    if settings.home.resolve() == (Path.home() / ".kioku").resolve():
        raise SystemExit("本番の ~/.kioku にはデモを作らない（--home で別の場所を指定する）")


def build(settings: Settings, now: datetime | None = None, force: bool = False) -> dict[str, int]:
    """デモデータを作る。作った件数を返す。"""
    now = (now or datetime.now()).replace(microsecond=0)
    _check_target(settings, force)
    if force:
        for p in (settings.db_path, Path(f"{settings.db_path}-wal"), Path(f"{settings.db_path}-shm")):
            p.unlink(missing_ok=True)
    settings.home.mkdir(parents=True, exist_ok=True)
    con = connect(settings.db_path)
    for mod in (episodes, topics, claims_mod, links, review, daily):
        mod.ensure_schema(con)

    # 会話（保管庫には入れない。デモの索引だけ）
    sessions_by_id: dict[str, DemoSession] = {}
    for d in SESSIONS:
        sessions_by_id[d.sid] = d
        turns = [Turn(Role.USER if role == "user" else Role.ASSISTANT, text, _ts(now, d.days_ago, d.start, i * 2), f"L{i}")
                 for i, (role, text) in enumerate(d.turns)]
        ingest_session(con, Session(id=d.sid, source=Source.CLAUDE_CODE, project=d.project, cwd=f"/home/demo/dev/{d.project}",
                                    host=DEMO_HOST, title=d.title, turns=turns), "demo")
    con.commit()

    # 対象
    topic_ids: dict[str, int] = {}
    for name, kind in TOPICS.items():
        members = [d for d in SESSIONS if name in d.topics]
        stamps = sorted(_ts(now, d.days_ago, d.start) for d in members)
        cur = con.execute("INSERT INTO topic(name, key, kind, sessions, first_ts, last_ts) VALUES (?, ?, ?, ?, ?, ?)",
                          (name, topics.name_key(name), kind, len(members), stamps[0], stamps[-1]))
        topic_ids[name] = int(cur.lastrowid)
        con.execute("INSERT INTO topic_name VALUES (?, ?, ?)", (name, topic_ids[name], len(members)))
    for surface, name in ALIASES.items():
        con.execute("INSERT INTO topic_name VALUES (?, ?, ?)", (surface, topic_ids[name], 1))

    # 要約・記述
    for d in SESSIONS:
        rows = con.execute("SELECT id, seq, role, ts, text FROM turn WHERE session_id = ? ORDER BY seq", (d.sid,)).fetchall()
        sections = {"done": list(d.done), "decisions": list(d.decisions), "learned": list(d.learned), "open": list(d.open)}
        con.execute("INSERT INTO episode(session_id, generator, input_key, title, one_line, sections, first_ts, last_ts, last_turn_id,"
                    " parts, created_at) VALUES (?, ?, 'demo', ?, ?, ?, ?, ?, ?, 1, ?)",
                    (d.sid, GENERATOR, d.title or d.one_line[:24], d.one_line, json.dumps(sections, ensure_ascii=False),
                     rows[0]["ts"], rows[-1]["ts"], rows[-1]["id"], rows[-1]["ts"]))
        for name in d.topics:
            con.execute("INSERT INTO episode_topic VALUES (?, ?)", (d.sid, topic_ids[name]))
        for c in d.claims:
            turn = next((r for r in rows if c.quote in r["text"]), None)
            if turn is None:
                raise ValueError(f"{d.sid}: 引用が発話に無い: {c.quote}")
            key = claims_mod.claim_key(d.sid, c.type, c.text)
            cur = con.execute(
                "INSERT INTO claim(session_id, origin, type, text, quote, turn_id, seq, speaker, observed_at, names, generator, key)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (d.sid, c.origin, c.type, c.text, c.quote, turn["id"], turn["seq"], turn["role"], turn["ts"],
                 json.dumps(list(c.names), ensure_ascii=False), GENERATOR, key))
            for name in c.names:
                con.execute("INSERT INTO claim_topic VALUES (?, ?)", (cur.lastrowid, topic_ids[name]))
    con.commit()

    # ノート（決定・メモ）と、決定のノートから作る明示の記述
    archive = Archive(settings.archive_dir)
    note_ids: list[str] = []
    for title, body, kind, project, days_ago in (
        ("kotatsu: 画像の本体は DB に入れない", "理由: DB が膨らみ、バックアップが重くなるため。本体はファイルに置き、パスだけ保存する。", "decision", "kotatsu", 6),
        ("nas-mini: バックアップに秘密を入れない", "秘密鍵・トークンは除外する。復元のときは、別に保管した値を使う。", "decision", "nas-mini", 3),
        ("starlog: カタログ名の対応表の候補", "古いカタログ名（NGC・IC・メシエ）から主名への対応表を、公開の一覧から作る案。まだ試していない。", "memo", "starlog", 40),
    ):
        out = notes.add_note(con, archive, title, body, kind, [project], project, actor="demo", host=DEMO_HOST,
                             now=now - timedelta(days=days_ago, hours=1))
        note_ids.append(out["id"])
    note_text = "秘密鍵・トークンはバックアップから除外する（復元のときは別に保管した値を使う）"
    con.execute("INSERT INTO claim(session_id, origin, type, text, quote, observed_at, names, generator, key) VALUES (?, 'explicit',"
                " 'constraint', ?, NULL, ?, ?, ?, ?)",
                (note_ids[1], note_text, (now - timedelta(days=3, hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
                 json.dumps(["nas-mini", "バックアップ運用"], ensure_ascii=False), GENERATOR, claims_mod.claim_key(note_ids[1], "constraint", note_text)))
    cid = con.execute("SELECT id FROM claim WHERE session_id = ?", (note_ids[1],)).fetchone()[0]
    for name in ("nas-mini", "バックアップ運用"):
        con.execute("INSERT INTO claim_topic VALUES (?, ?)", (cid, topic_ids[name]))

    # 置き換え（自動の判定と、整理）
    def claim_row(sid: str, text: str):
        return con.execute("SELECT key, observed_at FROM claim WHERE session_id = ? AND text = ?", (sid, text)).fetchone()

    for old_sid, old_text, new_sid, new_text, how, reason in CLOSURES:
        old, new = claim_row(old_sid, old_text), claim_row(new_sid, new_text)
        con.execute("UPDATE claim SET valid_to = ?, closed_by = ?, closed_as = ? WHERE key = ?", (new["observed_at"], new["key"], how, old["key"]))
        if not how.startswith("review_"):
            con.execute("INSERT INTO claim_link VALUES (?, ?, ?, 0.95, ?, 'closed', ?)", (old["key"], new["key"], how, reason, GENERATOR))
    for name, (what, now_items) in REVIEW_SUMMARIES.items():
        con.execute("INSERT INTO topic_review VALUES (?, ?, ?, ?, ?, ?)",
                    (topics.name_key(name), name, REVIEW_GENERATOR, what, json.dumps(list(now_items), ensure_ascii=False),
                     now.strftime("%Y-%m-%dT%H:%M:%S")))

    # 日ごとのまとめ（その日の会話の done と、現役の決定・未解決）
    for days_ago in (1, 2, 3):
        day = (now - timedelta(days=days_ago)).strftime("%Y-%m-%d")
        todays = [d for d in SESSIONS if d.days_ago == days_ago]
        if not todays:
            continue
        done = [{"theme": d.topics[0], "text": x, "sessions": [i]} for i, d in enumerate(todays, 1) for x in d.done]
        pending, decisions, kinds = [], [], {}
        for d in todays:
            for c in d.claims:
                key = claims_mod.claim_key(d.sid, c.type, c.text)
                if c.type == "open":
                    pending.append({"item": f"O{len(pending) + 1}", "theme": d.topics[0], "text": c.text, "key": key})
                    kinds[key] = "check"
                elif c.type == "decision":
                    decisions.append({"item": f"D{len(decisions) + 1}", "theme": d.topics[0], "text": c.text, "key": key})
        out = json.dumps({"done": done, "pending": pending, "decisions": decisions, "kinds": kinds}, ensure_ascii=False)
        con.execute("INSERT INTO daily VALUES (?, ?, 'demo', ?, ?, 0, ?)", (day, DAILY_GENERATOR, out, len(todays), now.strftime("%Y-%m-%dT%H:%M:%S")))
    con.commit()

    counts = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
              for t in ("session", "turn", "episode", "topic", "claim", "claim_link", "note", "daily")}
    con.close()
    return counts
