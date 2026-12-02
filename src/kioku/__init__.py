"""kioku — AI エージェントのためのローカル完結の長期記憶。"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from .config import DEFAULT_CHAT_MODEL, DEFAULT_CLAUDE_PROJECTS, DEFAULT_MEMPALACE_UI_DB, Settings


def _cmd_ingest(settings: Settings, args: argparse.Namespace) -> int:
    from . import ingest
    from .adapters import claude_code
    from .archive import Archive
    from .store import connect

    con = connect(settings.db_path)
    archive = Archive(settings.archive_dir)
    started = time.monotonic()
    if args.source == "claude-ai-zip":
        from .ingest import ExportError, ingest_claude_ai_export_zip

        account = args.account or settings.claude_account_value()
        if not account or len(args.paths) != 1:
            raise SystemExit("error: claude-ai-zip には zip を 1 つと、自分のアカウント（--account か ~/.kioku/account）が要る")
        try:
            print(json.dumps(ingest_claude_ai_export_zip(con, archive, Path(args.paths[0]).expanduser(), account), ensure_ascii=False))
        except ExportError as exc:
            raise SystemExit(f"error: {exc}")
        return 0
    if args.source == "claude-ai":
        if not args.paths:
            raise SystemExit("error: claude-ai にはエクスポートのパス（conversations.json かディレクトリ）が要る")
        from .adapters import claude_ai

        account = args.account or settings.claude_account
        if not account:
            raise SystemExit("error: claude.ai の取り込みには自分のアカウントの指定が要る（--account <uuid かメールアドレス> か "
                             "KIOKU_CLAUDE_ACCOUNT）。組織のエクスポートには他のメンバーの会話が含まれる")
        paths = [Path(p).expanduser() for p in args.paths]
        try:
            account = claude_ai.resolve_account(account, paths)
        except ValueError as exc:
            raise SystemExit(f"error: {exc}")
        stats = ingest.ingest_claude_ai(con, archive, paths, account)
    elif args.source == "claude-code":
        roots = [Path(p).expanduser() for p in args.paths] or [DEFAULT_CLAUDE_PROJECTS]
        files = [f for r in roots for f in (claude_code.find_files(r) if r.is_dir() else [r])]
        stats = ingest.ingest_claude_code(con, archive, files)
    else:
        ui_db = Path(args.ui_db).expanduser()
        stats = ingest.ingest_mempalace(con, archive, ui_db)
        dicts = [Path(x).expanduser() for x in args.entity_dict] if args.entity_dict else list(settings.entity_dicts)
        kg_changes = ingest.ingest_kg(con, archive, ui_db, dicts)
    out = asdict(stats) | ({"kg": kg_changes} if args.source == "mempalace" else {})
    out |= {"seconds": round(time.monotonic() - started, 1)}
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _cmd_search(settings: Settings, args: argparse.Namespace) -> int:
    from . import embed
    from .mask import mask
    from .search import Filters, hybrid_search, search, semantic_search
    from .store import connect

    con = connect(settings.db_path)
    filters = Filters(args.project, args.source, args.role, args.since, args.until)
    mode = args.mode
    if mode == "auto":
        mode = "hybrid" if embed.has_vectors(con) else "lex"
    started = time.monotonic()
    try:
        if mode == "lex":
            results = search(con, args.query, filters, args.limit)
        else:
            embedder = embed.OllamaEmbedder(settings.ollama_url, settings.embed_model)
            fn = semantic_search if mode == "sem" else hybrid_search
            results = fn(con, embedder, args.query, filters, args.limit)
    except embed.EmbedError as exc:
        if args.mode != "auto":
            raise SystemExit(f"error: {exc}")
        print(f"warning: {exc}（語彙検索だけで返します）", file=sys.stderr)
        mode, results = "lex", search(con, args.query, filters, args.limit)
    elapsed = (time.monotonic() - started) * 1000
    # 出力では MCP の応答と同じく秘密情報を伏せる（索引は原文のまま）
    if args.json:
        rows = [asdict(r) for r in results]
        for row in rows:
            row["title"] = mask(row["title"]) or row["title"]
            for h in row["hits"]:
                h["snippet"] = mask(h["snippet"])
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for r in results:
        print(f"{(r.started_at or '')[:16]}  {r.project or '-'}  [{r.source}]  {mask(r.title) or r.session_id}  ({r.total_hits})")
        for h in r.hits:
            print(f"    #{h.seq} {h.role}{'~' if h.via == 'sem' else ''}: {mask(h.snippet)}")
    print(f"-- {mode}: {len(results)} sessions, {elapsed:.0f} ms", file=sys.stderr)
    return 0


def _cmd_embed(settings: Settings, args: argparse.Namespace) -> int:
    from . import embed
    from .store import connect

    con = connect(settings.db_path)
    embedder = embed.OllamaEmbedder(settings.ollama_url, settings.embed_model)
    if args.rebuild:
        embed.reset(con)
    started = time.monotonic()

    def progress(done: int, total: int) -> None:
        print(f"\r{done} chunks ({time.monotonic() - started:.0f}s)", end="", file=sys.stderr, flush=True)

    try:
        stats = embed.embed_pending(con, embedder, args.max_chunks, progress)
    except (embed.EmbedError, embed.ModelMismatch) as exc:
        raise SystemExit(f"error: {exc}")
    print(file=sys.stderr)
    total = con.execute("SELECT count(*) FROM chunk").fetchone()[0]
    print(json.dumps(stats | {"chunks": total, "model": embedder.model, "seconds": round(time.monotonic() - started)}))
    return 0


def _cmd_stats(settings: Settings, args: argparse.Namespace) -> int:
    from .store import connect

    con = connect(settings.db_path)
    out = {
        "sessions": dict(con.execute("SELECT source, count(*) FROM session GROUP BY 1").fetchall()),
        "turns": dict(con.execute("SELECT role, count(*) FROM turn GROUP BY 1").fetchall()),
        "tokenizer": con.execute("SELECT value FROM meta WHERE key = 'tokenizer'").fetchone()[0],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_rebuild(settings: Settings, args: argparse.Namespace) -> int:
    from .archive import Archive
    from .rebuild import rebuild
    from .store import connect

    if args.update:
        # 既にある索引に、保管庫にあって索引にない分だけを足す（意味検索の索引はそのまま残る）
        target = Path(args.into).expanduser() if args.into else settings.db_path
        if not target.exists():
            raise SystemExit(f"error: {target} が無い。--update は既にある索引に差分を足す")
    else:
        target = Path(args.into).expanduser() if args.into else settings.db_path.with_suffix(".db.rebuilt")
        if target.exists():
            raise SystemExit(f"error: {target} が既にある。上書きしないので、消すか --into で別の場所を指定する（差分だけ足すなら --update）")
    started = time.monotonic()
    con = connect(target)
    stats = rebuild(Archive(settings.archive_dir), con)
    out = {k: asdict(v) for k, v in stats.items()}
    # 要約・対象・記述は LLM を呼ばず、キャッシュから戻す（§4.2）
    from . import episodes

    out["episodes_restored"] = episodes.restore(con, episodes.StepCache(settings.derived_dir / episodes.CACHE_FILE), settings.chat_model)
    from . import digest

    # Claude の要約があれば、ローカルの要約より後に戻して上書きする（いま使っている生成器）
    out["digest_restored"] = digest.restore(con, episodes.StepCache(settings.derived_dir / digest.CACHE_FILE))
    from . import topics

    out["topics_built"] = topics.build(con, episodes.StepCache(settings.derived_dir / topics.CACHE_FILE), settings.chat_model)
    from . import claims

    out["claims_built"] = claims.build(con, digest_cache=episodes.StepCache(settings.derived_dir / digest.CACHE_FILE))
    from . import links

    out["links_closed"] = links.apply(con, episodes.StepCache(settings.derived_dir / links.CACHE_FILE),
                                      review_cache=_review_cache(settings)).closed
    from . import daily
    # 日ごとのまとめ（キャッシュから。記述と置き換えを当て直したあとの入力で鍵を作る）
    out["daily_restored"] = daily.restore(con, episodes.StepCache(settings.derived_dir / daily.CACHE_FILE),
                                          daily.read_excludes(settings.daily_exclude_path))
    out["sessions"] = dict(con.execute("SELECT source, count(*) FROM session GROUP BY 1").fetchall())
    out["turns"] = con.execute("SELECT count(*) FROM turn").fetchone()[0]
    out["into"] = str(target)
    out["seconds"] = round(time.monotonic() - started, 1)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_eval(settings: Settings, args: argparse.Namespace) -> int:
    from . import embed, evaluation
    from .store import connect

    con = connect(settings.db_path)
    cases = evaluation.load_cases(Path(args.cases).expanduser())
    systems, applicable = {}, {}
    for mode in args.modes.split(","):
        if mode in ("sem", "hybrid") and not embed.has_vectors(con):
            print(f"skip {mode}: 意味検索の索引がない（kioku embed）", file=sys.stderr)
        elif mode == "mempalace":
            ui_db = Path(args.ui_db).expanduser()
            systems[mode] = evaluation.mempalace_system(ui_db)
            # mempalace に保存されていない会話（PC から直接送られたもの）の問いは、mempalace では測れないので除く
            known = evaluation.mempalace_sessions(ui_db)
            applicable[mode] = lambda want, known=known: bool(want & known)
        elif mode in ("lex", "sem", "hybrid"):
            systems[mode] = evaluation.kioku_system(con, settings, mode)
        else:
            raise SystemExit(f"error: 不明な方式 {mode}（lex, sem, hybrid, mempalace）")
    report = evaluation.evaluate(systems, cases, lambda c: evaluation.expected_sessions(con, c), applicable)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    print(evaluation.format_report(report))
    if args.verbose:
        for name, r in report.items():
            print(f"\n{name} の外れ（{len(r['misses'])}）:")
            for q in r["misses"]:
                print(f"  - {q}")
    return 0


def _cmd_usage(settings: Settings, args: argparse.Namespace) -> int:
    """MCP の使われ方の集計。--eval-out で、実際の問いから評価の叩き台を書き出す。"""
    from . import usage

    rows = usage.load(settings, args.days)
    if args.eval_out:
        cases = usage.eval_candidates(rows)
        out = Path(args.eval_out).expanduser()
        out.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), encoding="utf-8")
        out.chmod(0o600)  # 実際の問いを含む
        print(f"{len(cases)} 問を {out} に書いた。開いたセッションが正解か見直し、不要な行を消してから kioku eval に渡す", file=sys.stderr)
        return 0
    print(json.dumps(usage.summarize(rows), ensure_ascii=False, indent=2))
    return 0


def _cmd_eval_gen(settings: Settings, args: argparse.Namespace) -> int:
    from . import evaluation
    from .store import connect

    con = connect(settings.db_path)
    llm = evaluation.OllamaChat(settings.ollama_url, args.model)
    cases = evaluation.generate_cases(con, llm, {"sentence": args.sentences, "keyword": args.keywords}, args.seed)
    out = Path(args.out).expanduser()
    out.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), encoding="utf-8")
    out.chmod(0o600)  # 会話の題や内容を含む
    print(f"{len(cases)} 問を {out} に書いた。内容を見直してから使うこと", file=sys.stderr)
    return 0


def _cmd_kg(settings: Settings, args: argparse.Namespace) -> int:
    """mempalace から移した KG（移行の記録）を読む。読むだけで、書き込みの操作は無い（§5.4）。"""
    from . import kg
    from .kgevents import EventLog
    from .store import connect

    con = connect(settings.db_path)
    log = EventLog(settings.archive_dir)
    cmd = args.kg_command
    if cmd == "query":
        out = kg.query(con, args.entity, args.as_of, "both", args.include_retracted)
    elif cmd == "pending":
        out = kg.pending(con)
    elif cmd == "coverage":
        out = kg.coverage(con)
        if not args.list:
            out = {"counts": out["counts"], "missing": len(out["missing"])}
    else:  # events
        events = [ev for _, ev in log.read() if ev is not None][-args.n:]
        out = [{"id": e["id"], "ts": e["ts"], "type": e["type"], "actor": e["actor"], "payload": e["payload"]} for e in events]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 1 if isinstance(out, dict) and "error" in out else 0


def _cmd_purge(settings: Settings, args: argparse.Namespace) -> int:
    """他のアカウントの claude.ai の会話を、保管庫と索引から取り除く。既定は件数を出すだけ（--apply で実行）。"""
    from . import purge
    from .archive import Archive
    from .store import connect

    account = args.keep_account or settings.claude_account
    if not account or "@" in account:
        raise SystemExit("error: 残すアカウントの uuid を --keep-account（か KIOKU_CLAUDE_ACCOUNT）で指定する")
    archive = Archive(settings.archive_dir)
    con = connect(settings.db_path)
    p = purge.plan(archive, con, account)
    summary = {"keep_account": account, "remove": {"conversations": len(p.conversations), "ledger_rows": len(p.entries),
               "megabytes": round(p.bytes / 1e6, 1), **p.db}, "keep_ledger_rows": p.kept, "missing_blobs": p.missing_blobs,
               "applied": False}
    if not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print("（件数だけ。取り除くには --apply。サーバーを止めてから）", file=sys.stderr)
        return 0
    if purge.server_is_running(settings.port):
        raise SystemExit(f"error: kioku のサーバー（:{settings.port}）が動いている。会話の受信と同時に書き換えないよう、先に止める")
    summary["applied"] = purge.apply(archive, con, p, args.reason or "other claude.ai accounts ingested by mistake")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_reindex(settings: Settings, args: argparse.Namespace) -> int:
    from .store import connect, reindex

    print(json.dumps({"indexed": reindex(connect(settings.db_path, check_tokenizer=False))}))
    return 0


def _cmd_demo(settings: Settings, args: argparse.Namespace) -> int:
    """公開用の架空のデモデータを作る（demo.py）。KIOKU_HOME を書き換えず、--home に作る。"""
    from dataclasses import replace

    from . import demo

    home = Path(args.home).expanduser()
    demo_settings = replace(settings, home=home)
    counts = demo.build(demo_settings, force=args.force)
    print(json.dumps({"home": str(home), **counts}, ensure_ascii=False))
    print(f"起動: KIOKU_HOME={home} KIOKU_PORT={args.port} uv run kioku serve\n"
          f"開く: http://127.0.0.1:{args.port}/ui （ログインのトークンは {home}/token。サーバーを起動すると作られる）", file=sys.stderr)
    return 0


def _cmd_serve(settings: Settings, args: argparse.Namespace) -> int:
    import uvicorn

    from .server import create_app

    # X-Forwarded-For で client を書き換えさせない（UI 認証は接続元が loopback かを見る）
    uvicorn.run(
        create_app(settings),
        host=settings.bind,
        port=settings.port,
        log_level="info",
        proxy_headers=False,
    )
    return 0


def _cmd_episodes(settings: Settings, args: argparse.Namespace) -> int:
    """会話ごとの要約（§5.6、段階 R1）を作る。キャッシュにある段は LLM を呼ばない。"""
    from . import episodes
    from .batch.llm import OllamaChat
    from .store import connect

    con = connect(settings.db_path)
    try:
        model = args.model or settings.chat_model
        cache = episodes.StepCache(settings.derived_dir / episodes.CACHE_FILE)
        if args.status:
            print(json.dumps(episodes.counts(con) | {"cached_steps": len(cache), "generator": episodes.generator_id(model),
                                                     "pending": len(episodes.pending(con, episodes.generator_id(model), _now(), args.quiet_minutes))},
                             ensure_ascii=False))
            return 0
        if args.restore:
            print(json.dumps({"restored": episodes.restore(con, cache, model)}))
            return 0
        if args.engine == "openai":  # ds4-server など OpenAI 形式のサーバー（モデルの比べ直し用）
            from .batch.llm import OpenAIChat

            llm = OpenAIChat(args.url, model)
        else:
            llm = OllamaChat(settings.ollama_url, model, num_ctx=episodes.NUM_CTX)

        def show(target, out) -> None:
            if args.print:
                print(json.dumps({"session_id": target.session_id} | out, ensure_ascii=False), flush=True)
            else:
                print(f"{_now():%H:%M:%S} {target.session_id} {out.get('title', '')}", file=sys.stderr, flush=True)

        stats = episodes.run(con, llm, cache, quiet_minutes=args.quiet_minutes, limit=args.limit,
                             max_seconds=args.max_minutes * 60 if args.max_minutes else None, session_ids=args.session or None, on_done=show)
        print(json.dumps(asdict(stats), ensure_ascii=False))
        return 1 if stats.errors and not stats.written else 0
    finally:
        con.close()


def _cmd_topics(settings: Settings, args: argparse.Namespace) -> int:
    """会話の対象（§5.6、段階 R2）を要約から取り出し、同じものをまとめる。キャッシュにあるものは LLM を呼ばない。"""
    from . import episodes, topics
    from .batch.llm import OllamaChat
    from .embed import OllamaEmbedder
    from .store import connect

    con = connect(settings.db_path)
    try:
        model = args.model or settings.chat_model
        cache = episodes.StepCache(settings.derived_dir / topics.CACHE_FILE)
        if args.status:
            print(json.dumps(topics.counts(con) | {"cached_steps": len(cache), "generator": topics.generator_id(model)}, ensure_ascii=False))
            return 0
        if args.build:
            print(json.dumps({"topics": topics.build(con, cache, model)}))
            return 0
        llm = OllamaChat(settings.ollama_url, model, num_ctx=topics.NUM_CTX)
        embedder = None if args.no_merge else OllamaEmbedder(settings.ollama_url, settings.embed_model)

        def show(session_id, out) -> None:
            names = ", ".join(t["name"] for t in out)
            print(f"{_now():%H:%M:%S} {session_id} {names}", file=sys.stderr, flush=True)

        stats = topics.run(con, llm, embedder, cache, max_seconds=args.max_minutes * 60 if args.max_minutes else None,
                           limit=args.limit, on_done=show)
        print(json.dumps(asdict(stats), ensure_ascii=False))
        return 1 if stats.errors and not (stats.extracted or stats.judged) else 0
    finally:
        con.close()


def _cmd_claims(settings: Settings, args: argparse.Namespace) -> int:
    """記述（§5.6、段階 R3）の表を、要約・ノート・事実から作り直す（LLM は使わない）。"""
    from . import claims
    from .store import connect

    con = connect(settings.db_path)
    try:
        if not args.status:
            from . import digest, episodes, links

            stats = claims.Stats()
            claims.build(con, stats, episodes.StepCache(settings.derived_dir / digest.CACHE_FILE))
            # 置き換えの判定（キャッシュ）を、作り直した記述に当て直す（LLM は使わない）
            links.apply(con, episodes.StepCache(settings.derived_dir / links.CACHE_FILE), review_cache=_review_cache(settings))
            print(json.dumps(asdict(stats), ensure_ascii=False), file=sys.stderr)
        print(json.dumps(claims.counts(con) | {"generator": claims.GENERATOR}, ensure_ascii=False))
        return 0
    finally:
        con.close()


def _hhmm(value: str) -> str:
    """argparse 用：HH:MM の形か確かめる。"""
    try:
        hour, minute = (int(x) for x in value.split(":", 1))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("HH:MM で書く") from exc
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise argparse.ArgumentTypeError("HH:MM で書く")
    return value


def _until_today(hhmm: str):
    """HH:MM を、今日のその時刻（ローカル）にする。"""
    hour, minute = (int(x) for x in hhmm.split(":", 1))
    return _now().replace(hour=hour, minute=minute, second=0, microsecond=0)


def _cmd_digest(settings: Settings, args: argparse.Namespace) -> int:
    """会話の要約と記述を Claude で作る（§5.6）。キャッシュにある会話は呼ばない。終わったら対象と記述の表を作り直さない（別の段）。"""
    from . import digest, episodes
    from .store import connect

    con = connect(settings.db_path)
    try:
        cache = episodes.StepCache(settings.derived_dir / digest.CACHE_FILE)
        if args.restore:
            print(json.dumps({"restored": digest.restore(con, cache, args.model)}))
            return 0
        if args.backend == "gateway":
            backend = digest.GatewayBackend(settings.llm_gateway_url, settings.llm_gateway_key_file, args.model)
        else:
            backend = digest.CliBackend(settings.claude_token_files, settings.claude_config_dir, args.model)

        def show(session_id, out) -> None:
            print(f"{_now():%H:%M:%S} {session_id} {out['summary'].get('title', '')}", file=sys.stderr, flush=True)

        until = _until_today(args.until) if args.until else None
        stats = digest.run(con, backend, cache, quiet_minutes=args.quiet_minutes, limit=args.limit,
                           max_seconds=args.max_minutes * 60 if args.max_minutes else None, session_ids=args.session or None,
                           workers=args.workers, on_done=show, mempalace=args.mempalace, until=until)
        for failed_id, reason in stats.failure_reasons.items():
            print(f"{_now():%H:%M:%S} 失敗 {failed_id}: {reason}", file=sys.stderr, flush=True)
        print(json.dumps(asdict(stats), ensure_ascii=False))
        return 1 if stats.errors and not stats.written else 0
    finally:
        con.close()


def _cmd_links(settings: Settings, args: argparse.Namespace) -> int:
    """記述の置き換え（§5.6、段階 R4）。候補の組を作り、Claude で判定して、古い記述を閉じる。キャッシュにある組は呼ばない。"""
    from . import digest, episodes, links
    from .embed import OllamaEmbedder
    from .store import connect

    con = connect(settings.db_path)
    try:
        cache = episodes.StepCache(settings.derived_dir / links.CACHE_FILE)
        if args.status:
            print(json.dumps(links.counts(con) | {"cached": len(cache), "generator": links.generator_id(args.model)}, ensure_ascii=False))
            return 0
        if args.apply:
            print(json.dumps(asdict(links.apply(con, cache, args.model, review_cache=_review_cache(settings))), ensure_ascii=False))
            return 0
        if args.backend == "gateway":
            backend = digest.GatewayBackend(settings.llm_gateway_url, settings.llm_gateway_key_file, args.model)
        else:
            backend = digest.CliBackend(settings.claude_token_files, settings.claude_config_dir, args.model)

        def show(row) -> None:
            print(f"{_now():%H:%M:%S} {row['output']['relation']} {row['output']['confidence']:.2f}", file=sys.stderr, flush=True)

        stats = links.run(con, backend, OllamaEmbedder(settings.ollama_url, settings.embed_model), cache,
                          max_seconds=args.max_minutes * 60 if args.max_minutes else None, workers=args.workers, on_done=show,
                          review_cache=_review_cache(settings))
        print(json.dumps(asdict(stats), ensure_ascii=False))
        return 1 if stats.errors and not stats.judged else 0
    finally:
        con.close()


def _review_cache(settings: Settings):
    """対象ごとの整理（§5.9 の R7）のキャッシュ。links.apply が当てる（review.ENABLED のときだけ）。"""
    from . import episodes, review

    return episodes.StepCache(settings.derived_dir / review.CACHE_FILE)


def _cmd_review(settings: Settings, args: argparse.Namespace) -> int:
    """対象ごとの整理（§5.9 の R7）。入力が変わった対象だけを Claude で読み、閉じる記述とまとめをキャッシュに置く。

    --show は、検査を通った閉じの案を JSON Lines で出す（評価用。LLM は呼ばない）。記述に当てるのは links.apply（ENABLED のとき）。
    """
    from . import digest, review
    from .store import connect

    con = connect(settings.db_path)
    try:
        cache = _review_cache(settings)
        if args.show:
            stats = review.Stats()
            for p in review.proposals(con, cache, args.model, stats):
                print(json.dumps(p, ensure_ascii=False))
            print(json.dumps({"rejected": stats.rejected, "enabled": review.ENABLED}, ensure_ascii=False), file=sys.stderr)
            return 0
        if args.backend == "gateway":
            backend = digest.GatewayBackend(settings.llm_gateway_url, settings.llm_gateway_key_file, args.model)
        else:
            backend = digest.CliBackend(settings.claude_token_files, settings.claude_config_dir, args.model)

        def show(name, out) -> None:
            print(f"{_now():%H:%M:%S} {name}: 閉じる案 {len(out['close'])}", file=sys.stderr, flush=True)

        stats = review.run(con, backend, cache, names=args.topic or None, limit=args.limit,
                           max_seconds=args.max_minutes * 60 if args.max_minutes else None, on_done=show)
        print(json.dumps(asdict(stats), ensure_ascii=False))
        return 1 if stats.errors and not stats.reviewed else 0
    finally:
        con.close()


def _cmd_daily(settings: Settings, args: argparse.Namespace) -> int:
    """日ごとのまとめ（§5.7）。その日の要約と記述から Claude が作る。入力が同じ日はキャッシュから戻す。"""
    from datetime import date

    from . import daily, digest, episodes
    from .store import connect

    con = connect(settings.db_path)
    try:
        cache = episodes.StepCache(settings.derived_dir / daily.CACHE_FILE)
        excludes = daily.read_excludes(settings.daily_exclude_path)
        if args.restore:
            print(json.dumps({"restored": daily.restore(con, cache, excludes, args.model)}))
            return 0
        if args.show:
            print(json.dumps(daily.get(con, args.show, excludes), ensure_ascii=False, indent=1))
            return 0
        days = args.date or daily.default_days(_now().date(), args.days)
        for d in days:
            date.fromisoformat(d)  # 形を確かめる
        if args.backend == "gateway":
            backend = digest.GatewayBackend(settings.llm_gateway_url, settings.llm_gateway_key_file, args.model)
        else:
            backend = digest.CliBackend(settings.claude_token_files, settings.claude_config_dir, args.model)

        def show(day, out) -> None:
            print(f"{_now():%H:%M:%S} {day} done={len(out['done'])} pending={len(out['pending'])} decisions={len(out['decisions'])}",
                  file=sys.stderr, flush=True)

        stats = daily.run(con, backend, cache, days, excludes,
                          max_seconds=args.max_minutes * 60 if args.max_minutes else None, on_done=show)
        for day, reason in stats.failure_reasons.items():
            print(f"{_now():%H:%M:%S} 失敗 {day}: {reason}", file=sys.stderr, flush=True)
        print(json.dumps(asdict(stats), ensure_ascii=False))
        return 1 if stats.errors and not stats.written else 0
    finally:
        con.close()


def _cmd_token(settings: Settings, args: argparse.Namespace) -> int:
    """用途を絞ったトークン（§8.2）。トークンは --out のファイルにだけ書き、画面には出さない。"""
    from . import tokens

    try:
        if args.token_command == "create":
            meta = tokens.create(settings.tokens_dir, args.name, [x.strip() for x in args.scope.split(",") if x.strip()],
                                 Path(args.out).expanduser())
            print(json.dumps(meta | {"out": str(Path(args.out).expanduser())}, ensure_ascii=False))
        elif args.token_command == "list":
            print(json.dumps(tokens.list_tokens(settings.tokens_dir), ensure_ascii=False))
        else:
            print(json.dumps({"revoked": tokens.revoke(settings.tokens_dir, args.name)}))
    except tokens.TokenError as exc:
        print(f"kioku token: {exc}", file=sys.stderr)
        return 2
    return 0


def _links_default_model() -> str:
    from .links import DEFAULT_MODEL

    return DEFAULT_MODEL


def _now():
    from datetime import datetime

    return datetime.now().astimezone()


def main(argv: list[str] | None = None) -> int:
    """CLI エントリポイント。"""
    parser = argparse.ArgumentParser(prog="kioku")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("ingest", help="元データを保管庫と索引に取り込む")
    p.add_argument("source", choices=["claude-code", "claude-ai", "claude-ai-zip", "mempalace"])
    p.add_argument("paths", nargs="*", help="claude-code: jsonl かディレクトリ（既定 ~/.claude/projects）/ claude-ai: conversations.json かディレクトリ")
    p.add_argument("--ui-db", default=str(DEFAULT_MEMPALACE_UI_DB), help="mempalace: mempalace_ui の ui.db")
    p.add_argument("--account", help="claude-ai: 自分のアカウント（uuid かメールアドレス）。他のアカウントの会話は取り込まない")
    p.add_argument("--entity-dict", action="append", help="mempalace: entity 辞書（YAML）。複数可。既定は KIOKU_ENTITY_DICTS")
    p = sub.add_parser("usage", help="MCP の使われ方の集計（ツール別・日別の回数、0 件の問い、検索のあとに結果を開いた割合）")
    p.add_argument("--days", type=int, help="直近の日数に絞る")
    p.add_argument("--eval-out", help="検索のあとに結果を開いた問いを、評価の叩き台（JSONL）として書き出す")
    p = sub.add_parser("search", help="語彙検索")
    p.add_argument("query")
    p.add_argument("--project")
    p.add_argument("--source")
    p.add_argument("--role")
    p.add_argument("--since")
    p.add_argument("--until")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--json", action="store_true")
    p.add_argument("--mode", choices=["auto", "lex", "sem", "hybrid"], default="auto",
                   help="auto: 意味検索の索引があれば hybrid、無ければ lex")
    p = sub.add_parser("embed", help="意味検索の索引（埋め込み）を作る。途中から再開できる")
    p.add_argument("--max-chunks", type=int, help="この件数まで埋め込んで止める（試験用）")
    p.add_argument("--rebuild", action="store_true", help="索引を捨てて最初から（モデルを替えるとき）")
    p = sub.add_parser("episodes", help="会話ごとの要約を作る（新しい順。キャッシュにある段は LLM を呼ばない）")
    p.add_argument("--limit", type=int, help="処理する会話の上限")
    p.add_argument("--max-minutes", type=float, help="この時間を過ぎたら次の会話に入らずに止める（続きは次の実行で）")
    p.add_argument("--session", action="append", help="この会話だけ（複数可。続いている会話も対象にする）")
    p.add_argument("--quiet-minutes", type=int, default=120, help="最後の発話からこの分数がたった会話だけを対象にする")
    p.add_argument("--model", help="使う LLM（既定は設定の chat_model）")
    p.add_argument("--print", action="store_true", help="できた要約を 1 行 1 件の JSON で出す")
    p.add_argument("--status", action="store_true", help="件数と、要約が要る会話の数だけ出す")
    p.add_argument("--restore", action="store_true", help="キャッシュから要約の表を作り直す（LLM は呼ばない）")
    p.add_argument("--engine", choices=["ollama", "openai"], default="ollama", help="LLM のサーバーの形式（openai は ds4-server など）")
    p.add_argument("--url", default="http://127.0.0.1:8000", help="--engine openai のサーバーの URL")
    p = sub.add_parser("topics", help="会話の対象を要約から取り出し、同じものをまとめる（キャッシュにあるものは LLM を呼ばない）")
    p.add_argument("--limit", type=int, help="取り出す会話の上限")
    p.add_argument("--max-minutes", type=float, help="この分数を過ぎたら止める（表はそこまでの分で作る）")
    p.add_argument("--model", help="使う LLM（既定は設定の chat_model）")
    p.add_argument("--no-merge", action="store_true", help="似た名前のまとめの判定をしない（埋め込みを使わない）")
    p.add_argument("--status", action="store_true", help="件数だけ出す")
    p.add_argument("--build", action="store_true", help="キャッシュから対象の表を作り直す（LLM も埋め込みも使わない）")
    p = sub.add_parser("digest", help="会話の要約と記述を Claude で作る（会話を丸ごと 1 回で読む。キャッシュにある会話は呼ばない）")
    p.add_argument("--backend", choices=["gateway", "cli"], default="cli",
                   help="gateway: LiteLLM 経由の API（全件の作り直し用）/ cli: claude -p をサブスクのトークンで（毎晩の分）")
    p.add_argument("--model", default="claude-sonnet-5-5", help="使うモデル")
    p.add_argument("--workers", type=int, default=1, help="同時に呼ぶ数（gateway で全件を作り直すとき）")
    p.add_argument("--limit", type=int, help="処理する会話の上限")
    p.add_argument("--max-minutes", type=float, help="この分数を過ぎたら新しい呼び出しを始めない（続きは次の実行で）")
    p.add_argument("--session", action="append", help="この会話だけ（複数可。続いている会話も対象にする）")
    p.add_argument("--quiet-minutes", type=int, default=120, help="最後の発話からこの分数がたった会話だけを対象にする")
    p.add_argument("--restore", action="store_true", help="キャッシュから要約の表を作り直す（LLM は呼ばない）")
    p.add_argument("--mempalace", action="store_true",
                   help="mempalace から移した会話と日誌を対象にする（mempalace-batch の日誌を除く。段階 R4.5）")
    p.add_argument("--until", type=_hhmm, help="今日のこの時刻（HH:MM）を過ぎたら新しい呼び出しを始めない")
    p = sub.add_parser("review", help="対象ごとの整理：古くなった記述とまとめを Claude で作る（§5.9 の R7。評価が済むまで記述には当てない）")
    p.add_argument("--backend", choices=("gateway", "cli"), default="cli",
                   help="gateway: LiteLLM 経由の API、cli: claude -p をサブスクのトークンで（毎晩の分）")
    p.add_argument("--model", default="claude-opus-5-5", help="使うモデル")
    p.add_argument("--topic", action="append", help="この対象だけ（複数可）")
    p.add_argument("--limit", type=int, help="処理する対象の上限（会話の多い順）")
    p.add_argument("--max-minutes", type=float, help="この分数を過ぎたら新しい呼び出しを始めない")
    p.add_argument("--show", action="store_true", help="検査を通った閉じの案を出す（LLM は呼ばない）")
    p = sub.add_parser("links", help="記述の置き換え（新しい記述が古い記述を閉じる）を、Claude で判定する")
    p.add_argument("--backend", choices=("gateway", "cli"), default="gateway",
                   help="gateway: LiteLLM 経由の API（全件の作り直し）、cli: claude -p をサブスクのトークンで（毎晩の分）")
    p.add_argument("--model", default=_links_default_model(), help="使うモデル")
    p.add_argument("--workers", type=int, default=1, help="同時に呼ぶ数")
    p.add_argument("--max-minutes", type=float, help="この分数を過ぎたら新しい呼び出しを始めない（続きは次の実行で。反映はそこまでの分で）")
    p.add_argument("--status", action="store_true", help="件数だけ出す")
    p.add_argument("--apply", action="store_true", help="キャッシュの判定を記述に当て直すだけ（LLM も埋め込みも使わない）")
    p = sub.add_parser("daily", help="日ごとのまとめ（やったこと・返事待ち・確認したい決定）を、その日の要約と記述から Claude で作る")
    p.add_argument("--backend", choices=("gateway", "cli"), default="cli",
                   help="gateway: LiteLLM 経由の API / cli: claude -p をサブスクのトークンで（毎晩の分）")
    p.add_argument("--model", default="claude-sonnet-5-5", help="使うモデル")
    p.add_argument("--date", action="append", help="この日だけ（YYYY-MM-DD、複数可）。既定は昨日から --days 日")
    p.add_argument("--days", type=int, default=3, help="昨日から遡って作る日数")
    p.add_argument("--max-minutes", type=float, help="この分数を過ぎたら新しい呼び出しを始めない")
    p.add_argument("--restore", action="store_true", help="キャッシュから daily 表を作り直す（LLM は呼ばない）")
    p.add_argument("--show", metavar="DATE", help="この日のまとめを JSON で出す（作らない）")
    t = sub.add_parser("token", help="用途を絞ったトークン（hibi など、ほかのサービス用）")
    ts = t.add_subparsers(dest="token_command", required=True)
    p = ts.add_parser("create", help="発行する。トークンは --out のファイル（0600）にだけ書く")
    p.add_argument("name")
    p.add_argument("--scope", required=True, help="read,correct のカンマ区切り")
    p.add_argument("--out", required=True, help="トークンを書くファイル（既にあれば断る）")
    ts.add_parser("list", help="名前と権限の一覧（トークンは出さない）")
    p = ts.add_parser("revoke", help="取り消す")
    p.add_argument("name")
    p = sub.add_parser("claims", help="記述（決定・未解決・分かったこと・出来事など）の表を、要約・ノート・事実から作り直す（LLM は使わない）")
    p.add_argument("--status", action="store_true", help="作り直さずに件数だけ出す")
    sub.add_parser("stats", help="件数")
    sub.add_parser("reindex", help="語彙索引を作り直す")
    p = sub.add_parser("rebuild", help="保管庫の台帳から索引（kioku.db）を新しいファイルに作り直す。保管庫は書き換えない")
    p.add_argument("--into", help="作る先（既定: kioku.db.rebuilt。既にあれば中止）")
    p.add_argument("--update", action="store_true",
                   help="既にある索引（既定: kioku.db）に、保管庫にあって索引に無い分だけを足す。サーバーを移すときの差分取り込み用")
    sub.add_parser("serve", help="HTTP サーバー（会話ログの受け口）を起動する")
    p = sub.add_parser("demo", help="公開用の架空のデモデータを新しい場所に作る（LLM は呼ばない。本番のデータ置き場には作らない）")
    p.add_argument("--home", default="./kioku-demo", help="作る場所（既定: ./kioku-demo）")
    p.add_argument("--port", type=int, default=8831, help="案内に出すポート（既定 8831）")
    p.add_argument("--force", action="store_true", help="既にある索引を作り直す")
    p = sub.add_parser("purge", help="他のアカウントの claude.ai の会話を保管庫と索引から取り除く（既定は件数だけ。--apply で実行）")
    p.add_argument("--keep-account", help="残す（自分の）アカウントの uuid")
    p.add_argument("--apply", action="store_true", help="実際に取り除く。サーバーを止めてから")
    p.add_argument("--reason", help="記録に残す理由")
    k = sub.add_parser("kg", help="mempalace から移した KG（移行の記録）を読む。書き込みは 2026-11-28 に外した（§5.4）")
    ks = k.add_subparsers(dest="kg_command", required=True)

    p = ks.add_parser("coverage", help="mempalace の事実が、出典の会話の記述に出てくるかを調べる（§5.9）")
    p.add_argument("--list", action="store_true", help="出てこない事実の一覧も出す")
    p = ks.add_parser("query", help="entity の事実を引く")
    p.add_argument("entity")
    p.add_argument("--as-of")
    p.add_argument("--include-retracted", action="store_true")
    ks.add_parser("pending", help="書き込みで初めて現れた entity と述語（週次レビュー用）")
    p = ks.add_parser("events", help="追記ログの末尾")
    p.add_argument("-n", type=int, default=20)
    p = sub.add_parser("eval", help="問いと正解のセッションから、検索方式ごとの再現率を測る")
    p.add_argument("cases", help="問いの JSONL（docs/design.md §9、evaluation.py の先頭を参照）")
    p.add_argument("--modes", default="lex,sem,hybrid", help="lex,sem,hybrid,mempalace のカンマ区切り")
    p.add_argument("--ui-db", default=str(DEFAULT_MEMPALACE_UI_DB), help="mempalace の結果をセッションに直すための ui.db")
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true", help="外れた問いも表示する")
    p = sub.add_parser("eval-gen", help="評価の問いの叩き台を、ローカル LLM が会話から作る")
    p.add_argument("--sentences", type=int, default=30, help="うろ覚えの文の問いの数")
    p.add_argument("--keywords", type=int, default=20, help="キーワードの問いの数")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--model", default=DEFAULT_CHAT_MODEL)
    p.add_argument("--out", default="eval-cases.jsonl")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    commands = {"ingest": _cmd_ingest, "search": _cmd_search, "stats": _cmd_stats, "reindex": _cmd_reindex, "rebuild": _cmd_rebuild,
                "serve": _cmd_serve, "demo": _cmd_demo, "embed": _cmd_embed, "eval": _cmd_eval, "eval-gen": _cmd_eval_gen,
                "kg": _cmd_kg, "purge": _cmd_purge, "usage": _cmd_usage,
                "episodes": _cmd_episodes, "topics": _cmd_topics, "claims": _cmd_claims,
                "digest": _cmd_digest, "links": _cmd_links, "review": _cmd_review, "daily": _cmd_daily, "token": _cmd_token}
    return commands[args.command](settings, args)
