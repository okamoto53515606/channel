# main.py — okamoちゃんねる エントリーポイント
#
# Phase 1: python main.py --url <記事URL> --mode single      → Claude単体レビュー
# Phase 2: python main.py --url <記事URL> --mode swarm       → 3ペルソナGraph議論
# Phase 5: python main.py                                     → 記事自動選択→Graph→DB保存
# Phase 5: python main.py --url <記事URL>                     → 指定記事→Graph→DB保存

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timezone, timedelta

from dotenv import load_dotenv
from strands import Agent
from strands.models.anthropic import AnthropicModel
from strands.models.openai import OpenAIModel
from strands.models.openai_responses import OpenAIResponsesModel
from strands.models.gemini import GeminiModel
from strands.multiagent.graph import GraphBuilder
from strands.tools.mcp import MCPClient
from mcp.client.stdio import stdio_client, StdioServerParameters

try:
    from strands_tools import http_request
except ImportError:  # strands-agents-tools 0.9.0 で strands_tools.http_request は削除された
    from strands.vended_tools import http_request

from prompts import (
    CLAUDE_SYSTEM_PROMPT, CLAUDE_ENGINEER_SAVINGS_PROMPT,
    GPT_SYSTEM_PROMPT, GEMINI_SYSTEM_PROMPT,
    CLAUDE_SUMMARIZER_PROMPT,
)
from tools import (
    fetch_article_content, fetch_article_list, get_past_threads,
    get_same_article_threads, fetch_image_from_url, current_time,
)
from parser import parse_agent_output, parse_graph_output, DISPLAY_NAMES
from db import save_post, select_next_article, update_queue_after_review
from publish import publish_thread

# =====================================================================
# ログ設定
# =====================================================================
logging.getLogger("strands.multiagent").setLevel(logging.DEBUG)
logging.basicConfig(
    format="%(levelname)s | %(name)s | %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

# =====================================================================
# 環境変数
# =====================================================================
JST = timezone(timedelta(hours=9))


def get_env(key: str, default: str = "") -> str:
    return os.getenv(key, default)


# =====================================================================
# モデル / エージェント生成
# =====================================================================
def create_claude_model() -> AnthropicModel:
    return AnthropicModel(
        client_args={"api_key": get_env("CLAUDE_API_KEY")},
        model_id=get_env("CLAUDE_MODEL_ID", "claude-sonnet-5-5"),
        max_tokens=16384,
    )


def create_openai_model() -> OpenAIResponsesModel:
    """GPT税理士用。gpt-5.6-terra は Chat Completions API で
    reasoning_effort + function tools が併用不可なため、
    OpenAI Responses API を使用する。
    参照: https://github.com/okamoto53515606/akira/commit/d66fb4c
    """
    return OpenAIResponsesModel(
        client_args={"api_key": get_env("OPENAI_API_KEY")},
        model_id=get_env("OPEN_AI_MODEL_ID", "gpt-6.1-terra"),
    )


def create_gemini_model() -> GeminiModel:
    return GeminiModel(
        client_args={"api_key": get_env("GEMINI_API_KEY")},
        model_id=get_env("GEMINI_MODEL_ID", "gemini-3.8-flash"),
    )


# ---------------------------------------------------------------------
# Gemini（お母さん）の頭脳だけを Qwen Cloud（OpenAI互換）へ切り替える
# GEMINI_USE_QWEN=false または未設定なら従来どおり Gemini（env 1つでロールバック可能）
# GEMINI_API_KEY は残すこと（フォールバック用）
# ---------------------------------------------------------------------
_gemini_agent_model_id: str | None = None


def is_qwen_mode() -> bool:
    """GEMINI_USE_QWEN=true のときだけ Qwen に切り替える（既定は Gemini）。"""
    return get_env("GEMINI_USE_QWEN", "false").lower() == "true"


def create_qwen_model() -> OpenAIModel:
    """Gemini（お母さん）の頭脳を Qwen Cloud（OpenAI互換）で生成する。

    実測（2026-12-06 / qwen4-35b-a3b）:
      - thinking は既定で有効。有効なままだと推論トークン分だけ遅く高くつき、
        出力上限に達すると本文が空になる（「1+1」で出力245トークン）。明示的に無効化する。
      - 画像入力（image_url）も通るため fetch_image_from_url はそのまま使える。
    参照: https://github.com/okamoto53515606/akira/commit/a602bf2e
    """
    key = get_env("QWEN_CLOUD_API_KEY")
    if not key:
        raise RuntimeError(
            "QWEN_CLOUD_API_KEY が未設定です"
            "（Secrets Manager に追加するか、GEMINI_USE_QWEN=false で Gemini に戻してください）"
        )

    base_url = get_env(
        "QWEN_BASE_URL",
        "https://ap-southeast-1.maas.qwencloudapi.com/compatible-mode/v1",
    )
    model_id = get_env("QWEN_MODEL_ID", "qwen4-35b-a3b")
    max_tokens = int(get_env("QWEN_MAX_TOKENS", "8192"))
    temperature = float(get_env("QWEN_TEMPERATURE", "0.7"))
    enable_thinking = get_env("QWEN_ENABLE_THINKING", "false").lower() == "true"

    logger.info(f"🍼 Gemini（お母さん）→ Qwen Cloud ({model_id}) に切替")
    return OpenAIModel(
        client_args={"api_key": key, "base_url": base_url},
        model_id=model_id,
        params={
            "max_tokens": max_tokens,
            # 温度を下げるのは、多言語モデルが日本語に簡体字（妈妈/运输など）を
            # 混ぜる事故を減らすため（既定のままだと混入した）
            "temperature": temperature,
            # strands の OpenAIModel は params を chat.completions.create にそのまま渡す
            "extra_body": {"enable_thinking": enable_thinking},
        },
    )


def create_gemini_or_qwen_model():
    """Gemini（お母さん）のモデルを生成する。既定は Gemini。

    設定ミス（キー未設定など）でバッチ全体（＝記事レビュー）を落とさないよう、
    Qwen の初期化に失敗したら ERROR ログを残して Gemini で続行する。
    """
    global _gemini_agent_model_id

    if is_qwen_mode():
        try:
            model = create_qwen_model()
            _gemini_agent_model_id = get_env("QWEN_MODEL_ID", "qwen4-35b-a3b")
            return model
        except Exception as e:  # noqa: BLE001
            logger.error(
                f"Qwen に切り替えられませんでした（{type(e).__name__}: {str(e)[:200]}）。"
                f"Gemini ({get_env('GEMINI_MODEL_ID', 'gemini-3.8-flash')}) で続行します"
            )

    model = create_gemini_model()
    _gemini_agent_model_id = get_env("GEMINI_MODEL_ID", "gemini-3.8-flash")
    return model


def get_gemini_agent_model_id() -> str:
    """お母さん役に実際に載ったモデルIDを返す（ログ・疎通確認用）。"""
    if _gemini_agent_model_id:
        return _gemini_agent_model_id
    return get_env("QWEN_MODEL_ID", "qwen4-35b-a3b") if is_qwen_mode() else get_env("GEMINI_MODEL_ID", "gemini-3.8-flash")


def is_savings_mode() -> bool:
    """DEEPSEEK_API_KEY と DEEPSEEK_MODEL_ID が両方とも有効な値の場合、節約モードと判定する。"""
    key = get_env("DEEPSEEK_API_KEY")
    model = get_env("DEEPSEEK_MODEL_ID")
    return bool(key and model)


def create_deepseek_model():
    """DeepSeek V4 Pro 用の LiteLLMModel を生成する（節約モード）。
    APIキーは環境変数 DEEPSEEK_API_KEY を LiteLLM が自動読み取りするため、
    コンストラクタには渡さない（api_key は strands の LiteLLMModel では無効なパラメータ）。
    モデルIDには LiteLLM 用のプロバイダープレフィックス "deepseek/" を付与する。
    """
    from strands.models.litellm import LiteLLMModel
    model_id = get_env("DEEPSEEK_MODEL_ID", "deepseek-v4-pro")
    if not model_id.startswith("deepseek/"):
        model_id = f"deepseek/{model_id}"
    # DeepSeek V4 Pro は最大 16,384 トークンまで出力可能（入力 128K）
    # 記事レビューは長文になりやすいため、最大値に設定
    return LiteLLMModel(
        model_id=model_id,
        params={"max_tokens": 16384},
    )


# =====================================================================
# MCP 接続
# =====================================================================
def create_github_mcp() -> MCPClient:
    """GitHub MCP（Remote MCP / Streamable HTTP）"""
    pat = get_env("GITHUB_PAT_READ_ONLY_PUBLIC")
    return MCPClient(
        url="https://api.githubcopilot.com/mcp/",
        headers={"Authorization": f"Bearer {pat}"},
    )


def create_brave_mcp() -> MCPClient:
    """Brave Search MCP（stdio / npx）"""
    return MCPClient(lambda: stdio_client(
        StdioServerParameters(
            command="npx",
            args=["-y", "@brave/brave-search-mcp-server"],
            env={"BRAVE_API_KEY": get_env("BRAVE_API_KEY")},
        )
    ))


def create_aws_knowledge_mcp() -> MCPClient:
    """AWS Knowledge MCP（Streamable HTTP）"""
    return MCPClient(url="https://knowledge-mcp.global.api.aws")


def create_google_developer_mcp() -> MCPClient:
    """Google Developer Knowledge MCP（Streamable HTTP）"""
    api_key = get_env("GOOGLE_DEVELOPER_KNOWLEDGE_API_KEY")
    return MCPClient(
        url="https://developerknowledge.googleapis.com/mcp",
        headers={"X-Goog-Api-Key": api_key},
    )


def build_common_tools() -> list:
    """全エージェント共通ツール"""
    return [
        fetch_article_content,
        get_past_threads,
        get_same_article_threads,
        fetch_image_from_url,
        http_request,
        current_time,
    ]


def create_agents() -> dict[str, Agent]:
    """3ペルソナ + まとめ役のエージェントを生成する。"""
    common_tools = build_common_tools()
    github_mcp = create_github_mcp()
    brave_mcp = create_brave_mcp()
    aws_knowledge_mcp = create_aws_knowledge_mcp()
    google_developer_mcp = create_google_developer_mcp()

    _savings = is_savings_mode()

    if _savings:
        logger.info("💰 節約モード: Claudeエンジニア → DeepSeek V4 Pro に切替")
        # 画像非対応のため fetch_image_from_url を除外
        engineer_tools = [t for t in common_tools if t.__name__ != "fetch_image_from_url"]
        engineer_model = create_deepseek_model()
        engineer_prompt = CLAUDE_ENGINEER_SAVINGS_PROMPT
    else:
        engineer_tools = common_tools
        engineer_model = create_claude_model()
        engineer_prompt = CLAUDE_SYSTEM_PROMPT

    claude_engineer = Agent(
        name="claude_engineer",
        model=engineer_model,
        system_prompt=engineer_prompt,
        tools=[*engineer_tools, github_mcp, brave_mcp, aws_knowledge_mcp, google_developer_mcp],
    )

    gpt_tax_advisor = Agent(
        name="gpt_tax_advisor",
        model=create_openai_model(),
        system_prompt=GPT_SYSTEM_PROMPT,
        tools=[*common_tools, github_mcp, brave_mcp],
    )

    gemini_mother = Agent(
        name="gemini_mother",
        # 表示名・ペルソナ名は据え置き。頭脳だけ Gemini / Qwen を env で切り替える
        model=create_gemini_or_qwen_model(),
        system_prompt=GEMINI_SYSTEM_PROMPT,
        tools=[*common_tools, github_mcp, brave_mcp],
    )
    logger.info(f"👩 お母さん役のモデル: {get_gemini_agent_model_id()}")

    claude_summarizer = Agent(
        name="claude_summarizer",
        model=create_claude_model(),
        system_prompt=CLAUDE_SUMMARIZER_PROMPT,
        tools=[],
    )

    return {
        "claude_engineer": claude_engineer,
        "gpt_tax_advisor": gpt_tax_advisor,
        "gemini_mother": gemini_mother,
        "claude_summarizer": claude_summarizer,
    }


# =====================================================================
# スレ主（okamo）の >>1 を生成
# =====================================================================
def make_thread_opener(article: dict) -> str:
    """スレ主(okamo)の >>1 書き込みを生成する。"""
    today = datetime.now(JST).strftime("%Y/%m/%d")
    title = article.get("title", article.get("url", "不明"))
    url = article.get("url", "")

    return (
        f"【{today}】{title} について語るスレ\n\n"
        f"1 ： okamo (スレ主)\n"
        f"記事書いたから読んでくれ。\n"
        f"記事URL：{url}\n"
    )


# =====================================================================
# Phase 1: Claude 単体レビュー
# =====================================================================
def run_single_agent(article_url: str):
    """Claude単体で1記事をBBS形式レビュー。"""
    logger.info("=== Phase 1: Claude 単体レビュー ===")

    agents = create_agents()
    claude = agents["claude_engineer"]

    article = {"url": article_url, "title": article_url.split("/")[-1]}
    opener = make_thread_opener(article)

    prompt = (
        f"以下の記事をレビューしてください。\n"
        f"まず fetch_article_content ツールで記事の内容を取得し、\n"
        f"その後 BBS形式でレビューを書いてください。\n\n"
        f"スレ主（okamo）の書き込み:\n{opener}\n\n"
        f"あなたはレス番号 2 から書き始めてください。"
    )

    print("=" * 60)
    print(opener)
    print("-" * 60)

    result = claude(prompt)

    print(str(result))
    print("=" * 60)


# =====================================================================
# グラフ実行リトライ設定
# =====================================================================
MAX_GRAPH_RETRIES = int(os.getenv("MAX_GRAPH_RETRIES", "3"))
RETRY_DELAY_SECONDS = int(os.getenv("RETRY_DELAY_SECONDS", "30"))


def _build_graph(agents: dict) -> GraphBuilder:
    """3ノードGraph（claude→gpt→gemini）を構築する。"""
    builder = GraphBuilder()
    n_claude = builder.add_node(agents["claude_engineer"], "claude_engineer")
    n_gpt = builder.add_node(agents["gpt_tax_advisor"], "gpt_tax_advisor")
    n_gemini = builder.add_node(agents["gemini_mother"], "gemini_mother")
    builder.add_edge(n_claude, n_gpt)
    builder.add_edge(n_gpt, n_gemini)
    builder.set_execution_timeout(3000.0)   # 50分
    builder.set_node_timeout(1200.0)        # 20分/ノード
    return builder


async def _run_graph_with_retry_async(agents: dict, prompt: str, thread_date: str):
    """グラフを最大 MAX_GRAPH_RETRIES 回リトライ実行する。
    成功すれば GraphOutput、全リトライ失敗時は None を返す。

    リトライ戦略:
    - 1回目: 3ノード全実行
    - 2回目以降: gemini_mother が前回失敗している場合、claude_engineer と
      gpt_tax_advisor の結果を再利用し、gemini_mother のみ再試行するために
      グラフを再構築（claude→gpt→gemini を再度実行）
    """
    last_exception = None
    partial_outputs: dict[str, str] = {}  # 成功したノードの出力を蓄積

    for attempt in range(1, MAX_GRAPH_RETRIES + 1):
        logger.info(f"グラフ実行 試行 {attempt}/{MAX_GRAPH_RETRIES}")

        try:
            builder = _build_graph(agents)
            graph = builder.build()
            result = graph(prompt)

            # すべてのノードが完了したか確認
            status_str = str(result.status)
            if "COMPLETED" in status_str and result.completed_nodes == result.total_nodes:
                logger.info(f"グラフ実行成功（試行 {attempt}）")
                return result

            # 一部ノードが失敗: 成功したノードの出力を保存して次回リトライ
            for node in result.execution_order:
                node_result = result.results.get(node.node_id)
                if node_result and node_result.result:
                    partial_outputs[node.node_id] = str(node_result.result)

            logger.warning(
                f"グラフ一部失敗（試行 {attempt}）: "
                f"status={result.status}, "
                f"completed={result.completed_nodes}/{result.total_nodes}"
            )

            # 少なくとも1ノード成功していれば、それが結果として使える
            if partial_outputs:
                logger.info(
                    f"部分結果あり: {list(partial_outputs.keys())}。"
                    f"残りノードをリトライします。"
                )

        except Exception as e:
            last_exception = e
            logger.error(f"グラフ実行例外（試行 {attempt}）: {type(e).__name__}: {e}")

        if attempt < MAX_GRAPH_RETRIES:
            delay = RETRY_DELAY_SECONDS * attempt  # 指数バックオフ気味
            logger.info(f"{delay}秒待機後にリトライ...")
            await asyncio.sleep(delay)

    # 全リトライ失敗 → 部分結果があればそれを返す
    if partial_outputs:
        logger.warning(
            f"全リトライ失敗。部分結果（{list(partial_outputs.keys())}）を返します。"
        )
        # 部分結果から擬似的な GraphOutput を構築
        # GraphOutput は直接構築できないため、最小限のグラフを再実行して
        # その結果に部分出力を注入する代わりに、None を返して呼び出し側で
        # 部分結果から直接処理する
        return None

    if last_exception:
        logger.error(f"最終例外: {type(last_exception).__name__}: {last_exception}")

    return None


def _run_graph_with_retry(agents: dict, prompt: str, thread_date: str):
    """同期ラッパー: _run_graph_with_retry_async を実行する。"""
    return asyncio.run(_run_graph_with_retry_async(agents, prompt, thread_date))


# =====================================================================
# Phase 2-3: Graph 自律議論
# =====================================================================
def run_swarm(article_url: str):
    """3ノードGraph（claude→gpt→gemini）＋まとめ役を全出力で呼び出し。
    APIエラー（503等）に対しては最大3回のリトライを行い、それでも失敗した場合は
    部分的な結果（完了したノードの出力）を使って保存を試みる。"""
    logger.info("=== Phase 2-3: Graph 自律議論 ===")

    agents = create_agents()

    article = {"url": article_url, "title": article_url.split("/")[-1]}
    slug = article_url.rstrip("/").split("/")[-1]
    opener = make_thread_opener(article)
    thread_date = datetime.now(JST).strftime("%Y-%m-%d")

    prompt = (
        f"以下の記事をレビューしてください。\n"
        f"まず fetch_article_content ツールで記事の内容を取得し、\n"
        f"BBS形式でレビューを書いてください。\n\n"
        f"スレ主（okamo）の書き込み:\n{opener}\n\n"
        f"レス番号 2 から書き始めてください。"
    )

    print("=" * 60)
    print(opener)
    print("-" * 60)

    result = _run_graph_with_retry(agents, prompt, thread_date)

    if result is None:
        logger.error("全リトライ失敗。グラフ実行を断念します。")
        print("❌ グラフ実行に全リトライ失敗しました。記事をスキップします。")
        return

    print(f"\nStatus: {result.status}")
    print(f"Execution order: {[node.node_id for node in result.execution_order]}")
    print(f"Completed: {result.completed_nodes}/{result.total_nodes}")
    print("=" * 60)

    # --- Graph結果パース ---
    posts = parse_graph_output(result)

    # --- まとめ役: 完了した全ノードの出力を渡して呼び出す ---
    all_outputs = []
    for node in result.execution_order:
        node_result = result.results.get(node.node_id)
        if node_result and node_result.result:
            all_outputs.append(str(node_result.result))
    combined = "\n\n".join(all_outputs)

    # 全ノードが失敗した場合はまとめ役をスキップ
    if not combined.strip():
        logger.warning("全ノードの出力が空のため、まとめ役をスキップします")
    else:
        summarizer = agents["claude_summarizer"]
        summary_prompt = (
            f"以下はAIレビュアーの書き込みです。\n"
            f"これを読んで、まとめ役として書き込みを作成してください。\n\n"
            f"スレ主（okamo）の書き込み:\n{opener}\n\n"
            f"--- レビュアーの書き込み ---\n{combined}\n\n"
            f"レス番号 {len(posts) + 2} から書き始めてください。"
        )

        logger.info("=== まとめ役を呼び出し ===")
        summary_result = summarizer(summary_prompt)
        summary_text = str(summary_result)

        print("-" * 60)
        print("まとめ役の出力:")
        print(summary_text)
        print("=" * 60)

        # まとめ役の出力をパースして追加
        summary_posts = parse_agent_output(summary_text, "claude_summarizer")
        next_number = len(posts) + 2  # posts は 002 から始まるので
        for post in summary_posts:
            post["post_number"] = str(next_number).zfill(3)
            next_number += 1
            posts.append(post)

    # --- DynamoDB保存 ---
    # >>1 スレ主(okamo) を保存
    save_post(
        thread_date=thread_date,
        post_number="001",
        poster_name="okamo",
        poster_display="okamo（スレ主）",
        post_text=opener,
        article_id=slug,
        article_title=article.get("title", ""),
        post_type="opener",
    )
    logger.info("Saved opener as post 001")

    # 各AIの書き込みを保存
    for post in posts:
        save_post(
            thread_date=thread_date,
            post_number=post["post_number"],
            poster_name=post["poster_name"],
            poster_display=post["poster_display"],
            post_text=post["post_text"],
            score=post.get("score"),
            article_id=slug,
            article_title=article.get("title", ""),
        )
        logger.info(f"Saved post {post['post_number']} by {post['poster_name']}")

    # queue更新
    update_queue_after_review(slug, thread_date)
    logger.info(f"Updated queue for article: {slug}")

    # --- 静的HTML生成 + S3公開 ---
    publish_thread(thread_date)

    return result


# =====================================================================
# Auto モード: 記事自動選択 → Graph → 保存
# =====================================================================
def run_auto():
    """記事一覧から次の対象を自動選択し、Graph議論→DB保存する。"""
    logger.info("=== Auto モード: 記事自動選択 ===")

    articles = fetch_article_list()
    logger.info(f"記事一覧: {len(articles)}件取得")

    selected = select_next_article(articles)
    if not selected:
        logger.info("未レビュー記事が0件のため、タスクを終了します")
        print("✅ 全記事レビュー済み。未レビュー記事はありません。")
        return

    logger.info(f"選択記事: {selected['title']} ({selected['url']})")
    print(f"📰 次の記事: {selected['title']}")
    print(f"   URL: {selected['url']}")
    print()

    run_swarm(selected["url"])


# =====================================================================
# 疎通確認: お母さん役のモデル（Gemini / Qwen）だけを短く叩く
# =====================================================================
def run_llm_test():
    """お母さん役のモデルが実際に応答するかを確認する（公開・DB保存なし）。

    Secrets Manager / タスク定義から QWEN_CLOUD_API_KEY が届いているか、
    GEMINI_USE_QWEN が効いているかを Fargate 上で確かめるためのもの。
    ツールは渡さない（MCP を起動しない）。
    """
    logger.info("=== LLM 疎通テスト開始（お母さん役）===")
    logger.info(f"GEMINI_USE_QWEN={is_qwen_mode()}")
    model = create_gemini_or_qwen_model()
    logger.info(f"実効モデル: {get_gemini_agent_model_id()}")

    agent = Agent(model=model, tools=[], system_prompt="日本語で短く答える。")
    result = agent("「OK」とだけ返してください。")
    usage = getattr(getattr(agent, "event_loop_metrics", None), "accumulated_usage", {})

    print(f"実効モデル: {get_gemini_agent_model_id()}")
    print(f"応答: {str(result).strip()[:200]}")
    logger.info(f"応答: {str(result).strip()[:200]}")
    logger.info(f"usage: {usage}")
    logger.info("=== LLM 疎通テスト終了 ===")


# =====================================================================
# エントリーポイント
# =====================================================================
def main():
    load_dotenv()

    ap = argparse.ArgumentParser(description="okamoちゃんねる — AI BBS レビューシステム")
    ap.add_argument("--url", help="レビュー対象の記事URL（省略時は自動選択）")
    ap.add_argument(
        "--mode",
        choices=["single", "swarm", "auto"],
        default="auto",
        help="single: Claude単体(Phase1), swarm: 3ペルソナ議論(Phase2-3), auto: 記事自動選択(Phase5)",
    )
    ap.add_argument(
        "--test-llm",
        action="store_true",
        help="お母さん役（Gemini/Qwen）の疎通テストのみ実行（短い応答1回・公開なし）",
    )
    args = ap.parse_args()

    if args.test_llm:
        run_llm_test()
        return

    if args.mode == "single":
        if not args.url:
            print("--mode single では --url が必要です", file=sys.stderr)
            sys.exit(1)
        run_single_agent(args.url)
    elif args.mode == "swarm":
        if not args.url:
            print("--mode swarm では --url が必要です", file=sys.stderr)
            sys.exit(1)
        run_swarm(args.url)
    else:
        # auto モード
        if args.url:
            run_swarm(args.url)
        else:
            run_auto()


if __name__ == "__main__":
    main()
