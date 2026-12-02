"""会話の要約と記述を Claude で作る（docs/design.md §5.6、段階 R1・R3 の生成器）。

会話 1 件を丸ごと（分けずに）1 回で読ませ、要約（episode）と記述（claim）を同時に返させる。ローカルの LLM（episodes.py の分割要約と、
要約の項目から作る記述）では、アシスタントの提案や既定の値をオーナーの決定とする誤りが残った（判定役の評価で有用 50%）。
Claude Sonnet 5.5 は同じ評価で有用 82%・誤り 2%。

- 呼び方は 2 つ。どちらも同じ生成器（モデルとプロンプト）なのでキャッシュを共有する
  - gateway: LiteLLM などのゲートウェイ経由で Messages API を呼ぶ。全件の作り直し用（並列で回す）
  - cli: Claude Code の `claude -p` を、サブスクのトークン（`claude setup-token`）で呼ぶ。毎晩の分用。
    ユーザーの設定・フック・CLAUDE.md を読ませないよう、空の設定フォルダ（CLAUDE_CONFIG_DIR）で動かす
- LLM の出力は正本に書かない。`derived/digest-steps.jsonl`（追記のみ）に (生成器, 会話の題, 作業フォルダ, 会話の本文) のハッシュを鍵に置き、
  索引の episode 表（要約）はそこから作る。記述は claims.build がこのキャッシュから作る（引用を原文で照らす）
- 送る本文は、索引の本文から秘密情報を伏せたもの（mask）。会話が伸びたら全体を読み直す
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

from . import episodes
from .batch.llm import LLMError, parse_json_lenient
from .mask import mask
from .transcript import clip, text_turns

# 生成器（プロンプト）の版。プロンプトや本文の作り方を変えたら上げる
# v1: 会話を丸ごと読み、要約と記述を 1 回で返す。引用は中身の書かれた発話から、決定はオーナーが受け入れた発話の番号（owner_seq）
GENERATOR = "digest-v1"
# mempalace から移した、話し手の分からない日誌（エージェントが会話の終わりに書いたもの）用。会話のキャッシュ（digest-v1）を作り直さないよう分ける
# v1: SYSTEM に日誌の読み方を足す。記述の権限は「取り込み」（claims._from_digest）
DIARY_GENERATOR = "digest-diary-v1"
# mempalace から移した会話（段階 R4.5、docs/design.md §5.9）。mempalace-batch の日誌は会話の要約の要約で重複するので外す
MEMPALACE_SOURCES = ("mempalace",)
MEMPALACE_EXCLUDE_PROJECTS = ("diary:mempalace-batch",)
DIARY_MIN_TURNS = 1  # 日誌は 1 発話でも読む
DEFAULT_MODEL = "claude-sonnet-5-5"
CACHE_FILE = "digest-steps.jsonl"
MAX_TOKENS = 16000
REQUEST_TIMEOUT_S = 900
CLI_TIMEOUT_S = 900
# 上限（5 時間・週・使用量のクレジット）か認証で止まったときの文言。このときは次のトークンでやり直す
CLI_SWITCH_RE = re.compile(
    r"hit your [a-z0-9 -]*limit|usage limit|limit reached|out of usage credits|rate[ _-]?limit|\b429\b"
    r"|invalid api key|oauth token has expired|authentication_error|\b401\b|please run /login",
    re.IGNORECASE,
)
MAX_REASON_CHARS = 400  # 失敗の理由を残す長さの上限
# 文脈を縮めたときに Claude Code が書く自動の要約（user の発話として記録される）。オーナーの発言ではないので印を付けて渡す
COMPACTION_MARK = "This session is being continued from a previous conversation"
AUTO_SUMMARY_ROLE = "auto-summary"
CLAIM_TYPES = ("decision", "state", "constraint", "preference", "open", "learned", "event")
CLAIMS_MAX = 15
# `claude -p` は入力の `@パス` をファイルの参照として開き、中身をモデルに送る（--tools "" でも）。会話に出てきたファイルを読ませないよう、
# 語頭の @ を全角の ＠ にして渡す。launchd の下では ~/Downloads などで macOS の許可待ちになり、時間切れまで止まった（2026-11-26・27）。
# 引用の照合は NFKC でそろえるので（claims.quote_in）、＠ は @ と同じに扱われる。メールアドレスの @ は語の途中なので変えない
_AT_MENTION = re.compile(r"(?<![\w.+-])@(?=\S)")
FULLWIDTH_AT = "＠"

SYSTEM = """あなたは、オーナー（user）と AI エージェント（assistant）の会話ログ 1 件を丸ごと読み、後で読み返すための要約と、
後で参照する価値のある記述（claim）を作る。ログは [番号 話し手] 本文 の行。話し手が auto-summary の行は、会話の途中で文脈を
縮めたときに自動で作られた要約で、オーナーの発言ではない。

出力は JSON の値 1 つだけ:
{"summary": {"title": "会話の題（40 字以内）", "one_line": "何の会話で、どうなったかを 1 文で（80 字以内）",
             "done": ["やったこと"], "decisions": ["決めたこと"], "learned": ["分かったこと"], "open": ["未解決・次にやること"]},
 "claims": [{"type": "decision", "text": "記述", "topics": ["名前"], "quote": "記述の中身が書かれている発話から一字一句写した部分", "seq": 15, "owner_seq": 12}]}

記述（claims）の type:
- decision: オーナーが決めた・選んだ・同意した方針や選択。owner_seq に、オーナーがそれを決めた・受け入れた発話の番号を入れる
- state: オーナーの環境・設定・構成・持ち物・所属・予定の、長く変わらない事実
- constraint: オーナーが求めた、守るべき制約・禁止事項
- preference: オーナーの好み・方針
- open: 会話の終わりの時点でも片付いていないこと・次にやること
- learned: オーナーの環境・道具・プロジェクトについて分かったこと（そのオーナーに固有で、次に役立つもの）
- event: オーナーの環境で起きた、あとで「いつ」を引きたい出来事（障害・移行・リリース・購入・削除など）

規則（要約と記述の両方）:
- 会話に書かれていることだけ。推測で補わない。年や数値を補わない
- アシスタントの提案・推奨・既定の値・申し出（「必要でしたら〜します」）・自分で選んだやり方は、オーナーの決定や未解決にしない。
  オーナーが受け入れたと会話から分かるときだけ決定にする。オーナーが答えずにアシスタントが既定の値で進めたものは決定ではない
- オーナーの質問や仮定（「〜したら」「どちらがいい？」）を、決定・状態・事実として書かない
- オーナーとアシスタントを取り違えない。どのマシン・どのリポジトリ・どのアカウントの話かを取り違えない
- 会話の途中で変わった・片付いた・取り消したことは、会話の終わりの状態だけを書く。片付いた未解決は残さない
- 一般知識、調べ物やニュースの中身、製品の仕様や価格は書かない（調べ物だけの会話なら claims は空でよい）
- 報告や確認の手順を 1 つずつ並べない。操作の指示や実行そのもの（「マージして」「push した」）は記述にせず、結果として長く残る状態や決まりを書く
- 秘密情報と、第三者の個人情報（氏名・メールアドレス・電話番号・学籍番号）は書かない。役割（「学生」など）で書く
- text はそれだけ読んで意味が通るように主語を補う。固有名詞・コマンド・ファイル名は原文のまま。日本語で書く
- quote と seq は、記述の中身（事実・値・決まり・理由）がいちばんはっきり書かれている発話から取る。一字一句そのまま写す（60 字以内、言い換えない）。
  オーナーの短い返事や指示（「はい」「進めて」「マージして」）は、中身が書かれていないので quote にしない。写せない記述は出さない
- 同じ事実を、種類を変えて 2 件にしない（決定と出来事の両方に書かない）
- 要約の各配列は多くても 8 項目、記述は多くても 15 件。大事なものから"""

TAIL = "\n\n---\n上の会話ログから、規則に従って要約と記述を作り、JSON で返す。"

DIARY_SYSTEM = SYSTEM + """

このログについて（日誌）:
- これは会話そのものではなく、エージェントが会話の終わりに書いた日誌。話し手は text（オーナーかエージェントか分からない）
- 日誌に書かれていることだけを使う。日誌が、オーナーが決めた・同意したと書いているものだけを decision にし、owner_seq には日誌の発話の番号を入れる
- quote と seq は日誌の発話から取る"""


class Backend(Protocol):
    model: str

    def complete(self, system: str, user: str) -> tuple[str, dict[str, Any]]: ...


class GatewayBackend:
    """LiteLLM（Anthropic の Messages API と同じ形）経由。鍵はファイルから読む（環境変数に置かない）。"""

    def __init__(self, url: str, key_file: Path, model: str = DEFAULT_MODEL) -> None:
        import anthropic

        self.model = model
        self._client = anthropic.Anthropic(base_url=url, auth_token=key_file.read_text(encoding="utf-8").strip(),
                                           max_retries=3, timeout=REQUEST_TIMEOUT_S)

    def complete(self, system: str, user: str) -> tuple[str, dict[str, Any]]:
        import anthropic

        try:
            with self._client.messages.stream(model=self.model, max_tokens=MAX_TOKENS, system=system,
                                              messages=[{"role": "user", "content": user}]) as stream:
                msg = stream.get_final_message()
        except anthropic.APIError as exc:
            raise LLMError(f"gateway: {exc}") from exc
        if msg.stop_reason == "refusal":
            raise LLMError("gateway: 応答が拒否された")
        text = "".join(b.text for b in msg.content if b.type == "text")
        return text, {"input_tokens": msg.usage.input_tokens, "output_tokens": msg.usage.output_tokens, "stop": msg.stop_reason}


class CliBackend:
    """Claude Code の `claude -p` をサブスクのトークンで呼ぶ。ツール・MCP・設定・フックを読ませない。

    トークンは複数を順に使える（team → pro など）。上限か認証で止まったトークンは、このプロセスのあいだ使わず、
    次のトークンで同じ依頼をやり直す。それ以外の失敗ではトークンを替えない。
    """

    def __init__(self, token_file: Path | list[Path], config_dir: Path, model: str = DEFAULT_MODEL, claude: str | None = None) -> None:
        self.token_files = [token_file] if isinstance(token_file, Path) else list(token_file)
        self.model, self.config_dir = model, config_dir
        self.claude = claude or shutil.which("claude") or "claude"
        self.dead: set[Path] = set()
        self._lock = threading.Lock()

    def complete(self, system: str, user: str) -> tuple[str, dict[str, Any]]:
        last: LLMError | None = None
        for token_file in self.token_files:
            with self._lock:
                if token_file in self.dead:
                    continue
            try:
                return self._complete_with(token_file, system, user)
            except LLMError as exc:
                if not CLI_SWITCH_RE.search(str(exc)):
                    raise
                with self._lock:
                    if token_file not in self.dead:
                        self.dead.add(token_file)
                        # 運用の記録（launchd の err ログに残る）。トークンの中身は出さず、ファイルの名前だけ
                        sys.stderr.write(f"kioku: Claude のトークン {token_file.name} が上限か認証で使えない、次を使う\n")
                last = exc
        if last is not None:
            raise last
        raise LLMError("cli: どのトークンも上限か認証で使えない")

    def _complete_with(self, token_file: Path, system: str, user: str) -> tuple[str, dict[str, Any]]:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}  # API キーや接続先があるとサブスクにならない
        env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token_file.read_text(encoding="utf-8").strip()
        cmd = [self.claude, "-p", "--model", self.model, "--tools", "", "--strict-mcp-config", "--setting-sources", "",
               "--system-prompt", system, "--output-format", "json", "--max-turns", "1", "--no-session-persistence"]
        try:
            res = subprocess.run(cmd, input=defuse_mentions(user), capture_output=True, text=True, env=env, timeout=CLI_TIMEOUT_S, cwd=self.config_dir)
        except subprocess.TimeoutExpired as exc:
            raise LLMError("cli: 時間切れ") from exc
        try:
            out = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            raise LLMError(f"cli: 応答が JSON でない（終了コード {res.returncode}）: {(res.stderr or res.stdout)[-300:]}") from exc
        if out.get("is_error"):
            raise LLMError(f"cli: {str(out.get('result'))[:300]}")
        usage = out.get("usage") or {}
        return out.get("result") or "", {"input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                                          "cost_usd": out.get("total_cost_usd")}


def defuse_mentions(text: str) -> str:
    """`claude -p` がファイルの参照として開かないよう、語頭の @ を全角にする。"""
    return _AT_MENTION.sub(FULLWIDTH_AT, text)


def generator_id(model: str, diary: bool = False) -> str:
    return f"{DIARY_GENERATOR if diary else GENERATOR}/{model}"


def is_diary(turns: list[sqlite3.Row]) -> bool:
    """話し手の分かる発話（user / assistant）が無い会話（mempalace から移した日誌）。"""
    return bool(turns) and not any(t["role"] in ("user", "assistant") for t in turns)


def is_diary_generator(generator: str | None) -> bool:
    return bool(generator) and generator.startswith(DIARY_GENERATOR + "/")


def render(turns: list[sqlite3.Row]) -> str:
    """発話を `[seq 話し手] 本文` の行にする。秘密情報は伏せ、長い発話は切る。自動の要約には印を付ける。"""
    lines = []
    for t in turns:
        text = mask(t["text"] or "").strip()
        if not text:
            continue
        role = AUTO_SUMMARY_ROLE if text.startswith(COMPACTION_MARK) else t["role"]
        lines.append(f"[{t['seq']} {role}] {clip(text)}")
    return "\n".join(lines)


def user_text(title: str | None, cwd: str | None, body: str) -> str:
    return f"会話の題: {title or '（無題）'}\n作業フォルダ: {cwd or '（なし）'}\n\n会話ログ:\n{body}{TAIL}"


def input_key(generator: str, title: str | None, cwd: str | None, body: str) -> str:
    h = hashlib.sha256()
    for part in (generator, title or "", cwd or "", body):
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def normalize(value: Any) -> dict[str, Any] | None:
    """{summary, claims} にそろえる。要約の形が違えば None（やり直す）。"""
    if not isinstance(value, dict):
        return None
    summary = episodes.normalize_output(value.get("summary"))
    if summary is None:
        return None
    claims = []
    for c in value.get("claims") or []:
        if not isinstance(c, dict) or c.get("type") not in CLAIM_TYPES or not isinstance(c.get("text"), str) or not c["text"].strip():
            continue
        claims.append({"type": c["type"], "text": c["text"].strip(), "topics": [str(x) for x in episodes._flatten(c.get("topics"))][:3],
                       "quote": str(c.get("quote") or "").strip(),
                       "seq": c["seq"] if isinstance(c.get("seq"), int) else None,
                       "owner_seq": c["owner_seq"] if isinstance(c.get("owner_seq"), int) else None})
    return {"summary": summary, "claims": claims[:CLAIMS_MAX]}


@dataclass
class Stats:
    sessions: int = 0
    written: int = 0
    cached: int = 0
    calls: int = 0
    errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stopped_early: bool = False
    failed_sessions: list[str] = field(default_factory=list)
    failure_reasons: dict[str, str] = field(default_factory=dict)  # 失敗した会話 → 理由（秘密情報を伏せて短くしたもの）
    seconds: float = 0.0


@dataclass
class _Job:
    target: episodes.Target
    turns: list[sqlite3.Row]
    title: str | None
    cwd: str | None
    key: str
    body: str
    generator: str
    diary: bool = False


def _job(con: sqlite3.Connection, target: episodes.Target, model: str) -> _Job | None:
    """会話 1 件の入力。mempalace から移した日誌（話し手の分からない発話だけ）は日誌の生成器で、1 発話でも読む。

    claude.ai のメモリやプロジェクトも text の発話だけだが、digest-v1 で作ってあるので日誌にしない（source で分ける）。
    """
    row = con.execute("SELECT title, cwd, source FROM session WHERE id = ?", (target.session_id,)).fetchone()
    turns = text_turns(con, target.session_id)
    body = render(turns)
    diary = row["source"] in MEMPALACE_SOURCES and is_diary(turns)
    if len(turns) < (DIARY_MIN_TURNS if diary else episodes.MIN_TURNS) or not body:
        return None
    generator = generator_id(model, diary)
    return _Job(target, turns, row["title"], row["cwd"], input_key(generator, row["title"], row["cwd"], body), body, generator, diary)


def _ask(backend: Backend, job: _Job) -> tuple[dict[str, Any], dict[str, Any], int]:
    """1 件を呼ぶ（形が崩れたら 1 回だけやり直す）。(出力, 使用量, 呼んだ回数)。"""
    usage: dict[str, Any] = {}
    for attempt in range(2):
        text, usage = backend.complete(DIARY_SYSTEM if job.diary else SYSTEM, user_text(job.title, job.cwd, job.body))
        try:
            out = normalize(parse_json_lenient(text))
        except ValueError:
            out = None
        if out is not None:
            return out, usage, attempt + 1
    raise LLMError(f"{job.target.session_id}: 出力の形が崩れた")


def run(con: sqlite3.Connection, backend: Backend, cache: episodes.StepCache, now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        quiet_minutes: int = episodes.DEFAULT_QUIET_MINUTES, limit: int | None = None, max_seconds: float | None = None,
        session_ids: list[str] | None = None, workers: int = 1, on_done: Callable[[str, dict[str, Any]], None] | None = None,
        mempalace: bool = False, until: datetime | None = None) -> Stats:
    """要約が無い・古い会話を新しい順に作る。キャッシュにあれば呼ばない。

    max_seconds を過ぎたら、または until（時刻）を過ぎたら、新しい呼び出しを始めない。
    mempalace=True なら、mempalace から移した会話（mempalace-batch の日誌を除く）を対象にする（段階 R4.5）。
    """
    episodes.ensure_schema(con)
    generators = (generator_id(backend.model), generator_id(backend.model, diary=True))
    stats = Stats()
    started = time.monotonic()
    if mempalace:
        targets = episodes.pending(con, generators, now(), quiet_minutes, session_ids, sources=MEMPALACE_SOURCES,
                                   min_turns=DIARY_MIN_TURNS, exclude_projects=MEMPALACE_EXCLUDE_PROJECTS)
    else:
        targets = episodes.pending(con, generators[0], now(), quiet_minutes, session_ids)
    jobs = [j for j in (_job(con, t, backend.model) for t in (targets[:limit] if limit else targets)) if j is not None]
    todo: list[_Job] = []
    for j in jobs:
        stats.sessions += 1
        row = cache.row(j.key)
        if row is not None:
            stats.cached += 1
            _store(con, j, row, j.generator)
        else:
            todo.append(j)

    def work(j: _Job):
        if max_seconds is not None and time.monotonic() - started > max_seconds:
            return j, None, None, 0
        if until is not None and now() >= until:
            return j, None, None, 0
        try:
            out, usage, calls = _ask(backend, j)
            return j, out, usage, calls
        except LLMError as exc:
            return j, exc, None, 1

    with ThreadPoolExecutor(max(1, workers)) as ex:
        for j, out, usage, calls in ex.map(work, todo):
            stats.calls += calls
            if out is None:
                stats.stopped_early = True
                continue
            if isinstance(out, LLMError):
                stats.errors += 1
                stats.failed_sessions.append(j.target.session_id)
                stats.failure_reasons[j.target.session_id] = mask(str(out))[:MAX_REASON_CHARS]
                continue
            row = {"key": j.key, "generator": j.generator, "session_id": j.target.session_id, "output": out, "usage": usage,
                   "created_at": now().isoformat(timespec="seconds")}
            cache.put(row)  # 書き込みはこのスレッドだけ（キャッシュと索引）
            _store(con, j, row, j.generator)
            stats.input_tokens += (usage or {}).get("input_tokens") or 0
            stats.output_tokens += (usage or {}).get("output_tokens") or 0
            stats.written += 1
            if on_done:
                on_done(j.target.session_id, out)
    stats.seconds = round(time.monotonic() - started, 1)
    return stats


def _store(con: sqlite3.Connection, job: _Job, row: dict[str, Any], generator: str) -> None:
    episodes._store(con, job.target.session_id, generator, job.key, row["output"]["summary"], job.turns, 1, row.get("created_at") or "")


def restore(con: sqlite3.Connection, cache: episodes.StepCache, model: str = DEFAULT_MODEL) -> int:
    """キャッシュから episode 表を作り直す（LLM は呼ばない）。キャッシュにある会話だけ戻る。"""
    episodes.ensure_schema(con)
    sources = (*episodes.SOURCES, *MEMPALACE_SOURCES)
    restored = 0
    for sid, title, project in con.execute(
            f"SELECT id, title, project FROM session WHERE source IN ({','.join('?' * len(sources))})", sources).fetchall():
        if project in MEMPALACE_EXCLUDE_PROJECTS:
            continue
        job = _job(con, episodes.Target(sid, title, project, 0, None), model)
        if job is None:
            continue
        row = cache.row(job.key)
        if row is None:
            continue
        _store(con, job, row, job.generator)
        restored += 1
    return restored


def is_digest(generator: str | None) -> bool:
    return bool(generator) and generator.startswith(GENERATOR.split("-")[0] + "-")
