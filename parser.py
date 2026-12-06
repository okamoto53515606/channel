# parser.py — AI出力のパース

import logging
import re

logger = logging.getLogger(__name__)

# poster_name → poster_display のマッピング
DISPLAY_NAMES = {
    "claude_engineer": "クロード（辛口エンジニア）",
    "gpt_tax_advisor": "GPT（税理士）",
    "gemini_mother": "Gemini（お母さん）",
    "claude_summarizer": "まとめ役",
}

# 多言語モデル（Qwen）が日本語に簡体字・中国語語彙を混ぜる事故の救済。
# 中国語専用の語だけを対象にし、日本語でも使う字（没・愛など）は触らない。
_ZH_TO_JA = {
    "妈妈": "お母さん",
    "运输": "運輸",
    "的时候": "のとき",
    "时候": "とき",
    "这样": "こういう",
    "这么": "こんな",
    "这里": "ここ",
    "这个": "この",
    "这些": "これら",
    "一样": "同じ",
    "我们": "私たち",
    "你们": "あなたたち",
    "他们": "彼ら",
    "问题": "問題",
    "时间": "時間",
    "东西": "もの",
    "觉得": "思う",
    "还是": "やはり",
    "因为": "なぜなら",
    "所以": "だから",
    "但是": "でも",
    "真的": "本当に",
    "非常": "とても",
    "谢谢": "ありがとう",
    "喜欢": "好き",
    "可爱": "かわいい",
    "知道": "分かる",
}


def normalize_language(text: str) -> str:
    """中国語（簡体字）の語彙を日本語に置換する。置換があれば警告ログを残す。"""
    replaced = []
    for zh in sorted(_ZH_TO_JA, key=len, reverse=True):
        if zh in text:
            replaced.append(f"{zh}->{_ZH_TO_JA[zh]}")
            text = text.replace(zh, _ZH_TO_JA[zh])
    if replaced:
        logger.warning(f"中国語語彙を日本語に補正: {', '.join(replaced)}")
    return text


def parse_agent_output(text: str, agent_name: str) -> list[dict]:
    """エージェントの出力テキストからレス（書き込み）をパースする。

    返り値: [{"post_number": "002", "post_text": "...", "score": 3}, ...]
    """
    posts = []

    # パターン: "N ： 表示名 評価: +X" or "N ： 表示名 評価: -X"
    # 空白・全半角コロンの揺れを許容する（"2 ： 名前評価: +4" のような崩れも拾う）
    pattern = re.compile(
        r"^(\d+)\s*[：:]\s*(.+?)\s*評価\s*[:：]\s*([+-]?\d+)\s*$",
        re.MULTILINE,
    )

    matches = list(pattern.finditer(text))

    for i, match in enumerate(matches):
        post_number = match.group(1).zfill(3)
        score = int(match.group(2 + 1))  # group(3)

        # 本文: このマッチの終わりから次のマッチの始まりまで
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        post_text = normalize_language(text[start:end].strip())

        posts.append(
            {
                "post_number": post_number,
                "post_text": post_text,
                "score": score,
                "poster_name": agent_name,
                "poster_display": DISPLAY_NAMES.get(agent_name, agent_name),
            }
        )

    # マッチしなかった場合: 全体を1つのポストとして扱う
    if not posts:
        score = _extract_score(text)
        posts.append(
            {
                "post_number": "002",
                "post_text": normalize_language(text.strip()),
                "score": score,
                "poster_name": agent_name,
                "poster_display": DISPLAY_NAMES.get(agent_name, agent_name),
            }
        )

    return posts


def parse_swarm_output(result) -> list[dict]:
    """Swarm実行結果からレス一覧をパースする。

    result: SwarmResult (result.node_history, result.results)
    """
    all_posts = []
    post_counter = 2  # レス番号は002から（001はokamoスレ主）

    for node in result.node_history:
        agent_name = node.node_id
        agent_result = result.results.get(agent_name)
        if not agent_result:
            continue

        text = str(agent_result.result)
        posts = parse_agent_output(text, agent_name)

        # レス番号を連番で振り直す
        for post in posts:
            post["post_number"] = str(post_counter).zfill(3)
            post_counter += 1
            all_posts.append(post)

    return all_posts


def parse_graph_output(result) -> list[dict]:
    """Graph実行結果からレス一覧をパースする。

    result: GraphResult (result.execution_order, result.results)
    """
    all_posts = []
    post_counter = 2  # レス番号は002から（001はokamoスレ主）

    for node in result.execution_order:
        agent_name = node.node_id
        node_result = result.results.get(agent_name)
        if not node_result or not node_result.result:
            logger.warning(f"agent=<{agent_name}> | no result found, skipping")
            continue

        text = str(node_result.result)
        logger.info(
            f"agent=<{agent_name}>, text_len=<{len(text)}>, "
            f"result_type=<{type(node_result.result).__name__}>"
        )
        if not text.strip():
            logger.warning(
                f"agent=<{agent_name}> | EMPTY text! "
                f"stop_reason=<{getattr(node_result.result, 'stop_reason', 'N/A')}>, "
                f"content_keys=<{_get_content_keys(node_result.result)}>"
            )
        posts = parse_agent_output(text, agent_name)

        for post in posts:
            post["post_number"] = str(post_counter).zfill(3)
            post_counter += 1
            all_posts.append(post)

    return all_posts


def _extract_score(text: str) -> int | None:
    """テキストからスコアを抽出する。見つからない場合はNone。"""
    # "評価: +3" or "評価: -2" パターン
    match = re.search(r"評価\s*[:：]\s*([+-]?\d+)", text)
    if match:
        return int(match.group(1))
    return None


def _get_content_keys(result) -> list[str]:
    """AgentResult の message.content に含まれるキー一覧を取得（デバッグ用）。"""
    try:
        message = getattr(result, "message", {})
        content = message.get("content", []) if isinstance(message, dict) else []
        keys: set[str] = set()
        for item in content:
            if isinstance(item, dict):
                keys.update(item.keys())
        return sorted(keys)
    except Exception:
        return ["<error>"]
